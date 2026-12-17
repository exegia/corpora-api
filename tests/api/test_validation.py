"""Validation of stored corpus uploads and the core validator process boundary."""

import json
import random
from pathlib import Path
from uuid import uuid4

import pytest
from corpus_upload_fakes import FakeUploads, built_corpus, raw_tf_zip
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


def test_core_preflight_passes_a_built_corpus_through_range_reads(
    user_auth: dict[str, str], fake: FakeUploads
) -> None:
    # An incompressible member the preflight has no reason to read.
    padding = random.Random(0).randbytes(2_000_000)
    data = built_corpus({"corpora/padding.tf": b"@node\n\n" + padding})
    upload = fake.add(OWNER, data, filename="notes.corpus", state="uploaded")
    with TestClient(app) as client:
        first = validate(client, user_auth, upload["id"])
        ranges = list(fake.ranges)
        again = validate(client, user_auth, upload["id"])

    assert first.status_code == again.status_code == 200
    assert first.json() == {
        "upload_id": upload["id"],
        "filename": "notes.corpus",
        "valid": True,
        "verification": "unverified",
        "reasons": [],
        "checks": {
            "archive_size": True,
            "central_directory": True,
            "members": True,
            "layout": True,
            "manifest": True,
            "history": True,
            "node_limit": True,
        },
    }
    assert again.json()["verification"] == "unverified"
    assert upload["state"] == "uploaded" and upload["verification"] == "unverified"
    # Core read the stored object only through range requests, and skipped the padding
    # member it does not need.
    object_reads = [r for r in fake.requests if r.startswith("GET /storage/v1/object/")]
    assert ranges and len(object_reads) == len(fake.ranges)
    assert sum(end - start + 1 for start, end in ranges) < len(data) // 4


def test_core_preflight_checks_a_zip_as_raw_text_fabric(
    user_auth: dict[str, str], fake: FakeUploads
) -> None:
    upload = fake.add(OWNER, raw_tf_zip(), filename="dataset.zip", state="uploaded")
    with TestClient(app) as client:
        response = validate(client, user_auth, upload["id"])
    assert response.status_code == 200
    assert response.json()["valid"] is True
    assert response.json()["checks"]["manifest"] is None
    assert response.json()["checks"]["history"] is None
    assert upload["verification"] == "unverified"


@pytest.mark.parametrize(
    ("data", "check", "reason"),
    [
        (built_corpus(drop=("history.yml",)), "layout", "missing history.yml"),
        (built_corpus({"manifest.yml": "format: corpus\n"}), "manifest", "manifest.yml"),
        (built_corpus({"tf/otype.tf": "@node\n\n1\tword\n"}), "layout", "tf/otype.tf"),
        (b"not a zip archive", "central_directory", "Unreadable archive"),
    ],
)
def test_core_preflight_rejects_an_archive_it_cannot_accept(
    user_auth: dict[str, str], fake: FakeUploads, data: bytes, check: str, reason: str
) -> None:
    upload = fake.add(OWNER, data, filename="notes.corpus", state="uploaded")
    with TestClient(app) as client:
        response = validate(client, user_auth, upload["id"])
        again = validate(client, user_auth, upload["id"])
    assert response.status_code == 200
    verdict = response.json()
    assert verdict["valid"] is False and verdict["verification"] is None
    assert verdict["checks"][check] is False and reason in verdict["reasons"][0]
    assert upload["state"] == "rejected" and upload["rejection"] == "preflight_failed"
    assert again.status_code == 410


def test_core_preflight_read_budget_fits_the_range_read_budget() -> None:
    from corpus_validate import validator

    assert validator.MAX_PREFLIGHT_READ_BYTES <= corpus_upload_validation.PREFLIGHT_READ_BUDGET


def test_core_preflight_rejects_an_oversized_otype(
    user_auth: dict[str, str], fake: FakeUploads
) -> None:
    from corpus_validate import validator

    # Incompressible, so both the packed and unpacked sizes exceed Core's limit.
    body = random.Random(1).randbytes(validator.MAX_OTYPE_BYTES + 1)
    data = built_corpus({"corpora/otype.tf": b"@node\n\n" + body})
    upload = fake.add(OWNER, data, filename="notes.corpus", state="uploaded")
    with TestClient(app) as client:
        response = validate(client, user_auth, upload["id"])
    assert response.status_code == 200
    verdict = response.json()
    assert verdict["valid"] is False and verdict["checks"]["node_limit"] is False
    assert "otype.tf exceeds" in verdict["reasons"][0]
    assert upload["state"] == "rejected" and upload["rejection"] == "preflight_failed"
    assert sum(end - start + 1 for start, end in fake.ranges) < len(data)


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Stand in for Core's preflight_archive(stream, size, *, name); it reads the last bytes."""
    seen: list[tuple[int, str]] = []

    def preflight(stream, size: int, *, name: str) -> dict:
        seen.append((size, name))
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
    assert core == [(1004, "mini.corpus"), (1004, "bad.zip"), (1004, "mini.corpus")]
    # Only ranged reads of the stored object, never the whole archive.
    assert all(end - start < 1004 for start, end in fake.ranges)


def test_invalid_core_verdict_is_a_server_error(
    user_auth: dict[str, str], fake: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        corpus_upload_validation, "core_preflight", lambda: lambda _stream, _size, name: {"ok": 1}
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
