ALTER TABLE public.corpus_ai_drafts
    DROP CONSTRAINT corpus_ai_drafts_version_check,
    ADD CONSTRAINT corpus_ai_drafts_version_check
        CHECK (version ~ '^v?[0-9]+\.[0-9]+(\.[0-9]+)?$');
