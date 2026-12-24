"""Shared staging error types and receipt record for private corpus Hub repos.

Whole-archive inline staging (`CorpusHubStager`) is retired: uploads stream directly
from Supabase Storage to the Hub's LFS storage via `corpus_hub_stream`.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID


class CorpusStageError(Exception):
    """Staging was rejected before any remote operation."""


class CorpusStageUncertain(Exception):
    """A remote operation may have succeeded and requires reconciliation."""


@dataclass(frozen=True)
class StagedCorpusArchive:
    corpus_id: UUID
    operation_id: UUID
    claim_id: UUID
    repo_id: str
    repo_type: str
    input_format: str
    archive_size: int
    archive_sha256: str
    requested_base_sha: str
    stage_ref: str
    stage_sha: str
    stage_path: str
