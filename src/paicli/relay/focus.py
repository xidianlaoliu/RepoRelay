"""会话只保留最近引用。再次使用前，调用方须按当前授权重新核对整组交接。"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass

from .handoff import _NAME
from .store import Conflict, Ledger

_REF = re.compile(_NAME.pattern + r"@([1-9][0-9]{0,18})/" + _NAME.pattern)


@dataclass(frozen=True)
class Focus:
    revision: int = 0
    refs: tuple[str, ...] = ()


def _validate(refs: tuple[str, ...]) -> None:
    if not isinstance(refs, tuple) or len(refs) > 64:
        raise ValueError("会话最多保留 64 条引用")
    for ref in refs:
        match = _REF.fullmatch(ref) if isinstance(ref, str) else None
        if not match or int(match[1]) >= 2**63:
            raise ValueError("会话引用格式无效，应为 tests@1/test.command")


def load(conn: sqlite3.Connection, scope: str, session: str) -> Focus:
    """旧账本可以只读打开。没有会话表或记录时，版本从零开始。"""
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", session):
        raise ValueError("会话名限 1 到 64 位英文字母、数字、点、下划线或连字符")
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_focus'"
    ).fetchone():
        return Focus()
    row = conn.execute(
        "SELECT revision,refs FROM session_focus WHERE scope=? AND session=?", (scope, session)
    ).fetchone()
    if row is None:
        return Focus()
    revision, raw = row
    if type(revision) is not int or not 1 <= revision < 2**63 or not isinstance(raw, str):
        raise ValueError("会话记录损坏")
    try:
        refs = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("会话引用损坏") from None
    if not isinstance(refs, list):
        raise ValueError("会话引用损坏")
    result = Focus(revision, tuple(refs))
    _validate(result.refs)
    return result


def save(
    conn: sqlite3.Connection, scope: str, session: str, *, expected: int, refs: tuple[str, ...]
) -> Focus:
    """由调用方开启 BEGIN IMMEDIATE，使最终核对与写入共享同一事务。"""
    if not conn.in_transaction:
        raise ValueError("保存会话需要调用方先开启写事务")
    if type(expected) is not int or not 0 <= expected < 2**63:
        raise ValueError("会话预期版本无效")
    _validate(refs)
    if load(conn, scope, session).revision != expected:
        raise Conflict("会话已更新或清空，请重新提问")
    return _replace(conn, scope, session, Focus(expected + 1, refs))


def _replace(conn: sqlite3.Connection, scope: str, session: str, state: Focus) -> Focus:
    if state.revision >= 2**63:
        raise ValueError("会话版本已达上限")
    if state.revision == 1:
        conn.execute("""CREATE TABLE IF NOT EXISTS session_focus(
            scope TEXT NOT NULL, session TEXT NOT NULL, revision INTEGER NOT NULL,
            refs TEXT NOT NULL, PRIMARY KEY(scope,session))""")
    conn.execute(
        """INSERT INTO session_focus(scope,session,revision,refs) VALUES (?,?,?,?)
           ON CONFLICT(scope,session) DO UPDATE SET
           revision=excluded.revision, refs=excluded.refs""",
        (scope, session, state.revision, json.dumps(state.refs)),
    )
    return state


def clear(ledger: Ledger, session: str) -> Focus:
    """即使尚无记录也推进版本，阻止清空前发出的首轮请求写回。"""
    with ledger.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = load(conn, ledger.scope, session)
        return _replace(conn, ledger.scope, session, Focus(current.revision + 1))
