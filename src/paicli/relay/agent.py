"""受限问答。模型选择下一步，程序负责授权、核验和交付，不执行记忆中的内容。"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from . import focus
from .handoff import Binding, blocked_reason, resolve_in_snapshot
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
    # 文件核对也消耗时间。最后统一检查一次，防止第一条在检查末条时过期。
    now = ledger.clock()
    if any(r.get("expires_at", float("inf")) <= now for g in groups.values() for r in g.values()):
        raise Blocked("expired")
    return groups


def _turn(question: str, groups: dict, prior: focus.Focus, loaded: list[str]) -> Turn:
    # 每次只从已复核数据重建上下文。模型看不到其他会话、路径、文件原文或上轮输出。
    payload = _serialize(
        {
            "question": question,
            "catalog": {name: list(records) for name, records in groups.items()},
            "previous_refs": prior.refs,
            "untrusted_observations": {
                name: {k: r["value"] for k, r in groups[name].items()} for name in loaded
            },
        }
    )
    return Turn(
        payload,
        tuple(name for name in groups if name not in loaded),
        tuple(f"{name}/{key}" for name in loaded for key in groups[name]),
    )


def _validate(turn: Turn, action: Decision) -> None:
    args = action.arguments
    if isinstance(args, dict):
        if (
            action.name == "read_handoff"
            and set(args) == {"binding"}
            and args["binding"] in turn.unread
        ):
            return
        if action.name == "abstain" and set(args) == {"reason"} and args["reason"] in ABSTAIN:
            return
        if action.name == "finish" and set(args) == {"refs"}:
            refs = args["refs"]
            if (
                isinstance(refs, list)
                and 0 < len(refs) <= len(turn.visible)
                and all(ref in turn.visible for ref in refs)
                and len(set(refs)) == len(refs)
            ):
                return
    raise Blocked("invalid_action")


async def ask(
    ledger: Ledger,
    question: str,
    handoffs: list[str],
    *,
    session: str | None = None,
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
        if any(_CREDENTIAL.search(text) for text in (question, *permitted, *values)):
            raise Blocked("possible_secret")
        # 连最小的一组也装不下时，不花一次模型调用去选择必然失败的动作。
        if all(len(_turn(question, groups, prior, [name]).payload) > budget for name in groups):
            raise Blocked("context_budget")
        deadline = time.monotonic() + 60
        while True:
            turn = _turn(question, groups, prior, loaded)
            if len(turn.payload) > budget:
                raise Blocked("context_budget")
            if decide is None:
                return dict(
                    result,
                    status="preview",
                    catalog={k: list(v) for k, v in groups.items()},
                    previous_refs=list(prior.refs),
                    initial_chars=len(turn.payload),
                    all_chars=len(_turn(question, groups, prior, list(groups)).payload),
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
            _validate(turn, action)
            event.update(
                action=action.name,
                input_tokens=action.input_tokens,
                output_tokens=action.output_tokens,
            )
            if action.name == "abstain":
                return dict(result, status="abstained", reason=action.arguments["reason"])
            # 网络等待期间不持有事务。最后的复核和会话写回在同一写事务中完成。
            saving = session is not None and action.name == "finish"
            with ledger.connection() as conn:
                conn.execute("BEGIN IMMEDIATE" if saving else "BEGIN")
                if session is not None and focus.load(conn, ledger.scope, session) != prior:
                    raise Blocked("session_changed")
                if _snapshot(conn, ledger, pins) != groups:
                    raise Blocked("snapshot_changed")
                if time.monotonic() >= deadline:
                    raise Blocked("deadline")
                if action.name == "read_handoff":
                    label = action.arguments["binding"]
                    loaded.append(label)
                    event["binding"] = label
                    continue
                refs = tuple(action.arguments["refs"])
                if session is not None:
                    saved = focus.save(
                        conn, ledger.scope, session, expected=prior.revision, refs=refs
                    )
            if session is not None:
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
                purpose="reference_only",
                refs=list(refs),
                previous_refs=list(prior.refs),
                records=records,
            )
    except Blocked as exc:
        return dict(result, reason=str(exc))
    except (sqlite3.Error, OSError, ValueError, RecursionError):
        return dict(result, reason="ledger_unavailable")
