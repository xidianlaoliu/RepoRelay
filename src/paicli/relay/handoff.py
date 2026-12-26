"""一次交接绑定多个已确认来源。只保存引用，读取时重新组装，不能返回半组。"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Literal

from . import graph
from .assembly import expired, materialize, serialize
from .graph_types import MAX_SOURCES, Edge, GraphError, Reason
from .scope import canonical
from .store import Conflict, Ledger

_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,63}")


def _normalize(ledger: Ledger, sources: dict[str, int], *, minimum: int = 2) -> dict[str, int]:
    if not isinstance(sources, dict) or not minimum <= len(sources) <= MAX_SOURCES:
        raise ValueError(f"交接需要 {minimum} 到 {MAX_SOURCES} 个不同来源")
    refs = {}
    for raw, rev in sources.items():
        if not isinstance(raw, str) or not _NAME.fullmatch(raw):
            raise ValueError("来源键无效")
        key = canonical(raw, ledger.environment)
        if key in refs:
            raise ValueError("来源重复，别名和规范键指向同一约定")
        if type(rev) is not int or not 1 <= rev < 2**63:
            raise ValueError("每条来源都需要明确的正整数版本号")
        refs[key] = rev
    return refs


def _binding(conn: sqlite3.Connection, ledger: Ledger, name: str) -> sqlite3.Row | None:
    if ledger.environment is None:
        raise ValueError("交接需要显式环境")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("交接名请用小写英文开头，最多 64 字符")
    return conn.execute(
        "SELECT * FROM handoffs WHERE scope=? AND name=?",
        (ledger.scope, name),
    ).fetchone()


@dataclass(frozen=True)
class Plan:
    """本机审核视图。失败时只给固定原因，不导出半个候选包。"""

    status: Literal["ready", "blocked"]
    reason: str = ""
    references: dict[str, int] = field(default_factory=dict)
    requirements: tuple[Edge, ...] = ()
    records: list[dict] = field(default_factory=list)
    graph_digest: str = ""
    chars: int = 0


def _check_budget(budget: int) -> None:
    if type(budget) is not int or not 1 <= budget <= 6000:
        raise ValueError("交接预算须为 1–6000 字符")


def _read_records(
    conn: sqlite3.Connection, ledger: Ledger, refs: dict[str, int], budget: int
) -> tuple[list[dict], dict[str, str], int]:
    records, reasons = materialize(conn, ledger, refs)
    size = len("\n".join(map(serialize, records)))
    if size > budget:
        reasons["$group"] = "budget"
    reasons.update(expired(records, ledger.clock()))
    return ([] if reasons else records), reasons, size


def plan(ledger: Ledger, sources: dict[str, int], *, budget: int = 1200) -> Plan:
    """可由一个起点展开。只有显式 compose 才会创建交接。"""
    if ledger.environment is None:
        raise ValueError("预览交接需要显式环境")
    _check_budget(budget)
    roots = _normalize(ledger, sources, minimum=1)
    with ledger.connection() as conn:
        conn.execute("BEGIN")
        try:
            group = graph.expand(conn, ledger.scope, roots)
        except GraphError as exc:
            return Plan("blocked", reason=exc.reason.value)
        refs = dict(group.refs)
        records, reasons, size = _read_records(conn, ledger, refs, budget)
        if reasons:
            return Plan("blocked", reason=next(iter(reasons.values())))
        return Plan(
            "ready",
            references=refs,
            requirements=group.requirements,
            records=records,
            graph_digest=group.digest,
            chars=size,
        )


def _check_graph(
    conn: sqlite3.Connection, ledger: Ledger, refs: dict[str, int], digest: str
) -> None:
    group = graph.expand(conn, ledger.scope, refs, authorized_only=True)
    if group.digest != digest:
        raise GraphError(Reason.DRIFT)


def _save(
    ledger: Ledger, name: str, refs: dict[str, int] | None, expected: int, digest: str = ""
) -> int:
    if type(expected) is not int or not 0 <= expected < 2**63 - 1:
        raise ValueError("交接预期版本必须是有效的非负整数")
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
            _check_graph(conn, ledger, refs, digest)
            records, reasons = materialize(conn, ledger, refs)
            reasons.update(expired(records, ledger.clock()))
            if reasons:
                raise Conflict("无法确认来源：" + json.dumps(reasons, ensure_ascii=False))
            encoded = json.dumps(refs, sort_keys=True)
            if current and current["refs"] == encoded and current["graph_digest"] == digest:
                return revision
        conn.execute(
            """INSERT INTO handoffs(scope,name,revision,refs,graph_digest) VALUES (?,?,?,?,?)
               ON CONFLICT(scope,name) DO UPDATE SET
               revision=excluded.revision, refs=excluded.refs,
               graph_digest=excluded.graph_digest""",
            (ledger.scope, name, revision + 1, encoded, digest),
        )
        return revision + 1


def compose(
    ledger: Ledger,
    name: str,
    sources: dict[str, int],
    *,
    expected: int,
    graph_digest: str | None = None,
) -> int:
    """人明确列齐键与版本，存在依赖时必须确认 plan 的关系摘要。"""
    if graph_digest is not None and not isinstance(graph_digest, str):
        raise ValueError("依赖摘要须为字符串")
    return _save(ledger, name, _normalize(ledger, sources), expected, graph_digest or "")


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
    _check_budget(budget)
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
    digest = dict(current).get("graph_digest", "")
    try:
        _check_graph(conn, ledger, refs, digest)
    except GraphError as exc:
        result.update(status="blocked", reasons={"$group": exc.reason.value})
        return result
    records, reasons, _ = _read_records(conn, ledger, refs, budget)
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
