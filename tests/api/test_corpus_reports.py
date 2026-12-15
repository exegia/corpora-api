"""Corpus report HTTP and MCP transport tests with optional real local Supabase."""

import asyncio
import base64
import io
import json
import os
import shlex
import subprocess
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import httpx2
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.utilities.asgi_transport import StreamingASGITransport, run_asgi_lifespan

from corpora_api.app import app
from corpora_api.corpus_reports import WORKER_VERSION, _import_context


def test_unsigned_report_requests_are_denied():
    with TestClient(app) as api:
        for path in ("/v1/corpus-reports", "/v1/corpus-reports/mcp/"):
            assert api.post(path, json={}).status_code == 401


@pytest.fixture
def local_provider(tmp_path):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(
                (
                    self.headers.get("Authorization"),
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                )
            )
            reply = (
                {
                    "dataset_profile": "Fixture edition profile",
                    "conventions": [],
                    "ambiguities": [],
                    "needs_review": False,
                }
                if len(requests) == 1
                else {"families": [], "relationships": []}
            )
            response = json.dumps(
                {
                    "model": "fixture-model",
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": json.dumps(reply)},
                        }
                    ],
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
        (tmp_path / "sitecustomize.py").write_text(
            "from doc4cf.providers import PROVIDERS\n"
            f"PROVIDERS['openai'] = (*PROVIDERS['openai'][:2], {endpoint!r})\n"
        )
        wrapper = tmp_path / "worker"
        wrapper.write_text(
            "#!/bin/sh\nexec env PYTHONPATH="
            + shlex.quote(str(tmp_path))
            + " "
            + shlex.quote(os.environ["CORPORA_REPORT_WORKER_BIN"])
            + ' "$@"\n'
        )
        wrapper.chmod(0o700)
        yield wrapper, requests
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.skipif(
    "CORPUS_REPORT_TEST_WORKDIR" not in os.environ, reason="needs local Supabase and worker"
)
def test_report_storage_and_transports(monkeypatch, local_provider):
    work = Path(os.environ["CORPUS_REPORT_TEST_WORKDIR"]).resolve(strict=True)
    env = json.loads(
        subprocess.check_output(
            ["supabase", "status", "--workdir", str(work), "--output-format", "json"]
        )
    )["env"]
    url = env["API_URL"].rstrip("/")
    assert urlparse(url).hostname in {"localhost", "127.0.0.1", "::1"}
    service, anon = env["SERVICE_ROLE_KEY"], env["ANON_KEY"]
    for name, value in {
        "SUPABASE_URL": url,
        "SUPABASE_SERVICE_ROLE_KEY": service,
        "SUPABASE_INGEST_API_KEY": env["PUBLISHABLE_KEY"],
        "SUPABASE_JWKS_URL": url + "/auth/v1/.well-known/jwks.json",
        "SUPABASE_JWT_ISSUER": url + "/auth/v1",
    }.items():
        monkeypatch.setenv(name, value)
    admin = {"apikey": service, "Authorization": "Bearer " + service}
    with httpx.Client(timeout=20) as db:
        ids, tokens = [], []
        try:
            for _ in range(2):
                credentials = {
                    "email": uuid4().hex + "@example.test",
                    "password": uuid4().hex + "aA1!",
                }
                user = db.post(
                    url + "/auth/v1/admin/users",
                    headers=admin,
                    json={**credentials, "email_confirm": True},
                )
                user.raise_for_status()
                ids.append(user.json()["id"])
                auth = db.post(
                    url + "/auth/v1/token?grant_type=password",
                    headers={"apikey": anon},
                    json=credentials,
                )
                auth.raise_for_status()
                tokens.append({"Authorization": "Bearer " + auth.json()["access_token"]})
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w") as bundle:
                for path in Path(os.environ["CORPUS_REPORT_TEST_TF"]).glob("*.tf"):
                    bundle.write(path, path.name)
            payload = {
                "archive_base64": base64.b64encode(data.getvalue()).decode(),
                "operation": "markdown",
            }
            worker = os.environ["CORPORA_REPORT_WORKER_BIN"]
            with TestClient(app) as api:
                result = api.post("/v1/corpus-reports", headers=tokens[0], json=payload)
                assert result.status_code == 200, result.text[:150]
                assert result.headers["cache-control"] == "private, no-store"
                report = result.json()
                with zipfile.ZipFile(io.BytesIO(base64.b64decode(report["archive_base64"]))) as out:
                    assert {"markdown/index.md", "audit.html", "knowledge_graph.json"} <= set(
                        out.namelist()
                    )
                key = report["cache_key"]
                path = "/v1/corpus-reports/" + key
                assert api.get(path, headers=tokens[1]).status_code == 404
                assert api.get(path, headers=tokens[0]).json() == report
                wrapper, requests = local_provider
                monkeypatch.setenv("CORPORA_REPORT_WORKER_BIN", str(wrapper))
                analyze = {
                    **payload,
                    "operation": "analyze",
                    "provider": "openai",
                    "model": "fixture-model",
                }
                headers = {**tokens[0], "X-AI-Api-Key": "local-provider-fixture"}
                analysis = api.post("/v1/corpus-reports", headers=headers, json=analyze)
                assert analysis.status_code == 200, analysis.text[:160]
                assert len(requests) == 2
                assert all(
                    auth == "Bearer local-provider-fixture" and req["model"] == "fixture-model"
                    for auth, req in requests
                )
                assert (
                    api.post("/v1/corpus-reports", headers=headers, json=analyze).json()
                    == analysis.json()
                )
                assert len(requests) == 2
                reuse = {**payload, "context_key": analysis.json()["cache_key"]}
                assert (
                    api.post("/v1/corpus-reports", headers=tokens[1], json=reuse).status_code == 404
                )
                render = api.post("/v1/corpus-reports", headers=tokens[0], json=reuse)
                assert render.status_code == 200, render.text[:160]
                with zipfile.ZipFile(
                    io.BytesIO(base64.b64decode(render.json()["archive_base64"]))
                ) as out:
                    assert b"Fixture edition profile" in out.read("dataset.html")
                    assert "relationships.html" in out.namelist()
                external = {**payload, "context_archive_base64": analysis.json()["archive_base64"]}
                imported = api.post("/v1/corpus-reports", headers=tokens[1], json=external)
                assert imported.status_code == 200, imported.text[:160]
                with zipfile.ZipFile(
                    io.BytesIO(base64.b64decode(imported.json()["archive_base64"]))
                ) as out:
                    assert b"Fixture edition profile" in out.read("dataset.html")
                assert (
                    api.post(
                        "/v1/corpus-reports",
                        headers=tokens[0],
                        json={**payload, "context_archive_base64": payload["archive_base64"]},
                    ).status_code
                    == 422
                )
                assert len(requests) == 2
                monkeypatch.setenv("CORPORA_REPORT_WORKER_BIN", "/missing")
                assert (
                    api.post("/v1/corpus-reports", headers=tokens[0], json=payload).json() == report
                )

            def factory(**kwargs):
                return httpx2.AsyncClient(transport=StreamingASGITransport(app), **kwargs)

            async def check_mcp():
                async with run_asgi_lifespan(app):
                    transport = StreamableHttpTransport(
                        url="http://testserver/v1/corpus-reports/mcp/",
                        headers=tokens[0],
                        httpx_client_factory=factory,
                    )
                    async with Client(transport) as client:
                        for tool, args in (
                            ("read_corpus_report", {"cache_key": key}),
                            ("create_corpus_report", {"request": payload}),
                        ):
                            result = await client.call_tool(tool, args)
                            assert result.structured_content["cache_key"] == key
                        fresh = await client.call_tool(
                            "create_corpus_report",
                            {"request": {**payload, "operation": "validate-tei"}},
                        )
                        assert fresh.structured_content["validation_passed"] is True
                        assert fresh.structured_content["cache_key"] != key

            monkeypatch.setenv("CORPORA_REPORT_WORKER_BIN", worker)
            asyncio.run(check_mcp())
            for headers in ({"apikey": anon}, {"apikey": anon, **tokens[0]}):
                assert db.get(url + "/rest/v1/doc4cf_reports", headers=headers).status_code in (
                    401,
                    403,
                )
            db.post(
                url + "/auth/v1/logout?scope=local", headers={"apikey": anon, **tokens[0]}
            ).raise_for_status()
            with TestClient(app) as api:
                assert api.get(path, headers=tokens[0]).status_code == 401
                revoked = api.post("/v1/corpus-reports/mcp/", headers=tokens[0], json={})
                assert revoked.status_code == 401
        finally:
            for user_id in ids:
                db.delete(url + "/auth/v1/admin/users/" + user_id, headers=admin).raise_for_status()


@pytest.mark.parametrize(
    "compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2]
)
def test_import_context_uses_bounded_archive_formats(tmp_path, compression):
    stream = io.BytesIO()
    records = ("dataset_context.json", "feature_families.json", "feature_relationships.json")
    with zipfile.ZipFile(stream, "w", compression=compression) as archive:
        for name in records:
            archive.writestr(name, b"{}")
        archive.writestr("notes.txt", b"additional report output")

    if compression == zipfile.ZIP_BZIP2:
        with pytest.raises(HTTPException) as error:
            _import_context(stream.getvalue(), tmp_path)
        assert error.value.status_code == 422
        assert not list(tmp_path.iterdir())
    else:
        _import_context(stream.getvalue(), tmp_path)
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == dict.fromkeys(records, b"{}")


def test_damaged_context_record_returns_422_before_import(tmp_path):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("dataset_context.json", b'{"dataset":"Mini"}')
        archive.writestr("feature_families.json", b"{}")
        archive.writestr("feature_relationships.json", b"{}")
    damaged = stream.getvalue().replace(b"Mini", b"Mino", 1)
    with pytest.raises(HTTPException) as error:
        _import_context(damaged, tmp_path)
    assert error.value.status_code == 422
    assert not list(tmp_path.iterdir())


def test_report_cache_follows_the_pinned_core_worker():
    # The worker version is part of every report cache key. Moving the core pin
    # without it would keep serving reports made by the previous worker.
    dockerfile = Path(__file__).resolve().parents[2] / "Dockerfile.vercel"
    pinned = next(
        line.split("=", 1)[1].strip()
        for line in dockerfile.read_text().splitlines()
        if line.startswith("ARG CORPORA_CORE_REF=")
    )
    assert WORKER_VERSION == pinned
