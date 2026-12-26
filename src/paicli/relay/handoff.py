"""一次交接绑定多个已确认来源。只保存引用，读取时重新组装，不能返回半组。"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass

from . import lifecycle
from .graph_types import MAX_SOURCES
from .scope import canonical
from .store import Conflict, Ledger, _serialize

_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,63}")


def _normalize(ledger: Ledger, sources: dict[str, int]) -> dict[str, int]:
    if not isinstance(sources, dict) or not 2 <= len(sources) <= MAX_SOURCES:
        raise ValueError(f"交接需要 2 到 {MAX_SOURCES} 个不同来源")
    refs = {}
    for raw, rev in sources.items():
        if not isinstance(raw, str) or not _NAME.fullmatch(raw):
            raise ValueError("来源键无效")
        key = canonical(raw, ledger.environment)
        if key in refs:
            raise ValueError("来源重复，别名和规范键指向同一约定")
        if type(rev) is not int or rev < 1:
            raise ValueError("每条来源都需要明确的正整数版本号")
        refs[key] = rev
    return refs


def _binding(conn: sqlite3.Connection, ledger: Ledger, name: str) -> sqlite3.Row | None:
    if ledger.environment is None:
        raise ValueError("交接需要显式环境")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("交接名请用小写英文开头，最多 64 字符")
    return conn.execute(
        "SELECT revision, refs FROM handoffs WHERE scope=? AND name=?",
        (ledger.scope, name),
    ).fetchone()


def _materialize(
    conn: sqlite3.Connection, ledger: Ledger, refs: dict[str, int]
) -> tuple[list[dict], dict[str, str]]:
    """每个键都取当前头版本，不按历史版本回捞。与交接定义共用一个事务。"""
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
            records.append(
                {
                    "key": key,
                    "version": revision,
                    "value": row["value"],
                    "source": row["evidence"] or "manual",
                    "environment": ledger.environment,
                    **({"expires_at": row["expires"]} if row["expires"] is not None else {}),
                }
            )
    return ([] if reasons else records), reasons


def _save(ledger: Ledger, name: str, refs: dict[str, int] | None, expected: int) -> int:
    if type(expected) is not int or expected < 0:
        raise ValueError("交接预期版本必须是非负整数")
    with ledger.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _binding(conn, ledger, name)
        revision = current["revision"] if current else 0
        if expected != revision:
            raise Conflict(f"交接版本已变化，当前为 v{revision}，请重新核对")
        if refs is None:
            if current is None or current["refs"] is None:
                raise ValueError("无可撤销的交接")
            encoded = None
        else:
            _, reasons = _materialize(conn, ledger, refs)
            if reasons:
                raise Conflict("无法确认来源：" + json.dumps(reasons, ensure_ascii=False))
            encoded = json.dumps(refs, sort_keys=True)
            if current and current["refs"] == encoded:
                return revision
        conn.execute(
            """INSERT INTO handoffs(scope,name,revision,refs) VALUES (?,?,?,?)
               ON CONFLICT(scope,name) DO UPDATE SET
               revision=excluded.revision, refs=excluded.refs""",
            (ledger.scope, name, revision + 1, encoded),
        )
        return revision + 1


def compose(ledger: Ledger, name: str, sources: dict[str, int], *, expected: int) -> int:
    """确认用户明确指定的来源版本。并发更新任一来源时拒绝旧确认。"""
    return _save(ledger, name, _normalize(ledger, sources), expected)


def retire(ledger: Ledger, name: str, *, expected: int) -> int:
    """只移除组合关系。保留交接修订号，防止旧请求覆盖重建后的交接。"""
    return _save(ledger, name, None, expected)


def resolve(
    ledger: Ledger, name: str, *, budget: int = 1200, expected_revision: int | None = None
) -> dict:
    """只读快照。budget 按和 brief 相同的序列化证据字符计算，不含响应元数据。"""
    with ledger.connection() as conn:
        conn.execute("BEGIN")
        return resolve_in_snapshot(
            conn, ledger, name, budget=budget, expected_revision=expected_revision
        )


def resolve_in_snapshot(
    conn: sqlite3.Connection,
    ledger: Ledger,
    name: str,
    *,
    budget: int,
    expected_revision: int | None,
) -> dict:
    """让多组交接与会话引用共用调用方的事务，避免拼接来自不同时刻的版本。"""
    if not conn.in_transaction:
        raise ValueError("交接核对需要同一事务")
    if expected_revision is not None and (
        type(expected_revision) is not int or not 1 <= expected_revision < 2**63
    ):
        raise ValueError("指定的交接版本须为正整数")
    if type(budget) is not int or not 1 <= budget <= 6000:
        raise ValueError("交接预算须为 1–6000 字符")
    current = _binding(conn, ledger, name)
    result = {
        "name": name,
        "environment": ledger.environment,
        "revision": current["revision"] if current else 0,
        "status": "missing",
        "records": [],
        "references": {},
        "reasons": {},
    }
    if current is None or current["refs"] is None:
        return result
    # 在同一个快照里先核对交接本身。旧授权不能读取新绑定的来源集合。
    if expected_revision is not None and current["revision"] != expected_revision:
        result.update(status="blocked", reasons={"$group": "handoff_changed"})
        return result
    refs = _normalize(ledger, json.loads(current["refs"]))
    result["references"] = refs
    records, reasons = _materialize(conn, ledger, refs)
    size = len("\n".join(map(_serialize, records)))
    if size > budget:
        reasons["$group"] = "budget"
    # 文件核对和序列化都需要时间，第一条记录可能在检查最后一条时到期。
    now = ledger.clock()
    for record in records:
        if record.get("expires_at", float("inf")) <= now:
            reasons[record["key"]] = "expired"
    if reasons:
        result.update(status="blocked", reasons=reasons)
    else:
        result.update(status="ready", records=records)
    return result


@dataclass(frozen=True)
class Binding:
    """由启动进程的人设置。工具参数不能改变这三个值。"""

    name: str
    revision: int
    budget: int

    def __post_init__(self) -> None:
        if not _NAME.fullmatch(self.name):
            raise ValueError("交接名须以英文小写字母开头，最长 64 字符")
        if type(self.revision) is not int or not 1 <= self.revision < 2**63:
            raise ValueError("请指定正整数交接版本")
        if type(self.budget) is not int or not 256 <= self.budget <= 6000:
            raise ValueError("交接正文预算为 256 到 6000 个字符")

    @classmethod
    def parse(cls, value: str, budget: int) -> Binding:
        name, sep, rev = value.rpartition("@")
        if not sep or not re.fullmatch(r"[1-9][0-9]{0,18}", rev):
            raise ValueError("请用 --handoff 名称@交接版本，如 tests@2")
        return cls(name, int(rev), budget)


def blocked_reason(result: dict) -> str:
    """给外部消费者一个原因，隐藏失效组中的键、文件和新绑定。"""
    reasons = set(result["reasons"].values())
    if len(reasons) == 1:
        return reasons.pop()
    return "missing" if result["status"] == "missing" else "sources_invalid"
