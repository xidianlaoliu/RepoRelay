"""同一分区内的关系契约。闭包只携带版本和关系，不携带正文或外发权限。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from enum import StrEnum

MAX_SOURCES = 16


class Kind(StrEnum):
    REQUIRES = "requires"
    CONFLICTS = "conflicts_with"


class Reason(StrEnum):
    REQUIRED = "dependency_required"
    STALE = "dependency_changed"
    CONFLICT = "dependency_conflict"
    LIMIT = "dependency_limit"
    CYCLE = "dependency_cycle"
    DRIFT = "graph_changed"


class GraphError(ValueError):
    def __init__(self, reason: Reason):
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Edge:
    kind: Kind
    source: str
    target: str
    source_rev: int
    target_rev: int
    revision: int
    active: bool


@dataclass(frozen=True, slots=True)
class Closure:
    refs: tuple[tuple[str, int], ...]
    requirements: tuple[Edge, ...]

    @property
    def digest(self) -> str:
        """只锁定相关的有效依赖。无依赖的旧交接沿用空串。"""
        if not self.requirements:
            return ""
        rows = sorted(
            (e.source, e.target, e.source_rev, e.target_rev, e.revision) for e in self.requirements
        )
        return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def graph_available(conn: sqlite3.Connection) -> bool:
    """只读连接可打开旧库。迁移仅完成一半时禁止按空图交付。"""
    edges = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_edges'"
    ).fetchone()
    column = any(row[1] == "graph_digest" for row in conn.execute("PRAGMA table_info(handoffs)"))
    if bool(edges) != column:
        raise sqlite3.DatabaseError("关系表与交接版本不一致")
    return column
