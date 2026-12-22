"""受控 TOML 输入，区分文件快照变化与可提取字段的变化。"""

import hashlib

import pytest

from paicli.relay.extract import evidence_digest, propose, reviewed_field


def test_confirm_uses_same_snapshot_and_recheck_ignores_unrelated_edits(tmp_path):
    source = tmp_path / "pyproject.toml"
    original = '[project]\nrequires-python=">=3.11"\n[tool.ruff]\nline-length=88\n'
    source.write_text(original)
    before, text, digest = reviewed_field(tmp_path, "python.requires")
    assert text == "项目要求的 Python 版本：>=3.11"
    assert before == hashlib.sha256(original.encode()).hexdigest()
    assert len(digest) == 64 and digest != before
    old_width = evidence_digest(tmp_path, "ruff.width")
    source.write_text(
        "# moved\n[tool.ruff]\nline-length = 100\n[project]\nrequires-python = '>=3.11'\n"
    )
    assert propose(tmp_path)[0] != before
    assert evidence_digest(tmp_path, "python.requires") == digest
    assert evidence_digest(tmp_path, "ruff.width") != old_width
    source.write_text(original.replace("3.11", "3.12"))
    assert evidence_digest(tmp_path, "python.requires") != digest


def test_order_and_list_boundaries_are_preserved(tmp_path):
    source = tmp_path / "pyproject.toml"
    states = []
    for value in ('["a","b"]', '["b","a"]', '["a、b"]'):
        source.write_text("[tool.pytest.ini_options]\ntestpaths=" + value)
        states.append(reviewed_field(tmp_path, "tests.paths"))
    assert states[0][1] == states[2][1]
    assert len({row[2] for row in states}) == 3


@pytest.mark.parametrize(
    "config,key",
    [
        ('[project]\nname="example"', "python.requires"),
        ('[project]\nrequires-python="  "', "python.requires"),
        ('[project]\nrequires-python="bad\\nname"', "python.requires"),
        ('[project]\nrequires-python="' + "a" * 2048 + '"', "python.requires"),
        ("[tool.ruff]\nline-length=true", "ruff.width"),
        ("[tool.ruff]\nline-length=0", "ruff.width"),
        ('[tool.pytest.ini_options]\ntestpaths=[""]', "tests.paths"),
        ('[tool.pytest.ini_options]\ntestpaths=["a", 2]', "tests.paths"),
        ('[tool.pytest.ini_options]\ntestpaths=["a\\u001b"]', "tests.paths"),
        ('[project]\ndescription="not a supported key"', "project.description"),
    ],
)
def test_missing_or_invalid_field_cannot_be_approved(tmp_path, config, key):
    (tmp_path / "pyproject.toml").write_text(config)
    assert key not in propose(tmp_path)[1]
    with pytest.raises(ValueError):
        evidence_digest(tmp_path, key)


@pytest.mark.parametrize("raw", [b"\xff", b"[tool.ruff", b"#" * 2_000_001])
def test_invalid_source(tmp_path, raw):
    (tmp_path / "pyproject.toml").write_bytes(raw)
    with pytest.raises(ValueError):
        propose(tmp_path)
    with pytest.raises(ValueError):
        evidence_digest(tmp_path, "ruff.width")


def test_missing_and_symlink_sources(tmp_path):
    source = tmp_path / "pyproject.toml"
    with pytest.raises(ValueError):
        evidence_digest(tmp_path, "ruff.width")
    other = tmp_path / "notes.toml"
    other.write_text("[tool.ruff]\nline-length=80")
    source.symlink_to(other)
    with pytest.raises(ValueError):
        propose(tmp_path)
