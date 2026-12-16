"""Opt-in signed upload round trip against a disposable local Supabase stack.

Prepare the stack with corpora-data's bootstrap guide (including
`20261216090000_corpus_uploads.sql` and the initializer), then run with
`CORPORA_TEST_UPLOADS_WORKDIR=/tmp/corpora-fresh`.
"""

import hashlib
import json
import os
import subprocess
import zipfile
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from corpora_api import corpus_upload_validation
from corpora_api.app import app

pytestmark = pytest.mark.skipif(
    not os.getenv("CORPORA_TEST_UPLOADS_WORKDIR"),
    reason="requires a disposable local Supabase stack with the corpus upload migration",
)


def test_signed_upload_round_trip(monkeypatch):
    status = subprocess.run(
        [
            "supabase",
            "status",
            "--workdir",
            os.environ["CORPORA_TEST_UPLOADS_WORKDIR"],
            "--output-format",
            "json",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    env = json.loads(status.stdout)["env"]
    url = env["API_URL"].rstrip("/")
    assert urlsplit(url).hostname in ("localhost", "127.0.0.1")
    service = env["SERVICE_ROLE_KEY"]
    admin = {"apikey": service, "Authorization": f"Bearer {service}"}
    monkeypatch.setenv("SUPABASE_URL", url)
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", service)
    with httpx.Client(timeout=30, trust_env=False) as client:
        created = client.post(
            url + "/auth/v1/admin/users",
            headers=admin,
            json={"email": f"{uuid4().hex}@example.test", "email_confirm": True},
        )
        assert created.status_code in (200, 201), created.text
        user = created.json()["id"]
        monkeypatch.setattr("corpora_api.app.verify_user_token", lambda _token: {"sub": user})
        monkeypatch.setattr("corpora_api.app.ingest_session_active", lambda _token: True)
        auth = {"Authorization": "Bearer fixture"}
        data = b"PK\x05\x06" + bytes(18)
        try:
            with TestClient(app) as api:
                ticket = api.post(
                    "/v1/corpus-uploads",
                    headers=auth,
                    json={
                        "filename": "fixture.corpus",
                        "size": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    },
                )
                assert ticket.status_code == 201, ticket.text
                upload = ticket.json()["upload_id"]
                path = f"/v1/corpus-uploads/{upload}"
                assert api.post(path + "/complete", headers=auth).status_code == 409
                put = client.put(
                    ticket.json()["upload_url"],
                    headers={"Content-Type": "application/octet-stream"},
                    content=data,
                )
                assert put.status_code == 200, put.text
                done = api.post(path + "/complete", headers=auth)
                assert done.status_code == 200 and done.json()["state"] == "uploaded", done.text
                # Core's preflight (exegia/corpora-core#229) is not in the pinned Core yet.
                checked = api.post("/v1/validate", headers=auth, json={"upload_id": upload})
                assert checked.status_code == 501, checked.text
                assert api.get(path, headers=auth).json()["verification"] is None

                # With a stand-in for Core's preflight, the seam reads the stored object
                # through real Storage range requests and records `unverified`.
                def preflight(stream, size):
                    with zipfile.ZipFile(stream) as archive:
                        names = archive.namelist()
                    return {"valid": names == [], "reasons": [], "checks": {"zip": True}}

                monkeypatch.setattr(corpus_upload_validation, "core_preflight", lambda: preflight)
                checked = api.post("/v1/validate", headers=auth, json={"upload_id": upload})
                assert checked.status_code == 200, checked.text
                assert checked.json()["verification"] == "unverified"
                verified = api.post(path + "/verified", headers=auth)
                assert verified.json()["verification"] == "verified", verified.text

                # A stored object that differs from its declaration is rejected and deleted.
                bad = api.post(
                    "/v1/corpus-uploads",
                    headers=auth,
                    json={"filename": "bad.corpus", "size": len(data), "sha256": "0" * 64},
                ).json()
                put = client.put(
                    bad["upload_url"],
                    headers={"Content-Type": "application/octet-stream"},
                    content=data,
                )
                assert put.status_code == 200, put.text
                response = api.post(f"/v1/corpus-uploads/{bad['upload_id']}/complete", headers=auth)
                assert response.status_code == 422
                row = api.get(f"/v1/corpus-uploads/{bad['upload_id']}", headers=auth).json()
                assert row["state"] == "rejected" and row["rejection"] == "sha256_mismatch"
        finally:
            rows = client.get(
                url + "/rest/v1/corpus_uploads",
                headers=admin,
                params={"owner_id": f"eq.{user}", "select": "object_path"},
            ).json()
            for row in rows:
                client.delete(
                    url + "/storage/v1/object/corpus-uploads/" + row["object_path"], headers=admin
                )
            client.delete(url + "/auth/v1/admin/users/" + user, headers=admin)
