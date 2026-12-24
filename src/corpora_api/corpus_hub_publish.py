"""Reserved Hub paths and Git attributes for single-file corpus publication.

Unpacked whole-archive publication (`CorpusHubPublisher`) is retired: both initial
imports and version uploads stream `.corpora/source.corpus` unchanged via
`corpus_hub_stream`.
"""

SOURCE_PATH = ".corpora/source.corpus"
GIT_ATTRIBUTES = (
    b"*.cfr filter=lfs diff=lfs merge=lfs -text\n*.corpus filter=lfs diff=lfs merge=lfs -text\n"
)
