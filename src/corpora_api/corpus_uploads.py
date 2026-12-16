"""Owner-scoped `.corpus` uploads that clients send straight to Supabase Storage.

Vercel function request bodies are capped at about 4.5 MB, so archive bytes never
pass through the API. The API records the declared size and SHA-256, issues a signed
upload URL for a path it chooses, and later checks the stored object by streaming it.
Full validation runs on the user's machine; the server only runs Core's bounded
preflight (`corpus_upload_validation`). A passed preflight makes an upload
`unverified`, and a reported first successful full load makes it `verified`.
The records, bucket and state machine are defined in corpora-data
(`20261216090000_corpus_uploads.sql`).
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from corpora_api.auth import require_user
from corpora_api.corpus_upload_validation import preflight_stored_upload

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/corpus-uploads", tags=["corpus uploads"])

BUCKET = "corpus-uploads"
# Core's archive limits (corpora-core packages/corpus-validate validator.py).
MAX_CORPUS_ARCHIVE_BYTES = 200_000_000
MAX_CORPUS_UNPACKED_BYTES = 1_500_000_000
MAX_CORPUS_FILES = 3_000
MAX_CORPUS_NODES = 6_000_000
SWEEP_BATCH = 20

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Owner = Annotated[str, Depends(require_user)]
State = Literal["pending", "uploaded", "rejected", "consumed", "expired"]
Verification = Literal["unverified", "verified"]
_ERRORS = {
    404: "Unknown upload",
    409: "Upload is not in a state that allows this request",
    410: "Upload is no longer available",
    429: "Too many open uploads; finish or wait for existing ones to expire",
}


class UploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    filename: str = Field(
        min_length=1,
        max_length=255,
        pattern=r"^[^/\\\x00-\x1f\x7f]+\.(?i:corpus|zip)$",
        description="Plain filename ending in .corpus or .zip (raw Text-Fabric).",
    )
    size: int = Field(gt=0, le=MAX_CORPUS_ARCHIVE_BYTES, description="Exact size in bytes.")
    sha256: Digest = Field(description="Lowercase hex SHA-256 of the exact bytes.")


class CorpusUpload(BaseModel):
    upload_id: UUID
    filename: str
    format: Literal["corpus", "zip"]
    size: int
    sha256: Digest
    state: State
    verification: Verification | None = Field(
        description="unverified: Core's preflight passed; verified: a full load was reported."
    )
    rejection: str | None
    created_at: datetime
    expires_at: datetime


class UploadTicket(CorpusUpload):
    upload_url: str = Field(
        description="Signed Supabase Storage URL. PUT the exact bytes once, with "
        "Content-Type application/octet-stream or application/zip."
    )


class StoredUploadRef(BaseModel):
    """Request body that names a stored upload instead of carrying archive bytes."""

    model_config = ConfigDict(extra="forbid")
    upload_id: UUID


@contextmanager
def backend() -> Iterator[httpx.Client]:
    url = os.getenv("SUPABASE_URL")
    if not url and (ref := os.getenv("PROJECT_REF")):
        url = f"https://{ref}.supabase.co"
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        raise HTTPException(503, "Corpus upload storage is unavailable")
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    try:
        with httpx.Client(base_url=url, headers=headers, timeout=30, trust_env=False) as client:
            yield client
    except httpx.RequestError as error:
        raise HTTPException(503, "Corpus upload storage is unavailable") from error


def checked(response: httpx.Response) -> httpx.Response:
    if not response.is_success:
        if response.request.url.path.startswith("/rest/v1/rpc/corpora_corpus_upload_") and (
            response.status_code in _ERRORS
        ):
            raise HTTPException(response.status_code, _ERRORS[response.status_code])
        raise HTTPException(503, "Corpus upload storage request failed")
    return response


def _rpc(client: httpx.Client, name: str, **args: Any) -> Any:
    return checked(client.post(f"/rest/v1/rpc/{name}", json=args)).json()


def get_upload(client: httpx.Client, owner: str, upload: UUID) -> dict[str, Any]:
    rows = checked(
        client.get(
            "/rest/v1/corpus_uploads",
            params={"owner_id": f"eq.{UUID(owner)}", "id": f"eq.{upload}"},
        )
    ).json()
    if not rows:
        raise HTTPException(404, _ERRORS[404])
    return rows[0]


def transition(
    client: httpx.Client, owner: str, upload: UUID, state: str, **args: Any
) -> dict[str, Any]:
    return _rpc(
        client,
        "corpora_corpus_upload_transition",
        p_owner=owner,
        p_upload=str(upload),
        p_state=state,
        **args,
    )[0]


def require_upload(
    client: httpx.Client, owner: str, upload: UUID, states: tuple[str, ...]
) -> dict[str, Any]:
    """Return the caller's upload if it is in one of `states` and has not expired."""
    row = get_upload(client, owner, upload)
    if row["state"] in ("expired", "consumed", "rejected") and row["state"] not in states:
        raise HTTPException(410, _ERRORS[410])
    if row["state"] not in states:
        raise HTTPException(409, "Complete the upload before using it")
    return row


def info(row: dict[str, Any]) -> CorpusUpload:
    return CorpusUpload(
        upload_id=row["id"],
        filename=row["filename"],
        format=row["format"],
        size=row["declared_bytes"],
        sha256=row["declared_sha256"],
        state=row["state"],
        verification=row["verification"],
        rejection=row["rejection"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
    )


def require_bucket(client: httpx.Client) -> None:
    bucket = checked(client.get(f"/storage/v1/bucket/{BUCKET}")).json()
    if (
        bucket.get("id") != BUCKET
        or bucket.get("public") is not False
        or bucket.get("file_size_limit") != MAX_CORPUS_ARCHIVE_BYTES
    ):
        raise HTTPException(503, "Corpus upload storage is misconfigured")


def object_url(row: dict[str, Any]) -> str:
    return f"/storage/v1/object/{BUCKET}/{row['object_path']}"


def sweep(client: httpx.Client, limit: int = SWEEP_BATCH) -> int:
    """Delete the objects of rejected, consumed and expired uploads, then record it."""
    removed = []
    for item in _rpc(client, "corpora_corpus_upload_sweep", p_limit=limit):
        response = client.delete(f"/storage/v1/object/{BUCKET}/{item['object_path']}")
        if response.is_success or response.status_code in (400, 404):
            removed.append(item["id"])
    if removed:
        _rpc(client, "corpora_corpus_upload_removed", p_uploads=removed)
    return len(removed)


def _sweep_quietly(client: httpx.Client) -> None:
    # Cleanup piggybacks on new uploads; a failed sweep never blocks the caller.
    try:
        sweep(client)
    except (HTTPException, httpx.HTTPError, KeyError, TypeError, ValueError):
        logger.warning("Corpus upload sweep failed", extra={"event": "corpus_upload.sweep"})


class StoredUploadVerdict(BaseModel):
    """Core's preflight verdict for a stored upload."""

    upload_id: UUID
    filename: str
    valid: bool
    verification: Literal["unverified", "verified"] | None
    reasons: list[str]
    checks: dict[str, Any]


def preflight_upload(
    client: httpx.Client, owner: str, row: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run the preflight seam on a completed upload and record the outcome."""
    verdict = preflight_stored_upload(
        client, object_url(row), row["declared_bytes"], row["filename"]
    )
    if row["state"] == "uploaded" and row["verification"] is None:
        if verdict["valid"]:
            row = transition(client, owner, row["id"], "unverified")
        else:
            row = transition(client, owner, row["id"], "rejected", p_reason="preflight_failed")
    return row, verdict


@router.post("", status_code=201, response_model=UploadTicket)
def create_upload(body: UploadRequest, owner: Owner) -> UploadTicket:
    """Record an upload and return a signed URL for the client to PUT the archive to.

    Archives of up to 200 MB are accepted (Core's limits: 1.5 GB unpacked, 3,000
    files, 6,000,000 nodes). The URL accepts one upload; the record expires after
    24 hours unless it is consumed.
    """
    with backend() as client:
        require_bucket(client)
        _sweep_quietly(client)
        row = _rpc(
            client,
            "corpora_corpus_upload_create",
            p_owner=owner,
            p_filename=body.filename,
            p_bytes=body.size,
            p_sha256=body.sha256,
        )[0]
        route = f"/object/upload/sign/{BUCKET}/{row['object_path']}"
        relative = checked(client.post("/storage/v1" + route, json={})).json().get("url")
        if not isinstance(relative, str) or not relative.startswith(route + "?"):
            raise HTTPException(503, "Storage returned an invalid upload URL")
        return UploadTicket(
            **info(row).model_dump(),
            upload_url=str(client.base_url).rstrip("/") + "/storage/v1" + relative,
        )


@router.get("/{upload_id}", response_model=CorpusUpload)
def read_upload(upload_id: UUID, owner: Owner) -> CorpusUpload:
    with backend() as client:
        return info(get_upload(client, owner, upload_id))


@router.post("/{upload_id}/complete", response_model=CorpusUpload)
def complete_upload(upload_id: UUID, owner: Owner) -> CorpusUpload:
    """Check the stored object against the declared size and SHA-256.

    The object is streamed in chunks; it is never held in memory or on disk.
    A mismatch rejects the upload and deletes the object.
    """
    with backend() as client:
        row = get_upload(client, owner, upload_id)
        if row["state"] != "pending":
            if row["state"] == "expired":
                raise HTTPException(410, _ERRORS[410])
            return info(row)
        digest, size = hashlib.sha256(), 0
        with client.stream("GET", object_url(row)) as response:
            if response.status_code in (400, 404):
                raise HTTPException(409, "The archive has not been uploaded")
            checked(response)
            for chunk in response.iter_raw():
                size += len(chunk)
                if size > row["declared_bytes"]:
                    break
                digest.update(chunk)
        if size != row["declared_bytes"] or digest.hexdigest() != row["declared_sha256"]:
            reason = "size_mismatch" if size != row["declared_bytes"] else "sha256_mismatch"
            transition(client, owner, upload_id, "rejected", p_reason=reason)
            client.delete(object_url(row))
            raise HTTPException(422, "Upload does not match its declared size and SHA-256")
        return info(transition(client, owner, upload_id, "uploaded"))


@router.post("/{upload_id}/verified", response_model=CorpusUpload)
def report_verified(upload_id: UUID, owner: Owner) -> CorpusUpload:
    """Report that the archive passed a full Text-Fabric and Context-Fabric load.

    Full validation runs on the user's machine (corpora-cli or Core's reader). This
    marks a preflighted upload `verified`, also after it has been consumed.
    """
    with backend() as client:
        return info(transition(client, owner, upload_id, "verified"))
