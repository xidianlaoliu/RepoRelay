"""真实 SQLite、FTS5 和文件。这里只验证工程契约，不度量模型的回答质量。"""

import asyncio
import json
import sys

import pytest

from paicli.relay import assembly, discovery, handoff, relations, store
from paicli.relay.answer import select_result
from paicli.relay.cli import main
from paicli.relay.graph_types import GraphError, Kind
from paicli.relay.store import Conflict, Ledger

A, B, C, D = "test.command", "custom.policy", "custom.network", "custom.extra"
PINS = {A: 1, B: 1}


@pytest.fixture
def book(tmp_path):
    ledger = Ledger(tmp_path / ".reporelay/decisions.db", tmp_path, "dev", environment="ci")
    ledger.clock = lambda: 100
    (tmp_path / "safety.md").write_text("allowed")
    ledger.write(A, "pytest offline", expected=0)
    ledger.write(B, "only <container>", expected=0, ttl=30, evidence="safety.md")
    ledger.write(C, "disconnected", expected=0)
    ledger.write(D, "pytest report", expected=0)
    return ledger


def require(book, source=A, target=B, **overrides):
    versions = dict(source_rev=1, target_rev=1, expected=0)
    return relations.link(book, Kind.REQUIRES, source, target, **(versions | overrides))


def confirm(book, name="tests", sources=PINS, expected=0):
    plan = handoff.plan(book, sources)
    assert plan.status == "ready"
    return handoff.compose(book, name, sources, expected=expected, graph_digest=plan.graph_digest)


def test_brief_adds_unmatched_chain_once_and_never_invents_ranks(book):
    assert [r["key"] for r in book.brief("offline").records] == [A]
    require(book)
    require(book, B, C)
    require(book, D, B)
    result = book.brief("pytest", limit=4)
    rows = {row["key"]: row for row in result.records}
    assert set(rows) == {A, B, C, D} and not result.excluded
    assert rows[B]["required_by"] == sorted([A, D]) and rows[C]["required_by"] == [B]
    assert rows[B]["score"] is None and rows[C]["lexical_rank"] is None
    assert rows[A]["lexical_rank"] and rows[D]["lexical_rank"]
    assert "<container>" not in result.payload
    assert sum(json.loads(line)["key"] == B for line in result.payload.splitlines()) == 1
    assert not book.brief("offline", limit=2).records
    exact = len(book.brief("offline", limit=3).payload)
    assert len(book.brief("offline", budget=exact).records) == 3
    assert not book.brief("offline", budget=exact - 1).payload
    assert asyncio.run(select_result(None, "offline", result, book.root)).status == "group_required"


def test_plan_is_read_only_and_accounts_for_exact_serialized_records(book):
    require(book)
    path = book.db
    original = path.read_bytes()
    view = Ledger(path, book.root, "dev", environment="ci", read_only=True, clock=lambda: 101)
    review = handoff.plan(view, {"ci.test.command": 1})
    assert review.references == PINS and len(review.graph_digest) == 64
    assert review.requirements == relations.edges(view)
    assert handoff.resolve(view, "tests")["status"] == "missing"
    assert discovery.discover(view, "offline")["candidates"] == []
    assert path.read_bytes() == original
    denied = handoff.plan(view, {A: 1}, budget=review.chars - 1)
    assert denied.status == "blocked" and denied.reason == "budget" and not denied.records
    assert not denied.graph_digest and not denied.references
    assert handoff.plan(view, {A: 1}, budget=review.chars) == review
    confirm(book)
    assert handoff.resolve(view, "tests", budget=review.chars)["records"] == review.records
    assert not handoff.resolve(view, "tests", budget=review.chars - 1)["records"]


def test_same_keys_need_new_approval_only_when_local_edges_change(book):
    assert confirm(book) == 1
    require(book, C, D)
    assert handoff.resolve(book, "tests")["status"] == "ready"
    require(book)
    old = handoff.resolve(book, "tests", expected_revision=1)
    assert old["reasons"] == {"$group": "graph_changed"} and old["records"] == []
    review = handoff.plan(book, {A: 1})
    for digest in (None, "0" * 64):
        with pytest.raises(GraphError, match="graph_changed"):
            handoff.compose(book, "tests", PINS, expected=1, graph_digest=digest)
    with pytest.raises(GraphError, match="dependency_required"):
        handoff.compose(book, "tests", {A: 1, D: 1}, expected=1, graph_digest=review.graph_digest)
    assert confirm(book, expected=1) == 2
    assert confirm(book, expected=2) == 2
    assert handoff.resolve(book, "tests", expected_revision=1)["references"] == {}
    relations.unlink(book, Kind.REQUIRES, A, B, expected=1)
    assert handoff.resolve(book, "tests")["reasons"] == {"$group": "graph_changed"}
    require(book, expected=2)
    assert handoff.plan(book, {A: 1}).graph_digest != review.graph_digest
    with pytest.raises(GraphError, match="graph_changed"):
        handoff.compose(book, "tests", PINS, expected=2, graph_digest=review.graph_digest)
    assert confirm(book, expected=2) == 3
    with pytest.raises(Conflict):
        confirm(book, expected=2)


def test_never_issue_an_unreadable_revision_even_with_a_valid_edge_digest(book):
    require(book)
    assert confirm(book) == 1
    preview = handoff.plan(book, {A: 1})
    # 转义后的 JSON 才是交付的正文。一个字符需六个字符表示。
    book.write(C, "<" * 1001, expected=1)
    too_large = {**PINS, C: 2}
    assert handoff.plan(book, too_large, budget=6000).reason == "budget"
    with pytest.raises(Conflict, match="budget"):
        handoff.compose(book, "tests", too_large, expected=1, graph_digest=preview.graph_digest)
    assert handoff.resolve(book, "tests", expected_revision=1)["status"] == "ready"


@pytest.mark.parametrize("change", ["expiry", "evidence", "update", "forget", "recreate"])
def test_unavailable_condition_stops_every_delivery_path(book, change):
    require(book)
    confirm(book)
    if change == "expiry":
        book.clock = lambda: 130
    elif change == "evidence":
        (book.root / "safety.md").write_text("revoked")
    elif change == "update":
        book.write(B, "revised", expected=1)
    else:
        book.write(B, None, expected=1)
        if change == "recreate":
            book.write(B, "only <container>", expected=2)
    assert not book.brief("offline").records
    assert not handoff.plan(book, {A: 1}).records
    assert not handoff.resolve(book, "tests")["records"]
    assert not discovery.discover(book, "offline")["candidates"]
    if change == "recreate":
        require(book, target_rev=3, expected=1)
        assert confirm(book, sources={A: 1, B: 3}, expected=1) == 2


def test_alternative_facts_cannot_be_mixed_by_rank_or_sneak_into_requirements(book):
    relations.link(book, Kind.CONFLICTS, A, D, source_rev=1, target_rev=1, expected=0)
    assert book.brief("offline").records
    denied = book.brief("pytest")
    assert denied.payload == "" and not denied.records
    assert denied.excluded[A] == denied.excluded[D] == "dependency_conflict"
    require(book, A, D)
    assert not book.brief("offline").records
    assert handoff.plan(book, {A: 1}).reason == "dependency_conflict"
    with pytest.raises(GraphError, match="dependency_conflict"):
        handoff.compose(book, "tests", {A: 1, D: 1}, expected=0)


def test_reranking_does_not_assign_previous_score_to_newly_relinked_fact(book, monkeypatch):
    require(book)
    original = store.rank

    def interleave(*args, **kwargs):
        hits = original(*args, **kwargs)
        book.write(B, "other fact", expected=1)
        require(book, target_rev=2, expected=1)
        return hits

    monkeypatch.setattr(store, "rank", interleave)
    result = book.brief("offline container")
    assert not result.records and not result.payload
    assert result.excluded[A] == "dependency_changed"


def test_expiry_after_materializing_another_group_and_mlx_recheck(book, monkeypatch):
    independent = book.brief("offline")
    require(book)
    with pytest.raises(GraphError, match="dependency_required"):
        assembly.verify_independent(book, independent.records)
    original = book._status

    def check(row):
        state = original(row)
        if row["name"] == B:
            book.clock = lambda: 131
        return state

    monkeypatch.setattr(book, "_status", check)
    assert not book.brief("offline").records


def test_cli_preview_approval_and_retirement_use_explicit_edge_versions(book, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(book.root))
    # CLI 使用真实时钟。将测试用期限替换为长期值后再锁边。
    book.write(B, "permanent", expected=1)

    def command(*args, code=0):
        monkeypatch.setattr(
            sys,
            "argv",
            ["reporelay", "--project", str(book.root), "--profile", "dev", "--env", "ci", *args],
        )
        if code:
            with pytest.raises(SystemExit) as exc:
                main()
            assert exc.value.code == code
        else:
            main()
        return capsys.readouterr()

    assert json.loads(command("link", "requires", A + "@1", B + "@2", "--expect", "0").out)[
        "active"
    ]
    assert len(json.loads(command("links").out)) == 1
    preview = json.loads(command("plan", "--source", A + "@1", "--json").out)
    assert preview["references"] == {A: 1, B: 2}
    args = ("compose", "tests", "--source", A + "@1", "--source", B + "@2", "--expect", "0")
    assert "graph_changed" in command(*args, code=2).err
    assert "已确认" in command(*args, "--graph-digest", preview["graph_digest"]).out
    assert "tests@1" in command("discover", "offline").out
    assert "单条选择" in command("brief", "offline", "--mlx", "unused", code=2).err
    assert not json.loads(command("unlink", "requires", A, B, "--expect", "1").out)["active"]
    assert not json.loads(command("handoff", "tests", "--json", code=1).out)["records"]


def test_local_model_loading_cannot_skip_new_dependency(book, monkeypatch, capsys):
    from paicli.relay import cli

    def load(_):
        require(book, A, C)

    async def unexpected(*_):
        pytest.fail("加载模型期间发生变更，不应将旧的单条候选送入模型")

    monkeypatch.setenv("HOME", str(book.root))
    monkeypatch.setattr(cli, "LocalReader", load)
    monkeypatch.setattr(cli, "select_result", unexpected)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "reporelay",
            "--project",
            str(book.root),
            "--profile",
            "dev",
            "--env",
            "ci",
            "brief",
            "offline",
            "--mlx",
            "unused",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2 and "dependency_required" in capsys.readouterr().err
