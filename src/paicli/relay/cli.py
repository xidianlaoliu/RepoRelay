"""RepoRelay 的本地交接入口。不加载项目的 .env，不执行召回的命令。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from paicli.memory import MemoryManager

from .answer import LocalReader, select_result
from .extract import propose
from .scope import ENVIRONMENTS
from .store import Brief, Ledger


def show(brief: Brief) -> None:
    if not brief.records:
        print("没有足够的当前证据，请核对项目约定。")
    for item in brief.records:
        print(f"[{item['key']} v{item['version']} · {item['source']}] {item['value']}")
    for key, reason in brief.excluded.items():
        print(f"  跳过 {key} · {reason}")


def demo() -> None:
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = root / "CONTRIBUTING.md"
        old = "订单服务单元测试命令：pytest -q"
        new = "订单服务单元测试命令：uv run pytest -q"
        q = "订单服务单元测试命令"
        baseline = MemoryManager(root / "baseline.db", str(root))
        baseline.save(old, importance=0.95)
        baseline.save(new)
        print("1  同样两次写入，上游召回")
        for row in baseline.search(q):
            print("  ", row.content)
        ledger = Ledger(root / "demo.db", root, "dev", environment="local")
        ci = Ledger(root / "demo.db", root, "dev", environment="ci")
        ci.write("test.command", "CI 测试命令：pytest -q", expected=0)
        source.write_text(old, encoding="utf-8")
        ledger.write("test.command", old, expected=0, evidence=source.name)
        source.write_text(new, encoding="utf-8")
        ledger.write("test.command", new, expected=1, evidence=source.name)
        print("2  交接后开启新会话，读取当前版本")
        print("  历史", [(r["rev"], r["state"]) for r in ledger.history("test.command")])
        show(Ledger(root / "demo.db", root, "dev", environment="local").brief(q))
        print("  CI 独立保留", ci.lookup("test.command")["value"])
        print("3  模拟规范再次变化，暂停旧建议")
        source.write_text("测试命令待确认", encoding="utf-8")
        show(ledger.brief(q))


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="reporelay", description="RepoRelay · 可追溯的研发交接记忆"
    )
    parser.add_argument("--project", type=Path, default=Path.cwd(), help="项目根目录")
    parser.add_argument("--profile", default="local", help="本地逻辑分区，不提供账号认证")
    parser.add_argument("--version", action="version", version="RepoRelay 0.1.0")
    parser.add_argument(
        "--env", choices=ENVIRONMENTS, default="shared", help="独立的约定范围，默认 shared"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("demo", help="临时目录演示新旧命令冲突，离线运行")
    actions.add_parser("scan", help="预览 pyproject.toml 中的交接约定")
    accept = actions.add_parser("accept", help="确认 scan 列出的一条约定")
    accept.add_argument("key")
    accept.add_argument("--expect", type=int, required=True)
    accept.add_argument("--digest", required=True, help="scan 输出的文件摘要")
    sub = actions.add_parser("get", help="按键查询当前有效值，JSON 输出")
    sub.add_argument("key")
    for action in ("remember", "history", "forget"):
        sub = actions.add_parser(action)
        sub.add_argument("key")
        if action == "remember":
            sub.add_argument("value")
            sub.add_argument("--evidence", help="项目内的依据文件，如 CONTRIBUTING.md")
            sub.add_argument("--ttl", type=int, help="有效秒数")
        if action != "history":
            sub.add_argument("--operation-id", help="同一命令重试时沿用的唯一请求编号")
            sub.add_argument("--expect", type=int, required=True, help="当前版本，首次创建填 0")
    sub = actions.add_parser("brief", help="检索项目约定并解释过滤原因")
    sub.add_argument("question")
    sub.add_argument("--budget", type=int, default=1200)
    sub.add_argument("--limit", type=int, default=4)
    sub.add_argument("--bge", type=Path, help="本地 BGE 路径，启用混合检索")
    sub.add_argument("--mlx", type=Path, help="可选，本地模型只选择一条已召回的依据")
    sub.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.action == "demo":
        demo()
        return
    try:
        store = Ledger(
            Path.home() / ".reporelay" / "decisions.db",
            args.project,
            args.profile,
            environment=args.env,
        )
        if args.action in ("scan", "accept"):
            if args.env != "shared":
                raise ValueError("项目级字段使用 --env shared")
            digest, fields = propose(store.root)
            if args.action == "scan":
                print(f"pyproject.toml · {digest}")
                for key, value in fields.items():
                    history = store.history(key)
                    version = history[0]["rev"] if history else 0
                    print(f"{key} · {value}\n  accept {key} --expect {version} --digest {digest}")
                if not fields:
                    print("没有可提取的约定")
            else:
                if args.key not in fields or args.digest != digest:
                    raise ValueError("候选或文件已变化，请重新 scan")
                rev = store.write(
                    args.key,
                    fields[args.key],
                    expected=args.expect,
                    evidence="pyproject.toml",
                    reviewed_digest=digest,
                )
                print(f"{args.key} v{rev}")
        elif args.action == "remember":
            rev = store.write(
                args.key,
                args.value,
                expected=args.expect,
                evidence=args.evidence,
                ttl=args.ttl,
                operation_id=args.operation_id,
            )
            print(f"{args.key} v{rev}")
        elif args.action == "get":
            entry = store.lookup(args.key)
            print(json.dumps(entry, ensure_ascii=False))
            if entry["state"] != "current":
                raise SystemExit(1)
        elif args.action == "forget":
            rev = store.write(args.key, None, expected=args.expect, operation_id=args.operation_id)
            print(f"已移除该键的历史正文，版本标记 v{rev}")
        elif args.action == "history":
            print(json.dumps(store.history(args.key), ensure_ascii=False, indent=2))
        else:
            brief = store.brief(
                args.question, budget=args.budget, limit=args.limit, model_dir=args.bge
            )
            result = asdict(brief)
            if args.mlx:
                reader = LocalReader(args.mlx) if brief.records else None
                result_choice = asyncio.run(select_result(reader, args.question, brief, store.root))
                chosen = result_choice.record
                if any(not store.current(r["key"], r["version"]) for r in brief.records):
                    raise ValueError("推理期间依据已变化，请重新查询")
                result["selected"] = chosen
                result["selection_status"] = result_choice.status
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            elif args.mlx:
                print("本地模型选取的依据", result_choice.status)
                show(Brief([chosen] if chosen else [], brief.excluded, ""))
            else:
                show(brief)
                if not brief.records and args.env == "shared":
                    print("当前仅查询 shared。环境专属约定请在子命令前指定 --env。")
    except (ValueError, sqlite3.Error, OSError, ImportError, RuntimeError) as exc:
        parser.error(str(exc))
