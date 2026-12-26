"""Public CLI and release-level regressions. Only use synthetic inputs."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from paicli.relay.cli import main
from paicli.relay.extract import propose
from paicli.relay.store import Conflict, Ledger


def test_environment_alias_and_concurrent_writes(tmp_path):
    def ledger(env):
        return Ledger(tmp_path / "db", tmp_path, "dev", environment=env)

    local, ci = ledger("local"), ledger("ci")
    ci.write("test.command", "测试命令 CI_ONLY", expected=0)
    local.write("local.test.command", "测试命令 A", expected=0)
    assert local.lookup("test.command")["value"] == "测试命令 A"

    def change(i):
        try:
            return ledger("local").write("test.command", f"测试命令 B{i}", expected=1)
        except Conflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert set(pool.map(change, range(2))) == {None, 2}
    assert "CI_ONLY" not in local.brief("测试命令").payload
    assert "CI_ONLY" in ci.brief("测试命令").payload
    assert ci.lookup("test.command")["version"] == 1
    with pytest.raises(ValueError):
        ci.write("local.test.command", "conflict", expected=0)
    with pytest.raises(ValueError):
        local.write("ci.local", "ambiguous", expected=0)
    assert not ledger("shared").brief("测试命令").records


def test_retries_do_not_extend_ttl_or_resurrect(tmp_path):
    store = Ledger(tmp_path / "db", tmp_path, "dev", environment="local", clock=lambda: 100)

    def submit(text):
        return store.write("test.command", text, expected=0, operation_id="op1", ttl=30)

    assert submit("a") == 1
    store.clock = lambda: 120
    assert submit("a") == 1
    with pytest.raises(Conflict):
        submit("b")
    store.clock = lambda: 131
    assert store.lookup("test.command")["state"] == "expired"
    store.write("test.command", None, expected=1, operation_id="op2")
    assert submit("a") == 1
    assert store.lookup("test.command")["state"] == "deleted"
    assert "value" not in store.lookup("test.command")
    assert len(store.history("test.command")) == 1


def test_verified_field_and_plain_file_have_distinct_policy(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nrequires-python=">=3.11"\n')
    ledger = Ledger(tmp_path / "db", tmp_path, "local", environment="shared")
    digest, fields = propose(tmp_path)
    key = "python.requires"
    with pytest.raises(Conflict):
        ledger.write(key, "unsupported", expected=0, evidence=path.name, reviewed_digest=digest)
    ledger.write(key, fields[key], expected=0, evidence=path.name, reviewed_digest=digest)
    ledger.write("custom.note", "Python 配置", expected=0, evidence=path.name)
    path.write_text('[project]\nrequires-python=">=3.11"\nname="repo"\n')
    assert ledger.lookup(key)["state"] == "current"
    assert ledger.lookup("custom.note")["state"] == "source_changed"
    path.write_text('[project]\nrequires-python=">=3.12"\n')
    assert ledger.lookup(key)["state"] == "source_changed"
    assert not ledger.brief("Python").records


def test_cli_asks_for_scope_and_never_replies_with_stale_value(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))

    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["reporelay", "--project", str(tmp_path), *args])
        main()
        return capsys.readouterr().out

    with pytest.raises(SystemExit) as e:
        cli("get", "test.command")
    assert e.value.code == 2 and "--env" in capsys.readouterr().err
    for env in ("local", "ci"):
        cli("--env", env, "remember", "test.command", env, "--expect", "0", "--operation-id", "id")
    assert json.loads(cli("--env", "ci", "get", "test.command"))["value"] == "ci"
    cli("--env", "local", "forget", "test.command", "--expect", "1")
    with pytest.raises(SystemExit) as e:
        cli("--env", "local", "get", "test.command")
    assert e.value.code == 1 and "value" not in json.loads(capsys.readouterr().out)
    assert json.loads(cli("--env", "ci", "get", "test.command"))["value"] == "ci"


def test_single_key_reads_only_fetch_the_latest_revision(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import contextmanager

    book = Ledger(tmp_path / "db", tmp_path, "dev", environment="ci")
    book.write("test.command", "pytest", expected=0)
    book.write("test.command", "pytest -q", expected=1)
    book.write("custom.policy", "isolated", expected=0)

    # 观察 SQLite 实际交给 Python 的记录，不依赖 SQL 写法或查询耗时。
    fetched = []
    connect = book.connection

    def observe(cursor, values):
        row = sqlite3.Row(cursor, values)
        fetched.append((row["name"], row["rev"]))
        return row

    @contextmanager
    def traced_connection():
        with connect() as conn:
            conn.row_factory = observe
            yield conn

    monkeypatch.setattr(book, "connection", traced_connection)
    assert book.lookup("ci.test.command")["value"] == "pytest -q"
    assert book.current("test.command", 2)
    assert not book.current("ci.test.command", 1)
    assert book.lookup("custom.unknown")["state"] == "missing"
    assert fetched == [("test.command", 2)] * 3
