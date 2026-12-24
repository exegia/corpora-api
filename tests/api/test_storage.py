"""Owner-scoped corpus reads through the existing Supabase Storage API."""

from __future__ import annotations

import io
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cfabric import Fabric as ContextFabric
from fastapi.testclient import TestClient
from tf.fabric import Fabric

from corpora_api import app as app_module
from corpora_api.app import app
from corpora_api.auth import UserAuthError
from corpora_api.conversion_artifacts import ConversionArtifactStore
from corpora_api.storage import (
    CorpusStorage,
    HubCorpusStorage,
    StorageError,
    StoredCorpusNotFound,
    SupabaseCorpusStorage,
)

ALICE = "b9a94f14-dfc2-4699-ab8c-77378136f2b4"
BOB = "477db53d-74f4-4ae4-8c51-5f1d2282821d"


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    objects = {
        f"{ALICE}/first.corpus": b"PK\x03\x04alice archive",
        f"{ALICE}/second.cusx": b"PK\x03\x04another archive",
        f"{ALICE}/notes.txt": b"not an archive",
        f"{BOB}/private.corpus": b"PK\x03\x04bob archive",
    }

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer test-service-role-placeholder"
        assert request.headers["apikey"] == "test-service-role-placeholder"
        path = request.url.path
        if path == "/storage/v1/object/list/corpora" and request.method == "POST":
            params = json.loads(request.content)
            owner = params["prefix"]
            entries = [
                {"id": name, "name": name, "metadata": {"size": len(data)}}
                for key, data in objects.items()
                if key.startswith(f"{owner}/")
                for name in [key.removeprefix(f"{owner}/")]
            ]
            start = params["offset"]
            return httpx.Response(200, json=entries[start : start + params["limit"]])
        if path.startswith("/storage/v1/object/corpora/") and request.method == "GET":
            key = path.removeprefix("/storage/v1/object/corpora/")
            if key in objects:
                data = objects[key]
                range_header = request.headers.get("range")
                if range_header and range_header.startswith("bytes="):
                    start_s, end_s = range_header[6:].split("-", 1)
                    start, end = int(start_s), min(int(end_s), len(data) - 1)
                    return httpx.Response(
                        206,
                        headers={
                            "Content-Range": f"bytes {start}-{end}/{len(data)}",
                            "Content-Encoding": "identity",
                        },
                        content=data[start : end + 1],
                    )
                return httpx.Response(200, content=data)
            return httpx.Response(404)
        raise AssertionError(f"Unexpected storage call: {request.method} {path}")

    monkeypatch.setenv("SUPABASE_URL", "https://supabase.example.test")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "test-service-role-placeholder")
    monkeypatch.setenv("SUPABASE_STORAGE_BUCKET", "corpora")
    monkeypatch.setenv("CORPORA_API_TOKEN", "service-token-placeholder")
    transport = httpx.MockTransport(respond)
    storage = SupabaseCorpusStorage(httpx.Client(transport=transport))
    monkeypatch.setattr(app_module, "corpus_storage", storage)

    def verify(token: str) -> dict[str, str]:
        if token == "alice-token":
            return {"sub": ALICE}
        if token == "bob-token":
            return {"sub": BOB}
        raise UserAuthError("Invalid user token")

    monkeypatch.setattr(app_module, "verify_user_token", verify)
    monkeypatch.setattr(app_module, "ingest_session_active", lambda _: True)
    return objects


def headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("corpus", ["job:", "job:not-a-uuid"])
def test_ai_scope_rejects_invalid_job_ids_before_storage(store, monkeypatch, corpus):
    calls = []
    monkeypatch.setattr(
        app_module,
        "conversion_artifact_store",
        SimpleNamespace(fetch=lambda *args: calls.append(args)),
    )
    scope = {"corpus": corpus, "level": "word", "node_id": 1, "label": "word", "version": "1.0"}
    with TestClient(app) as client:
        result = client.post(
            "/v1/ai/validate", json={"scope": scope}, headers=headers("alice-token")
        )
        unsigned = client.post("/v1/ai/validate", json={"scope": scope})
    assert result.status_code == 422 and result.json() == {"detail": "Expected job:<UUID>"}
    assert unsigned.status_code == 401
    assert not calls


@pytest.mark.parametrize(
    "corpus", ["../mini", "alice/mini", "/tmp/mini", "https://host/mini", "mini\\file", " mini"]
)
def test_ai_scope_rejects_invalid_archive_ids_before_storage(store, monkeypatch, corpus):
    calls = []
    monkeypatch.setattr(
        app_module,
        "corpus_storage",
        SimpleNamespace(open_download=lambda *args: calls.append(args)),
    )
    scope = {"corpus": corpus, "level": "word", "node_id": 1, "label": "word", "version": "1.0"}
    with TestClient(app) as client:
        result = client.post(
            "/v1/ai/validate", json={"scope": scope}, headers=headers("alice-token")
        )
    assert result.status_code == 422
    assert result.json() == {"detail": "Expected a flat corpus archive ID, not a path or URL"}
    assert not calls


@pytest.mark.parametrize("failure", ["open", "stream"])
def test_ai_scope_storage_failure_is_sanitized_and_returns_503(store, monkeypatch, failure):
    closed = []

    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"partial"
            raise httpx.ReadError("sensitive upstream detail")

        def close(self):
            closed.append(True)

    def open_download(_owner, _name):
        if failure == "open":
            raise StorageError("sensitive upstream detail")
        return httpx.Response(200, stream=BrokenStream()), "first.corpus"

    monkeypatch.setattr(app_module, "corpus_storage", SimpleNamespace(open_download=open_download))
    scope = {"corpus": "first", "level": "word", "node_id": 1, "label": "word", "version": "1.0"}
    with TestClient(app) as client:
        result = client.post(
            "/v1/ai/validate", json={"scope": scope}, headers=headers("alice-token")
        )
    assert result.status_code == 503
    assert result.json() == {"detail": "Corpus storage is unavailable"}
    assert closed == ([True] if failure == "stream" else [])


def test_large_node_response_is_rejected_for_owned_archive(store, tmp_path):
    from cfabric import Fabric as ContextFabric
    from corpus_validate import validate_archive

    root = tmp_path / "tf"
    root.mkdir()
    assert Fabric(locations=str(root), silent="deep").save(
        nodeFeatures={
            "otype": {1: "word", 2: "book"},
            "book": {2: "Mini"},
            "text": {1: "x" * 2_400_000},
        },
        edgeFeatures={"oslots": {2: {1}}},
        metaData={
            "otype": {"valueType": "str"},
            "oslots": {"valueType": "str"},
            "book": {"valueType": "str"},
            "text": {"valueType": "str"},
            "otext": {
                "sectionTypes": "book",
                "sectionFeatures": "book",
                "fmt:text-orig-full": "{text}",
            },
        },
    )
    assert ContextFabric(locations=str(root), silent="deep").loadAll(silent="deep")
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.yml", "name: Mini\nversion: '1.0'\n")
        for path in root.rglob("*"):
            if path.is_file():
                archive.write(path, f"corpora/{path.relative_to(root)}")
    data = stream.getvalue()
    assert len(data) < 3_000_000
    assert validate_archive(data, "first.corpus")["valid"]
    store[f"{ALICE}/first.corpus"] = data
    with TestClient(app) as client:
        response = client.get("/v1/storage/first.corpus/nodes/1", headers=headers("alice-token"))
    assert response.status_code == 413
    assert len(response.content) < 1_000


def test_ai_scope_validation_uses_owned_real_archive(
    store: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tf"
    root.mkdir()
    assert Fabric(locations=str(root), silent="deep").save(
        nodeFeatures={
            "otype": {1: "word", 2: "word", 3: "book", 4: "book"},
            "book": {3: "Mini"},
            "text": {1: "A", 2: "B"},
        },
        edgeFeatures={"oslots": {3: {1}, 4: {2}}},
        metaData={
            "otype": {"valueType": "str"},
            "oslots": {"valueType": "str"},
            "book": {"valueType": "str"},
            "text": {"valueType": "str"},
            "otext": {
                "sectionTypes": "book",
                "sectionFeatures": "book",
                "fmt:text-orig-full": "{text}",
            },
        },
    )
    assert ContextFabric(locations=str(root), silent="deep").loadAll(silent="deep")
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("manifest.yml", "name: Mini\nversion: '1.0'\n")
        for path in root.rglob("*"):
            if path.is_file():
                archive.write(path, f"corpora/{path.relative_to(root)}")
    store[f"{ALICE}/first.corpus"] = stream.getvalue()
    job = "b85f991a-8aaf-4f48-b26e-a9ef63e6a7f4"
    downloads = []
    job_bytes = [stream.getvalue()]

    def conversion_backend(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/v1/conversion_jobs":
            assert request.url.params["id"] == f"eq.{job}"
            if request.url.params["owner"] != f"eq.{ALICE}":
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[
                    {
                        "id": job,
                        "owner": ALICE,
                        "status": "succeeded",
                        "result_key": f"conversion-jobs/{job}.corpus",
                        "validation": {"valid": True},
                    }
                ],
            )
        assert request.url.path == f"/storage/v1/object/jobs/conversion-jobs/{job}.corpus"
        downloads.append(True)
        return httpx.Response(200, content=job_bytes[0])

    monkeypatch.setenv("SUPABASE_JOBS_BUCKET", "jobs")
    monkeypatch.setattr(
        app_module,
        "conversion_artifact_store",
        ConversionArtifactStore(httpx.Client(transport=httpx.MockTransport(conversion_backend))),
    )
    scope = {"corpus": "first", "level": "word", "node_id": 1, "label": "word", "version": "1.0"}
    with TestClient(app) as client:
        providers = client.get("/v1/ai/providers", headers=headers("alice-token"))
        valid = client.post(
            "/v1/ai/validate", json={"scope": scope}, headers=headers("alice-token")
        )
        finding = client.post(
            "/v1/ai/validate",
            json={"scope": {**scope, "level": "section", "node_id": 4}},
            headers=headers("alice-token"),
        )
        foreign_finding = client.post(
            "/v1/ai/validate",
            json={"scope": {**scope, "level": "section", "node_id": 4}},
            headers=headers("bob-token"),
        )
        job_scope = {**scope, "corpus": "job:" + job}
        job_result = client.post(
            "/v1/ai/validate", json={"scope": job_scope}, headers=headers("alice-token")
        )
        foreign_job = client.post(
            "/v1/ai/validate", json={"scope": job_scope}, headers=headers("bob-token")
        )
        foreign = client.post(
            "/v1/ai/validate", json={"scope": scope}, headers=headers("bob-token")
        )
        stale = client.post(
            "/v1/ai/validate",
            json={"scope": {**scope, "version": "old"}},
            headers=headers("alice-token"),
        )
        unknown_node = client.post(
            "/v1/ai/validate",
            json={"scope": {**scope, "node_id": 2147483647}},
            headers=headers("alice-token"),
        )
        wrong_type = client.post(
            "/v1/ai/validate",
            json={"scope": {**scope, "node_type": "__nonexistent_type__"}},
            headers=headers("alice-token"),
        )
        wrong_level = client.post(
            "/v1/ai/validate",
            json={"scope": {**scope, "level": "section"}},
            headers=headers("alice-token"),
        )
        unauthorized = client.get("/v1/ai/providers")
        schema = client.get("/v1/openapi.json").json()
        job_bytes[0] = b"tampered after saved validation"
        tampered = client.post(
            "/v1/ai/validate", json={"scope": job_scope}, headers=headers("alice-token")
        )
    assert [item["id"] for item in providers.json()["providers"]] == [
        "anthropic",
        "openai",
        "google",
    ]
    assert providers.json()["gateway"] == "vercel-ai-gateway"
    assert valid.status_code == 200, valid.text
    assert valid.json() == {"corpus": "first", "version": "1.0", "checked_nodes": 1, "findings": []}
    assert job_result.status_code == 200, job_result.text
    assert job_result.json() == {
        "corpus": "job:" + job,
        "version": "1.0",
        "checked_nodes": 1,
        "findings": [],
    }
    assert tampered.status_code == 422
    assert tampered.json()["detail"] == "Conversion archive is invalid"
    assert foreign_job.status_code == 404 and downloads == [True, True]
    assert foreign_job.json() == {"detail": "Corpus not found"}
    assert finding.status_code == 200, finding.text
    located = finding.json()["findings"]
    assert len(located) == 1
    assert (located[0]["node_id"], located[0]["node_type"], located[0]["rule"]) == (
        4,
        "book",
        "FEATURE_MISSING",
    )
    assert located[0]["severity"] == "error" and not located[0]["fixable"]
    assert "book" in located[0]["message"]
    assert foreign_finding.status_code == 404 and "findings" not in foreign_finding.json()
    assert (foreign.status_code, stale.status_code, unauthorized.status_code) == (404, 409, 401)
    assert foreign.json() == {"detail": "Corpus not found"}
    assert stale.json()["code"] == "stale"
    assert unknown_node.status_code == 422
    assert unknown_node.json() == {"detail": "Unknown node 2147483647"}
    assert wrong_type.status_code == 422
    assert wrong_type.json() == {"detail": "Node 1 has type 'word', not '__nonexistent_type__'"}
    assert wrong_level.status_code == 422
    assert wrong_level.json() == {"detail": "A structural scope requires a non-slot node"}
    for path, method in (("/v1/ai/providers", "get"), ("/v1/ai/validate", "post")):
        assert schema["paths"][path][method]["security"] == [{"SupabaseUserJWT": []}]


def test_ai_range_accepts_node_ids_in_reading_order() -> None:
    from corpora_api.models import AIChatUnitRange, AIUnitRange

    assert AIUnitRange(start=5, end=4).model_dump() == {"start": 5, "end": 4}
    assert AIChatUnitRange(start=5, end=4).model_dump() == {"start": 5, "end": 4}


def test_ai_chat_preserves_authenticated_stub_and_stream_contract(store: dict[str, bytes]) -> None:
    scope = {"corpus": "first", "level": "word", "node_id": 1, "label": "word", "version": "1"}
    body = {"scope": scope, "message": "hello"}
    provider = {"X-AI-Provider": "openai", "X-AI-Api-Key": "test-key-placeholder"}
    with TestClient(app) as client:
        unauthorized = client.post("/v1/ai/chat", json=body, headers=provider)
        missing = client.post("/v1/ai/chat", json=body, headers=headers("alice-token"))
        stub = client.post("/v1/ai/chat", json=body, headers={**headers("alice-token"), **provider})
        reversed_range = client.post(
            "/v1/ai/chat",
            json={"scope": {**scope, "unit_range": {"start": 5, "end": 4}}, "message": "hello"},
            headers={**headers("alice-token"), **provider},
        )
        preflight = client.options(
            "/v1/ai/chat",
            headers={
                "Origin": "https://docs.exegia.co",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": (
                    "authorization,content-type,x-ai-provider,x-ai-api-key,x-ai-model"
                ),
            },
        )
        schema = client.get("/v1/openapi.json").json()
    assert unauthorized.status_code == 401
    assert missing.status_code == 422
    assert stub.status_code == 501
    assert "test-key-placeholder" not in stub.text
    assert reversed_range.status_code == 501
    assert preflight.status_code == 200
    operation = schema["paths"]["/v1/ai/chat"]["post"]
    assert operation["security"] == [{"SupabaseUserJWT": []}]
    assert {"403", "423", "501", "503"} <= operation["responses"].keys()
    event_schema = operation["responses"]["200"]["content"]["text/event-stream"]["schema"]
    names = [item["$ref"].rsplit("/", 1)[-1] for item in event_schema["anyOf"]]
    assert names == [
        f"AIChat{kind}Event" for kind in ("Token", "Tool", "Suggestion", "Done", "Error")
    ]
    assert all(name in schema["components"]["schemas"] for name in names)


def test_list_info_and_streamed_download_are_owner_scoped(store: dict[str, bytes]) -> None:
    with TestClient(app) as client:
        listed = client.get("/v1/storage", headers=headers("alice-token"))
        info = client.get("/v1/storage/first", headers=headers("alice-token"))
        download = client.get("/v1/storage/first.corpus/download", headers=headers("alice-token"))
        foreign = client.get("/v1/storage/private.corpus/download", headers=headers("alice-token"))
        bob = client.get("/v1/storage", headers=headers("bob-token"))
        schema = client.get("/v1/openapi.json").json()

    assert listed.status_code == 200
    assert listed.json() == [
        {
            "filename": "first.corpus",
            "size_bytes": len(store[f"{ALICE}/first.corpus"]),
            "repo_id": "corpora",
            "url": f"https://supabase.example.test/storage/v1/object/corpora/{ALICE}/first.corpus",
        },
        {
            "filename": "second.cusx",
            "size_bytes": len(store[f"{ALICE}/second.cusx"]),
            "repo_id": "corpora",
            "url": f"https://supabase.example.test/storage/v1/object/corpora/{ALICE}/second.cusx",
        },
    ]
    assert info.status_code == 200
    assert info.json() == listed.json()[0]
    assert download.status_code == 200
    assert download.content == store[f"{ALICE}/first.corpus"]
    assert download.headers["content-disposition"] == 'attachment; filename="first.corpus"'
    assert foreign.status_code == 404
    assert [item["filename"] for item in bob.json()] == ["private.corpus"]
    for path in ("/v1/storage", "/v1/storage/{filename}", "/v1/storage/{filename}/download"):
        assert schema["paths"][path]["get"]["security"] == [{"SupabaseUserJWT": []}]


def test_owned_detail_not_found_uses_real_archive(store: dict[str, bytes], tmp_path: Path) -> None:
    root = tmp_path / "tf"
    root.mkdir()
    assert Fabric(locations=str(root), silent="deep").save(
        nodeFeatures={"otype": {1: "word", 2: "book"}, "text": {1: "A"}, "book": {2: "Mini"}},
        edgeFeatures={"oslots": {2: {1}}},
        metaData={
            "otype": {"valueType": "str"},
            "oslots": {"valueType": "str"},
            "text": {"valueType": "str"},
            "book": {"valueType": "str"},
            "otext": {
                "sectionTypes": "book",
                "sectionFeatures": "book",
                "fmt:text-orig-full": "{text}",
            },
        },
    )
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in root.rglob("*"):
            if path.is_file():
                archive.write(path, f"corpora/{path.relative_to(root)}")
    store[f"{ALICE}/first.corpus"] = stream.getvalue()
    with TestClient(app) as client:
        node = client.get("/v1/storage/first/nodes/99", headers=headers("alice-token"))
        section = client.get(
            "/v1/storage/first/content", params={"ref": "missing"}, headers=headers("alice-token")
        )
    assert node.status_code == section.status_code == 404
    assert node.json() == {"detail": "Node 99 not found in first.corpus"}
    assert section.json() == {"detail": "Section reference 'missing' not found in first.corpus"}


def test_owned_detail_not_found_reports_only_requested_node_or_section(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, bytes]
) -> None:
    from corpora_api.corpus_process import CorpusProcessError

    def missing(data: bytes, operation: str, *, view: str, **params: object) -> dict[str, object]:
        assert data == store[f"{ALICE}/first.corpus"]
        assert operation == "view"
        if view == "node":
            raise CorpusProcessError("not_found", f"Node {params['node']} not found")
        ref = params.get("parent") if view == "sections" else params.get("ref")
        if ref == "unsafe":
            raise CorpusProcessError("not_found", "private worker information")
        raise CorpusProcessError("not_found", f"Section reference {ref!r} not found")

    monkeypatch.setattr("corpora_api.storage_detail.run_corpus", missing)
    with TestClient(app) as client:
        node = client.get("/v1/storage/first/nodes/99", headers=headers("alice-token"))
        section = client.get(
            "/v1/storage/first/sections",
            params={"parent": "missing"},
            headers=headers("alice-token"),
        )
        content = client.get(
            "/v1/storage/first/content", params={"ref": "missing"}, headers=headers("alice-token")
        )
        unsafe = client.get(
            "/v1/storage/first/content", params={"ref": "unsafe"}, headers=headers("alice-token")
        )
        foreign = client.get("/v1/storage/private.corpus/nodes/99", headers=headers("alice-token"))
    assert node.json() == {"detail": "Node 99 not found in first.corpus"}
    assert (
        section.json()
        == content.json()
        == {"detail": "Section reference 'missing' not found in first.corpus"}
    )
    assert unsafe.json() == {"detail": "Corpus detail is unavailable"}
    assert all(
        response.status_code == 404 for response in (node, section, content, unsafe, foreign)
    )
    assert "Node 99" not in foreign.json()["detail"]


def test_corpus_detail_reads_are_owner_scoped_and_documented(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, bytes]
) -> None:
    calls: list[tuple[str, str, str]] = []

    from corpora_api.corpus_process import CorpusProcessError

    def read_archive(
        data: bytes, operation: str, *, view: str, **params: object
    ) -> dict[str, object]:
        assert operation == "view"
        assert data == store[f"{ALICE}/first.corpus"]
        calls.append((ALICE, view, str(params.get("parent") or params.get("ref") or "")))
        if params.get("ref") == "missing":
            raise CorpusProcessError("not_found", "section missing")
        if params.get("fmt") == "corrupt":
            raise CorpusProcessError("invalid", "corrupt graph")
        if view == "manifest":
            return {"name": "first"}
        if view == "index":
            return {"toc": None, "sections": None, "node_types": []}
        if view == "sections":
            return {
                "parent": None,
                "levels": [],
                "items": [],
                "total": 0,
                "offset": 0,
                "limit": 50,
                "next_offset": None,
            }
        if view == "content":
            return {
                "ref": None,
                "format": "",
                "passages": [],
                "total": 0,
                "offset": 0,
                "limit": 50,
                "next_offset": None,
            }
        return {
            "node": 1,
            "otype": "word",
            "is_slot": True,
            "slot_type": "word",
            "first_slot": 1,
            "last_slot": 1,
            "section_ref": "Mini 1:1",
            "text": "Alpha",
            "features": {"word": "Alpha"},
            "annotation": None,
            "node_types": ["verse", "word"],
            "context": [],
            "occurrences": 1,
            "occurrences_in_section": 1,
        }

    monkeypatch.setattr("corpora_api.storage_detail.run_corpus", read_archive)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("manifest.yml", "name: first\n")
    store[f"{ALICE}/first.corpus"] = stream.getvalue()

    with TestClient(app) as client:
        manifest = client.get("/v1/storage/first.corpus/manifest", headers=headers("alice-token"))
        index = client.get("/v1/storage/first.corpus/index", headers=headers("alice-token"))
        sections = client.get("/v1/storage/first.corpus/sections", headers=headers("alice-token"))
        content = client.get("/v1/storage/first.corpus/content", headers=headers("alice-token"))
        node = client.get("/v1/storage/first.corpus/nodes/1", headers=headers("alice-token"))
        foreign = client.get("/v1/storage/private.corpus/manifest", headers=headers("alice-token"))
        missing_section = client.get(
            "/v1/storage/first.corpus/content?ref=missing", headers=headers("alice-token")
        )
        corrupt = client.get(
            "/v1/storage/first.corpus/content?fmt=corrupt", headers=headers("alice-token")
        )
        unauthorized = client.get("/v1/storage/first.corpus/manifest")
        schema = client.get("/v1/openapi.json").json()

    assert [response.status_code for response in (manifest, index, sections, content, node)] == [
        200,
        200,
        200,
        200,
        200,
    ]
    assert manifest.json() == {"name": "first"}
    assert node.json()["node"] == 1
    assert foreign.status_code == 404
    assert missing_section.status_code == 404
    assert corrupt.status_code == 422
    assert unauthorized.status_code == 401
    assert [call[1] for call in calls[:4]] == ["index", "sections", "content", "node"]
    for path in (
        "/v1/storage/{filename}/manifest",
        "/v1/storage/{filename}/index",
        "/v1/storage/{filename}/sections",
        "/v1/storage/{filename}/content",
        "/v1/storage/{filename}/nodes/{node}",
    ):
        assert schema["paths"][path]["get"]["security"] == [{"SupabaseUserJWT": []}]


def test_versions_read_real_archive_and_enforce_owner(store: dict[str, bytes]) -> None:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("manifest.yml", "name: Example\n")
        archive.writestr("history.yml", "versions:\n  - id: v1.0\n    current: true\n")
    store[f"{ALICE}/first.corpus"] = stream.getvalue()
    with TestClient(app) as client:
        versions = client.get("/v1/storage/first.corpus/versions", headers=headers("alice-token"))
        foreign = client.get("/v1/storage/first.corpus/versions", headers=headers("bob-token"))
        unauthorized = client.get("/v1/storage/first.corpus/versions")
        schema = client.get("/v1/openapi.json").json()
    assert versions.status_code == 200
    assert versions.json() == {"versions": [{"id": "v1.0", "current": True}]}
    assert foreign.status_code == 404
    assert unauthorized.status_code == 401
    assert schema["paths"]["/v1/storage/{filename}/versions"]["get"]["security"] == [
        {"SupabaseUserJWT": []}
    ]


def test_metadata_reads_use_bounded_ranges_on_large_archives(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, bytes]
) -> None:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("corpora/otype.tf", b"x" * 3_500_000)
        archive.writestr("manifest.yml", "name: BigBook\nversion: '2.0'\n")
        archive.writestr("history.yml", "- action: built\n  tei_edited: false\n")
    big = stream.getvalue()
    assert len(big) > 3_500_000
    store[f"{ALICE}/first.corpus"] = big
    full_gets: list[str] = []
    range_bytes = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal range_bytes
        path = request.url.path
        if path == "/storage/v1/object/list/corpora" and request.method == "POST":
            return httpx.Response(
                200, json=[{"id": "first", "name": "first.corpus", "metadata": {"size": len(big)}}]
            )
        if path == f"/storage/v1/object/corpora/{ALICE}/first.corpus":
            range_header = request.headers.get("range")
            if not range_header:
                full_gets.append(path)
                return httpx.Response(200, content=big)
            start_s, end_s = range_header[6:].split("-", 1)
            start, end = int(start_s), min(int(end_s), len(big) - 1)
            payload = big[start : end + 1]
            range_bytes += len(payload)
            return httpx.Response(
                206,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{len(big)}",
                    "Content-Encoding": "identity",
                },
                content=payload,
            )
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    monkeypatch.setattr(
        app_module,
        "corpus_storage",
        SupabaseCorpusStorage(httpx.Client(transport=httpx.MockTransport(respond))),
    )
    with TestClient(app) as client:
        manifest = client.get("/v1/storage/first.corpus/manifest", headers=headers("alice-token"))
        versions = client.get("/v1/storage/first.corpus/versions", headers=headers("alice-token"))
    assert manifest.status_code == 200
    assert manifest.json() == {"name": "BigBook", "version": "2.0"}
    assert versions.status_code == 200
    assert versions.json() == {"versions": [{"action": "built", "tei_edited": False}]}
    assert full_gets == []
    assert 0 < range_bytes < 256_000


def test_metadata_reads_handle_missing_malformed_and_oversized_entries(
    store: dict[str, bytes],
) -> None:
    def pack(entries: dict[str, str | bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, body in entries.items():
                archive.writestr(name, body)
        return buf.getvalue()

    with TestClient(app) as client:
        store[f"{ALICE}/first.corpus"] = pack({"manifest.yml": "name: Solo\nversion: '1.2'\n"})
        fallback = client.get("/v1/storage/first.corpus/versions", headers=headers("alice-token"))
        assert fallback.status_code == 200
        assert fallback.json()["versions"][0]["id"] == "packaged"
        assert fallback.json()["versions"][0]["label"] == "1.2"

        store[f"{ALICE}/first.corpus"] = pack({"corpora/otype.tf": "@node\n"})
        missing = client.get("/v1/storage/first.corpus/manifest", headers=headers("alice-token"))
        assert missing.status_code == 404

        store[f"{ALICE}/first.corpus"] = pack({"manifest.yml": "- not-a-mapping\n"})
        malformed = client.get("/v1/storage/first.corpus/manifest", headers=headers("alice-token"))
        assert malformed.status_code == 422

        store[f"{ALICE}/first.corpus"] = pack({"manifest.yml": "a: ["})
        bad_yaml = client.get("/v1/storage/first.corpus/manifest", headers=headers("alice-token"))
        assert bad_yaml.status_code == 422

        store[f"{ALICE}/first.corpus"] = pack({"manifest.yml": "x" * 1_100_000})
        oversized = client.get("/v1/storage/first.corpus/manifest", headers=headers("alice-token"))
        assert oversized.status_code == 413


def test_metadata_reads_reject_non_206_range_response(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, bytes]
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/storage/v1/object/list/corpora":
            return httpx.Response(
                200, json=[{"id": "first", "name": "first.corpus", "metadata": {"size": 100}}]
            )
        return httpx.Response(200, content=b"full-body-ignored-range")

    monkeypatch.setattr(
        app_module,
        "corpus_storage",
        SupabaseCorpusStorage(httpx.Client(transport=httpx.MockTransport(respond))),
    )
    with TestClient(app) as client:
        response = client.get("/v1/storage/first.corpus/manifest", headers=headers("alice-token"))
    assert response.status_code == 502


def test_corpus_detail_download_is_bounded(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, bytes]
) -> None:
    store[f"{ALICE}/first.corpus"] = b"x" * 3_000_001
    monkeypatch.setitem(
        sys.modules,
        "corpus_validate",
        SimpleNamespace(
            ArchiveReadNotFound=RuntimeError,
            ArchiveTooLarge=RuntimeError,
            read_archive=lambda *_args, **_kwargs: pytest.fail(
                "oversized bytes reached the reader"
            ),
        ),
    )
    with TestClient(app) as client:
        index_response = client.get(
            "/v1/storage/first.corpus/index", headers=headers("alice-token")
        )
        manifest_response = client.get(
            "/v1/storage/first.corpus/manifest", headers=headers("alice-token")
        )
    assert index_response.status_code == 413
    assert manifest_response.status_code == 422


def test_corpus_detail_stream_failure_maps_to_storage_error(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, bytes]
) -> None:
    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"partial archive"
            raise httpx.ReadError("connection closed")

        def close(self) -> None:
            pass

    response = httpx.Response(200, stream=BrokenStream())
    monkeypatch.setattr(
        app_module,
        "corpus_storage",
        SimpleNamespace(open_download=lambda _user_id, _filename: (response, "first.corpus")),
    )

    with TestClient(app) as client:
        result = client.get("/v1/storage/first.corpus/index", headers=headers("alice-token"))

    assert result.status_code == 502
    assert result.json() == {"detail": "Corpus storage request failed"}


def test_storage_requires_user_and_maps_missing_or_unavailable_store(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, bytes]
) -> None:
    with TestClient(app) as client:
        assert client.get("/v1/storage").status_code == 401
        service_request = client.get("/v1/storage", headers=headers("service-token-placeholder"))
        missing_archive = client.get("/v1/storage/absent.corpus", headers=headers("alice-token"))
        monkeypatch.delenv("SUPABASE_STORAGE_BUCKET")
        missing_config = client.get("/v1/storage", headers=headers("alice-token"))
    assert service_request.status_code == 401
    assert missing_archive.status_code == 404
    assert missing_config.status_code == 503
    assert "SUPABASE_STORAGE_BUCKET" in missing_config.json()["detail"]
    with pytest.raises(StoredCorpusNotFound):
        app_module.corpus_storage.info(ALICE, "../private.corpus")


def test_storage_paginates_and_maps_backend_failure(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, bytes]
) -> None:
    monkeypatch.setattr(SupabaseCorpusStorage, "_PAGE_SIZE", 2)
    with TestClient(app) as client:
        listed = client.get("/v1/storage", headers=headers("alice-token"))
    assert listed.status_code == 200
    assert len(listed.json()) == 2

    def unavailable(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    monkeypatch.setattr(
        app_module,
        "corpus_storage",
        SupabaseCorpusStorage(httpx.Client(transport=httpx.MockTransport(unavailable))),
    )
    with TestClient(app) as client:
        response = client.get("/v1/storage", headers=headers("alice-token"))
    assert response.status_code == 502


def test_hub_backend_reads_legacy_metadata_and_archive_bytes(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, bytes]
) -> None:
    archive = b"PK\x03\x04legacy dataset archive"
    repo_id = "philagora/corpora-archives"

    class FakeHubApi:
        def list_repo_tree(self, _repo_id: str, **_kwargs: object) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(path="first.corpus", size=len(archive)),
                SimpleNamespace(path="nested/hidden.corpus", size=len(archive)),
            ]

        def get_paths_info(self, _repo_id: str, **_kwargs: object) -> list[SimpleNamespace]:
            return [SimpleNamespace(path="first.corpus", size=len(archive))]

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/datasets/philagora/corpora-archives/resolve/main/first.corpus"
        assert request.headers["authorization"] == "Bearer test-hub-token-placeholder"
        return httpx.Response(200, content=archive)

    monkeypatch.setenv("STORAGE_BACKEND", "huggingface")
    monkeypatch.setenv("HF_STORAGE_REPO", repo_id)
    monkeypatch.setenv("HF_STORAGE_REPO_TYPE", "dataset")
    monkeypatch.setenv("HF_TOKEN", "test-hub-token-placeholder")
    transport = httpx.MockTransport(respond)
    hub = HubCorpusStorage(api=FakeHubApi(), client=httpx.Client(transport=transport))
    monkeypatch.setattr(app_module, "corpus_storage", CorpusStorage(hub=hub))
    with TestClient(app) as client:
        listed = client.get("/v1/storage", headers=headers("alice-token"))
        info = client.get("/v1/storage/first", headers=headers("alice-token"))
        download = client.get("/v1/storage/first.corpus/download", headers=headers("alice-token"))

    expected = {
        "filename": "first.corpus",
        "size_bytes": len(archive),
        "repo_id": repo_id,
        "url": f"https://huggingface.co/datasets/{repo_id}/resolve/main/first.corpus",
    }
    assert listed.status_code == info.status_code == download.status_code == 200
    assert listed.json() == [expected]
    assert info.json() == expected
    assert download.content == archive


def test_hub_metadata_transport_failures_map_to_bad_gateway(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, bytes]
) -> None:
    class UnavailableHubApi:
        def list_repo_tree(self, _repo_id: str, **_kwargs: object) -> list[SimpleNamespace]:
            raise httpx.ReadTimeout("Hub list timed out")

        def get_paths_info(self, _repo_id: str, **_kwargs: object) -> list[SimpleNamespace]:
            raise httpx.ConnectError("Hub metadata connection failed")

    monkeypatch.setenv("STORAGE_BACKEND", "huggingface")
    monkeypatch.setenv("HF_STORAGE_REPO", "philagora/corpora-archives")
    monkeypatch.setenv("HF_STORAGE_REPO_TYPE", "dataset")
    hub = HubCorpusStorage(api=UnavailableHubApi())
    monkeypatch.setattr(app_module, "corpus_storage", CorpusStorage(hub=hub))

    with TestClient(app) as client:
        listed = client.get("/v1/storage", headers=headers("alice-token"))
        inspected = client.get("/v1/storage/first", headers=headers("alice-token"))

    assert listed.status_code == inspected.status_code == 502


def test_hub_storage_reports_missing_configuration_and_private_access(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, bytes]
) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "huggingface")
    monkeypatch.delenv("HF_STORAGE_REPO", raising=False)
    monkeypatch.setattr(app_module, "corpus_storage", CorpusStorage())
    with TestClient(app) as client:
        missing_config = client.get("/v1/storage", headers=headers("alice-token"))
    assert missing_config.status_code == 503

    monkeypatch.setenv("HF_STORAGE_REPO", "philagora/corpora-archives")
    monkeypatch.setenv("HF_STORAGE_REPO_TYPE", "dataset")

    def denied(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    hub = HubCorpusStorage(client=httpx.Client(transport=httpx.MockTransport(denied)))
    monkeypatch.setattr(app_module, "corpus_storage", CorpusStorage(hub=hub))
    with TestClient(app) as client:
        private_archive = client.get(
            "/v1/storage/first.corpus/download", headers=headers("alice-token")
        )
    assert private_archive.status_code == 503
    assert "HF_TOKEN" in private_archive.json()["detail"]


def test_ai_job_scope_fails_closed_when_validator_unavailable(store, monkeypatch):
    from corpora_api.validation import ValidationUnavailable

    job = "b85f991a-8aaf-4f48-b26e-a9ef63e6a7f4"
    jobs = SimpleNamespace(fetch=lambda *_args: ("source.corpus", b"archive"))

    def unavailable(*_args):
        raise ValidationUnavailable("Corpus validator is unavailable")

    monkeypatch.setattr(app_module, "conversion_artifact_store", jobs)
    monkeypatch.setattr(app_module, "validator", SimpleNamespace(validate=unavailable))
    scope = {
        "corpus": "job:" + job,
        "level": "word",
        "node_id": 1,
        "label": "word",
        "version": "1.0",
    }
    with TestClient(app) as client:
        result = client.post(
            "/v1/ai/validate", json={"scope": scope}, headers=headers("alice-token")
        )
    assert result.status_code == 503
    assert result.json() == {"detail": "Corpus validator is unavailable"}
