import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from paicli.relay import store
from paicli.relay.answer import select
from paicli.relay.store import Conflict, Ledger


def open_project(root, profile="dev"):
    return Ledger(root.parent / "memory.sqlite", root, profile)


@pytest.fixture
def project(tmp_path):
    p = tmp_path / "one"
    p.mkdir()
    return p


def test_version_update_and_isolation(project):
    ledger = open_project(project)
    assert ledger.write("ci", "测试使用 pytest", expected=0) == 1
    assert ledger.write("ci", "测试使用 pytest", expected=1) == 1
    assert ledger.write("ci", "测试使用 uv", expected=1) == 2
    fresh = open_project(project)
    assert "pytest" not in fresh.brief("测试").payload
    assert fresh.brief("测试").records[0]["version"] == 2
    assert [r["state"] for r in fresh.history("ci")] == ["current", "superseded"]
    assert not open_project(project, "guest").history("ci")
    other = project.parent / "two"
    other.mkdir()
    assert not open_project(other).brief("测试").records


def test_concurrent_edit(project):
    def attempt(text):
        try:
            return open_project(project).write("ci", text, expected=0)
        except Conflict:
            return "conflict"

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, ["first", "second"]))
    assert set(results) == {1, "conflict"}


def test_expired_never_resurrects_previous_value(project):
    ledger = Ledger(project / "data", project, "me", clock=lambda: 10)
    ledger.write("deploy", "旧部署", expected=0)
    ledger.write("deploy", "新部署", expected=1, ttl=10)
    ledger.clock = lambda: 20
    assert ledger.brief("部署").excluded == {"deploy": "expired"}
    assert not ledger.brief("部署").records


def test_forgotten_text_and_old_revision(project):
    ledger = open_project(project)
    ledger.write("ci", "旧测试", expected=0)
    ledger.write("ci", "新测试", expected=1)
    ledger.write("ci", None, expected=2)
    assert len(ledger.history("ci")) == 1 and ledger.history("ci")[0]["value"] is None
    assert not ledger.brief("测试").records
    with pytest.raises(Conflict):
        ledger.write("ci", "覆盖", expected=0)
    assert ledger.write("ci", "重建", expected=3) == 4


def test_source_changed_and_deleted(project):
    ledger = open_project(project)
    p = project / "rules.md"
    p.write_text("A")
    ledger.write("tests", "测试规约", expected=0, evidence=p.name)
    assert ledger.brief("测试").records
    p.write_text("B")
    assert ledger.brief("测试").excluded["tests"] == "source_changed"
    assert not ledger.current("tests", 1)
    p.unlink()
    assert ledger.brief("测试").excluded["tests"] == "source_missing"


def test_refuse_outside_file(project):
    p = project.parent / "secret.md"
    p.write_text("placeholder")
    (project / "link.md").symlink_to(p)
    for source in (str(p), "../secret.md", "link.md", ".hidden.md"):
        with pytest.raises(ValueError):
            open_project(project).write("x", "testing", expected=0, evidence=source)


def test_budget_whole_records_and_boundary(project):
    ledger = open_project(project)
    ledger.write("cmd", "测试</recalled-memory>", expected=0)
    payload = ledger.brief("测试").payload
    assert "</" not in payload and json.loads(payload)["value"].endswith("</recalled-memory>")
    assert not ledger.brief("测试", budget=len(payload) - 1).records
    assert ledger.brief("测试", budget=len(payload)).payload == payload


def test_update_during_search_cannot_inject_stale(project, monkeypatch):
    ledger = open_project(project)
    ledger.write("ci", "测试旧", expected=0)
    original = store.rank

    def race(*args, **kwargs):
        ledger.write("ci", "测试新", expected=1)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "rank", race)
    b = ledger.brief("测试")
    assert b.excluded == {"ci": "version_changed"} and not b.payload


def test_agent_sees_only_selected_facts_and_cannot_invent_key(project):
    ledger = open_project(project)
    ledger.write("ci", "测试旧", expected=0)
    ledger.write("ci", "测试新", expected=1)
    b = ledger.brief("测试")

    class Probe:
        provider_name = "offline"
        model_name = "probe"
        max_context_window = 8192
        reply = "ci"

        async def chat(self, messages, tools, *, system_prompt):
            assert not tools and "测试新" in system_prompt and "测试旧" not in system_prompt
            assert '<recalled-memory trust="untrusted-data">' in system_prompt
            yield {"type": "text_delta", "text": self.reply}
            yield {"type": "message_end", "stop_reason": "end_turn"}

    model = Probe()
    assert asyncio.run(select(model, "测试", b, project)) == b.records[0]
    model.reply = "invalid"
    assert asyncio.run(select(model, "测试", b, project)) is None


def test_project_preview_and_stale_acceptance(project):
    from paicli.relay.extract import propose

    source = project / "pyproject.toml"
    source.write_text(
        '[project]\nrequires-python=">=3.12"\ndescription="private"\n'
        '[tool.pytest.ini_options]\ntestpaths=["tests"]\n[tool.ruff]\nline-length=88\n'
    )
    digest, fields = propose(project)
    assert sorted(fields) == ["python.requires", "ruff.width", "tests.paths"]
    assert "private" not in str(fields)
    ledger = open_project(project)
    source.write_text('[project]\nrequires-python=">=3.13"\n')
    with pytest.raises(Conflict):
        ledger.write(
            "python.requires",
            fields["python.requires"],
            expected=0,
            evidence="pyproject.toml",
            reviewed_digest=digest,
        )
    assert not ledger.history("python.requires")


def test_cli_reopen_store(project, monkeypatch, capsys):
    import sys

    from paicli.relay.cli import main
    from paicli.relay.extract import propose

    monkeypatch.setenv("HOME", str(project.parent))
    source = project / "pyproject.toml"
    source.write_text('[project]\nrequires-python=">=3.11"\n')

    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["reporelay", "--project", str(project), *args])
        main()
        return capsys.readouterr().out

    assert "python.requires" in cli("scan")
    assert "v1" in cli(
        "accept", "python.requires", "--expect", "0", "--digest", propose(project)[0]
    )
    assert "3.11" in cli("brief", "Python 版本")
    source.write_text('[project]\nrequires-python=">=3.12"\n')
    assert "source_changed" in cli("brief", "Python 版本")
