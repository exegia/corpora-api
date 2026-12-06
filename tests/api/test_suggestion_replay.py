"""A duplicate request may miss the receipt immediately before its peer commits."""

from unittest.mock import Mock

from fastapi import HTTPException

from corpora_api.suggestion_apply import SuggestionService


def test_confirmation_consumed_by_concurrent_commit_replays_receipt(monkeypatch):
    service = SuggestionService(Mock(), Mock())
    receipt = object()
    monkeypatch.setattr(service, "_receipt", Mock(side_effect=[None, receipt]))
    monkeypatch.setattr(service, "_plan", Mock())
    monkeypatch.setattr(service, "_proof", Mock(side_effect=HTTPException(428)))
    assert service._commit("owner", Mock(), "confirmation") is receipt
    service.drafts.stage.assert_not_called()
