"""Authenticated report import and export for HTTP and MCP transports."""

import base64
import binascii
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from pydantic import BaseModel, ConfigDict, Field

from corpora_api.auth import current_user_id, require_user
from corpora_api.corpus_report_store import CorpusReport, ReportStore
from corpora_api.corpus_reports import Operation, generate
from corpora_api.tf_check import MAX_ARCHIVE_BYTES

router = APIRouter(prefix="/v1/corpus-reports", tags=["corpus-reports"])
store = ReportStore()
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


EncodedArchive = Annotated[str, Field(min_length=1, max_length=((MAX_ARCHIVE_BYTES + 2) // 3) * 4)]


class CorpusReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Operation
    archive_base64: EncodedArchive
    provider: str | None = None
    model: str | None = None
    context_key: Digest | None = None
    context_archive_base64: EncodedArchive | None = None


def _run(owner: str, request: CorpusReportRequest, key: str | None) -> CorpusReport:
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


def _read(owner: str, cache_key: str) -> CorpusReport:
    report = store.get(owner, cache_key)
    if report is None:
        raise HTTPException(404, "Report not found")
    return report


@router.post("", response_model=CorpusReport)
def create_corpus_report(
    request: CorpusReportRequest,
    owner: Annotated[str, Depends(require_user)],
    provider_key: Annotated[str | None, Header(alias="X-AI-Api-Key")] = None,
) -> CorpusReport:
    """Import a TF ZIP and export the resulting report artifacts as a ZIP."""
    return _run(owner, request, provider_key)


@router.get("/{cache_key}", response_model=CorpusReport)
def read_corpus_report(
    cache_key: Digest, owner: Annotated[str, Depends(require_user)]
) -> CorpusReport:
    """Retrieve an immutable report owned by the signed-in user."""
    return _read(owner, cache_key)


def register_tools(server: FastMCP) -> None:
    def owner() -> str:
        user = current_user_id.get()
        if not user:
            raise ValueError("Use the signed-in /v1/corpus-reports/mcp/ endpoint")
        return user

    @server.tool
    def create_corpus_report(request: CorpusReportRequest) -> CorpusReport:
        """Import a TF ZIP and export a private corpus report."""
        return _run(owner(), request, get_http_headers().get("x-ai-api-key"))

    @server.tool
    def read_corpus_report(cache_key: Digest) -> CorpusReport:
        """Export a saved corpus report for the current user."""
        return _read(owner(), cache_key)
