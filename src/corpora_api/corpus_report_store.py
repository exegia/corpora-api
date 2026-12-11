"""Persist and retrieve immutable, owner-scoped worker artifacts in PostgREST."""

import os
from contextlib import contextmanager
from uuid import uuid4

import httpx
from corpora_schema_types.doc4cf import Doc4cfReport
from fastapi import HTTPException


# The pinned corpora-core revision still generates this model under its old name.
# Replace with `from corpora_schema_types.corpus_reports import CorpusReport` at the pin bump.
class CorpusReport(Doc4cfReport):
    pass


class ReportStore:
    def __init__(self, client: httpx.Client | None = None):
        self.client = client or httpx.Client(timeout=30)

    def _request(self, method: str, *, route="doc4cf_reports", **kwargs):
        ref = os.getenv("PROJECT_REF")
        url = os.getenv("SUPABASE_URL") or (f"https://{ref}.supabase.co" if ref else "")
        key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        if not url or not key:
            raise HTTPException(503, "Report storage is unavailable")
        headers = {
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Prefer": "resolution=ignore-duplicates,return=minimal",
        }
        try:
            response = self.client.request(
                method, url.rstrip("/") + "/rest/v1/" + route, headers=headers, **kwargs
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise HTTPException(503, "Report storage is unavailable") from error
        return response

    @contextmanager
    def reserve(self, owner: str, key: str):
        lease = str(uuid4())
        claimed = self._request(
            "POST",
            route="rpc/claim_doc4cf_report",
            json={"p_owner": owner, "p_key": key, "p_lease": lease},
        ).json()
        if claimed is not True:
            raise HTTPException(
                409, "Report generation already in progress", headers={"Retry-After": "3"}
            )
        try:
            yield
        finally:
            self._request(
                "DELETE",
                route="doc4cf_leases",
                params={
                    "owner_id": f"eq.{owner}",
                    "cache_key": f"eq.{key}",
                    "lease": f"eq.{lease}",
                },
            )

    def get(self, owner: str, key: str) -> CorpusReport | None:
        rows = self._request(
            "GET",
            params={
                "owner_id": f"eq.{owner}",
                "cache_key": f"eq.{key}",
                "limit": "1",
                "select": "cache_key,source_digest,operation,archive_base64,validation_passed",
            },
        ).json()
        return CorpusReport.model_validate(rows[0]) if rows else None

    def save(self, owner: str, report: CorpusReport) -> CorpusReport:
        self._request(
            "POST",
            params={"on_conflict": "owner_id,cache_key"},
            json={"owner_id": owner, **report.model_dump()},
        )
        stored = self.get(owner, report.cache_key)
        if stored is None:
            raise HTTPException(503, "Report could not be retrieved")
        return stored
