"""Validation of stored corpus uploads and the core validator process boundary."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from corpus_upload_fakes import FakeUploads
from fastapi.testclient import TestClient

from corpora_api import corpus_upload_validation, corpus_uploads
from corpora_api.app import app
from corpora_api.auth import UserAuthError
from corpora_api.validation import ValidationBridge, ValidationUnsupported

OWNER = str(uuid4())


@pytest.fixture
def user_auth(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setenv("CORPORA_API_TOKEN", "service-token")

    def verify(token: str) -> dict[str, str]:
        if token != "user-access-token":
            raise UserAuthError("Invalid user token")
        return {"sub": OWNER}

    monkeypatch.setattr("corpora_api.app.verify_user_token", verify)
    monkeypatch.setattr("corpora_api.app.ingest_session_active", lambda _: True)
    return {"Authorization": "Bearer user-access-token"}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeUploads:
    store = FakeUploads()
    monkeypatch.setattr(corpus_uploads, "backend", store.backend)
    return store


def validate(client: TestClient, headers: dict[str, str], upload_id: str):
    return client.post("/v1/validate", headers=headers, json={"upload_id": upload_id})


def test_validation_requires_user_token_even_with_service_token(
    user_auth: dict[str, str], fake: FakeUploads
) -> None:
    upload = fake.add(OWNER, b"archive", state="uploaded")
    with TestClient(app) as client:
        assert validate(client, {}, upload["id"]).status_code == 401
        assert (
            validate(client, {"Authorization": "Bearer service-token"}, upload["id"]).status_code
            == 401
        )
        schema = client.get("/v1/openapi.json").json()
    assert schema["paths"]["/v1/validate"]["post"]["security"] == [{"SupabaseUserJWT": []}]


def test_preflight_waits_for_core(user_auth: dict[str, str], fake: FakeUploads) -> None:
    upload = fake.add(OWNER, b"archive", state="uploaded")
    with TestClient(app) as client:
        response = validate(client, user_auth, upload["id"])
    assert response.status_code == 501
    assert "preflight_archive" in response.json()["detail"]
    assert upload["state"] == "uploaded" and upload["verification"] is None
    # Nothing reads the archive in the API.
    assert not any(r.startswith("GET /storage/v1/object/") for r in fake.requests)


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Stand in for Core's preflight_archive(stream, size); it reads the zip's last bytes."""
    seen: list[int] = []

    def preflight(stream, size: int) -> dict:
        seen.append(size)
        stream.seek(-4, 2)
        valid = stream.read(4) == b"good"
        return {
            "valid": valid,
            "reasons": [] if valid else ["central directory is unreadable"],
            "checks": {"central_directory": valid},
        }

    monkeypatch.setattr(corpus_upload_validation, "core_preflight", lambda: preflight)
    return seen


def test_preflight_marks_uploads_unverified_or_rejected(
    user_auth: dict[str, str], fake: FakeUploads, core: list[int]
) -> None:
    good = fake.add(OWNER, b"x" * 1000 + b"good", filename="mini.corpus", state="uploaded")
    bad = fake.add(OWNER, b"x" * 1000 + b"bad!", filename="bad.zip", state="uploaded")
    with TestClient(app) as client:
        success = validate(client, user_auth, good["id"])
        invalid = validate(client, user_auth, bad["id"])
        again = validate(client, user_auth, good["id"])
        rejected = validate(client, user_auth, bad["id"])

    assert success.status_code == again.status_code == 200
    assert success.json() == {
        "upload_id": good["id"],
        "filename": "mini.corpus",
        "valid": True,
        "verification": "unverified",
        "reasons": [],
        "checks": {"central_directory": True},
    }
    assert invalid.status_code == 200 and invalid.json()["valid"] is False
    assert invalid.json()["verification"] is None
    assert good["verification"] == "unverified" and good["state"] == "uploaded"
    assert bad["state"] == "rejected" and bad["rejection"] == "preflight_failed"
    assert rejected.status_code == 410
    assert core == [1004, 1004, 1004]
    # Only ranged reads of the stored object, never the whole archive.
    assert all(end - start < 1004 for start, end in fake.ranges)


def test_invalid_core_verdict_is_a_server_error(
    user_auth: dict[str, str], fake: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        corpus_upload_validation, "core_preflight", lambda: lambda _stream, _size: {"ok": 1}
    )
    upload = fake.add(OWNER, b"archive", state="uploaded")
    with TestClient(app) as client:
        assert validate(client, user_auth, upload["id"]).status_code == 502
    assert upload["state"] == "uploaded" and upload["verification"] is None


def test_validation_takes_only_owned_completed_uploads(
    user_auth: dict[str, str], fake: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        corpus_upload_validation, "core_preflight", lambda: pytest.fail("preflighted")
    )
    pending = fake.add(OWNER, b"archive")
    foreign = fake.add(str(uuid4()), b"archive", state="uploaded")
    consumed = fake.add(OWNER, b"archive", state="consumed")
    with TestClient(app) as client:
        assert validate(client, user_auth, pending["id"]).status_code == 409
        assert validate(client, user_auth, foreign["id"]).status_code == 404
        assert validate(client, user_auth, str(uuid4())).status_code == 404
        assert validate(client, user_auth, consumed["id"]).status_code == 410
        legacy = client.post(
            "/v1/validate", headers=user_auth, files={"file": ("mini.corpus", b"archive")}
        )
        path = client.post("/v1/validate", headers=user_auth, json={"path": "/etc/passwd"})
    assert legacy.status_code == path.status_code == 422


def test_bridge_rejects_unsupported_names() -> None:
    with pytest.raises(ValidationUnsupported):
        ValidationBridge(executable="missing-corpora-validate").validate("mini.pdf", b"content")
    with pytest.raises(ValidationUnsupported):
        ValidationBridge(executable="missing-corpora-validate").validate(
            "a" * 256 + ".zip", b"content"
        )


def test_bridge_checks_core_response_and_hides_staging_path(tmp_path: Path) -> None:
    executable = tmp_path / "validator"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "print(json.dumps({'corpus': 'mini', 'path': sys.argv[3], 'valid': True, "
        "'stats': None, 'reasons': [], 'checks': {'archive': True}}))\n"
    )
    executable.chmod(0o755)
    result = ValidationBridge(str(executable)).validate("mini.zip", b"archive")
    assert result["path"] == "mini.zip"
    assert "corpora-api-validate-" not in json.dumps(result)
