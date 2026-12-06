BEGIN;
CREATE TABLE public.corpus_ai_confirmations (
    document_id uuid NOT NULL REFERENCES public.corpus_ai_drafts(document_id) ON DELETE CASCADE,
    owner uuid NOT NULL, suggestion_id text NOT NULL, undo boolean NOT NULL,
    revision uuid NOT NULL, thread_revision bigint NOT NULL, token_hash text NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '5 minutes'),
    PRIMARY KEY (document_id, owner, suggestion_id, undo)
);
ALTER TABLE public.corpus_ai_confirmations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.corpus_ai_confirmations FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON public.corpus_ai_confirmations TO service_role;
CREATE INDEX corpus_ai_applies_change_ids ON public.corpus_ai_applies
    USING gin ((receipt->'changes') jsonb_path_ops);

CREATE FUNCTION public.corpora_find_applied_change(p_owner uuid, p_change uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY INVOKER SET search_path = '' AS $$
    SELECT to_jsonb(a) FROM public.corpus_ai_applies a WHERE owner=p_owner
        AND (receipt->'changes') @> jsonb_build_array(jsonb_build_object('change_id',p_change))
        AND suggestion_id NOT LIKE 'undo:%'
$$;
REVOKE ALL ON FUNCTION public.corpora_find_applied_change(uuid,uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.corpora_find_applied_change(uuid,uuid) TO service_role;

CREATE FUNCTION public.corpora_commit_draft_change(
    p_owner uuid, p_document uuid, p_thread uuid, p_suggestion text, p_base uuid,
    p_thread_revision bigint, p_revision uuid, p_digest text, p_version text, p_operation uuid,
    p_undo boolean, p_confirmation text
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
    d public.corpus_ai_drafts;
    t public.corpus_ai_threads;
    proposal jsonb;
    position_index integer;
    entries jsonb;
    result jsonb;
    applied timestamptz;
    object_name text;
    prior public.corpus_ai_applies;
    receipt_key text := p_suggestion;
    deltas jsonb;
BEGIN
    SELECT * INTO STRICT d FROM public.corpus_ai_drafts
        WHERE document_id = p_document AND owner = p_owner FOR UPDATE;
    SELECT * INTO STRICT t FROM public.corpus_ai_threads
        WHERE id = p_thread AND owner = p_owner AND corpus = d.corpus FOR UPDATE;
    IF d.state <> 'draft' THEN RAISE EXCEPTION 'AI_LOCKED'; END IF;
    IF p_undo THEN
        SELECT * INTO STRICT prior FROM public.corpus_ai_applies
            WHERE document_id = d.document_id AND owner = p_owner AND suggestion_id = p_suggestion;
        receipt_key := 'undo:' || (prior.receipt->>'operation_id');
    END IF;
    SELECT receipt INTO result FROM public.corpus_ai_applies
        WHERE document_id = d.document_id AND owner = p_owner AND suggestion_id = receipt_key;
    IF FOUND THEN RETURN result; END IF;

    SELECT (n - 1)::integer, item->'suggestion' INTO STRICT position_index, proposal
        FROM jsonb_array_elements(t.data->'suggestions') WITH ORDINALITY AS s(item,n)
        WHERE item->'suggestion'->>'id' = p_suggestion;
    IF d.revision IS DISTINCT FROM p_base OR t.revision IS DISTINCT FROM p_thread_revision
        OR (p_undo AND (prior.revision IS DISTINCT FROM p_base OR proposal->>'status' IS DISTINCT FROM 'applied'))
        OR (NOT p_undo AND coalesce(proposal->>'status','pending') <> 'pending')
        OR proposal#>>'{scope,corpus}' IS DISTINCT FROM d.corpus
        OR p_suggestion NOT LIKE p_thread::text || ':%'
        THEN RAISE EXCEPTION 'AI_CONFLICT'; END IF;
    IF proposal#>>'{scope,level}' = 'corpus' THEN
        DELETE FROM public.corpus_ai_confirmations
        WHERE document_id=d.document_id AND owner=p_owner AND suggestion_id=p_suggestion
            AND undo=p_undo AND revision=p_base AND thread_revision=t.revision
            AND token_hash=p_confirmation AND expires_at>clock_timestamp();
        IF NOT FOUND THEN RAISE EXCEPTION 'AI_CONFIRM'; END IF;
    END IF;
    IF p_undo THEN
        SELECT jsonb_agg(jsonb_build_object('field', item->'field', 'old', item->'new_value',
                    'new', item->'previous_value', 'reverts', item->'change_id') ORDER BY n)
            INTO deltas FROM jsonb_array_elements(prior.receipt->'changes') WITH ORDINALITY AS changes(item,n);
    ELSE
        deltas := proposal->'diff';
    END IF;
    object_name := p_owner::text || '/ai/' || p_document::text || '/' || p_revision::text || '.corpus';
    IF NOT EXISTS (SELECT FROM storage.objects WHERE bucket_id = d.bucket AND name = object_name)
        THEN RAISE EXCEPTION 'AI_STAGE_MISSING'; END IF;

    applied := clock_timestamp();
    SELECT jsonb_agg(jsonb_build_object(
        'change_id', gen_random_uuid(), 'operation_id', p_operation, 'corpus', d.corpus,
        'version', p_version, 'node_id', proposal->'target_node', 'field', delta->>'field',
        'previous_value', delta->'old', 'new_value', delta->'new',
        'resp', ARRAY['#corpora-ai', '#' || p_owner::text], 'applied_by', p_owner,
        'applied_at', applied, 'reverts', delta->'reverts') ORDER BY n)
    INTO entries FROM jsonb_array_elements(deltas) WITH ORDINALITY AS x(delta,n);
    IF entries IS NULL THEN RAISE EXCEPTION 'AI_INVALID'; END IF;
    result := jsonb_build_object('suggestion_id', p_suggestion, 'operation_id', p_operation,
        'status', 'applied', 'change', entries->0, 'changes', entries);
    UPDATE public.corpus_ai_drafts SET revision=p_revision, digest=p_digest, version=p_version,
        object_key=object_name WHERE document_id=d.document_id;
    IF NOT p_undo THEN
        UPDATE public.corpus_ai_threads SET revision=revision+1,
        data=jsonb_set(data, ARRAY['suggestions',position_index::text,'suggestion','status'],
            '"applied"'::jsonb) WHERE id=t.id;
    END IF;
    INSERT INTO public.corpus_ai_applies(document_id,owner,suggestion_id,revision,applied_at,receipt)
        VALUES (d.document_id,p_owner,receipt_key,p_revision,applied,result);
    RETURN result;
EXCEPTION WHEN NO_DATA_FOUND THEN RAISE EXCEPTION 'AI_NOT_FOUND';
END $$;
REVOKE ALL ON FUNCTION public.corpora_commit_draft_change(uuid,uuid,uuid,text,uuid,bigint,uuid,text,text,uuid,boolean,text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.corpora_commit_draft_change(uuid,uuid,uuid,text,uuid,bigint,uuid,text,text,uuid,boolean,text)
    TO service_role;

CREATE OR REPLACE FUNCTION public.corpora_apply_draft_suggestion(
    p_owner uuid, p_document uuid, p_thread uuid, p_suggestion text, p_base uuid,
    p_thread_revision bigint, p_revision uuid, p_digest text, p_version text, p_operation uuid
) RETURNS jsonb LANGUAGE sql SECURITY INVOKER SET search_path = '' AS $$
    SELECT public.corpora_commit_draft_change(p_owner,p_document,p_thread,p_suggestion,p_base,
        p_thread_revision,p_revision,p_digest,p_version,p_operation,false,NULL)
$$;

COMMIT;
