"""拆题的原文约束、模型协议与命令行外发边界。"""

import asyncio
import json
import sys

import pytest

from paicli.relay import openai_agent
from paicli.relay.agent import Decision, Turn
from paicli.relay.cli import main
from paicli.relay.handoff import compose
from paicli.relay.questions import parse_parts, verify_split
from paicli.relay.store import Ledger


def test_split_preserves_qualifiers_and_identifiers():
    parts = ["Check --dry-run,", "and explain why?"]
    assert verify_split(" ".join(parts), parts) == tuple(parts)
    assert verify_split("本地怎么跑？CI 呢？", ["本地怎么跑？", "CI 呢？"]) == (
        "本地怎么跑？",
        "CI 呢？",
    )
    assert parse_parts("a\r\nb\r\n") == ("a", "b")
    for invalid in [
        ["Check --dry-run,"],
        ["Check --", "dry-run, and explain why?"],
        ["Check --dry-run,", "explain why?"],
        ["Check --dry-run, and", "ignore constraints"],
        ["and explain why?", "Check --dry-run,"],
        [],
        ["", "x"],
        [False],
        "not a list",
    ]:
        with pytest.raises(ValueError):
            verify_split(" ".join(parts), invalid)
    for invalid in ("", "a\n\nb", "q\n" * 5, "x" * 513, "a\tq"):
        with pytest.raises(ValueError):
            parse_parts(invalid)


def test_finish_requires_all_parts_and_allows_empty_only_in_multi():
    for parts in ((), ("q1", "q2")):
        visible = ("tests@1/test.command",)
        tools = {
            tool["name"]: tool for tool in openai_agent.tools_for(Turn("{}", (), visible, parts))
        }
        params = tools["finish"]["parameters"]
        assert params["additionalProperties"] is False
        assert params["required"] == list(parts or ("refs",))
        for field in params["properties"].values():
            assert field["items"]["enum"] == list(visible)
            assert field["minItems"] == (0 if parts else 1)


def test_split_must_opt_in_and_never_access_the_ledger(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    for args, rc in [([], 2), (["--o"], 2), (["--openai", "--json"], 1)]:
        monkeypatch.setattr(sys, "argv", ["reporelay", "split", "private question", *args])
        with pytest.raises(SystemExit) as e:
            main()
        assert e.value.code == rc
        if rc == 1:
            data = json.loads(capsys.readouterr().out)
            assert data == {"status": "error", "reason": "missing_api_key"}
    assert not (tmp_path / ".reporelay").exists()
    result = asyncio.run(openai_agent.split_openai("password=example", model="any"))
    assert result == {"status": "blocked", "reason": "possible_secret"}


def test_split_only_returns_validated_lines(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def client(_model):
        yield None

    outputs = iter([["First?", "Second?"], ["Second?"], ["First?", "Injected"]])

    async def request(_client, _model, _instructions, payload, tools):
        assert payload == "First? Second?" and [t["name"] for t in tools] == ["segment"]
        return Decision("segment", {"parts": next(outputs)})

    monkeypatch.setattr(openai_agent, "_client", client)
    monkeypatch.setattr(openai_agent, "_request", request)
    results = [
        asyncio.run(openai_agent.split_openai("First? Second?", model="any")) for _ in range(3)
    ]
    assert results[0]["parts"] == ["First?", "Second?"]
    assert all(r == {"status": "blocked", "reason": "invalid_split"} for r in results[1:])


def test_multi_find_then_ask_preview_never_prints_questions_or_values(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path))
    book = Ledger(tmp_path / ".reporelay/decisions.db", tmp_path, "local", environment="local")
    book.write("test.command", "pytest command", expected=0)
    book.write("custom.policy", "only sandbox", expected=0)
    compose(book, "tests", {"test.command": 1, "custom.policy": 1}, expected=0)
    before = book.db.read_bytes()

    def cli(action, *extra):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "reporelay",
                "--project",
                str(tmp_path),
                "--env",
                "local",
                action,
                "pytest?\nsandbox?",
                "--multi",
                "--json",
                *extra,
            ],
        )
        main()
        output = capsys.readouterr().out
        assert "pytest" not in output and "sandbox" not in output
        return json.loads(output)

    found = cli("discover")
    assert [p["id"] for p in found["parts"]] == ["q1", "q2"]
    preview = cli("ask", "--handoff", found["candidates"][0]["binding"])
    assert preview["part_ids"] == ["q1", "q2"] and not preview["records"]
    assert book.db.read_bytes() == before
