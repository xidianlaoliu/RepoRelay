"""维护者可查看关系阻塞点，问答只得到原因码。"""

import asyncio
import json
import sys
from dataclasses import asdict

import pytest

from paicli.relay.agent import ask
from paicli.relay.cli import main
from paicli.relay.graph_types import Kind
from paicli.relay.handoff import compose, plan
from paicli.relay.relations import link
from paicli.relay.review import Issue, diagnose
from paicli.relay.store import Ledger


@pytest.fixture
def ledger(tmp_path):
    book = Ledger(tmp_path / ".reporelay/decisions.db", tmp_path, "dev", environment="ci")
    for key in "abcdef":
        book.write("custom." + key, "private-" + key, expected=0)
    for label, pair in {"one": "ab", "two": "cd", "other": "ef"}.items():
        compose(book, label, {"custom." + key: 1 for key in pair}, expected=0)
    return book


def test_missing_dependency_diagnostic_only_on_local_read(ledger, monkeypatch, capsys):
    link(ledger, Kind.REQUIRES, "custom.a", "custom.c", source_rev=1, target_rev=1, expected=0)
    before = ledger.db.read_bytes()
    args = ["one@1", "two@1"]
    result = asyncio.run(ask(ledger, "query", args))
    assert result["reason"] == "dependency_required"
    assert "custom.c" not in json.dumps(result)
    problem = diagnose(ledger, args)
    assert problem == Issue(
        "dependency_required",
        ("one@1",),
        ("custom.a@1", "custom.c@1"),
        ("plan", "--source", "custom.a@1", "--source", "custom.b@1"),
    )
    assert "private-" not in str(problem)
    monkeypatch.setenv("HOME", str(ledger.root))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "reporelay",
            "--project",
            str(ledger.root),
            "--env",
            "ci",
            "--profile",
            "dev",
            "diagnose",
            "--handoff",
            "one@1",
            "--handoff",
            "two@1",
            "--json",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    output = json.loads(capsys.readouterr().out)
    assert output == {"status": "blocked", **json.loads(json.dumps(asdict(problem)))}
    assert before == ledger.db.read_bytes()
    preview = plan(ledger, {"custom.a": 1, "custom.b": 1})
    assert preview.status == "ready" and preview.references["custom.c"] == 1
    assert diagnose(ledger, args) == problem


@pytest.mark.parametrize("target,affected", [("b", ("one@1",)), ("d", ("one@1", "two@1"))])
def test_only_affected_bindings_shown_when_conflict_is_reversed(ledger, target, affected):
    labels = ["one@1", "other@1", "two@1"]
    assert diagnose(ledger, labels) is None
    link(
        ledger,
        Kind.CONFLICTS,
        "custom." + target,
        "custom.a",
        source_rev=1,
        target_rev=1,
        expected=0,
    )
    assert diagnose(ledger, labels) == Issue(
        "dependency_conflict",
        affected,
        ("custom.a@1", f"custom.{target}@1"),
    )
    assert asyncio.run(ask(ledger, "why", labels))["reason"] == "dependency_conflict"


def test_new_pin_and_wrong_scope_do_not_reveal_new_members(ledger):
    compose(ledger, "one", {"custom.c": 1, "custom.e": 1}, expected=1)
    assert diagnose(ledger, ["one@1"]) == Issue("handoff_changed", ("one@1",))
    view = Ledger(ledger.db, ledger.root, "other", environment="ci", read_only=True)
    assert diagnose(view, ["one@2"]) == Issue("missing", ("one@2",))
    for labels in ([], ["one@1", "one@2"], ["one@2"] * 5):
        with pytest.raises(ValueError):
            diagnose(ledger, labels)
