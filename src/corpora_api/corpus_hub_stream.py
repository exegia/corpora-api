"""Stream a stored `.corpus` upload from Supabase Storage to the corpus's Hub repo.

Decision (owner, 2026-12-16): the stored archive is published as one file. The
server never unpacks it and never runs a Text-Fabric or Context-Fabric load; full
validation runs on the user's machine and the corpus stays `unverified` until a
first full load is reported.

The bytes travel once, Storage to the Hub's LFS storage, through a seekable reader
backed by one streaming HTTP response at a time. Nothing is held in memory beyond one
1 MiB network chunk and the SDK's 64 KiB request chunks, and nothing is written to
`/tmp`:

- `huggingface_hub` would hash a file object in full before uploading it, and its
  Xet path accepts only paths and bytes. The declared size and SHA-256 were already
  checked when the upload completed, so `stored_lfs_addition` gives the SDK that
  `UploadInfo` and forces the LFS protocol. The SDK then makes one read pass while
  it PUTs the object (single part or multipart).
- The reader hashes what it hands out. After the LFS upload and before any commit,
  the streamed size and SHA-256 must equal the declared ones.
- After each commit the Hub's own LFS pointer (size and SHA-256) is read back for
  the committed path, and the commit's parent is checked.
"""

from __future__ import annotations

import hashlib
import io
import re
import time
from typing import Any

import httpx
from huggingface_hub import CommitOperationAdd, CommitOperationCopy, HfApi
from huggingface_hub.lfs import UploadInfo

from corpora_api.corpus_hub_publish import GIT_ATTRIBUTES, SOURCE_PATH
from corpora_api.corpus_hub_stage import CorpusStageError

READ_CHUNK = 1024 * 1024
MAX_STREAMED_BYTES = 200_000_000
_SHA1 = re.compile(r"[0-9a-f]{40}")


class StoredObjectReader(io.BufferedIOBase):
    """Seekable, read-only view of a Storage object through streaming range requests.

    Sequential reads share one HTTP response; a seek is lazy and reopens the response
    only when the next read starts elsewhere. It holds at most one network chunk and
    never reads ahead, so the SDK's multipart seeks from one part to the next keep the
    same response. Bytes read in order from offset 0 are hashed, so a retried part is
    not hashed twice and a gap leaves the digest incomplete.
    """

    def __init__(
        self,
        client: httpx.Client,
        url: str,
        size: int,
        *,
        deadline: float,
        chunk: int = READ_CHUNK,
    ) -> None:
        super().__init__()
        if type(size) is not int or not 0 < size <= MAX_STREAMED_BYTES:
            raise CorpusStageError("Invalid stored object size")
        self._client, self._url, self._size = client, url, size
        self._deadline, self._chunk = deadline, chunk
        self._position = 0
        self._response: httpx.Response | None = None
        self._chunks: Any = None
        self._stream_position = 0
        self._pending = b""
        self._digest = hashlib.sha256()
        self.hashed = 0
        self.requests = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._position, io.SEEK_END: self._size}[whence]
        if base + offset < 0:
            raise ValueError("Negative seek position")
        self._position = min(base + offset, self._size)
        return self._position

    def _drop(self) -> None:
        if self._response is not None:
            self._response.close()
        self._response, self._chunks, self._pending = None, None, b""

    def _open(self) -> None:
        self._drop()
        if time.monotonic() >= self._deadline:
            raise TimeoutError("Stored object read deadline expired")
        last = self._size - 1
        request = self._client.build_request(
            "GET",
            self._url,
            headers={"Range": f"bytes={self._position}-{last}", "Accept-Encoding": "identity"},
        )
        response = self._client.send(request, stream=True)
        self.requests += 1
        if (
            response.status_code != 206
            or response.headers.get("content-range")
            != f"bytes {self._position}-{last}/{self._size}"
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            response.close()
            raise CorpusStageError("Storage range read failed")
        self._response, self._chunks = response, response.iter_bytes(self._chunk)
        self._stream_position = self._position

    def _read_some(self, view: memoryview) -> int:
        wanted = min(len(view), self._size - self._position)
        if wanted <= 0:
            return 0
        if self._chunks is None or self._stream_position != self._position:
            self._open()
        if time.monotonic() >= self._deadline:
            raise TimeoutError("Stored object read deadline expired")
        if not self._pending:
            self._pending = next(self._chunks, b"")
            if not self._pending:
                raise CorpusStageError("Stored object ended early")
        count = min(wanted, len(self._pending))
        data, self._pending = self._pending[:count], self._pending[count:]
        view[:count] = data
        start, end = self._position, self._position + count
        if start <= self.hashed < end:
            self._digest.update(data[self.hashed - start :])
            self.hashed = end
        self._position = self._stream_position = end
        return count

    def readinto(self, buffer: Any) -> int:
        view, total = memoryview(buffer).cast("B"), 0
        while total < len(view) and (count := self._read_some(view[total:])):
            total += count
        return total

    def readinto1(self, buffer: Any) -> int:
        return self._read_some(memoryview(buffer).cast("B"))

    def read(self, size: int | None = -1) -> bytes:
        if size is None or size < 0:
            size = self._size - self._position
        buffer = bytearray(min(size, max(0, self._size - self._position)))
        return bytes(buffer[: self.readinto(buffer)])

    def read1(self, size: int = -1) -> bytes:
        buffer = bytearray(min(self._chunk if size < 0 else size, self._size - self._position))
        return bytes(buffer[: self.readinto1(buffer)]) if buffer else b""

    def hexdigest(self) -> str | None:
        """SHA-256 of the whole object, or None unless every byte was read in order."""
        return self._digest.hexdigest() if self.hashed == self._size else None

    def close(self) -> None:
        self._drop()
        super().close()


def storage_object_url(object_path: str) -> str:
    return f"/storage/v1/object/corpus-uploads/{object_path}"


def stored_lfs_addition(
    path_in_repo: str, stream: io.BufferedIOBase, size: int, sha256: str
) -> CommitOperationAdd:
    """An LFS addition with a known digest, so the SDK reads the stream only to upload it.

    `CommitOperationAdd` would hash a file object in full on construction. It is
    created empty and given the declared `UploadInfo`; `_upload_mode = "lfs"` skips the
    upload-mode probe, which would otherwise let a small archive go inline as base64.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise CorpusStageError("Invalid stored object digest")
    operation = CommitOperationAdd(path_in_repo=path_in_repo, path_or_fileobj=b"")
    operation.path_or_fileobj = stream
    operation.upload_info = UploadInfo(size=size, sample=b"", sha256=bytes.fromhex(sha256))
    operation._upload_mode = "lfs"
    return operation


def stream_stored_object(
    api: HfApi,
    storage: httpx.Client,
    *,
    token: str,
    repo_id: str,
    repo_type: str,
    branch: str,
    parent: str,
    path_in_repo: str,
    object_path: str,
    size: int,
    sha256: str,
    commit_message: str,
    deadline: float,
) -> str:
    """Upload the stored object as one LFS file and commit it on `branch` over `parent`.

    Returns the commit SHA. Raises before any commit if the streamed bytes differ from
    the declared size or SHA-256.
    """
    with StoredObjectReader(
        storage, storage_object_url(object_path), size, deadline=deadline
    ) as raw:
        operation = stored_lfs_addition(path_in_repo, raw, size, sha256)
        api.preupload_lfs_files(
            repo_id, [operation], token=token, repo_type=repo_type, revision=branch
        )
        # Nothing is read when the Hub already holds this LFS object.
        if raw.hashed and raw.hexdigest() != sha256:
            raise CorpusStageError("Streamed archive does not match its declared SHA-256")
        result = api.create_commit(
            repo_id,
            [operation],
            commit_message=commit_message,
            repo_type=repo_type,
            revision=branch,
            parent_commit=parent,
            token=token,
        )
    return _commit_sha(result.oid, parent)


def publish_staged_object(
    api: HfApi,
    *,
    token: str,
    repo_id: str,
    repo_type: str,
    branch: str,
    parent: str,
    stage_sha: str,
    stage_path: str,
) -> str:
    """Commit the staged LFS object as `SOURCE_PATH` without moving its bytes again."""
    result = api.create_commit(
        repo_id,
        [
            CommitOperationCopy(
                src_path_in_repo=stage_path, path_in_repo=SOURCE_PATH, src_revision=stage_sha
            ),
            CommitOperationAdd(path_in_repo=".gitattributes", path_or_fileobj=GIT_ATTRIBUTES),
        ],
        commit_message="Store Corpora content",
        repo_type=repo_type,
        revision=branch,
        parent_commit=parent,
        token=token,
    )
    return _commit_sha(result.oid, parent)


def _commit_sha(value: Any, parent: str) -> str:
    if not isinstance(value, str) or not _SHA1.fullmatch(value) or value == parent:
        raise ValueError("Invalid commit")
    return value


def verify_lfs_file(
    api: HfApi,
    *,
    token: str,
    repo_id: str,
    repo_type: str,
    revision: str,
    path: str,
    size: int,
    sha256: str,
) -> None:
    """Check the Hub's LFS pointer for `path` at `revision` against size and SHA-256."""
    entries = api.get_paths_info(
        repo_id, [path], revision=revision, repo_type=repo_type, token=token
    )
    if len(entries) != 1:
        raise ValueError("Published file is missing")
    entry = entries[0]
    lfs = getattr(entry, "lfs", None)
    if (
        getattr(entry, "path", None) != path
        or lfs is None
        or getattr(entry, "size", None) != size
        or lfs.size != size
        or lfs.sha256 != sha256
    ):
        raise ValueError("Published file does not match the upload")


def verify_parent(
    api: HfApi, *, token: str, repo_id: str, repo_type: str, sha: str, parent: str
) -> None:
    """Check that `sha` is a direct child of `parent`."""
    commits = api.list_repo_commits(repo_id, repo_type=repo_type, revision=sha, token=token)
    if len(commits) < 2 or commits[0].commit_id != sha or commits[1].commit_id != parent:
        raise ValueError("Published commit has an unexpected parent")


def check_private_ref(
    api: HfApi, *, token: str, repo_id: str, repo_type: str, ref: str, sha: str
) -> None:
    info = api.repo_info(repo_id, repo_type=repo_type, revision=ref, token=token)
    if info.id != repo_id or info.private is not True or info.sha != sha:
        raise ValueError("Private reference changed")


def verify_import_candidate(
    api: HfApi,
    *,
    token: str,
    repo_id: str,
    repo_type: str,
    operation: str,
    parent: str,
    stage_sha: str,
    stage_path: str,
    size: int,
    sha256: str,
) -> str:
    """Read back a published initial import and return its commit SHA.

    The staged LFS object and the published `SOURCE_PATH` must both carry the upload's
    size and SHA-256, the operation branch must be private, and its commit must sit
    directly on the repository baseline. Nothing is written.
    """
    repo = {"token": token, "repo_id": repo_id, "repo_type": repo_type}
    check_private_ref(api, **repo, ref="corpora-stage-" + operation, sha=stage_sha)
    verify_lfs_file(api, **repo, revision=stage_sha, path=stage_path, size=size, sha256=sha256)
    ref = "corpora-op-" + operation
    info = api.repo_info(repo_id, repo_type=repo_type, revision=ref, token=token)
    sha = info.sha
    if (
        info.id != repo_id
        or info.private is not True
        or not isinstance(sha, str)
        or not _SHA1.fullmatch(sha)
        or sha in (parent, stage_sha)
    ):
        raise ValueError("Import candidate is unavailable")
    verify_parent(api, **repo, sha=sha, parent=parent)
    verify_lfs_file(api, **repo, revision=sha, path=SOURCE_PATH, size=size, sha256=sha256)
    check_private_ref(api, **repo, ref=ref, sha=sha)
    return sha
