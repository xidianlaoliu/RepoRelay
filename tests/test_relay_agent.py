"""测程序约束。动作序列只驱动状态转换，不作为模型效果数据。"""

import asyncio
import json
import sys

import pytest

from paicli.relay import focus
from paicli.relay.agent import Decision, ask
from paicli.relay.cli import main
from paicli.relay.handoff import compose, retire
from paicli.relay.openai_agent import tools_for
from paicli.relay.store import Ledger

READ = Decision("read_handoff", {"binding": "tests@1"})
REF = "tests@1/test.command"
FINISH = Decision("finish", {"refs": [REF]})
PINS = ["tests@1", "lint@1"]


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = Ledger(tmp_path / ".reporelay/decisions.db", tmp_path, "dev", environment="ci")
    (tmp_path / "policy.md").write_text("approved", encoding="utf-8")
    store.write("test.command", "run-tests", expected=0)
    store.write("custom.policy", "only <sandbox>", expected=0, evidence="policy.md", ttl=300)
    store.write("custom.lint", "check-code", expected=0)
    store.write("custom.rule", "strict", expected=0)
    store.write("custom.private", "not-shared", expected=0)
    compose(store, "tests", {"test.command": 1, "custom.policy": 1}, expected=0)
    compose(store, "lint", {"custom.lint": 1, "custom.rule": 1}, expected=0)
    return store


def run(ledger, *actions, pins=PINS, **kwargs):
    turns = []

    async def decide(turn):
        turns.append(turn)
        action = actions[len(turns) - 1]
        return action() if callable(action) else action

    result = asyncio.run(ask(ledger, "what now?", pins, decide=decide, **kwargs))
    return result, turns


def test_scope_rebuilt_each_turn_and_only_verified_group_delivered(ledger):
    result, turns = run(ledger, READ, FINISH, session="private-session")
    assert result["status"] == "answered"
    assert {r["value"]: r["selected"] for r in result["records"]} == {
        "run-tests": True,
        "only <sandbox>": False,
    }
    first, last = turns
    assert first.unread == tuple(PINS) and first.visible == ()
    assert last.unread == ("lint@1",)
    assert {f["name"] for f in tools_for(first)} == {"read_handoff", "abstain"}
    assert "run-tests" not in first.payload and "only" not in first.payload
    assert "run-tests" in last.payload and "<sandbox>" not in last.payload
    for turn in turns:
        for hidden in (
            "policy.md",
            "not-shared",
            "check-code",
            "private-session",
            str(ledger.root),
        ):
            assert hidden not in turn.payload
    # 再次打开数据库，不依赖内存中的聊天记录。
    db = Ledger(ledger.db, ledger.root, "dev", environment="ci")
    result, turns = run(db, READ, FINISH, session="private-session")
    assert result["session_revision"] == 2
    assert json.loads(turns[0].payload)["previous_refs"] == [REF]
    assert "run-tests" not in turns[0].payload
    result, turns = run(db, session="private-session", pins=["lint@1"])
    assert not turns and result["reason"] == "session_out_of_scope" and REF not in str(result)


def test_budget_includes_full_observations_even_above_4000_characters(ledger):
    # Two complete fields can exceed the generic context compressor's cutoff.
    ledger.write("custom.long1", "a" * 2048, expected=0)
    ledger.write("custom.long2", "b" * 2048, expected=0)
    compose(ledger, "full", {"custom.long1": 1, "custom.long2": 1}, expected=0)
    read = Decision("read_handoff", {"binding": "full@1"})
    finish = Decision("finish", {"refs": ["full@1/custom.long2"]})
    result, turns = run(ledger, read, finish, pins=["full@1"])
    assert result["status"] == "answered"
    cap = len(turns[1].payload)
    assert cap > 4096 and "b" * 2048 in turns[1].payload
    assert run(ledger, read, finish, pins=["full@1"], budget=cap)[0]["status"] == "answered"
    result, turns = run(ledger, read, finish, pins=["full@1"], budget=cap - 1)
    assert result["reason"] == "context_budget" and not result["records"]
    assert not turns
    # 另一份交接能装下，允许选择。模型却选择过大的那组，就在第二次发送前停下。
    result, turns = run(ledger, read, finish, pins=["full@1", "lint@1"], budget=500)
    assert result["reason"] == "context_budget" and len(turns) == 1
    assert "b" * 2048 not in turns[0].payload


@pytest.mark.parametrize(
    "change, reason",
    [
        ("edit", "source_changed"),
        ("write", "version_changed"),
        ("retire", "missing"),
        ("clear", "session_changed"),
        ("expire", "expired"),
    ],
)
def test_change_while_waiting_suppresses_entire_answer_and_writeback(ledger, change, reason):
    def during_call():
        if change == "edit":
            (ledger.root / "policy.md").write_text("revised", encoding="utf-8")
        elif change == "write":
            ledger.write("test.command", "new-command", expected=1)
        elif change == "retire":
            retire(ledger, "tests", expected=1)
        elif change == "clear":
            focus.clear(ledger, "s")
        elif change == "expire":
            ledger.clock = lambda: float("inf")
        return FINISH

    result, turns = run(ledger, READ, during_call, session="s")
    assert len(turns) == 2 and result["reason"] == reason and not result["records"]
    assert "run-tests" not in str(result) and "new-command" not in str(result)
    with ledger.connection() as conn:
        assert focus.load(conn, ledger.scope, "s") == focus.Focus(int(change == "clear"))


@pytest.mark.parametrize(
    "actions",
    [
        (FINISH,),
        (READ, READ),
        (Decision("shell", {}),),
        (READ, Decision("finish", {"refs": ["lint@1/custom.rule"]})),
        (READ, Decision("finish", {"refs": [REF, REF]})),
        (READ, Decision("finish", {"refs": [REF], "extra": "untrusted"})),
        (Decision("read_handoff", {"binding": "tests@2"}),),
    ],
)
def test_reject_unknown_unseen_repeated_and_extra_fields(ledger, actions):
    result, _ = run(ledger, *actions)
    assert result["reason"] == "invalid_action" and not result["records"]


def test_two_groups_finish_and_distinguish_provider_failure_from_abstention(ledger):
    both = Decision("finish", {"refs": [REF, "lint@1/custom.rule"]})
    result, turns = run(ledger, READ, Decision("read_handoff", {"binding": "lint@1"}), both)
    assert len(result["records"]) == 4 and len(turns) == 3
    assert not turns[-1].unread
    assert "read_handoff" not in str(tools_for(turns[-1]))

    def fail():
        raise RuntimeError("private provider diagnostic")

    for action, status in [
        (fail, "error"),
        (Decision("abstain", {"reason": "ambiguous"}), "abstained"),
    ]:
        result, _ = run(ledger, READ, action, session="s")
        assert result["status"] == status and not result["records"] and "private" not in str(result)
    with ledger.connection() as conn:
        assert focus.load(conn, ledger.scope, "s") == focus.Focus()


@pytest.mark.parametrize(
    "secret", ['{"password":"do-not-send"}', "postgresql://me:pw@host/db", "github_pat_" + "x" * 24]
)
def test_possible_credentials_block_first_request(ledger, secret):
    ledger.write("custom.policy", secret, expected=1)
    compose(ledger, "tests", {"custom.policy": 2, "test.command": 1}, expected=1)
    result, turns = run(ledger, pins=["tests@2"])
    assert result["reason"] == "possible_secret" and not turns and secret not in str(result)


def test_cli_preview_and_cloud_opt_in(ledger, monkeypatch, capsys):
    cli = ["reporelay", "--project", str(ledger.root), "--profile", "dev", "--env", "ci"]
    args = [*cli, "ask", "what?", "--handoff", "tests@1", "--session", "s", "--json"]
    monkeypatch.setenv("OPENAI_BASE_URL", "https://invalid.example/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    monkeypatch.setattr(sys, "argv", args)
    before = ledger.db.read_bytes()
    main()
    preview = json.loads(capsys.readouterr().out)
    assert preview["status"] == "preview" and "run-tests" not in str(preview)
    assert ledger.db.read_bytes() == before
    monkeypatch.setattr(sys, "argv", [*args, "--o"])
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 2
    monkeypatch.setattr(sys, "argv", [*args, "--openai"])
    with pytest.raises(SystemExit):
        main()
    assert json.loads(capsys.readouterr().out)["reason"] == "unsafe_sdk_config"
    monkeypatch.setattr(sys, "argv", [*cli, "clear-session", "s"])
    main()
    with ledger.connection() as conn:
        assert focus.load(conn, ledger.scope, "s") == focus.Focus(1)
