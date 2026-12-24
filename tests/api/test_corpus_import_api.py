import hashlib
import importlib
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from corpus_upload_fakes import FakeUploads, built_corpus
from fastapi.testclient import TestClient
from test_corpus_hub_publish import real_archive

from corpora_api import corpus_import_api as imports
from corpora_api import corpus_import_worker as worker
from corpora_api import corpus_upload_validation, corpus_uploads
from corpora_api.corpus_metadata import CorpusMetadataNotFound

app_module = importlib.import_module("corpora_api.app")
REAL_CORE_PREFLIGHT = corpus_upload_validation.core_preflight


@pytest.fixture
def configured(monkeypatch, tmp_path):
    for name, value in {
        "CORPORA_CORPUS_CREATION_ENABLED": "1",
        "SUPABASE_URL": "https://db.test",
        "SUPABASE_SERVICE_ROLE_KEY": "fixture-placeholder",
        "HF_CORPUS_ORGANIZATION": "fixture",
        "HF_CORPUS_PROVISION_TOKEN": "fixture-placeholder",
    }.items():
        monkeypatch.setenv(name, value)
    claims = {"sub": str(uuid4()), "session_id": str(uuid4()), "exp": int(time.time()) + 3600}
    monkeypatch.setattr(app_module, "verify_user_token", lambda _: claims)
    monkeypatch.setattr(app_module, "ingest_session_active", lambda _: True)
    monkeypatch.setattr(imports, "read_metadata", lambda *_: SimpleNamespace(revision=1))
    corpus, operation = uuid4(), uuid4()
    data = real_archive(tmp_path)
    calls, dispatches, admissions = [], [], []

    def rpc(self, name, params):
        calls.append(name)
        if name in ("corpora_begin_import", "corpora_begin_uploaded_version"):
            admissions.append(params)
            return {
                "status": "claimed",
                "corpus_id": str(corpus),
                "operation_id": str(operation),
                "claim_id": str(uuid4()),
                "actor_id": claims["sub"],
                "session_id": claims["session_id"],
                "expected_sequence": params.get("p_sequence", 0),
                "expected_parent_sha": params.get("p_parent"),
                "hub_parent_sha": "a" * 40,
                "input_sha256": params["p_digest"],
                "input_format": "corpus",
                "repo_id": f"fixture/corpus-{corpus}",
                "repo_type": "dataset",
                "metadata_revision": 1,
                "retained_ref": "corpora-op-" + str(operation),
            }
        if name == "corpora_mark_import_uncertain":
            return True
        if name == "corpora_get_import":
            return {
                "status": "existing",
                "corpus_id": str(corpus),
                "operation_id": str(operation),
                "state": "completed",
                "sequence": 1,
            }
        pytest.fail("Unexpected RPC")

    monkeypatch.setattr(imports.CreationRPC, "call", rpc)
    monkeypatch.setattr(
        worker, "run_stream_import_worker", lambda *args, **kwargs: dispatches.append(args)
    )
    store = FakeUploads()
    monkeypatch.setattr(corpus_uploads, "backend", store.backend)
    validated = []

    def preflight(stream, size, *, name):
        validated.append(size)
        valid = stream.read() != b"broken"
        return {"valid": valid, "reasons": [], "checks": {}}

    monkeypatch.setattr(corpus_upload_validation, "core_preflight", lambda: preflight)
    return SimpleNamespace(
        owner=claims["sub"],
        store=store,
        validated=validated,
        corpus=corpus,
        operation=operation,
        data=data,
        calls=calls,
        dispatches=dispatches,
        admissions=admissions,
        path=f"/v1/corpora/{corpus}/imports",
        headers={"Authorization": "Bearer fixture"},
    )


def upload(api, fixture, *, data=None, name="tiny.corpus", headers=None, row=None, **extra):
    if row is None:
        row = fixture.store.add(
            fixture.owner,
            fixture.data if data is None else data,
            filename=name,
            state="uploaded",
            **extra,
        )
    fixture.row = row
    return api.post(
        fixture.path,
        headers=fixture.headers if headers is None else headers,
        json={
            "operation_id": str(fixture.operation),
            "expected_revision": 1,
            "upload_id": row["id"],
        },
    )


def test_preflighted_import_streams_the_stored_upload_once(configured):
    with TestClient(app_module.app) as api:
        result = upload(api, configured)
        status = api.get(
            configured.path + "/" + str(configured.operation), headers=configured.headers
        )
    assert result.status_code == 201 and result.json()["sequence"] == 1
    assert result.json() == status.json()
    assert result.headers["cache-control"] == "no-store"
    digest = hashlib.sha256(configured.data).hexdigest()
    assert configured.admissions[0]["p_digest"] == digest
    assert configured.admissions[0]["p_size"] == len(configured.data)
    assert len(configured.dispatches) == 1
    claim, row = configured.dispatches[0]
    assert claim.input_sha256 == digest and claim.expected_sequence == 0
    assert row["id"] == configured.row["id"] and row["object_path"] == configured.row["object_path"]
    assert configured.row["state"] == "consumed"
    assert configured.row["consumed_operation"] == str(configured.operation)
    # The server never runs a full load: the upload stays unverified.
    assert configured.row["verification"] == "unverified"
    assert configured.validated == [len(configured.data)]
    # The route itself read the stored object only through the preflight's range reads.
    reads = [r for r in configured.store.requests if r.startswith("GET /storage/v1/object/")]
    assert len(reads) == len(configured.store.ranges)


def test_completed_admission_marks_a_lost_consumption(configured, monkeypatch):
    monkeypatch.setattr(
        imports.CreationRPC,
        "call",
        lambda *_: {
            "status": "existing",
            "corpus_id": str(configured.corpus),
            "operation_id": str(configured.operation),
            "state": "completed",
            "sequence": 1,
        },
    )
    with TestClient(app_module.app) as api:
        response = upload(api, configured)
    assert response.status_code == 200 and response.json()["state"] == "completed"
    assert configured.row["state"] == "consumed" and not configured.dispatches


def test_consumed_upload_returns_its_import_without_dispatching(configured):
    with TestClient(app_module.app) as api:
        assert upload(api, configured).status_code == 201
        again = upload(api, configured, row=configured.row)
        configured.operation = uuid4()
        other = upload(api, configured, row=configured.row)
    assert again.status_code == 200 and again.json()["state"] == "completed"
    assert other.status_code == 410
    assert len(configured.dispatches) == 1


def test_import_runs_core_preflight_on_a_built_corpus(configured, monkeypatch):
    monkeypatch.setattr(corpus_upload_validation, "core_preflight", REAL_CORE_PREFLIGHT)
    with TestClient(app_module.app) as api:
        response = upload(api, configured, data=built_corpus())
    assert response.status_code == 201, response.text
    assert configured.row["state"] == "consumed"
    assert configured.row["verification"] == "unverified"
    assert configured.calls == ["corpora_begin_import"] and len(configured.dispatches) == 1


def test_import_rejects_an_archive_that_fails_core_preflight(configured, monkeypatch):
    monkeypatch.setattr(corpus_upload_validation, "core_preflight", REAL_CORE_PREFLIGHT)
    with TestClient(app_module.app) as api:
        # The pre-`corpora/` layout (`tf/` and no history.yml) is no longer accepted.
        response = upload(api, configured)
    assert response.status_code == 422
    assert configured.row["state"] == "rejected"
    assert configured.row["rejection"] == "preflight_failed"
    assert configured.calls == configured.dispatches == []


def test_multipart_archives_are_no_longer_accepted(configured):
    with TestClient(app_module.app) as api:
        response = api.post(
            configured.path,
            headers=configured.headers,
            data={"operation_id": str(configured.operation), "expected_revision": "1"},
            files={"file": ("tiny.corpus", b"archive")},
        )
    assert response.status_code == 422
    assert configured.calls == configured.dispatches == []


@pytest.mark.parametrize(
    "kind,status",
    [
        ("auth", 401),
        ("format", 415),
        ("invalid", 422),
        ("pending", 409),
        ("expired", 410),
        ("foreign", 404),
    ],
)
def test_rejected_upload_never_admits_or_dispatches(configured, kind, status):
    kwargs = {
        "auth": {"headers": {}},
        "format": {"name": "tiny.zip"},
        "invalid": {"data": b"broken"},
        "pending": {"state": "pending"},
        "expired": {"state": "expired"},
    }.get(kind, {})
    if kind == "foreign":
        kwargs = {"row": configured.store.add(str(uuid4()), configured.data, state="uploaded")}
    if "state" in kwargs:
        kwargs = {
            "row": configured.store.add(configured.owner, configured.data, state=kwargs["state"])
        }
    with TestClient(app_module.app) as api:
        assert upload(api, configured, **kwargs).status_code == status
    assert configured.calls == configured.dispatches == []
    if kind == "invalid":
        assert configured.row["state"] == "rejected"


def test_foreign_corpus_is_denied_before_validation(configured, monkeypatch):
    def deny(*_):
        raise CorpusMetadataNotFound("Corpus not found")

    monkeypatch.setattr(imports, "read_metadata", deny)
    with TestClient(app_module.app) as api:
        assert upload(api, configured).status_code == 404
    assert not configured.calls and not configured.validated


def test_existing_import_does_not_dispatch_again(configured, monkeypatch):
    monkeypatch.setattr(
        imports.CreationRPC,
        "call",
        lambda *_: {
            "status": "existing",
            "corpus_id": str(configured.corpus),
            "operation_id": str(configured.operation),
            "state": "executing",
            "sequence": None,
        },
    )
    with TestClient(app_module.app) as api:
        assert upload(api, configured).status_code == 202
    assert not configured.dispatches


def test_lost_admission_acknowledgement_cannot_dispatch(configured, monkeypatch):
    from corpora_api.corpus_metadata import CorpusMetadataError

    def lost(*_):
        raise CorpusMetadataError("Lost acknowledgement")

    monkeypatch.setattr(imports.CreationRPC, "call", lost)
    with TestClient(app_module.app) as api:
        assert upload(api, configured).status_code == 503
    assert not configured.dispatches


def test_worker_failure_records_uncertainty_without_retry(configured, monkeypatch):
    def fail(*_args, **_kwargs):
        raise TimeoutError("Unknown remote outcome")

    monkeypatch.setattr(worker, "run_stream_import_worker", fail)
    with TestClient(app_module.app) as api:
        response = upload(api, configured)
    assert response.status_code == 503
    assert configured.calls == ["corpora_begin_import", "corpora_mark_import_uncertain"]
    assert configured.row["state"] == "uploaded"


def test_capacity_is_reserved_before_admission(configured):
    with worker.ImportSlot(), worker.ImportSlot(), TestClient(app_module.app) as api:
        assert upload(api, configured).status_code == 503
    assert not configured.calls and not configured.dispatches


def test_uncertain_import_reconciliation_verifies_without_redispatch(configured, monkeypatch):
    claim, publication = uuid4(), uuid4()
    target = {
        "status": "ready",
        "mode": "import",
        "corpus_id": str(configured.corpus),
        "operation_id": str(configured.operation),
        "claim_id": str(claim),
        "publication_claim": str(publication),
        "repo_id": f"fixture/corpus-{configured.corpus}",
        "repo_type": "dataset",
        "expected_sequence": 0,
        "expected_parent_sha": "a" * 40,
        "input_sha256": "b" * 64,
        "archive_size": 7,
        "stage_sha": "c" * 40,
        "stage_path": f".corpora-staging/{configured.operation}/{claim}.corpus",
    }
    calls = []

    def rpc(_self, name, _params):
        calls.append(name)
        if name == "corpora_get_import_reconciliation":
            return target
        assert name == "corpora_get_import"
        return {
            "status": "existing",
            "corpus_id": str(configured.corpus),
            "operation_id": str(configured.operation),
            "state": "completed",
            "sequence": 1,
        }

    verified = []
    monkeypatch.setattr(imports.CreationRPC, "call", rpc)
    monkeypatch.setattr(
        worker, "run_reconciliation_worker", lambda value, *, slot: verified.append(value)
    )
    with TestClient(app_module.app) as api:
        path = configured.path + "/" + str(configured.operation) + "/reconcile"
        assert api.post(path).status_code == 401
        response = api.post(path, headers=configured.headers)
    assert response.status_code == 200 and response.json()["state"] == "completed"
    assert calls == ["corpora_get_import_reconciliation", "corpora_get_import"]
    assert verified[0]["mode"] == "import" and not configured.dispatches


def test_ambiguous_import_stays_uncertain(configured, monkeypatch):
    result = {
        "status": "existing",
        "corpus_id": str(configured.corpus),
        "operation_id": str(configured.operation),
        "state": "uncertain",
        "sequence": None,
    }
    calls = []

    def rpc(_self, name, _params):
        calls.append(name)
        return {"status": "unresolved"} if name == "corpora_get_import_reconciliation" else result

    monkeypatch.setattr(imports.CreationRPC, "call", rpc)
    with TestClient(app_module.app) as api:
        response = api.post(
            configured.path + "/" + str(configured.operation) + "/reconcile",
            headers=configured.headers,
        )
    assert response.status_code == 202 and response.json()["state"] == "uncertain"
    assert calls == ["corpora_get_import_reconciliation", "corpora_get_import"]
    assert not configured.dispatches


def test_resume_is_explicit_and_uses_same_staged_operation(configured, monkeypatch):
    claim, publication = uuid4(), uuid4()
    target = {
        "status": "ready",
        "mode": "import",
        "corpus_id": str(configured.corpus),
        "operation_id": str(configured.operation),
        "claim_id": str(claim),
        "publication_claim": str(publication),
        "repo_id": f"fixture/corpus-{configured.corpus}",
        "repo_type": "dataset",
        "expected_sequence": 0,
        "expected_parent_sha": "a" * 40,
        "input_sha256": "b" * 64,
        "archive_size": 7,
        "stage_sha": "c" * 40,
        "stage_path": f".corpora-staging/{configured.operation}/{claim}.corpus",
    }
    calls, resumed = [], []

    def rpc(_self, name, _params):
        calls.append(name)
        if name == "corpora_get_import_reconciliation":
            return target
        assert name == "corpora_get_import"
        return {
            "status": "existing",
            "corpus_id": str(configured.corpus),
            "operation_id": str(configured.operation),
            "state": "completed",
            "sequence": 1,
        }

    monkeypatch.setattr(imports.CreationRPC, "call", rpc)
    monkeypatch.setattr(
        worker, "run_import_resume_worker", lambda value, *, slot: resumed.append(value)
    )
    with TestClient(app_module.app) as api:
        path = configured.path + "/" + str(configured.operation) + "/resume"
        assert api.post(path).status_code == 401
        response = api.post(path, headers=configured.headers)
    assert response.status_code == 200 and response.json()["state"] == "completed"
    assert calls == ["corpora_get_import_reconciliation", "corpora_get_import"]
    assert resumed[0]["operation_id"] == str(configured.operation) and not configured.dispatches


def test_upload_version_is_fenced_by_both_head_fields(configured):
    f = configured
    row = f.store.add(f.owner, f.data, filename="review.corpus", state="uploaded")
    body = dict(
        operation_id=str(f.operation), expected_revision=1, upload_id=row["id"], expected_sequence=4
    )
    with TestClient(app_module.app) as api:
        assert api.post(f.path, headers=f.headers, json=body).status_code == 422
        assert not f.dispatches
        body["expected_parent_sha"] = "a" * 40
        response = api.post(f.path, headers=f.headers, json=body)
    assert response.status_code == 201
    assert response.json()["sequence"] == 5
    assert f.calls == ["corpora_begin_uploaded_version"]
    assert f.admissions[0]["p_parent"] == "a" * 40
    assert f.dispatches[0][0].expected_sequence == 4
    assert row["state"] == "consumed"


def test_stale_version_never_starts_a_worker(configured, monkeypatch):
    f = configured
    row = f.store.add(f.owner, f.data, filename="review.corpus", state="uploaded")

    def conflict(self, name, params):
        assert name == "corpora_begin_uploaded_version"
        return {"status": "conflict"}

    monkeypatch.setattr(imports.CreationRPC, "call", conflict)
    with TestClient(app_module.app) as api:
        response = api.post(
            f.path,
            headers=f.headers,
            json=dict(
                operation_id=str(f.operation),
                expected_revision=1,
                upload_id=row["id"],
                expected_sequence=4,
                expected_parent_sha="a" * 40,
            ),
        )
    assert response.status_code == 409
    assert not f.dispatches
    assert row["state"] == "uploaded"
