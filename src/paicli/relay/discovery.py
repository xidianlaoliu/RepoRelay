"""用已确认的事实查找完整交接。只返回本机候选，不把命中当作外发授权。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .handoff import resolve_in_snapshot
from .retrieval import rank
from .store import Ledger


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


def _recheck(ledger: Ledger, matches: dict, budget: int, limit: int) -> list[dict]:
    """只复核实际参与排序的版本。等待后面的组时，前面的组也可能到期。"""
    checked = []
    with ledger.connection() as conn:
        conn.execute("BEGIN")
        for (name, revision), keys in matches.items():
            group = resolve_in_snapshot(
                conn, ledger, name, budget=budget, expected_revision=revision
            )
            if group["status"] != "ready" or not keys.items() <= group["references"].items():
                continue
            expiry = min(r.get("expires_at", float("inf")) for r in group["records"])
            checked.append((expiry, {"binding": f"{name}@{revision}", "matches": keys}))
    now = ledger.clock()
    return [candidate for expiry, candidate in checked if expiry > now][:limit]


def discover(
    ledger: Ledger,
    query: str,
    *,
    budget: int = 1200,
    limit: int = 4,
    model_dir: Path | None = None,
) -> dict:
    """预算按每组完整 handoff 正文计，limit 只在复核并去重后生效。"""
    if ledger.environment is None:
        raise ValueError("查找交接需要指定环境")
    if not query.strip() or type(budget) is not int or not 1 <= budget <= 6000:
        raise ValueError("问题不能为空，交接预算为 1–6000 字符")
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("候选交接数量为 1–20 组")

    try:
        documents, parents = _catalog(ledger, budget)
    except (sqlite3.Error, ValueError, RecursionError, OSError):
        return {"status": "unavailable", "candidates": []}
    if not documents:
        return {"status": "empty", "reason": "no_eligible_groups", "candidates": []}

    # 模型加载与排序不占用账本事务。按首次命中的顺序去重，避免大组仅靠条目多占优。
    matches = {}
    try:
        hits = rank(query, documents, model_dir=model_dir)
    except (sqlite3.Error, OSError, ValueError, ImportError, RuntimeError):
        # 不能把本机路径写到结果中，也不静默回退到另一种排序。
        return {"status": "unavailable", "reason": "ranking_failed", "candidates": []}
    for hit in hits:
        for name, revision, version in parents[hit.key]:
            matches.setdefault((name, revision), {})[hit.key] = version
    if not matches:
        return {"status": "empty", "reason": "no_match", "candidates": []}

    try:
        candidates = _recheck(ledger, matches, budget, limit)
    except (sqlite3.Error, ValueError, RecursionError, OSError):
        return {"status": "unavailable", "candidates": []}
    if not candidates:
        return {"status": "empty", "reason": "changed", "candidates": []}
    return {"status": "found", "candidates": candidates}
