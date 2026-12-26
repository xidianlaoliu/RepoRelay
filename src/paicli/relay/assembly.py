"""把已确认的引用装配成上下文。调用方持有 SQLite 快照，排序和网络等待留在事务外。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import graph, lifecycle
from .graph_types import GraphError, Reason
from .retrieval import Hit

if TYPE_CHECKING:
    from .store import Ledger


@dataclass(frozen=True)
class Brief:
    records: list[dict]
    excluded: dict[str, str]
    payload: str


def serialize(row: dict) -> str:
    return (
        json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        .replace("<", r"\u003c")
        .replace(">", r"\u003e")
    )


def materialize(
    conn: sqlite3.Connection, ledger: Ledger, refs: Mapping[str, int]
) -> tuple[list[dict], dict[str, str]]:
    """只读取同一快照的当前头版本。任何一项无效都不交付正文。"""
    if not conn.in_transaction:
        raise ValueError("取证需要调用方先开启事务")
    records = []
    reasons = {}
    for key, revision in refs.items():
        row = lifecycle.revision(conn, ledger.scope, key)
        state = ledger._status(row) if row else "missing"
        if state != "current":
            reasons[key] = state
        elif row["rev"] != revision:
            reasons[key] = "version_changed"
        else:
            record = {
                "key": key,
                "version": revision,
                "value": row["value"],
                "source": row["evidence"] or "manual",
            }
            if ledger.environment is not None:
                record["environment"] = ledger.environment
            if row["expires"] is not None:
                record["expires_at"] = row["expires"]
            records.append(record)
    return ([] if reasons else records), reasons


def expired(records: list[dict], now: float) -> dict[str, str]:
    """核对最后一项时，第一项可能已经到期。"""
    return {r["key"]: "expired" for r in records if r.get("expires_at", float("inf")) <= now}


def verify_independent(ledger: Ledger, records: list[dict]) -> None:
    """单条选择器只能展示独立事实。推理之后防止新关系或事实变更被忽略。"""
    refs = {r["key"]: r["version"] for r in records}
    with ledger.connection() as conn:
        conn.execute("BEGIN")
        if graph.has_conflict(conn, ledger.scope, refs):
            raise GraphError(Reason.CONFLICT)
        for key, version in refs.items():
            graph.expand(conn, ledger.scope, {key: version}, authorized_only=True)
        latest, reasons = materialize(conn, ledger, refs)
        if reasons or expired(latest, ledger.clock()):
            raise ValueError("推理期间依据已变化，请重新查询")


def assemble_brief(
    conn: sqlite3.Connection,
    ledger: Ledger,
    hits: list[Hit],
    revisions: dict[str, int],
    excluded: dict[str, str],
    *,
    limit: int,
    budget: int,
) -> Brief:
    """先尝试整包，再占用名额。两个候选包彼此冲突时不按检索分数裁决业务规则。"""
    selected: dict[str, dict] = {}
    required_by: dict[str, list[str]] = {}
    lines: list[str] = []
    ranks = {hit.key: hit for hit in hits}
    for hit in hits:
        key = hit.key
        if key in selected:
            continue
        if len(selected) >= limit:
            excluded[key] = "top_k"
            continue
        try:
            group = graph.expand(conn, ledger.scope, {key: revisions[key]})
        except GraphError as exc:
            excluded[key] = exc.reason.value
            continue
        refs = dict(group.refs)
        # 排序后换版并重新连边，也不能把旧排名贴到新事实。
        if any(revisions.get(k) != rev for k, rev in group.refs):
            excluded[key] = Reason.STALE.value
            continue
        # 根放在前面。已选中的共享条件只计一次。
        missing = {key: refs[key]}
        missing.update((k, rev) for k, rev in group.refs if k not in selected)
        if len(selected) + len(missing) > limit:
            excluded[key] = "top_k"
            continue
        records, reasons = materialize(conn, ledger, missing)
        if reasons:
            excluded.update(reasons)
            excluded.setdefault(key, Reason.STALE.value)
            continue
        pending = list(map(serialize, records))
        if len("\n".join([*lines, *pending])) > budget:
            excluded[key] = "budget"
            continue
        if selected and graph.has_conflict(conn, ledger.scope, selected.keys() | refs.keys()):
            excluded.update(dict.fromkeys(selected.keys() | refs.keys(), Reason.CONFLICT.value))
            return Brief([], excluded, "")
        lines.extend(pending)
        selected.update((r["key"], r) for r in records)
        for edge in group.requirements:
            required_by.setdefault(edge.target, []).append(edge.source)

    invalid = expired(list(selected.values()), ledger.clock())
    if invalid:
        excluded.update(dict.fromkeys(selected, Reason.STALE.value))
        excluded.update(invalid)
        return Brief([], excluded, "")
    for key, record in selected.items():
        excluded.pop(key, None)
        hit = ranks.get(key)
        record.update(
            lexical_rank=hit.lexical_rank if hit else None,
            semantic_rank=hit.semantic_rank if hit else None,
            score=round(hit.score, 6) if hit else None,
        )
        if key in required_by:
            record["required_by"] = sorted(set(required_by[key]))
    return Brief(list(selected.values()), excluded, "\n".join(lines))
