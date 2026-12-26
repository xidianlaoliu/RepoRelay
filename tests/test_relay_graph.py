"""直接写入关系元数据，独立验证只读闭包与冲突复核。"""

import sqlite3

import pytest

from paicli.relay.graph import expand, has_conflict
from paicli.relay.graph_types import MAX_SOURCES, Closure, Edge, GraphError, Kind, Reason
from paicli.relay.store import Ledger


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "relay.db", tmp_path, "local")


@pytest.fixture
def snapshot(ledger):
    with ledger.connection() as conn:
        conn.execute("BEGIN")
        yield conn, ledger.scope


def _edge(
    conn, scope, source, target, src=1, dst=1, *, revision=1, active=True, kind=Kind.REQUIRES
):
    edge = Edge(kind, source, target, src, dst, revision, active)
    conn.execute(
        """INSERT INTO memory_edges
           (scope, kind, source, target, source_rev, target_rev, revision, active)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (scope, kind, source, target, src, dst, revision, active),
    )
    return edge


def _reject(reason):
    return pytest.raises(GraphError, match=f"^{reason.value}$")


def test_diamond_expands_each_source_once_and_sorts_independently_of_root_order(snapshot):
    conn, scope = snapshot
    zb = _edge(conn, scope, "z", "b", 2, 3)
    za = _edge(conn, scope, "z", "a", 2, 4)
    bd = _edge(conn, scope, "b", "d", 3, 5)
    ad = _edge(conn, scope, "a", "d", 4, 5, revision=7)
    dc = _edge(conn, scope, "d", "c", 5, 6)
    _edge(conn, scope, "d", "old", active=False)
    _edge(conn, scope, "outside", "z")
    _edge(conn, scope, "a", "z", kind=Kind.CONFLICTS, active=False)

    sql = []
    conn.set_trace_callback(sql.append)
    result = expand(conn, scope, {"z": 2, "y": 1})
    assert result == Closure(
        (("a", 4), ("b", 3), ("c", 6), ("d", 5), ("y", 1), ("z", 2)),
        (ad, bd, dc, za, zb),
    )
    assert sum("FROM memory_edges" in query and "'requires'" in query for query in sql) == 6
    assert all("decisions" not in query for query in sql)
    assert expand(conn, scope, {"y": 1, "z": 2}) == result
    assert expand(conn, scope, dict(result.refs), authorized_only=True) == result
    assert conn.in_transaction


def test_unapproved_endpoint_is_rejected_before_following_it(snapshot):
    conn, scope = snapshot
    _edge(conn, scope, "public", "private")
    _edge(conn, scope, "private", "hidden", src=2)
    sql = []
    conn.set_trace_callback(sql.append)
    with _reject(Reason.REQUIRED) as error:
        expand(conn, scope, {"public": 1}, authorized_only=True)
    assert error.value.reason == Reason.REQUIRED
    assert sum("FROM memory_edges" in query for query in sql) == 1
    assert all("'private'" not in query and "'hidden'" not in query for query in sql)
    with _reject(Reason.STALE):
        expand(conn, scope, {"public": 1})


@pytest.mark.parametrize("roots", [{"a": 2}, {"a": 1, "c": 2}, {"a": 1, "b": 1}])
def test_endpoint_versions_must_agree_with_roots_and_all_paths(snapshot, roots):
    conn, scope = snapshot
    _edge(conn, scope, "a", "c")
    _edge(conn, scope, "b", "c", dst=2)
    with _reject(Reason.STALE):
        expand(conn, scope, roots)


def test_cycle_in_stored_graph_is_rejected_without_exposing_path(snapshot):
    conn, scope = snapshot
    _edge(conn, scope, "a", "b")
    _edge(conn, scope, "b", "c")
    _edge(conn, scope, "c", "a")
    with _reject(Reason.CYCLE):
        expand(conn, scope, {"a": 1})


def test_conflict_is_symmetric_survives_revision_changes_and_is_scope_local(snapshot, ledger):
    conn, scope = snapshot
    other = Ledger(ledger.db, ledger.root, "other", read_only=True).scope
    _edge(conn, scope, "a", "b", kind=Kind.CONFLICTS)
    _edge(conn, scope, "c", "b", dst=9)
    assert has_conflict(conn, scope, ["b", "a", "a"])
    assert has_conflict(conn, scope, ["a", "b"])
    assert not has_conflict(conn, scope, ["a", "c"])
    assert not has_conflict(conn, scope, ["b", "c"])
    assert not has_conflict(conn, other, ["a", "b"])
    assert expand(conn, other, {"a": 2, "c": 1}) == Closure((("a", 2), ("c", 1)), ())
    with _reject(Reason.CONFLICT):
        expand(conn, scope, {"a": 2, "c": 1})
    with _reject(Reason.CONFLICT):
        expand(conn, scope, {"a": 2, "b": 9}, authorized_only=True)


def test_fanout_limit_counts_root_and_never_truncates(snapshot):
    conn, scope = snapshot
    for i in range(MAX_SOURCES - 1):
        _edge(conn, scope, "root", f"item{i}")
    accepted = expand(conn, scope, {"root": 1})
    assert len(accepted.refs) == MAX_SOURCES
    assert expand(conn, scope, dict(accepted.refs), authorized_only=True) == accepted
    for i in range(MAX_SOURCES - 1, MAX_SOURCES + 5):
        _edge(conn, scope, "root", f"item{i}")
    sql = []
    conn.set_trace_callback(sql.append)
    with _reject(Reason.LIMIT):
        expand(conn, scope, {"root": 1})
    assert any(f"LIMIT {MAX_SOURCES}" in query for query in sql)
    with _reject(Reason.REQUIRED):
        expand(conn, scope, dict(accepted.refs), authorized_only=True)


@pytest.mark.parametrize("legacy", [False, True])
def test_read_only_snapshot_validates_inputs_even_without_graph(tmp_path, legacy):
    path = tmp_path / "relay.db"
    if legacy:
        # 两个图结构均不存在。只读 Ledger 不得尝试迁移。
        sqlite3.connect(path).close()
    else:
        Ledger(path, tmp_path, "local")
    ledger = Ledger(path, tmp_path, "local", read_only=True)
    scope = ledger.scope
    with ledger.connection() as conn:
        with pytest.raises(ValueError):
            expand(conn, scope, {})
        with pytest.raises(ValueError):
            has_conflict(conn, scope, [])
        assert not conn.in_transaction
        conn.execute("BEGIN")
        assert expand(conn, scope, {}) == Closure((), ())
        assert expand(conn, scope, {"z": 2, "a": 1}) == Closure((("a", 1), ("z", 2)), ())
        assert not has_conflict(conn, scope, [])
        for rev in (0, -1, True, 1.0, "1", 2**63):
            with pytest.raises(ValueError):
                expand(conn, scope, {"a": rev})
        for key in ("", "A", "../path", "a" * 65, None):
            with pytest.raises(ValueError):
                expand(conn, scope, {key: 1})
            with pytest.raises(ValueError):
                has_conflict(conn, scope, [key])
        with _reject(Reason.LIMIT):
            expand(conn, scope, {f"x{i}": 1 for i in range(MAX_SOURCES + 1)})
        keys = [f"x{i}" for i in range(4 * MAX_SOURCES)]
        assert not has_conflict(conn, scope, keys * 2)
        with _reject(Reason.LIMIT):
            has_conflict(conn, scope, [*keys, "extra"])
        assert conn.in_transaction
