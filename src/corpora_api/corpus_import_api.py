"""Authenticated initial imports into an already provisioned private corpus."""

import hashlib
import os
from collections.abc import Mapping
from dataclasses import fields
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.concurrency import run_in_threadpool

from corpora_api import corpus_uploads as uploads
from corpora_api.auth import require_user
from corpora_api.corpus_archive_prepare import prepare_corpus_archive
from corpora_api.corpus_creation import CreationRPC, _session, require_creation_config
from corpora_api.corpus_hub_publish import publication_files
from corpora_api.corpus_hub_stage import CorpusStageError
from corpora_api.corpus_metadata import (
    CorpusMetadataConflict,
    CorpusMetadataError,
    CorpusMetadataNotFound,
)
from corpora_api.corpus_metadata_api import read_metadata
from corpora_api.corpus_save_claim import ClaimedCorpusSave
from corpora_api.corpus_upload_validation import publish_stored_upload
from corpora_api.validation import ValidationBridge

router = APIRouter(tags=["Corpora"])


class CorpusImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID = Field(description="Reuse the same UUID for identical retries.")
    expected_revision: int = Field(strict=True, ge=1, lt=2**63 - 1)
    upload_id: UUID = Field(description="A completed upload from POST /v1/corpus-uploads.")


class CorpusImportInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    corpus_id: UUID
    operation_id: UUID
    state: Literal["admitted", "executing", "uncertain", "completed", "failed"]
    sequence: Literal[1] | None

    @model_validator(mode="after")
    def consistent(self) -> "CorpusImportInfo":
        if (self.state == "completed") != (self.sequence is not None):
            raise ValueError("Invalid import receipt")
        return self


def _info(value: Any, corpus: UUID, operation: UUID) -> CorpusImportInfo:
    if value == {"status": "not_found"}:
        raise CorpusMetadataNotFound("Corpus import not found")
    if value == {"status": "conflict"}:
        raise CorpusMetadataConflict("Corpus import request conflicts")
    try:
        if not isinstance(value, dict) or value.get("status") != "existing":
            raise ValueError("Invalid import status")
        info = CorpusImportInfo.model_validate({k: v for k, v in value.items() if k != "status"})
        if info.corpus_id != corpus or info.operation_id != operation:
            raise ValueError("Import identity mismatch")
        return info
    except (ValueError, TypeError):
        raise CorpusMetadataError("Corpus import response is invalid") from None


def import_status(claims: Mapping[str, Any], corpus: UUID, operation: UUID) -> CorpusImportInfo:
    require_creation_config()
    return _info(
        CreationRPC().call(
            "corpora_get_import",
            {
                **_session(claims),
                "p_corpus": str(corpus),
                "p_operation": str(operation),
            },
        ),
        corpus,
        operation,
    )


def _claim(value: dict[str, Any], expected: dict[str, Any]) -> ClaimedCorpusSave:
    try:
        raw = {k: v for k, v in value.items() if k != "status"}
        if set(raw) != {field.name for field in fields(ClaimedCorpusSave)}:
            raise ValueError("Unexpected claim fields")
        for name, wanted in expected.items():
            if raw[name] != wanted or type(raw[name]) is not type(wanted):
                raise ValueError("Claim identity mismatch")
        for name in ("operation_id", "claim_id", "corpus_id", "actor_id", "session_id"):
            raw[name] = UUID(raw[name])
        claim = ClaimedCorpusSave(**raw)
        if (
            not isinstance(claim.hub_parent_sha, str)
            or len(claim.hub_parent_sha) != 40
            or any(c not in "0123456789abcdef" for c in claim.hub_parent_sha)
        ):
            raise ValueError("Invalid baseline")
        return claim
    except (ValueError, TypeError, KeyError, AttributeError):
        raise CorpusMetadataError("Corpus import admission is invalid") from None


def import_corpus(
    claims: Mapping[str, Any],
    corpus: UUID,
    operation: UUID,
    revision: int,
    upload: UUID,
) -> tuple[CorpusImportInfo, int]:
    """Import a completed upload: preflight it, then hand it to the publication seam."""
    require_creation_config(creating=True)
    read_metadata(claims, corpus)
    owner = str(claims["sub"])
    with uploads.backend() as client:
        row = uploads.require_upload(client, owner, upload, ("uploaded", "consumed"))
        if row["format"] != "corpus":
            raise HTTPException(415, "Import a .corpus archive with its shipped cache")
        if row["state"] == "consumed":
            if row["consumed_operation"] != str(operation):
                raise HTTPException(410, "Upload was used by another operation")
            return import_status(claims, corpus, operation), 200
        if row["verification"] is None:
            row, verdict = uploads.preflight_upload(client, owner, row)
            if not verdict["valid"]:
                raise HTTPException(422, "Corpus archive failed the preflight")
        result = publish_stored_upload(
            claims=claims, corpus=corpus, operation=operation, revision=revision, upload=row
        )
        if result[0].state == "completed":
            uploads.transition(client, owner, upload, "consumed", p_operation=str(operation))
        return result


def import_archive(
    claims: Mapping[str, Any],
    corpus: UUID,
    operation: UUID,
    revision: int,
    filename: str,
    archive: bytes,
) -> tuple[CorpusImportInfo, int]:
    """In-memory publication of a small archive: unpacks it and runs full loads.

    No route calls this for stored uploads; see `publish_stored_upload`.
    """
    from corpora_api.corpus_import_worker import ImportSlot

    require_creation_config(creating=True)
    read_metadata(claims, corpus)
    with ImportSlot() as slot:
        return _import_corpus(claims, corpus, operation, revision, filename, archive, slot)


def _import_corpus(
    claims: Mapping[str, Any],
    corpus: UUID,
    operation: UUID,
    revision: int,
    filename: str,
    archive: bytes,
    slot: Any,
) -> tuple[CorpusImportInfo, int]:
    from corpora_api.corpus_import_worker import run_import_worker

    if not filename.lower().endswith(".corpus"):
        raise HTTPException(415, "Import a validated .corpus archive with its shipped cache")
    digest = hashlib.sha256(archive).hexdigest()
    try:
        prepared = prepare_corpus_archive(
            filename, archive, digest, ValidationBridge(), expected_format="corpus"
        )
        publication_files(prepared)
    except (ValueError, CorpusStageError):
        raise HTTPException(422, "Corpus archive or storage layout is invalid") from None
    session = _session(claims)
    rpc = CreationRPC()
    value = rpc.call(
        "corpora_begin_import",
        {
            **session,
            "p_corpus": str(corpus),
            "p_operation": str(operation),
            "p_revision": revision,
            "p_digest": digest,
            "p_size": len(archive),
        },
    )
    if not isinstance(value, dict) or value.get("status") != "claimed":
        info = _info(value, corpus, operation)
        return info, 200 if info.state == "completed" else 202
    claim = _claim(
        value,
        {
            "corpus_id": str(corpus),
            "operation_id": str(operation),
            "actor_id": session["p_actor"],
            "session_id": session["p_session"],
            "expected_sequence": 0,
            "expected_parent_sha": None,
            "input_sha256": digest,
            "input_format": "corpus",
            "metadata_revision": revision,
            "repo_id": f"{os.environ['HF_CORPUS_ORGANIZATION']}/corpus-{corpus}",
            "repo_type": "dataset",
            "retained_ref": "corpora-op-" + str(operation),
        },
    )
    try:
        run_import_worker(claim, filename, archive, slot=slot)
    except Exception:
        try:
            rpc.call(
                "corpora_mark_import_uncertain",
                {
                    "p_operation": str(operation),
                    "p_claim": str(claim.claim_id),
                },
            )
        except Exception:
            pass  # A lost acknowledgement leaves the original claim reserved.
        raise HTTPException(503, "Import outcome is uncertain; check import status") from None
    return CorpusImportInfo(
        corpus_id=corpus, operation_id=operation, state="completed", sequence=1
    ), 201


@router.post(
    "/v1/corpora/{corpus_id}/imports",
    response_model=CorpusImportInfo,
    responses={
        200: {"model": CorpusImportInfo, "description": "Existing completed import"},
        201: {"model": CorpusImportInfo, "description": "Initial import completed"},
        202: {"model": CorpusImportInfo, "description": "Existing import is not yet completed"},
        401: {"description": "Missing, invalid, or inactive user session"},
        404: {"description": "Corpus is missing or not accessible"},
        409: {"description": "Revision, operation identity, or input conflicts"},
        410: {"description": "Upload expired, was rejected, or was used by another operation"},
        413: {"description": "Archive is too large to publish from the API yet"},
        415: {"description": "Expected a .corpus archive with shipped cache"},
        422: {"description": "Corpus archive failed the preflight"},
        501: {"description": "Preflight or Hub publication of stored uploads is not available"},
        503: {"description": "Unavailable or uncertain; inspect import status"},
    },
)
async def initial_import(
    corpus_id: UUID,
    body: CorpusImportRequest,
    request: Request,
    response: Response,
    _user: str = Depends(require_user),
) -> CorpusImportInfo:
    """Import the initial .corpus from a completed upload.

    Upload the archive first with POST /v1/corpus-uploads (up to 200 MB). The server
    runs Core's bounded preflight; full loads run on the user's machine. Use one
    operation UUID for identical retries. Until the preflight and Hub publication of
    stored uploads exist, this endpoint returns 501.
    """
    result, response.status_code = await run_in_threadpool(
        import_corpus,
        request.state.user_claims,
        corpus_id,
        body.operation_id,
        body.expected_revision,
        body.upload_id,
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/v1/corpora/{corpus_id}/imports/{operation_id}", response_model=CorpusImportInfo)
async def get_import(
    corpus_id: UUID,
    operation_id: UUID,
    request: Request,
    response: Response,
    _user: str = Depends(require_user),
) -> CorpusImportInfo:
    """Inspect a retained import operation without redispatching a worker."""
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        import_status, request.state.user_claims, corpus_id, operation_id
    )


async def _recover_import(
    corpus_id: UUID,
    operation_id: UUID,
    request: Request,
    response: Response,
    *,
    resume: bool,
) -> CorpusImportInfo:
    from corpora_api.corpus_import_worker import (
        ImportSlot,
        run_import_resume_worker,
        run_reconciliation_worker,
    )
    from corpora_api.corpus_save_reconcile import SaveReconciliationTarget

    require_creation_config(creating=True)
    rpc = CreationRPC()
    identity = {
        **_session(request.state.user_claims),
        "p_corpus": str(corpus_id),
        "p_operation": str(operation_id),
    }
    with ImportSlot() as slot:
        value = await run_in_threadpool(rpc.call, "corpora_get_import_reconciliation", identity)
        if isinstance(value, dict) and value.get("status") == "ready":
            try:
                target = SaveReconciliationTarget.model_validate(value)
                if (
                    target.mode != "import"
                    or target.corpus_id != corpus_id
                    or target.operation_id != operation_id
                ):
                    raise ValueError("Mismatched import reconciliation target")
            except (TypeError, ValueError):
                raise CorpusMetadataError("Invalid import reconciliation target") from None
            try:
                await run_in_threadpool(
                    run_import_resume_worker if resume else run_reconciliation_worker,
                    target.model_dump(mode="json"),
                    slot=slot,
                )
            except Exception:
                # Missing or changing Hub evidence is not proof of failure.
                pass
            value = await run_in_threadpool(rpc.call, "corpora_get_import", identity)
        elif value == {"status": "unresolved"}:
            value = await run_in_threadpool(rpc.call, "corpora_get_import", identity)
        info = _info(value, corpus_id, operation_id)
    response.status_code = 200 if info.state in ("completed", "failed") else 202
    response.headers["Cache-Control"] = "no-store"
    return info


@router.post(
    "/v1/corpora/{corpus_id}/imports/{operation_id}/reconcile", response_model=CorpusImportInfo
)
async def reconcile_import(
    corpus_id: UUID,
    operation_id: UUID,
    request: Request,
    response: Response,
    _user: str = Depends(require_user),
) -> CorpusImportInfo:
    """Verify an uncertain initial import without issuing another Hub write."""
    return await _recover_import(corpus_id, operation_id, request, response, resume=False)


@router.post(
    "/v1/corpora/{corpus_id}/imports/{operation_id}/resume", response_model=CorpusImportInfo
)
async def resume_import(
    corpus_id: UUID,
    operation_id: UUID,
    request: Request,
    response: Response,
    _user: str = Depends(require_user),
) -> CorpusImportInfo:
    """Retry the same staged import only if its operation branch still has the original parent."""
    return await _recover_import(corpus_id, operation_id, request, response, resume=True)
