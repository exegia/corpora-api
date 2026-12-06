"""Refresh the offline documentation inputs from the API's pinned Core checkout."""

import argparse
import subprocess
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

DOCS = Path(__file__).resolve().parents[1]
DEST = DOCS / "public/reference"


def refresh(checkout: Path) -> None:
    with (DOCS.parent / "pyproject.toml").open("rb") as config:
        commit = tomllib.load(config)["tool"]["uv"]["sources"]["corpora-schema-types"]["rev"]
    git = ["git", "-C", str(checkout)]
    sources = {
        "crates/corpora-core/schema": "schema",
        "generated/rust": "generated/rust",
        "generated/typescript": "generated/typescript",
        "generated/swift": "generated/swift",
        "generated/python/src/corpora_schema_types": "generated/python",
    }
    for src, destination in sources.items():
        paths = subprocess.check_output(
            [*git, "ls-tree", "-r", "--name-only", commit, "--", src], text=True
        )
        folder = DEST / destination
        files = set()
        for name in paths.splitlines():
            rel = Path(name).relative_to(src)
            if destination == "schema" and rel.suffix != ".json":
                continue
            if destination == "generated/python" and rel.name not in {
                "document.py",
                "canonical_graph.py",
                "doc4cf.py",
            }:
                continue
            out = folder / rel
            if destination == "generated/python":
                out = out.with_suffix(".py.txt")
            files.add(out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(subprocess.check_output([*git, "show", f"{commit}:{name}"]))
        for old in folder.rglob("*"):
            if old.is_file() and old not in files:
                old.unlink()
        if destination in {"generated/rust", "generated/swift", "generated/typescript"}:
            with ZipFile(DEST / (folder.name + "-modules.zip"), "w") as archive:
                for file in sorted(files):
                    info = ZipInfo(file.name)
                    info.compress_type = ZIP_DEFLATED
                    archive.writestr(info, file.read_bytes())
    for name in [
        ".github/skills/text-fabric-expert/SKILL.md",
        "agent/text-fabric-expert/SYSTEM.md",
    ]:
        out = DEST / "agents" / Path(name).name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(subprocess.check_output([*git, "show", f"{commit}:{name}"]))
    (DEST / "core-revision.txt").write_text(commit + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "checkout", type=Path, help="corpora-core checkout containing the pinned commit"
    )
    refresh(parser.parse_args().checkout)
