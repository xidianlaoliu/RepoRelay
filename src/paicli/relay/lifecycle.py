"""将当前建议、历史解释和人工复核候选分开。读取不改版本，不执行命令。"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Literal

from .scope import canonical

if TYPE_CHECKING:
    from .store import Ledger


def ensure_links(conn: sqlite3.Connection) -> None:
    # 给已有 v0.2 账本增加关系表。旧记录即使有 TTL，也不会被推断成临时覆盖。
    conn.execute("""CREATE TABLE IF NOT EXISTS revision_links(
        scope TEXT NOT NULL, name TEXT NOT NULL, rev INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('temporary','restored')),
        base_rev INTEGER NOT NULL CHECK(base_rev > 0 AND base_rev < rev),
        PRIMARY KEY(scope,name,rev),
        FOREIGN KEY(scope,name,rev) REFERENCES decisions(scope,name,rev) ON DELETE CASCADE,
        FOREIGN KEY(scope,name,base_rev) REFERENCES decisions(scope,name,rev) ON DELETE CASCADE
    )""")


def bind(
    conn: sqlite3.Connection,
    scope: str,
    key: str,
    rev: int,
    kind: Literal["temporary", "restored"],
    base: int,
) -> None:
    conn.execute(
        "INSERT INTO revision_links(scope, name, rev, kind, base_rev) VALUES (?,?,?,?,?)",
        (scope, key, rev, kind, base),
    )


def relation(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT kind,base_rev FROM revision_links WHERE scope=? AND name=? AND rev=?",
        (row["scope"], row["name"], row["rev"]),
    ).fetchone()


def revision(
    conn: sqlite3.Connection, scope: str, key: str, rev: int | None = None
) -> sqlite3.Row | None:
    if rev is None:
        return conn.execute(
            "SELECT * FROM decisions WHERE scope=? AND name=? ORDER BY rev DESC LIMIT 1",
            (scope, key),
        ).fetchone()
    return conn.execute(
        "SELECT * FROM decisions WHERE scope=? AND name=? AND rev=?", (scope, key, rev)
    ).fetchone()


def review_base(
    ledger: Ledger, conn: sqlite3.Connection, head: sqlite3.Row, base_rev: int, now: float
) -> tuple[str, sqlite3.Row | None]:
    """在调用方的事务内查基础版本。读时提示与提交时检查使用同一条规则。"""
    link = relation(conn, head)
    if not link or link["kind"] != "temporary":
        return "not_temporary", None
    if link["base_rev"] != base_rev or head["rev"] != base_rev + 1:
        return "base_mismatch", None
    if head["expires"] is None or now < head["expires"]:
        return "not_expired", None
    base = revision(conn, ledger.scope, head["name"], base_rev)
    if base is None:
        return "missing", None
    state = ledger._status_at(base, now)
    if state != "current":
        return state, None
    return "needs_confirmation", base


def explain(ledger: Ledger, key: str, *, revision_id: int | None = None) -> dict:
    """只读说明。默认只返元数据，指定修订才显示当时的原文。"""
    key = canonical(key, ledger.environment)
    if revision_id is not None and (type(revision_id) is not int or not 1 <= revision_id < 2**63):
        raise ValueError("请给出有效的正整数版本")
    result = {
        "purpose": "explanation_only",
        "key": key,
        "environment": ledger.environment,
        "revision": revision_id,
        "state": "missing",
    }
    with ledger.connection() as conn:
        conn.execute("BEGIN")
        head = revision(conn, ledger.scope, key)
        if head is None:
            return result
        result["latest_revision"] = head["rev"]
        row = head if revision_id is None else revision(conn, ledger.scope, key, revision_id)
        if row is None:
            return result
        now = ledger.clock()
        result.update(revision=row["rev"], created_at=row["created"], expires_at=row["expires"])
        if row["value"] is None:
            result["state"] = "deleted"
            return result

        # 两个独立事实可以同时成立。来源检查也独立保留，不能由时间推出。
        superseded = row["rev"] != head["rev"]
        expired = row["expires"] is not None and row["expires"] <= now
        source_state = ledger._source_status(row)
        rel = relation(conn, row)
        result.update(
            change=rel["kind"] if rel else "standard",
            superseded=superseded,
            expired=expired,
            source=row["evidence"] or "manual",
            source_state=source_state,
            state="superseded" if superseded else ledger._status_at(row, now, source_state),
        )
        if revision_id is not None:
            result["recorded_value"] = row["value"]
        if rel:
            result["base_revision"] = rel["base_rev"]
            if rel["kind"] == "temporary" and not superseded:
                result["review"], _ = review_base(ledger, conn, head, rel["base_rev"], now)
        return result
