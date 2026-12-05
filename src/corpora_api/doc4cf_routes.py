"""Authenticated report import and export for HTTP and MCP transports."""

import base64
import binascii
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from pydantic import BaseModel, ConfigDict, Field

from corpora_api.auth import current_user_id, require_user
from corpora_api.doc4cf_reports import Operation, generate
from corpora_api.doc4cf_store import Doc4cfReport, ReportStore
from corpora_api.tf_check import MAX_ARCHIVE_BYTES

router = APIRouter(prefix="/v1/doc4cf", tags=["doc4cf"])
store = ReportStore()
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


EncodedArchive = Annotated[str, Field(min_length=1, max_length=((MAX_ARCHIVE_BYTES + 2) // 3) * 4)]


class Doc4cfRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Operation
    archive_base64: EncodedArchive
    provider: str | None = None
    model: str | None = None
    context_key: Digest | None = None
    context_archive_base64: EncodedArchive | None = None


def _run(owner: str, request: Doc4cfRequest, key: str | None) -> Doc4cfReport:
    try:
        data = base64.b64decode(request.archive_base64, validate=True)
        context = (
            base64.b64decode(request.context_archive_base64, validate=True)
            if request.context_archive_base64
            else None
        )
    except (ValueError, binascii.Error) as error:
        raise HTTPException(422, "Expected base64-encoded archive data") from error
    return generate(
        store,
        owner,
        data,
        request.operation,
        request.provider,
        request.model,
        key,
        request.context_key,
        context,
    )


@router.post("/reports", response_model=Doc4cfReport)
def create_doc4cf_report(
    request: Doc4cfRequest,
    owner: Annotated[str, Depends(require_user)],
    provider_key: Annotated[str | None, Header(alias="X-AI-Api-Key")] = None,
) -> Doc4cfReport:
    """Import a TF ZIP and export the resulting Doc4CF artifacts as a ZIP."""
    return _run(owner, request, provider_key)


@router.get("/reports/{cache_key}", response_model=Doc4cfReport)
def read_doc4cf_report(
    cache_key: Digest, owner: Annotated[str, Depends(require_user)]
) -> Doc4cfReport:
    """Retrieve an immutable report owned by the signed-in user."""
    report = store.get(owner, cache_key)
    if report is None:
        raise HTTPException(404, "Doc4CF report not found")
    return report


def register_tools(server: FastMCP) -> None:
    def owner() -> str:
        user = current_user_id.get()
        if not user:
            raise ValueError("Use the signed-in /v1/doc4cf/mcp/ endpoint")
        return user

    @server.tool
    def create_corpus_report(request: Doc4cfRequest) -> Doc4cfReport:
        """Import a TF ZIP and export a private Doc4CF report."""
        return _run(owner(), request, get_http_headers().get("x-ai-api-key"))

    @server.tool
    def read_corpus_report(cache_key: Digest) -> Doc4cfReport:
        """Export a saved Doc4CF report for the current user."""
        return read_doc4cf_report(cache_key, owner())
