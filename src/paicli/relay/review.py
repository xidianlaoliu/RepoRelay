"""授权组联合核对。模型只收到失败类别，本机诊断可查看第一个阻塞点。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .graph import first_conflict
from .graph_types import Reason
from .handoff import Binding, blocked_reason, resolve_in_snapshot
from .store import Ledger


@dataclass(frozen=True, slots=True)
class Issue:
    reason: str
    bindings: tuple[str, ...]
    keys: tuple[str, ...] = ()
    preview: tuple[str, ...] = ()


def parse_bindings(handoffs: list[str]) -> dict[str, Binding]:
    if not 1 <= len(handoffs) <= 4:
        raise ValueError("请提供 1 到 4 份交接")
    pins = {label: Binding.parse(label, 6000) for label in handoffs}
    if len({p.name for p in pins.values()}) != len(handoffs):
        raise ValueError("请勿重复指定同一交接")
    return pins


def check_groups(
    conn: sqlite3.Connection,
    ledger: Ledger,
    pins: dict[str, Binding],
    *,
    diagnose: bool = False,
) -> dict[str, dict[str, dict]] | Issue:
    """与 ask 共用核对顺序。额外的跨边查找仅供手动诊断，不读取未授权的事实值。"""
    groups = {}
    for label, pin in pins.items():
        group = resolve_in_snapshot(
            conn, ledger, pin.name, expected_revision=pin.revision, budget=pin.budget
        )
        if group["status"] != "ready":
            reason = blocked_reason(group)
            if not diagnose:
                return Issue(reason, (label,))
            refs = group["references"]
            keys = tuple(f"{k}@{refs[k]}" for k in group["reasons"] if k in refs)
            preview = ()
            if reason == Reason.CONFLICT:
                pair = first_conflict(conn, ledger.scope, refs) or ()
                keys = tuple(f"{key}@{refs[key]}" for key in pair)
            elif reason in (Reason.REQUIRED, Reason.DRIFT):
                if reason == Reason.REQUIRED:
                    keys = _missing_pair(conn, ledger.scope, refs)
                preview = (
                    "plan",
                    *(s for k, rev in refs.items() for s in ("--source", f"{k}@{rev}")),
                )
            return Issue(reason, (label,), keys, preview)
        groups[label] = {r["key"]: r for r in group["records"]}

    if len(groups) > 1:
        union = {key: row["version"] for rows in groups.values() for key, row in rows.items()}
        pair = first_conflict(conn, ledger.scope, union)
        if pair:
            involved = tuple(
                name for name, rows in groups.items() if not rows.keys().isdisjoint(pair)
            )
            keys = tuple(f"{key}@{union[key]}" for key in pair)
            return Issue(Reason.CONFLICT.value, involved, keys)
    now = ledger.clock()
    for label, rows in groups.items():
        for key, record in rows.items():
            if record.get("expires_at", float("inf")) <= now:
                return Issue("expired", (label,), (f"{key}@{record['version']}",))
    return groups


def _missing_pair(conn: sqlite3.Connection, scope: str, refs: dict[str, int]) -> tuple[str, ...]:
    marks = ",".join("?" for _ in refs)
    row = conn.execute(
        f"""SELECT source, source_rev, target, target_rev FROM memory_edges
            WHERE scope=? AND kind='requires' AND active=1
            AND source IN ({marks}) AND target NOT IN ({marks})
            ORDER BY source, target LIMIT 1""",
        (scope, *refs, *refs),
    ).fetchone()
    return (f"{row[0]}@{row[1]}", f"{row[2]}@{row[3]}") if row else ()


def diagnose(ledger: Ledger, handoffs: list[str]) -> Issue | None:
    """检查当前状态，不回放历史，不生成写操作，也不输出正文或路径。"""
    pins = parse_bindings(handoffs)
    with ledger.connection() as conn:
        conn.execute("BEGIN")
        result = check_groups(conn, ledger, pins, diagnose=True)
    return result if isinstance(result, Issue) else None
