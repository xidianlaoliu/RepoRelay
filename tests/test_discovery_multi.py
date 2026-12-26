"""同一份已确认的交接可被多个问题命中，但每问只展示自己的命中依据。"""

from unittest.mock import Mock

import pytest

from paicli.relay import discovery
from paicli.relay.handoff import compose
from paicli.relay.store import Ledger

CMD = "test.command"
RULE = "custom.policy"
OTHER = "custom.other"
NOTE = "custom.note"


@pytest.fixture
def book(tmp_path):
    db = Ledger(tmp_path / "ledger.db", tmp_path, "dev", environment="local")
    for key, value in [
        (CMD, "uv run pytest"),
        (RULE, "sandbox only"),
        (OTHER, "legacy config"),
        (NOTE, "private companion"),
    ]:
        db.write(key, value, expected=0)
    for name, keys in [
        ("alpha", (CMD, RULE)),
        ("beta", (CMD, NOTE)),
        ("gamma", (RULE, NOTE)),
        ("old", (OTHER, NOTE)),
    ]:
        compose(db, name, dict.fromkeys(keys, 1), expected=0)
    return db


def test_round_robin_merges_shared_hits_and_preserves_original_only_match(book):
    result = discovery.discover(book, "legacy", parts=("pytest", "sandbox", "absent"), limit=3)
    assert result["status"] == "found"
    assert result["candidates"] == [
        {"binding": "alpha@1", "matches": {CMD: 1, RULE: 1}},
        {"binding": "gamma@1", "matches": {RULE: 1}},
        {"binding": "old@1", "matches": {OTHER: 1}},
    ]
    assert result["parts"] == [
        {"id": "q1", "status": "matched", "matches": {"alpha@1": {CMD: 1}}},
        {"id": "q2", "status": "matched", "matches": {"alpha@1": {RULE: 1}, "gamma@1": {RULE: 1}}},
        {"id": "q3", "status": "no_match", "matches": {}},
    ]


def test_repeated_text_shares_one_rank_and_one_turn_but_keeps_each_id(book, monkeypatch):
    rank = Mock(wraps=discovery.rank)
    catalog = Mock(wraps=discovery._catalog)
    recheck = Mock(wraps=discovery._recheck)
    monkeypatch.setattr(discovery, "rank", rank)
    monkeypatch.setattr(discovery, "_catalog", catalog)
    monkeypatch.setattr(discovery, "_recheck", recheck)
    parts = ("pytest", "pytest", "legacy", "sandbox")
    result = discovery.discover(book, "pytest", parts=parts, limit=2)
    assert [call.args[0] for call in rank.call_args_list] == ["pytest", "legacy", "sandbox"]
    catalog.assert_called_once()
    recheck.assert_called_once()
    assert [item["binding"] for item in result["candidates"]] == ["alpha@1", "old@1"]
    assert [part["id"] for part in result["parts"]] == ["q1", "q2", "q3", "q4"]
    assert [part["status"] for part in result["parts"]] == ["matched"] * 4
    assert result["parts"][3]["matches"] == {"alpha@1": {RULE: 1}}


def test_limited_is_distinct_from_no_match(book):
    result = discovery.discover(book, "legacy", parts=("pytest", "legacy", "absent"), limit=1)
    assert result["candidates"] == [{"binding": "alpha@1", "matches": {CMD: 1}}]
    assert result["parts"][1:] == [
        {"id": "q2", "status": "limited", "matches": {}},
        {"id": "q3", "status": "no_match", "matches": {}},
    ]


def test_late_change_invalidates_earlier_hits_before_limit(book, monkeypatch):
    original = discovery.rank

    def rank(query, documents, **options):
        # 最后一路排序中，独立连接重绑 alpha，并更新 beta 的命中事实。
        if query == "sandbox":
            compose(book, "alpha", {OTHER: 1, NOTE: 1}, expected=1)
            book.write(CMD, "new pytest", expected=1)
        return original(query, documents, **options)

    monkeypatch.setattr(discovery, "rank", rank)
    result = discovery.discover(book, "absent", parts=("pytest", "sandbox"), limit=1)
    assert result["candidates"] == [{"binding": "gamma@1", "matches": {RULE: 1}}]
    assert result["parts"] == [
        {"id": "q1", "status": "changed", "matches": {}},
        {"id": "q2", "status": "matched", "matches": {"gamma@1": {RULE: 1}}},
    ]


def test_failure_discards_all_hits_and_never_exposes_error_or_text(book, monkeypatch):
    original = discovery.rank

    def rank(query, documents, **options):
        if query == "sandbox":
            raise RuntimeError("private model path")
        return original(query, documents, **options)

    monkeypatch.setattr(discovery, "rank", rank)
    result = discovery.discover(book, "legacy", parts=("pytest", "sandbox"))
    assert result == {
        "status": "unavailable",
        "reason": "ranking_failed",
        "candidates": [],
        "parts": [
            {"id": "q1", "status": "unavailable", "matches": {}},
            {"id": "q2", "status": "unavailable", "matches": {}},
        ],
    }


def test_all_hits_changed_does_not_relabel_an_unmatched_part(book, monkeypatch):
    original = discovery.rank

    def rank(query, documents, **options):
        if query == "absent":
            book.write(CMD, None, expected=1)
        return original(query, documents, **options)

    monkeypatch.setattr(discovery, "rank", rank)
    result = discovery.discover(book, "pytest", parts=("pytest", "absent"))
    assert result == {
        "status": "empty",
        "reason": "changed",
        "candidates": [],
        "parts": [
            {"id": "q1", "status": "changed", "matches": {}},
            {"id": "q2", "status": "no_match", "matches": {}},
        ],
    }


def test_unavailable_ledger_preserves_part_ids(tmp_path):
    db = Ledger(tmp_path / "missing.db", tmp_path, "dev", environment="local", read_only=True)
    result = discovery.discover(db, "legacy", parts=("pytest", "sandbox"))
    assert result["status"] == "unavailable" and result["candidates"] == []
    assert result["parts"] == [
        {"id": "q1", "status": "unavailable", "matches": {}},
        {"id": "q2", "status": "unavailable", "matches": {}},
    ]
    assert not db.db.exists()


@pytest.mark.parametrize(("budget", "reason"), [(1, "no_eligible_groups"), (1200, "no_match")])
def test_empty_status_per_part(book, budget, reason):
    result = discovery.discover(book, "missing", parts=("absent", "unknown"), budget=budget)
    assert result["status"] == "empty" and result["reason"] == reason
    assert result["candidates"] == []
    assert result["parts"] == [
        {"id": "q1", "status": reason, "matches": {}},
        {"id": "q2", "status": reason, "matches": {}},
    ]
