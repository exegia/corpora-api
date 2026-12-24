"""Streaming a stored upload to the Hub: the reader, the real SDK upload path, the worker."""

import hashlib
import io
import json
import time
from uuid import uuid4

import httpx
import pytest
from corpus_upload_fakes import FakeUploads
from hub_fakes import BASE, FakeHub
from huggingface_hub import HfApi, set_client_factory
from huggingface_hub.utils._http import default_client_factory

from corpora_api import corpus_hub_stream as stream
from corpora_api import corpus_import_worker as worker
from corpora_api.corpus_hub_publish import GIT_ATTRIBUTES, SOURCE_PATH
from corpora_api.corpus_hub_stage import CorpusStageError
from corpora_api.corpus_save_claim import ClaimedCorpusSave

DATA = bytes(range(256)) * 1200  # 307,200 bytes
DIGEST = hashlib.sha256(DATA).hexdigest()


def storage_with(data: bytes = DATA, owner: str | None = None):
    store = FakeUploads()
    row = store.add(owner or str(uuid4()), data, state="uploaded")
    client = httpx.Client(base_url="https://db.test", transport=httpx.MockTransport(store.handle))
    return store, row, client


def reader(client, row, **kwargs):
    return stream.StoredObjectReader(
        client,
        stream.storage_object_url(row["object_path"]),
        row["declared_bytes"],
        deadline=kwargs.pop("deadline", time.monotonic() + 30),
        **kwargs,
    )


def test_sequential_read_uses_one_ranged_stream_and_hashes_once():
    store, row, client = storage_with()
    with reader(client, row, chunk=4096) as raw:
        assert raw.read() == DATA
        assert raw.requests == 1 and raw.hexdigest() == DIGEST
        # A retry re-reads from the start: a new range request, but no double hashing.
        raw.seek(0)
        assert raw.read(1000) == DATA[:1000]
        assert raw.requests == 2 and raw.hexdigest() == DIGEST
    assert store.ranges == [(0, len(DATA) - 1), (0, len(DATA) - 1)]


def test_lazy_seeks_do_not_reopen_and_a_gap_leaves_the_digest_unknown():
    _store, row, client = storage_with()
    raw = reader(client, row)
    raw.seek(0, io.SEEK_END)
    raw.seek(0)
    assert raw.requests == 0
    raw.seek(100)
    assert raw.read() == DATA[100:]
    assert raw.hashed == 0 and raw.hexdigest() is None


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=DATA),
        httpx.Response(206, headers={"content-range": "bytes 0-9/10"}, content=DATA[:10]),
        httpx.Response(
            206,
            headers={"content-range": f"bytes 0-{len(DATA) - 1}/{len(DATA)}"},
            content=DATA[:10],
        ),
    ],
)
def test_unexpected_storage_responses_are_refused(response):
    client = httpx.Client(
        base_url="https://db.test", transport=httpx.MockTransport(lambda _request: response)
    )
    raw = stream.StoredObjectReader(
        client, "/storage/v1/object/x", len(DATA), deadline=time.monotonic() + 30
    )
    with pytest.raises(CorpusStageError):
        raw.read()


def test_reads_stop_at_the_deadline():
    _store, row, client = storage_with()
    with pytest.raises(TimeoutError):
        reader(client, row, deadline=time.monotonic() - 1).read(10)


class MockHub:
    """The Hub's LFS batch, S3 PUT and commit endpoints, for the real `huggingface_hub`."""

    def __init__(self, *, mode: str):
        self.mode, self.puts, self.commits, self.batches = mode, [], [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith(".git/info/lfs/objects/batch"):
            body = json.loads(request.read())
            self.batches.append(body)
            obj = body["objects"][0]
            if self.mode == "present":
                return httpx.Response(200, json={"objects": [obj]})
            if self.mode == "multipart":
                chunk = 100_000
                parts = -(-obj["size"] // chunk)
                header = {"chunk_size": str(chunk)}
                header |= {f"{i:05d}": f"https://s3.test/part/{i}" for i in range(1, parts + 1)}
                upload = {"href": "https://huggingface.co/lfs/complete", "header": header}
            else:
                upload = {"href": "https://s3.test/object"}
            return httpx.Response(200, json={"objects": [{**obj, "actions": {"upload": upload}}]})
        if url.startswith("https://s3.test/"):
            self.puts.append(request.read())
            return httpx.Response(200, headers={"etag": f'"{len(self.puts)}"'})
        if url == "https://huggingface.co/lfs/complete":
            return httpx.Response(200, json={})
        if "/commit/" in url:
            lines = [json.loads(line) for line in request.read().splitlines()]
            self.commits.append((url, lines))
            return httpx.Response(
                200,
                json={
                    "commitOid": "d" * 40,
                    "commitUrl": "https://huggingface.co/datasets/fixture/corpus-x/commit/"
                    + "d" * 40,
                    "pullRequestUrl": None,
                },
            )
        return httpx.Response(404)


@pytest.fixture
def mock_hub():
    hubs = []

    def install(mode: str) -> MockHub:
        hub = MockHub(mode=mode)
        hubs.append(hub)
        set_client_factory(lambda: httpx.Client(transport=httpx.MockTransport(hub)))
        return hub

    yield install
    set_client_factory(default_client_factory)


def stream_with_sdk(client, row, sha256=DIGEST):
    return stream.stream_stored_object(
        HfApi(endpoint="https://huggingface.co", token="fixture-placeholder"),
        client,
        token="fixture-placeholder",
        repo_id="fixture/corpus-x",
        repo_type="dataset",
        branch="corpora-stage-x",
        parent=BASE,
        path_in_repo=".corpora-staging/x/y.corpus",
        object_path=row["object_path"],
        size=row["declared_bytes"],
        sha256=sha256,
        commit_message="Stage",
        deadline=time.monotonic() + 30,
    )


@pytest.mark.parametrize("mode", ["single", "multipart"])
def test_real_sdk_uploads_the_stored_object_in_one_read_pass(mock_hub, mode):
    hub = mock_hub(mode)
    store, row, client = storage_with()
    assert stream_with_sdk(client, row) == "d" * 40
    # The object was read from Storage once, as one ranged stream, and never hashed up front.
    reads = [r for r in store.requests if r.startswith("GET /storage/v1/object/")]
    assert len(reads) == 1 and store.ranges == [(0, len(DATA) - 1)]
    assert b"".join(hub.puts) == DATA
    assert len(hub.puts) == (4 if mode == "multipart" else 1)
    assert hub.batches[0]["objects"] == [{"oid": DIGEST, "size": len(DATA)}]
    url, lines = hub.commits[0]
    assert url.endswith("/api/datasets/fixture/corpus-x/commit/corpora-stage-x")
    assert lines[0]["value"]["parentCommit"] == BASE
    assert lines[1] == {
        "key": "lfsFile",
        "value": {
            "path": ".corpora-staging/x/y.corpus",
            "algo": "sha256",
            "oid": DIGEST,
            "size": len(DATA),
        },
    }


def test_real_sdk_skips_storage_when_the_hub_already_has_the_object(mock_hub):
    hub = mock_hub("present")
    store, row, client = storage_with()
    stream_with_sdk(client, row)
    assert store.ranges == [] and hub.puts == [] and len(hub.commits) == 1


def test_bytes_that_differ_from_the_declared_digest_are_never_committed(mock_hub):
    hub = mock_hub("single")
    _store, row, client = storage_with()
    with pytest.raises(CorpusStageError, match="SHA-256"):
        stream_with_sdk(client, row, sha256="0" * 64)
    assert hub.commits == []


@pytest.fixture
def imported(monkeypatch):
    for key, value in {
        "SUPABASE_URL": "https://db.test",
        "SUPABASE_SERVICE_ROLE_KEY": "fixture-placeholder",
        "HF_CORPUS_ORGANIZATION": "fixture",
        "HF_CORPUS_PROVISION_TOKEN": "fixture-placeholder",
    }.items():
        monkeypatch.setenv(key, value)
    corpus, operation, actor = uuid4(), uuid4(), uuid4()
    claim = ClaimedCorpusSave(
        operation,
        uuid4(),
        corpus,
        actor,
        uuid4(),
        0,
        None,
        BASE,
        DIGEST,
        "corpus",
        f"fixture/corpus-{corpus}",
        "dataset",
        1,
        "corpora-op-" + str(operation),
    )
    store, row, _client = storage_with(owner=str(actor))
    hub = FakeHub(claim.repo_id)
    rpcs = []

    def rpc(_self, name, params):
        rpcs.append((name, params))
        return True

    monkeypatch.setattr(worker, "HfApi", lambda **_kwargs: hub)
    monkeypatch.setattr(
        worker,
        "storage_client",
        lambda: httpx.Client(
            base_url="https://db.test", transport=httpx.MockTransport(store.handle)
        ),
    )
    monkeypatch.setattr(worker.CreationRPC, "call", rpc)
    upload = {
        "upload_id": row["id"],
        "object_path": row["object_path"],
        "size": len(DATA),
        "sha256": DIGEST,
    }

    class Imported:
        pass

    fixture = Imported()
    fixture.__dict__.update(claim=claim, store=store, hub=hub, rpcs=rpcs, upload=upload)
    fixture.run = lambda: worker.execute_stream_import(claim, upload, time.monotonic() + 30)
    fixture.stage_ref = "corpora-stage-" + str(operation)
    fixture.op_ref = "corpora-op-" + str(operation)
    fixture.stage_path = f".corpora-staging/{operation}/{claim.claim_id}.corpus"
    return fixture


def test_stream_import_publishes_one_file_and_completes_after_read_back(imported):
    imported.run()
    hub = imported.hub
    assert hub.uploaded == [DATA]
    assert imported.store.ranges == [(0, len(DATA) - 1)]
    assert hub.files(imported.stage_ref) == {imported.stage_path: ("lfs", DIGEST, len(DATA))}
    assert hub.files(imported.op_ref) == {
        SOURCE_PATH: ("lfs", DIGEST, len(DATA)),
        ".gitattributes": ("blob", GIT_ATTRIBUTES),
    }
    assert hub.commits[hub.refs[imported.op_ref]]["parent"] == BASE
    names = [name for name, _ in imported.rpcs]
    assert names == ["corpora_stage_import", "corpora_complete_import"]
    stage, complete = (params for _, params in imported.rpcs)
    assert stage["p_stage_sha"] == hub.refs[imported.stage_ref]
    assert complete["p_sha"] == hub.refs[imported.op_ref]
    assert complete["p_publication"] == stage["p_publication"]


def test_tampered_storage_object_stops_before_any_commit(imported):
    imported.store.objects[imported.upload["object_path"]] = b"x" * len(DATA)
    with pytest.raises(CorpusStageError):
        imported.run()
    assert not any(call[0] == "create_commit" for call in imported.hub.calls)
    assert imported.rpcs == []


@pytest.mark.parametrize("outcome", [False, "lost-ack"])
def test_unconfirmed_stage_never_starts_publication(imported, monkeypatch, outcome):
    def rpc(_self, name, params):
        imported.rpcs.append((name, params))
        if outcome == "lost-ack":
            raise TimeoutError("Lost acknowledgement")
        return False

    monkeypatch.setattr(worker.CreationRPC, "call", rpc)
    with pytest.raises((ValueError, TimeoutError)):
        imported.run()
    assert [name for name, _ in imported.rpcs] == ["corpora_stage_import"]
    assert imported.op_ref not in imported.hub.refs


@pytest.mark.parametrize("committed", [True, False])
def test_lost_completion_ack_only_observes_exact_result(imported, monkeypatch, committed):
    def rpc(_self, name, params):
        imported.rpcs.append((name, params))
        if name == "corpora_complete_import":
            raise TimeoutError("Lost acknowledgement")
        if name == "corpora_find_import_result":
            assert params == imported.rpcs[-2][1]
            return committed
        return True

    monkeypatch.setattr(worker.CreationRPC, "call", rpc)
    if committed:
        imported.run()
    else:
        with pytest.raises(TimeoutError):
            imported.run()
    assert [name for name, _ in imported.rpcs] == [
        "corpora_stage_import",
        "corpora_complete_import",
        "corpora_find_import_result",
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"expected_sequence": 1, "expected_parent_sha": "d" * 40},
        {"input_sha256": "0" * 64},
        {"repo_id": "elsewhere/corpus-x"},
        {"upload": {"object_path": "someone-else/x.corpus"}},
        {"upload": {"size": 200_000_001}},
    ],
)
def test_invalid_claims_or_uploads_never_reach_the_hub(imported, change):
    from dataclasses import replace

    upload = {**imported.upload, **change.pop("upload", {})}
    claim = replace(imported.claim, **change)
    with pytest.raises(ValueError):
        worker.execute_stream_import(claim, upload, time.monotonic() + 30)
    assert imported.hub.calls == [] and imported.store.requests == []


def test_public_repository_is_refused_before_any_branch(imported):
    imported.hub.private = False
    with pytest.raises(ValueError):
        imported.run()
    assert not any(call[0] == "create_branch" for call in imported.hub.calls)


def test_stream_worker_sends_only_the_upload_reference(monkeypatch, imported):
    sent = []
    monkeypatch.setattr(worker, "_run_dispatched", lambda payload, *_: sent.append(payload))
    monkeypatch.setattr(
        worker.CorpusMetadataStore,
        "_config",
        staticmethod(lambda: ("https://db.test/rest/v1/x", {"apikey": "fixture-placeholder"})),
    )
    row = {
        "id": imported.upload["upload_id"],
        "object_path": imported.upload["object_path"],
        "declared_bytes": len(DATA),
        "declared_sha256": DIGEST,
    }
    with worker.ImportSlot() as slot:
        worker.run_stream_import_worker(imported.claim, row, slot=slot)
    request = json.loads(sent[0])
    assert request["mode"] == "stream_import"
    assert request["upload"] == imported.upload
    assert len(sent[0]) < 4096


def test_stream_upload_publishes_on_the_claimed_parent(imported, monkeypatch):
    from dataclasses import replace

    claim = replace(imported.claim, expected_sequence=2, expected_parent_sha=BASE)
    imported.hub.refs["previous"] = BASE

    def rpc(self, name, params):
        imported.rpcs.append((name, params))
        if name == "corpora_version_save_base":
            return {"sequence": 2, "commit_sha": BASE, "retained_ref": "previous"}
        return True

    monkeypatch.setattr(worker.CreationRPC, "call", rpc)
    worker.execute_stream_import(claim, imported.upload, time.monotonic() + 30)
    assert [name for name, _ in imported.rpcs] == [
        "corpora_version_save_base",
        "corpora_stage_version_save",
        "corpora_complete_version_save",
    ]
    assert imported.hub.commits[imported.hub.refs[imported.op_ref]]["parent"] == BASE
