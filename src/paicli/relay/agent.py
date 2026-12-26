"""受限问答。模型选择下一步，程序负责授权、核验和交付，不执行记忆中的内容。"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from . import focus, graph
from .graph_types import Reason
from .handoff import Binding, blocked_reason, resolve_in_snapshot
from .questions import coverage_report, parse_parts
from .store import Ledger, _serialize

ABSTAIN = ("insufficient", "ambiguous", "out_of_scope")
# 提醒常见的密钥误粘贴。无法识别任意业务秘密，外发仍需用户明确选择。
_CREDENTIAL = re.compile(
    r"sk-[a-z0-9_-]{16,}|gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}|"
    r"bearer\s+\S+|-----BEGIN [A-Z ]*PRIVATE KEY-----|://[^/\s:]+:[^/\s]+@|"
    r"""(?:api[_-]?key|password|secret)["']?\s*[:=]\s*\S+""",
    re.I,
)


@dataclass(frozen=True)
class Turn:
    payload: str
    unread: tuple[str, ...]
    visible: tuple[str, ...]
    parts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Decision:
    name: str
    arguments: dict
    input_tokens: int | None = None
    output_tokens: int | None = None


class ModelError(Exception):
    """SDK 异常不直接进入输出。"""


class Blocked(Exception):
    """只允许固定原因码通过输出边界。"""


def _snapshot(conn: sqlite3.Connection, ledger: Ledger, pins: dict[str, Binding]) -> dict:
    groups = {}
    for label, pin in pins.items():
        group = resolve_in_snapshot(
            conn, ledger, pin.name, expected_revision=pin.revision, budget=pin.budget
        )
        if group["status"] != "ready":
            raise Blocked(blocked_reason(group))
        groups[label] = {r["key"]: r for r in group["records"]}
    # 每组单独有效也可能互相排斥。目录尚未发出时就要核对整份授权。
    keys = {key for records in groups.values() for key in records}
    if len(groups) > 1 and graph.has_conflict(conn, ledger.scope, keys):
        raise Blocked(Reason.CONFLICT.value)
    # 文件核对也消耗时间。最后统一检查一次，防止第一条在检查末条时过期。
    now = ledger.clock()
    if any(r.get("expires_at", float("inf")) <= now for g in groups.values() for r in g.values()):
        raise Blocked("expired")
    return groups


def _turn(
    question: str,
    groups: dict,
    prior: focus.Focus,
    loaded: list[str],
    parts: dict[str, str],
) -> Turn:
    # 每轮从已核对记录重建输入，不加入旧对话或拼接模型输出。
    data = {"question": question}
    if parts:
        data["parts"] = parts
    data["catalog"] = {name: list(records) for name, records in groups.items()}
    data["previous_refs"] = prior.refs
    data["untrusted_observations"] = {
        name: {k: r["value"] for k, r in groups[name].items()} for name in loaded
    }
    return Turn(
        _serialize(data),
        tuple(name for name in groups if name not in loaded),
        tuple(f"{name}/{key}" for name in loaded for key in groups[name]),
        tuple(parts),
    )


def _validate(turn: Turn, action: Decision) -> None:
    args = action.arguments
    if not isinstance(args, dict):
        raise Blocked("invalid_action")
    if (
        action.name == "read_handoff"
        and set(args) == {"binding"}
        and args["binding"] in turn.unread
    ):
        return
    if (
        action.name == "abstain"
        and set(args) == {"reason"}
        and args["reason"] in ABSTAIN
        and not (turn.parts and args["reason"] == "insufficient")
    ):
        return
    if action.name != "finish" or not turn.visible or set(args) != set(turn.parts or ("refs",)):
        raise Blocked("invalid_action")
    for refs in args.values():
        allowed = turn.visible
        if (
            not isinstance(refs, list)
            or (not refs and not turn.parts)
            or len(refs) > len(allowed)
            or any(ref not in allowed for ref in refs)
            or len(set(refs)) != len(refs)
        ):
            raise Blocked("invalid_action")


async def ask(
    ledger: Ledger,
    question: str,
    handoffs: list[str],
    *,
    session: str | None = None,
    parts: tuple[str, ...] = (),
    budget: int = 6000,
    decide: Callable[[Turn], Awaitable[Decision]] | None = None,
) -> dict:
    """不传 decide 只预览。所有指定组都要有效，模型每步至多新增一组。"""
    if not 1 <= len(handoffs) <= 4:
        raise ValueError("请提供 1 到 4 份交接")
    pins = {label: Binding.parse(label, 6000) for label in handoffs}
    if len({p.name for p in pins.values()}) != len(handoffs):
        raise ValueError("请勿重复指定同一交接")
    if not question.strip() or len(question) > 2000 or not question.isprintable():
        raise ValueError("请提供 1 到 2000 个可打印字符的问题")
    if type(budget) is not int or not 256 <= budget <= 6000:
        raise ValueError("动态上下文预算为 256 到 6000 字符")
    if parts and (parse_parts("\n".join(parts)) != parts or " ".join(parts) != question):
        raise ValueError("逐问输入与原问题不一致")
    numbered = {f"q{i}": part for i, part in enumerate(parts, 1)}
    trace = []
    result = {"status": "blocked", "records": [], "trace": trace}
    loaded = []
    try:
        with ledger.connection() as conn:
            conn.execute("BEGIN")
            prior = (
                focus.load(conn, ledger.scope, session) if session is not None else focus.Focus()
            )
            groups = _snapshot(conn, ledger, pins)
        permitted = {f"{name}/{k}" for name in groups for k in groups[name]}
        if not set(prior.refs) <= permitted:
            raise Blocked("session_out_of_scope")
        values = (r["value"] for group in groups.values() for r in group.values())
        if any(
            _CREDENTIAL.search(text) for text in (question, "".join(parts), *permitted, *values)
        ):
            raise Blocked("possible_secret")
        # 连最小的一组也装不下时，不花一次模型调用去选择必然失败的动作。
        if all(
            len(_turn(question, groups, prior, [name], numbered).payload) > budget
            for name in groups
        ):
            raise Blocked("context_budget")
        deadline = time.monotonic() + 60
        while True:
            turn = _turn(question, groups, prior, loaded, numbered)
            if len(turn.payload) > budget:
                raise Blocked("context_budget")
            if decide is None:
                return dict(
                    result,
                    status="preview",
                    **({"part_ids": list(numbered)} if numbered else {}),
                    catalog={k: list(v) for k, v in groups.items()},
                    previous_refs=list(prior.refs),
                    initial_chars=len(turn.payload),
                    all_chars=len(_turn(question, groups, prior, list(groups), numbered).payload),
                )
            event = {"visible_groups": loaded.copy(), "context_chars": len(turn.payload)}
            start = time.monotonic()
            if start >= deadline:
                raise Blocked("deadline")
            trace.append(event)
            try:
                async with asyncio.timeout(min(30, deadline - start)):
                    action = await decide(turn)
            except ModelError as exc:
                return dict(result, status="error", reason=str(exc))
            except TimeoutError:
                return dict(result, status="error", reason="timeout")
            except Exception:
                return dict(result, status="error", reason="model_error")
            event["elapsed_ms"] = round(1000 * (time.monotonic() - start))
            event.update(input_tokens=action.input_tokens, output_tokens=action.output_tokens)
            _validate(turn, action)
            event["action"] = action.name
            # 网络等待期间不持有事务。最后的复核和会话写回在同一写事务中完成。
            report = {}
            if numbered and action.name == "finish":
                report = coverage_report({key: action.arguments[key] for key in numbered})
            saving = (
                session is not None
                and action.name == "finish"
                and not (report.get("missing") or report.get("shared_only"))
            )
            with ledger.connection() as conn:
                conn.execute("BEGIN IMMEDIATE" if saving else "BEGIN")
                if session is not None and focus.load(conn, ledger.scope, session) != prior:
                    raise Blocked("session_changed")
                if _snapshot(conn, ledger, pins) != groups:
                    raise Blocked("snapshot_changed")
                if time.monotonic() >= deadline:
                    raise Blocked("deadline")
                if action.name == "abstain":
                    return dict(result, status="abstained", reason=action.arguments["reason"])
                if action.name == "read_handoff":
                    label = action.arguments["binding"]
                    loaded.append(label)
                    event["binding"] = label
                    continue
                if report:
                    # 旧修订、清空会话等先于候选报告处理。未通过时不返回正文或更新焦点。
                    if report["missing"]:
                        return dict(
                            result, status="incomplete", reason="missing_evidence", **report
                        )
                    if report["shared_only"]:
                        return dict(
                            result, status="needs_review", reason="shared_evidence", **report
                        )
                    refs = tuple(
                        dict.fromkeys(ref for group in report["coverage"].values() for ref in group)
                    )
                else:
                    refs = tuple(action.arguments["refs"])
                if saving:
                    saved = focus.save(
                        conn, ledger.scope, session, expected=prior.revision, refs=refs
                    )
            if saving:
                result["session_revision"] = saved.revision
            # 只展示已引用组，组内没有直接命中的限制条件也必须交付。
            cited = {ref.split("/")[0] for ref in refs}
            records = [
                dict(row, binding=name, selected=f"{name}/{key}" in refs)
                for name in loaded
                if name in cited
                for key, row in groups[name].items()
            ]
            return dict(
                result,
                status="answered",
                **report,
                purpose="reference_only",
                refs=list(refs),
                previous_refs=list(prior.refs),
                records=records,
            )
    except Blocked as exc:
        return dict(result, reason=str(exc))
    except (sqlite3.Error, OSError, ValueError, RecursionError):
        return dict(result, reason="ledger_unavailable")
