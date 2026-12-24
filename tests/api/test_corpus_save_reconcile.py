import io
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest
from hub_fakes import BASE, FakeHub
from pydantic import ValidationError
from test_corpus_hub_publish import candidate, prepared

from corpora_api import corpus_hub_stream as stream
from corpora_api import corpus_save_reconcile as reconcile
from corpora_api.corpus_git_tree import CorpusGitTreeError
from corpora_api.corpus_hub_publish import publication_files


@pytest.fixture
def verified(monkeypatch):
    corpus, operation, claim, publication = (uuid4() for _ in range(4))
    monkeypatch.setenv("HF_CORPUS_ORGANIZATION", "fixture")
    monkeypatch.setenv("HF_CORPUS_PROVISION_TOKEN", "fixture-placeholder")
    target = reconcile.SaveReconciliationTarget.model_validate(
        {
            "status": "ready",
            "corpus_id": str(corpus),
            "operation_id": str(operation),
            "claim_id": str(claim),
            "publication_claim": str(publication),
            "repo_id": f"fixture/corpus-{corpus}",
            "repo_type": "dataset",
            "expected_sequence": 1,
            "expected_parent_sha": "a" * 40,
            "input_sha256": "b" * 64,
            "archive_size": 7,
            "stage_sha": "c" * 40,
            "stage_path": f".corpora-staging/{operation}/{claim}.corpus",
        }
    )
    source = prepared()
    objects, sha = candidate(publication_files(source))
    calls = []

    class API:
        endpoint = "https://huggingface.co"

        def repo_info(self, _repo, *, revision, **_kwargs):
            calls.append(("ref", revision))
            return SimpleNamespace(
                id=target.repo_id,
                private=True,
                sha=target.stage_sha if revision.startswith("corpora-stage-") else sha,
            )

    class Reader:
        def __init__(self, *_):
            pass

        def _read_verified_bytes(self, _repo, _kind, rev, path, size, digest):
            calls.append(("read", rev, path, size, digest))
            assert (rev, path, size, digest) == (target.stage_sha, target.stage_path, 7, "b" * 64)
            return b"archive"

    monkeypatch.setattr(reconcile, "HfApi", lambda **_kwargs: API())
    monkeypatch.setattr(reconcile, "CorpusHubStager", Reader)
    monkeypatch.setattr(reconcile, "prepare_corpus_archive", lambda *_a, **_kw: source)
    monkeypatch.setattr(reconcile, "download_commit_pack", lambda *_a, **_kw: None)
    monkeypatch.setattr(reconcile, "decode_git_pack", lambda *_: objects)
    monkeypatch.setattr(
        reconcile.CreationRPC,
        "call",
        lambda _self, name, params: calls.append((name, params)) or True,
    )
    return SimpleNamespace(target=target, source=source, objects=objects, sha=sha, calls=calls)


def test_verified_candidate_can_finalize_without_new_hub_writes(verified):
    reconcile.execute_save_reconciliation(verified.target, 10)
    name, params = verified.calls[-1]
    assert name == "corpora_finish_save_reconciliation"
    assert params == {
        "p_operation": str(verified.target.operation_id),
        "p_claim": str(verified.target.claim_id),
        "p_publication": str(verified.target.publication_claim),
        "p_sha": verified.sha,
    }


def test_wrong_git_parent_never_finalizes(verified, monkeypatch):
    objects, wrong_sha = candidate(publication_files(verified.source), parent="f" * 40)

    class WrongParentAPI:
        endpoint = "https://huggingface.co"

        def repo_info(self, _repo, *, revision, **_kwargs):
            return SimpleNamespace(
                id=verified.target.repo_id,
                private=True,
                sha=verified.target.stage_sha
                if revision.startswith("corpora-stage-")
                else wrong_sha,
            )

    monkeypatch.setattr(reconcile, "HfApi", lambda **_kwargs: WrongParentAPI())
    monkeypatch.setattr(reconcile, "decode_git_pack", lambda *_: objects)
    with pytest.raises(CorpusGitTreeError, match="parent"):
        reconcile.execute_save_reconciliation(verified.target, 10)
    assert not any(item[0] == "corpora_finish_save_reconciliation" for item in verified.calls)


def test_reconciliation_target_rejects_forged_staging_path(verified):
    value = verified.target.model_dump(mode="json")
    with pytest.raises(ValidationError):
        reconcile.SaveReconciliationTarget.model_validate({**value, "stage_path": "other"})


@pytest.mark.parametrize("committed", [True, False])
def test_lost_finalization_ack_only_observes_same_candidate(verified, monkeypatch, committed):
    calls = []

    def rpc(_self, name, params):
        calls.append((name, params))
        if name == "corpora_finish_save_reconciliation":
            raise TimeoutError("Lost acknowledgement")
        assert name == "corpora_find_version_save_result" and params == calls[0][1]
        return committed

    monkeypatch.setattr(reconcile.CreationRPC, "call", rpc)
    if committed:
        reconcile.execute_save_reconciliation(verified.target, 10)
    else:
        with pytest.raises(TimeoutError):
            reconcile.execute_save_reconciliation(verified.target, 10)
    assert [name for name, _params in calls] == [
        "corpora_finish_save_reconciliation",
        "corpora_find_version_save_result",
    ]


def test_save_target_keeps_the_inline_size_limit(verified):
    value = verified.target.model_dump(mode="json")
    with pytest.raises(ValidationError):
        reconcile.SaveReconciliationTarget.model_validate({**value, "archive_size": 3_000_001})
    with pytest.raises(ValidationError):
        reconcile.SaveReconciliationTarget.model_validate(
            {**value, "mode": "save", "expected_sequence": 0}
        )


SIZE, DIGEST = 150_000_000, "b" * 64


@pytest.fixture
def streamed(monkeypatch):
    """A Hub where an import was staged as one LFS file; the operation branch is at base."""
    corpus, operation, claim, publication = (uuid4() for _ in range(4))
    monkeypatch.setenv("HF_CORPUS_ORGANIZATION", "fixture")
    monkeypatch.setenv("HF_CORPUS_PROVISION_TOKEN", "fixture-placeholder")
    repo = f"fixture/corpus-{corpus}"
    hub = FakeHub(repo)
    stage_path = f".corpora-staging/{operation}/{claim}.corpus"
    hub.create_branch(
        repo,
        branch="corpora-stage-" + str(operation),
        revision=BASE,
        repo_type="dataset",
        exist_ok=False,
        token="t",
    )
    hub.lfs[DIGEST] = SIZE
    staged = hub.create_commit(
        repo,
        [stream.stored_lfs_addition(stage_path, io.BytesIO(), SIZE, DIGEST)],
        commit_message="Stage",
        repo_type="dataset",
        revision="corpora-stage-" + str(operation),
        parent_commit=BASE,
        token="t",
    )
    hub.create_branch(
        repo,
        branch="corpora-op-" + str(operation),
        revision=BASE,
        repo_type="dataset",
        exist_ok=False,
        token="t",
    )
    target = reconcile.SaveReconciliationTarget.model_validate(
        {
            "status": "ready",
            "mode": "import",
            "corpus_id": str(corpus),
            "operation_id": str(operation),
            "claim_id": str(claim),
            "publication_claim": str(publication),
            "repo_id": repo,
            "repo_type": "dataset",
            "expected_sequence": 0,
            "expected_parent_sha": BASE,
            "input_sha256": DIGEST,
            "archive_size": SIZE,
            "stage_sha": staged.oid,
            "stage_path": stage_path,
        }
    )
    calls = []
    monkeypatch.setattr(reconcile, "HfApi", lambda **_kwargs: hub)
    monkeypatch.setattr(
        reconcile.CreationRPC,
        "call",
        lambda _self, name, params: calls.append((name, params)) or True,
    )
    op_ref = "corpora-op-" + str(operation)

    def publish():
        stream.publish_staged_object(
            hub,
            token="t",
            repo_id=repo,
            repo_type="dataset",
            branch=op_ref,
            parent=BASE,
            stage_sha=staged.oid,
            stage_path=stage_path,
        )
        hub.calls.clear()

    hub.calls.clear()
    return SimpleNamespace(hub=hub, target=target, calls=calls, op_ref=op_ref, publish=publish)


def test_streamed_import_reconciles_from_pointers_without_writes(streamed):
    streamed.publish()
    reconcile.execute_save_reconciliation(streamed.target, 10)
    assert not any(call[0] in ("create_commit", "create_branch") for call in streamed.hub.calls)
    name, params = streamed.calls[-1]
    assert name == "corpora_complete_import"
    assert params["p_sha"] == streamed.hub.refs[streamed.op_ref]
    assert params["p_publication"] == str(streamed.target.publication_claim)


def test_streamed_import_lost_ack_checks_only_the_matching_result(streamed, monkeypatch):
    streamed.publish()
    calls = []

    def rpc(_self, name, params):
        calls.append((name, params))
        if name == "corpora_complete_import":
            raise TimeoutError("Lost acknowledgement")
        assert name == "corpora_find_import_result" and params == calls[0][1]
        return True

    monkeypatch.setattr(reconcile.CreationRPC, "call", rpc)
    reconcile.execute_save_reconciliation(streamed.target, 10)
    assert [name for name, _ in calls] == ["corpora_complete_import", "corpora_find_import_result"]


@pytest.mark.parametrize("tamper", ["oid", "size", "parent", "public", "unpublished"])
def test_streamed_import_with_wrong_evidence_never_completes(streamed, tamper):
    hub = streamed.hub
    if tamper != "unpublished":
        streamed.publish()
    sha = hub.refs[streamed.op_ref]
    files = hub.commits[sha]["files"]
    if tamper == "oid":
        files[stream.SOURCE_PATH] = ("lfs", "f" * 64, SIZE)
    elif tamper == "size":
        files[stream.SOURCE_PATH] = ("lfs", DIGEST, SIZE - 1)
    elif tamper == "parent":
        hub.commits[sha]["parent"] = "f" * 40
        hub.commits["f" * 40] = {"parent": None, "files": {}}
    elif tamper == "public":
        hub.private = False
    with pytest.raises(ValueError):
        reconcile.execute_save_reconciliation(streamed.target, 10)
    assert streamed.calls == []


def test_resume_copies_the_staged_object_then_completes(streamed):
    reconcile.resume_initial_import(streamed.target, 10)
    files = streamed.hub.files(streamed.op_ref)
    assert files[stream.SOURCE_PATH] == ("lfs", DIGEST, SIZE)
    assert streamed.hub.uploaded == []  # no bytes moved
    assert streamed.calls[-1][0] == "corpora_complete_import"


def test_resume_fences_concurrent_retries(streamed):
    barrier, local = threading.Barrier(2), threading.local()
    reads = streamed.hub.repo_info
    commits = []

    def repo_info(repo_id, *, revision, **kwargs):
        info = reads(repo_id, revision=revision, **kwargs)
        if revision == streamed.op_ref:
            local.op_reads = getattr(local, "op_reads", 0) + 1
            if local.op_reads == 1:  # both retries see the branch at its parent
                barrier.wait(timeout=5)
        return info

    create = streamed.hub.create_commit

    def create_commit(*args, **kwargs):
        commits.append(kwargs["revision"])
        return create(*args, **kwargs)

    streamed.hub.repo_info, streamed.hub.create_commit = repo_info, create_commit
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(
            pool.map(lambda _: reconcile.resume_initial_import(streamed.target, 10), range(2))
        ) == [None, None]
    published = [
        sha
        for sha, c in streamed.hub.commits.items()
        if c["parent"] == BASE and stream.SOURCE_PATH in c["files"]
    ]
    assert len(commits) == 2 and len(published) == 1
    completions = [entry for entry in streamed.calls if entry[0] == "corpora_complete_import"]
    assert len(completions) == 2 and {c[1]["p_sha"] for c in completions} == set(published)


def test_resume_does_not_write_to_an_already_changed_branch(streamed):
    streamed.publish()
    reconcile.resume_initial_import(streamed.target, 10)
    assert not any(call[0] == "create_commit" for call in streamed.hub.calls)
    assert streamed.calls[-1][0] == "corpora_complete_import"


def test_resume_never_writes_when_staging_evidence_changes(streamed):
    stage_ref = "corpora-stage-" + str(streamed.target.operation_id)
    streamed.hub.commits["f" * 40] = {"parent": BASE, "files": {}}
    streamed.hub.refs[stage_ref] = "f" * 40
    with pytest.raises(ValueError):
        reconcile.resume_initial_import(streamed.target, 10)
    assert not any(call[0] == "create_commit" for call in streamed.hub.calls)
    assert streamed.calls == []


def test_uploaded_version_recovery_uses_only_lfs_evidence(streamed):
    streamed.publish()
    target = reconcile.SaveReconciliationTarget.model_validate(
        {**streamed.target.model_dump(), "mode": "upload", "expected_sequence": 1}
    )
    reconcile.execute_save_reconciliation(target, 10)
    assert not any(c[0] in ("create_commit", "create_branch") for c in streamed.hub.calls)
    assert streamed.calls[-1][0] == "corpora_finish_save_reconciliation"
