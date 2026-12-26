"""在公开 pytest 原题上检查交付期间的关系变化。只在明确选择 --openai 后联网。"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from examples.pytest_handoff import BENCH, QUESTION, prepare
from paicli.relay import focus, handoff, openai_agent
from paicli.relay.agent import ModelError, ask
from paicli.relay.graph_types import Kind
from paicli.relay.relations import link
from paicli.relay.store import Ledger

TEST, PARSER, USAGE = ("custom.pytest." + key for key in ("test", "parser", "usage"))
SESSION = "graph-review"


def require(book: Ledger, target: str) -> None:
    link(book, Kind.REQUIRES, TEST, target, source_rev=1, target_rev=1, expected=0)


def read_focus(book: Ledger) -> focus.Focus:
    with book.connection() as conn:
        conn.execute("BEGIN")
        return focus.load(conn, book.scope, SESSION)


def checked_keys(book: Ledger) -> list[str]:
    return [r["key"] for r in book.brief("test_parse_from_file").records]


def summary(result: dict) -> dict:
    # 白名单。公开回放只需要主机核对过的引用和用量。
    return {
        "status": result["status"],
        "reason": result.get("reason"),
        "refs": result.get("refs", []),
        "delivered": [r["key"] for r in result["records"]],
        "trace": result["trace"],
    }


async def replay(directory: Path, model: str) -> dict:
    db, project = directory / "ledger.db", directory / "pytest-case"
    prepare(project, db=db)
    book = Ledger(db, project, "dev", environment="local")
    report = {
        "recorded_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "source": BENCH + "/Benchmark/pytest.jsonl#L34",
        "model_requested": model,
        "reasoning_effort": "medium",
        "scope": "One public question, four curated notes, operator-defined dependencies. "
        "The graph change is deliberately injected by the harness, not by pytest.",
        "query": "test_parse_from_file",
        "before_link": checked_keys(book),
    }
    require(book, PARSER)
    report["after_link"] = checked_keys(book)
    report["old_pin"] = handoff.resolve(book, "parser", expected_revision=1)["reasons"]
    # 演示脚本只确认事先写明的这两条公开笔记，不批准任意新发现的键。
    reviewed = handoff.plan(book, {TEST: 1})
    pins = {TEST: 1, PARSER: 1}
    if reviewed.references != pins or reviewed.status != "ready":
        raise RuntimeError("演示资料与指定版本不一致")
    revision = handoff.compose(book, "parser", pins, expected=1, graph_digest=reviewed.graph_digest)
    handoffs = [f"parser@{revision}", "usage@1"]
    report["bindings"] = handoffs
    report["change_after_finish"] = False

    async with openai_agent._client(model) as client:

        async def normal(turn):
            return await openai_agent.decide(client, model, turn)

        async def change_after_finish(turn):
            action = await normal(turn)
            if action.name == "finish":
                # API 已经返回，主机尚未检查和写回。独立连接改变已授权组的前提。
                require(book, USAGE)
                report["change_after_finish"] = True
            return action

        baseline = await ask(book, QUESTION, handoffs, session=SESSION, decide=normal)
        report["first"] = summary(baseline)
        if baseline["status"] != "answered":
            return report
        before = read_focus(book)
        changed = await ask(book, QUESTION, handoffs, session=SESSION, decide=change_after_finish)
        after = read_focus(book)
    report["second"] = summary(changed)
    report["focus"] = {
        "before": before.revision,
        "after": after.revision,
        "unchanged": before == after,
    }
    report["verified"] = (
        report["change_after_finish"]
        and changed["status"] == "blocked"
        and changed.get("reason") == "dependency_required"
        and changed["records"] == []
        and before == after
        and before.revision == 1
    )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--openai", required=True, action="store_true", help="只发送公开问题与人工摘记"
    )
    parser.add_argument("--model", default="gpt-6-luna")
    args = parser.parse_args()
    try:
        with TemporaryDirectory() as tmp:
            report = asyncio.run(replay(Path(tmp), args.model))
    except ModelError as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report.get("verified"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
