"""Shared archive helper fixture and retired inline publisher verification."""

import io
import zipfile

from corpora_api import corpus_hub_publish as hub_publish
from corpora_api.corpus_hub_publish import GIT_ATTRIBUTES, SOURCE_PATH


def real_archive(root):
    """Generate a real cache with a slot omitted by the fine passage nodes."""
    from cfabric import Fabric as CF
    from tf.fabric import Fabric as TF

    tf = root / "tf"
    tf.mkdir(parents=True)
    metadata = {
        name: {"valueType": "str"}
        for name in ("otype", "text", "book", "passage", "annotation", "oslots")
    }
    metadata["otext"] = {
        "sectionTypes": "book,passage",
        "sectionFeatures": "book,passage",
        "fmt:text-orig-full": "{text}",
    }
    assert TF(locations=str(tf), silent="deep").save(
        nodeFeatures={
            "otype": {
                1: "word",
                2: "word",
                3: "word",
                4: "word",
                5: "word",
                6: "book",
                7: "passage",
                8: "passage",
            },
            "text": {1: "In ", 2: "the ", 3: "gap ", 4: "and ", 5: "out."},
            "book": {6: "Mini"},
            "passage": {7: "A", 8: "B"},
            "annotation": {1: "opening", 3: "uncovered", 5: "closing"},
        },
        edgeFeatures={"oslots": {6: {1, 2, 3, 4, 5}, 7: {1, 2}, 8: {4, 5}}},
        metaData=metadata,
    )
    cf = CF(locations=str(tf), silent="deep")
    assert cf.loadAll(silent="deep")
    cache = tf / ".cfr" / "tiny.cfr"
    cache.parent.mkdir(exist_ok=True)
    cf.compile(str(cache), silent="deep")
    assert cache.is_file()
    (root / "manifest.yml").write_text('name: Tiny\nversion: "1.0"\nformat: corpus\n')
    (root / "annotations.json").write_text("{}\n")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in root.rglob("*"):
            if path.is_file() and (".cfr" not in path.parts or path == cache):
                archive.write(path, path.relative_to(root).as_posix())
    return out.getvalue()


def test_inline_publisher_is_retired_and_constants_remain():
    assert not hasattr(hub_publish, "CorpusHubPublisher")
    assert not hasattr(hub_publish, "publication_files")
    assert not hasattr(hub_publish, "verify_downloaded_candidate")
    assert SOURCE_PATH == ".corpora/source.corpus"
    assert b"*.corpus filter=lfs" in GIT_ATTRIBUTES
