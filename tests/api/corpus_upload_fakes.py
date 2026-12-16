"""In-memory stand-in for the corpus upload records and bucket (corpora-data)."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, unquote
from uuid import uuid4

import httpx

BUCKET = "corpus-uploads"
SHA = "a" * 64
OTYPE = "@node\n@valueType=str\n\n1-3\tword\n4\tsentence\n"


def built_corpus(
    members: dict[str, str | bytes] | None = None, *, drop: tuple[str, ...] = ()
) -> bytes:
    """A synthetic `.corpus` laid out as Core's `pack_archive` writes it.

    `corpora/` holds the Text-Fabric features and one compiled cache, beside
    `manifest.yml` (`CorpusManifest`) and `history.yml`. `members` replaces or adds
    files and `drop` removes them, both by path.
    """
    files: dict[str, str | bytes] = {
        "corpora/otype.tf": OTYPE,
        "corpora/text.tf": "@node\n@valueType=str\n\nOne\ntwo\nthree\n",
        "corpora/.cfr/cache/corpus.0123.cfr": b"compiled cache",
        "manifest.yml": (
            "format: corpus\nname: notes\ndocument_type: document\n"
            "document_type_version: '1.0'\nslot_type: word\nlanguage: null\n"
            f"licence: null\nsource_format: markdown\nsource_sha256: {SHA}\n"
            f"tei_sha256: {SHA}\ntools:\n  corpora-tei-to-tf: 0.0.0\n"
        ),
        "history.yml": (
            f"- action: built\n  at: '2026-12-16T12:00:00Z'\n  tei_sha256: {SHA}\n"
            "  tei_edited: false\n"
        ),
    }
    files.update(members or {})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, data in files.items():
            if path not in drop:
                archive.writestr(path, data)
    return buffer.getvalue()


def raw_tf_zip() -> bytes:
    """A synthetic raw Text-Fabric `.zip`: one `otype.tf`, no manifest or history."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("dataset/tf/otype.tf", OTYPE)
        archive.writestr("dataset/tf/text.tf", "@node\n\nOne\n")
    return buffer.getvalue()


STATUS = {"PT404": 404, "PT409": 409, "PT410": 410, "PT429": 429, "PT400": 400}


class FakeUploads:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.objects: dict[str, bytes] = {}
        self.bucket: dict[str, Any] = {
            "id": BUCKET,
            "public": False,
            "file_size_limit": 200_000_000,
        }
        self.requests: list[str] = []
        self.ranges: list[tuple[int, int]] = []

    def add(
        self,
        owner: str,
        data: bytes,
        *,
        filename: str = "tiny.corpus",
        state: str = "pending",
        stored: bool = True,
        **extra: Any,
    ) -> dict[str, Any]:
        upload = str(uuid4())
        fmt = "zip" if filename.lower().endswith(".zip") else "corpus"
        now = datetime.now(UTC)
        row = {
            "id": upload,
            "owner_id": owner,
            "filename": filename,
            "format": fmt,
            "object_path": f"{owner}/{upload}.{fmt}",
            "declared_bytes": len(data),
            "declared_sha256": hashlib.sha256(data).hexdigest(),
            "state": state,
            "verification": None,
            "rejection": None,
            "consumed_operation": None,
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
            "expires_at": (now + timedelta(hours=24)).isoformat(),
            "object_removed_at": None,
            **extra,
        }
        self.rows[upload] = row
        if stored:
            self.objects[row["object_path"]] = data
        return row

    @contextmanager
    def backend(self) -> Iterator[httpx.Client]:
        with httpx.Client(
            base_url="https://db.test", transport=httpx.MockTransport(self.handle)
        ) as client:
            yield client

    def _error(self, code: str) -> httpx.Response:
        return httpx.Response(STATUS[code], json={"code": code, "message": code})

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        self.requests.append(f"{request.method} {path}")
        if path == f"/storage/v1/bucket/{BUCKET}":
            return httpx.Response(200, json=self.bucket)
        if path.startswith("/storage/v1/object/upload/sign/"):
            name = path.removeprefix(f"/storage/v1/object/upload/sign/{BUCKET}/")
            if name in self.objects:
                return httpx.Response(400, json={"statusCode": "409", "error": "Duplicate"})
            return httpx.Response(
                200,
                json={"url": f"/object/upload/sign/{BUCKET}/{name}?token=signed", "token": "t"},
            )
        if path.startswith(f"/storage/v1/object/{BUCKET}/"):
            name = path.removeprefix(f"/storage/v1/object/{BUCKET}/")
            if request.method == "DELETE":
                return httpx.Response(200 if self.objects.pop(name, None) is not None else 400)
            if name not in self.objects:
                return httpx.Response(400, json={"statusCode": "404", "error": "not_found"})
            data = self.objects[name]
            if "range" in request.headers:
                start, end = request.headers["range"].removeprefix("bytes=").split("-")
                self.ranges.append((int(start), int(end)))
                return httpx.Response(
                    206,
                    headers={"content-range": f"bytes {start}-{end}/{len(data)}"},
                    content=data[int(start) : int(end) + 1],
                )
            return httpx.Response(200, stream=httpx.ByteStream(data))
        if path == "/rest/v1/corpus_uploads":
            query = parse_qs(request.url.query.decode())
            owner, upload = query["owner_id"][0][3:], query["id"][0][3:]
            row = self.rows.get(upload)
            return httpx.Response(200, json=[row] if row and row["owner_id"] == owner else [])
        if path.startswith("/rest/v1/rpc/"):
            return self.rpc(path.removeprefix("/rest/v1/rpc/"), json.loads(request.content))
        return httpx.Response(500)

    def rpc(self, name: str, args: dict[str, Any]) -> httpx.Response:
        if name == "corpora_corpus_upload_create":
            open_now = [
                r
                for r in self.rows.values()
                if r["owner_id"] == args["p_owner"] and r["state"] in ("pending", "uploaded")
            ]
            if len(open_now) >= 10:
                return self._error("PT429")
            row = self.add(args["p_owner"], b"", filename=args["p_filename"], stored=False)
            row["declared_bytes"], row["declared_sha256"] = args["p_bytes"], args["p_sha256"]
            return httpx.Response(200, json=[row])
        if name == "corpora_corpus_upload_transition":
            row = self.rows.get(args["p_upload"])
            if row is None or row["owner_id"] != args["p_owner"]:
                return self._error("PT404")
            state = args["p_state"]
            if state in (row["state"], row["verification"]):
                return httpx.Response(200, json=[row])
            if state == "verified" and row["verification"] == "unverified":
                if row["state"] not in ("uploaded", "consumed"):
                    return self._error("PT410")
                row["verification"] = "verified"
                return httpx.Response(200, json=[row])
            if row["state"] in ("expired", "consumed", "rejected"):
                return self._error("PT410")
            if state == "unverified" and row["state"] == "uploaded" and not row["verification"]:
                row["verification"] = "unverified"
                return httpx.Response(200, json=[row])
            allowed = {("pending", "uploaded"), ("pending", "rejected"), ("uploaded", "rejected")}
            if state == "consumed" and row["state"] == "uploaded" and row["verification"]:
                allowed.add(("uploaded", "consumed"))
            if state == "rejected" and row["verification"]:
                return self._error("PT409")
            if (row["state"], state) not in allowed:
                return self._error("PT409")
            row["state"] = state
            row["rejection"] = args.get("p_reason")
            row["consumed_operation"] = args.get("p_operation")
            return httpx.Response(200, json=[row])
        if name == "corpora_corpus_upload_sweep":
            claimed = [
                {"id": r["id"], "object_path": r["object_path"]}
                for r in self.rows.values()
                if r["state"] in ("rejected", "consumed", "expired")
                and r["object_removed_at"] is None
            ]
            return httpx.Response(200, json=claimed[: args["p_limit"]])
        if name == "corpora_corpus_upload_removed":
            for upload in args["p_uploads"]:
                self.rows[upload]["object_removed_at"] = datetime.now(UTC).isoformat()
            return httpx.Response(200, json=len(args["p_uploads"]))
        return httpx.Response(404)
