"""Status and reconciliation routes for streamed corpus version operations.

Server-side archive edits (`PATCH /manifest`, `PATCH /nodes/{node}`) and version
restores (`POST /versions/{sequence}/restore`) are retired: corpora are edited
locally and uploaded as new versions through `POST /v1/corpus-uploads` followed by
`POST /v1/corpora/{corpus_id}/imports` with `expected_sequence` and
`expected_parent_sha`.
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.concurrency import run_in_threadpool

from corpora_api.auth import require_user
from corpora_api.corpus_creation import CreationRPC, _session, require_creation_config
from corpora_api.corpus_import_worker import ImportSlot
from corpora_api.corpus_metadata import (
    CorpusMetadataConflict,
    CorpusMetadataError,
    CorpusMetadataNotFound,
)

router = APIRouter(prefix="/v1/corpora", tags=["Corpora"])


class CorpusEditInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    corpus_id: UUID
    operation_id: UUID
    state: Literal["admitted", "executing", "uncertain", "completed", "failed"]
    sequence: int | None = Field(default=None, gt=1)

    @model_validator(mode="after")
    def consistent(self) -> CorpusEditInfo:
        if (self.state == "completed") != (self.sequence is not None):
            raise ValueError("Invalid corpus edit receipt")
        return self


def _info(value: Any, corpus: UUID, operation: UUID) -> CorpusEditInfo:
    if value == {"status": "not_found"}:
        raise CorpusMetadataNotFound("Corpus edit not found")
    if value == {"status": "conflict"}:
        raise CorpusMetadataConflict("Corpus edit conflicts")
    try:
        if not isinstance(value, dict) or value.get("status") != "existing":
            raise ValueError("Unexpected edit status")
        info = CorpusEditInfo.model_validate({k: v for k, v in value.items() if k != "status"})
        if info.corpus_id != corpus or info.operation_id != operation:
            raise ValueError("Edit identity mismatch")
        return info
    except (TypeError, ValueError):
        raise CorpusMetadataError("Invalid corpus edit response") from None


@router.get("/{corpus_id}/edits/{operation_id}", response_model=CorpusEditInfo)
async def get_edit(
    corpus_id: UUID,
    operation_id: UUID,
    request: Request,
    response: Response,
    _user: str = Depends(require_user),
) -> CorpusEditInfo:
    """Inspect a version-save operation without redispatching its worker."""
    require_creation_config()
    value = await run_in_threadpool(
        CreationRPC().call,
        "corpora_get_version_save",
        {
            **_session(request.state.user_claims),
            "p_corpus": str(corpus_id),
            "p_operation": str(operation_id),
        },
    )
    response.headers["Cache-Control"] = "no-store"
    return _info(value, corpus_id, operation_id)


@router.post("/{corpus_id}/edits/{operation_id}/reconcile", response_model=CorpusEditInfo)
async def reconcile_edit(
    corpus_id: UUID,
    operation_id: UUID,
    request: Request,
    response: Response,
    _user: str = Depends(require_user),
) -> CorpusEditInfo:
    """Resolve an uncertain streamed version save without sending another Hub write.

    An unstaged save can be marked failed and retried with a new operation ID.
    A staged save remains uncertain unless its published LFS pointers and commit
    parent can be verified.
    """
    from corpora_api.corpus_import_worker import run_reconciliation_worker
    from corpora_api.corpus_save_reconcile import SaveReconciliationTarget

    require_creation_config(creating=True)
    rpc = CreationRPC()
    identity = {
        **_session(request.state.user_claims),
        "p_corpus": str(corpus_id),
        "p_operation": str(operation_id),
    }
    with ImportSlot() as slot:
        value = await run_in_threadpool(rpc.call, "corpora_get_save_reconciliation", identity)
        if isinstance(value, dict) and value.get("status") == "ready":
            try:
                target = SaveReconciliationTarget.model_validate(value)
                if target.corpus_id != corpus_id or target.operation_id != operation_id:
                    raise ValueError("Mismatched reconciliation target")
            except (TypeError, ValueError):
                raise CorpusMetadataError("Invalid reconciliation target") from None
            try:
                await run_in_threadpool(
                    run_reconciliation_worker, target.model_dump(mode="json"), slot=slot
                )
            except Exception:
                # A missing or changing ref is not proof the original write failed.
                pass
            value = await run_in_threadpool(rpc.call, "corpora_get_version_save", identity)
        elif value == {"status": "unresolved"}:
            value = await run_in_threadpool(rpc.call, "corpora_get_version_save", identity)
        info = _info(value, corpus_id, operation_id)
    response.status_code = 200 if info.state in ("completed", "failed") else 202
    response.headers["Cache-Control"] = "no-store"
    return info
