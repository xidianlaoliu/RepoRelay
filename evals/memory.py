"""固定中文、英文与无答案手工开发题。无网络，不使用个人数据。"""

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import platform
import re
import tempfile
from collections import Counter
from pathlib import Path

from paicli.memory import MemoryManager
from paicli.relay.answer import LocalReader, select_result
from paicli.relay.retrieval import _semantic, rank
from paicli.relay.store import Ledger

OLD = "订单服务单元测试命令：pytest -q"
FACTS = {
    "test.command": "订单服务单元测试命令：uv run pytest -q",
    "storage.engine": "订单数据库采用 PostgreSQL，迁移使用 Alembic",
    "release.owner": "发布和回滚由当班负责人审批",
    "price.unit": "结算金额统一使用整数分，不能直接保存浮点数",
    "lint.command": "提交前的代码风格检查使用 ruff check",
    "queue.retry": "消息消费失败时最多重试两次",
}
QUESTIONS = {
    "订单服务单元测试命令": "test.command",
    "how can we execute unit tests": "test.command",
    "如何验证程序质量": "test.command",
    "订单数据库迁移": "storage.engine",
    "表结构变更用哪个工具": "storage.engine",
    "发布找谁审批": "release.owner",
    "谁能批准版本回退": "release.owner",
    "结算金额单位": "price.unit",
    "How to store prices?": "price.unit",
    "提交代码前怎么做风格检查": "lint.command",
    "消息失败重试几次": "queue.retry",
    "今天天气怎么样": None,
    "生产服务器 IP 地址": None,
    "北京办公室在哪里": None,
    "deploy server": None,
}


class ReplayReader(LocalReader):
    """评测专用。只固定合成运行时的时间与路径，保留真实 MLX 推理。"""

    prompt_sha256: str | None = None

    async def chat(self, messages, tools, *, system_prompt):
        frozen = re.sub(
            r"(?m)^Current time: .*$",
            "Current time: 2026-01-01T00:00:00+00:00",
            system_prompt,
            count=1,
        )
        frozen = re.sub(
            r"(?m)^Working directory: .*$", "Working directory: /example/orders", frozen, count=1
        )
        raw = json.dumps([frozen, messages[-1].content], ensure_ascii=False)
        self.prompt_sha256 = hashlib.sha256(raw.encode()).hexdigest()
        async for event in super().chat(messages, tools, system_prompt=frozen):
            yield event


def score(rows: list[dict], modes: list[str]) -> dict:
    positive = [r for r in rows if r["target"] is not None]
    negative = [r for r in rows if r["target"] is None]
    scores = {
        m: {
            "correct_top1": sum(r[m][:1] == [r["target"]] for r in positive),
            "hit_in_returned": sum(r["target"] in r[m] for r in positive),
            "empty_on_unanswerable": sum(not r[m] for r in negative),
            "stale_returned": sum("obsolete" in r[m] for r in rows),
        }
        for m in modes
    }
    if "reader" in modes:
        scores["reader"]["answerable_statuses"] = dict(
            Counter(r["reader_status"] for r in positive)
        )
        scores["reader"]["unanswerable_statuses"] = dict(
            Counter(r["reader_status"] for r in negative)
        )
    return {
        "answerable": len(positive),
        "unanswerable": len(negative),
        "scores": scores,
        "rows": rows,
    }


async def run(bge: Path | None, mlx: Path | None) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = MemoryManager(root / "legacy.db", str(root))
        ledger = Ledger(root / "ledger.db", root, "dev")
        base.save(OLD, importance=0.95)
        ledger.write("test.command", OLD, expected=0)
        labels = {OLD: "obsolete"}
        for key, value in FACTS.items():
            labels[value] = key
            base.save(value)
            ledger.write(key, value, expected=int(key == "test.command"))
        current_docs = {k: f"{k} {v}" for k, v in FACTS.items()}
        # 旧值仅使用独立 ID 供判分。索引文本仍用真实业务键，保持与新版相同口径。
        all_docs = {**current_docs, "obsolete": f"test.command {OLD}"}
        reader = ReplayReader(mlx) if mlx else None
        modes = ["legacy", "all_versions_bm25", "current_bm25"]
        if bge:
            modes.extend(["current_bge", "current_hybrid", "hybrid_values_only"])
        if reader:
            modes.append("reader")
        rows = []
        for q, target in QUESTIONS.items():
            brief = ledger.brief(q, limit=3)
            results = {
                "legacy": [labels[r.content] for r in base.search(q, limit=3)],
                "all_versions_bm25": [h.key for h in rank(q, all_docs)[:3]],
                "current_bm25": [r["key"] for r in brief.records],
            }
            if bge:
                results["current_bge"] = _semantic(q, current_docs, bge)[:3]
                brief = ledger.brief(q, limit=3, model_dir=bge)
                results["current_hybrid"] = [r["key"] for r in brief.records]
                results["hybrid_values_only"] = [h.key for h in rank(q, FACTS, model_dir=bge)[:3]]
            row = {"question": q, "target": target, **results}
            if reader:
                reader.prompt_sha256 = None
                result = await select_result(reader, q, brief, root)
                row.update(
                    reader=[result.record["key"]] if result.record else [],
                    reader_status=result.status,
                    prompt_sha256=reader.prompt_sha256,
                )
            rows.append(row)
        packages = (["tokenizers", "onnxruntime", "numpy"] if bge else []) + (
            ["mlx-lm", "mlx"] if reader else []
        )
        return {
            "protocol": "handoff-v2",
            "python": platform.python_version(),
            "versions": {k: importlib.metadata.version(k) for k in packages},
            "reader_input": ("current_hybrid" if bge else "current_bm25") if reader else None,
            **score(rows, modes),
        }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="RepoRelay 合成研发交接评测，默认离线 BM25")
    p.add_argument("--bge", type=Path, help="可选，本地 BGE 模型目录")
    p.add_argument("--mlx", type=Path, help="可选，本地 MLX 选择器目录")
    args = p.parse_args()
    try:
        report = asyncio.run(run(args.bge, args.mlx))
    except (ImportError, FileNotFoundError, ValueError, OSError) as exc:
        p.error(f"请检查模型与本地依赖 ({type(exc).__name__})")
    print(json.dumps(report, ensure_ascii=False, indent=2))
