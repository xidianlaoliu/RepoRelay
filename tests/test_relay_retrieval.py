from pathlib import Path

import pytest

from paicli.relay import retrieval

DOCS = {"ci": "运行测试 uv run pytest", "dev": "服务启动 uvicorn"}


def test_mixed_language_and_absence():
    assert retrieval.rank("怎么运行测试？", DOCS)[0].key == "ci"
    assert retrieval.rank("ＰＹＴＥＳＴ", DOCS)[0].key == "ci"
    assert retrieval.rank("这个项目今天下雨吗？", DOCS) == []
    assert retrieval.rank(" ", DOCS) == []
    assert retrieval.rank("项目", {}) == []


def test_safe_query_and_stable_order():
    docs = {"z": "uv run", "a": "uv run"}
    hits = retrieval.rank('uv" NOT (', docs)
    assert [hit.key for hit in hits] == ["a", "z"]
    assert all(hit.semantic_rank is None for hit in hits)
    assert retrieval.rank("uv", {"skill": "审批"}) == []


def test_rrf_records_both_ranks(monkeypatch):
    docs = {**DOCS, "logs": "CI pytest 检查流程"}
    monkeypatch.setattr(retrieval, "_semantic", lambda *_: ["dev", "logs"])
    result = retrieval.rank("pytest", docs, model_dir=Path("test"))
    assert result[0].key == "logs"
    assert result[0].semantic_rank == 2
    assert result[0].lexical_rank in (1, 2)
    assert result[0].score == pytest.approx(1 / (60 + result[0].lexical_rank) + 1 / 62)
    assert {h.key for h in result} == set(docs)


def test_reject_unverified_model(tmp_path):
    (tmp_path / "onnx").mkdir()
    (tmp_path / "onnx" / "model_quantized.onnx").write_bytes(b"not a BGE model")
    with pytest.raises(ValueError, match="BGE"):
        retrieval.rank("pytest", DOCS, model_dir=tmp_path)
