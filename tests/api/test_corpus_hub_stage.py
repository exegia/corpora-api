"""Shared staging error types and receipt record after retiring inline staging."""

from uuid import uuid4

from corpora_api import corpus_hub_stage as stage
from corpora_api.corpus_hub_stage import (
    CorpusStageError,
    CorpusStageUncertain,
    StagedCorpusArchive,
)


def test_inline_hub_stager_is_retired_and_receipt_record_remains():
    assert not hasattr(stage, "CorpusHubStager")
    assert not hasattr(stage, "ObservedUnreceiptedStage")
    assert issubclass(CorpusStageError, Exception)
    assert issubclass(CorpusStageUncertain, Exception)
    corpus, operation, claim = uuid4(), uuid4(), uuid4()
    receipt = StagedCorpusArchive(
        corpus_id=corpus,
        operation_id=operation,
        claim_id=claim,
        repo_id=f"fixture/corpus-{corpus}",
        repo_type="dataset",
        input_format="corpus",
        archive_size=150_000_000,
        archive_sha256="b" * 64,
        requested_base_sha="a" * 40,
        stage_ref=f"corpora-stage-{operation}",
        stage_sha="c" * 40,
        stage_path=f".corpora-staging/{operation}/{claim}.corpus",
    )
    assert receipt.archive_size == 150_000_000
