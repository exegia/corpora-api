"""Generate a portable Doc4CF report from one bounded TF archive."""

import base64
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import zipfile
from pathlib import Path, PurePosixPath
from typing import Literal, get_args

from fastapi import HTTPException

from corpora_api.corpus_archive_inventory import CorpusInventoryError, inventory_corpus_archive
from corpora_api.doc4cf_store import Doc4cfReport, ReportStore
from corpora_api.tf_check import MAX_ARCHIVE_BYTES, MAX_FILES, MAX_UNPACKED_BYTES

Operation = Literal["inventory", "validate-tei", "site", "markdown", "analyze"]
_OPERATION_NAMES = {name: name for name in get_args(Operation)}
_WORKERS = threading.BoundedSemaphore(2)
WORKER_VERSION = "0d9678925fcef76ba8ff18111fcc3d066cb2fa0c"
PROVIDER_KEYS = {
    "openai": "OPENAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "groq": "GROQ_API_KEY",
    "gemini": "GEMINI_API_KEY",
}


def _stage(data: bytes, directory: Path) -> None:
    if not 0 < len(data) <= MAX_ARCHIVE_BYTES:
        raise HTTPException(413, "TF archive exceeds the upload limit")
    try:
        inventory_corpus_archive(data)
        with zipfile.ZipFile(io.BytesIO(data)) as source:
            entries = source.infolist()
            if len(entries) > MAX_FILES or sum(x.file_size for x in entries) > MAX_UNPACKED_BYTES:
                raise HTTPException(413, "TF archive exceeds the extraction limit")
            roots = [
                PurePosixPath(x.filename).parent
                for x in entries
                if PurePosixPath(x.filename).name == "otype.tf"
            ]
            if len(roots) != 1:
                raise HTTPException(422, "Expected exactly one TF dataset")
            root = os.path.abspath(directory) + os.sep
            for entry in entries:
                path = PurePosixPath(entry.filename)
                if path.parent != roots[0] or path.suffix != ".tf":
                    continue
                name = os.path.basename(entry.filename)
                feature = name[:-3]
                if (
                    not 1 <= len(feature) <= 240
                    or not all(ch.isalnum() or ch in "._-" for ch in feature)
                    or (entry.external_attr >> 16) & 0o170000 == 0o120000
                ):
                    raise HTTPException(422, "Invalid TF feature file")
                destination = os.path.normpath(os.path.join(root, name))
                if not destination.startswith(root):
                    raise HTTPException(422, "Feature path leaves staging directory")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                with source.open(entry) as src:
                    fd = os.open(destination, flags, 0o600)
                    with os.fdopen(fd, "wb") as dest:
                        shutil.copyfileobj(src, dest)
    except (CorpusInventoryError, ValueError, OSError, RuntimeError, zipfile.BadZipFile) as exc:
        raise HTTPException(422, "Unreadable TF archive") from exc


def _import_context(data: bytes, target: Path) -> None:
    # Doc4CF validates the three JSON records and their inventory digests before use.
    names = {"dataset_context.json", "feature_families.json", "feature_relationships.json"}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as source:
            entries = source.infolist()
            if len(entries) > MAX_FILES:
                raise ValueError("too many entries")
            selected = [entry for entry in entries if entry.filename in names]
            if len(selected) != len(names) or {item.filename for item in selected} != names:
                raise ValueError("missing or duplicate context record")
            if sum(item.file_size for item in selected) > MAX_ARCHIVE_BYTES:
                raise ValueError("context exceeds import limit")
            for name in names:
                (target / name).write_bytes(source.read(name))
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
        raise HTTPException(422, "Invalid Doc4CF context archive") from exc


def _pack(output: Path) -> str:
    stream = io.BytesIO()
    total = 0
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for index, path in enumerate(output.rglob("*")):
            if index > MAX_FILES * 4 or path.is_symlink():
                raise HTTPException(413, "Doc4CF output exceeds export limits")
            if path.is_file():
                total += path.stat().st_size
                if total > MAX_UNPACKED_BYTES:
                    raise HTTPException(413, "Doc4CF output exceeds export limits")
                archive.write(path, path.relative_to(output))
                if stream.tell() > MAX_ARCHIVE_BYTES:
                    raise HTTPException(413, "Doc4CF output exceeds export limits")
    if len(stream.getvalue()) > MAX_ARCHIVE_BYTES:
        raise HTTPException(413, "Doc4CF output exceeds export limits")
    return base64.b64encode(stream.getvalue()).decode("ascii")


def generate(
    store: ReportStore,
    owner: str,
    data: bytes,
    operation: Operation,
    provider: str | None = None,
    model: str | None = None,
    provider_key: str | None = None,
    context_key: str | None = None,
    context_archive: bytes | None = None,
) -> Doc4cfReport:
    if any((model, provider, provider_key)) or operation == "analyze":
        if (
            not model
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./_:@+-]{0,199}", model)
            or provider not in PROVIDER_KEYS
            or not provider_key
            or operation in ("inventory", "validate-tei")
        ):
            raise HTTPException(422, "Model operations require an explicit provider, model and key")
    digest = hashlib.sha256(data).hexdigest()
    if context_key or context_archive is not None:
        if context_key and context_archive is not None:
            raise HTTPException(422, "Specify one context source")
        if operation not in ("site", "markdown"):
            raise HTTPException(422, "Context can only be imported into a site or Markdown export")
    if context_key:
        context = store.get(owner, context_key)
        if context is None:
            raise HTTPException(404, "Doc4CF report not found")
        if context.operation != "analyze" or context.source_digest != digest:
            raise HTTPException(409, "Context must come from analysis of this archive")
        context_archive = base64.b64decode(context.archive_base64)
    context_digest = (
        hashlib.sha256(context_archive).hexdigest() if context_archive is not None else None
    )
    key = hashlib.sha256(
        json.dumps([WORKER_VERSION, digest, operation, provider, model, context_digest]).encode()
    ).hexdigest()
    cached = store.get(owner, key)
    if cached:
        return cached
    if not _WORKERS.acquire(blocking=False):
        raise HTTPException(429, "Doc4CF workers are busy", headers={"Retry-After": "3"})
    try:
        with store.reserve(owner, key):
            cached = store.get(owner, key)
            if cached:
                return cached
            return _generate(
                store,
                owner,
                data,
                operation,
                provider,
                model,
                provider_key,
                digest,
                key,
                context_archive,
            )
    finally:
        _WORKERS.release()


def _generate(
    store, owner, data, operation, provider, model, provider_key, digest, key, context_archive
):
    binary = shutil.which(os.environ.get("CORPORA_DOC4CF_BIN", "corpora-doc4cf"))
    if not binary:
        raise HTTPException(503, "Doc4CF worker is unavailable")
    with tempfile.TemporaryDirectory(prefix="doc4cf-") as tmp:
        base = Path(tmp)
        source, output = base / "tf", base / "result"
        source.mkdir()
        _stage(data, source)
        env = {"PATH": os.defpath, "HOME": tmp, "TMPDIR": tmp, "PYTHONNOUSERSITE": "1"}
        cmd = [
            sys.executable,
            str(Path(__file__).with_name("doc4cf_worker.py")),
            binary,
            _OPERATION_NAMES[operation],
            str(source),
            str(output),
        ]
        if context_archive is not None:
            context_dir = base / "context"
            context_dir.mkdir()
            _import_context(context_archive, context_dir)
            cmd.extend(["--context-dir", str(context_dir)])
        if model and provider and provider_key:
            env["DOC4CF_REQUEST_MODEL"] = model
            env["DOC4CF_REQUEST_PROVIDER"] = provider
            env[PROVIDER_KEYS[provider]] = provider_key
        with subprocess.Popen(
            cmd,
            cwd=tmp,
            env=env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as proc:
            try:
                code = proc.wait(timeout=90)
            except subprocess.TimeoutExpired as exc:
                os.killpg(proc.pid, signal.SIGKILL)
                raise HTTPException(504, "Doc4CF operation timed out") from exc
        passed = None
        if operation == "validate-tei" and (output / "verdict.json").is_file():
            passed = json.loads((output / "verdict.json").read_bytes())["passed"]
        if code and not (code == 1 and passed is False):
            raise HTTPException(422, "Doc4CF could not process this dataset")
        report = Doc4cfReport(
            cache_key=key,
            source_digest=digest,
            operation=operation,
            archive_base64=_pack(output),
            validation_passed=passed,
        )
        return store.save(owner, report)
