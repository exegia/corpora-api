"""Publish a staged draft revision and its attributed change receipt together."""

import base64
import hashlib
from typing import Any
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException

from corpora_api.corpus_process import CorpusProcessError, run_corpus
from corpora_api.drafts import DraftHead, DraftStore
from corpora_api.models import AIApplyResponse
from corpora_api.thread_store import ThreadStore


class SuggestionService:
    def __init__(self, drafts: DraftStore, threads: ThreadStore):
        self.drafts = drafts
        self.threads = threads

    def _draft(self, owner: str, corpus: str) -> DraftHead:
        if not corpus.startswith("draft:"):
            raise HTTPException(404, "Working draft not found")
        return self.drafts.resolve(owner, corpus.removeprefix("draft:"))

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url, headers = self.drafts._config()
        try:
            return self.drafts.client.request(method, url + path, headers=headers, **kwargs)
        except httpx.HTTPError as error:
            raise HTTPException(503, "Suggestion storage is unavailable") from error

    @staticmethod
    def _json(response: httpx.Response):
        try:
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise HTTPException(503, "Suggestion storage is unavailable") from error

    def changes(self, owner: str, corpus: str, limit: int, offset: int, node_id: int | None):
        head = self._draft(owner, corpus)
        rows = self._json(
            self._request(
                "POST",
                "/rest/v1/rpc/corpora_draft_changes",
                json={
                    "p_owner": owner,
                    "p_document": str(head.document_id),
                    "p_limit": limit + 1,
                    "p_offset": offset,
                    "p_node": node_id,
                },
            )
        )
        return {
            "corpus": corpus,
            "entries": rows[:limit],
            "next_offset": offset + limit if len(rows) > limit else None,
        }

    def _discard(self, head: DraftHead):
        # An attempt owns this unique object. Cleanup cannot change the transaction result.
        try:
            self._request("DELETE", f"/storage/v1/object/{head.bucket}/{head.object_key}")
        except HTTPException:
            pass

    def apply(self, owner: str, suggestion_id: str):
        try:
            thread_id, local_id = suggestion_id.split(":")
            if f"{UUID(thread_id)}:{UUID(local_id)}" != suggestion_id:
                raise ValueError("Invalid suggestion ID")
        except ValueError as error:
            raise HTTPException(404, "Suggestion not found") from error
        record = self.threads.get(owner, thread_id)
        matches = (
            [item for item in record.data.suggestions if item.suggestion.id == suggestion_id]
            if record
            else []
        )
        if record is None or len(matches) != 1:
            raise HTTPException(404, "Suggestion not found")
        item = matches[0]
        proposal = item.suggestion
        head = self._draft(owner, record.corpus)
        params = {
            "owner": "eq." + owner,
            "document_id": f"eq.{head.document_id}",
            "suggestion_id": "eq." + suggestion_id,
            "select": "receipt",
        }
        receipts = self._json(self._request("GET", "/rest/v1/corpus_ai_applies", params=params))
        if receipts:
            return AIApplyResponse.model_validate(receipts[0]["receipt"])
        if head.state != "draft":
            raise HTTPException(423, "Working draft is locked")
        if proposal.status != "pending":
            raise HTTPException(409, "Suggestion is no longer pending")
        if proposal.scope.level == "corpus":
            raise HTTPException(428, "Corpus-wide changes require confirmed scope")
        section = next(s for s in record.data.thread.sections if s.id == item.section_id)
        operation, revision = str(uuid4()), str(uuid4())
        try:
            edited = run_corpus(
                self.drafts._download(head),
                "apply_suggestion",
                suggestion=proposal.model_dump(mode="json"),
                section=section.scope.model_dump(mode="json"),
                version=head.version,
                previous_revision=str(head.revision),
                revision=revision,
                operation_id=operation,
                owner=owner,
            )
        except CorpusProcessError as error:
            status = {"stale": 409, "version": 409, "unavailable": 503, "too_large": 413}.get(
                error.kind, 422
            )
            raise HTTPException(status, "Suggestion could not be applied to this draft") from error
        data = base64.b64decode(edited["archive"], validate=True)
        candidate = self.drafts._head(
            {
                **head.model_dump(mode="json"),
                "revision": revision,
                "object_key": f"{owner}/ai/{head.document_id}/{revision}.corpus",
                "version": edited["version"],
                "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            },
            owner,
            str(head.document_id),
        )
        self.drafts.stage(candidate, data)
        response = self._request(
            "POST",
            "/rest/v1/rpc/corpora_apply_draft_suggestion",
            json={
                "p_owner": owner,
                "p_document": str(head.document_id),
                "p_thread": thread_id,
                "p_suggestion": suggestion_id,
                "p_base": str(head.revision),
                "p_thread_revision": record.revision,
                "p_revision": revision,
                "p_digest": candidate.digest,
                "p_version": candidate.version,
                "p_operation": operation,
            },
        )
        if response.is_error:
            try:
                detail = response.json()
            except ValueError:
                detail = {}
            # A PostgreSQL exception proves rollback. A lost gateway response does not.
            if isinstance(detail, dict) and detail.get("code") == "P0001":
                self._discard(candidate)
                status = {
                    "AI_LOCKED": 423,
                    "AI_CONFLICT": 409,
                    "AI_NOT_FOUND": 404,
                    "AI_INVALID": 422,
                    "AI_CONFIRM": 428,
                }.get(detail.get("message"), 503)
                raise HTTPException(status, "Suggestion transaction failed")
        receipt = AIApplyResponse.model_validate(self._json(response))
        if receipt.operation_id != operation:
            self._discard(candidate)
        return receipt
