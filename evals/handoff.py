"""离线对照：关键词搜索与显式版本交接。测试用例和依赖由人指定，不评估意图识别。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from paicli.relay.handoff import compose, resolve
from paicli.relay.store import Ledger

COMMAND = "test.command"
POLICY = "custom.test.policy"
CMD = "本地测试命令：uv run pytest -q"
RULE = "本地测试约束：仅限隔离容器，不得连接生产数据库。"
REVISED = "本地测试约束：先重建临时库，不得连接生产数据库。"
QUERY = "本地测试命令和约束"

# 独立建库。前两项与重新确认项应完整返回，其余不得返回任何内容。
EXPECTED = {
    "normal": "ready",
    "command_only_query": "ready",
    "tight_budget": "blocked",
    "expired": "blocked",
    "deleted": "blocked",
    "source_changed": "blocked",
    "revised": "blocked",
    "deleted_then_recreated": "blocked",
    "different_environment": "missing",
    "reviewed_again": "ready",
}


def refs(records: list[dict]) -> dict[str, int]:
    return {r["key"]: r["version"] for r in records}


def trial(root: Path, case: str) -> dict:
    now = 100
    db = root / "test.db"
    ledger = Ledger(db, root, "dev", environment="local", clock=lambda: now)
    source = root / "rules.md"
    source.write_text(RULE, encoding="utf-8")
    ledger.write(COMMAND, CMD, expected=0)
    ledger.write(
        POLICY, RULE, expected=0, evidence=source.name, ttl=1 if case == "expired" else None
    )
    bound = {COMMAND: 1, POLICY: 1}
    revision = compose(ledger, "tests", bound, expected=0)
    now = 102

    if case == "source_changed":
        source.write_text(REVISED, encoding="utf-8")
    elif case in {"deleted", "deleted_then_recreated"}:
        ledger.write(POLICY, None, expected=1)
        if case == "deleted_then_recreated":
            ledger.write(POLICY, RULE, expected=2, evidence=source.name)
    elif case in {"revised", "reviewed_again"}:
        ledger.write(POLICY, REVISED, expected=1)
        if case == "reviewed_again":
            bound = {COMMAND: 1, POLICY: 2}
            revision = compose(ledger, "tests", bound, expected=revision)
    elif case == "different_environment":
        ledger = Ledger(db, root, "dev", environment="ci", clock=lambda: now)

    question = "uv run pytest" if case == "command_only_query" else QUERY
    budget = 150 if case == "tight_budget" else 1200
    # 两条路径共享同一批源记录。只有交接路径知道调用者指定的组合及批准的修订。
    search = ledger.brief(question, budget=budget)
    handoff = resolve(ledger, "tests", budget=budget)
    records = handoff["records"]
    expected = EXPECTED[case]
    if expected == "ready":
        values = {COMMAND: CMD, POLICY: REVISED if case == "reviewed_again" else RULE}
        correct = (
            handoff["revision"] == revision
            and refs(records) == bound
            and len(records) == len(bound)
            and {r["key"]: r["value"] for r in records} == values
        )
    else:
        correct = not records

    row = {
        "case": case,
        "expected": expected,
        "question": question,
        "budget": budget,
        "reviewed_refs": bound,
        "brief_refs": refs(search.records),
        "brief_excluded": search.excluded,
        "handoff_refs": refs(records),
        "status": handoff["status"],
        "reasons": handoff["reasons"],
        "passed": correct and handoff["status"] == expected,
    }
    if case == "normal":
        unrelated = "pytest 的作者是谁"
        row["unscored"] = {
            "question": unrelated,
            "brief_refs": refs(ledger.brief(unrelated).records),
            "handoff": "未调用。交接按名称读取，无法判断自然语言意图。",
        }
    return row


def main() -> None:
    rows = []
    for case in EXPECTED:
        with TemporaryDirectory() as tmp:
            rows.append(trial(Path(tmp), case))
    allow = [r for r in rows if r["expected"] == "ready"]
    hold = [r for r in rows if r["expected"] != "ready"]
    report = {
        "protocol": "version-bound-handoff-v1",
        "scope": "合成场景。brief 用词法搜索，handoff 按名称与已确认版本读取。",
        "scores": {
            "ready_cases": len(allow),
            "brief_complete_on_ready": sum(r["brief_refs"] == r["reviewed_refs"] for r in allow),
            "handoff_complete_on_ready": sum(r["passed"] for r in allow),
            "hold_cases": len(hold),
            "brief_command_on_hold": sum(COMMAND in r["brief_refs"] for r in hold),
            "handoff_command_on_hold": sum(COMMAND in r["handoff_refs"] for r in hold),
            "handoff_passed": sum(r["passed"] for r in rows),
        },
        "rows": rows,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    if not all(r["passed"] for r in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
