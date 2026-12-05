-- The service stages an immutable object first. Only this transaction makes the
-- new revision, thread status and attributed change entries visible.
BEGIN;
CREATE TABLE public.corpus_ai_applies (
    document_id uuid NOT NULL REFERENCES public.corpus_ai_drafts(document_id) ON DELETE CASCADE,
    owner uuid NOT NULL,
    suggestion_id text NOT NULL,
    revision uuid NOT NULL,
    applied_at timestamptz NOT NULL,
    receipt jsonb NOT NULL,
    PRIMARY KEY (document_id, suggestion_id)
);
CREATE INDEX corpus_ai_applies_history ON public.corpus_ai_applies
    (owner, document_id, applied_at DESC, suggestion_id);
ALTER TABLE public.corpus_ai_applies ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.corpus_ai_applies FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON public.corpus_ai_applies TO service_role;

CREATE FUNCTION public.corpora_apply_draft_suggestion(
    p_owner uuid, p_document uuid, p_thread uuid, p_suggestion text, p_base uuid,
    p_thread_revision bigint, p_revision uuid, p_digest text, p_version text, p_operation uuid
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
BEGIN
    SELECT * INTO STRICT d FROM public.corpus_ai_drafts
        WHERE document_id = p_document AND owner = p_owner FOR UPDATE;
    SELECT * INTO STRICT t FROM public.corpus_ai_threads
        WHERE id = p_thread AND owner = p_owner AND corpus = d.corpus FOR UPDATE;
    IF d.state <> 'draft' THEN RAISE EXCEPTION 'AI_LOCKED'; END IF;
    SELECT receipt INTO result FROM public.corpus_ai_applies
        WHERE document_id = d.document_id AND owner = p_owner AND suggestion_id = p_suggestion;
    IF FOUND THEN RETURN result; END IF;

    SELECT (n - 1)::integer, item->'suggestion' INTO STRICT position_index, proposal
        FROM jsonb_array_elements(t.data->'suggestions') WITH ORDINALITY AS s(item,n)
        WHERE item->'suggestion'->>'id' = p_suggestion;
    IF d.revision IS DISTINCT FROM p_base OR t.revision IS DISTINCT FROM p_thread_revision
        OR coalesce(proposal->>'status','pending') <> 'pending'
        OR proposal#>>'{scope,corpus}' IS DISTINCT FROM d.corpus
        OR p_suggestion NOT LIKE p_thread::text || ':%'
        THEN RAISE EXCEPTION 'AI_CONFLICT'; END IF;
    IF proposal#>>'{scope,level}' = 'corpus' THEN RAISE EXCEPTION 'AI_CONFIRM'; END IF;
    object_name := p_owner::text || '/ai/' || p_document::text || '/' || p_revision::text || '.corpus';
    IF NOT EXISTS (SELECT FROM storage.objects WHERE bucket_id = d.bucket AND name = object_name)
        THEN RAISE EXCEPTION 'AI_STAGE_MISSING'; END IF;

    applied := clock_timestamp();
    SELECT jsonb_agg(jsonb_build_object(
        'change_id', gen_random_uuid(), 'operation_id', p_operation, 'corpus', d.corpus,
        'version', p_version, 'node_id', proposal->'target_node', 'field', delta->>'field',
        'previous_value', delta->'old', 'new_value', delta->'new',
        'resp', ARRAY['#corpora-ai', '#' || p_owner::text], 'applied_by', p_owner,
        'applied_at', applied) ORDER BY n)
    INTO entries FROM jsonb_array_elements(proposal->'diff') WITH ORDINALITY AS x(delta,n);
    IF entries IS NULL THEN RAISE EXCEPTION 'AI_INVALID'; END IF;
    result := jsonb_build_object('suggestion_id', p_suggestion, 'operation_id', p_operation,
        'status', 'applied', 'change', entries->0, 'changes', entries);
    UPDATE public.corpus_ai_drafts SET revision=p_revision, digest=p_digest, version=p_version,
        object_key=object_name WHERE document_id=d.document_id;
    UPDATE public.corpus_ai_threads SET revision=revision+1,
        data=jsonb_set(data, ARRAY['suggestions',position_index::text,'suggestion','status'],
            '"applied"'::jsonb) WHERE id=t.id;
    INSERT INTO public.corpus_ai_applies(document_id,owner,suggestion_id,revision,applied_at,receipt)
        VALUES (d.document_id,p_owner,p_suggestion,p_revision,applied,result);
    RETURN result;
EXCEPTION WHEN NO_DATA_FOUND THEN RAISE EXCEPTION 'AI_NOT_FOUND';
END $$;
REVOKE ALL ON FUNCTION public.corpora_apply_draft_suggestion(uuid,uuid,uuid,text,uuid,bigint,uuid,text,text,uuid)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.corpora_apply_draft_suggestion(uuid,uuid,uuid,text,uuid,bigint,uuid,text,text,uuid)
    TO service_role;

CREATE FUNCTION public.corpora_draft_changes(p_owner uuid, p_document uuid, p_limit integer, p_offset integer, p_node integer)
RETURNS SETOF jsonb LANGUAGE sql STABLE SECURITY INVOKER SET search_path = '' AS $$
    SELECT entry FROM public.corpus_ai_applies a
        CROSS JOIN LATERAL jsonb_array_elements(a.receipt->'changes') WITH ORDINALITY AS e(entry,n)
        WHERE a.owner=p_owner AND a.document_id=p_document
          AND (p_node IS NULL OR entry->'node_id'=to_jsonb(p_node))
        ORDER BY a.applied_at DESC, a.suggestion_id, e.n
        LIMIT least(greatest(p_limit,0),101) OFFSET greatest(p_offset,0)
$$;
REVOKE ALL ON FUNCTION public.corpora_draft_changes(uuid,uuid,integer,integer,integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.corpora_draft_changes(uuid,uuid,integer,integer,integer) TO service_role;
COMMIT;
