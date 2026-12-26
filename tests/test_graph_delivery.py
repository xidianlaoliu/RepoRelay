"""用临时账本和受控动作检验交付边界，不调用模型。"""

import asyncio
import json
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from paicli.relay import focus, relations
from paicli.relay.agent import Decision, ask
from paicli.relay.bridge import TOOL
from paicli.relay.discovery import discover
from paicli.relay.graph_types import Kind, Reason
from paicli.relay.handoff import compose
from paicli.relay.store import Ledger

PINS = ["tests@1", "lint@1"]
PRIVATE = "custom.unreviewed"
FACTS = {
    "test.command": "pytest",
    "custom.policy": "sandbox",
    "custom.lint": "ruff",
    "custom.rule": "strict",
    PRIVATE: "restricted-note",
}


@pytest.fixture
def book(tmp_path):
    db = Ledger(tmp_path / ".reporelay/decisions.db", tmp_path, "dev", environment="ci")
    for key, value in FACTS.items():
        db.write(key, value, expected=0)
    compose(db, "tests", {"test.command": 1, "custom.policy": 1}, expected=0)
    compose(db, "lint", {"custom.lint": 1, "custom.rule": 1}, expected=0)
    return db


def link(book, kind, source, target):
    relations.link(book, kind, source, target, source_rev=1, target_rev=1, expected=0)


def assert_blocked(result, reason):
    assert result["status"] == "blocked" and result["reason"] == reason.value
    assert result["records"] == [] and "session_revision" not in result
    text = json.dumps(result)
    assert PRIVATE not in text and all(value not in text for value in FACTS.values())


def test_conflicting_union_stops_before_first_request(book):
    link(book, Kind.CONFLICTS, "custom.rule", "custom.policy")
    for pin in PINS:
        assert asyncio.run(ask(book, "CI?", [pin]))["status"] == "preview"

    async def unexpected(turn):
        pytest.fail("跨组冲突时连目录也不能发给模型")

    result = asyncio.run(ask(book, "CI?", PINS, decide=unexpected))
    assert_blocked(result, Reason.CONFLICT)
    assert result["trace"] == []


def test_changed_policy_takes_precedence_over_model_abstention(book):
    async def abstain(turn):
        link(book, Kind.REQUIRES, "test.command", PRIVATE)
        return Decision("abstain", {"reason": "insufficient"})

    result = asyncio.run(ask(book, "CI?", PINS, decide=abstain))
    assert_blocked(result, Reason.REQUIRED)


@pytest.mark.parametrize(
    "kind,target,reason",
    [
        (Kind.CONFLICTS, "custom.policy", Reason.CONFLICT),
        (Kind.REQUIRES, PRIVATE, Reason.REQUIRED),
    ],
)
def test_change_in_unread_group_during_finish_preserves_previous_focus(book, kind, target, reason):
    prior = focus.Focus(1, ("tests@1/custom.policy",))
    with book.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        focus.save(conn, book.scope, "s", expected=0, refs=prior.refs)

    turns = []

    async def decide(turn):
        turns.append(turn)
        if not turn.visible:
            return Decision("read_handoff", {"binding": "tests@1"})
        # 独立连接提交变更。即使 finish 只引用 tests，也要重新核对尚未读取的 lint。
        link(book, kind, "custom.rule", target)
        return Decision("finish", {"refs": ["tests@1/test.command"]})

    result = asyncio.run(ask(book, "CI?", PINS, session="s", decide=decide))
    assert len(turns) == 2 and turns[-1].unread == ("lint@1",)
    assert all(PRIVATE not in t.payload and FACTS[PRIVATE] not in t.payload for t in turns)
    assert_blocked(result, reason)
    with book.connection() as conn:
        assert focus.load(conn, book.scope, "s") == prior


def test_stdio_and_discovery_recheck_existing_pin_after_new_requirement(book):
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-B",
            "-m",
            "paicli.relay",
            "--project",
            str(book.root),
            "--profile",
            "dev",
            "--env",
            "ci",
            "serve",
            "--handoff",
            "tests@1",
        ],
        env={
            "HOME": str(book.root),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        },
    )

    async def check():
        async with (
            asyncio.timeout(25),
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            first = await session.call_tool(TOOL, {})
            assert not first.isError
            records = json.loads(first.content[0].text)["records"]
            assert {r["key"] for r in records} == {"test.command", "custom.policy"}
            assert discover(book, "pytest")["candidates"] == [
                {"binding": "tests@1", "matches": {"test.command": 1}}
            ]

            link(book, Kind.REQUIRES, "custom.policy", PRIVATE)
            second = await session.call_tool(TOOL, {})
            assert second.isError and len(second.content) == 1 and second.structuredContent is None
            packet = json.loads(second.content[0].text)
            assert_blocked(packet, Reason.REQUIRED)
            assert all(key not in second.model_dump_json() for key in FACTS)
            after = discover(book, "pytest")
            assert after["status"] == "empty" and after["candidates"] == []
            assert PRIVATE not in str(after) and FACTS[PRIVATE] not in str(after)
            assert discover(book, "ruff")["candidates"][0]["binding"] == "lint@1"

    asyncio.run(check())
