"""本机维护事实间的依赖和冲突。边有独立版本，撤销保留墓碑。"""

from __future__ import annotations

import re
import sqlite3

from . import lifecycle
from .graph_types import Edge, GraphError, Kind, Reason, graph_available
from .scope import canonical
from .store import Conflict, Ledger


def _key(raw: str, environment: str) -> str:
    if not isinstance(raw, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", raw):
        raise ValueError("关系端点须为有效的稳定键")
    return canonical(raw, environment)


def _edge(row: sqlite3.Row) -> Edge:
    return Edge(
        Kind(row["kind"]),
        row["source"],
        row["target"],
        row["source_rev"],
        row["target_rev"],
        row["revision"],
        bool(row["active"]),
    )


def edges(ledger: Ledger) -> tuple[Edge, ...]:
    """包含已撤销的边，重新登记时需要其最新版本。"""
    if ledger.environment is None:
        raise ValueError("关系需要显式环境")
    with ledger.connection() as conn:
        conn.execute("BEGIN")
        if not graph_available(conn):
            return ()
        rows = conn.execute(
            "SELECT * FROM memory_edges WHERE scope=? ORDER BY kind, source, target",
            (ledger.scope,),
        )
        return tuple(_edge(row) for row in rows)


def _check_cycle(conn: sqlite3.Connection, scope: str, source: str, target: str) -> None:
    # 从终点能走回起点就会成环。UNION 只按键去重，已有坏环也能终止。
    # 不设交付深度上限。CROSS JOIN 让 SQLite 先取待查键，再按分区、种类、起点查索引。
    found = conn.execute(
        """WITH RECURSIVE reachable(name) AS (
               VALUES (?)
               UNION
               SELECT e.target FROM reachable r CROSS JOIN memory_edges e
               WHERE e.scope=? AND e.kind='requires' AND e.source=r.name AND e.active=1
           )
           SELECT 1 FROM reachable WHERE name=? LIMIT 1""",
        (target, scope, source),
    ).fetchone()
    if found:
        raise GraphError(Reason.CYCLE)


def _check_heads(
    conn: sqlite3.Connection,
    ledger: Ledger,
    source: str,
    target: str,
    versions: tuple[int, int],
) -> None:
    deadlines = []
    for key, rev in ((source, versions[0]), (target, versions[1])):
        row = lifecycle.revision(conn, ledger.scope, key)
        if row is None or row["rev"] != rev or ledger._status(row) != "current":
            raise Conflict("关系端点已变化或不可用，请重新核对")
        if row["expires"] is not None:
            deadlines.append(row["expires"])
    # 读取第二份依据的过程中，第一项可能刚好过期。
    if deadlines and min(deadlines) <= ledger.clock():
        raise Conflict("关系端点已过期，请重新核对")


def _change(
    ledger: Ledger,
    kind: Kind,
    source: str,
    target: str,
    expected: int,
    versions: tuple[int, int] | None,
) -> Edge:
    if ledger.environment is None:
        raise ValueError("关系需要显式环境")
    if type(expected) is not int or not 0 <= expected < 2**63 - 1:
        raise ValueError("关系预期版本须为有效的非负整数")
    kind = Kind(kind)
    source, target = _key(source, ledger.environment), _key(target, ledger.environment)
    if source == target:
        if kind == Kind.REQUIRES:
            raise GraphError(Reason.CYCLE)
        raise ValueError("冲突关系需要两个不同的端点")
    if kind == Kind.CONFLICTS and source > target:
        source, target = target, source
        if versions is not None:
            versions = versions[::-1]

    identity = (ledger.scope, kind, source, target)
    with ledger.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not graph_available(conn):
            raise sqlite3.DatabaseError("关系表尚未初始化")
        row = conn.execute(
            "SELECT * FROM memory_edges WHERE scope=? AND kind=? AND source=? AND target=?",
            identity,
        ).fetchone()
        current = _edge(row) if row else None
        if (current.revision if current else 0) != expected:
            raise Conflict("关系版本已变化，请重新核对")

        active = versions is not None
        if versions is None:
            if current is None:
                raise ValueError("无可撤销的关系")
            # 即使事实已经删除，也可以撤销原有关系。
            versions = (current.source_rev, current.target_rev)
        else:
            if kind == Kind.REQUIRES:
                _check_cycle(conn, ledger.scope, source, target)
            _check_heads(conn, ledger, source, target, versions)

        if current is not None and current == Edge(
            kind, source, target, *versions, expected, active
        ):
            return current

        conn.execute(
            """INSERT INTO memory_edges(
                   scope, kind, source, target, source_rev, target_rev, revision, active
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(scope, kind, source, target) DO UPDATE SET
                   source_rev=excluded.source_rev, target_rev=excluded.target_rev,
                   revision=excluded.revision, active=excluded.active""",
            (*identity, *versions, expected + 1, active),
        )
        return Edge(kind, source, target, *versions, expected + 1, active)


def link(
    ledger: Ledger,
    kind: Kind,
    source: str,
    target: str,
    *,
    source_rev: int,
    target_rev: int,
    expected: int,
) -> Edge:
    """确认两个当前事实版本。冲突即使与已有依赖矛盾也必须登记。"""
    versions = (source_rev, target_rev)
    if any(type(rev) is not int or not 1 <= rev < 2**63 for rev in versions):
        raise ValueError("关系端点版本须为有效的正整数")
    return _change(ledger, kind, source, target, expected, versions)


def unlink(ledger: Ledger, kind: Kind, source: str, target: str, *, expected: int) -> Edge:
    """只比较关系版本，不要求两端事实仍存在。"""
    return _change(ledger, kind, source, target, expected, None)
