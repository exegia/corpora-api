"""Real local Auth/PostgREST creation checks; only the Hub boundary is simulated."""

import hashlib
import importlib
import io
import json
import os
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from test_browser_selection import HTML
from test_browser_selection import case as browser_case
from test_corpus_hub_publish import real_archive
from test_project_cusx_verify import cusx_package
from test_project_epub_verify import epub
from test_project_pdf_verify import case as pdf_case
from test_project_pdf_verify import pdf

from corpora_api import corpus_creation as creation
from corpora_api.auth import verify_user_token
from corpora_api.corpus_hub_provision import VerifiedPrivateRepository
from corpora_api.corpus_metadata import CorpusMetadataError
from corpora_api.corpus_provision_dispatch import CorpusProvisionDispatcher
from corpora_api.corpus_provision_observation import CorpusProvisionHubObserver

pytestmark = pytest.mark.skipif(
    not os.getenv("CORPORA_TEST_LOCAL_SUPABASE"), reason="requires disposable local Supabase"
)


@pytest.mark.usefixtures("local_session_rpc")
def test_creation_sessions_retries_and_privileges(monkeypatch, tmp_path):
    psycopg = pytest.importorskip("psycopg")
    url, dsn = os.environ["API_URL"].rstrip("/"), os.environ["DB_URL"]
    assert urlparse(url).hostname in {"localhost", "127.0.0.1", "::1"}
    assert urlparse(dsn).hostname in {"localhost", "127.0.0.1", "::1"}
    anon, service = os.environ["ANON_KEY"], os.environ["SERVICE_ROLE_KEY"]
    for key, value in {
        "SUPABASE_URL": url,
        "SUPABASE_INGEST_API_KEY": os.environ["PUBLISHABLE_KEY"],
        "SUPABASE_SERVICE_ROLE_KEY": service,
        "SUPABASE_JWKS_URL": url + "/auth/v1/.well-known/jwks.json",
        "SUPABASE_JWT_ISSUER": url + "/auth/v1",
        "HF_CORPUS_ORGANIZATION": "fixture",
        "HF_CORPUS_PROVISION_TOKEN": "test-placeholder",
        "HF_CORPUS_READ_TOKEN": "test-placeholder",
        "CORPORA_CORPUS_CREATION_ENABLED": "1",
    }.items():
        monkeypatch.setenv(key, value)
    migrations = Path(__file__).resolve().parents[2] / "supabase/migrations"
    users = []
    entered, release = threading.Event(), threading.Event()
    calls = []
    sha = "a" * 40

    def worker(actor, corpus, **_):
        calls.append(corpus)
        entered.set()
        assert release.wait(10)
        return VerifiedPrivateRepository(
            UUID(corpus), 1, "fixture/corpus-" + corpus, "dataset", sha
        )

    def hub(request):
        repo = request.url.path.removeprefix("/api/datasets/")
        return httpx.Response(
            200,
            stream=httpx.ByteStream(json.dumps({"id": repo, "private": True, "sha": sha}).encode()),
        )

    monkeypatch.setattr(
        creation,
        "CorpusProvisionDispatcher",
        lambda *args: CorpusProvisionDispatcher(*args, worker=worker),
    )

    class TestObserver(CorpusProvisionHubObserver):
        def __init__(self, token):
            super().__init__(token, transport_factory=lambda: httpx.MockTransport(hub))

    monkeypatch.setattr(creation, "CorpusProvisionHubObserver", TestObserver)
    app = importlib.import_module("corpora_api.app").app
    with psycopg.connect(dsn, autocommit=True) as db, httpx.Client(timeout=15) as auth:
        # This fixture owns only a new, empty local registry.
        assert db.execute(
            "SELECT to_regclass('public.corpora_corpus_metadata') IS NULL"
        ).fetchone()[0]
        assert db.execute("SELECT to_regnamespace('corpora_session_guard') IS NULL").fetchone()[0]
        existing_functions = {
            row[0]
            for row in db.execute(
                "SELECT oid FROM pg_proc WHERE pronamespace='public'::regnamespace"
            ).fetchall()
        }
        try:
            for suffix in (
                "corpus_metadata_registry",
                "corpus_content_versions",
                "restricted_session_guard",
                "restricted_provision_admission",
                "restricted_provision_outcomes",
                "corpus_creation_rpc",
                "corpus_metadata_api",
                "corpus_initial_import",
                "corpus_access_lifecycle",
                "corpus_version_history",
                "corpus_version_save",
                "corpus_edit_intents",
                "corpus_save_reconciliation",
                "uncertain_creation_discard",
                "unstaged_save_recovery",
                "corpus_reader_sharing",
                "uncertain_import_recovery",
            ):
                db.execute(next(migrations.glob("*_" + suffix + ".sql")).read_text())
            for _ in range(3):
                response = auth.post(
                    url + "/auth/v1/signup",
                    headers={"apikey": anon},
                    json={"email": f"{uuid4()}@example.org", "password": str(uuid4())},
                )
                assert response.status_code == 200
                token = response.json()["access_token"]
                users.append((verify_user_token(token), token))
            owner, foreign, admin = users
            db.execute(
                "INSERT INTO corpora_session_guard.superadmins(user_id) VALUES (%s)",
                (admin[0]["sub"],),
            )
            # Wait for PostgREST's schema reload without attempting admission.
            deadline = time.monotonic() + 10
            while True:
                response = auth.get(
                    url + "/rest/v1/",
                    headers={"apikey": service, "Authorization": "Bearer " + service},
                )
                if (
                    response.status_code == 200
                    and "/rpc/corpora_begin_version_save" in response.json().get("paths", {})
                ):
                    break
                assert time.monotonic() < deadline
                time.sleep(0.1)
            with TestClient(app) as api:

                def headers(user):
                    return {"Authorization": "Bearer " + user[1]}

                corpus = str(uuid4())
                body = {"id": corpus, "title": "Local creation fixture"}
                path = "/v1/corpora/" + corpus
                assert api.post("/v1/corpora", json=body).status_code == 401
                with ThreadPoolExecutor(max_workers=1) as pool:
                    first = pool.submit(api.post, "/v1/corpora", headers=headers(owner), json=body)
                    if not entered.wait(10):
                        early = first.result(timeout=2)
                        pytest.fail(f"Creation did not dispatch: {early.status_code} {early.text}")
                    pending = api.post("/v1/corpora", headers=headers(owner), json=body)
                    assert pending.status_code == 202 and pending.json()["state"] == "provisioning"
                    assert api.get(path, headers=headers(foreign)).status_code == 404
                    assert (
                        api.post("/v1/corpora", headers=headers(foreign), json=body).status_code
                        == 409
                    )
                    assert (
                        api.post(
                            "/v1/corpora", headers=headers(owner), json={**body, "title": "Changed"}
                        ).status_code
                        == 409
                    )
                    release.set()
                    created = first.result(timeout=15)
                assert created.status_code == 201, created.text
                assert created.json()["bootstrap_sha"] == sha
                assert (
                    api.post("/v1/corpora", headers=headers(owner), json=body).json()
                    == created.json()
                )
                assert api.get(path, headers=headers(admin)).json() == created.json()
                assert calls == [corpus]

                metadata_path = path + "/metadata"
                assert not db.execute(
                    "SELECT has_column_privilege('service_role',"
                    "'public.corpora_corpus_metadata','title','UPDATE')"
                ).fetchone()[0]
                assert not db.execute(
                    "SELECT has_column_privilege('service_role',"
                    "'public.corpora_corpus_metadata','id','INSERT')"
                ).fetchone()[0]
                metadata = api.get(metadata_path, headers=headers(owner))
                assert metadata.status_code == 200
                assert metadata.json()["revision"] == 1
                assert "hf_repo_id" not in metadata.json()
                assert api.get(metadata_path, headers=headers(foreign)).status_code == 404
                assert api.get("/v1/corpora", headers=headers(foreign)).json()["items"] == []
                assert (
                    api.get(
                        "/v1/corpora",
                        headers=headers(foreign),
                        params={"owner_id": owner[0]["sub"]},
                    ).status_code
                    == 404
                )
                assert (
                    api.get(
                        "/v1/corpora", headers=headers(admin), params={"owner_id": owner[0]["sub"]}
                    ).json()["items"][0]["id"]
                    == corpus
                )
                renamed = api.patch(
                    metadata_path,
                    headers=headers(admin),
                    json={"expected_revision": 1, "title": "Renamed corpus"},
                )
                assert renamed.status_code == 200 and renamed.json()["revision"] == 2
                # Editing the title cannot alter creation-request idempotency.
                assert (
                    api.post("/v1/corpora", headers=headers(owner), json=body).json()
                    == created.json()
                )
                assert (
                    api.post(
                        "/v1/corpora",
                        headers=headers(owner),
                        json={**body, "title": "Renamed corpus"},
                    ).status_code
                    == 409
                )
                assert (
                    api.patch(
                        metadata_path,
                        headers=headers(foreign),
                        json={"expected_revision": 2, "title": "Foreign"},
                    ).status_code
                    == 404
                )
                barrier = threading.Barrier(2)

                def concurrent_edit(language):
                    barrier.wait(timeout=5)
                    return api.patch(
                        metadata_path,
                        headers=headers(owner),
                        json={"expected_revision": 2, "language": language},
                    )

                with ThreadPoolExecutor(max_workers=2) as pool:
                    edits = list(pool.map(concurrent_edit, ("en", "fr")))
                assert sorted(x.status_code for x in edits) == [200, 409]
                props = {"source": {"edition": "2026", "complete": True}, "tags": ["test"]}
                saved = api.patch(
                    metadata_path,
                    headers=headers(owner),
                    json={"expected_revision": 3, "properties": props, "description": "Example"},
                )
                assert saved.status_code == 200 and saved.json()["revision"] == 4
                assert api.get(metadata_path, headers=headers(owner)).json()["properties"] == props
                # Valid escaped text can exceed the default 64 KiB RPC bound.
                large_fields = {
                    "description": "\u0001" * 10000,
                    "properties": {"text": "x" * 16000},
                }
                large = api.patch(
                    metadata_path,
                    headers=headers(owner),
                    json={"expected_revision": 4, **large_fields},
                )
                assert large.status_code == 200 and large.json()["revision"] == 5
                large_read = api.get(metadata_path, headers=headers(owner))
                assert large_read.status_code == 200
                assert large_read.json()["description"] == large_fields["description"]
                assert (
                    api.patch(
                        metadata_path,
                        headers=headers(owner),
                        json={"expected_revision": 4, "owner_id": foreign[0]["sub"]},
                    ).status_code
                    == 422
                )

                # Browser JWTs cannot use service RPCs, including forged actor claims.
                params = {
                    "p_actor": owner[0]["sub"],
                    "p_session": owner[0]["session_id"],
                    "p_token_exp": owner[0]["exp"],
                    "p_corpus": corpus,
                }
                archive = real_archive(tmp_path)
                with io.BytesIO(archive) as data:
                    with zipfile.ZipFile(data, "a", zipfile.ZIP_DEFLATED) as fixture:
                        fixture.writestr("sources/book.epub", epub())
                        fixture.writestr("sources/book.pdf", pdf())
                        fixture.writestr("sources/book.cusx", cusx_package()[0])
                        fixture.writestr("sources/book.html", HTML)
                    archive = data.getvalue()
                import_operation = _exercise_import_rpc(
                    api, params, owner, foreign, db, archive, monkeypatch
                )
                history_path = path + "/versions"
                assert api.get(history_path).status_code == 401
                assert api.get(history_path, headers=headers(foreign)).status_code == 404
                for editor in (owner, admin):
                    version_page = api.get(
                        history_path, headers=headers(editor), params={"limit": 1}
                    )
                    assert version_page.status_code == 200, version_page.text
                    assert version_page.json()["current_sequence"] == 1
                    assert version_page.json()["versions"][0]["sequence"] == 1
                    assert version_page.json()["versions"][0]["operation_id"] == import_operation
                    assert version_page.json()["next_before"] is None
                    empty_page = api.get(
                        history_path, headers=headers(editor), params={"before": 1}
                    )
                    assert empty_page.status_code == 200 and empty_page.json()["versions"] == []
                assert (
                    api.get(history_path, headers=headers(owner), params={"limit": 101}).status_code
                    == 422
                )
                _exercise_history_paging(api, db, owner, foreign, admin)
                for token in (anon, foreign[1], owner[1]):
                    denied = auth.post(
                        url + "/rest/v1/rpc/corpora_get_creation",
                        headers={"apikey": anon, "Authorization": "Bearer " + token},
                        json=params,
                    )
                    assert denied.status_code in (401, 403, 404)
                    denied_history = auth.post(
                        url + "/rest/v1/rpc/corpora_list_corpus_versions",
                        headers={"apikey": anon, "Authorization": "Bearer " + token},
                        json={**params, "p_before": None, "p_limit": 10},
                    )
                    assert denied_history.status_code in (401, 403, 404)
                    denied_save = auth.post(
                        url + "/rest/v1/rpc/corpora_version_save_base",
                        headers={"apikey": anon, "Authorization": "Bearer " + token},
                        json={"p_operation": str(uuid4()), "p_claim": str(uuid4())},
                    )
                    assert denied_save.status_code in (401, 403, 404)
                for role in ("anon", "authenticated", "service_role"):
                    for table in (
                        "auth.sessions",
                        "corpora_session_guard.superadmins",
                        "public.corpora_corpus_provision_ops",
                        "public.corpora_corpus_bootstrap",
                    ):
                        assert not db.execute(
                            "SELECT has_table_privilege(%s,%s,'UPDATE')", (role, table)
                        ).fetchone()[0]
                for (signature,) in db.execute(
                    "SELECT oid::regprocedure::text FROM pg_proc "
                    "WHERE pronamespace='public'::regnamespace AND proname IN "
                    "('corpora_begin_creation','corpora_get_creation','corpora_observe_provision',"
                    "'corpora_finalize_creation','corpora_find_creation_result',"
                    "'corpora_mark_creation_uncertain','corpora_get_metadata',"
                    "'corpora_list_metadata','corpora_patch_metadata','corpora_get_import',"
                    "'corpora_begin_import','corpora_stage_import','corpora_complete_import',"
                    "'corpora_find_import_result','corpora_mark_import_uncertain')"
                ).fetchall():
                    for role in ("anon", "authenticated", "service_role"):
                        assert db.execute(
                            "SELECT has_function_privilege(%s,%s,'EXECUTE')", (role, signature)
                        ).fetchone()[0] == (role == "service_role")

                # A committed admission whose acknowledgement is lost must not dispatch.
                original_call = creation.CreationRPC.call
                lost_id = str(uuid4())

                def lost_ack(self, name, params):
                    result = original_call(self, name, params)
                    if name == "corpora_begin_creation":
                        raise CorpusMetadataError("Simulated lost acknowledgement")
                    return result

                with monkeypatch.context() as patch:
                    patch.setattr(creation.CreationRPC, "call", lost_ack)
                    assert (
                        api.post(
                            "/v1/corpora", headers=headers(owner), json={**body, "id": lost_id}
                        ).status_code
                        == 503
                    )
                retry = api.post(
                    "/v1/corpora", headers=headers(owner), json={**body, "id": lost_id}
                )
                assert retry.status_code == 202 and retry.json()["state"] == "provisioning"
                assert calls == [corpus]
                first_page = api.get(
                    "/v1/corpora", headers=headers(owner), params={"limit": 1}
                ).json()
                second_page = api.get(
                    "/v1/corpora",
                    headers=headers(owner),
                    params={"limit": 1, "after": first_page["next_cursor"]},
                ).json()
                assert [first_page["items"][0]["id"], second_page["items"][0]["id"]] == sorted(
                    [corpus, lost_id]
                )
                assert second_page["next_cursor"] is None

                # Only a superadmin can discard an old, uncertain creation, exactly once.
                provision_id = db.execute(
                    "SELECT id FROM public.corpora_corpus_provision_ops WHERE corpus_id=%s",
                    (lost_id,),
                ).fetchone()[0]
                db.execute(
                    "UPDATE public.corpora_corpus_provision_ops SET state='uncertain' WHERE id=%s",
                    (provision_id,),
                )
                rpc = creation.CreationRPC()
                target = {**creation._session(admin[0]), "p_corpus": lost_id, "p_revision": 1}
                assert rpc.call("corpora_uncertain_discard_target", target) == {
                    "status": "conflict"
                }
                assert rpc.call(
                    "corpora_uncertain_discard_target", {**target, **creation._session(foreign[0])}
                ) == {"status": "not_found"}
                # Simulate elapsed time only in this disposable local test database.
                with db.transaction():
                    db.execute(
                        "ALTER TABLE public.corpora_corpus_provision_ops "
                        "DISABLE TRIGGER corpora_corpus_validate_provision"
                    )
                    db.execute(
                        "UPDATE public.corpora_corpus_provision_ops "
                        "SET claimed_at=clock_timestamp()-interval '61 seconds' WHERE id=%s",
                        (provision_id,),
                    )
                    db.execute(
                        "ALTER TABLE public.corpora_corpus_provision_ops "
                        "ENABLE TRIGGER corpora_corpus_validate_provision"
                    )
                assert rpc.call("corpora_uncertain_discard_target", target)["status"] == "ok"
                discard = {**target, "p_operation": str(uuid4()), "p_observed_sha": "a" * 40}
                assert rpc.call(
                    "corpora_begin_uncertain_discard", {**discard, **creation._session(foreign[0])}
                ) == {"status": "not_found"}
                claimed = rpc.call("corpora_begin_uncertain_discard", discard)
                assert claimed["status"] == "claimed"
                assert rpc.call("corpora_begin_uncertain_discard", discard)["state"] == "executing"
                assert (
                    rpc.call(
                        "corpora_finish_corpus_deletion",
                        {
                            "p_operation": discard["p_operation"],
                            "p_claim": claimed["claim_id"],
                            "p_completed": True,
                        },
                    )
                    is True
                )
                assert (
                    rpc.call(
                        "corpora_uncertain_discard_status",
                        {k: v for k, v in discard.items() if k != "p_observed_sha"},
                    )["state"]
                    == "completed"
                )
                for role in ("anon", "authenticated", "service_role"):
                    assert not db.execute(
                        "SELECT has_table_privilege("
                        "%s,'public.corpora_corpus_uncertain_discards','INSERT')",
                        (role,),
                    ).fetchone()[0]
                for (signature,) in db.execute(
                    "SELECT oid::regprocedure::text FROM pg_proc "
                    "WHERE pronamespace='public'::regnamespace AND proname IN "
                    "('corpora_uncertain_discard_target','corpora_uncertain_discard_status',"
                    "'corpora_begin_uncertain_discard')"
                ).fetchall():
                    for role in ("anon", "authenticated", "service_role"):
                        assert db.execute(
                            "SELECT has_function_privilege(%s,%s,'EXECUTE')", (role, signature)
                        ).fetchone()[0] == (role == "service_role")

                # Accepted work may start/finish after logout; new attempts may not.
                entered.clear()
                release.clear()
                after_logout = str(uuid4())
                with ThreadPoolExecutor(max_workers=1) as pool:
                    accepted = pool.submit(
                        api.post,
                        "/v1/corpora",
                        headers=headers(owner),
                        json={**body, "id": after_logout},
                    )
                    assert entered.wait(10)
                    logout = auth.post(
                        url + "/auth/v1/logout", headers={"apikey": anon, **headers(owner)}
                    )
                    assert logout.status_code == 204
                    assert api.get(path, headers=headers(owner)).status_code == 401
                    assert api.get(history_path, headers=headers(owner)).status_code == 401
                    assert api.get(metadata_path, headers=headers(owner)).status_code == 401
                    assert api.get("/v1/corpora", headers=headers(owner)).status_code == 401
                    from fastapi import HTTPException

                    with pytest.raises(HTTPException) as revoked:
                        creation.CreationRPC().call(
                            "corpora_get_import", {**params, "p_operation": import_operation}
                        )
                    assert revoked.value.status_code == 401
                    assert (
                        api.patch(
                            metadata_path,
                            headers=headers(owner),
                            json={"expected_revision": 4, "description": None},
                        ).status_code
                        == 401
                    )
                    assert (
                        api.post(
                            "/v1/corpora", headers=headers(owner), json={**body, "id": str(uuid4())}
                        ).status_code
                        == 401
                    )
                    release.set()
                    assert accepted.result(timeout=15).status_code == 201
                assert (
                    api.get("/v1/corpora/" + after_logout, headers=headers(admin)).json()["state"]
                    == "repository_created"
                )
                assert len(calls) == 2
                archive = _exercise_real_edit_route(
                    api, corpus, admin, foreign, monkeypatch, archive, db
                )
                _exercise_access_lifecycle(
                    api,
                    corpus,
                    after_logout,
                    owner,
                    foreign,
                    admin,
                    db,
                    monkeypatch,
                    archive,
                    head_sha="9" * 40,
                    version_count=5,
                )
                assert api.get(history_path, headers=headers(admin)).status_code == 404
        finally:
            release.set()
            # Empty local registry was asserted above; remove only its fixture schema.
            db.execute("DROP SCHEMA IF EXISTS corpora_session_guard CASCADE")
            for table in (
                "readers",
                "uncertain_discards",
                "version_intents",
                "version_saves",
                "deletions",
                "access",
                "imports",
                "heads",
                "versions",
                "publication_claims",
                "staged_inputs",
                "write_ops",
                "bootstrap",
                "provision_ops",
                "metadata",
            ):
                db.execute("DROP TABLE IF EXISTS public.corpora_corpus_" + table + " CASCADE")
            functions = db.execute(
                "SELECT oid, oid::regprocedure::text FROM pg_proc "
                "WHERE pronamespace='public'::regnamespace AND proname LIKE 'corpora_%'"
            ).fetchall()
            for oid, signature in functions:
                # Function identifiers are catalog-derived, not request input.
                if oid not in existing_functions:
                    db.execute("DROP FUNCTION " + signature + " CASCADE")
            for claims, _ in users:
                deleted = auth.delete(
                    url + "/auth/v1/admin/users/" + claims["sub"],
                    headers={"apikey": service, "Authorization": "Bearer " + service},
                )
                assert deleted.status_code == 200
                assert (
                    db.execute(
                        "SELECT count(*) FROM auth.users WHERE id=%s", (claims["sub"],)
                    ).fetchone()[0]
                    == 0
                )


def _exercise_history_paging(api, db, owner, foreign, admin):
    """Create synthetic, constraint-valid rows to exercise actual SQL paging."""
    corpus, provision, provision_claim = (str(uuid4()) for _ in range(3))
    actor, session = owner[0]["sub"], owner[0]["session_id"]
    repo = "fixture/corpus-" + corpus
    db.execute(
        "INSERT INTO public.corpora_corpus_metadata (id,owner_id,title,hf_repo_id,hf_repo_type) "
        "VALUES (%s,%s,'History fixture',%s,'dataset')",
        (corpus, actor, repo),
    )
    db.execute(
        "INSERT INTO public.corpora_corpus_provision_ops "
        "(id,corpus_id,actor_id,session_id,repo_id,repo_type) VALUES (%s,%s,%s,%s,%s,'dataset')",
        (provision, corpus, actor, session, repo),
    )
    db.execute(
        "UPDATE public.corpora_corpus_provision_ops SET state='executing',worker_claim=%s "
        "WHERE id=%s",
        (provision_claim, provision),
    )
    with db.transaction():
        db.execute(
            "INSERT INTO public.corpora_corpus_bootstrap VALUES (%s,%s,%s,%s,DEFAULT)",
            (corpus, provision, provision_claim, "d" * 40),
        )
        db.execute(
            "UPDATE public.corpora_corpus_provision_ops SET state='completed' WHERE id=%s",
            (provision,),
        )
    parent = None
    for sequence in range(1, 4):
        operation, claim, publication = (str(uuid4()) for _ in range(3))
        commit, stage = str(sequence) * 40, "abc"[sequence - 1] * 40
        base = parent or "d" * 40
        db.execute(
            "INSERT INTO public.corpora_corpus_write_ops "
            "(id,corpus_id,actor_id,session_id,expected_sequence,expected_parent_sha,"
            "input_sha256,input_format) VALUES (%s,%s,%s,%s,%s,%s,%s,'corpus')",
            (operation, corpus, actor, session, sequence - 1, parent, "e" * 64),
        )
        db.execute(
            "UPDATE public.corpora_corpus_write_ops SET state='executing',worker_claim=%s "
            "WHERE id=%s",
            (claim, operation),
        )
        db.execute(
            "INSERT INTO public.corpora_corpus_staged_inputs "
            "(operation_id,corpus_id,worker_claim,repo_id,repo_type,input_format,input_sha256,"
            "archive_size,requested_base_sha,stage_sha,stage_ref,stage_path) "
            "VALUES (%s,%s,%s,%s,'dataset','corpus',%s,100,%s,%s,%s,%s)",
            (
                operation,
                corpus,
                claim,
                repo,
                "e" * 64,
                base,
                stage,
                "corpora-stage-" + operation,
                ".corpora-staging/" + operation + "/" + claim + ".corpus",
            ),
        )
        db.execute(
            "INSERT INTO public.corpora_corpus_publication_claims "
            "(operation_id,corpus_id,stage_claim,publication_claim) VALUES (%s,%s,%s,%s)",
            (operation, corpus, claim, publication),
        )
        with db.transaction():
            db.execute(
                "INSERT INTO public.corpora_corpus_versions "
                "(corpus_id,sequence,commit_sha,parent_sha,operation_id,publication_claim,"
                "retained_ref) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (
                    corpus,
                    sequence,
                    commit,
                    parent,
                    operation,
                    publication,
                    "corpora-op-" + operation,
                ),
            )
            if sequence == 1:
                db.execute(
                    "INSERT INTO public.corpora_corpus_heads VALUES (%s,%s,%s)",
                    (corpus, sequence, commit),
                )
                db.execute(
                    "UPDATE public.corpora_corpus_metadata SET state='ready' WHERE id=%s", (corpus,)
                )
            else:
                db.execute(
                    "UPDATE public.corpora_corpus_heads SET sequence=%s,commit_sha=%s "
                    "WHERE corpus_id=%s",
                    (sequence, commit, corpus),
                )
            db.execute(
                "UPDATE public.corpora_corpus_write_ops SET state='completed' WHERE id=%s",
                (operation,),
            )
        parent = commit
    db.execute(
        "UPDATE public.corpora_corpus_access SET visibility='public' WHERE corpus_id=%s", (corpus,)
    )
    path = f"/v1/corpora/{corpus}/versions"

    def headers(user):
        return {"Authorization": "Bearer " + user[1]}

    assert api.get(path).status_code == 401
    assert api.get(path, headers=headers(foreign)).status_code == 404
    first = api.get(path, headers=headers(owner), params={"limit": 2}).json()
    assert first["current_sequence"] == 3
    assert [version["sequence"] for version in first["versions"]] == [3, 2]
    assert first["next_before"] == 2
    second = api.get(
        path, headers=headers(admin), params={"limit": 2, "before": first["next_before"]}
    ).json()
    assert [version["sequence"] for version in second["versions"]] == [1]
    assert second["next_before"] is None
    rpc = creation.CreationRPC()
    operation = str(uuid4())
    params = {
        **creation._session(owner[0]),
        "p_corpus": corpus,
        "p_operation": operation,
        "p_sequence": 3,
        "p_parent": "3" * 40,
        "p_digest": "f" * 64,
        "p_size": 123,
    }
    assert rpc.call("corpora_begin_version_save", {**params, **creation._session(foreign[0])}) == {
        "status": "not_found"
    }
    barrier = threading.Barrier(2)

    def begin(_):
        barrier.wait(timeout=5)
        return creation.CreationRPC().call("corpora_begin_version_save", params)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(begin, range(2)))
    assert sorted(result["status"] for result in results) == ["claimed", "existing"]
    claim = next(result["claim_id"] for result in results if result["status"] == "claimed")
    assert rpc.call("corpora_begin_version_save", {**params, "p_size": 124})["status"] == "conflict"
    base = rpc.call("corpora_version_save_base", {"p_operation": operation, "p_claim": claim})
    assert base["sequence"] == 3 and base["commit_sha"] == "3" * 40
    assert base["archive_size"] == 100 and base["archive_sha256"] == "e" * 64
    assert (
        rpc.call(
            "corpora_version_save_base",
            {
                "p_operation": operation,
                "p_claim": str(uuid4()),
            },
        )
        is None
    )
    publication = str(uuid4())
    staged = {
        "p_operation": operation,
        "p_claim": claim,
        "p_stage_sha": "9" * 40,
        "p_publication": publication,
    }
    assert rpc.call("corpora_stage_version_save", staged) is True
    assert rpc.call("corpora_stage_version_save", staged) is False
    completed = {
        "p_operation": operation,
        "p_claim": claim,
        "p_publication": publication,
        "p_sha": "4" * 40,
    }
    assert rpc.call("corpora_complete_version_save", completed) is True
    assert rpc.call("corpora_complete_version_save", completed) is True
    assert rpc.call("corpora_complete_version_save", {**completed, "p_sha": "5" * 40}) is False
    assert rpc.call("corpora_find_version_save_result", completed) is True
    access = rpc.call(
        "corpora_read_corpus_access",
        {
            **creation._session(owner[0]),
            "p_corpus": corpus,
        },
    )
    assert access["head"]["sequence"] == 4
    assert access["head"]["archive_size"] == 123
    assert access["head"]["archive_sha256"] == "f" * 64
    assert api.get(path, headers=headers(owner)).json()["current_sequence"] == 4
    assert (
        rpc.call(
            "corpora_begin_version_save",
            {
                **params,
                "p_operation": str(uuid4()),
            },
        )["status"]
        == "conflict"
    )
    assert (
        rpc.call(
            "corpora_version_save_base",
            {
                "p_operation": operation,
                "p_claim": claim,
            },
        )
        is None
    )
    old = rpc.call(
        "corpora_get_restore_source",
        {
            **creation._session(owner[0]),
            "p_corpus": corpus,
            "p_sequence": 2,
        },
    )
    assert old["sequence"] == 2 and old["commit_sha"] == "2" * 40
    assert old["archive_size"] == 100 and old["archive_sha256"] == "e" * 64
    assert rpc.call(
        "corpora_get_restore_source",
        {
            **creation._session(foreign[0]),
            "p_corpus": corpus,
            "p_sequence": 2,
        },
    ) == {"status": "not_found"}
    edit_operation = str(uuid4())
    intent_params = {
        **creation._session(owner[0]),
        "p_corpus": corpus,
        "p_operation": edit_operation,
        "p_intent": "a" * 64,
    }
    assert rpc.call("corpora_get_edit_intent", intent_params) == {"status": "absent"}
    edit_params = {
        **intent_params,
        "p_sequence": 4,
        "p_parent": "4" * 40,
        "p_digest": "b" * 64,
        "p_size": 200,
        "p_kind": "restore",
        "p_restore": 2,
    }
    barrier = threading.Barrier(2)

    def begin_edit(index):
        barrier.wait(timeout=5)
        # The same edit may compile to different archive bytes on a retry.
        return creation.CreationRPC().call(
            "corpora_begin_corpus_edit",
            {
                **edit_params,
                "p_digest": ("b" if index == 0 else "c") * 64,
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        edits = list(pool.map(begin_edit, range(2)))
    assert sorted(edit["status"] for edit in edits) == ["claimed", "existing"]
    assert db.execute(
        "SELECT kind,restore_sequence FROM public.corpora_corpus_version_intents "
        "WHERE operation_id=%s",
        (edit_operation,),
    ).fetchone() == ("restore", 2)
    assert rpc.call("corpora_get_edit_intent", intent_params)["status"] == "existing"
    assert rpc.call("corpora_get_edit_intent", {**intent_params, "p_intent": "d" * 64}) == {
        "status": "conflict"
    }
    assert rpc.call(
        "corpora_get_edit_intent",
        {
            **intent_params,
            **creation._session(foreign[0]),
        },
    ) == {"status": "not_found"}
    db.execute(
        "UPDATE public.corpora_corpus_access SET visibility='private',deleted_at=now() "
        "WHERE corpus_id=%s",
        (corpus,),
    )
    assert api.get(path, headers=headers(admin)).status_code == 404


def _exercise_import_rpc(api, session, owner, foreign, db, archive, monkeypatch):
    """Real admission/finalization SQL with synthetic, internal Hub attestations."""
    rpc = creation.CreationRPC()
    operation = str(uuid4())
    params = {
        **session,
        "p_operation": operation,
        "p_revision": 5,
        "p_digest": hashlib.sha256(archive).hexdigest(),
        "p_size": len(archive),
    }
    denied = {**params, **creation._session(foreign[0])}
    assert rpc.call("corpora_begin_import", denied) == {"status": "not_found"}
    unstaged = {**params, "p_operation": str(uuid4())}
    first = rpc.call("corpora_begin_import", unstaged)
    assert first["status"] == "claimed"
    assert (
        rpc.call(
            "corpora_mark_import_uncertain",
            {"p_operation": unstaged["p_operation"], "p_claim": first["claim_id"]},
        )
        is True
    )
    identity = {**session, "p_operation": unstaged["p_operation"]}
    assert rpc.call(
        "corpora_get_import_reconciliation", {**identity, **creation._session(foreign[0])}
    ) == {"status": "not_found"}
    assert rpc.call("corpora_get_import_reconciliation", identity)["state"] == "failed"
    assert (
        rpc.call(
            "corpora_stage_import",
            {
                "p_operation": unstaged["p_operation"],
                "p_claim": first["claim_id"],
                "p_stage_sha": "b" * 40,
                "p_publication": str(uuid4()),
            },
        )
        is False
    )
    barrier = threading.Barrier(2)

    def begin(_):
        barrier.wait(timeout=5)
        return creation.CreationRPC().call("corpora_begin_import", params)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(begin, range(2)))
    assert sorted(r["status"] for r in results) == ["claimed", "existing"]
    claim = next(r["claim_id"] for r in results if r["status"] == "claimed")
    assert rpc.call("corpora_begin_import", {**params, "p_digest": "e" * 64}) == {
        "status": "conflict"
    }
    assert rpc.call("corpora_begin_import", {**params, "p_operation": str(uuid4())}) == {
        "status": "conflict"
    }
    publication = str(uuid4())
    complete = {
        "p_operation": operation,
        "p_claim": claim,
        "p_publication": publication,
        "p_sha": "c" * 40,
    }
    assert rpc.call("corpora_complete_import", complete) is False
    stage = {
        "p_operation": operation,
        "p_claim": claim,
        "p_stage_sha": "b" * 40,
        "p_publication": publication,
    }
    assert rpc.call("corpora_stage_import", {**stage, "p_claim": str(uuid4())}) is False
    assert rpc.call("corpora_stage_import", stage) is True
    assert rpc.call("corpora_stage_import", stage) is False  # one publication dispatch
    assert rpc.call("corpora_complete_import", {**complete, "p_publication": str(uuid4())}) is False
    assert (
        rpc.call("corpora_mark_import_uncertain", {"p_operation": operation, "p_claim": claim})
        is True
    )
    target = rpc.call("corpora_get_import_reconciliation", {**session, "p_operation": operation})
    assert target["status"] == "ready" and target["mode"] == "import"
    assert target["expected_sequence"] == 0 and target["operation_id"] == operation
    from corpora_api import corpus_import_worker as import_worker

    resume_path = f"/v1/corpora/{session['p_corpus']}/imports/{operation}/resume"
    assert (
        api.post(resume_path, headers={"Authorization": "Bearer " + foreign[1]}).status_code == 404
    )
    with monkeypatch.context() as patch:

        def finish_verified(receipt, *, slot):
            assert receipt["operation_id"] == operation and receipt["mode"] == "import"
            assert rpc.call("corpora_complete_import", complete) is True

        patch.setattr(import_worker, "run_import_resume_worker", finish_verified)
        resumed = api.post(resume_path, headers={"Authorization": "Bearer " + owner[1]})
    assert resumed.status_code == 200 and resumed.json()["state"] == "completed"
    assert rpc.call("corpora_complete_import", complete) is True
    assert rpc.call("corpora_find_import_result", complete) is True
    assert rpc.call("corpora_find_import_result", {**complete, "p_sha": "f" * 40}) is False
    assert (
        rpc.call("corpora_mark_import_uncertain", {"p_operation": operation, "p_claim": claim})
        is False
    )
    result = rpc.call("corpora_get_import", {**session, "p_operation": operation})
    assert result["state"] == "completed" and result["sequence"] == 1
    assert rpc.call("corpora_begin_import", params) == result
    assert rpc.call("corpora_begin_import", {**params, "p_operation": str(uuid4())}) == {
        "status": "conflict"
    }
    assert db.execute(
        "SELECT m.state,m.revision,h.sequence,o.state FROM public.corpora_corpus_metadata m "
        "JOIN public.corpora_corpus_heads h ON h.corpus_id=m.id "
        "JOIN public.corpora_corpus_write_ops o ON o.corpus_id=m.id "
        "WHERE m.id=%s AND o.id=%s",
        (session["p_corpus"], operation),
    ).fetchone() == ("ready", 6, 1, "completed")
    for table in (
        "imports",
        "write_ops",
        "staged_inputs",
        "publication_claims",
        "versions",
        "heads",
    ):
        for privilege in ("INSERT", "UPDATE", "DELETE"):
            assert not db.execute(
                "SELECT has_table_privilege('service_role',%s,%s)",
                ("public.corpora_corpus_" + table, privilege),
            ).fetchone()[0]
    return operation


def _exercise_real_edit_route(api, corpus, admin, foreign, monkeypatch, archive, db):
    """Actual Auth, SQL and core edit; only remote Hub publication is simulated."""
    from corpus_validate import read_archive

    from corpora_api import corpus_edit_api as edit_api

    uploads = []

    async def transfer(_row, sha, path, *, max_bytes, timeout, sink):
        assert sha in ("c" * 40, "f" * 40, "5" * 40) and path == ".corpora/source.corpus"
        selected = uploads[2] if sha == "5" * 40 else archive
        assert max_bytes == len(selected)
        await sink(selected)

    def publish(claim, _filename, data, *, slot):
        uploads.append(data)
        publication = str(uuid4())
        rpc = creation.CreationRPC()
        params = {
            "p_operation": str(claim.operation_id),
            "p_claim": str(claim.claim_id),
            "p_publication": publication,
        }
        stage_sha, final_sha = [
            ("d" * 40, "e" * 40),
            ("6" * 40, "f" * 40),
            ("7" * 40, "5" * 40),
            ("8" * 40, "9" * 40),
        ][len(uploads) - 1]
        assert rpc.call("corpora_stage_version_save", {**params, "p_stage_sha": stage_sha}) is True
        if len(uploads) == 3:
            raise TimeoutError("Simulated ambiguous Hub response")
        assert rpc.call("corpora_complete_version_save", {**params, "p_sha": final_sha}) is True

    def reconcile_verified(target, *, slot):
        params = {
            "p_operation": target["operation_id"],
            "p_claim": target["claim_id"],
            "p_publication": target["publication_claim"],
            "p_sha": "5" * 40,
        }
        rpc = creation.CreationRPC()
        assert (
            rpc.call(
                "corpora_finish_save_reconciliation",
                {
                    **params,
                    "p_claim": str(uuid4()),
                },
            )
            is False
        )
        assert (
            rpc.call(
                "corpora_finish_save_reconciliation",
                {
                    **params,
                    "p_publication": str(uuid4()),
                },
            )
            is False
        )
        assert rpc.call("corpora_finish_save_reconciliation", params) is True
        assert rpc.call("corpora_finish_save_reconciliation", params) is True

    body = {
        "operation_id": str(uuid4()),
        "expected_sequence": 1,
        "expected_commit": "c" * 40,
        "changes": {"description": "Edited through the API"},
    }
    path = f"/v1/corpora/{corpus}/manifest"
    with monkeypatch.context() as patch:
        patch.setattr(edit_api.hub_reader, "transfer_authorized", transfer)

        def lose_before_staging(*args, **kwargs):
            raise TimeoutError("Simulated timeout before the staging receipt")

        patch.setattr(edit_api, "run_import_worker", lose_before_staging)
        lost_id = str(uuid4())
        lost = api.patch(
            path,
            headers={"Authorization": "Bearer " + admin[1]},
            json={**body, "operation_id": lost_id},
        )
        assert lost.status_code == 503
        lost_claim = db.execute(
            "SELECT worker_claim FROM public.corpora_corpus_write_ops WHERE id=%s", (lost_id,)
        ).fetchone()[0]
        reconcile_path = f"/v1/corpora/{corpus}/edits/{lost_id}/reconcile"
        assert (
            api.post(reconcile_path, headers={"Authorization": "Bearer " + foreign[1]}).status_code
            == 404
        )
        recovered = api.post(reconcile_path, headers={"Authorization": "Bearer " + admin[1]})
        assert recovered.status_code == 200 and recovered.json()["state"] == "failed"
        assert (
            api.post(reconcile_path, headers={"Authorization": "Bearer " + admin[1]}).json()
            == recovered.json()
        )
        assert (
            creation.CreationRPC().call(
                "corpora_stage_version_save",
                {
                    "p_operation": lost_id,
                    "p_claim": str(lost_claim),
                    "p_stage_sha": "b" * 40,
                    "p_publication": str(uuid4()),
                },
            )
            is False
        )

        patch.setattr(edit_api, "run_import_worker", publish)
        assert (
            api.patch(
                path, headers={"Authorization": "Bearer " + foreign[1]}, json=body
            ).status_code
            == 404
        )
        saved = api.patch(path, headers={"Authorization": "Bearer " + admin[1]}, json=body)
        assert saved.status_code == 201, saved.text
        assert saved.json()["sequence"] == 2
        retried = api.patch(path, headers={"Authorization": "Bearer " + admin[1]}, json=body)
        assert retried.status_code == 200 and retried.json() == saved.json()
        assert (
            api.patch(
                path,
                headers={"Authorization": "Bearer " + admin[1]},
                json={**body, "changes": {"description": "different"}},
            ).status_code
            == 409
        )
        restore_id = str(uuid4())
        restore_body = {
            "operation_id": restore_id,
            "expected_sequence": 2,
            "expected_commit": "e" * 40,
        }
        restored = api.post(
            f"/v1/corpora/{corpus}/versions/1/restore",
            headers={"Authorization": "Bearer " + admin[1]},
            json=restore_body,
        )
        assert restored.status_code == 201, restored.text
        assert restored.json()["sequence"] == 3
        assert (
            api.post(
                f"/v1/corpora/{corpus}/versions/1/restore",
                headers={"Authorization": "Bearer " + admin[1]},
                json=restore_body,
            ).status_code
            == 200
        )
        assert db.execute(
            "SELECT restore_sequence FROM public.corpora_corpus_version_intents "
            "WHERE operation_id=%s",
            (restore_id,),
        ).fetchone() == (1,)
        uncertain_id = str(uuid4())
        uncertain_body = {
            "operation_id": uncertain_id,
            "expected_sequence": 3,
            "expected_commit": "f" * 40,
            "changes": {"description": "Recovered"},
        }
        uncertain = api.patch(
            path, headers={"Authorization": "Bearer " + admin[1]}, json=uncertain_body
        )
        assert uncertain.status_code == 503
        reconcile_path = f"/v1/corpora/{corpus}/edits/{uncertain_id}/reconcile"
        assert (
            api.post(reconcile_path, headers={"Authorization": "Bearer " + foreign[1]}).status_code
            == 404
        )
        from corpora_api import corpus_import_worker

        patch.setattr(corpus_import_worker, "run_reconciliation_worker", reconcile_verified)
        recovered = api.post(reconcile_path, headers={"Authorization": "Bearer " + admin[1]})
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["state"] == "completed" and recovered.json()["sequence"] == 4
        assert (
            api.post(reconcile_path, headers={"Authorization": "Bearer " + admin[1]}).json()
            == recovered.json()
        )
        text_body = {
            "operation_id": str(uuid4()),
            "expected_sequence": 4,
            "expected_commit": "5" * 40,
            "text_feature": "text",
            "text": "We read ",
        }
        text_path = f"/v1/corpora/{corpus}/nodes/7"
        text_saved = api.patch(
            text_path, headers={"Authorization": "Bearer " + admin[1]}, json=text_body
        )
        assert text_saved.status_code == 201, text_saved.text
        assert text_saved.json()["sequence"] == 5
        assert (
            api.patch(
                text_path, headers={"Authorization": "Bearer " + admin[1]}, json=text_body
            ).status_code
            == 200
        )
    assert len(uploads) == 4
    assert read_archive(uploads[0], "manifest")["description"] == "Edited through the API"
    assert uploads[1] == archive
    assert read_archive(uploads[2], "manifest")["description"] == "Recovered"
    assert read_archive(uploads[3], "node", node=7)["text"] == "We read "
    return uploads[3]


def _exercise_access_lifecycle(
    api,
    corpus,
    empty_corpus,
    owner,
    foreign,
    admin,
    db,
    monkeypatch,
    archive,
    *,
    head_sha,
    version_count,
):
    from corpora_api import corpus_access_api as access
    from corpora_api import corpus_detail_api as detail
    from corpora_api.corpus_hub_deadline import DeadlineCorpusHubReader

    path = "/v1/corpora/" + corpus

    def header(user):
        return {"Authorization": "Bearer " + user[1]}

    hub_deleted, hub_calls = False, []

    def hub(request):
        nonlocal hub_deleted
        hub_calls.append(request.method)
        assert request.headers["authorization"] == "Bearer test-placeholder"
        if "/resolve/" in request.url.path:
            assert request.url.path.endswith("/resolve/" + head_sha + "/.corpora/source.corpus")
            return httpx.Response(200, stream=httpx.ByteStream(archive))
        if request.method == "DELETE":
            assert json.loads(request.content) == {
                "name": "corpus-" + corpus,
                "organization": "fixture",
                "type": "dataset",
            }
            assert db.execute(
                "SELECT deleted_at IS NOT NULL FROM public.corpora_corpus_access "
                "WHERE corpus_id=%s",
                (corpus,),
            ).fetchone()[0]
            hub_deleted = True
            return httpx.Response(200, stream=httpx.ByteStream(b"{}"))
        return httpx.Response(
            404 if hub_deleted else 200,
            stream=httpx.ByteStream(
                json.dumps(
                    {"id": "fixture/corpus-" + corpus, "private": True, "sha": head_sha}
                ).encode()
            ),
        )

    lifecycle = access.PrivateHubLifecycle
    monkeypatch.setattr(
        access, "PrivateHubLifecycle", lambda: lifecycle(lambda: httpx.MockTransport(hub))
    )
    monkeypatch.setattr(
        detail, "hub_reader", DeadlineCorpusHubReader(lambda: httpx.MockTransport(hub))
    )
    views = ("manifest", "index", "sections", "content", "nodes/3")

    def denied_reads(headers, code):
        before = len(hub_calls)
        for view in views:
            assert api.get(path + "/" + view, headers=headers).status_code == code
        assert len(hub_calls) == before

    def allowed_reads(headers):
        for view in views:
            result = api.get(path + "/" + view, headers=headers)
            assert result.status_code == 200, result.text
            assert result.headers["cache-control"] == "no-store"
            if view == "content":
                assert result.json()["passages"][0]["text"] == "We read gap and out."
                assert [t["node"] for p in result.json()["passages"] for t in p["tokens"]] == [
                    1,
                    2,
                    3,
                    4,
                    5,
                ]

    denied_reads({}, 404)
    denied_reads(header(foreign), 404)
    allowed_reads(header(admin))
    ref_body = {"corpus": corpus, "node": 1}
    assert api.post("/v1/refs", json=ref_body, headers=header(foreign)).status_code == 404
    assert api.post("/v1/refs", json=ref_body, headers=header(owner)).status_code == 401
    reference = api.post("/v1/refs", json=ref_body, headers=header(admin))
    assert reference.status_code == 200, reference.text
    reference_id = reference.json()["ref"]
    resolved = api.get("/v1/refs/resolve", params={"ref": reference_id}, headers=header(admin))
    assert resolved.status_code == 200 and resolved.json()["node"] == 1
    assert api.get(path + "/metadata").status_code == 404
    assert api.get(path + "/visibility").status_code == 404
    assert api.get(path + "/metadata", headers=header(foreign)).status_code == 404
    readers = path + "/readers"
    foreign_id = foreign[0]["sub"]
    foreign_email = db.execute(
        "SELECT email FROM auth.users WHERE id=%s", (foreign_id,)
    ).fetchone()[0]
    assert api.get("/v1/corpora/shared").status_code == 401
    assert (
        api.post(readers, headers=header(foreign), json={"email": foreign_email}).status_code == 404
    )
    assert api.put(readers + "/" + str(uuid4()), headers=header(admin)).status_code == 404
    grant = api.post(readers, headers=header(admin), json={"email": foreign_email.upper()})
    assert grant.status_code == 200 and grant.json()["user_id"] == foreign_id
    assert api.put(readers + "/" + foreign_id, headers=header(admin)).json()["present"] is True
    listed_readers = api.get(readers, headers=header(admin))
    assert (
        listed_readers.status_code == 200
        and listed_readers.json()["items"][0]["user_id"] == foreign_id
    )
    assert api.get(readers, headers=header(foreign)).status_code == 404
    assert api.get(path + "/metadata", headers=header(foreign)).status_code == 200
    allowed_reads(header(foreign))
    _exercise_project_linking_permissions(
        api, db, corpus, empty_corpus, head_sha, admin, foreign, owner
    )
    assert (
        api.get(
            "/v1/refs/resolve", params={"ref": reference_id}, headers=header(foreign)
        ).status_code
        == 200
    )
    shared = api.get("/v1/corpora/shared", headers=header(foreign))
    assert shared.status_code == 200 and corpus in [item["id"] for item in shared.json()["items"]]
    assert (
        api.patch(
            path + "/metadata",
            headers=header(foreign),
            json={"expected_revision": 6, "title": "Denied"},
        ).status_code
        == 404
    )
    assert api.delete(readers + "/" + foreign_id, headers=header(foreign)).status_code == 404
    revoked_reader = api.delete(readers + "/" + foreign_id, headers=header(admin))
    assert revoked_reader.status_code == 200 and revoked_reader.json()["present"] is False
    assert api.delete(readers + "/" + foreign_id, headers=header(admin)).json()["present"] is False
    denied_reads(header(foreign), 404)
    assert api.get("/v1/corpora/shared", headers=header(foreign)).json()["items"] == []
    for role in ("anon", "authenticated", "service_role"):
        for privilege in ("INSERT", "UPDATE", "DELETE"):
            assert not db.execute(
                "SELECT has_table_privilege(%s,%s,%s)",
                (role, "public.corpora_corpus_readers", privilege),
            ).fetchone()[0]
    patch = {"expected_revision": 6, "visibility": "public"}
    assert api.patch(path + "/visibility", headers=header(foreign), json=patch).status_code == 404
    published = api.patch(path + "/visibility", headers=header(admin), json=patch)
    assert published.status_code == 200 and published.json()["revision"] == 7
    assert api.get(path + "/metadata").status_code == 200
    assert api.get(path + "/metadata", headers=header(foreign)).status_code == 200
    assert (
        api.get(path + "/metadata", headers=header(owner)).status_code == 401
    )  # revoked is not anonymous
    assert api.get(path + "/metadata", headers={"Authorization": ""}).status_code == 401
    assert api.get(path + "/visibility").json() == published.json()
    allowed_reads({})
    allowed_reads(header(foreign))
    assert (
        api.get(
            "/v1/refs/resolve", params={"ref": reference_id}, headers=header(foreign)
        ).status_code
        == 200
    )
    denied_reads(header(owner), 401)  # Logged-out tokens are never anonymous.
    assert api.patch(path + "/visibility", headers=header(admin), json=patch).status_code == 409
    private = api.patch(
        path + "/visibility",
        headers=header(admin),
        json={"expected_revision": 7, "visibility": "private"},
    )
    assert private.status_code == 200 and private.json()["revision"] == 8
    assert api.get(path + "/metadata").status_code == 404
    assert api.get(path + "/metadata", headers=header(admin)).status_code == 200
    denied_reads({}, 404)
    denied_reads(header(foreign), 404)
    published = api.patch(
        path + "/visibility",
        headers=header(admin),
        json={"expected_revision": 8, "visibility": "public"},
    )
    assert published.status_code == 200 and published.json()["revision"] == 9
    operation = str(uuid4())
    deletion = {"operation_id": operation, "expected_revision": 9}
    assert api.request("DELETE", path, headers=header(foreign), json=deletion).status_code == 404
    deleted = api.request("DELETE", path, headers=header(admin), json=deletion)
    assert deleted.status_code == 200 and deleted.json()["state"] == "completed"
    assert hub_deleted and hub_calls.count("DELETE") == 1
    assert (
        api.request("DELETE", path, headers=header(admin), json=deletion).json() == deleted.json()
    )
    assert hub_calls.count("DELETE") == 1
    assert api.get(path + "/deletions/" + operation, headers=header(admin)).json() == deleted.json()
    assert api.get(path + "/deletions/" + operation, headers=header(foreign)).status_code == 404
    assert api.get(path).status_code == 401
    for user_headers in ({}, header(admin), header(foreign)):
        assert api.get(path + "/metadata", headers=user_headers).status_code == 404
        assert api.get(path + "/visibility", headers=user_headers).status_code == 404
        denied_reads(user_headers, 404)
    assert (
        api.get("/v1/refs/resolve", params={"ref": reference_id}, headers=header(admin)).status_code
        == 404
    )
    assert api.get(path, headers=header(admin)).status_code == 404
    assert (
        api.patch(
            path + "/metadata",
            headers=header(admin),
            json={"expected_revision": 10, "title": "Revived"},
        ).status_code
        == 404
    )
    listed = api.get(
        "/v1/corpora", headers=header(admin), params={"owner_id": owner[0]["sub"]}
    ).json()
    assert corpus not in [x["id"] for x in listed["items"]]
    with pytest.raises(Exception, match="CORPUS_ACCESS_IMMUTABLE"):
        with db.transaction():
            db.execute(
                "UPDATE public.corpora_corpus_access SET deleted_at=NULL WHERE corpus_id=%s",
                (corpus,),
            )
    with pytest.raises(Exception, match="CORPUS_DELETED"):
        with db.transaction():
            db.execute(
                "UPDATE public.corpora_corpus_metadata SET title=title WHERE id=%s", (corpus,)
            )
    assert (
        db.execute(
            "SELECT count(*) FROM public.corpora_corpus_versions WHERE corpus_id=%s", (corpus,)
        ).fetchone()[0]
        == version_count
    )

    # Metadata is the common lock: deletion and an initial import cannot both win.
    params = {
        **creation._session(admin[0]),
        "p_corpus": empty_corpus,
        "p_operation": str(uuid4()),
        "p_revision": 1,
    }
    barrier = threading.Barrier(2)

    def compete(kind):
        barrier.wait(timeout=5)
        if kind == "import":
            return creation.CreationRPC().call(
                "corpora_begin_import", {**params, "p_digest": "d" * 64, "p_size": 123}
            )
        return creation.CreationRPC().call("corpora_begin_corpus_deletion", params)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(compete, ("import", "delete")))
    assert sum(r["status"] == "claimed" for r in results) == 1
    tombstoned = db.execute(
        "SELECT deleted_at IS NOT NULL FROM public.corpora_corpus_access WHERE corpus_id=%s",
        (empty_corpus,),
    ).fetchone()[0]
    writes = db.execute(
        "SELECT count(*) FROM public.corpora_corpus_write_ops WHERE corpus_id=%s", (empty_corpus,)
    ).fetchone()[0]
    assert (tombstoned, writes) in ((True, 0), (False, 1))
    for table in ("access", "deletions"):
        for role in ("anon", "authenticated", "service_role"):
            for privilege in ("INSERT", "UPDATE", "DELETE"):
                assert not db.execute(
                    "SELECT has_table_privilege(%s,%s,%s)",
                    (role, "public.corpora_corpus_" + table, privilege),
                ).fetchone()[0]
    for (signature,) in db.execute(
        "SELECT oid::regprocedure::text FROM pg_proc WHERE pronamespace='public'::regnamespace "
        "AND proname IN ('corpora_read_corpus_access','corpora_set_corpus_visibility',"
        "'corpora_get_corpus_deletion','corpora_begin_corpus_deletion','corpora_finish_corpus_deletion')"
    ).fetchall():
        for role in ("anon", "authenticated", "service_role"):
            assert db.execute(
                "SELECT has_function_privilege(%s,%s,'EXECUTE')", (role, signature)
            ).fetchone()[0] == (role == "service_role")


def _exercise_project_linking_permissions(
    api, db, corpus, old_corpus, head_sha, admin, foreign, owner
):
    """Verify both project and corpus grants using actual Auth sessions and SQL guards."""
    from psycopg.types.json import Jsonb

    from corpora_api.project_link_models import LinkSave, draft_reference

    migrations = Path(__file__).resolve().parents[2] / "supabase/migrations"
    assert db.execute("SELECT to_regclass('public.projects') IS NULL").fetchone()[0]
    assert db.execute("SELECT to_regclass('public.corpora_project_members') IS NULL").fetchone()[0]
    project, reference = str(uuid4()), str(uuid4())
    actor, member = admin[0], foreign[0]
    try:
        db.execute("CREATE TABLE public.projects(id uuid PRIMARY KEY,owner_id uuid)")
        db.execute("CREATE TABLE public.corpora_project_members(project_id uuid,user_id uuid)")
        db.execute("INSERT INTO public.projects VALUES (%s,%s)", (project, actor["sub"]))
        db.execute(
            "INSERT INTO public.corpora_project_members VALUES (%s,%s)", (project, member["sub"])
        )
        db.execute(next(migrations.glob("*_project_linking_ledger.sql")).read_text())
        db.execute(next(migrations.glob("*_project_link_resolution.sql")).read_text())
        db.execute(next(migrations.glob("*_project_link_retrieval.sql")).read_text())
        db.execute(next(migrations.glob("*_browser_selection_admission.sql")).read_text())
        db.execute(next(migrations.glob("*_project_link_export.sql")).read_text())
        db.execute(next(migrations.glob("*_project_link_import_preview.sql")).read_text())
        db.execute(next(migrations.glob("*_project_link_import.sql")).read_text())
        db.execute(next(migrations.glob("*_project_link_publication.sql")).read_text())
        db.execute(next(migrations.glob("*_project_citation_discoveries.sql")).read_text())
        db.execute(next(migrations.glob("*_managed_project_corpora.sql")).read_text())
        for role in ("anon", "authenticated"):
            assert not db.execute(
                "SELECT has_function_privilege(%s,%s,'EXECUTE')",
                (role, "public.corpora_set_project_corpus(uuid,uuid,bigint,uuid,uuid,boolean)"),
            ).fetchone()[0]
            assert not db.execute(
                "SELECT has_table_privilege(%s,%s,'SELECT')",
                (role, "public.corpora_project_managed_corpora"),
            ).fetchone()[0]
        corpus_path = f"/v1/projects/{project}/corpora"
        admin_headers = {"Authorization": "Bearer " + admin[1]}
        member_headers = {"Authorization": "Bearer " + foreign[1]}
        for _ in range(30):
            choices = api.get(corpus_path + "?linked_only=false", headers=admin_headers)
            if choices.status_code != 503:
                break
            time.sleep(0.1)
        assert choices.status_code == 200, choices.text
        assert any(item["id"] == corpus and not item["linked"] for item in choices.json()["items"])
        assert api.get(corpus_path).status_code == 401
        revoked_headers = {"Authorization": "Bearer " + owner[1]}
        assert api.get(corpus_path, headers=revoked_headers).status_code == 401
        assert api.put(corpus_path + "/" + corpus, headers=revoked_headers).status_code == 401
        unrelated_project = str(uuid4())
        db.execute("INSERT INTO public.projects VALUES (%s,%s)", (unrelated_project, actor["sub"]))
        assert (
            api.get(f"/v1/projects/{unrelated_project}/corpora", headers=member_headers).status_code
            == 404
        )
        assert (
            api.get(corpus_path + "?linked_only=false", headers=member_headers).status_code == 404
        )
        assert api.put(corpus_path + "/" + corpus, headers=member_headers).status_code == 404
        linked = api.put(corpus_path + "/" + corpus, headers=admin_headers)
        assert linked.status_code == 200 and linked.json()["linked"] is True, linked.text
        assert api.put(corpus_path + "/" + corpus, headers=admin_headers).json() == linked.json()
        visible = api.get(corpus_path, headers=member_headers)
        assert visible.status_code == 200 and [x["id"] for x in visible.json()["items"]] == [corpus]
        db.execute(
            "DELETE FROM public.corpora_corpus_readers WHERE corpus_id=%s AND user_id=%s",
            (corpus, member["sub"]),
        )
        assert api.get(corpus_path, headers=member_headers).json()["items"] == []
        # A project owner who loses corpus access can still clean up its link.
        db.execute("UPDATE public.projects SET owner_id=%s WHERE id=%s", (member["sub"], project))
        invisible_delete = api.delete(corpus_path + "/" + corpus, headers=member_headers)
        assert invisible_delete.status_code == 200 and invisible_delete.json()["linked"] is False
        unknown_delete = api.delete(corpus_path + "/" + str(uuid4()), headers=member_headers)
        assert unknown_delete.status_code == 200 and unknown_delete.json()["linked"] is False
        db.execute("UPDATE public.projects SET owner_id=%s WHERE id=%s", (actor["sub"], project))
        db.execute(
            "INSERT INTO public.corpora_corpus_readers(corpus_id,user_id,added_by) "
            "VALUES (%s,%s,%s)",
            (corpus, member["sub"], actor["sub"]),
        )
        removed = api.delete(corpus_path + "/" + corpus, headers=admin_headers)
        assert removed.status_code == 200 and removed.json()["linked"] is False, removed.text
        assert api.get(corpus_path, headers=member_headers).json()["items"] == []
        # An ordinary project owner can manage associations too; this is not
        # limited to the configured superadmin.
        db.execute("UPDATE public.projects SET owner_id=%s WHERE id=%s", (member["sub"], project))
        ordinary_owner = api.put(corpus_path + "/" + corpus, headers=member_headers)
        assert ordinary_owner.status_code == 200 and ordinary_owner.json()["linked"] is True
        assert api.delete(corpus_path + "/" + corpus, headers=admin_headers).status_code == 200
        db.execute("UPDATE public.projects SET owner_id=%s WHERE id=%s", (actor["sub"], project))
        for role in ("anon", "authenticated"):
            assert not db.execute(
                "SELECT has_function_privilege(%s,%s,'EXECUTE')",
                (
                    role,
                    "public.corpora_register_project_discovery(uuid,uuid,bigint,uuid,uuid,text,jsonb)",
                ),
            ).fetchone()[0]
            assert not db.execute(
                "SELECT has_table_privilege(%s,%s,'SELECT')",
                (role, "public.corpora_project_discovery_revisions"),
            ).fetchone()[0]
            assert not db.execute(
                "SELECT has_function_privilege(%s,%s,'EXECUTE')",
                (role, "public.corpora_read_current_project_link(uuid,uuid,bigint,uuid,uuid)"),
            ).fetchone()[0]
            assert not db.execute(
                "SELECT has_function_privilege(%s,%s,'EXECUTE')",
                (role, "public.corpora_export_project_links(uuid,uuid,bigint,uuid,uuid[])"),
            ).fetchone()[0]
        assert db.execute(
            "SELECT has_function_privilege('service_role',%s,'EXECUTE')",
            ("public.corpora_read_current_project_link(uuid,uuid,bigint,uuid,uuid)",),
        ).fetchone()[0]
        endpoint = {
            "work_id": "work",
            "edition_id": "edition",
            "package_id": corpus,
            "revision": head_sha,
            "document_id": ".corpora/source.corpus",
            "locators": [{"kind": "structural", "anchor_id": f"{corpus}@{head_sha}/Mini!word1"}],
        }
        body = LinkSave.model_validate(
            {
                "reference_id": reference,
                "source": endpoint,
                "target": endpoint,
                "reason": "first revision",
            }
        )
        normalized = draft_reference(body, UUID(actor["sub"])).model_dump(mode="json")
        value = Jsonb(normalized)

        def save(user, expected=None):
            return db.execute(
                "SELECT public.corpora_save_project_link(%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    user["sub"],
                    user["session_id"],
                    user["exp"],
                    project,
                    reference,
                    expected,
                    "test",
                    value,
                ),
            ).fetchone()[0]

        def history(user):
            return db.execute(
                "SELECT public.corpora_project_link_history(%s,%s,%s,%s,%s,%s,%s)",
                (user["sub"], user["session_id"], user["exp"], project, reference, None, 10),
            ).fetchone()[0]

        def decide(user, expected, action):
            return db.execute(
                "SELECT public.corpora_decide_project_link(%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    user["sub"],
                    user["session_id"],
                    user["exp"],
                    project,
                    reference,
                    expected,
                    "test",
                    action,
                ),
            ).fetchone()[0]

        assert save(actor) == {"status": "ok", "version": 1}
        candidate = {
            "id": reference,
            "source": normalized["source"],
            "target": normalized["target"],
            "relationship": "core:cites",
        }

        def preview(user, items):
            return db.execute(
                "SELECT public.corpora_preview_project_link_import(%s,%s,%s,%s,%s)",
                (user["sub"], user["session_id"], user["exp"], project, Jsonb(items)),
            ).fetchone()[0]

        assert preview(actor, [candidate])["items"] == [
            {"reference_id": reference, "outcome": "unchanged", "current_version": 1}
        ]
        changed = {**candidate, "relationship": "core:quotes"}
        assert preview(actor, [changed])["items"][0]["outcome"] == "conflict"
        new = {**candidate, "id": str(uuid4())}
        assert preview(actor, [new])["items"][0] == {
            "reference_id": new["id"],
            "outcome": "new",
            "current_version": None,
        }
        assert preview(member, [candidate]) == {"status": "not_found"}
        request = {
            "schema_version": "1",
            "project_id": str(uuid4()),
            "revisions": [
                {
                    "version": 1,
                    "actor_id": actor["sub"],
                    "recorded_at": "2026-01-01T00:00:00Z",
                    "reason": "source export",
                    "action": "edit",
                    "reference": normalized,
                }
            ],
        }
        preview_path = f"/v1/projects/{project}/references/import-preview"
        for _ in range(30):
            response = api.post(preview_path, headers=admin_headers, json=request)
            if response.status_code != 503:
                break
            time.sleep(0.1)
        assert response.status_code == 200, response.text
        assert response.json()["items"][0]["outcome"] == "unchanged"
        assert api.post(preview_path, json=request).status_code == 401
        assert api.post(preview_path, headers=member_headers, json=request).status_code == 404
        assert api.post(preview_path, headers=revoked_headers, json=request).status_code == 401
        import_project = str(uuid4())
        db.execute("INSERT INTO public.projects VALUES (%s,%s)", (import_project, actor["sub"]))
        assert db.execute(
            "SELECT public.corpora_save_project_link(%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                actor["sub"],
                actor["session_id"],
                actor["exp"],
                import_project,
                reference,
                None,
                "existing",
                value,
            ),
        ).fetchone()[0] == {"status": "ok", "version": 1}
        first, second = str(uuid4()), str(uuid4())

        def revision(ref_id, relationship="core:cites"):
            return {
                **request["revisions"][0],
                "reference": {**normalized, "id": ref_id, "relationship": relationship},
            }

        import_path = f"/v1/projects/{import_project}/references/import"

        def import_payload(revisions):
            return {"reason": "source import", "export": {**request, "revisions": revisions}}

        with_conflict = import_payload([revision(first), revision(reference, "core:quotes")])
        for _ in range(30):
            response = api.post(import_path, headers=admin_headers, json=with_conflict)
            if response.status_code != 503:
                break
            time.sleep(0.1)
        assert response.status_code == 409, response.text
        assert (
            db.execute(
                "SELECT count(*) FROM public.corpora_project_link_heads WHERE project_id=%s",
                (import_project,),
            ).fetchone()[0]
            == 1
        )
        import_body = import_payload([revision(first), revision(second)])
        assert api.post(import_path, json=import_body).status_code == 401
        assert api.post(import_path, headers=member_headers, json=import_body).status_code == 404
        assert api.post(import_path, headers=revoked_headers, json=import_body).status_code == 401
        response = api.post(import_path, headers=admin_headers, json=import_body)
        assert response.status_code == 200, response.text
        assert {item["outcome"] for item in response.json()["items"]} == {"imported"}
        stored = db.execute(
            "SELECT reference FROM public.corpora_project_link_revisions "
            "WHERE project_id=%s AND reference_id=%s",
            (import_project, first),
        ).fetchone()[0]
        assert stored["review"] == "pending" and stored["publication"] == "draft"
        assert stored["provenance"]["agent_id"] == actor["sub"]
        assert stored["provenance"]["method"] == "project-import"
        assert stored["provenance"]["evidence"][0].startswith("Unverified import claim: ")
        exported = api.post(
            f"/v1/projects/{import_project}/references/export",
            headers=admin_headers,
            json={"reference_ids": [first]},
        )
        assert exported.status_code == 200, exported.text
        assert exported.json()["revisions"][0]["reference"]["provenance"] == stored["provenance"]
        retry = api.post(import_path, headers=admin_headers, json=import_body)
        assert retry.status_code == 200, retry.text
        assert {item["outcome"] for item in retry.json()["items"]} == {"unchanged"}
        assert (
            db.execute(
                "SELECT count(*) FROM public.corpora_project_link_heads WHERE project_id=%s",
                (import_project,),
            ).fetchone()[0]
            == 3
        )
        assert (
            db.execute(
                "SELECT count(*) FROM public.corpora_project_link_revisions WHERE project_id=%s",
                (project,),
            ).fetchone()[0]
            == 1
        )
        assert save(actor) == {"status": "conflict"}
        assert save(member, 1) == {"status": "not_found"}
        assert history(member)["revisions"][0]["version"] == 1
        assert decide(actor, 1, "approve") == {"status": "invalid_transition"}
        assert decide(actor, 1, "reject") == {"status": "ok", "version": 2}
        assert decide(actor, 2, "reject") == {"status": "invalid_transition"}
        assert save(actor, 2) == {"status": "invalid_transition"}
        assert decide(actor, 2, "reopen") == {"status": "ok", "version": 3}
        assert [r["version"] for r in history(member)["revisions"]] == [3, 2, 1]
        # Current resolution must not require access to a corpus that only
        # appears in an older ledger revision.
        db.execute("UPDATE public.projects SET owner_id=%s WHERE id=%s", (member["sub"], project))
        restricted = {**candidate, "target": {**candidate["target"], "package_id": old_corpus}}
        assert preview(member, [restricted]) == {"status": "not_found"}
        db.execute(
            "UPDATE public.corpora_project_link_revisions SET source_corpus=%s "
            "WHERE project_id=%s AND reference_id=%s AND version=3",
            (old_corpus, project, reference),
        )
        assert preview(member, [candidate]) == {"status": "not_found"}
        db.execute(
            "UPDATE public.corpora_project_link_revisions SET source_corpus=%s "
            "WHERE project_id=%s AND reference_id=%s AND version=3",
            (corpus, project, reference),
        )
        # A previously absent head can be created while the preview is waiting
        # on a corpus lock. The result must use the authorized snapshot, not the
        # newly created head whose private corpus was never checked.
        import psycopg

        race_id = str(uuid4())
        race_candidate = {**candidate, "id": race_id}
        race_reference = {
            **normalized,
            "id": race_id,
            "source": {**normalized["source"], "package_id": old_corpus},
            "target": {**normalized["target"], "package_id": old_corpus},
        }
        with (
            psycopg.connect(os.environ["DB_URL"], autocommit=False) as blocker,
            psycopg.connect(os.environ["DB_URL"], autocommit=True) as reader,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            blocker.execute(
                "SELECT id FROM public.corpora_corpus_metadata WHERE id=%s FOR UPDATE", (corpus,)
            )
            blocker_pid = blocker.execute("SELECT pg_backend_pid()").fetchone()[0]
            reader_pid = reader.execute("SELECT pg_backend_pid()").fetchone()[0]
            future = executor.submit(
                lambda: reader.execute(
                    "SELECT public.corpora_preview_project_link_import(%s,%s,%s,%s,%s)",
                    (
                        member["sub"],
                        member["session_id"],
                        member["exp"],
                        project,
                        Jsonb([race_candidate]),
                    ),
                ).fetchone()[0]
            )
            try:
                for _ in range(100):
                    if db.execute(
                        "SELECT %s = ANY(pg_blocking_pids(%s))", (blocker_pid, reader_pid)
                    ).fetchone()[0]:
                        break
                    time.sleep(0.01)
                else:
                    pytest.fail("Preview did not reach the blocked corpus access check")
                db.execute(
                    "INSERT INTO public.corpora_project_link_heads VALUES (%s,%s,1)",
                    (project, race_id),
                )
                db.execute(
                    "INSERT INTO public.corpora_project_link_revisions "
                    "(project_id,reference_id,version,actor_id,reason,action,source_corpus,"
                    "target_corpus,reference) VALUES (%s,%s,1,%s,'race','edit',%s,%s,%s)",
                    (project, race_id, actor["sub"], old_corpus, old_corpus, Jsonb(race_reference)),
                )
            finally:
                blocker.rollback()
            assert future.result(timeout=5)["items"] == [
                {"reference_id": race_id, "outcome": "new", "current_version": None}
            ]
        first_id, second_id = sorted((str(uuid4()), str(uuid4())))

        def import_candidate(ref_id):
            imported_value = {
                **normalized,
                "id": ref_id,
                "provenance": {
                    "origin": "manual",
                    "agent_id": member["sub"],
                    "method": "project-import",
                    "evidence": ["Unverified import claim: {}"],
                },
            }
            return {
                "id": ref_id,
                "source": imported_value["source"],
                "target": imported_value["target"],
                "relationship": imported_value["relationship"],
                "value": imported_value,
            }

        first_candidate, second_candidate = import_candidate(first_id), import_candidate(second_id)
        private_race_reference = {
            **race_reference,
            "id": second_id,
        }
        with (
            psycopg.connect(os.environ["DB_URL"], autocommit=False) as blocker,
            psycopg.connect(os.environ["DB_URL"], autocommit=True) as writer,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            blocker.execute(
                "SELECT id FROM public.corpora_corpus_metadata WHERE id=%s FOR UPDATE", (corpus,)
            )
            blocker_pid = blocker.execute("SELECT pg_backend_pid()").fetchone()[0]
            writer_pid = writer.execute("SELECT pg_backend_pid()").fetchone()[0]
            future = executor.submit(
                lambda: writer.execute(
                    "SELECT public.corpora_import_project_links(%s,%s,%s,%s,%s,%s)",
                    (
                        member["sub"],
                        member["session_id"],
                        member["exp"],
                        project,
                        "race import",
                        Jsonb([first_candidate, second_candidate]),
                    ),
                ).fetchone()[0]
            )
            try:
                for _ in range(100):
                    if db.execute(
                        "SELECT %s = ANY(pg_blocking_pids(%s))", (blocker_pid, writer_pid)
                    ).fetchone()[0]:
                        break
                    time.sleep(0.01)
                else:
                    pytest.fail("Import did not reach the blocked corpus access check")
                db.execute(
                    "INSERT INTO public.corpora_project_link_heads VALUES (%s,%s,1)",
                    (project, second_id),
                )
                db.execute(
                    "INSERT INTO public.corpora_project_link_revisions "
                    "(project_id,reference_id,version,actor_id,reason,action,source_corpus,"
                    "target_corpus,reference) VALUES (%s,%s,1,%s,'race','edit',%s,%s,%s)",
                    (
                        project,
                        second_id,
                        actor["sub"],
                        old_corpus,
                        old_corpus,
                        Jsonb(private_race_reference),
                    ),
                )
            finally:
                blocker.rollback()
            assert future.result(timeout=5) == {"status": "not_found"}
        assert not db.execute(
            "SELECT EXISTS(SELECT 1 FROM public.corpora_project_link_heads "
            "WHERE project_id=%s AND reference_id=%s)",
            (project, first_id),
        ).fetchone()[0]
        db.execute(
            "UPDATE public.corpora_project_link_revisions SET source_corpus=%s "
            "WHERE project_id=%s AND reference_id=%s AND version=1",
            (old_corpus, project, reference),
        )
        assert history(member) == {"status": "not_found"}
        # PostgREST reloads the newly installed RPCs asynchronously.
        for _ in range(20):
            resolved = api.post(
                f"/v1/projects/{project}/references/{reference}/resolve",
                headers={"Authorization": "Bearer " + foreign[1]},
                json={"expected_version": 3, "reason": "verified"},
            )
            if resolved.status_code != 503:
                break
            time.sleep(0.1)
        assert resolved.status_code == 200, resolved.text
        assert resolved.json()["version"] == 4
        db.execute(
            "UPDATE public.corpora_project_link_revisions SET source_corpus=%s "
            "WHERE project_id=%s AND reference_id=%s AND version=1",
            (corpus, project, reference),
        )
        db.execute("UPDATE public.projects SET owner_id=%s WHERE id=%s", (actor["sub"], project))
        assert decide(member, 4, "approve") == {"status": "not_found"}
        assert decide(actor, 4, "approve") == {"status": "ok", "version": 5}
        assert (
            db.execute(
                "SELECT reference->>'review' FROM public.corpora_project_link_revisions "
                "WHERE project_id=%s AND reference_id=%s AND version=5",
                (project, reference),
            ).fetchone()[0]
            == "approved"
        )
        assert history(member)["status"] == "ok"
        _, capture = browser_case()
        capture["original"].update(package_id=corpus, revision=head_sha)
        browser_path = f"/v1/projects/{project}/browser-selection"
        for role in ("anon", "authenticated"):
            assert not db.execute(
                "SELECT has_function_privilege(%s,%s,'EXECUTE')",
                (role, "public.corpora_admit_browser_selection(uuid,uuid,bigint,uuid,uuid)"),
            ).fetchone()[0]
        assert api.post(browser_path, json=capture).status_code == 401
        assert api.post(browser_path, json=capture, headers=revoked_headers).status_code == 401
        assert (
            api.post(
                f"/v1/projects/{unrelated_project}/browser-selection",
                json=capture,
                headers=member_headers,
            ).status_code
            == 404
        )
        mapped = api.post(browser_path, json=capture, headers=member_headers)
        assert mapped.status_code == 200, mapped.text
        assert mapped.json()["text"] == "See John 3:16.\nNext\nline."
        html_endpoint = mapped.json()["endpoint"]
        assert html_endpoint["locators"][0]["start_path"] == capture["start_path"]
        html_ref = str(uuid4())
        html_link_path = f"/v1/projects/{project}/references"
        html_saved = api.post(
            html_link_path,
            headers=admin_headers,
            json={
                "reference_id": html_ref,
                "source": endpoint,
                "target": html_endpoint,
                "reason": "Browser selection fixture",
            },
        )
        assert html_saved.status_code == 200, html_saved.text
        for version, action in enumerate(("resolve", "approve", "publish"), start=1):
            decided = api.post(
                html_link_path + f"/{html_ref}/{action}",
                headers=admin_headers,
                json={"expected_version": version, "reason": "Verified fixture"},
            )
            assert decided.status_code == 200, decided.text
        html_retrieved = api.post(
            html_link_path + f"/{html_ref}/retrieve",
            headers=member_headers,
            json={"side": "target"},
        )
        assert html_retrieved.status_code == 200, html_retrieved.text
        assert html_retrieved.json()["fragments"] == [mapped.json()["text"]]
        html_export = api.post(
            html_link_path + "/export", headers=member_headers, json={"reference_ids": [html_ref]}
        )
        assert html_export.status_code == 200, html_export.text
        assert html_export.json()["revisions"][0]["reference"]["target"] == html_endpoint
        db.execute(
            "DELETE FROM public.corpora_corpus_readers WHERE corpus_id=%s AND user_id=%s",
            (corpus, member["sub"]),
        )
        assert api.post(browser_path, json=capture, headers=member_headers).status_code == 404
        db.execute(
            "INSERT INTO public.corpora_corpus_readers(corpus_id,user_id,added_by) "
            "VALUES (%s,%s,%s)",
            (corpus, member["sub"], actor["sub"]),
        )
        cusx_ref = str(uuid4())
        cusx_target = {
            "work_id": "urn:work:test",
            "edition_id": "urn:edition:test",
            "package_id": corpus,
            "revision": head_sha,
            "document_id": "sources/book.cusx",
            "locators": [
                {
                    "kind": "text",
                    "stream_id": "cusx-itertext/v1",
                    "start": 2,
                    "end": 16,
                    "exact": "Selected words",
                }
            ],
        }
        link_path = f"/v1/projects/{project}/references"
        cusx_saved = api.post(
            link_path,
            headers=admin_headers,
            json={
                "reference_id": cusx_ref,
                "source": endpoint,
                "target": cusx_target,
                "reason": "C-USX link",
            },
        )
        assert cusx_saved.status_code == 200, cusx_saved.text
        cusx_resolved = api.post(
            link_path + f"/{cusx_ref}/resolve",
            headers=admin_headers,
            json={"expected_version": 1, "reason": "verified C-USX"},
        )
        assert cusx_resolved.status_code == 200, cusx_resolved.text
        cusx_selected = api.post(
            link_path + f"/{cusx_ref}/retrieve",
            headers=member_headers,
            json={"side": "target"},
        )
        assert cusx_selected.status_code == 200, cusx_selected.text
        assert cusx_selected.json()["fragments"] == ["Selected words"]
        cusx_discovery = api.post(
            f"/v1/projects/{project}/discoveries",
            headers=admin_headers,
            json={
                "id": str(uuid4()),
                "source": cusx_target,
                "quote": "Selected words",
                "cited_name": "Example citation",
                "reason": "Verified C-USX evidence",
            },
        )
        assert cusx_discovery.status_code == 200, cusx_discovery.text
        assert (
            api.post(link_path + f"/{cusx_ref}/retrieve", json={"side": "target"}).status_code
            == 401
        )
        assert (
            api.post(
                link_path + f"/{cusx_ref}/retrieve",
                headers=revoked_headers,
                json={"side": "target"},
            ).status_code
            == 401
        )
        epub_ref = str(uuid4())
        epub_target = {
            "work_id": "book",
            "edition_id": "edition",
            "package_id": corpus,
            "revision": head_sha,
            "document_id": "sources/book.epub",
            "locators": [
                {
                    "kind": "epub",
                    "asset_id": "sources/book.epub",
                    "href": "first.xhtml",
                    "cfi": "epubcfi(/4/2!/2/2/2,/1:0,/1:4)",
                    "text": {
                        "kind": "text",
                        "stream_id": "epub-cfi-dom",
                        "start": 6,
                        "end": 10,
                        "exact": "John",
                    },
                }
            ],
        }
        link_path = f"/v1/projects/{project}/references"
        admin_headers = {"Authorization": "Bearer " + admin[1]}
        saved = api.post(
            link_path,
            headers=admin_headers,
            json={
                "reference_id": epub_ref,
                "source": endpoint,
                "target": epub_target,
                "reason": "EPUB link",
            },
        )
        assert saved.status_code == 200, saved.text
        verified = api.post(
            link_path + f"/{epub_ref}/resolve",
            headers=admin_headers,
            json={"expected_version": 1, "reason": "verified EPUB"},
        )
        assert verified.status_code == 200, verified.text
        approved = api.post(
            link_path + f"/{epub_ref}/approve",
            headers=admin_headers,
            json={"expected_version": 2, "reason": "approved"},
        )
        assert approved.status_code == 200, approved.text
        member_headers = {"Authorization": "Bearer " + foreign[1]}
        epub_selection = api.post(
            link_path + f"/{epub_ref}/retrieve",
            headers=member_headers,
            json={"side": "target"},
        )
        assert epub_selection.status_code == 200, epub_selection.text
        assert epub_selection.json()["fragments"] == ["John"]
        corpus_selection = api.post(
            link_path + f"/{epub_ref}/retrieve",
            headers=member_headers,
            json={"side": "source"},
        )
        assert corpus_selection.status_code == 200, corpus_selection.text
        assert corpus_selection.json()["fragments"][0].strip() == "We"
        discovery = str(uuid4())
        discovery_path = f"/v1/projects/{project}/discoveries"
        discovery_body = {
            "id": discovery,
            "source": endpoint,
            "quote": corpus_selection.json()["fragments"][0],
            "cited_name": "Example work",
            "reason": "record citation",
        }
        assert (
            api.post(discovery_path, json=discovery_body, headers=member_headers).status_code == 404
        )
        bad_quote = {**discovery_body, "quote": "different text"}
        assert api.post(discovery_path, json=bad_quote, headers=member_headers).status_code == 404
        assert api.post(discovery_path, json=bad_quote, headers=admin_headers).status_code == 422
        first = api.post(discovery_path, json=discovery_body, headers=admin_headers)
        assert first.status_code == 200, first.text
        assert first.json()["version"] == 1
        assert (
            api.post(discovery_path, json=discovery_body, headers=admin_headers).json()
            == first.json()
        )
        changed = {**discovery_body, "cited_name": "Changed"}
        assert api.post(discovery_path, json=changed, headers=admin_headers).status_code == 409
        url = discovery_path + "/" + discovery
        assert (
            api.get(url, headers=member_headers).json()["revisions"][0]["evidence"]["status"]
            == "pending"
        )
        decision = {"expected_version": 1, "reason": "reviewed"}
        assert api.post(url + "/accept", json=decision, headers=member_headers).status_code == 404
        accepted = api.post(url + "/accept", json=decision, headers=admin_headers)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["version"] == 2
        assert api.post(url + "/accept", json=decision, headers=admin_headers).status_code == 409
        history_result = api.get(url, headers=member_headers)
        assert [entry["action"] for entry in history_result.json()["revisions"]] == [
            "accept",
            "register",
        ]
        assert history_result.json()["revisions"][0]["evidence"]["status"] == "accepted"
        first_page = api.get(url + "?limit=1", headers=member_headers).json()
        assert first_page["next_before"] == 2
        second_page = api.get(url + "?limit=1&before=2", headers=member_headers).json()
        assert second_page["revisions"][0]["action"] == "register"
        assert second_page["next_before"] is None
        stale_id = str(uuid4())
        stale_body = {**discovery_body, "id": stale_id}
        assert api.post(discovery_path, json=stale_body, headers=admin_headers).status_code == 200
        old_source = {
            **endpoint,
            "revision": "a" * 40,
            "locators": [{"kind": "structural", "anchor_id": f"{corpus}@{'a' * 40}/Mini!word1"}],
        }
        db.execute(
            "UPDATE public.corpora_project_discovery_revisions "
            "SET evidence=jsonb_set(evidence,'{source}',%s) "
            "WHERE project_id=%s AND discovery_id=%s AND version=1",
            (Jsonb(old_source), project, stale_id),
        )
        assert (
            api.post(
                discovery_path, json={**stale_body, "source": old_source}, headers=admin_headers
            ).status_code
            == 200
        )
        stale_url = discovery_path + "/" + stale_id
        assert (
            api.post(stale_url + "/accept", json=decision, headers=admin_headers).status_code == 409
        )
        assert (
            api.post(stale_url + "/reject", json=decision, headers=admin_headers).status_code == 200
        )
        pdf_ref = str(uuid4())
        _, pdf_target = pdf_case()
        pdf_target["package_id"] = corpus
        pdf_target["revision"] = head_sha
        saved_pdf = api.post(
            link_path,
            headers=admin_headers,
            json={
                "reference_id": pdf_ref,
                "source": endpoint,
                "target": pdf_target,
                "reason": "PDF link",
            },
        )
        assert saved_pdf.status_code == 200, saved_pdf.text
        assert (
            api.post(
                link_path + f"/{pdf_ref}/publish",
                headers=admin_headers,
                json={"expected_version": 1, "reason": "premature"},
            ).status_code
            == 409
        )
        verified_pdf = api.post(
            link_path + f"/{pdf_ref}/resolve",
            headers=admin_headers,
            json={"expected_version": 1, "reason": "verified PDF"},
        )
        assert verified_pdf.status_code == 200, verified_pdf.text
        approved_pdf = api.post(
            link_path + f"/{pdf_ref}/approve",
            headers=admin_headers,
            json={"expected_version": 2, "reason": "approved"},
        )
        assert approved_pdf.status_code == 200, approved_pdf.text
        db.execute(
            "UPDATE public.corpora_project_link_revisions "
            "SET reference=jsonb_set(reference,'{target,revision}',to_jsonb(%s::text)) "
            "WHERE project_id=%s AND reference_id=%s AND version=3",
            ("a" * 40, project, pdf_ref),
        )
        assert (
            api.post(
                link_path + f"/{pdf_ref}/publish",
                headers=admin_headers,
                json={"expected_version": 3, "reason": "stale"},
            ).status_code
            == 409
        )
        db.execute(
            "UPDATE public.corpora_project_link_revisions "
            "SET reference=jsonb_set(reference,'{target,revision}',to_jsonb(%s::text)) "
            "WHERE project_id=%s AND reference_id=%s AND version=3",
            (head_sha, project, pdf_ref),
        )
        assert (
            api.post(
                link_path + f"/{pdf_ref}/publish",
                headers=member_headers,
                json={"expected_version": 3, "reason": "not owner"},
            ).status_code
            == 404
        )
        published = api.post(
            link_path + f"/{pdf_ref}/publish",
            headers=admin_headers,
            json={"expected_version": 3, "reason": "publish in project"},
        )
        assert published.status_code == 200 and published.json()["version"] == 4
        assert api.get(link_path + f"/{pdf_ref}/history").status_code == 401
        published_history = api.get(link_path + f"/{pdf_ref}/history", headers=member_headers)
        assert published_history.json()["revisions"][0]["reference"]["publication"] == "published"
        assert (
            api.post(
                link_path + f"/{pdf_ref}/publish",
                headers=admin_headers,
                json={"expected_version": 3, "reason": "stale retry"},
            ).status_code
            == 409
        )
        db.execute(
            "UPDATE public.corpora_project_link_revisions "
            "SET reference=jsonb_set(reference,'{target,revision}',to_jsonb(%s::text)) "
            "WHERE project_id=%s AND reference_id=%s AND version=4",
            ("a" * 40, project, pdf_ref),
        )
        withdrawn = api.post(
            link_path + f"/{pdf_ref}/withdraw",
            headers=admin_headers,
            json={"expected_version": 4, "reason": "withdraw"},
        )
        assert withdrawn.status_code == 200 and withdrawn.json()["version"] == 5
        db.execute(
            "UPDATE public.corpora_project_link_revisions "
            "SET reference=jsonb_set(reference,'{target,revision}',to_jsonb(%s::text)) "
            "WHERE project_id=%s AND reference_id=%s AND version=5",
            (head_sha, project, pdf_ref),
        )
        republished = api.post(
            link_path + f"/{pdf_ref}/publish",
            headers=admin_headers,
            json={"expected_version": 5, "reason": "republish"},
        )
        assert republished.status_code == 200 and republished.json()["version"] == 6
        actions = api.get(link_path + f"/{pdf_ref}/history", headers=member_headers).json()[
            "revisions"
        ]
        assert [entry["action"] for entry in actions[:3]] == ["publish", "withdraw", "publish"]
        pdf_selection = api.post(
            link_path + f"/{pdf_ref}/retrieve",
            headers=member_headers,
            json={"side": "target"},
        )
        assert pdf_selection.status_code == 200, pdf_selection.text
        assert pdf_selection.json()["fragments"] == ["Hello"]
        exported = api.post(
            link_path + "/export",
            headers=member_headers,
            json={"reference_ids": [pdf_ref, epub_ref]},
        )
        assert exported.status_code == 200, exported.text
        entries = exported.json()["revisions"]
        assert [entry["reference"]["id"] for entry in entries] == sorted([epub_ref, pdf_ref])
        assert all(
            entry["reference"]["provenance"]["agent_id"] == actor["sub"] for entry in entries
        )
        assert (
            api.post(
                link_path + "/export",
                headers=member_headers,
                json={"reference_ids": [pdf_ref, str(uuid4())]},
            ).status_code
            == 404
        )
        db.execute(
            "DELETE FROM public.corpora_corpus_readers WHERE corpus_id=%s AND user_id=%s",
            (corpus, member["sub"]),
        )
        assert history(member) == {"status": "not_found"}
        assert api.get(url, headers=member_headers).status_code == 404
        assert (
            api.post(
                link_path + "/export",
                headers=member_headers,
                json={"reference_ids": [pdf_ref, epub_ref]},
            ).status_code
            == 404
        )
        assert (
            api.post(
                link_path + f"/{pdf_ref}/retrieve",
                headers=member_headers,
                json={"side": "target"},
            ).status_code
            == 404
        )
        db.execute(
            "INSERT INTO public.corpora_corpus_readers(corpus_id,user_id,added_by) "
            "VALUES (%s,%s,%s)",
            (corpus, member["sub"], actor["sub"]),
        )
        db.execute(
            "DELETE FROM public.corpora_project_members WHERE project_id=%s AND user_id=%s",
            (project, member["sub"]),
        )
        assert history(member) == {"status": "not_found"}
        assert (
            api.post(
                link_path + f"/{epub_ref}/retrieve",
                headers=member_headers,
                json={"side": "target"},
            ).status_code
            == 404
        )
    finally:
        db.execute("DROP TABLE IF EXISTS public.corpora_project_managed_corpora CASCADE")
        db.execute("DROP TABLE IF EXISTS public.corpora_project_discovery_revisions CASCADE")
        db.execute("DROP TABLE IF EXISTS public.corpora_project_discoveries CASCADE")
        db.execute("DROP TABLE IF EXISTS public.corpora_project_link_revisions CASCADE")
        db.execute("DROP TABLE IF EXISTS public.corpora_project_link_heads CASCADE")
        db.execute("DROP TABLE IF EXISTS public.corpora_project_members CASCADE")
        db.execute("DROP TABLE IF EXISTS public.projects CASCADE")
