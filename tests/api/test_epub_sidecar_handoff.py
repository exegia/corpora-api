"""Opt-in real CLI/Core -> API -> local Supabase test, including a lost finalization."""

import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
import uvicorn

from corpora_api.app import app


@contextmanager
def serve(application):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(application, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(0.05)
            assert server.started
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(15)
            assert not thread.is_alive()


@contextmanager
def user(url, env, client):
    email, password = f"{uuid4().hex}@example.test", uuid4().hex + "Qa9!"
    key = env["SERVICE_ROLE_KEY"]
    admin = {"Authorization": f"Bearer {key}", "apikey": key}
    r = client.post(
        url + "/auth/v1/admin/users",
        headers=admin,
        json={"email": email, "password": password, "email_confirm": True},
    )
    assert r.status_code in (200, 201)
    user_id = r.json()["id"]
    try:
        r = client.post(
            url + "/auth/v1/token?grant_type=password",
            headers={"apikey": env["ANON_KEY"]},
            json={"email": email, "password": password},
        )
        assert r.status_code == 200
        yield r.json()["access_token"]
    finally:
        assert client.delete(url + "/auth/v1/admin/users/" + user_id, headers=admin).is_success


@pytest.mark.skipif(
    not os.getenv("CORPORA_EPUB_E2E_STACK"),
    reason="requires disposable local Supabase and real EPUB tools",
)
def test_epub_handoff(tmp_path, monkeypatch):
    stack = json.loads(Path(os.environ["CORPORA_EPUB_E2E_STACK"]).read_text())
    env = stack["env"]
    url = env["API_URL"].rstrip("/")
    assert stack["runtime"] == "native" and urlsplit(url).hostname in ("localhost", "127.0.0.1")
    for name, value in {
        "SUPABASE_URL": url,
        "SUPABASE_SERVICE_ROLE_KEY": env["SERVICE_ROLE_KEY"],
        "SUPABASE_INGEST_API_KEY": env["PUBLISHABLE_KEY"],
        "SUPABASE_JWKS_URL": url + "/auth/v1/.well-known/jwks.json",
        "SUPABASE_JWT_ISSUER": url + "/auth/v1",
    }.items():
        monkeypatch.setenv(name, value)
    unavailable = threading.Event()
    unavailable.set()
    lose_ack = threading.Event()
    progress = threading.Event()
    inspected = threading.Event()

    async def transport(scope, receive, send):
        path = scope.get("path", "")
        if unavailable.is_set() and path.endswith("/complete"):
            await send({"type": "http.response.start", "status": 503, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return

        async def observe(message):
            if lose_ack.is_set() and path.endswith("/complete"):
                if message["type"] == "http.response.start":
                    assert message["status"] == 200
                    await send({"type": "http.response.start", "status": 503, "headers": []})
                elif message["type"] == "http.response.body":
                    await send({"type": "http.response.body", "body": b""})
                return
            if (
                path.endswith("/progress")
                and not progress.is_set()
                and message["type"] == "http.response.start"
                and message["status"] == 200
            ):
                import asyncio

                progress.set()
                await asyncio.to_thread(inspected.wait, 15)
            await send(message)

        await app(scope, receive, observe)

    source = tmp_path / "source.epub"
    shutil.copyfile(os.environ["CORPORA_EPUB_E2E_SOURCE"], source)
    alias = tmp_path / "output-parent"
    alias.symlink_to(tmp_path, target_is_directory=True)
    cli = os.environ["CORPORA_EPUB_E2E_CLI"]
    output = tmp_path / "converted"
    with (
        serve(transport) as api,
        httpx.Client(timeout=15) as client,
        user(url, env, client) as owner,
        user(url, env, client) as other,
    ):
        job = str(uuid4())
        endpoint = f"{api}/v1/sidecar/epub/jobs/{job}"
        auth = {"Authorization": f"Bearer {owner}"}
        foreign = {"Authorization": f"Bearer {other}"}
        run_env = {**os.environ, "CORPORA_USER_TOKEN": owner}
        cmd = [
            cli,
            "epub-handoff",
            str(source),
            "-o",
            str(alias / output.name),
            "--api-url",
            api,
            "--job-id",
            job,
        ]
        with subprocess.Popen(
            cmd, env=run_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        ) as proc:
            try:
                if not progress.wait(20):
                    pytest.fail("No progress event, CLI exit code: " + str(proc.poll()))
                assert client.get(endpoint, headers=auth).json()["status"] == "validating"
                assert client.get(endpoint, headers=foreign).status_code == 404
            finally:
                inspected.set()
            stdout, stderr = proc.communicate(timeout=60)
            assert proc.returncode != 0 and "503" in stderr, (stdout, stderr)
        assert client.get(endpoint, headers=auth).json()["status"] == "uploading"
        assert client.get(endpoint + "/bundle", headers=auth).status_code == 409
        unavailable.clear()

        # Resume from the frozen full ZIP, even if a user moved the output after conversion.
        wrong_owner = subprocess.run(
            cmd,
            env={**run_env, "CORPORA_USER_TOKEN": other},
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert wrong_owner.returncode != 0 and "original job owner" in wrong_owner.stderr
        assert client.get(endpoint, headers=foreign).status_code == 404
        moved_source = source.rename(tmp_path / "moved.epub")
        moved = output.rename(tmp_path / "moved")
        lose_ack.set()
        lost = subprocess.run(cmd, env=run_env, capture_output=True, text=True, timeout=45)
        assert lost.returncode != 0 and "503" in lost.stderr
        assert client.get(endpoint, headers=auth).json()["status"] == "succeeded"
        lose_ack.clear()
        moved.rename(output)
        moved_source.rename(source)
        for _ in range(2):
            retry = subprocess.run(cmd, env=run_env, capture_output=True, text=True, timeout=45)
            assert retry.returncode == 0, retry.stderr
            assert retry.stdout.strip() == job
        receipt = client.get(endpoint, headers=auth).json()
        assert receipt["status"] == "succeeded"
        assert (
            client.put(endpoint + "/progress", headers=auth, json={"status": "converting"}).json()
            == receipt
        )
        assert (
            client.put(endpoint + "/progress", headers=auth, json={"status": "failed"}).status_code
            == 409
        )
        assert (
            client.post(
                endpoint + "/uploads", headers=auth, json={"sha256": "0" * 64, "size": 17}
            ).status_code
            == 409
        )
        assert client.get(endpoint + "/bundle").status_code == 401
        assert client.get(endpoint + "/bundle", headers=foreign).status_code == 404
        ticket = client.get(endpoint + "/bundle", headers=auth).json()
        response = client.get(ticket["download_url"])
        assert response.status_code == 200
        bundle = response.content
        assert len(bundle) == ticket["size"] == receipt["bundle_bytes"]
        assert hashlib.sha256(bundle).hexdigest() == ticket["sha256"] == receipt["bundle_sha256"]
        paths = [p for p in output.rglob("*") if p.is_file()]
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            assert {n for n in archive.namelist() if not n.endswith("/")} == {
                p.relative_to(output).as_posix() for p in paths
            }
            for path in paths:
                assert archive.read(path.relative_to(output).as_posix()) == path.read_bytes()
            assert archive.read("sources/original.epub") == source.read_bytes()
            assert "manifest.json" in archive.namelist() and "tf/otype.tf" in archive.namelist()
        # Both lost acknowledgments must leave exactly one stored object under the owner's job.
        store = url + "/storage/v1/object"
        service = env["SERVICE_ROLE_KEY"]
        admin = {"apikey": service, "Authorization": f"Bearer {service}"}
        uid = client.get(url + "/auth/v1/user", headers={"apikey": env["ANON_KEY"], **auth}).json()[
            "id"
        ]
        prefix = f"{uid}/{job}/"
        objects = client.post(
            store + "/list/epub-sidecar-bundles", headers=admin, json={"prefix": prefix}
        ).json()
        assert len(objects) == 1
        public_spec = client.get(api + "/v1/openapi.json").json()
        assert "/v1/conversions/epub-to-tf" in public_spec["paths"]
        # A damaged transfer cannot commit. A fresh reservation can repair it.
        repair_endpoint = f"{api}/v1/sidecar/epub/jobs/{uuid4()}"
        registration = {"source_sha256": receipt["source_sha256"]}
        assert client.put(repair_endpoint, headers=auth, json=registration).is_success
        assert (
            client.put(
                repair_endpoint, headers=auth, json={**registration, "repair": True}
            ).status_code
            == 409
        )
        info = {"sha256": ticket["sha256"], "size": len(bundle)}
        for corrupt in (True, False):
            reservation = client.post(repair_endpoint + "/uploads", headers=auth, json=info).json()
            payload = b"x" + bundle[1:] if corrupt else bundle
            assert client.put(
                reservation["upload_url"],
                content=payload,
                headers={"Content-Type": "application/zip"},
            ).is_success
            completed = client.put(
                repair_endpoint + "/uploads/" + reservation["upload_id"] + "/complete", headers=auth
            )
            assert completed.status_code == (409 if corrupt else 200)
        repair_key = f"{uid}/{repair_endpoint.rsplit('/', 1)[1]}/{reservation['upload_id']}.zip"
        assert client.delete(
            store + "/epub-sidecar-bundles/" + repair_key, headers=admin
        ).is_success
        object_name = prefix + objects[0]["name"]
        assert client.delete(
            store + "/epub-sidecar-bundles/" + object_name, headers=admin
        ).is_success
