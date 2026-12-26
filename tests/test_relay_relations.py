"""关系独立版本、端点时效和并发查环。只用临时 SQLite 账本。"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from paicli.relay.graph_types import Edge, GraphError, Kind, Reason
from paicli.relay.relations import edges, link, unlink
from paicli.relay.store import Conflict, Ledger

A, B = "custom.a", "custom.b"
COMMAND, ALIAS = "test.command", "ci.test.command"
REQUIRES, CONFLICTS = Kind.REQUIRES, Kind.CONFLICTS


@pytest.fixture
def book(tmp_path):
    ledger = Ledger(tmp_path / "db", tmp_path, "dev", environment="ci", clock=lambda: 100)
    for key in (A, B, COMMAND):
        ledger.write(key, key, expected=0)
    return ledger


def require(book, source=A, target=B, *, expected=0):
    return link(book, REQUIRES, source, target, source_rev=1, target_rev=1, expected=expected)


def test_symmetric_conflict_swaps_versions_but_dependency_keeps_direction(book):
    book.write(COMMAND, "pytest -q", expected=1)
    dependency = link(book, REQUIRES, ALIAS, A, source_rev=2, target_rev=1, expected=0)
    assert dependency == Edge(REQUIRES, COMMAND, A, 2, 1, 1, True)
    conflict = link(book, CONFLICTS, ALIAS, A, source_rev=2, target_rev=1, expected=0)
    assert conflict == Edge(CONFLICTS, A, COMMAND, 1, 2, 1, True)
    assert link(book, CONFLICTS, A, COMMAND, source_rev=1, target_rev=2, expected=1) == conflict
    with pytest.raises(Conflict):
        link(book, CONFLICTS, A, COMMAND, source_rev=1, target_rev=2, expected=0)
    assert edges(book) == (conflict, dependency)
    book.write(COMMAND, "pytest -x", expected=2)
    assert edges(book) == (conflict, dependency)
    removed = unlink(book, CONFLICTS, ALIAS, A, expected=1)
    assert removed == Edge(CONFLICTS, A, COMMAND, 1, 2, 2, False)
    assert edges(book) == (removed, dependency)


def test_version_check_precedes_noop_and_tombstone_blocks_old_retries(book):
    with pytest.raises(ValueError):
        unlink(book, REQUIRES, A, B, expected=0)
    original = require(book)
    assert require(book, expected=1) == original
    with pytest.raises(Conflict):
        require(book)
    book.write(B, "new", expected=1)
    with pytest.raises(Conflict):
        require(book, expected=1)
    renewed = link(book, REQUIRES, A, B, source_rev=1, target_rev=2, expected=1)
    assert renewed == Edge(REQUIRES, A, B, 1, 2, 2, True)

    book.write(A, None, expected=1)
    with pytest.raises(Conflict):
        link(book, REQUIRES, A, B, source_rev=2, target_rev=2, expected=2)
    assert edges(book) == (renewed,)
    removed = unlink(book, REQUIRES, A, B, expected=2)
    assert removed == Edge(REQUIRES, A, B, 1, 2, 3, False)
    assert unlink(book, REQUIRES, A, B, expected=3) == removed
    book.write(A, "rebuilt", expected=2)
    for old in (0, 1, 2):
        with pytest.raises(Conflict):
            link(book, REQUIRES, A, B, source_rev=3, target_rev=2, expected=old)
    active = link(book, REQUIRES, A, B, source_rev=3, target_rev=2, expected=3)
    assert active == Edge(REQUIRES, A, B, 3, 2, 4, True)
    with pytest.raises(Conflict):
        unlink(book, REQUIRES, A, B, expected=3)
    assert edges(book) == (active,)


def test_expiry_during_review_and_changed_evidence_reject_even_noop(book):
    path = book.root / "policy.md"
    path.write_text("original")
    book.write(A, "temporary", expected=1, ttl=5)
    book.write(B, "policy", expected=1, evidence=path.name)

    def confirm(expected):
        return link(book, REQUIRES, A, B, source_rev=2, target_rev=2, expected=expected)

    times = iter([104, 104, 105])
    book.clock = lambda: next(times)
    with pytest.raises(Conflict):
        confirm(0)
    assert not edges(book)
    book.clock = lambda: 104
    edge = confirm(0)
    path.write_text("different")
    with pytest.raises(Conflict):
        confirm(1)
    path.unlink()
    with pytest.raises(Conflict):
        confirm(1)
    path.write_text("original")
    book.clock = lambda: 105
    with pytest.raises(Conflict):
        confirm(1)
    assert edges(book) == (edge,)
    assert not unlink(book, REQUIRES, A, B, expected=1).active


def test_scope_isolates_both_heads_and_cycle_checks(book):
    original = require(book)
    another = book.root / "subproject"
    another.mkdir()
    for other in (
        Ledger(book.db, book.root, "dev", environment="local"),
        Ledger(book.db, book.root, "peer", environment="ci"),
        Ledger(book.db, another, "dev", environment="ci"),
    ):
        assert not edges(other)
        other.write(A, "local", expected=0)
        with pytest.raises(Conflict):
            require(other)
        other.write(B, "local", expected=0)
        assert require(other, B, A).revision == 1
        with pytest.raises(Conflict):
            unlink(other, REQUIRES, A, B, expected=1)
    assert edges(book) == (original,)


def test_explicit_environment_and_valid_keys(book):
    legacy = Ledger(book.db, book.root, "dev")
    with pytest.raises(ValueError, match="环境"):
        edges(legacy)
    with pytest.raises(ValueError, match="环境"):
        require(legacy)
    with pytest.raises(ValueError, match="环境"):
        unlink(legacy, REQUIRES, A, B, expected=0)
    for bad in (None, 1, [], "custom.", "custom.X", "custom." + "a" * 58, "local.test.command"):
        with pytest.raises(ValueError):
            require(book, bad, B)
        with pytest.raises(ValueError):
            unlink(book, REQUIRES, A, bad, expected=0)
    with pytest.raises(GraphError) as exc:
        require(book, ALIAS, COMMAND)
    assert exc.value.reason == Reason.CYCLE
    with pytest.raises(ValueError):
        link(book, CONFLICTS, COMMAND, ALIAS, source_rev=1, target_rev=1, expected=0)
    with pytest.raises(ValueError):
        link(book, "unknown", A, B, source_rev=1, target_rev=1, expected=0)
    assert edges(book) == ()


def test_revisions_are_bounded_integers_not_bools(book):
    for bad in (None, "1", True, False, 1.0, -1, 2**63):
        with pytest.raises(ValueError, match="预期版本"):
            require(book, expected=bad)
        with pytest.raises(ValueError, match="预期版本"):
            unlink(book, REQUIRES, A, B, expected=bad)
        with pytest.raises(ValueError, match="端点版本"):
            link(book, REQUIRES, A, B, source_rev=bad, target_rev=1, expected=0)
        with pytest.raises(ValueError, match="端点版本"):
            link(book, REQUIRES, A, B, source_rev=1, target_rev=bad, expected=0)
    with pytest.raises(ValueError, match="端点版本"):
        link(book, REQUIRES, A, B, source_rev=0, target_rev=1, expected=0)
    with pytest.raises(ValueError, match="预期版本"):
        require(book, expected=2**63 - 1)
    assert not edges(book)


def test_long_cycle_across_stale_pins_then_break_chain(book):
    # 在交付上限和 Python 默认递归深度之外，仍须完整查环。
    keys = [A, *(f"custom.node{i}" for i in range(1024)), B]
    with book.connection() as conn:
        conn.executemany(
            """INSERT INTO decisions(scope, name, rev, value, created) VALUES (?, ?, 1, 'v', 0)""",
            [(book.scope, key) for key in keys[1:-1]],
        )
        conn.executemany(
            """INSERT INTO memory_edges(scope, kind, source, target, source_rev, target_rev,
                                        revision, active)
               VALUES (?, 'requires', ?, ?, 1, 1, 1, 1)""",
            [(book.scope, x, y) for x, y in zip(keys[:-1], keys[1:], strict=True)],
        )
    book.write(keys[501], "changed", expected=1)
    with pytest.raises(GraphError) as exc:
        require(book, B, A)
    assert exc.value.reason == Reason.CYCLE and str(exc.value) == "dependency_cycle"
    assert len(edges(book)) == len(keys) - 1
    unlink(book, REQUIRES, keys[500], keys[501], expected=1)
    assert require(book, B, A).revision == 1


@pytest.mark.parametrize("reverse", [True, False])
def test_concurrent_links_cannot_overwrite_or_close_a_cycle(book, reverse):
    gate = Barrier(2)

    def register(pair):
        gate.wait(timeout=8)
        try:
            return require(book, *pair).revision
        except GraphError as exc:
            return exc.reason
        except Conflict:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = set(pool.map(register, [(A, B), (B, A) if reverse else (A, B)]))
    assert results == {1, Reason.CYCLE if reverse else "stale"}
    assert len(edges(book)) == 1


def test_read_only_snapshot_has_no_side_effects(tmp_path):
    path = tmp_path / "db"
    with closing(sqlite3.connect(path)):
        pass
    view = Ledger(path, tmp_path, "dev", environment="ci", read_only=True)
    before = path.read_bytes()
    assert edges(view) == ()
    assert path.read_bytes() == before
    writer = Ledger(path, tmp_path, "dev", environment="ci")
    writer.write(A, "a", expected=0)
    writer.write(B, "b", expected=0)
    first = require(writer)
    assert edges(view) == (first,)
    with pytest.raises(sqlite3.OperationalError):
        unlink(view, REQUIRES, A, B, expected=1)
    assert edges(view) == (first,)
