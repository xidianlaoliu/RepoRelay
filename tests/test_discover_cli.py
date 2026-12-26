"""从本地查找到按版本核对，再到问答预览。全程只用临时账本。"""

import json
import sys

import pytest

from paicli.relay import retrieval
from paicli.relay.cli import main

COMMAND = "uv run pytest -q"
POLICY = "isolated database only"
QUERY = "pytest querycanary"


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    prefix = ["reporelay", "--project", str(tmp_path), "--profile", "dev", "--env", "local"]

    def run(*args, rc=0):
        monkeypatch.setattr(sys, "argv", [*prefix, *args])
        if rc:
            with pytest.raises(SystemExit) as exc:
                main()
            assert exc.value.code == rc
        else:
            main()
        output = capsys.readouterr()
        assert rc == 2 or not output.err
        return output.out

    return run


def compose(cli, name, policy, expected="0"):
    cli("compose", name, "--source", "test.command@1", "--source", policy, "--expect", expected)


@pytest.fixture
def ready(cli, tmp_path):
    source = tmp_path / "private-guide.md"
    source.write_text(COMMAND, encoding="utf-8")
    cli("remember", "test.command", COMMAND, "--evidence", source.name, "--expect", "0")
    cli("remember", "custom.policy", POLICY, "--expect", "0")
    compose(cli, "tests", "custom.policy@1")
    return cli


def test_discover_does_not_bootstrap_missing_ledger(cli, tmp_path):
    result = json.loads(cli("discover", QUERY, "--json", rc=1))
    assert result == {"status": "unavailable", "candidates": []}
    assert not (tmp_path / ".reporelay").exists()


def test_directory_only_then_review_and_preview(ready, tmp_path):
    db = tmp_path / ".reporelay" / "decisions.db"
    before = db.read_bytes()
    result = json.loads(ready("discover", QUERY, "--json"))
    assert result == {
        "status": "found",
        "candidates": [{"binding": "tests@1", "matches": {"test.command": 1}}],
    }
    text = ready("discover", QUERY)
    assert "tests@1" in text and "test.command" in text
    hidden = (COMMAND, POLICY, "custom.policy", "private-guide.md", "querycanary", str(tmp_path))
    assert all(value not in text for value in hidden)
    assert db.read_bytes() == before

    binding = result["candidates"][0]["binding"]
    name, revision = binding.split("@")
    pinned = ("handoff", name, "--revision", revision, "--json")
    review = json.loads(ready(*pinned))
    assert review["status"] == "ready" and review["revision"] == 1
    assert {row["value"] for row in review["records"]} == {COMMAND, POLICY}
    preview = json.loads(ready("ask", QUERY, "--handoff", binding, "--json"))
    assert preview["status"] == "preview" and set(preview["catalog"]) == {binding}
    assert db.read_bytes() == before

    ready("remember", "custom.policy", "updated rule", "--expect", "1")
    compose(ready, name, "custom.policy@2", "1")
    stale = json.loads(ready(*pinned, rc=1))
    assert stale["status"] == "blocked" and stale["records"] == []
    assert stale["reasons"] == {"$group": "handoff_changed"}
    latest = json.loads(ready("handoff", name, "--json"))
    assert latest["status"] == "ready" and latest["revision"] == 2
    assert {row["value"] for row in latest["records"]} == {COMMAND, "updated rule"}


def test_default_limit_and_budget_apply_to_complete_groups(ready):
    for name in ("beta", "ci", "dev", "extra"):
        compose(ready, name, "custom.policy@1")
    ready("remember", "custom.long", "x" * 1200, "--expect", "0")
    compose(ready, "alpha", "custom.long@1")

    def bindings(*args):
        result = json.loads(ready("discover", QUERY, "--json", *args))
        return [item["binding"] for item in result["candidates"]]

    assert bindings() == ["beta@1", "ci@1", "dev@1", "extra@1"]
    assert bindings("--budget", "6000", "--limit", "1") == ["alpha@1"]


def test_empty_and_optional_local_ranking(ready, tmp_path, monkeypatch):
    empty = {"status": "empty", "candidates": []}
    miss = json.loads(ready("discover", "unrelated", "--json", rc=1))
    assert miss == {**empty, "reason": "no_match"}
    small = json.loads(ready("discover", QUERY, "--budget", "1", "--json", rc=1))
    assert small == {**empty, "reason": "no_eligible_groups"}

    def semantic(query, documents, model_dir):
        assert model_dir == tmp_path
        return ["test.command"]

    monkeypatch.setattr(retrieval, "_semantic", semantic)
    args = ("discover", "unrelated", "--limit", "1", "--bge", str(tmp_path), "--json")
    assert json.loads(ready(*args))["candidates"][0]["binding"] == "tests@1"

    def change_source(*args):
        (tmp_path / "private-guide.md").write_text("new evidence", encoding="utf-8")
        return semantic(*args)

    monkeypatch.setattr(retrieval, "_semantic", change_source)
    assert json.loads(ready(*args, rc=1)) == {**empty, "reason": "changed"}


@pytest.mark.parametrize(
    "args",
    [
        ("discover", QUERY, "--limit", "0"),
        ("discover", QUERY, "--limit", "21"),
        ("discover", QUERY, "--budget", "0"),
        ("discover", QUERY, "--budget", "6001"),
        ("discover", "  "),
        ("discover", QUERY, "--session", "s"),
        ("handoff", "tests", "--revision", "0"),
    ],
)
def test_reject_invalid_options(ready, args):
    ready(*args, rc=2)


def test_missing_bge_never_discloses_path_or_falls_back(ready, tmp_path):
    output = ready("discover", QUERY, "--bge", str(tmp_path / "private-model"), "--json", rc=1)
    assert json.loads(output) == {
        "status": "unavailable",
        "reason": "ranking_failed",
        "candidates": [],
    }
