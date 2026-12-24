"""Worker subprocess isolation, bounds, and stream-import dispatch tests."""

import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from corpora_api import corpus_import_worker as worker
from corpora_api.corpus_save_claim import ClaimedCorpusSave


@pytest.fixture
def claim(monkeypatch):
    for key, value in {
        "SUPABASE_URL": "https://db.example.test",
        "SUPABASE_SERVICE_ROLE_KEY": "test-registry-placeholder",
        "HF_CORPUS_ORGANIZATION": "fixture",
        "HF_CORPUS_PROVISION_TOKEN": "test-hub-placeholder",
    }.items():
        monkeypatch.setenv(key, value)
    corpus, operation = uuid4(), uuid4()
    return ClaimedCorpusSave(
        operation,
        uuid4(),
        corpus,
        uuid4(),
        uuid4(),
        0,
        None,
        "a" * 40,
        "b" * 64,
        "corpus",
        f"fixture/corpus-{corpus}",
        "dataset",
        1,
        "corpora-op-" + str(operation),
    )


def launch(monkeypatch, program):
    popen = subprocess.Popen
    processes = []

    def start(argv, **kwargs):
        assert "placeholder" not in repr(argv)
        assert "placeholder" not in repr(kwargs["env"])
        process = popen([sys.executable, "-c", program], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(worker.subprocess, "Popen", start)
    return processes


def test_worker_transfers_secrets_only_via_stdin_and_releases_capacity(claim, monkeypatch):
    processes = launch(
        monkeypatch,
        (
            "import json,sys; r=json.load(sys.stdin); "
            "assert r['mode']=='stream_import'; "
            "assert r['config']['HF_CORPUS_PROVISION_TOKEN']=='test-hub-placeholder'; "
            "assert r['claim']['expected_sequence']==0; "
            "print(json.dumps({'completed':True}))"
        ),
    )
    upload = {
        "id": str(uuid4()),
        "object_path": f"{claim.actor_id}/{uuid4()}.corpus",
        "declared_bytes": 1024,
        "declared_sha256": "b" * 64,
    }
    with worker.ImportSlot() as slot:
        worker.run_stream_import_worker(claim, upload, slot=slot)
    assert len(processes) == 1 and processes[0].poll() == 0 and slot.released


def test_retired_inline_version_save_worker_is_removed():
    assert not hasattr(worker, "run_version_save_worker")
    assert not hasattr(worker, "execute_version_save")


@pytest.mark.parametrize(
    "program",
    [
        "import time; time.sleep(30)",
        "import sys; sys.stdin.read(); sys.stdout.write('x'*100000)",
        "import sys; sys.stdin.read(); sys.stdout.buffer.write(b'\\xff')",
        "import sys; sys.stdin.read(); sys.exit(1)",
    ],
)
def test_failed_worker_is_never_restarted_and_is_reaped(monkeypatch, program):
    processes = launch(monkeypatch, program)
    with pytest.raises((ValueError, TimeoutError)):
        worker._exchange(b"{}", time.monotonic() + 0.2)
    assert len(processes) == 1 and processes[0].poll() is not None


def test_capacity_is_retained_until_timed_out_worker_finishes(claim, monkeypatch):
    release, finished = threading.Event(), threading.Event()
    monkeypatch.setattr(worker, "_SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(worker, "MAX_STREAM_IMPORT_SECONDS", 0.03)

    def blocked(*_):
        assert release.wait(5)
        return {"completed": True}

    monkeypatch.setattr(worker, "_exchange", blocked)
    slot = worker.ImportSlot()
    original_release = slot.release

    def released():
        original_release()
        finished.set()

    monkeypatch.setattr(slot, "release", released)
    upload = {
        "id": str(uuid4()),
        "object_path": f"{claim.actor_id}/{uuid4()}.corpus",
        "declared_bytes": 1024,
        "declared_sha256": "b" * 64,
    }
    try:
        with slot, pytest.raises(TimeoutError):
            worker.run_stream_import_worker(claim, upload, slot=slot)
        assert not slot.released
        with pytest.raises(worker.HTTPException):
            with worker.ImportSlot():
                pytest.fail("Capacity released before worker stopped")
    finally:
        release.set()
        assert finished.wait(5)
    with worker.ImportSlot():
        pass


def test_hub_control_response_per_request_and_aggregate_bounds():
    owner = SimpleNamespace(received=0, deadline=time.monotonic() + 10)
    for _ in range(4):
        assert (
            sum(map(len, worker._BoundedHubStream(httpx.ByteStream(b"x" * 2_000_000), owner)))
            == 2_000_000
        )
    with pytest.raises(ValueError, match="bounds"):
        list(worker._BoundedHubStream(httpx.ByteStream(b"x"), owner))
    owner.received = 0
    with pytest.raises(ValueError, match="bounds"):
        list(worker._BoundedHubStream(httpx.ByteStream(b"x" * 2_000_001), owner))
    owner.received, owner.deadline = 0, time.monotonic() - 1
    with pytest.raises(ValueError, match="bounds"):
        list(worker._BoundedHubStream(httpx.ByteStream(b"x"), owner))
