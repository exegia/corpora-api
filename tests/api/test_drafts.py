"""Draft object and registry operations preserve owner and digest boundaries."""

import hashlib
import io
import json
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from cfabric import Fabric as ContextFabric
from fastapi import HTTPException
from fastapi.testclient import TestClient
from tf.fabric import Fabric

from corpora_api import app as app_module
from corpora_api import drafts as drafts_module
from corpora_api.app import app
from corpora_api.auth import UserAuthError
from corpora_api.drafts import DraftStore
from corpora_api.validation import ValidationBridge


def test_concurrent_draft_creation_reuses_the_same_immutable_object(monkeypatch):
    owner, job = str(uuid4()), str(uuid4())
    barrier = threading.Barrier(2)
    lock = threading.Lock()
    objects, heads = {}, {}
    monkeypatch.setenv("SUPABASE_URL", "https://fixture.invalid")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "fixture-key")
    monkeypatch.setattr(drafts_module, "read_archive", lambda *_: {"version": "1.0"})

    def transport(request):
        key = request.url.path
        if request.method == "POST":
            assert request.headers["x-upsert"] == "false"
            barrier.wait(timeout=10)
            with lock:
                if key in objects:
                    return httpx.Response(409)
                objects[key] = request.content
                return httpx.Response(201)
        if request.method == "GET":
            with lock:
                return httpx.Response(200, content=objects[key])
        raise AssertionError("unexpected storage request")

    store = DraftStore(httpx.Client(transport=httpx.MockTransport(transport)))

    def missing(*_):
        raise HTTPException(404, "Draft not found")

    def rpc(action, principal, payload):
        if action == "capabilities":
            return {"draft_api": 1}
        assert action == "provision"
        with lock:
            created = not heads
            if created:
                heads.update(
                    {
                        **{
                            key: value
                            for key, value in payload.items()
                            if key not in ("name", "job_id")
                        },
                        "owner": principal,
                        "state": "draft",
                    }
                )
            return {"head": dict(heads), "created": created}

    monkeypatch.setattr(store, "resolve", missing)
    monkeypatch.setattr(store, "_rpc", rpc)

    class Jobs:
        def fetch(self, *_):
            return "fixture.corpus", b"same verified bytes"

    class Validator:
        def validate(self, *_):
            return {"valid": True}

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: store.create(owner, job, Jobs(), Validator()), range(2)))
    assert results[0][0] == results[1][0]
    assert {created for _, created in results} == {True, False}
    assert len(objects) == 1


@pytest.mark.parametrize("version", ["1.0", "1.0.0", "v2.7.13"])
def test_private_draft_lifecycle_survives_new_store_and_detects_tampering(
    monkeypatch, tmp_path, version
):
    owner, foreign, job = str(uuid4()), str(uuid4()), str(uuid4())
    objects, heads = {}, {}
    root = tmp_path / "tf"
    root.mkdir()
    assert Fabric(locations=str(root), silent="deep").save(
        nodeFeatures={
            "otype": {1: "word", 2: "word", 3: "book", 4: "chapter", 5: "chapter"},
            "book": {3: "Mini"},
            "chapter": {4: 1, 5: 2},
            "text": {1: "A", 2: "B"},
        },
        edgeFeatures={"oslots": {3: {1, 2}, 4: {1}, 5: {2}}},
        metaData={
            "otype": {"valueType": "str"},
            "oslots": {"valueType": "str"},
            "book": {"valueType": "str"},
            "chapter": {"valueType": "int"},
            "text": {"valueType": "str"},
            "otext": {
                "sectionTypes": "book,chapter",
                "sectionFeatures": "book,chapter",
                "fmt:text-orig-full": "{text}",
            },
        },
    )
    assert ContextFabric(locations=str(root), silent="deep").loadAll(silent="deep")
    history = [
        {"id": "draft-start", "label": "v0.1", "current": False, "notes": ["Imported"]},
        {"id": "reviewed", "label": version, "current": True, "snapshot_key": "reviewed.corpus"},
    ]
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.yml", f"name: Mini\nversion: '{version}'\nformat: corpus\n")
        archive.writestr("toc.yml", "books:\n  - title: First Book\n    ref: Mini\n")
        archive.writestr("history.yml", json.dumps({"versions": history}))
        for path in root.rglob("*"):
            if path.is_file():
                archive.write(path, f"corpora/{path.relative_to(root)}")
    archive_data = stream.getvalue()

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer placeholder-service-key"
        if request.url.path.endswith("/rpc/corpora_ai_provision_draft"):
            body = json.loads(request.content)
            user, payload = body["p_owner"], body["p_payload"]
            row = {**payload, "owner": user, "state": "draft"}
            row.pop("job_id")
            row.pop("name")
            key = (user, row["corpus"])
            created = key not in heads
            result = {"head": heads.setdefault(key, row), "created": created}
            return httpx.Response(200, json=result)
        if request.url.path.endswith("/rpc/corpora_ai_storage"):
            body = json.loads(request.content)
            action, user, payload = body["p_action"], body["p_owner"], body["p_payload"]
            if action == "capabilities":
                return httpx.Response(200, json={"draft_api": 1})
            if action == "resolve":
                row = heads.get((user, payload["corpus"]))
                return (
                    httpx.Response(200, json=row) if row else httpx.Response(200, content=b"null")
                )
            if action == "drafts":
                return httpx.Response(200, json=[v for (u, _), v in heads.items() if u == user])
            raise AssertionError(action)
        key = request.url.path.removeprefix("/storage/v1/object/corpus-ai-drafts/")
        if request.method == "POST":
            assert request.headers["x-upsert"] == "false"
            if key in objects:
                return httpx.Response(409)
            objects[key] = request.content
            return httpx.Response(200)
        if request.method == "GET":
            return (
                httpx.Response(200, content=objects[key]) if key in objects else httpx.Response(404)
            )
        raise AssertionError(request.method)

    class Jobs:
        def fetch(self, user, job_id):
            if user != owner or job_id != job:
                raise HTTPException(status_code=404)
            return "source.corpus", archive_data

    monkeypatch.setenv("SUPABASE_URL", "https://supabase.example.test")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "placeholder-service-key")
    client = httpx.Client(transport=httpx.MockTransport(respond))
    validator = ValidationBridge()
    monkeypatch.setattr(app_module, "draft_store", DraftStore(client))
    monkeypatch.setattr(app_module, "conversion_artifact_store", Jobs())
    monkeypatch.setattr(app_module, "validator", validator)

    def verify(token):
        if token in (owner, foreign):
            return {"sub": token}
        raise UserAuthError("invalid")

    monkeypatch.setattr(app_module, "verify_user_token", verify)
    monkeypatch.setattr(app_module, "ingest_session_active", lambda _token: True)
    with TestClient(app) as api:
        own_headers = {"Authorization": f"Bearer {owner}"}
        foreign_headers = {"Authorization": f"Bearer {foreign}"}
        created = api.post("/v1/ai/drafts", json={"job_id": job}, headers=own_headers)
        assert created.status_code == 201, created.text
        first = created.json()
        assert first["version"] == version
        second = DraftStore(client)
        monkeypatch.setattr(app_module, "draft_store", second)
        retried = api.post("/v1/ai/drafts", json={"job_id": job}, headers=own_headers)
        foreign_create = api.post("/v1/ai/drafts", json={"job_id": job}, headers=foreign_headers)
        listed = api.get("/v1/ai/drafts", headers=own_headers)
        info = api.get(f"/v1/ai/drafts/{first['id']}", headers=own_headers)
        manifest_url = f"/v1/ai/drafts/{first['id']}/manifest"
        manifest = api.get(manifest_url, headers=own_headers)
        assert manifest.status_code == 200
        assert manifest.json() == {
            "draft": first,
            "data": {"name": "Mini", "version": version, "format": "corpus"},
        }
        assert manifest.headers["cache-control"] == "private, no-store"
        index_url = f"/v1/ai/drafts/{first['id']}/index"
        index = api.get(index_url, headers=own_headers)
        assert index.status_code == 200, index.text
        assert index.headers["cache-control"] == "private, no-store"
        assert index.json()["draft"] == manifest.json()["draft"]
        data = index.json()["data"]
        assert data["toc"] == {"books": [{"title": "First Book", "ref": "Mini"}]}
        assert data["sections"]["levels"] == ["book", "chapter"]
        (book,) = data["sections"]["items"]
        assert (book["ref"], book["otype"], book["words"]) == ("Mini", "book", 2)
        assert {row["type"]: (row["count"], row["is_slot"]) for row in data["node_types"]} == {
            "book": (1, False),
            "chapter": (2, False),
            "word": (2, True),
        }
        versions_url = f"/v1/ai/drafts/{first['id']}/versions"
        versions = api.get(versions_url, headers=own_headers)
        assert versions.status_code == 200
        assert versions.json() == {"draft": first, "data": {"versions": history}}
        assert versions.headers["cache-control"] == "private, no-store"
        sections_url = f"/v1/ai/drafts/{first['id']}/sections"
        sections = api.get(sections_url, headers=own_headers)
        assert sections.status_code == 200, sections.text
        assert sections.headers["cache-control"] == "private, no-store"
        assert sections.json() == {
            "draft": first,
            "data": {
                "parent": None,
                "levels": ["book", "chapter"],
                "items": [{k: v for k, v in book.items() if k not in ("children", "truncated")}],
                "total": 1,
                "offset": 0,
                "limit": 50,
                "next_offset": None,
            },
        }
        parent = data["toc"]["books"][0]["ref"]
        params = {"parent": parent, "limit": 1}
        for offset, chapter in enumerate(book["children"]):
            page = api.get(sections_url, headers=own_headers, params={**params, "offset": offset})
            assert page.status_code == 200
            assert page.json() == {
                "draft": first,
                "data": {
                    "parent": parent,
                    "levels": ["book", "chapter"],
                    "items": [chapter],
                    "total": 2,
                    "offset": offset,
                    "limit": 1,
                    "next_offset": 1 if offset == 0 else None,
                },
            }
        assert [child["title"] for child in book["children"]] == ["1", "2"]
        missing_section = api.get(sections_url, headers=own_headers, params={"parent": "missing"})
        assert missing_section.status_code == 404
        assert missing_section.json() == {"detail": "Draft section not found"}
        for invalid in ({"limit": 0}, {"limit": 201}, {"offset": -1}):
            assert api.get(sections_url, headers=own_headers, params=invalid).status_code == 422
        base = f"/v1/ai/drafts/{first['id']}"
        offset = 0
        for node_id, slot_id, word in ((4, 1, "A"), (5, 2, "B")):
            page = api.get(
                base + "/content",
                headers=own_headers,
                params={"ref": parent, "fmt": "text-orig-full", "offset": offset, "limit": 1},
            )
            assert page.status_code == 200 and page.json()["draft"] == first
            assert page.headers["cache-control"] == "private, no-store"
            content = page.json()["data"]
            assert content["total"] == 2 and content["offset"] == offset
            (passage,) = content["passages"]
            assert passage["node"] == node_id and passage["text"] == word
            (token,) = passage["tokens"]
            assert token["node"] == slot_id and token["text"] == word
            for entry, otype in ((passage, "chapter"), (token, "word")):
                detail = api.get(f"{base}/nodes/{entry['node']}", headers=own_headers)
                assert detail.status_code == 200 and detail.json()["draft"] == first
                assert detail.headers["cache-control"] == "private, no-store"
                item = detail.json()["data"]
                assert (item["node"], item["otype"]) == (entry["node"], otype)
            offset = content["next_offset"]
            assert offset == (1 if slot_id == 1 else None)
        for path, status in (
            ("/content?ref=missing", 404),
            ("/nodes/99999", 404),
            ("/nodes/0", 422),
            ("/content?offset=-1", 422),
            ("/content?limit=201", 422),
        ):
            assert api.get(base + path, headers=own_headers).status_code == status
        view_urls = {
            "nodes/1": base + "/nodes/1",
            "content": base + "/content",
            "manifest": manifest_url,
            "index": index_url,
            "versions": versions_url,
            "sections": sections_url,
        }
        for view, url in view_urls.items():
            hidden = api.get(url, headers=foreign_headers)
            unknown = api.get(f"/v1/ai/drafts/{uuid4()}/{view}", headers=foreign_headers)
            assert hidden.status_code == unknown.status_code == 404
            assert hidden.content == unknown.content
        exported = api.get(f"/v1/ai/drafts/{first['id']}/archive", headers=own_headers)
        other = api.get(f"/v1/ai/drafts/{first['id']}", headers=foreign_headers)
        unauthenticated = api.get("/v1/ai/drafts")
    assert (retried.status_code, retried.json()) == (200, first)
    assert listed.json()["drafts"] == [first]
    assert info.json() == first
    assert exported.content == archive_data
    assert exported.headers["cache-control"] == "private, no-store"
    assert exported.headers["etag"] == f'"{first["digest"]}"'
    assert exported.headers["x-draft-revision"] == first["revision"]
    assert (other.status_code, foreign_create.status_code, unauthenticated.status_code) == (
        404,
        404,
        401,
    )
    with pytest.raises(HTTPException) as absent:
        second.resolve(foreign, first["id"])
    assert absent.value.status_code == 404
    with TestClient(app) as api:
        stored_head = heads[(owner, first["corpus"])]
        stored_head["version"] = "99.0"
        for url in view_urls.values():
            mismatch = api.get(url, headers=own_headers)
            assert mismatch.status_code == 409
            assert mismatch.json() == {"detail": "Working draft manifest version mismatch"}
        stored_head["version"] = version
        objects[next(iter(objects))] = b"tampered"
        for url in view_urls.values():
            mismatch = api.get(url, headers=own_headers)
            assert mismatch.status_code == 409
            assert mismatch.json() == {"detail": "Working draft archive digest mismatch"}
        stored_head["digest"] = "sha256:" + hashlib.sha256(b"tampered").hexdigest()
        for view, url in view_urls.items():
            unreadable = api.get(url, headers=own_headers)
            assert unreadable.status_code == 422
            label = "node" if view == "nodes/1" else view
            assert unreadable.json() == {"detail": f"Working draft {label} is unreadable"}
        empty_archive = io.BytesIO()
        with zipfile.ZipFile(empty_archive, "w"):
            pass
        objects[next(iter(objects))] = empty_archive.getvalue()
        stored_head["digest"] = "sha256:" + hashlib.sha256(empty_archive.getvalue()).hexdigest()
        missing_manifest = api.get(sections_url, headers=own_headers, params={"parent": "missing"})
        assert missing_manifest.status_code == 422
        stored_head["digest"] = first["digest"]
    with pytest.raises(HTTPException) as mismatch:
        second._download(second.resolve(owner, first["id"]))
    assert mismatch.value.status_code == 409


@pytest.mark.parametrize("version", ["1", "1.0.", "1.0.0.1", "1.0.0-rc1"])
def test_draft_creation_rejects_unsupported_manifest_versions(monkeypatch, version):
    store = DraftStore()
    monkeypatch.setattr(
        store, "_rpc", lambda action, *_: {"draft_api": 1} if action == "capabilities" else None
    )
    monkeypatch.setattr(drafts_module, "read_archive", lambda *_: {"version": version})
    jobs = SimpleNamespace(fetch=lambda *_: ("source.corpus", b"archive"))
    validator = SimpleNamespace(validate=lambda *_: {"valid": True})
    with pytest.raises(HTTPException) as caught:
        store.create(str(uuid4()), str(uuid4()), jobs, validator)
    assert caught.value.status_code == 422


@pytest.mark.parametrize("verdict", [None, {}, {"valid": False}, {"valid": "true"}, {"valid": 1}])
def test_draft_creation_rejects_nonliteral_validation(monkeypatch, verdict):
    owner, job = str(uuid4()), str(uuid4())
    store = DraftStore()
    monkeypatch.setattr(store, "_require_capability", lambda *_: None)

    monkeypatch.setattr(store, "resolve", lambda *_args: pytest.fail("invalid draft was resolved"))
    monkeypatch.setattr(store, "_rpc", lambda *_args: pytest.fail("invalid draft was published"))
    monkeypatch.setattr(
        drafts_module, "read_archive", lambda *_args: pytest.fail("invalid archive was parsed")
    )
    jobs = SimpleNamespace(fetch=lambda *_args: ("source.corpus", b"archive"))
    validator = SimpleNamespace(validate=lambda *_args: verdict)
    with pytest.raises(HTTPException) as caught:
        store.create(owner, job, jobs, validator)
    assert caught.value.status_code == 422


def test_existing_draft_retry_revalidates_downloaded_conversion(monkeypatch):
    owner, job = str(uuid4()), str(uuid4())
    store = DraftStore()
    monkeypatch.setattr(store, "_require_capability", lambda *_: None)
    resolved = []
    monkeypatch.setattr(store, "resolve", lambda *_: resolved.append(True) or object())
    monkeypatch.setattr(store, "_info", lambda _: {"id": "existing"})
    data = [b"valid"]
    jobs = SimpleNamespace(fetch=lambda *_args: ("source.corpus", data[0]))
    validator = SimpleNamespace(validate=lambda _name, content: {"valid": content == b"valid"})
    assert store.create(owner, job, jobs, validator) == ({"id": "existing"}, False)
    data[0] = b"tampered"
    with pytest.raises(HTTPException) as caught:
        store.create(owner, job, jobs, validator)
    assert caught.value.status_code == 422
    assert resolved == [True]
