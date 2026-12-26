"""受控动作只验证逐问引用和交付边界，不评价模型是否正确理解了问题。"""

import asyncio
import json

import pytest

from paicli.relay import focus
from paicli.relay.agent import Decision, ask
from paicli.relay.handoff import compose, retire
from paicli.relay.store import Ledger

PARTS = ("first?", "second?")
READ_TESTS = Decision("read_handoff", {"binding": "tests@1"})
READ_LINT = Decision("read_handoff", {"binding": "lint@1"})
COMMAND = "tests@1/test.command"
LINT = "lint@1/custom.lint"


@pytest.fixture
def ledger(tmp_path):
    book = Ledger(tmp_path / "ledger.db", tmp_path, "dev", environment="ci")
    (tmp_path / "policy.md").write_text("approved", encoding="utf-8")
    book.write("test.command", "run-tests", expected=0)
    book.write("custom.policy", "sandbox only", expected=0, evidence="policy.md")
    book.write("custom.lint", "check-code", expected=0)
    book.write("custom.rule", "strict", expected=0)
    compose(book, "tests", {"test.command": 1, "custom.policy": 1}, expected=0)
    compose(book, "lint", {"custom.lint": 1, "custom.rule": 1}, expected=0)
    return book


def run(ledger, *actions, parts=PARTS):
    turns = []

    async def decide(turn):
        turns.append(turn)
        action = actions[len(turns) - 1]
        return action() if callable(action) else action

    question = " ".join(parts) if parts else "first?"
    result = asyncio.run(
        ask(ledger, question, ["tests@1", "lint@1"], session="s", parts=parts, decide=decide)
    )
    return result, turns


def saved(ledger):
    with ledger.connection() as conn:
        return focus.load(conn, ledger.scope, "s")


def test_coverage_preserves_part_ids_across_reads_and_delivers_complete_groups(ledger):
    coverage = {"q2": [LINT], "q1": [COMMAND]}
    result, turns = run(ledger, READ_LINT, READ_TESTS, Decision("finish", coverage))
    assert result["status"] == "answered" and result["shared_only"] == []
    assert result["coverage"] == coverage and result["missing"] == []
    assert len(turns) == 3
    assert set(saved(ledger).refs) == {COMMAND, LINT}
    for turn in turns:
        assert turn.parts == ("q1", "q2")
        assert json.loads(turn.payload)["parts"] == {"q1": "first?", "q2": "second?"}
    assert {row["key"]: (row["value"], row["selected"]) for row in result["records"]} == {
        "test.command": ("run-tests", True),
        "custom.policy": ("sandbox only", False),
        "custom.lint": ("check-code", True),
        "custom.rule": ("strict", False),
    }


@pytest.mark.parametrize(
    "first, flagged",
    [
        ([COMMAND], ["q1", "q2"]),
        ([COMMAND, "tests@1/custom.policy"], ["q2"]),
    ],
)
def test_shared_only_sources_need_review_without_writeback(ledger, first, flagged):
    coverage = {"q1": first, "q2": [COMMAND]}
    result, _ = run(ledger, READ_TESTS, Decision("finish", coverage))
    assert result["status"] == "needs_review" and result["shared_only"] == flagged
    assert result["records"] == [] and result["missing"] == []
    assert "run-tests" not in str(result) and saved(ledger) == focus.Focus()


def test_different_group_names_do_not_turn_one_fact_into_two(ledger):
    compose(ledger, "lint", {"custom.lint": 1, "test.command": 1}, expected=1)
    actions = iter(
        [
            READ_TESTS,
            Decision("read_handoff", {"binding": "lint@2"}),
            Decision("finish", {"q1": [COMMAND], "q2": ["lint@2/test.command"]}),
        ]
    )

    async def send(_turn):
        return next(actions)

    result = asyncio.run(
        ask(ledger, " ".join(PARTS), ["tests@1", "lint@2"], parts=PARTS, session="s", decide=send)
    )
    assert result["status"] == "needs_review" and result["shared_only"] == ["q1", "q2"]
    assert result["records"] == [] and saved(ledger) == focus.Focus()


def test_shared_plus_distinct_evidence_is_allowed(ledger):
    policy = "tests@1/custom.policy"
    coverage = {"q1": [COMMAND, policy], "q2": [COMMAND, LINT]}
    result, _ = run(ledger, READ_TESTS, READ_LINT, Decision("finish", coverage))
    assert result["status"] == "answered"
    assert result["refs"] == [COMMAND, policy, LINT] and len(result["records"]) == 4


@pytest.mark.parametrize("missing", ["q1", "q2"])
def test_incomplete_preserves_previous_single_question_session(ledger, missing):
    prior, turns = run(ledger, READ_LINT, Decision("finish", {"refs": [LINT]}), parts=())
    assert prior["status"] == "answered" and all(turn.parts == () for turn in turns)
    assert not {"coverage", "missing", "stage"}.intersection(prior)
    coverage = {key: [] if key == missing else [COMMAND] for key in ("q1", "q2")}
    result, turns = run(ledger, READ_TESTS, Decision("finish", coverage))
    assert len(turns) == 2
    assert result["status"] == "incomplete" and result["reason"] == "missing_evidence"
    assert result["coverage"] == coverage and result["missing"] == [missing]
    assert result["records"] == [] and "run-tests" not in str(result)
    assert saved(ledger) == focus.Focus(1, (LINT,))


@pytest.mark.parametrize(
    "arguments",
    [
        {"q1": [COMMAND]},
        {"q1": [COMMAND], "q2": [], "q3": []},
        {"q1": [COMMAND], "q2": [LINT]},
        {"q1": [], "q2": ["tests@2/test.command"]},
        {"q1": [COMMAND, COMMAND], "q2": []},
        {"q1": [COMMAND], "q2": COMMAND},
        {"refs": [COMMAND]},
    ],
)
def test_invalid_actions_do_not_become_coverage_reports(ledger, arguments):
    result, _ = run(ledger, READ_TESTS, Decision("finish", arguments))
    assert result["status"] == "blocked" and result["reason"] == "invalid_action"
    assert result["records"] == [] and "coverage" not in result
    assert saved(ledger) == focus.Focus()


@pytest.mark.parametrize("reason", ["session_changed", "source_changed", "missing"])
def test_recheck_takes_precedence_over_missing_evidence(ledger, reason):
    def during_call():
        if reason == "session_changed":
            focus.clear(ledger, "s")
        elif reason == "missing":
            retire(ledger, "tests", expected=1)
        else:
            (ledger.root / "policy.md").write_text("revised", encoding="utf-8")
        return Decision("finish", {"q1": [COMMAND], "q2": []})

    result, _ = run(ledger, READ_TESTS, during_call)
    assert result["status"] == "blocked" and result["reason"] == reason
    assert result["records"] == [] and "coverage" not in result
    assert "run-tests" not in str(result)
    assert saved(ledger) == focus.Focus(int(reason == "session_changed"))
