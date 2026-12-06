"""Shared setup for integration suites that create their own empty local schema."""

import os
from pathlib import Path
from urllib.parse import urlparse

import pytest


@pytest.fixture
def local_session_rpc():
    """Install the real admission predicate without the separate ingestion tables."""
    psycopg = pytest.importorskip("psycopg")
    dsn = os.environ["DB_URL"]
    assert urlparse(dsn).hostname in {"localhost", "127.0.0.1", "::1"}
    migration = (
        Path(__file__).resolve().parents[2]
        / "supabase/migrations/20261116182153_ingest_require_active_session.sql"
    )
    predicate, separator, _ = migration.read_text().partition("-- Existing policies")
    assert separator
    with psycopg.connect(dsn, autocommit=True) as db:
        exists = db.execute(
            "SELECT to_regprocedure('public.corpora_ingest_session_active()') IS NOT NULL"
        ).fetchone()[0]
        if exists:
            yield
            return
        db.execute(predicate)
        db.execute("NOTIFY pgrst, 'reload schema'")
        try:
            yield
        finally:
            db.execute("DROP FUNCTION public.corpora_ingest_session_active()")
            db.execute("NOTIFY pgrst, 'reload schema'")
