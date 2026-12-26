"""数据库与文件都是真实的。只在排序、复核边界插入一次可控变更。"""

import pytest

from paicli.relay import discovery
from paicli.relay.handoff import compose, resolve, retire
from paicli.relay.store import Ledger, _serialize

COMMAND = "test.command"
POLICY = "custom.policy"
SOURCES = {COMMAND: 1, POLICY: 1}


@pytest.fixture
def book(tmp_path):
    db = Ledger(tmp_path / "ledger.db", tmp_path, "dev", environment="local", clock=lambda: 100)
    db.write(COMMAND, "uv run pytest", expected=0)
    db.write(POLICY, "only <sandbox>", expected=0, ttl=10)
    db.write("custom.private", "pytest private note", expected=0)
    compose(db, "alpha", SOURCES, expected=0)
    return db


def test_one_document_per_fact_only_for_eligible_scoped_groups(book, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    for path, profile, env in [
        (other, "dev", "local"),
        (tmp_path, "ops", "local"),
        (tmp_path, "dev", "ci"),
    ]:
        db = Ledger(book.db, path, profile, environment=env)
        db.write(COMMAND, "pytest elsewhere", expected=0)
        db.write(POLICY, "pytest policy", expected=0)
        compose(db, "other", SOURCES, expected=0)

    compose(book, "beta", SOURCES, expected=0)
    compose(book, "hidden", {COMMAND: 1, "custom.private": 1}, expected=0)
    retire(book, "hidden", expected=1)
    original = discovery.rank
    ranked = []

    def observe(query, documents, **options):
        ranked.append(documents.copy())
        return original(query, documents, **options)

    monkeypatch.setattr(discovery, "rank", observe)
    result = discovery.discover(book, "pytest sandbox")
    assert ranked == [
        {COMMAND: "test.command uv run pytest", POLICY: "custom.policy only <sandbox>"}
    ]
    assert result["candidates"] == [
        {"binding": "alpha@1", "matches": SOURCES},
        {"binding": "beta@1", "matches": SOURCES},
    ]


def test_whole_handoff_budget_matches_resolve_including_escaping_and_expiry(book):
    records = resolve(book, "alpha")["records"]
    budget = len("\n".join(map(_serialize, records)))
    assert discovery.discover(book, "pytest", budget=budget)["status"] == "found"
    assert discovery.discover(book, "pytest", budget=budget - 1)["candidates"] == []


@pytest.mark.parametrize("change", ["rebind", "retire", "update", "delete", "expire"])
def test_never_attach_old_rank_to_new_data_and_apply_limit_after_recheck(book, monkeypatch, change):
    book.write("custom.other", "approved elsewhere", expected=0)
    compose(book, "beta", {COMMAND: 1, "custom.other": 1}, expected=0)
    original = discovery.rank

    def during_rank(query, documents, **options):
        hits = original(query, documents, **options)
        # 这里的写入使用独立连接。若排序仍持有读事务，这个提交会被阻塞。
        if change == "rebind":
            compose(book, "alpha", {COMMAND: 1, "custom.private": 1}, expected=1)
        elif change == "retire":
            retire(book, "alpha", expected=1)
        elif change == "update":
            book.write(POLICY, "changed", expected=1)
        elif change == "delete":
            book.write(POLICY, None, expected=1)
        else:
            book.clock = lambda: 110
        compose(book, "added", {COMMAND: 1, "custom.other": 1}, expected=0)
        return hits

    monkeypatch.setattr(discovery, "rank", during_rank)
    result = discovery.discover(book, "pytest", limit=1)
    assert result["candidates"] == [{"binding": "beta@1", "matches": {COMMAND: 1}}]


def test_expiry_of_an_unmatched_companion_while_rechecking_later_groups(book, monkeypatch):
    book.write("custom.other", "another rule", expected=0)
    compose(book, "beta", {COMMAND: 1, "custom.other": 1}, expected=0)
    actual = discovery.resolve_in_snapshot
    visits = []

    def check(conn, ledger, name, **options):
        visits.append(name)
        if visits.count("beta") == 2:
            ledger.clock = lambda: 110
        return actual(conn, ledger, name, **options)

    monkeypatch.setattr(discovery, "resolve_in_snapshot", check)
    result = discovery.discover(book, "pytest", limit=1)
    assert result["candidates"] == [{"binding": "beta@1", "matches": {COMMAND: 1}}]


def test_pinned_review_rechecks_ttl_after_inspecting_companions(book, monkeypatch):
    # custom.policy 排在 test.command 前。后者复核结束时，前者恰好到期。
    check = book._status

    def advance(row):
        state = check(row)
        if row["name"] == COMMAND:
            book.clock = lambda: 110
        return state

    monkeypatch.setattr(book, "_status", advance)
    result = resolve(book, "alpha", expected_revision=1)
    assert result["status"] == "blocked" and result["records"] == []
    assert result["reasons"] == {POLICY: "expired"}
