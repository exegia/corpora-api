"""SEAM: bounded preflight of a stored corpus upload (exegia/corpora-api#286).

Decision (owner, 2026-12-16): full validation, the Text-Fabric and Context-Fabric
loads, runs on the user's machine. The server runs only Core's bounded preflight of
the stored object: no unpacking and no loads, reading only the zip central directory
and `manifest.yml`. A passed preflight makes the upload `unverified`; a reported first
successful full load makes it `verified`.

The preflight is Core's `corpus_validate.validator.preflight_archive(stream, size)`
from exegia/corpora-core#229, which does not exist yet. This module never
reimplements its checks. Until the pinned Core provides that function,
`preflight_stored_upload` raises `StoredUploadValidationNotConfigured` (HTTP 501).

The stream handed to the preflight is backed by HTTP range reads from Storage, so the
archive is never held in memory or written to `/tmp`. A read budget stops a preflight
that would read much more than the central directory and manifest.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from typing import Any

import httpx

PREFLIGHT_READ_BUDGET = 16 * 1024 * 1024
RANGE_CHUNK = 64 * 1024


class StoredUploadValidationNotConfigured(Exception):
    """The pinned Core does not provide the stored-archive preflight yet."""


class StoredUploadPreflightError(Exception):
    """Storage or the preflight returned something unusable."""


class RangedObjectReader(io.RawIOBase):
    """Seekable, read-only view of a Storage object through HTTP range requests."""

    def __init__(
        self, client: httpx.Client, url: str, size: int, budget: int = PREFLIGHT_READ_BUDGET
    ) -> None:
        super().__init__()
        self._client, self._url, self._size = client, url, size
        self._position, self._budget = 0, budget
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
            raise StoredUploadPreflightError("Preflight read budget exceeded")
        end = self._position + count - 1
        response = self._client.get(self._url, headers={"Range": f"bytes={self._position}-{end}"})
        if response.status_code != 206 or len(response.content) != count:
            raise StoredUploadPreflightError("Storage range read failed")
        view[:count] = response.content
        self._position += count
        self.bytes_read += count
        return count


def core_preflight() -> Callable[[Any, int], dict[str, Any]]:
    """Return Core's preflight. SEAM: exegia/corpora-core#229 adds this function."""
    from corpus_validate import validator

    preflight = getattr(validator, "preflight_archive", None)
    if not callable(preflight):
        raise StoredUploadValidationNotConfigured(
            "Preflight of stored corpus uploads is not available until Core provides "
            "preflight_archive (exegia/corpora-core#229)"
        )
    return preflight


def preflight_stored_upload(client: httpx.Client, url: str, size: int) -> dict[str, Any]:
    """Run Core's bounded preflight over range reads of a completed upload.

    The caller has checked that the upload belongs to the user and that the stored
    object matches its declared size and SHA-256. Returns Core's verdict
    (`valid`, `reasons`, `checks`).
    """
    preflight = core_preflight()
    stream = io.BufferedReader(RangedObjectReader(client, url, size), buffer_size=RANGE_CHUNK)
    verdict = preflight(stream, size)
    if (
        not isinstance(verdict, dict)
        or not isinstance(verdict.get("valid"), bool)
        or not isinstance(verdict.get("reasons"), list)
        or not isinstance(verdict.get("checks"), dict)
    ):
        raise StoredUploadPreflightError("Core preflight returned an invalid verdict")
    return verdict


class StoredUploadPublicationNotConfigured(Exception):
    """Hub publication of a stored upload is not built yet."""


def publish_stored_upload(**_identity: Any) -> Any:
    """SEAM: publish a preflighted stored upload to the corpus's Hub repository.

    Not built. The existing publication path (`corpus_import_api.import_archive`,
    `corpus_hub_publish.publication_files` and the import worker) unpacks the whole
    archive in memory and runs full loads, which must not happen in a function for a
    stored upload of up to 200 MB. Publication needs its own decision.
    """
    raise StoredUploadPublicationNotConfigured(
        "Publishing stored corpus uploads is not available yet (exegia/corpora-api#286)"
    )
