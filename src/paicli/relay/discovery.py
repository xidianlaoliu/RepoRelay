"""用已确认的事实查找完整交接。只返回本机候选，不把命中当作外发授权。"""

from __future__ import annotations

import sqlite3
from collections import deque
from pathlib import Path

from .handoff import resolve_in_snapshot
from .retrieval import rank
from .store import Ledger

_Group = tuple[str, int]
_Matches = dict[_Group, dict[str, int]]


def _catalog(ledger: Ledger, budget: int):
    """同一事实可能属于多个交接，只检索一次，保留每个交接的原修订。"""
    documents = {}
    parents = {}
    with ledger.connection() as conn:
        conn.execute("BEGIN")
        rows = conn.execute(
            """SELECT name,revision FROM handoffs
               WHERE scope=? AND refs IS NOT NULL ORDER BY name""",
            (ledger.scope,),
        )
        for name, revision in rows:
            group = resolve_in_snapshot(
                conn, ledger, name, budget=budget, expected_revision=revision
            )
            if group["status"] != "ready":
                continue
            for record in group["records"]:
                key = record["key"]
                documents[key] = f"{key} {record['value']}"
                parents.setdefault(key, []).append((name, revision, record["version"]))
    return documents, parents


def _recheck(ledger: Ledger, matches: _Matches, budget: int) -> set[_Group]:
    """只复核实际参与排序的版本。等待后面的组时，前面的组也可能到期。"""
    checked = {}
    with ledger.connection() as conn:
        conn.execute("BEGIN")
        for (name, revision), keys in matches.items():
            group = resolve_in_snapshot(
                conn, ledger, name, budget=budget, expected_revision=revision
            )
            if group["status"] != "ready" or not keys.items() <= group["references"].items():
                continue
            checked[name, revision] = min(
                r.get("expires_at", float("inf")) for r in group["records"]
            )
    now = ledger.clock()
    return {key for key, expiry in checked.items() if expiry > now}


def _choose(
    original: _Matches, questions: list[_Matches], valid: set[_Group], limit: int
) -> dict[_Group, str]:
    """每问轮流取一个新组。原题独有的组单独排队，避免和子问重复占名额。"""
    covered = {key for hits in questions for key in hits}
    queues = deque(iter(hits) for hits in questions)
    queues.append(key for key in original if key not in covered)
    selected = {}
    while queues and len(selected) < limit:
        queue = queues.popleft()
        for key in queue:
            if key in valid and key not in selected:
                selected[key] = f"{key[0]}@{key[1]}"
                queues.append(queue)
                break
    return selected


def _part(index: int, hits: _Matches, valid: set[_Group], selected: dict[_Group, str]) -> dict:
    """只展示本问命中且可交付的键。命中不代表证据足以回答问题。"""
    shown = {binding: hits[key] for key, binding in selected.items() if key in hits}
    if shown:
        status = "matched"
    elif not hits:
        status = "no_match"
    elif valid.isdisjoint(hits):
        status = "changed"
    else:
        status = "limited"
    return {"id": f"q{index}", "status": status, "matches": shown}


def _empty(parts: tuple[str, ...], status: str, reason: str | None = None) -> dict:
    result = {"status": status, "candidates": []}
    if reason:
        result["reason"] = reason
    if parts:
        part_status = reason if status == "empty" else "unavailable"
        result["parts"] = [
            {"id": f"q{i}", "status": part_status, "matches": {}} for i in range(1, len(parts) + 1)
        ]
    return result


def discover(
    ledger: Ledger,
    query: str,
    *,
    budget: int = 1200,
    limit: int = 4,
    model_dir: Path | None = None,
    parts: tuple[str, ...] = (),
) -> dict:
    """预算按每组完整 handoff 正文计，limit 只在复核并去重后生效。"""
    if ledger.environment is None:
        raise ValueError("查找交接需要指定环境")
    if not query.strip() or type(budget) is not int or not 1 <= budget <= 6000:
        raise ValueError("问题不能为空，交接预算为 1–6000 字符")
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("候选交接数量为 1–20 组")
    if (
        not isinstance(parts, tuple)
        or len(parts) > 4
        or any(not isinstance(p, str) or not p.strip() for p in parts)
    ):
        raise ValueError("最多支持四个非空子问")

    try:
        documents, parents = _catalog(ledger, budget)
    except (sqlite3.Error, ValueError, RecursionError, OSError):
        return _empty(parts, "unavailable")
    if not documents:
        return _empty(parts, "empty", "no_eligible_groups")

    # 只读事务已结束。每种问法独立排序，同一文本只算一次，保留各自的命中关系。
    ranked: dict[str, _Matches] = {}
    matches: _Matches = {}
    for text in dict.fromkeys((query, *parts)):
        try:
            hits = rank(text, documents, model_dir=model_dir)
        except (sqlite3.Error, OSError, ValueError, ImportError, RuntimeError):
            # 一路失败就丢弃本轮所有候选，不把模型路径、查询或异常正文写入结果。
            return _empty(parts, "unavailable", "ranking_failed")
        ranked[text] = {}
        for hit in hits:
            for name, revision, version in parents[hit.key]:
                key = (name, revision)
                ranked[text].setdefault(key, {})[hit.key] = version
                matches.setdefault(key, {})[hit.key] = version
    if not matches:
        return _empty(parts, "empty", "no_match")

    try:
        valid = _recheck(ledger, matches, budget)
    except (sqlite3.Error, ValueError, RecursionError, OSError):
        return _empty(parts, "unavailable")
    questions = [ranked[p] for p in dict.fromkeys(parts)]
    selected = _choose(ranked[query], questions, valid, limit)
    candidates = [{"binding": name, "matches": matches[key]} for key, name in selected.items()]
    result = {"status": "found", "candidates": candidates}
    if not candidates:
        result.update(status="empty", reason="changed")
    if parts:
        result["parts"] = [_part(i, ranked[p], valid, selected) for i, p in enumerate(parts, 1)]
    return result
