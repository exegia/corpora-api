"""Apply an owner-authorized stored proposal inside the corpus worker."""

import base64
import io
import re
import tempfile
import zipfile
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from corpus_validate import edit_archive, read_archive
from corpus_validate.ai_archive import StaleScope
from corpus_validate.ai_scope import scope_content_hash, scope_nodes
from corpus_validate.ai_types import NodeScope, ScopeLevel, UnitRange
from corpus_validate.edit import _refresh_checksums
from corpus_validate.reader import _load_api, _tf_root
from corpus_validate.validator import (
    MAX_ARCHIVE_BYTES,
    ArchiveTooLarge,
    _extract,
    _members,
    validate_archive,
)

from corpora_api.corpus_archive_inventory import inventory_corpus_archive
from corpora_api.models import AINodeScope, AIThreadSuggestionData


def _selection(api, selection: AINodeScope, version: str):
    raw = selection.model_dump(exclude={"corpus_revision"})
    raw["level"] = ScopeLevel(raw["level"])
    if raw["unit_range"] is not None:
        raw["unit_range"] = UnitRange(**raw["unit_range"])
    if selection.version.removeprefix("v") != version.removeprefix("v"):
        raise StaleScope("Draft version changed", version)
    return scope_nodes(api, NodeScope(**raw))


def _changes(api, root: Path, proposal: AIThreadSuggestionData, section: AINodeScope, version: str):
    tf_root = _tf_root(root)
    if api is None or tf_root is None or proposal.kind in ("text", "boundary"):
        raise ValueError("Suggestion cannot be applied to node features")
    selected = _selection(api, proposal.scope, version)
    if proposal.scope != section or proposal.target_node not in selected:
        raise ValueError("Target outside conversation selection")
    digest = scope_content_hash(api, selected)
    if proposal.content_hash != digest or proposal.scope.content_hash not in (None, digest):
        raise StaleScope("Scoped text changed", version)
    reserved = {"otype", "oslots", "otext"}
    for line in (tf_root / "otext.tf").read_text().splitlines():
        if line.startswith("@fmt:"):
            for token in re.findall(r"\{([^}]+)\}", line):
                reserved.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", token))
    if (root / "toc.yml").is_file():
        # Explicit references in packaged TOCs depend on these labels.
        reserved.update(api.T.sectionFeats)
    allowed = set(api.Fall()) - reserved
    required = dict(zip(api.T.sectionTypes, api.T.sectionFeats, strict=True))
    changes: dict[str, str | int | None] = {}
    for row in proposal.diff:
        field = row.field
        if (
            field in changes
            or field not in allowed
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,127}", field)
        ):
            raise ValueError("Feature is not editable")
        value = api.Fs(field).v(proposal.target_node)
        if (None if value is None else str(value)) != row.old or row.old == row.new:
            raise StaleScope("Previous feature value differs", version)
        header = (tf_root / (field + ".tf")).read_text().partition("\n\n")[0]
        kind = re.search(r"^@valueType=(str|int)$", header, re.M)
        if not kind:
            raise ValueError("Unsupported feature type")
        if row.new is None:
            if field == required.get(api.F.otype.v(proposal.target_node)):
                raise ValueError("Required section label")
            changes[field] = None
        elif kind[1] == "int":
            number = int(row.new)
            if str(number) != row.new or not -(2**63) <= number < 2**63:
                raise ValueError("Invalid integer feature")
            changes[field] = number
        elif "\0" in row.new:
            raise ValueError("Invalid string feature")
        else:
            changes[field] = row.new
    return changes


def _update_toc(toc: dict, infos: list[zipfile.ZipInfo], version: str) -> dict:
    files = [
        entry for entry in infos if entry.filename.startswith("corpora/") and not entry.is_dir()
    ]
    if "files" in toc:
        # Converter file entries use basenames. Preserve IDs and other metadata on surviving files.
        remaining = Counter(Path(entry.filename).name for entry in files)
        kept = []
        for entry in toc["files"]:
            name = Path(entry["path"]).name
            if remaining[name]:
                remaining[name] -= 1
                kept.append(entry)
        toc["files"] = kept
    if "total_file_count" in toc:
        toc["total_file_count"] = len(files)
    if "total_file_size" in toc:
        toc["total_file_size"] = sum(entry.file_size for entry in files)
    toc["version"] = version
    return toc


@contextmanager
def _checked_archive(data: bytes, suggestion: dict, section: dict, version: str):
    inventory_corpus_archive(data)
    proposal = AIThreadSuggestionData.model_validate(suggestion)
    manifest = read_archive(data, "manifest")
    if str(manifest.get("version")) != version or proposal.base_version.removeprefix(
        "v"
    ) != version.removeprefix("v"):
        raise StaleScope("Draft version changed", version)
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(io.BytesIO(data)) as source:
        root = Path(tmp)
        _extract(source, _members(source), root)
        api = _load_api(root)
        changes = _changes(api, root, proposal, AINodeScope.model_validate(section), version)
        yield api, proposal, manifest, changes


def preview_archive(data: bytes, *, suggestion: dict, section: dict, version: str):
    with _checked_archive(data, suggestion, section, version) as (api, proposal, _, _changeset):
        node = proposal.target_node
        references = []
        count = 0
        for name in sorted(set(api.Eall()) - {"oslots"}):
            sources = api.Es(name).t(node)
            count += len(sources)
            for source in sources[: max(0, 20 - len(references))]:
                references.append(
                    {
                        "feature": name,
                        "source_node": int(source[0] if isinstance(source, tuple) else source),
                    }
                )
        return {
            "affected_nodes": 1,
            "affected_documents": 1,
            "node_type": api.F.otype.v(node),
            "sample_text": api.T.text(node)[:256],
            "archive_reference_count": count,
            "archive_references": references,
        }


def apply_archive(
    data: bytes,
    *,
    suggestion: dict,
    section: dict,
    version: str,
    previous_revision: str,
    revision: str,
    operation_id: str,
    owner: str,
) -> dict[str, str]:
    with _checked_archive(data, suggestion, section, version) as (_, proposal, manifest, changes):
        edited = edit_archive(data, node=proposal.target_node, features=changes)
    prefix, component = version.removeprefix("v").rsplit(".", 1)
    next_version = f"v{prefix}.{int(component) + 1}"
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(edited)) as source:
        infos = _members(source)
        names = set(source.namelist())
        history = (
            yaml.safe_load(source.read("history.yml"))
            if "history.yml" in names
            else read_archive(data, "versions")
        )
        versions = history["versions"]
        if not isinstance(versions, list) or any(
            not isinstance(entry, dict) or type(entry.get("current", False)) is not bool
            for entry in versions
        ):
            raise ValueError("Invalid draft history")
        (current,) = [entry for entry in versions if entry.get("current")]
        label = str(current.get("label") or current.get("id")).removeprefix("v")
        occupied = {
            str(entry.get(key)).removeprefix("v") for entry in versions for key in ("id", "label")
        }
        if (
            label != version.removeprefix("v")
            or next_version.removeprefix("v") in occupied
            or current.get("snapshot_revision") not in (None, previous_revision)
        ):
            raise StaleScope("Draft history differs", version)
        base_key = f"{owner}/ai/{proposal.scope.corpus.removeprefix('draft:')}/"
        current.update(
            current=False,
            snapshot_revision=previous_revision,
            snapshot_key=base_key + previous_revision + ".corpus",
        )
        versions.append(
            dict(
                id=next_version,
                label=next_version,
                current=True,
                title="Undo AI feature correction"
                if proposal.id.startswith("undo:")
                else "AI feature correction",
                at=datetime.now(UTC).isoformat(),
                author={"sub": owner},
                approved_by={"sub": owner},
                snapshot_revision=revision,
                snapshot_key=base_key + revision + ".corpus",
                ai_change=dict(
                    operation_id=operation_id,
                    suggestion_id=proposal.id,
                    node_id=proposal.target_node,
                    diff=[row.model_dump() for row in proposal.diff],
                    applied_by=owner,
                    resp=["#corpora-ai", "#" + owner],
                    base_revision=previous_revision,
                    **(
                        {"reverts_operation_id": proposal.id[5:]}
                        if proposal.id.startswith("undo:")
                        else {}
                    ),
                ),
            )
        )
        manifest["version"] = next_version
        documents: dict[str, Any] = {"manifest.yml": manifest, "history.yml": history}
        if "toc.yml" in names:
            toc = yaml.safe_load(source.read("toc.yml"))
            documents["toc.yml"] = _update_toc(toc, infos, next_version)
        changed = {
            name: yaml.safe_dump(doc, allow_unicode=True, sort_keys=False).encode()
            for name, doc in documents.items()
        }
        _refresh_checksums(source, infos, changed, None)
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for entry in infos:
                target.writestr(
                    entry,
                    changed.pop(entry.filename)
                    if entry.filename in changed
                    else source.read(entry),
                )
            for name, content in changed.items():
                target.writestr(name, content)
    result = output.getvalue()
    if len(result) > MAX_ARCHIVE_BYTES:
        raise ArchiveTooLarge("Edited archive exceeds limit")
    if not validate_archive(result, "edited.corpus")["valid"]:
        raise ValueError("Edited corpus failed validation")
    return {"archive": base64.b64encode(result).decode("ascii"), "version": next_version}
