"""在临时 HOME 中执行测试、演示和评测，校验实际指标与已发布快照。"""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    with TemporaryDirectory() as tmp:
        env = {
            "HOME": tmp,
            "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.defpath]),
            "PAICLI_API_KEY": "offline-only",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        }

        def run(*args: str, capture: bool = False) -> str:
            return subprocess.run(
                [sys.executable, "-B", *args],
                env=env,
                cwd=ROOT,
                check=True,
                capture_output=capture,
                text=True,
                timeout=180,
            ).stdout

        run("-m", "pytest", "-p", "no:cacheprovider", "-o", "addopts=", "-q")
        run("-m", "paicli.relay", "demo")
        run("-m", "paicli.relay", "demo", "--handoff")
        handoff = json.loads(run("evals/handoff.py", capture=True))
        saved = json.loads((ROOT / "evals/handoff.json").read_text(encoding="utf-8"))
        if handoff != saved:
            raise SystemExit("交接回放与已发布样例不符，请检查来源、版本和返回状态。")
        print("Handoff replay matched", len(handoff["rows"]), "cases.")
        actual = json.loads(run("evals/memory.py", capture=True))
        expected = json.loads((ROOT / "evals/offline.json").read_text(encoding="utf-8"))
        if actual["scores"] != expected["scores"] or actual["rows"] != expected["rows"]:
            raise SystemExit("离线逐题记录与本机结果不同，请检查分词、排序与运行环境。")
        print("Offline benchmark matched", len(actual["rows"]), "cases.")


if __name__ == "__main__":
    main()
