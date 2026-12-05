"""Archive metadata and proposal preconditions for owner-bound draft edits."""

import base64
import io
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from cfabric import Fabric
from corpus_validate.ai_archive import StaleScope
from corpus_validate.ai_scope import scope_content_hash
from test_draft_registry_supabase import _corpus_archive

from corpora_api.suggestion_archive import apply_archive


@pytest.fixture
def proposal(tmp_path):
    root = tmp_path / "tf"
    data = _corpus_archive(root, "1.0.0")
    api = Fabric(locations=str(root), silent="deep").loadAll(silent="deep")
    digest = scope_content_hash(api, (1,))
    scope = dict(
        corpus=f"draft:{uuid4()}",
        level="word",
        node_id=1,
        label="word",
        version="1.0.0",
        content_hash=digest,
    )
    row = dict(
        id=f"{uuid4()}:{uuid4()}",
        scope=scope,
        kind="annotation",
        target_node=1,
        diff=[dict(field="lemma", old="first", new="edited")],
        rationale="Correct lemma",
        base_version="1.0.0",
        content_hash=digest,
    )
    return data, dict(
        suggestion=row,
        section=scope,
        version="1.0.0",
        owner=str(uuid4()),
        operation_id=str(uuid4()),
        revision=str(uuid4()),
        previous_revision=str(uuid4()),
    )


@pytest.mark.parametrize("case", ["rendered", "previous", "section", "digest"])
def test_invalid_proposal_preserves_archive(proposal, case):
    data, args = proposal
    row = args["suggestion"]
    if case == "rendered":
        row["diff"] = [dict(field="text", old="A", new="changed")]
    elif case == "previous":
        row["diff"][0]["old"] = "different"
    elif case == "section":
        args["section"] = {**args["section"], "level": "corpus", "node_id": None}
    else:
        row["content_hash"] = "stale"
    with pytest.raises(StaleScope if case in ("previous", "digest") else ValueError):
        apply_archive(data, **args)


def test_existing_history_and_toc_survive_patch_version_apply(proposal):
    data, args = proposal
    stream = io.BytesIO(data)
    with zipfile.ZipFile(stream, "a", compression=zipfile.ZIP_DEFLATED) as archive:
        files = [
            {"id": str(uuid4()), "path": Path(info.filename).name}
            for info in archive.infolist()
            if info.filename.startswith("corpora/") and not info.is_dir()
        ]
        toc = dict(
            books=[{"ref": "Mini"}], files=files, total_file_count=len(files), total_file_size=0
        )
        history = {"versions": [dict(id="original", label="1.0.0", current=True, notes=["retain"])]}
        archive.writestr("toc.yml", yaml.safe_dump(toc))
        archive.writestr("history.yml", yaml.safe_dump(history))
    result = apply_archive(stream.getvalue(), **args)
    assert result["version"] == "v1.0.1"
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(result["archive"]))) as archive:
        toc = yaml.safe_load(archive.read("toc.yml"))
        members = [
            entry
            for entry in archive.infolist()
            if entry.filename.startswith("corpora/") and not entry.is_dir()
        ]
        assert sorted(entry["path"] for entry in toc["files"]) == sorted(
            Path(i.filename).name for i in members
        )
        assert all(entry in files for entry in toc["files"])
        assert toc["total_file_count"] == len(members)
        assert toc["total_file_size"] == sum(i.file_size for i in members)
        assert toc["books"] == [{"ref": "Mini"}]
        before, after = yaml.safe_load(archive.read("history.yml"))["versions"]
        assert (
            before["notes"] == ["retain"]
            and before["snapshot_revision"] == args["previous_revision"]
        )
        assert after["ai_change"]["applied_by"] == args["owner"]
        assert after["id"] == toc["version"] == result["version"]
