"""合成输入测读者协议和计分。测试不依赖模型权重。"""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from paicli.relay.answer import select, select_result
from paicli.relay.store import Brief

ROOT = Path(__file__).resolve().parents[1]
CANDIDATES = Brief(
    [{"key": "test.command", "value": "pytest"}], {}, '{"key":"test.command","value":"pytest"}'
)


class Probe:
    model_name = "probe"
    provider_name = "offline"
    max_context_window = 8192

    def __init__(self, reply):
        self.reply = reply
        self.called = 0

    async def chat(self, messages, tools, *, system_prompt):
        self.called += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        if isinstance(self.reply, dict):
            yield self.reply
            return
        yield {"type": "text_delta", "text": self.reply}
        yield {"type": "message_end", "stop_reason": "end_turn"}


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        ("test.command", "selected"),
        ("NONE", "abstained"),
        ("NONE.", "invalid_format"),
        ("unknown.key", "invalid_key"),
        ("", "invalid_format"),
        (TimeoutError(), "timeout"),
        ({"type": "error", "error": RuntimeError()}, "model_error"),
        (RuntimeError(), "model_error"),
        (
            {
                "type": "tool_call_delta",
                "tool_call": {
                    "index": 0,
                    "id": "unwanted",
                    "function": {"name": "read_file", "arguments": "{}"},
                },
            },
            "unexpected_tool",
        ),
    ],
)
def test_reader_status(tmp_path, reply, status):
    probe = Probe(reply)
    result = asyncio.run(select_result(probe, "测试", CANDIDATES, tmp_path))
    assert result.status == status
    assert result.record == (CANDIDATES.records[0] if status == "selected" else None)
    assert asyncio.run(select(probe, "测试", CANDIDATES, tmp_path)) == result.record


def test_no_candidates_skips_generation(tmp_path):
    probe = Probe("NONE")
    result = asyncio.run(select_result(probe, "测试", Brief([], {}, ""), tmp_path))
    assert result.status == "no_candidates" and probe.called == 0


def test_offline_development_set():
    p = subprocess.run(
        [sys.executable, "-B", "evals/memory.py"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    report = json.loads(p.stdout)
    assert report["reader_input"] is None
    assert (report["answerable"], report["unanswerable"]) == (11, 4)
    assert report["scores"]["all_versions_bm25"]["stale_returned"] > 0
    assert report["scores"]["current_bm25"]["stale_returned"] == 0
    assert all("reader_status" not in row for row in report["rows"])
