"""Locate SQL for opt-in integration tests in the pinned corpora-data checkout."""

import os
from pathlib import Path


def db_migration(pattern: str) -> Path:
    checkout = Path(
        os.environ.get("CORPORA_DB_ROOT", Path(__file__).resolve().parents[3] / "corpora-data")
    )
    supabase = checkout / "supabase"
    matches = [p for name in ("migrations", "history") for p in (supabase / name).glob(pattern)]
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected one migration matching {pattern!r} in {checkout}, found {len(matches)}. "
            "Set CORPORA_DB_ROOT to the checkout at the revision in .corpora-db-revision."
        )
    return matches[0]
