"""在调用方的账本快照内复核依赖和冲突。只读取关系，不读取事实正文。"""

from __future__ import annotations

import re
import sqlite3
from collections import deque
from collections.abc import Collection, Mapping
from graphlib import CycleError, TopologicalSorter

from .graph_types import MAX_SOURCES, Closure, Edge, GraphError, Kind, Reason, graph_available


def _checked_keys(conn: sqlite3.Connection, keys: Collection[str], limit: int) -> set[str]:
    if not conn.in_transaction or conn.row_factory is not sqlite3.Row:
        raise ValueError("需要已开启事务且使用 sqlite3.Row 的账本连接")
    if isinstance(keys, str):
        raise ValueError("需要稳定键集合")
    result = set()
    for key in keys:
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", key):
            raise ValueError("需要小写稳定键")
        result.add(key)
        if len(result) > limit:
            raise GraphError(Reason.LIMIT)
    return result


def _conflicts(
    conn: sqlite3.Connection, scope: str, keys: Collection[str]
) -> tuple[str, str] | None:
    if len(keys) < 2:
        return None
    marks = ",".join("?" for _ in keys)
    # 禁止关系只保存一次。两端都在集合里即生效，不随事实换版解除。
    row = conn.execute(
        f"""SELECT source, target FROM memory_edges WHERE scope=? AND kind=? AND active=1
            AND source IN ({marks}) AND target IN ({marks}) ORDER BY source, target LIMIT 1""",
        (scope, Kind.CONFLICTS, *keys, *keys),
    ).fetchone()
    return (row["source"], row["target"]) if row else None


def first_conflict(
    conn: sqlite3.Connection, scope: str, keys: Collection[str]
) -> tuple[str, str] | None:
    """返回第一个冲突对。只允许本机维护者查看具体端点。"""
    unique = _checked_keys(conn, keys, 4 * MAX_SOURCES)
    return _conflicts(conn, scope, unique) if graph_available(conn) else None


def has_conflict(conn: sqlite3.Connection, scope: str, keys: Collection[str]) -> bool:
    """复核至多四组交接的并集，包括跨组冲突。"""
    return first_conflict(conn, scope, keys) is not None


def expand(
    conn: sqlite3.Connection,
    scope: str,
    roots: Mapping[str, int],
    *,
    authorized_only: bool = False,
) -> Closure:
    """本机预览可补齐依赖。交付时只在已批准的键和版本内复核。"""
    keys = _checked_keys(conn, roots, MAX_SOURCES)
    if any(type(rev) is not int or not 0 < rev < 2**63 for rev in roots.values()):
        raise ValueError("需要有效的正整数版本")
    if not graph_available(conn):
        return Closure(tuple(sorted(roots.items())), ())

    refs = dict(roots)
    pending = deque(sorted(keys))
    graph = TopologicalSorter()
    requirements = []
    while pending:
        source = pending.popleft()
        # 禁止自环，同一起点的目标唯一。第 16 条出边必然让闭包超过 16 项。
        rows = conn.execute(
            """SELECT target, source_rev, target_rev, revision FROM memory_edges
               WHERE scope=? AND kind=? AND source=? AND active=1 ORDER BY target LIMIT ?""",
            (scope, Kind.REQUIRES, source, MAX_SOURCES),
        )
        for row in rows:
            target = row["target"]
            if target not in refs:
                if authorized_only:
                    raise GraphError(Reason.REQUIRED)
                if len(refs) == MAX_SOURCES:
                    raise GraphError(Reason.LIMIT)
                refs[target] = row["target_rev"]
                pending.append(target)
            if row["source_rev"] != refs[source] or row["target_rev"] != refs[target]:
                raise GraphError(Reason.STALE)
            graph.add(source, target)
            requirements.append(
                Edge(
                    Kind.REQUIRES, source, target, refs[source], refs[target], row["revision"], True
                )
            )

    try:
        graph.prepare()
    except CycleError:
        raise GraphError(Reason.CYCLE) from None
    if _conflicts(conn, scope, refs):
        raise GraphError(Reason.CONFLICT)
    requirements.sort(key=lambda edge: (edge.source, edge.target))
    return Closure(tuple(sorted(refs.items())), tuple(requirements))
