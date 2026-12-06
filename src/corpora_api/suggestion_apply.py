"""Publish a staged draft revision and its attributed change receipt together."""

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException

from corpora_api.corpus_process import CorpusProcessError, run_corpus
from corpora_api.drafts import DraftHead, DraftStore
from corpora_api.models import (
    AIApplyResponse,
    AIChatDiffRow,
    AINodeScope,
    AIThreadSuggestionData,
    AIUndoResponse,
)
from corpora_api.thread_store import ThreadRecord, ThreadStore
from corpora_api.threads import suggestion_thread


@dataclass
class DraftMutation:
    head: DraftHead
    record: ThreadRecord
    proposal: AIThreadSuggestionData
    section: AINodeScope
    original: dict | None

    @property
    def undo(self) -> bool:
        return self.original is not None

    @property
    def key(self) -> str:
        if self.original:
            return "undo:" + self.original["receipt"]["operation_id"]
        return self.proposal.id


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

    def _load(self, owner: str, target: str, undo: bool) -> DraftMutation:
        original = None
        suggestion_id = target
        if undo:
            try:
                change_id = str(UUID(target))
            except ValueError as error:
                raise HTTPException(404, "Change not found") from error
            original = self._json(
                self._request(
                    "POST",
                    "/rest/v1/rpc/corpora_find_applied_change",
                    json={"p_owner": owner, "p_change": change_id},
                )
            )
            if not original:
                raise HTTPException(404, "Change not found")
            suggestion_id = original["suggestion_id"]
        record = self.threads.get(owner, suggestion_thread(suggestion_id))
        if record is None:
            raise HTTPException(404, "Suggestion not found")
        matches = [item for item in record.data.suggestions if item.suggestion.id == suggestion_id]
        if len(matches) != 1:
            raise HTTPException(404, "Suggestion not found")
        item = matches[0]
        head = self._draft(owner, record.corpus)
        section = next(s for s in record.data.thread.sections if s.id == item.section_id)
        if original and (
            original["owner"] != owner or original["document_id"] != str(head.document_id)
        ):
            raise HTTPException(404, "Change not found")
        return DraftMutation(head, record, item.suggestion, section.scope, original)

    def _receipt(self, owner: str, mutation: DraftMutation):
        params = {
            "owner": "eq." + owner,
            "document_id": f"eq.{mutation.head.document_id}",
            "suggestion_id": "eq." + mutation.key,
            "select": "receipt",
        }
        rows = self._json(self._request("GET", "/rest/v1/corpus_ai_applies", params=params))
        return AIApplyResponse.model_validate(rows[0]["receipt"]) if rows else None

    @staticmethod
    def _plan(mutation: DraftMutation):
        head, proposal, original = mutation.head, mutation.proposal, mutation.original
        if head.state != "draft":
            raise HTTPException(423, "Working draft is locked")
        if proposal.scope != mutation.section:
            raise HTTPException(409, "Suggestion scope has changed")
        if original is None:
            if proposal.status != "pending":
                raise HTTPException(409, "Suggestion is no longer pending")
            return proposal
        if proposal.status != "applied" or original["revision"] != str(head.revision):
            raise HTTPException(409, "Draft moved since this change was applied")
        entries = original["receipt"]["changes"]
        scope = proposal.scope.model_copy(update={"version": head.version})
        return proposal.model_copy(
            update={
                "id": mutation.key,
                "scope": scope,
                "status": "pending",
                "target_node": entries[0]["node_id"],
                "base_version": head.version,
                "diff": [
                    AIChatDiffRow(field=e["field"], old=e["new_value"], new=e["previous_value"])
                    for e in entries
                ],
            }
        )

    def _worker(self, mutation: DraftMutation, proposal: AIThreadSuggestionData, op: str, **kwargs):
        try:
            return run_corpus(
                self.drafts._download(mutation.head),
                op,
                suggestion=proposal.model_dump(mode="json"),
                section=proposal.scope.model_dump(mode="json"),
                version=mutation.head.version,
                **kwargs,
            )
        except CorpusProcessError as error:
            status = {"stale": 409, "version": 409, "unavailable": 503, "too_large": 413}.get(
                error.kind, 422
            )
            raise HTTPException(status, "Suggestion cannot be applied to this draft") from error

    def _preview(self, mutation: DraftMutation):
        proposal = self._plan(mutation)
        if proposal.scope.level != "corpus":
            raise HTTPException(422, "Only corpus-wide changes require confirmation")
        sample = self._worker(mutation, proposal, "preview_suggestion")
        preview = {
            "action": "undo" if mutation.undo else "apply",
            "suggestion_id": mutation.proposal.id,
            "corpus": mutation.head.corpus,
            "revision": str(mutation.head.revision),
            "version": mutation.head.version,
            "thread_revision": mutation.record.revision,
            "target_node": proposal.target_node,
            "diff": [field.model_dump() for field in proposal.diff],
            **sample,
        }
        digest = hashlib.sha256(
            json.dumps(preview, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return {**preview, "preview_id": digest}

    def preview(self, owner: str, target: str, undo: bool):
        return self._preview(self._load(owner, target, undo))

    def confirm(self, owner: str, target: str, undo: bool, preview_id: str):
        mutation = self._load(owner, target, undo)
        preview = self._preview(mutation)
        if not secrets.compare_digest(preview_id, preview["preview_id"]):
            raise HTTPException(409, "Review the current preview before confirming")
        token = secrets.token_urlsafe(32)
        expires = datetime.now(UTC) + timedelta(minutes=5)
        url, headers = self.drafts._config()
        body = self._binding(owner, mutation)
        body.update(
            token_hash=hashlib.sha256(token.encode()).hexdigest(), expires_at=expires.isoformat()
        )
        try:
            response = self.drafts.client.post(
                url + "/rest/v1/corpus_ai_confirmations",
                params={"on_conflict": "document_id,owner,suggestion_id,undo"},
                headers={**headers, "Prefer": "resolution=merge-duplicates"},
                json=body,
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise HTTPException(503, "Confirmation storage unavailable") from error
        return {"confirmation_token": token, "expires_at": expires}

    @staticmethod
    def _binding(owner: str, mutation: DraftMutation):
        return {
            "owner": owner,
            "document_id": str(mutation.head.document_id),
            "suggestion_id": mutation.proposal.id,
            "revision": str(mutation.head.revision),
            "thread_revision": mutation.record.revision,
            "undo": mutation.undo,
        }

    def _proof(self, owner: str, mutation: DraftMutation, token: str | None):
        if mutation.proposal.scope.level != "corpus":
            return None
        if not token:
            raise HTTPException(428, "Review and confirm the corpus-wide change")
        digest = hashlib.sha256(token.encode()).hexdigest()
        params = {k: "eq." + str(v).lower() for k, v in self._binding(owner, mutation).items()}
        params.update(
            token_hash="eq." + digest,
            expires_at="gt." + datetime.now(UTC).isoformat(),
            select="revision",
        )
        if not self._json(self._request("GET", "/rest/v1/corpus_ai_confirmations", params=params)):
            raise HTTPException(428, "Confirmation has expired or does not match this change")
        return digest

    def apply(self, owner: str, target: str, token: str | None = None):
        return self._commit(owner, self._load(owner, target, False), token)

    def undo(self, owner: str, target: str, token: str | None = None):
        mutation = self._load(owner, target, True)
        change_id = str(UUID(target))
        receipt = self._commit(owner, mutation, token)
        selected = next(entry for entry in receipt.changes if entry.reverts == change_id)
        return AIUndoResponse(
            reverted_change_id=change_id,
            revert=selected,
            operation_id=receipt.operation_id,
            reverts=receipt.changes,
        )

    def _commit(self, owner: str, mutation: DraftMutation, token: str | None):
        stored = self._receipt(owner, mutation)
        if stored is not None:
            return stored
        try:
            proposal = self._plan(mutation)
            proof = self._proof(owner, mutation, token)
        except HTTPException as error:
            # A concurrent commit can consume the token between the two reads.
            if error.status_code in (409, 428):
                stored = self._receipt(owner, mutation)
                if stored is not None:
                    return stored
            raise
        record, head = mutation.record, mutation.head
        operation, revision = str(uuid4()), str(uuid4())
        edited = self._worker(
            mutation,
            proposal,
            "apply_suggestion",
            previous_revision=str(head.revision),
            revision=revision,
            operation_id=operation,
            owner=owner,
        )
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
            "/rest/v1/rpc/corpora_commit_draft_change",
            json={
                "p_owner": owner,
                "p_document": str(head.document_id),
                "p_thread": record.id,
                "p_suggestion": mutation.proposal.id,
                "p_base": str(head.revision),
                "p_thread_revision": record.revision,
                "p_revision": revision,
                "p_digest": candidate.digest,
                "p_version": candidate.version,
                "p_operation": operation,
                "p_undo": mutation.undo,
                "p_confirmation": proof,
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
