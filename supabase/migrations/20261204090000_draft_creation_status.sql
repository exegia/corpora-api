BEGIN;
SET LOCAL lock_timeout = '3s';

-- Share the provisioner's document lock so concurrent requests report the
-- disposition of the registry row even if an earlier upload already staged it.
CREATE FUNCTION public.corpora_ai_provision_draft(p_owner uuid, p_payload jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' SET lock_timeout = '3s' AS $$
DECLARE
    created boolean;
    head jsonb;
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended((p_payload->>'document_id')::uuid::text, 0));
    created := public.corpora_ai_storage('resolve', p_owner, p_payload) IS NULL;
    head := public.corpora_ai_storage('provision', p_owner, p_payload);
    RETURN pg_catalog.jsonb_build_object('created', created, 'head', head);
END;
$$;
REVOKE ALL ON FUNCTION public.corpora_ai_provision_draft(uuid,jsonb)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.corpora_ai_provision_draft(uuid,jsonb) TO service_role;
NOTIFY pgrst, 'reload schema';
COMMIT;
