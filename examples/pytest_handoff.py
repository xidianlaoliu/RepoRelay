"""离线准备 SWE-QA-Bench 中关于 pytest 参数文件的原题和两组人工整理的证据。

在 RepoRelay 虚拟环境中打开一个子 shell，运行以下命令，再粘贴程序打印的命令。
退出子 shell 即可恢复原来的 HOME。

    export HOME="$(mktemp -d)"
    python examples/pytest_handoff.py "$HOME/pytest-case"

账本位于当前 HOME 下的 .reporelay/decisions.db。程序只核对本地笔记的内容，
不会联网下载 pytest、自动抽取事实、调用模型或对答案打分。
"""

import argparse
import shlex
import sqlite3
from pathlib import Path

from paicli.relay.handoff import compose
from paicli.relay.store import Ledger

BENCH = "https://github.com/peng-weihan/SWE-QA-Bench/blob/c13deac7a0d99b0ca2e593e004c4739475785b08"
PYTEST = "https://github.com/pytest-dev/pytest/blob/5989efe3efec31a9d14f550d89903b6311dfc828"
QUESTION = (
    "Why does the test_parse_from_file method verify that the parser correctly handles "
    "file-based argument input through the @ prefix mechanism, and what is the purpose "
    "of storing test paths in an external file rather than passing them directly as "
    "command-line arguments?"
)

# 每条笔记单独绑定文件。修改一条笔记即可观察它对所属交接组的影响。
GROUPS = {
    "parser": [
        (
            "parser",
            "pytest 的 MyOptionParser 继承 argparse.ArgumentParser，初始化时传入 "
            'fromfile_prefix_chars="@"，让 argparse 展开以 @ 开头的文件参数。',
            "src/_pytest/config/argparsing.py#L423-L438",
        ),
        (
            "test",
            "test_parse_from_file 将目录、带 [param0] 的测试节点 ID 和文件路径逐行写入 "
            "tests.txt。解析 @文件路径后，断言 file_or_dir 与原列表内容和顺序一致。"
            "该测试只验证解析过程。",
            "testing/test_parseopt.py#L134-L139",
        ),
    ],
    "usage": [
        (
            "usage",
            "pytest 8.2 起支持 pytest @tests_to_run.txt，每行一项，可包含测试路径、"
            "节点 ID 或选项。可用 pytest --collect-only -q 生成清单，编辑后重复使用。",
            "doc/en/how-to/usage.rst#L103-L124",
        ),
        (
            "motivation",
            "pytest 的需求 #11871 指出，直接传入大量测试文件和目录会让命令行难以阅读。"
            "把长列表放到外部文件后，命令行只需引用该文件。最终发布的语法是 @文件名。",
            "doc/en/changelog.rst#L990-L992",
        ),
    ],
}


def prepare(root: Path, *, db: Path | None = None) -> None:
    root.mkdir(mode=0o700)
    ledger = Ledger(
        db or Path.home() / ".reporelay" / "decisions.db", root, "dev", environment="local"
    )
    for group, notes in GROUPS.items():
        refs = {}
        for name, text, source in notes:
            key = f"custom.pytest.{name}"
            path = root / f"{name}.md"
            with path.open("x", encoding="utf-8") as note:
                note.write(f"# {key} · 人工整理\n\n{text}\n\n")
                note.write(f"- [pytest 5989efe · {source}]({PYTEST}/{source})\n")
                if name == "motivation":
                    note.write(
                        "- [原始需求 #11871](https://github.com/pytest-dev/pytest/issues/11871)\n"
                    )
            refs[key] = ledger.write(key, text, expected=0, evidence=path.name)
        compose(ledger, group, refs, expected=0)


def main() -> None:
    parser = argparse.ArgumentParser(description="离线创建 pytest 参数文件交接示例")
    parser.add_argument("target", type=Path, help="尚不存在的新目录，父目录须已存在")
    root = parser.parse_args().target
    try:
        prepare(root)
    except FileExistsError as exc:
        parser.error(f"路径已存在，拒绝覆盖 {exc.filename}。请指定新目录。")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))

    print(f"SWE-QA-Bench 原题 {BENCH}/Benchmark/pytest.jsonl#L34")
    print(f"指定的 pytest 版本 {BENCH}/repo_commit.txt#L6")
    print(f"四份人工整理的笔记和出处见 {root.resolve()}。在相同 HOME 下运行")
    print(
        f"HOME={shlex.quote(str(Path.home()))} reporelay "
        f"--project {shlex.quote(str(root.resolve()))} --profile dev --env local "
        f"ask {shlex.quote(QUESTION)} --handoff parser@1 --handoff usage@1"
    )


if __name__ == "__main__":
    main()
