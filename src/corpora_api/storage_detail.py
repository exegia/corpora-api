"""Owner-scoped reads of metadata and graph views from stored corpus archives.

Metadata views (`manifest` and `versions`) read only `manifest.yml` and `history.yml`
through bounded HTTP range requests, matching Core's `preflight_archive` pattern, so
large archives are never downloaded whole just to inspect their metadata.
"""

from __future__ import annotations

import io
import zipfile
import zlib
from typing import Any, Protocol

import httpx
import yaml
from fastapi import HTTPException

from corpora_api.corpus_process import CorpusProcessError, run_corpus
from corpora_api.storage import StorageError, archive_name

MAX_STORED_ARCHIVE_BYTES = 3_000_000
MAX_METADATA_READ_BUDGET = 2 * 1024 * 1024
MAX_METADATA_ENTRY_BYTES = 1 * 1024 * 1024
METADATA_RANGE_CHUNK = 64 * 1024


class _MetadataTooLarge(Exception):
    """Metadata or ranged-read budget exceeded."""


class StoredArchiveStorage(Protocol):
    def open_download(self, user_id: str, filename: str) -> tuple[httpx.Response, str]: ...


class RangedArchiveStorage(StoredArchiveStorage, Protocol):
    def info(self, user_id: str, filename: str) -> Any: ...

    def read_range(
        self,
        user_id: str,
        filename: str,
        start: int,
        end: int,
        expected_size: int | None = None,
    ) -> bytes: ...


class RangedStorageReader(io.RawIOBase):
    """Seekable, read-only view of a stored archive via bounded HTTP range reads."""

    def __init__(
        self,
        storage: RangedArchiveStorage,
        user_id: str,
        filename: str,
        size: int,
        budget: int = MAX_METADATA_READ_BUDGET,
    ) -> None:
        super().__init__()
        self._storage = storage
        self._user_id = user_id
        self._filename = filename
        self._size = size
        self._budget = budget
        self._position = 0
        self.bytes_read = 0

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
        self._position = base + offset
        return self._position

    def readinto(self, buffer: Any) -> int:
        view = memoryview(buffer).cast("B")
        count = min(len(view), self._size - self._position)
        if count <= 0:
            return 0
        if self.bytes_read + count > self._budget:
            raise _MetadataTooLarge("Metadata read budget exceeded")
        end = self._position + count - 1
        chunk = self._storage.read_range(
            self._user_id,
            self._filename,
            self._position,
            end,
            expected_size=self._size,
        )
        if len(chunk) != count:
            raise StorageError("Corpus storage returned an invalid byte range")
        view[:count] = chunk
        self._position += count
        self.bytes_read += count
        return count


def _find_root_member(infos: list[zipfile.ZipInfo], target: str) -> zipfile.ZipInfo | None:
    matches = [entry for entry in infos if entry.filename == target]
    if not matches:
        return None
    if len(matches) > 1:
        raise HTTPException(status_code=422, detail="Corpus detail is unavailable")
    entry = matches[0]
    mode = (entry.external_attr >> 16) & 0o170000
    if entry.is_dir() or mode == 0o120000 or entry.flag_bits & 1:
        raise HTTPException(status_code=422, detail="Corpus detail is unavailable")
    if entry.file_size > MAX_METADATA_ENTRY_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Corpus metadata exceeds {MAX_METADATA_ENTRY_BYTES} bytes",
        )
    return entry


def _read_yaml_member(archive: zipfile.ZipFile, entry: zipfile.ZipInfo) -> Any:
    try:
        with archive.open(entry) as stream:
            raw = stream.read(MAX_METADATA_ENTRY_BYTES + 1)
    except _MetadataTooLarge as error:
        raise HTTPException(status_code=413, detail="Corpus metadata exceeds size limit") from error
    except (RuntimeError, zipfile.BadZipFile, zlib.error, OSError, EOFError) as error:
        raise HTTPException(status_code=422, detail="Corpus detail is unavailable") from error
    if len(raw) > MAX_METADATA_ENTRY_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Corpus metadata exceeds {MAX_METADATA_ENTRY_BYTES} bytes",
        )
    try:
        text = raw.decode("utf-8-sig")
        return yaml.safe_load(text)
    except (UnicodeDecodeError, yaml.YAMLError, ValueError, RecursionError) as error:
        raise HTTPException(status_code=422, detail="Corpus detail is unavailable") from error


def _packaged_versions(manifest: dict[str, Any]) -> dict[str, Any]:
    name = manifest.get("name")
    return {
        "versions": [
            {
                "id": "packaged",
                "sha": None,
                "label": str(manifest.get("version") or ""),
                "title": "Converted",
                "at": "",
                "current": True,
                "notes": [str(name)] if name else [],
            }
        ]
    }


def read_stored_archive_metadata(
    storage: RangedArchiveStorage, user_id: str, filename: str, view: str
) -> dict[str, Any]:
    """Read `manifest.yml` or `history.yml` via bounded HTTP range requests."""
    stored = storage.info(user_id, filename)
    size = stored.size_bytes
    if size is None or isinstance(size, bool) or not isinstance(size, int):
        raise StorageError("Corpus archive size is unavailable")
    if size <= 0:
        raise HTTPException(status_code=422, detail="Corpus detail is unavailable")

    raw_reader = RangedStorageReader(
        storage, user_id, stored.filename, size, budget=MAX_METADATA_READ_BUDGET
    )
    buffered = io.BufferedReader(raw_reader, buffer_size=METADATA_RANGE_CHUNK)
    try:
        with zipfile.ZipFile(buffered) as archive:
            infos = archive.infolist()
            if view == "manifest":
                entry = _find_root_member(infos, "manifest.yml")
                if entry is None:
                    raise HTTPException(status_code=404, detail="Corpus detail is unavailable")
                data = _read_yaml_member(archive, entry)
                if not isinstance(data, dict):
                    raise HTTPException(status_code=422, detail="Corpus detail is unavailable")
                return data
            if view == "versions":
                history_entry = _find_root_member(infos, "history.yml")
                if history_entry is not None:
                    history = _read_yaml_member(archive, history_entry)
                    if isinstance(history, dict):
                        return history
                    if isinstance(history, list):
                        return {"versions": history}
                    raise HTTPException(status_code=422, detail="Corpus detail is unavailable")
                manifest_entry = _find_root_member(infos, "manifest.yml")
                if manifest_entry is None:
                    raise HTTPException(status_code=404, detail="Corpus detail is unavailable")
                manifest = _read_yaml_member(archive, manifest_entry)
                if not isinstance(manifest, dict):
                    raise HTTPException(status_code=422, detail="Corpus detail is unavailable")
                return _packaged_versions(manifest)
            raise HTTPException(status_code=422, detail="Unsupported metadata view")
    except _MetadataTooLarge as error:
        raise HTTPException(status_code=413, detail="Corpus metadata exceeds size limit") from error
    except (zipfile.BadZipFile, OSError, EOFError, ValueError) as error:
        raise HTTPException(status_code=422, detail="Corpus detail is unavailable") from error


def download_stored_archive(storage: StoredArchiveStorage, user_id: str, filename: str) -> bytes:
    """Fetch an authorized archive while bounding the response size."""
    response, _stored_name = storage.open_download(user_id, filename)
    chunks: list[bytes] = []
    size = 0
    try:
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > MAX_STORED_ARCHIVE_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"Stored corpus archive exceeds {MAX_STORED_ARCHIVE_BYTES} bytes",
                )
            chunks.append(chunk)
    except httpx.HTTPError as error:
        raise StorageError("Corpus storage request failed") from error
    finally:
        response.close()

    return b"".join(chunks)


def read_stored_archive_view(
    storage: RangedArchiveStorage,
    user_id: str,
    filename: str,
    view: str,
    **params: Any,
) -> dict[str, Any]:
    """Read metadata via ranged reads, or delegate bounded full-archive graph views."""
    if view in {"manifest", "versions"}:
        return read_stored_archive_metadata(storage, user_id, filename, view)

    data = download_stored_archive(storage, user_id, filename)

    try:
        return run_corpus(data, "view", view=view, **params)
    except CorpusProcessError as error:
        status = {"not_found": 404, "too_large": 413, "unavailable": 503}.get(error.kind, 422)
        detail = "Corpus detail is unavailable"
        if error.kind == "not_found":
            node = params.get("node")
            ref = params.get("parent") if view == "sections" else params.get("ref")
            if view == "node" and isinstance(node, int) and str(error) == f"Node {node} not found":
                detail = f"Node {node} not found in {archive_name(filename)}"
            elif (
                view in {"sections", "content"}
                and isinstance(ref, str)
                and len(ref) <= 512
                and str(error) == f"Section reference {ref!r} not found"
            ):
                detail = f"Section reference {ref!r} not found in {archive_name(filename)}"
        raise HTTPException(status_code=status, detail=detail) from error
