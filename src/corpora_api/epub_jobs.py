"""Owner-scoped receipts for EPUB conversions performed on the client machine."""

import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from corpora_api.auth import require_user

router = APIRouter(prefix="/v1/sidecar/epub/jobs", tags=["sidecar"])
BUCKET = "epub-sidecar-bundles"
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Owner = Annotated[str, Depends(require_user)]
Phase = Literal["validating", "converting", "finalizing", "failed", "cancelled"]


class ConversionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_sha256: Digest
    repair: bool = False
    max_slots: int = Field(default=8_000_000, gt=0, le=2**63 - 1)


class Progress(BaseModel):
    status: Phase


class BundleInfo(BaseModel):
    sha256: Digest
    size: int = Field(gt=0, le=2**63 - 1)


class JobReceipt(ConversionInput):
    job_id: UUID
    status: Literal[
        "created",
        "validating",
        "converting",
        "finalizing",
        "uploading",
        "succeeded",
        "cancelled",
        "failed",
    ]
    bundle_sha256: Digest | None
    bundle_bytes: int | None


class UploadTicket(BaseModel):
    upload_id: UUID
    upload_url: str | None


class BundleDownload(BundleInfo):
    download_url: str


@contextmanager
def backend() -> Iterator[httpx.Client]:
    url = os.getenv("SUPABASE_URL")
    if not url and (ref := os.getenv("PROJECT_REF")):
        url = f"https://{ref}.supabase.co"
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        raise HTTPException(503, "Sidecar persistence is unavailable")
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    try:
        with httpx.Client(base_url=url, headers=headers, timeout=30, trust_env=False) as client:
            yield client
    except httpx.RequestError as error:
        raise HTTPException(503, "Sidecar persistence is unavailable") from error


def checked(response: httpx.Response) -> httpx.Response:
    if not response.is_success:
        if response.status_code in (404, 409) and response.request.url.path.endswith(
            "/rpc/epub_sidecar_transition"
        ):
            raise HTTPException(
                response.status_code,
                "Unknown job" if response.status_code == 404 else "Conflicting job update",
            )
        raise HTTPException(503, "Sidecar persistence request failed")
    return response


def get_job(client: httpx.Client, owner: str, job: UUID) -> dict[str, Any]:
    rows = checked(
        client.get(
            "/rest/v1/epub_sidecar_jobs",
            params={
                "owner_id": f"eq.{UUID(owner)}",
                "job_id": f"eq.{job}",
            },
        )
    ).json()
    if not rows:
        raise HTTPException(404, "Unknown job")
    return rows[0]


def transition(client: httpx.Client, owner: str, job: UUID, status: str, **args: Any):
    return checked(
        client.post(
            "/rest/v1/rpc/epub_sidecar_transition",
            json={
                "p_owner": owner,
                "p_job": str(job),
                "p_status": status,
                **args,
            },
        )
    ).json()[0]


def object_path(row: dict[str, Any]) -> str:
    return f"{BUCKET}/{row['owner_id']}/{row['job_id']}/{row['upload_id']}.zip"


def require_private_bucket(client: httpx.Client) -> None:
    bucket = checked(client.get(f"/storage/v1/bucket/{BUCKET}")).json()
    if bucket.get("id") != BUCKET or bucket.get("public") is not False:
        raise HTTPException(503, "EPUB bundle storage must be private")


def signed_url(client: httpx.Client, row: dict[str, Any], *, upload: bool) -> str | None:
    require_private_bucket(client)
    path = object_path(row)
    route = f"/object/upload/sign/{path}" if upload else f"/object/sign/{path}"
    reply = client.post("/storage/v1" + route, json={} if upload else {"expiresIn": 300})
    if upload and reply.status_code in (400, 409) and reply.json().get("error") == "Duplicate":
        # A previous transfer reached Storage. Complete against those exact bytes.
        return None
    checked(reply)
    relative = reply.json()["url" if upload else "signedURL"]
    if not isinstance(relative, str) or not relative.startswith(route + "?"):
        raise HTTPException(503, "Storage returned an invalid ticket")
    return str(client.base_url).rstrip("/") + "/storage/v1" + relative


@router.put("/{job}", response_model=JobReceipt)
def register(job: UUID, body: ConversionInput, owner: Owner):
    with backend() as client:
        checked(
            client.post(
                "/rest/v1/epub_sidecar_jobs",
                params={"on_conflict": "owner_id,job_id"},
                headers={"Prefer": "resolution=ignore-duplicates,return=minimal"},
                json={"owner_id": owner, "job_id": str(job), **body.model_dump()},
            )
        )
        row = get_job(client, owner, job)
        if any(row[k] != v for k, v in body.model_dump().items()):
            raise HTTPException(409, "Job ID is already bound to different input or options")
        return receipt(row)


def receipt(row: dict[str, Any]) -> JobReceipt:
    return JobReceipt(
        **{k: row[k] for k in JobReceipt.model_fields if k != "job_id"}, job_id=UUID(row["job_id"])
    )


@router.get("/{job}", response_model=JobReceipt)
def read_status(job: UUID, owner: Owner):
    with backend() as client:
        return receipt(get_job(client, owner, job))


@router.put("/{job}/progress", response_model=JobReceipt)
def report(job: UUID, body: Progress, owner: Owner):
    with backend() as client:
        return receipt(transition(client, owner, job, body.status))


@router.post("/{job}/uploads", response_model=UploadTicket)
def prepare_upload(job: UUID, body: BundleInfo, owner: Owner):
    with backend() as client:
        row = transition(client, owner, job, "uploading", p_digest=body.sha256, p_bytes=body.size)
        return UploadTicket(
            upload_id=row["upload_id"],
            upload_url=None
            if row["status"] == "succeeded"
            else signed_url(client, row, upload=True),
        )


@router.put("/{job}/uploads/{upload}/complete", response_model=JobReceipt)
def complete(job: UUID, upload: UUID, owner: Owner):
    with backend() as client:
        row = get_job(client, owner, job)
        if str(upload) != row["upload_id"]:
            raise HTTPException(409, "Stale upload")
        if row["status"] == "succeeded":
            return receipt(row)
        require_private_bucket(client)
        path = "/storage/v1/object/" + object_path(row)
        digest = hashlib.sha256()
        size = 0
        with client.stream("GET", path) as response:
            if response.status_code in (400, 404):
                raise HTTPException(409, "Bundle upload is missing")
            checked(response)
            for chunk in response.iter_raw():
                size += len(chunk)
                if size > row["bundle_bytes"]:
                    break
                digest.update(chunk)
        if size != row["bundle_bytes"] or digest.hexdigest() != row["bundle_sha256"]:
            # Rotate the immutable key before deleting the corrupt object. A retry uses a new URL.
            transition(client, owner, job, "discard_corrupt_upload", p_upload=str(upload))
            checked(client.delete(path))
            raise HTTPException(409, "Bundle integrity check failed; request a fresh upload")
        return receipt(transition(client, owner, job, "succeeded", p_upload=str(upload)))


@router.get("/{job}/bundle", response_model=BundleDownload)
def download(job: UUID, owner: Owner):
    with backend() as client:
        row = get_job(client, owner, job)
        if row["status"] != "succeeded":
            raise HTTPException(409, "Bundle is not ready")
        return BundleDownload(
            download_url=signed_url(client, row, upload=False),
            sha256=row["bundle_sha256"],
            size=row["bundle_bytes"],
        )
