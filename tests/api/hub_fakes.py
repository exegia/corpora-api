"""In-memory stand-in for the parts of `HfApi` that a streamed corpus import uses."""

from __future__ import annotations

import hashlib
import threading
from types import SimpleNamespace
from typing import Any

from huggingface_hub import CommitOperationAdd, CommitOperationCopy

BASE = "a" * 40


class FakeHub:
    endpoint = "https://huggingface.co"

    def __init__(self, repo_id: str, *, private: bool = True) -> None:
        self.repo_id, self.private = repo_id, private
        self.commits: dict[str, dict[str, Any]] = {BASE: {"parent": None, "files": {}}}
        self.refs: dict[str, str] = {"main": BASE}
        self.lfs: dict[str, int] = {}
        self.uploaded: list[bytes] = []
        self.calls: list[tuple[str, Any]] = []
        self.lock = threading.Lock()
        self.fail_commit_on: str | None = None

    def _resolve(self, revision: str) -> str:
        return self.refs.get(revision, revision)

    def repo_info(self, repo_id, *, repo_type, revision, token):
        assert repo_type == "dataset" and token
        self.calls.append(("repo_info", revision))
        sha = self._resolve(revision)
        if sha not in self.commits:
            raise ValueError("Unknown revision")
        return SimpleNamespace(id=repo_id, private=self.private, sha=sha)

    def create_branch(self, repo_id, *, branch, revision, repo_type, exist_ok, token):
        assert repo_id == self.repo_id and exist_ok is False
        self.calls.append(("create_branch", branch))
        if branch in self.refs:
            raise ValueError("Branch exists")
        self.refs[branch] = self._resolve(revision)

    def preupload_lfs_files(self, repo_id, additions, *, token, repo_type, revision):
        self.calls.append(("preupload", revision))
        for op in additions:
            assert op._upload_mode == "lfs"
            oid, size = op.upload_info.sha256.hex(), op.upload_info.size
            if oid not in self.lfs:
                with op.as_file() as stream:
                    body = bytearray()
                    while chunk := stream.read(65536):
                        body.extend(chunk)
                self.uploaded.append(bytes(body))
                if len(body) == size and hashlib.sha256(body).hexdigest() == oid:
                    self.lfs[oid] = size
            op._is_uploaded = True

    def create_commit(
        self, repo_id, operations, *, commit_message, repo_type, revision, parent_commit, token
    ):
        self.calls.append(("create_commit", revision))
        if self.fail_commit_on == revision:
            raise TimeoutError("Lost commit response")
        with self.lock:
            if self.refs.get(revision) != parent_commit:
                raise ValueError("Parent changed")
            files = dict(self.commits[parent_commit]["files"])
            for op in operations:
                if isinstance(op, CommitOperationCopy):
                    files[op.path_in_repo] = self.commits[op.src_revision]["files"][
                        op.src_path_in_repo
                    ]
                elif isinstance(op, CommitOperationAdd) and op._upload_mode == "lfs":
                    oid = op.upload_info.sha256.hex()
                    if oid not in self.lfs:
                        raise ValueError("LFS object was never uploaded")
                    files[op.path_in_repo] = ("lfs", oid, op.upload_info.size)
                else:
                    files[op.path_in_repo] = ("blob", op.path_or_fileobj)
            sha = hashlib.sha1(f"{parent_commit}{sorted(files.items())}".encode()).hexdigest()
            self.commits[sha] = {"parent": parent_commit, "files": files}
            self.refs[revision] = sha
        return SimpleNamespace(oid=sha)

    def get_paths_info(self, repo_id, paths, *, revision, repo_type, token):
        files = self.commits[self._resolve(revision)]["files"]
        result = []
        for path in paths:
            entry = files.get(path)
            if entry is None:
                continue
            if entry[0] == "lfs":
                lfs = SimpleNamespace(sha256=entry[1], size=entry[2])
                result.append(SimpleNamespace(path=path, size=entry[2], lfs=lfs))
            else:
                result.append(SimpleNamespace(path=path, size=len(entry[1]), lfs=None))
        return result

    def list_repo_commits(self, repo_id, *, repo_type, revision, token):
        sha, chain = self._resolve(revision), []
        while sha is not None:
            chain.append(SimpleNamespace(commit_id=sha))
            sha = self.commits[sha]["parent"]
        return chain

    def files(self, ref: str) -> dict[str, Any]:
        return self.commits[self.refs[ref]]["files"]
