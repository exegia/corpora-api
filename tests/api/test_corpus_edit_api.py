"""Retired server-side edit/restore routes and active version-save reconciliation."""

import importlib
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from corpora_api import corpus_edit_api as edits

app = importlib.import_module("corpora_api.app")


@pytest.fixture
def configured(monkeypatch):
    for name, value in {
        "CORPORA_CORPUS_CREATION_ENABLED": "1",
        "SUPABASE_URL": "https://db.test",
        "SUPABASE_SERVICE_ROLE_KEY": "fixture-placeholder",
        "HF_CORPUS_ORGANIZATION": "fixture",
        "HF_CORPUS_PROVISION_TOKEN": "fixture-placeholder",
    }.items():
        monkeypatch.setenv(name, value)
    claims = {"sub": str(uuid4()), "session_id": str(uuid4()), "exp": int(time.time()) + 3600}
    monkeypatch.setattr(app, "verify_user_token", lambda _: claims)
    monkeypatch.setattr(app, "ingest_session_active", lambda _: True)
    corpus, operation = uuid4(), uuid4()
    return {
        "corpus": corpus,
        "operation": operation,
        "headers": {"Authorization": "Bearer fixture"},
        "body": {
            "operation_id": str(operation),
            "expected_sequence": 1,
            "expected_commit": "a" * 40,
        },
    }


def test_retired_server_edit_and_restore_routes_are_not_registered(configured):
    corpus = configured["corpus"]
    headers = configured["headers"]
    body = configured["body"]
    with TestClient(app.app) as api:
        manifest = api.patch(
            f"/v1/corpora/{corpus}/manifest",
            headers=headers,
            json={**body, "changes": {"name": "new"}},
        )
        node = api.patch(
            f"/v1/corpora/{corpus}/nodes/1",
            headers=headers,
            json={**body, "features": {"text": "Changed"}},
        )
        restore = api.post(
            f"/v1/corpora/{corpus}/versions/1/restore",
            headers=headers,
            json=body,
        )
    assert manifest.status_code == 405
    assert node.status_code == 405
    assert restore.status_code == 404


def test_reconcile_unresolved_candidate_keeps_uncertain_state(configured, monkeypatch):
    from corpora_api import corpus_import_worker

    corpus, operation = configured["corpus"], configured["operation"]
    claim, publication = uuid4(), uuid4()
    target = {
        "status": "ready",
        "mode": "upload",
        "corpus_id": str(corpus),
        "operation_id": str(operation),
        "claim_id": str(claim),
        "publication_claim": str(publication),
        "repo_id": f"fixture/corpus-{corpus}",
        "repo_type": "dataset",
        "expected_sequence": 1,
        "expected_parent_sha": "a" * 40,
        "input_sha256": "b" * 64,
        "archive_size": 10,
        "stage_sha": "c" * 40,
        "stage_path": f".corpora-staging/{operation}/{claim}.corpus",
    }

    def rpc(_self, name, _params):
        if name == "corpora_get_save_reconciliation":
            return target
        assert name == "corpora_get_version_save"
        return {
            "status": "existing",
            "corpus_id": str(corpus),
            "operation_id": str(operation),
            "state": "uncertain",
            "sequence": None,
        }

    def unavailable(*_args, **_kwargs):
        raise TimeoutError("Missing or changing Hub ref")

    monkeypatch.setattr(edits.CreationRPC, "call", rpc)
    monkeypatch.setattr(corpus_import_worker, "run_reconciliation_worker", unavailable)
    with TestClient(app.app) as api:
        response = api.post(
            f"/v1/corpora/{corpus}/edits/{operation}/reconcile",
            headers=configured["headers"],
        )
    assert response.status_code == 202
    assert response.json()["state"] == "uncertain"
    assert response.headers["cache-control"] == "no-store"


def test_reconcile_without_durable_stage_does_not_start_worker(configured, monkeypatch):
    from corpora_api import corpus_import_worker

    corpus, operation = configured["corpus"], configured["operation"]

    def rpc(_self, name, _params):
        if name == "corpora_get_save_reconciliation":
            return {"status": "unresolved"}
        assert name == "corpora_get_version_save"
        return {
            "status": "existing",
            "corpus_id": str(corpus),
            "operation_id": str(operation),
            "state": "uncertain",
            "sequence": None,
        }

    monkeypatch.setattr(edits.CreationRPC, "call", rpc)
    monkeypatch.setattr(
        corpus_import_worker,
        "run_reconciliation_worker",
        lambda *_a, **_kw: pytest.fail("Must not restart a worker"),
    )
    with TestClient(app.app) as api:
        response = api.post(
            f"/v1/corpora/{corpus}/edits/{operation}/reconcile",
            headers=configured["headers"],
        )
    assert response.status_code == 202 and response.json()["state"] == "uncertain"


def test_get_edit_returns_version_save_status(configured, monkeypatch):
    corpus, operation = configured["corpus"], configured["operation"]
    monkeypatch.setattr(
        edits.CreationRPC,
        "call",
        lambda _self, name, _params: (
            {
                "status": "existing",
                "corpus_id": str(corpus),
                "operation_id": str(operation),
                "state": "completed",
                "sequence": 2,
            }
            if name == "corpora_get_version_save"
            else pytest.fail("Unexpected RPC " + name)
        ),
    )
    with TestClient(app.app) as api:
        unauthorized = api.get(f"/v1/corpora/{corpus}/edits/{operation}")
        response = api.get(f"/v1/corpora/{corpus}/edits/{operation}", headers=configured["headers"])
    assert unauthorized.status_code == 401
    assert response.status_code == 200
    assert response.json()["sequence"] == 2
    assert response.headers["cache-control"] == "no-store"
