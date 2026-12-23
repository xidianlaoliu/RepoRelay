"""All-or-nothing reads of an explicitly reviewed group of project facts."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from paicli.relay import handoff
from paicli.relay.store import Conflict, Ledger

COMMAND = "test.command"
POLICY = "custom.test.policy"
RUN = "uv run pytest -q"
RULE = "isolated database required"
SOURCES = {COMMAND: 1, POLICY: 1}


@pytest.fixture
def book(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db", tmp_path, "dev", environment="local")
    ledger.write(COMMAND, RUN, expected=0)
    ledger.write(POLICY, RULE, expected=0)
    return ledger


def assert_blocked(result):
    assert result["status"] == "blocked"
    assert result["reasons"] and not result["records"]
    # Even debug fields must not expose a partial command or withdrawn policy.
    output = json.dumps(result)
    assert RUN not in output and RULE not in output


def test_reopen_and_approve_new_revision(book):
    assert handoff.compose(book, "tests", SOURCES, expected=0) == 1
    other = Ledger(book.db, book.root, "dev", environment="local")
    ready = handoff.resolve(other, "tests")
    assert ready["status"] == "ready" and ready["revision"] == 1
    assert {r["key"]: (r["version"], r["value"]) for r in ready["records"]} == {
        COMMAND: (1, RUN),
        POLICY: (1, RULE),
    }

    other.write(POLICY, "ephemeral container only", expected=1)
    assert_blocked(handoff.resolve(book, "tests"))
    with pytest.raises((Conflict, ValueError)):
        handoff.compose(book, "tests", SOURCES, expected=1)
    updated = {COMMAND: 1, POLICY: 2}
    with pytest.raises(Conflict):
        handoff.compose(book, "tests", updated, expected=0)
    assert handoff.compose(book, "tests", updated, expected=1) == 2
    fresh = handoff.resolve(other, "tests")
    assert fresh["status"] == "ready" and fresh["revision"] == 2
    assert {r["key"]: r["version"] for r in fresh["records"]} == updated


@pytest.mark.parametrize(
    "sources",
    [
        {COMMAND: 1},
        {COMMAND: 1, "local.test.command": 1},
        {COMMAND: 1, "custom.missing": 1},
        {"ci.test.command": 1, POLICY: 1},
    ],
)
def test_reject_invalid_binding_without_creating_it(book, sources):
    with pytest.raises(ValueError):
        handoff.compose(book, "tests", sources, expected=0)
    assert handoff.resolve(book, "tests")["status"] == "missing"


@pytest.mark.parametrize("difference", ["project", "profile", "environment"])
def test_same_keys_and_versions_do_not_share_handoffs(book, difference):
    handoff.compose(book, "tests", SOURCES, expected=0)
    project = book.root
    if difference == "project":
        project = project / "another"
        project.mkdir()
    profile = "guest" if difference == "profile" else "dev"
    env = "ci" if difference == "environment" else "local"
    other = Ledger(book.db, project, profile, environment=env)
    other.write(COMMAND, "CI command", expected=0)
    other.write(POLICY, "different policy", expected=0)
    result = handoff.resolve(other, "tests")
    assert result["status"] == "missing" and not result["records"]
    assert handoff.compose(other, "tests", SOURCES, expected=0) == 1
    assert {r["value"] for r in handoff.resolve(book, "tests")["records"]} == {RUN, RULE}


def test_same_text_after_forget_still_needs_approval(book):
    handoff.compose(book, "tests", SOURCES, expected=0)
    book.write(POLICY, None, expected=1)
    assert_blocked(handoff.resolve(book, "tests"))
    assert book.write(POLICY, RULE, expected=2) == 3
    assert_blocked(handoff.resolve(book, "tests"))


def test_expiry_is_checked_on_read_and_bind(book):
    book.clock = lambda: 100
    book.write(POLICY, RULE, expected=1, ttl=5)
    refs = {COMMAND: 1, POLICY: 2}
    handoff.compose(book, "tests", refs, expected=0)
    assert handoff.resolve(book, "tests")["status"] == "ready"
    book.clock = lambda: 105
    assert_blocked(handoff.resolve(book, "tests"))
    with pytest.raises(ValueError):
        handoff.compose(book, "fresh", refs, expected=0)


def test_source_file_can_change_without_revision_change(book):
    file = book.root / "policy.md"
    file.write_text(RULE, encoding="utf-8")
    book.write(POLICY, RULE, evidence=file.name, expected=1)
    refs = {COMMAND: 1, POLICY: 2}
    handoff.compose(book, "tests", refs, expected=0)
    file.write_text("new policy", encoding="utf-8")
    assert_blocked(handoff.resolve(book, "tests"))
    with pytest.raises(ValueError):
        handoff.compose(book, "fresh", refs, expected=0)
    file.unlink()
    assert_blocked(handoff.resolve(book, "tests"))


def test_budget_must_fit_both_sources(book):
    handoff.compose(book, "tests", SOURCES, expected=0)
    assert_blocked(handoff.resolve(book, "tests", budget=150))
    assert handoff.resolve(book, "tests", budget=1200)["status"] == "ready"


def test_retire_preserves_source_facts_and_prevents_stale_recreation(book):
    handoff.compose(book, "tests", SOURCES, expected=0)
    with pytest.raises(Conflict):
        handoff.retire(book, "tests", expected=0)
    assert handoff.retire(book, "tests", expected=1) == 2
    assert not handoff.resolve(book, "tests")["records"]
    assert book.lookup(COMMAND)["value"] == RUN
    assert book.lookup(POLICY)["value"] == RULE
    with pytest.raises(Conflict):
        handoff.compose(book, "tests", SOURCES, expected=0)
    assert handoff.compose(book, "tests", SOURCES, expected=2) == 3


def test_competing_creates_return_only_winning_sources(book):
    backup = "custom.alternative"
    book.write(backup, "manual review", expected=0)
    gate = Barrier(2)

    def create(key):
        other = Ledger(book.db, book.root, "dev", environment="local")
        gate.wait(timeout=10)
        try:
            handoff.compose(other, "tests", {COMMAND: 1, key: 1}, expected=0)
        except Conflict:
            return None
        return key

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = list(filter(None, pool.map(create, (POLICY, backup))))
    assert len(winners) == 1
    ready = handoff.resolve(book, "tests")
    assert ready["revision"] == 1
    assert {r["key"] for r in ready["records"]} == {COMMAND, winners[0]}


def test_one_snapshot_during_concurrent_wal_update(book, monkeypatch):
    # Commit a new command between reading the two sources. The next call must see the change.
    with book.connection() as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    handoff.compose(book, "tests", SOURCES, expected=0)
    writer = Ledger(book.db, book.root, "dev", environment="local")
    status = book._status
    advanced = False

    def during_read(row):
        nonlocal advanced
        if not advanced:
            advanced = True
            writer.write(COMMAND, "updated command", expected=1)
        return status(row)

    monkeypatch.setattr(book, "_status", during_read)
    first = handoff.resolve(book, "tests")
    assert first["status"] == "ready"
    assert first["references"] == SOURCES
    assert {r["value"] for r in first["records"]} == {RUN, RULE}
    after = handoff.resolve(book, "tests")
    assert_blocked(after)
    assert after["reasons"] == {COMMAND: "version_changed"}


def test_repeated_compose_and_exact_budget(book):
    from paicli.relay.store import _serialize

    handoff.compose(book, "tests", SOURCES, expected=0)
    assert handoff.compose(book, "tests", {POLICY: 1, "local.test.command": 1}, expected=1) == 1
    records = handoff.resolve(book, "tests")["records"]
    n = len("\n".join(map(_serialize, records)))
    assert handoff.resolve(book, "tests", budget=n)["status"] == "ready"
    assert_blocked(handoff.resolve(book, "tests", budget=n - 1))
    with book.connection() as conn:
        raw = conn.execute("SELECT refs FROM handoffs").fetchone()[0]
        assert json.loads(raw) == SOURCES and RUN not in raw and RULE not in raw


def test_cli_exit_and_blocked_json(tmp_path, monkeypatch, capsys):
    import sys

    from paicli.relay.cli import main

    monkeypatch.setenv("HOME", str(tmp_path))

    def run(*args, rc=0):
        monkeypatch.setattr(
            sys, "argv", ["reporelay", "--project", str(tmp_path), "--env", "local", *args]
        )
        if rc:
            with pytest.raises(SystemExit) as exc:
                main()
            assert exc.value.code == rc
        else:
            main()
        return capsys.readouterr().out

    for k, v in [(COMMAND, RUN), (POLICY, RULE)]:
        run("remember", k, v, "--expect", "0")
    for invalid in ("test.command@1", "custom.bad", "test.command@0"):
        run(
            "compose",
            "tests",
            "--source",
            "test.command@1",
            "--source",
            invalid,
            "--expect",
            "0",
            rc=2,
        )
    run(
        "compose", "tests", "--source", "test.command@1", "--source", POLICY + "@1", "--expect", "0"
    )
    assert json.loads(run("handoff", "tests", "--json"))["status"] == "ready"
    run("forget", POLICY, "--expect", "1")
    blocked = json.loads(run("handoff", "tests", "--json", rc=1))
    assert_blocked(blocked)
    assert blocked["reasons"] == {POLICY: "deleted"}
    run("retire", "tests", "--expect", "1")
    result = json.loads(run("handoff", "tests", "--json", rc=1))
    assert result["status"] == "missing" and result["revision"] == 2
