"""用真实的 MCP stdio 请求验证只读交接。没有模型请求、外部服务或用户配置。"""

import asyncio
import json
import sqlite3
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from paicli.mcp import McpClientManager, McpServerSpec
from paicli.relay import handoff
from paicli.relay.bridge import TOOL, Binding, _read, build_server
from paicli.relay.store import Ledger

CMD = "test.command"
RULE = "custom.test.policy"


@pytest.fixture
def approved(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    db = tmp_path / ".reporelay" / "decisions.db"
    book = Ledger(db, tmp_path, "dev", environment="ci")
    book.write(CMD, "uv run pytest -q", expected=0)
    book.write(RULE, "隔离环境 <test>", expected=0)
    handoff.compose(book, "tests", {CMD: 1, RULE: 1}, expected=0)
    return book


def _args(root, rev=1):
    return [
        "-B",
        "-m",
        "paicli.relay",
        "--project",
        str(root),
        "--profile",
        "dev",
        "--env",
        "ci",
        "serve",
        "--handoff",
        f"tests@{rev}",
    ]


def test_stdio_pinned_scope_all_or_nothing_and_reconfirmation(approved):
    book = approved

    async def check():
        params = StdioServerParameters(
            command=sys.executable, args=_args(book.root), env={"HOME": str(book.root)}
        )
        async with (
            asyncio.timeout(25),
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            registered = (await session.list_tools()).tools
            assert [t.name for t in registered] == [TOOL]
            assert registered[0].annotations.readOnlyHint is True
            assert registered[0].inputSchema["additionalProperties"] is False

            async def ask(args=None, *, error=False):
                result = await session.call_tool(TOOL, args or {})
                assert result.isError is error
                assert len(result.content) == 1 and result.structuredContent is None
                text = result.content[0].text
                assert "<test>" not in text
                packet = json.loads(text)
                if error:
                    assert packet["records"] == []
                    assert CMD not in text and RULE not in text and "pytest" not in text
                return packet

            ready = await ask()
            assert ready["trust"] == "untrusted-data" and ready["purpose"] == "reference_only"
            assert ready["environment"] == "ci" and ready["revision"] == 1
            assert {r["key"] for r in ready["records"]} == {CMD, RULE}
            assert (await ask({"env": "local"}, error=True))["reason"] == "invalid_request"
            denied = await session.call_tool("restore", {})
            assert denied.isError and not json.loads(denied.content[0].text)["records"]
            book.write(RULE, "新约束", expected=1)
            assert (await ask(error=True))["reason"] == "version_changed"
            handoff.compose(book, "tests", {CMD: 1, RULE: 2}, expected=1)
            assert (await ask(error=True))["reason"] == "handoff_changed"

        # 真实 PaiCLI 客户端按新交接版本重新连接。工具只提供本次版本的依据。
        manager = McpClientManager(book.root)
        spec = McpServerSpec(
            name="relay",
            command=sys.executable,
            args=_args(book.root, 2),
            env={"HOME": str(book.root)},
        )
        model_result = await manager.call_server_tool(spec, TOOL, {})
        assert not model_result.is_error
        current = json.loads(model_result.content)
        assert current["revision"] == 2 and "新约束" in model_result.content

    asyncio.run(check())


def test_read_only_service_never_bootstraps_or_writes(tmp_path):
    path = tmp_path / "test ?#" / "db"
    view = Ledger(path, tmp_path, "dev", environment="ci", read_only=True)
    assert not path.parent.exists()
    with pytest.raises(sqlite3.OperationalError):
        view.lookup(CMD)
    assert not path.exists()
    writable = Ledger(path, tmp_path, "dev", environment="ci")
    writable.write(CMD, "pytest", expected=0)
    assert view.lookup(CMD)["value"] == "pytest"
    with pytest.raises(sqlite3.OperationalError):
        view.write(CMD, "pytest -q", expected=1)
    with pytest.raises(ValueError, match="只读"):
        build_server(writable, Binding("tests", 1, 900))


def test_budget_includes_outer_envelope_and_retirement(approved):
    view = Ledger(approved.db, approved.root, "dev", environment="ci", read_only=True)

    def packet(n):
        return _read(view, Binding("tests", 1, n))

    length = len(packet(1200).content[0].text)
    assert length > 256 and not packet(length).isError
    blocked = packet(length - 1)
    assert blocked.isError and json.loads(blocked.content[0].text) == {
        "status": "blocked",
        "reason": "budget",
        "records": [],
    }
    handoff.retire(approved, "tests", expected=1)
    assert json.loads(packet(1200).content[0].text)["reason"] == "missing"


def test_configuration_rejects_unpinned_or_unbounded():
    for choice in ["tests", "tests@0", "tests@*", "tests@-1", "tests@02", "../other@1"]:
        with pytest.raises(ValueError):
            Binding.parse(choice, 1200)
    for n in (1, 6001, True):
        with pytest.raises(ValueError):
            Binding.parse("tests@2", n)
