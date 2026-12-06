"""Opt-in end-to-end draft lifecycle against a disposable local Supabase stack.

Requires a fresh stack prepared from supabase/bootstrap (baseline plus later
migrations, including the working draft registry) and initialized buckets.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
from cfabric import Fabric as ContextFabric
from fastapi.testclient import TestClient
from tf.fabric import Fabric

pytestmark = pytest.mark.skipif(
    os.getenv("CORPORA_TEST_DRAFT_REGISTRY") != "1",
    reason="requires a disposable local Supabase stack with the draft registry",
)

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
DRAFT_BUCKET = "corpus-ai-drafts"
JOB_BUCKET = "conversion-jobs"

# Runs in a separate interpreter so nothing from the creating process survives.
RESTARTED_READS = r"""
import hashlib, json, os, sys
from fastapi.testclient import TestClient
from corpora_api.app import app

owner = {"Authorization": "Bearer " + os.environ["DRAFT_TEST_OWNER_TOKEN"]}
draft = os.environ["DRAFT_TEST_ID"]
with TestClient(app) as api:
    thread = "/v1/ai/threads/" + os.environ["THREAD_TEST_ID"]
    assert len(api.get(thread + "/messages", headers=owner).json()["messages"]) == 1
    assert len(api.get(thread + "/suggestions", headers=owner).json()["suggestions"]) == 1
    listed = api.get("/v1/ai/drafts", headers=owner)
    info = api.get("/v1/ai/drafts/" + draft, headers=owner)
    manifest = api.get("/v1/ai/drafts/" + draft + "/manifest", headers=owner)
    index = api.get("/v1/ai/drafts/" + draft + "/index", headers=owner)
    versions = api.get("/v1/ai/drafts/" + draft + "/versions", headers=owner)
    node = api.get("/v1/ai/drafts/" + draft + "/nodes/1", headers=owner)
    content = api.get("/v1/ai/drafts/" + draft + "/content", headers=owner)
    sections = api.get("/v1/ai/drafts/" + draft + "/sections", headers=owner)
    archive = api.get("/v1/ai/drafts/" + draft + "/archive", headers=owner)
json.dump(
    {
        "list": [listed.status_code, listed.json()],
        "info": [info.status_code, info.json()],
        "manifest": [manifest.status_code, manifest.json()],
        "index": [index.status_code, index.json()],
        "versions": [versions.status_code, versions.json()],
        "node": [node.status_code, node.json()],
        "content": [content.status_code, content.json()],
        "sections": [sections.status_code, sections.json()],
        "archive": [
            archive.status_code,
            hashlib.sha256(archive.content).hexdigest(),
            archive.headers.get("etag"),
            archive.headers.get("x-draft-revision"),
            archive.headers.get("cache-control"),
        ],
    },
    sys.stdout,
)
"""


def _corpus_archive(root: Path, version: str) -> bytes:
    root.mkdir()
    assert Fabric(locations=str(root), silent="deep").save(
        nodeFeatures={
            "otype": {1: "word", 2: "word", 3: "book"},
            "book": {3: "Mini"},
            "text": {1: "A", 2: "B"},
            "lemma": {1: "first", 2: "second"},
        },
        edgeFeatures={"oslots": {3: {1, 2}}},
        metaData={
            "otype": {"valueType": "str"},
            "oslots": {"valueType": "str"},
            "book": {"valueType": "str"},
            "text": {"valueType": "str"},
            "lemma": {"valueType": "str"},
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
        archive.writestr("manifest.yml", f"name: Mini\nversion: '{version}'\nformat: corpus\n")
        for path in root.rglob("*"):
            if path.is_file():
                archive.write(path, f"corpora/{path.relative_to(root)}")
    return stream.getvalue()


def _verify_threads(api, db, draft, own, other, owner_id):
    from psycopg.types.json import Jsonb

    scope = {
        "corpus": draft["corpus"],
        "level": "word",
        "node_id": 1,
        "label": "word",
        "version": draft["version"],
    }
    create_headers = {**own, "Idempotency-Key": str(uuid4())}
    created = api.post("/v1/ai/threads", json={"scope": scope}, headers=create_headers)
    assert created.status_code == 200, created.text
    thread = created.json()
    thread_url = "/v1/ai/threads/" + thread["id"]
    assert (
        api.post("/v1/ai/threads", json={"scope": scope}, headers=create_headers).json() == thread
    )
    assert api.get(thread_url, headers=other).status_code == 404
    listed = api.get("/v1/ai/threads", params={"corpus": scope["corpus"]}, headers=own)
    assert [item["id"] for item in listed.json()["threads"]] == [thread["id"]]
    forked = api.post(
        thread_url + "/sections",
        json={"scope": scope},
        headers={**own, "Idempotency-Key": str(uuid4())},
    )
    assert forked.status_code == 200 and len(forked.json()["sections"]) == 2
    message = {"section_id": thread["sections"][0]["id"], "content": "hello"}
    message_headers = {**own, "Idempotency-Key": str(uuid4())}

    def post_message():
        return api.post(thread_url + "/messages", json=message, headers=message_headers)

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: post_message(), range(2)))
    assert all(reply.status_code == 200 for reply in replies)
    assert replies[0].json() == replies[1].json()
    persisted = api.get(thread_url, headers=own)
    messages = api.get(thread_url + "/messages", headers=own)
    suggestions = api.get(thread_url + "/suggestions", headers=own)
    assert persisted.status_code == 200 and len(persisted.json()["sections"]) == 2
    assert [item["content"] for item in messages.json()["messages"]] == ["hello"]
    assert suggestions.status_code == 200 and suggestions.json()["suggestions"] == []
    suggestion = {
        "section_id": thread["sections"][0]["id"],
        "created_at": thread["created_at"],
        "suggestion": {
            "id": "suggestion-1",
            "scope": scope,
            "kind": "text",
            "target_node": 1,
            "diff": [{"field": "text", "old": "A", "new": "B"}],
            "rationale": "Example",
            "base_version": "1.0",
            "content_hash": "sha256:test",
        },
    }
    db.execute(
        "UPDATE public.corpus_ai_threads SET "
        "data=jsonb_set(data,'{suggestions}',%s::jsonb), revision=revision+1 "
        "WHERE id=%s AND owner=%s",
        (Jsonb([suggestion]), thread["id"], owner_id),
    )
    found = api.get(thread_url + "/suggestions", headers=own)
    hidden = api.get(thread_url + "/suggestions", headers=other)
    assert found.status_code == 200
    assert found.json()["suggestions"][0]["suggestion"]["id"] == "suggestion-1"
    assert hidden.status_code == 404
    # Equal timestamps exercise the ID tie-breaker across two actual PostgREST pages.
    second = api.post("/v1/ai/threads", json={"scope": scope}, headers=own)
    assert second.status_code == 200, second.text
    db.execute(
        "UPDATE public.corpus_ai_threads SET created_at=%s WHERE owner=%s AND corpus=%s",
        (thread["created_at"], owner_id, scope["corpus"]),
    )
    params = {"corpus": scope["corpus"], "limit": 1}
    first_page = api.get("/v1/ai/threads", params=params, headers=own).json()
    assert first_page["next_cursor"]
    last_page = api.get(
        "/v1/ai/threads", params={**params, "cursor": first_page["next_cursor"]}, headers=own
    ).json()
    expected = sorted([forked.json(), second.json()], key=lambda item: item["id"], reverse=True)
    assert first_page["threads"] + last_page["threads"] == expected
    assert last_page["next_cursor"] is None
    return thread["id"]


def _local_registry(monkeypatch):
    workdir = Path(os.environ["CORPORA_TEST_DRAFT_REGISTRY_WORKDIR"]).resolve(strict=True)
    env = json.loads(
        subprocess.check_output(
            ["supabase", "status", "--workdir", str(workdir), "--output-format", "json"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    )["env"]
    url, dsn = env["API_URL"].rstrip("/"), env["DB_URL"]
    assert urlparse(url).hostname in LOCAL_HOSTS
    assert urlparse(dsn).hostname in LOCAL_HOSTS
    service, anon = env["SERVICE_ROLE_KEY"], env["ANON_KEY"]
    settings = {
        "SUPABASE_URL": url,
        "SUPABASE_SERVICE_ROLE_KEY": service,
        "SUPABASE_INGEST_API_KEY": env["PUBLISHABLE_KEY"],
        "SUPABASE_JWKS_URL": url + "/auth/v1/.well-known/jwks.json",
        "SUPABASE_JWT_ISSUER": url + "/auth/v1",
        "SUPABASE_JOBS_BUCKET": JOB_BUCKET,
    }
    monkeypatch.delenv("PROJECT_REF", raising=False)
    monkeypatch.delenv("SUPABASE_STORAGE_BUCKET", raising=False)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    return url, dsn, service, anon, settings


def _create_user(client, url, admin, anon, name):
    email, password = f"{name}-{uuid4().hex}@example.test", uuid4().hex + "aA9!"
    created = client.post(
        url + "/auth/v1/admin/users",
        headers=admin,
        json={"email": email, "password": password, "email_confirm": True},
    )
    assert created.status_code in (200, 201)
    user_id = created.json()["id"]
    try:
        signed_in = client.post(
            url + "/auth/v1/token?grant_type=password",
            headers={"apikey": anon},
            json={"email": email, "password": password},
        )
        assert signed_in.status_code == 200
        return user_id, signed_in.json()["access_token"]
    except Exception:
        client.delete(url + "/auth/v1/admin/users/" + user_id, headers=admin).raise_for_status()
        raise


def _seed_conversion(db, client, url, admin, owner_id, job, job_key, archive):
    db.execute(
        "INSERT INTO public.conversion_jobs(id,source_format,name,status,created_at,"
        "result_key,owner,validation,output_format) "
        "VALUES (%s,'tei','Mini','succeeded',%s,%s,%s,'{\"valid\": true}','corpus')",
        (job, time.time(), job_key, owner_id),
    )
    uploaded = client.post(
        f"{url}/storage/v1/object/{JOB_BUCKET}/{job_key}",
        headers={**admin, "Content-Type": "application/zip", "x-upsert": "false"},
        content=archive,
    )
    assert uploaded.status_code in (200, 201)


@pytest.mark.parametrize("version", ["1.0", "1.0.0"])
def test_draft_lifecycle_is_durable_owner_bound_and_hidden(monkeypatch, tmp_path, version):
    psycopg = pytest.importorskip("psycopg")
    url, dsn, service, anon, settings = _local_registry(monkeypatch)
    from corpora_api.app import app

    admin = {"apikey": service, "Authorization": "Bearer " + service}
    archive = _corpus_archive(tmp_path / "tf", version)
    digest = "sha256:" + hashlib.sha256(archive).hexdigest()
    job = str(uuid4())
    job_key = f"{JOB_BUCKET}/{job}.corpus"
    users: dict[str, tuple[str, str]] = {}
    draft_key = None
    with (
        psycopg.connect(dsn, autocommit=True) as db,
        httpx.Client(timeout=30, trust_env=False) as client,
    ):
        try:
            for name in ("owner", "outsider"):
                users[name] = _create_user(client, url, admin, anon, name)
            owner_id, owner_token = users["owner"]
            outsider_token = users["outsider"][1]
            own = {"Authorization": "Bearer " + owner_token}
            other = {"Authorization": "Bearer " + outsider_token}

            _seed_conversion(db, client, url, admin, owner_id, job, job_key, archive)

            with TestClient(app) as api:
                with ThreadPoolExecutor(max_workers=2) as workers:
                    pending = [
                        workers.submit(api.post, "/v1/ai/drafts", json={"job_id": job}, headers=own)
                        for _ in range(2)
                    ]
                    concurrent, created = sorted(
                        (request.result() for request in pending),
                        key=lambda result: result.status_code,
                    )
                assert created.status_code == 201, created.text
                draft = created.json()
                assert (concurrent.status_code, concurrent.json()) == (200, draft)
                draft_key = f"{owner_id}/ai/{draft['id']}/{draft['revision']}.corpus"
                assert draft["digest"] == digest
                assert draft["version"] == version
                assert draft["corpus"] == "draft:" + draft["id"]
                assert draft["state"] == "draft"
                thread_id = _verify_threads(api, db, draft, own, other, owner_id)
                retried = api.post("/v1/ai/drafts", json={"job_id": job}, headers=own)
                assert (retried.status_code, retried.json()) == (200, draft)
                foreign_job = api.post("/v1/ai/drafts", json={"job_id": job}, headers=other)
                unknown_job = api.post(
                    "/v1/ai/drafts", json={"job_id": str(uuid4())}, headers=other
                )
                assert foreign_job.status_code == unknown_job.status_code == 404
                assert foreign_job.json() == unknown_job.json()

                unknown = str(uuid4())
                for suffix in (
                    "",
                    "/archive",
                    "/manifest",
                    "/index",
                    "/versions",
                    "/sections",
                    "/nodes/1",
                    "/content",
                ):
                    foreign = api.get(f"/v1/ai/drafts/{draft['id']}{suffix}", headers=other)
                    missing = api.get(f"/v1/ai/drafts/{unknown}{suffix}", headers=other)
                    owner_missing = api.get(f"/v1/ai/drafts/{unknown}{suffix}", headers=own)
                    malformed = api.get(f"/v1/ai/drafts/not-a-uuid{suffix}", headers=other)
                    responses = (foreign, missing, owner_missing, malformed)
                    assert {r.status_code for r in responses} == {404}
                    assert len({r.content for r in responses}) == 1
                    assert draft["id"] not in foreign.text
                listed_other = api.get("/v1/ai/drafts", headers=other)
                assert listed_other.json() == {"drafts": [], "next_offset": None}

            # Restart: a fresh interpreter reads only durable Supabase state.
            restarted = subprocess.run(
                [sys.executable, "-c", RESTARTED_READS],
                env={
                    **os.environ,
                    **settings,
                    "DRAFT_TEST_OWNER_TOKEN": owner_token,
                    "DRAFT_TEST_ID": draft["id"],
                    "THREAD_TEST_ID": thread_id,
                },
                capture_output=True,
                text=True,
                timeout=120,
                check=True,
            )
            after = json.loads(restarted.stdout)
            assert after["list"] == [200, {"drafts": [draft], "next_offset": None}]
            assert after["info"] == [200, draft]
            assert after["manifest"] == [
                200,
                {"draft": draft, "data": {"name": "Mini", "version": version, "format": "corpus"}},
            ]
            assert after["archive"] == [
                200,
                digest.removeprefix("sha256:"),
                f'"{digest}"',
                draft["revision"],
                "private, no-store",
            ]
            status, index = after["index"]
            assert status == 200 and index["draft"] == draft
            assert index["data"]["toc"] is None
            assert index["data"]["sections"]["items"][0]["ref"] == "Mini"
            status, node = after["node"]
            assert status == 200 and node["draft"] == draft
            status, content = after["content"]
            assert status == 200 and content["draft"] == draft
            (passage,) = content["data"]["passages"]
            assert passage["text"] == "AB"
            assert node["data"]["node"] == passage["tokens"][0]["node"] == 1
            status, sections = after["sections"]
            assert status == 200 and sections["draft"] == draft
            assert [item["ref"] for item in sections["data"]["items"]] == ["Mini"]
            assert sections["data"]["next_offset"] is None
            status, history = after["versions"]
            assert status == 200 and history["draft"] == draft
            assert history["data"]["versions"] == [
                {
                    "id": "packaged",
                    "sha": None,
                    "label": version,
                    "title": "Converted",
                    "at": "",
                    "current": True,
                    "notes": ["Mini"],
                }
            ]

            # Provenance and owner binding are recorded server-side.
            row = db.execute(
                "SELECT owner::text,source_job_id,source_digest,object_key,name,version "
                "FROM public.corpus_ai_drafts WHERE document_id=%s",
                (draft["id"],),
            ).fetchone()
            assert row == (owner_id, job, digest, draft_key, "Mini", version)
            with pytest.raises(psycopg.errors.CheckViolation):
                db.execute(
                    "UPDATE public.corpus_ai_drafts SET version='1.0.0.1' WHERE document_id=%s",
                    (draft["id"],),
                )
            for role in ("anon", "authenticated", "service_role"):
                allowed = db.execute(
                    "SELECT has_function_privilege(%s, "
                    "'public.corpora_ai_provision_draft(uuid,jsonb)', 'EXECUTE')",
                    (role,),
                ).fetchone()
                assert allowed == (role == "service_role",)

            # Browser roles cannot reach the registry, the RPC or the archives.
            for key in (anon, owner_token, outsider_token):
                headers = {"apikey": anon, "Authorization": "Bearer " + key}
                threads = client.get(url + "/rest/v1/corpus_ai_threads", headers=headers)
                assert threads.status_code in (401, 403)
                table = client.get(url + "/rest/v1/corpus_ai_drafts?select=*", headers=headers)
                assert table.status_code in (401, 403, 404)
                rpc = client.post(
                    url + "/rest/v1/rpc/corpora_ai_storage",
                    headers=headers,
                    json={"p_action": "drafts", "p_owner": owner_id, "p_payload": {}},
                )
                assert rpc.status_code in (401, 403, 404)
                draft_url = f"{url}/storage/v1/object/{DRAFT_BUCKET}/"
                read = client.get(draft_url + draft_key, headers=headers)
                assert read.status_code in (400, 401, 403, 404)
                write = client.post(
                    f"{draft_url}{owner_id}/ai/{uuid4()}/{uuid4()}.corpus",
                    headers={**headers, "Content-Type": "application/zip"},
                    content=b"forged",
                )
                assert write.status_code in (400, 401, 403, 404)
            listing = client.post(
                f"{url}/storage/v1/object/list/{DRAFT_BUCKET}",
                headers={"apikey": anon, "Authorization": "Bearer " + owner_token},
                json={"prefix": owner_id, "limit": 100},
            )
            assert listing.status_code != 200 or listing.json() == []
            assert (
                db.execute(
                    "SELECT count(*) FROM storage.objects WHERE bucket_id=%s AND name=%s",
                    (DRAFT_BUCKET, draft_key),
                ).fetchone()[0]
                == 1
            )

            # The registry fails closed: it refuses to replay over itself and
            # reports no capability while the archive bucket is not private.
            migration = (
                Path(__file__).resolve().parents[2]
                / "supabase/migrations/20261120090000_working_draft_registry.sql"
            ).read_text()
            with pytest.raises(
                psycopg.errors.RaiseException, match="WORKING_DRAFT_REGISTRY_ALREADY_PRESENT"
            ):
                db.execute(migration, prepare=False)
            db.execute("ROLLBACK")
            with db.transaction(force_rollback=True):
                db.execute("UPDATE storage.buckets SET public=true WHERE id=%s", (DRAFT_BUCKET,))
                db.execute("SET LOCAL ROLE service_role")
                with pytest.raises(psycopg.errors.RaiseException, match="AI_UNAVAILABLE"):
                    db.execute(
                        "SELECT public.corpora_ai_storage('capabilities',%s,'{}')", (owner_id,)
                    )
            assert db.execute(
                "SELECT public FROM storage.buckets WHERE id=%s", (DRAFT_BUCKET,)
            ).fetchone() == (False,)
            logged_out = client.post(
                url + "/auth/v1/logout?scope=local",
                headers={"apikey": anon, **own},
            )
            assert logged_out.status_code == 204
            with TestClient(app) as api:
                assert api.get("/v1/ai/threads/" + thread_id, headers=own).status_code == 401
                assert (
                    api.post(
                        "/v1/ai/threads/" + thread_id + "/messages", headers=own, json={}
                    ).status_code
                    == 401
                )
                for view in ("manifest", "index", "versions", "sections", "nodes/1", "content"):
                    revoked = api.get(f"/v1/ai/drafts/{draft['id']}/{view}", headers=own)
                    assert revoked.status_code == 401
        finally:
            if draft_key:
                client.delete(f"{url}/storage/v1/object/{DRAFT_BUCKET}/{draft_key}", headers=admin)
            client.delete(f"{url}/storage/v1/object/{JOB_BUCKET}/{job_key}", headers=admin)
            ids = [user_id for user_id, _ in users.values()]
            db.execute("DELETE FROM public.corpus_ai_drafts WHERE owner::text = ANY(%s)", (ids,))
            db.execute("DELETE FROM public.conversion_jobs WHERE id=%s", (job,))
            for user_id in ids:
                removed = client.delete(url + "/auth/v1/admin/users/" + user_id, headers=admin)
                assert removed.status_code in (200, 204, 404)
            assert (
                db.execute(
                    "SELECT count(*) FROM storage.objects WHERE bucket_id=%s AND name LIKE %s",
                    (DRAFT_BUCKET, "%/ai/%"),
                ).fetchone()[0]
                == 0
            )


@contextmanager
def _fail_revision_commit(db, document_id):
    """Abort this one draft's head update at commit; the sequence witnesses the real attempt."""
    from psycopg import sql

    name = "apply_test_" + uuid4().hex
    schema = sql.Identifier(name)
    sequence = sql.Identifier(name, "attempts")
    reject = sql.Identifier(name, "reject_commit")
    db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
    try:
        with db.transaction():
            db.execute(sql.SQL("CREATE SEQUENCE {}").format(sequence))
            db.execute(
                sql.SQL(
                    "CREATE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER "
                    "SET search_path = pg_catalog AS $$ BEGIN PERFORM nextval({}); "
                    "RAISE EXCEPTION 'injected draft commit failure'; END $$"
                ).format(reject, sql.Literal(name + ".attempts"))
            )
            db.execute(
                sql.SQL(
                    "CREATE CONSTRAINT TRIGGER {} AFTER UPDATE ON public.corpus_ai_drafts "
                    "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
                    "WHEN (NEW.document_id = {} AND NEW.revision <> OLD.revision) "
                    "EXECUTE FUNCTION {}()"
                ).format(sql.Identifier(name), sql.Literal(document_id), reject)
            )
        yield sequence
    finally:
        # Dropping the private function also removes its dependent trigger.
        db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


@pytest.mark.parametrize("corpus_wide", [False, True], ids=["node", "confirmed-corpus"])
def test_apply_suggestion_commits_draft_and_history_together(monkeypatch, tmp_path, corpus_wide):
    from corpus_validate.ai_scope import scope_content_hash

    from corpora_api.app import app

    psycopg = pytest.importorskip("psycopg")
    from psycopg import sql
    from psycopg.types.json import Jsonb

    url, dsn, service, anon, _ = _local_registry(monkeypatch)
    admin = {"apikey": service, "Authorization": "Bearer " + service}
    root = tmp_path / "tf"
    archive = _corpus_archive(root, "1.0")
    source = ContextFabric(locations=str(root), silent="deep").loadAll(silent="deep")
    job = str(uuid4())
    job_key = f"{JOB_BUCKET}/{job}.corpus"
    with (
        psycopg.connect(dsn, autocommit=True) as db,
        httpx.Client(timeout=30, trust_env=False) as client,
        TestClient(app, raise_server_exceptions=False) as api,
    ):
        owner, token = _create_user(client, url, admin, anon, "editor")
        auth = {"Authorization": "Bearer " + token}
        try:
            _seed_conversion(db, client, url, admin, owner, job, job_key, archive)
            created = api.post("/v1/ai/drafts", headers=auth, json={"job_id": job})
            assert created.status_code == 201, created.text
            draft = created.json()
            path = "/v1/ai/drafts/" + draft["id"]

            def read(route, **params):
                response = api.get(route, headers=auth, params=params)
                assert response.status_code == 200, response.text
                return response.json()

            scope = dict(
                corpus=draft["corpus"], level="word", node_id=1, label="word", version="1.0"
            )
            if corpus_wide:
                scope.update(level="corpus", node_id=None, label="whole draft")
            digest = scope_content_hash(
                source, tuple(range(1, source.F.otype.maxNode + 1)) if corpus_wide else (1,)
            )
            scope["content_hash"] = digest
            created_thread = api.post("/v1/ai/threads", headers=auth, json={"scope": scope})
            assert created_thread.status_code == 200, created_thread.text
            thread = created_thread.json()
            suggestion_id = thread["id"] + ":" + str(uuid4())
            # Chat generation is a separate feature. Seed only its pending proposal.
            suggestion = dict(
                id=suggestion_id,
                scope=scope,
                status="pending",
                kind="annotation",
                target_node=1,
                diff=[{"field": "lemma", "old": "first", "new": "edited"}],
                rationale="Correct the fixture lemma",
                base_version=draft["version"],
                content_hash=digest,
            )
            if corpus_wide:
                suggestion["diff"].append({"field": "book", "old": None, "new": "annotation"})
            item = {
                "section_id": thread["sections"][0]["id"],
                "created_at": thread["created_at"],
                "suggestion": suggestion,
            }
            discard_id = thread["id"] + ":" + str(uuid4())
            discard = {**item, "suggestion": {**suggestion, "id": discard_id}}
            db.execute(
                "UPDATE public.corpus_ai_threads SET data=jsonb_set(data,'{suggestions}',%s), "
                "revision=revision+1 WHERE owner=%s AND id=%s",
                (Jsonb([item, discard]), owner, thread["id"]),
            )
            suggestions = "/v1/ai/threads/" + thread["id"] + "/suggestions"
            assert read(suggestions)["suggestions"][0]["suggestion"]["id"] == suggestion_id
            before_versions = read(path + "/versions")["data"]["versions"]
            assert read(path + "/nodes/1")["data"]["features"]["lemma"] == "first"
            apply = f"/v1/ai/suggestions/{suggestion_id}/apply"
            history = "/v1/ai/changes"
            confirm = "/v1/ai/confirmations"

            def permit(action, target):
                identity = {"action": action, "target_id": target}
                preview = api.post(confirm + "/preview", headers=auth, json=identity)
                assert preview.status_code == 200, preview.text
                details = preview.json()
                assert details["affected_nodes"] == 1 and details["sample_text"] == "A"
                assert details["node_type"] == "word" and len(details["diff"]) == 2
                assert details["revision"] == read(path)["revision"]
                approval = {**identity, "preview_id": details["preview_id"], "confirmed": True}
                assert (
                    api.post(
                        confirm, headers=auth, json={**approval, "confirmed": False}
                    ).status_code
                    == 422
                )
                assert (
                    api.post(
                        confirm, headers=auth, json={**approval, "preview_id": "0" * 64}
                    ).status_code
                    == 409
                )
                granted = api.post(confirm, headers=auth, json=approval)
                assert granted.status_code == 200, granted.text
                return {"confirmation_token": granted.json()["confirmation_token"]}

            rejected = "/v1/ai/suggestions/" + discard_id + "/reject"
            for _ in range(2):
                reply = api.post(rejected, headers=auth)
                assert reply.status_code == 204 and reply.content == b""
            assert read(suggestions)["suggestions"][1]["suggestion"]["status"] == "rejected"
            assert read(path) == draft and read(history, corpus=draft["corpus"])["entries"] == []
            assert (
                api.post(rejected.replace("/reject", "/apply"), headers=auth, json={}).status_code
                == 409
            )
            body = {}
            if corpus_wide:
                assert api.post(apply, headers=auth, json={}).status_code == 428
                assert (
                    api.post(
                        apply, headers=auth, json={"confirmation_token": "invalid"}
                    ).status_code
                    == 428
                )
                body = permit("apply", suggestion_id)
                # A proof for a previous thread revision or an expired confirmation cannot publish.
                db.execute(
                    "UPDATE public.corpus_ai_threads SET revision=revision+1 WHERE id=%s",
                    (thread["id"],),
                )
                assert api.post(apply, headers=auth, json=body).status_code == 428
                body = permit("apply", suggestion_id)
                db.execute(
                    "UPDATE public.corpus_ai_confirmations SET expires_at=now() WHERE owner=%s",
                    (owner,),
                )
                assert api.post(apply, headers=auth, json=body).status_code == 428
                body = permit("apply", suggestion_id)
            with _fail_revision_commit(db, draft["id"]) as sequence:
                failed = api.post(apply, json=body, headers=auth)
                assert failed.status_code in (409, 500, 503), (failed.status_code, failed.text)
                witness = db.execute(
                    sql.SQL("SELECT is_called FROM {}").format(sequence)
                ).fetchone()
                assert witness == (True,), "The failure must come from the draft commit"
            assert read(path) == draft
            assert read(path + "/nodes/1")["data"]["features"]["lemma"] == "first"
            assert read(path + "/versions")["data"]["versions"] == before_versions
            assert read(history, corpus=draft["corpus"])["entries"] == []
            assert read(suggestions)["suggestions"][0]["suggestion"]["status"] == "pending"

            applied = api.post(apply, json=body, headers=auth)
            assert applied.status_code == 200, applied.text
            assert applied.json()["suggestion_id"] == suggestion_id
            assert applied.json()["status"] == "applied"
            retry = api.post(apply, json=body, headers=auth)
            assert (retry.status_code, retry.json()) == (200, applied.json())
            after = read(path)
            assert after["revision"] != draft["revision"] and after["digest"] != draft["digest"]
            assert read(path + "/nodes/1")["data"]["features"]["lemma"] == "edited"
            versions = read(path + "/versions")["data"]["versions"]
            assert len(versions) == len(before_versions) + 1
            assert [v["id"] for v in versions if v["current"]] == [after["version"]]
            original_changes = read(history, corpus=draft["corpus"])["entries"]
            assert len(original_changes) == (2 if corpus_wide else 1)
            change = original_changes[0]
            assert change["change_id"] == applied.json()["change"]["change_id"]
            assert (change["corpus"], change["version"], change["applied_by"]) == (
                draft["corpus"],
                after["version"],
                owner,
            )
            assert (
                change["node_id"],
                change["field"],
                change["previous_value"],
                change["new_value"],
            ) == (
                1,
                "lemma",
                "first",
                "edited",
            )
            assert read(suggestions)["suggestions"][0]["suggestion"]["status"] == "applied"
            assert api.post(apply.replace("/apply", "/reject"), headers=auth).status_code == 409

            def undo_route(entry):
                return "/v1/ai/changes/" + entry["change_id"] + "/undo"

            foreign, foreign_token = _create_user(client, url, admin, anon, "foreign")
            try:
                other = {"Authorization": "Bearer " + foreign_token}
                assert api.post(undo_route(change), headers=other).status_code == 404
                assert api.post(rejected, headers=other).status_code == 404
                assert (
                    api.post(
                        confirm + "/preview",
                        headers=other,
                        json={"target_id": suggestion_id, "action": "apply"},
                    ).status_code
                    == 404
                )
            finally:
                client.delete(
                    url + "/auth/v1/admin/users/" + foreign, headers=admin
                ).raise_for_status()
            inverse = {}
            if corpus_wide:
                assert api.post(undo_route(change), headers=auth, json=body).status_code == 428
                inverse = permit("undo", change["change_id"])
            with _fail_revision_commit(db, draft["id"]):
                failed = api.post(undo_route(change), headers=auth, json=inverse)
                assert failed.status_code == 503, failed.text
            assert read(path) == after
            undone = api.post(undo_route(change), headers=auth, json=inverse)
            assert undone.status_code == 200, undone.text
            group = undone.json()
            assert group["reverted_change_id"] == change["change_id"]
            assert [e["reverts"] for e in group["reverts"]] == [
                e["change_id"] for e in original_changes
            ]
            for changed, reverted in zip(original_changes, group["reverts"], strict=True):
                assert reverted["previous_value"] == changed["new_value"]
                assert reverted["new_value"] == changed["previous_value"]
                replay = api.post(undo_route(changed), headers=auth).json()
                assert replay["operation_id"] == group["operation_id"]
                assert replay["revert"] == reverted
            assert read(path + "/nodes/1")["data"]["features"]["lemma"] == "first"
            assert len(read(path + "/versions")["data"]["versions"]) == len(before_versions) + 2
            assert len(read(history, corpus=draft["corpus"])["entries"]) == 2 * len(
                original_changes
            )
            assert read(suggestions)["suggestions"][0]["suggestion"]["status"] == "applied"
        finally:
            keys = db.execute(
                "SELECT name FROM storage.objects WHERE bucket_id=%s AND name LIKE %s",
                (DRAFT_BUCKET, owner + "/ai/%"),
            ).fetchall()
            for (key,) in keys:
                client.delete(
                    f"{url}/storage/v1/object/{DRAFT_BUCKET}/{key}", headers=admin
                ).raise_for_status()
            client.delete(f"{url}/storage/v1/object/{JOB_BUCKET}/{job_key}", headers=admin)
            db.execute("DELETE FROM public.corpus_ai_drafts WHERE owner=%s", (owner,))
            db.execute("DELETE FROM public.conversion_jobs WHERE id=%s", (job,))
            client.delete(url + "/auth/v1/admin/users/" + owner, headers=admin).raise_for_status()
