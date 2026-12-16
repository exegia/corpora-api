"""Signed corpus uploads: records, signed URLs, streamed integrity checks and cleanup."""

import hashlib
from uuid import uuid4

import pytest
from corpus_upload_fakes import FakeUploads
from fastapi import HTTPException
from fastapi.testclient import TestClient

from corpora_api import corpus_uploads
from corpora_api.app import app
from corpora_api.auth import UserAuthError

OWNER = str(uuid4())


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeUploads:
    monkeypatch.setenv("CORPORA_API_TOKEN", "service-token")

    def verify(token: str) -> dict[str, str]:
        if token != "user-access-token":
            raise UserAuthError("Invalid user token")
        return {"sub": OWNER}

    monkeypatch.setattr("corpora_api.app.verify_user_token", verify)
    monkeypatch.setattr("corpora_api.app.ingest_session_active", lambda _: True)
    store = FakeUploads()
    monkeypatch.setattr(corpus_uploads, "backend", store.backend)
    return store


AUTH = {"Authorization": "Bearer user-access-token"}


def request_body(data: bytes, filename: str = "book.corpus") -> dict:
    return {"filename": filename, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def test_create_returns_signed_url_for_an_api_chosen_path(fake: FakeUploads) -> None:
    with TestClient(app) as client:
        response = client.post("/v1/corpus-uploads", headers=AUTH, json=request_body(b"bytes"))
    assert response.status_code == 201, response.text
    body = response.json()
    row = fake.rows[body["upload_id"]]
    assert row["owner_id"] == OWNER and row["object_path"] == f"{OWNER}/{row['id']}.corpus"
    assert body["state"] == "pending" and body["size"] == 5 and body["format"] == "corpus"
    assert body["upload_url"] == (
        f"https://db.test/storage/v1/object/upload/sign/corpus-uploads/{row['object_path']}"
        "?token=signed"
    )
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize(
    "body",
    [
        {"filename": "big.corpus", "size": 200_000_001, "sha256": "0" * 64},
        {"filename": "empty.corpus", "size": 0, "sha256": "0" * 64},
        {"filename": "book.pdf", "size": 1, "sha256": "0" * 64},
        {"filename": "a/b.corpus", "size": 1, "sha256": "0" * 64},
        {"filename": "book.corpus", "size": 1, "sha256": "ABC"},
        {"filename": "book.corpus", "size": "1", "sha256": "0" * 64},
    ],
)
def test_create_rejects_invalid_declarations(fake: FakeUploads, body: dict) -> None:
    with TestClient(app) as client:
        assert client.post("/v1/corpus-uploads", headers=AUTH, json=body).status_code == 422
    assert not fake.rows


def test_routes_require_a_user_token(fake: FakeUploads) -> None:
    upload = fake.add(OWNER, b"data")
    with TestClient(app) as client:
        for headers in ({}, {"Authorization": "Bearer service-token"}):
            assert (
                client.post(
                    "/v1/corpus-uploads", headers=headers, json=request_body(b"x")
                ).status_code
                == 401
            )
            assert (
                client.get(f"/v1/corpus-uploads/{upload['id']}", headers=headers).status_code == 401
            )
            assert (
                client.post(
                    f"/v1/corpus-uploads/{upload['id']}/complete", headers=headers
                ).status_code
                == 401
            )


def test_create_requires_the_private_limited_bucket(fake: FakeUploads) -> None:
    fake.bucket["file_size_limit"] = 50 * 1024 * 1024
    with TestClient(app) as client:
        response = client.post("/v1/corpus-uploads", headers=AUTH, json=request_body(b"x"))
    assert response.status_code == 503 and not fake.rows


def test_too_many_open_uploads(fake: FakeUploads) -> None:
    for _ in range(10):
        fake.add(OWNER, b"x")
    with TestClient(app) as client:
        response = client.post("/v1/corpus-uploads", headers=AUTH, json=request_body(b"x"))
    assert response.status_code == 429


def test_complete_streams_and_accepts_matching_bytes(fake: FakeUploads) -> None:
    upload = fake.add(OWNER, b"archive bytes")
    with TestClient(app) as client:
        response = client.post(f"/v1/corpus-uploads/{upload['id']}/complete", headers=AUTH)
        again = client.post(f"/v1/corpus-uploads/{upload['id']}/complete", headers=AUTH)
        read = client.get(f"/v1/corpus-uploads/{upload['id']}", headers=AUTH)
    assert response.status_code == 200 and response.json()["state"] == "uploaded"
    assert again.json()["state"] == read.json()["state"] == "uploaded"


@pytest.mark.parametrize(
    ("stored", "reason"), [(b"archive byteZ", "sha256_mismatch"), (b"short", "size_mismatch")]
)
def test_complete_rejects_and_deletes_mismatched_bytes(
    fake: FakeUploads, stored: bytes, reason: str
) -> None:
    upload = fake.add(OWNER, b"archive bytes", stored=False)
    fake.objects[upload["object_path"]] = stored
    with TestClient(app) as client:
        response = client.post(f"/v1/corpus-uploads/{upload['id']}/complete", headers=AUTH)
    assert response.status_code == 422
    assert upload["state"] == "rejected" and upload["rejection"] == reason
    assert upload["object_path"] not in fake.objects


def test_complete_before_upload_and_foreign_uploads(fake: FakeUploads) -> None:
    missing = fake.add(OWNER, b"data", stored=False)
    foreign = fake.add(str(uuid4()), b"data")
    expired = fake.add(OWNER, b"data", state="expired")
    with TestClient(app) as client:
        assert (
            client.post(f"/v1/corpus-uploads/{missing['id']}/complete", headers=AUTH).status_code
            == 409
        )
        for path in (f"/{foreign['id']}", f"/{uuid4()}"):
            assert client.get("/v1/corpus-uploads" + path, headers=AUTH).status_code == 404
            assert (
                client.post("/v1/corpus-uploads" + path + "/complete", headers=AUTH).status_code
                == 404
            )
        assert (
            client.post(f"/v1/corpus-uploads/{expired['id']}/complete", headers=AUTH).status_code
            == 410
        )
    assert missing["state"] == "pending" and foreign["state"] == "pending"


def test_new_uploads_sweep_finished_objects(fake: FakeUploads) -> None:
    done = [fake.add(OWNER, b"a", state=s) for s in ("consumed", "expired", "rejected")]
    kept = fake.add(OWNER, b"b", state="uploaded")
    with TestClient(app) as client:
        assert (
            client.post("/v1/corpus-uploads", headers=AUTH, json=request_body(b"c")).status_code
            == 201
        )
    assert all(row["object_path"] not in fake.objects for row in done)
    assert all(row["object_removed_at"] for row in done)
    assert kept["object_path"] in fake.objects and kept["object_removed_at"] is None


def test_failed_sweep_does_not_block_new_uploads(fake: FakeUploads, monkeypatch) -> None:
    def broken(*_args, **_kwargs):
        raise HTTPException(503, "down")

    monkeypatch.setattr(corpus_uploads, "sweep", broken)
    with TestClient(app) as client:
        assert (
            client.post("/v1/corpus-uploads", headers=AUTH, json=request_body(b"c")).status_code
            == 201
        )


def test_ranged_reader_reads_only_requested_ranges(fake: FakeUploads) -> None:
    import io
    import zipfile

    from corpora_api.corpus_upload_validation import (
        RangedObjectReader,
        StoredUploadPreflightError,
    )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("manifest.yml", "name: fixture\n")
        archive.writestr("corpora/otype.tf", "x" * 500_000)
    data = buffer.getvalue()
    row = fake.add(OWNER, data, state="uploaded")
    url = corpus_uploads.object_url(row)
    with fake.backend() as client:
        raw = RangedObjectReader(client, url, len(data))
        with zipfile.ZipFile(io.BufferedReader(raw, buffer_size=4096)) as archive:
            assert archive.read("manifest.yml") == b"name: fixture\n"
        assert 0 < raw.bytes_read < len(data) // 10
        with pytest.raises(StoredUploadPreflightError):
            RangedObjectReader(client, url, len(data), budget=10).read(11)
    assert fake.ranges


def test_full_load_can_be_reported_after_the_preflight(fake: FakeUploads) -> None:
    pending = fake.add(OWNER, b"data")
    checked = fake.add(OWNER, b"data", state="consumed", verification="unverified")
    with TestClient(app) as client:
        assert (
            client.post(f"/v1/corpus-uploads/{pending['id']}/verified", headers=AUTH).status_code
            == 409
        )
        response = client.post(f"/v1/corpus-uploads/{checked['id']}/verified", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["verification"] == "verified"
    assert response.json()["state"] == "consumed"
