"""RepoRelay 的本地交接入口。不加载项目的 .env，不执行召回的命令。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from paicli.memory import MemoryManager

from .answer import LocalReader, select_result
from .extract import propose
from .handoff import compose, resolve, retire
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


def _refs(values: list[str]) -> dict[str, int]:
    refs = {}
    for text in values:
        key, sep, rev = text.rpartition("@")
        if not sep or not rev.isascii() or not rev.isdecimal() or key in refs:
            raise ValueError("请提供不同的 --source 键@版本，如 test.command@1")
        refs[key] = int(rev)
    return refs


def _show_handoff(result: dict) -> None:
    print(f"{result['name']} v{result['revision']} · {result['status']}")
    if result["status"] == "ready":
        for item in result["records"]:
            print(f"  [{item['key']} v{item['version']} · {item['source']}] {item['value']}")
    elif result["status"] == "missing":
        print("  当前范围没有此交接，或它已撤销。")
    else:
        print("  已确认", ", ".join(f"{k}@{v}" for k, v in result["references"].items()))
        for key, reason in result["reasons"].items():
            print(f"  {key} · {reason}")
        if result["reasons"].get("$group") == "budget":
            print("  预算不足，不能拆开交付。请检查 --budget。")
        else:
            print("  交接已暂停。请用 get 核对来源版本，再用 compose 重新确认。")


def _show_explanation(result: dict) -> None:
    """默认不打印原文。只有明确选择一个修订时才展示当时的文字。"""
    revision = result["revision"]
    version = f" v{revision}" if revision is not None else ""
    print(f"{result['key']}{version} · {result['state']} · 仅供解释，不授权执行")
    if result["state"] in ("missing", "deleted"):
        return
    print(
        f"  最新 v{result['latest_revision']} · {result['change']} · 来源 {result['source']}"
        f" ({result['source_state']})"
    )
    if result["expires_at"] is not None:
        deadline = datetime.fromtimestamp(result["expires_at"], tz=UTC)
        print("  有效期截至", deadline.isoformat(timespec="milliseconds"))
    if result["expired"]:
        print("  这条记录已过期。")
    if result["superseded"]:
        print("  已有更新的修订。")
    if "recorded_value" in result:
        print("  当时记录的原文", result["recorded_value"])
    if "base_revision" in result:
        print(f"  关联的基础版本 v{result['base_revision']}")
    if result.get("review") == "needs_confirmation":
        print(f"  请先用 explain {result['key']} --revision {result['base_revision']} 核对原文。")
        print("  如仍适用，可用 restore 指定当前版本与基础版本，重新确认。")
    elif result.get("review"):
        print(f"  暂不可恢复，原因 {result['review']}")


def demo_handoff() -> None:
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        db = Ledger(root / "handoff.db", root, "demo", environment="local")
        db.write("test.command", "uv run pytest -q", expected=0)
        db.write("custom.test.policy", "仅限隔离容器，禁止连接生产库", expected=0)
        refs = {"test.command": 1, "custom.test.policy": 1}
        compose(db, "tests", refs, expected=0)
        print("1  单搜命令，检查是否漏掉前置条件")
        show(db.brief("uv run pytest"))
        print("2  改用已确认的交接，命令和限制一起给出")
        _show_handoff(resolve(db, "tests"))
        db.write("custom.test.policy", "仅限一次性测试库，运行前核对连接目标", expected=1)
        print("3  仅限制更新，旧交接暂停")
        _show_handoff(resolve(db, "tests"))
        print("4  演示脚本模拟人工复核，明确绑定新版本")
        compose(db, "tests", {**refs, "custom.test.policy": 2}, expected=1)
        _show_handoff(resolve(db, "tests"))


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="reporelay", description="RepoRelay · 可追溯的研发交接记忆"
    )
    parser.add_argument("--project", type=Path, default=Path.cwd(), help="项目根目录")
    parser.add_argument("--profile", default="local", help="本地逻辑分区，不提供账号认证")
    parser.add_argument("--version", action="version", version="RepoRelay 0.4.1")
    parser.add_argument(
        "--env", choices=ENVIRONMENTS, default="shared", help="独立的约定范围，默认 shared"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    demo_parser = actions.add_parser("demo", help="在临时目录离线演示")
    demo_parser.add_argument("--handoff", action="store_true", help="演示命令与约束的联动失效")
    sub = actions.add_parser("compose", help="绑定同一环境下的多个来源版本")
    sub.add_argument("name")
    sub.add_argument("--source", action="append", required=True, help="键@版本，重复提供 2–16 次")
    sub.add_argument("--expect", type=int, required=True, help="交接版本，首次填 0")
    sub = actions.add_parser("handoff", help="按名字读取整组交接，失效时不展示任何正文")
    sub.add_argument("name")
    sub.add_argument("--budget", type=int, default=1200)
    sub.add_argument("--json", action="store_true")
    sub = actions.add_parser("retire", help="撤销交接，保留原始事实")
    sub.add_argument("name")
    sub.add_argument("--expect", type=int, required=True)
    actions.add_parser("scan", help="预览 pyproject.toml 中的交接约定")
    accept = actions.add_parser("accept", help="确认 scan 列出的一条约定")
    accept.add_argument("key")
    accept.add_argument("--expect", type=int, required=True)
    accept.add_argument("--digest", required=True, help="scan 输出的文件摘要")
    sub = actions.add_parser("get", help="按键查询当前有效值，JSON 输出")
    sub.add_argument("key")
    sub = actions.add_parser("explain", help="查看期限、修订和依据，不生成执行建议")
    sub.add_argument("key")
    sub.add_argument("--revision", type=int, help="明确指定修订时才显示当时原文")
    sub.add_argument("--json", action="store_true")
    sub = actions.add_parser("restore", help="复核到期的临时覆盖并将基础约定另存为新修订")
    sub.add_argument("key")
    sub.add_argument("--expect", type=int, required=True, help="当前临时覆盖的版本")
    sub.add_argument("--base", type=int, required=True, help="已核对的基础版本")
    sub.add_argument("--operation-id", help="同一恢复请求重试时沿用")
    for action, help_text in (
        ("remember", "登记一条约定，临时覆盖须同时指定 --temporary 和 --ttl"),
        ("history", "列出该键保留的全部修订和原文"),
        ("forget", "移除该键的历史正文并创建删除标记"),
    ):
        sub = actions.add_parser(action, help=help_text)
        sub.add_argument("key")
        if action == "remember":
            sub.add_argument("value")
            sub.add_argument("--evidence", help="项目内的依据文件，如 CONTRIBUTING.md")
            sub.add_argument("--ttl", type=int, help="有效秒数。单独指定时不会自动恢复旧值")
            sub.add_argument("--temporary", action="store_true", help="绑定基础约定，需要 --ttl")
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
    serve_parser = actions.add_parser("serve", help="只用 MCP 标准输入输出分享指定版本的交接")
    serve_parser.add_argument("--handoff", required=True, help="只读绑定，如 tests@2")
    serve_parser.add_argument(
        "--budget", type=int, default=1200, help="工具正文字符数，含外层 JSON"
    )
    args = parser.parse_args()
    if args.action == "demo":
        if args.handoff:
            demo_handoff()
        else:
            demo()
        return
    try:
        store = Ledger(
            Path.home() / ".reporelay" / "decisions.db",
            args.project,
            args.profile,
            environment=args.env,
            read_only=args.action == "serve",
        )
        if args.action == "serve":
            from .bridge import Binding, serve

            asyncio.run(serve(store, Binding.parse(args.handoff, args.budget)))
        elif args.action == "compose":
            rev = compose(store, args.name, _refs(args.source), expected=args.expect)
            print(f"{args.name} v{rev} 已确认")
        elif args.action == "retire":
            rev = retire(store, args.name, expected=args.expect)
            print(f"{args.name} v{rev} 已撤销，来源保持不变")
        elif args.action == "handoff":
            result = resolve(store, args.name, budget=args.budget)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                _show_handoff(result)
            if result["status"] != "ready":
                raise SystemExit(1)
        elif args.action in ("scan", "accept"):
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
                temporary=args.temporary,
                operation_id=args.operation_id,
            )
            print(f"{args.key} v{rev}")
        elif args.action == "explain":
            result = store.explain(args.key, revision=args.revision)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                _show_explanation(result)
            if result["state"] in {"deleted", "missing"}:
                raise SystemExit(1)
        elif args.action == "restore":
            rev = store.restore(
                args.key, expected=args.expect, base=args.base, operation_id=args.operation_id
            )
            print(f"{args.key} v{rev} · 恢复回执，当前状态请用 get 核对，交接需单独确认")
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
