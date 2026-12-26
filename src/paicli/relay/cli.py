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

from . import relations
from .answer import LocalReader, select_result
from .assembly import verify_independent
from .extract import propose
from .graph_types import GraphError, Kind
from .handoff import Binding, compose, plan, resolve, retire
from .scope import ENVIRONMENTS
from .store import Brief, Ledger


def show(brief: Brief) -> None:
    if not brief.records:
        print("没有足够的当前证据，请核对项目约定。")
    for item in brief.records:
        print(f"[{item['key']} v{item['version']} · {item['source']}] {item['value']}")
        if "required_by" in item:
            print("  必须随以下约定提供", ", ".join(item["required_by"]))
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
    elif result["reasons"].get("$group") == "handoff_changed":
        print("  交接已换版，未显示新版本内容。请重新 discover 并核对版本。")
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
    parser.add_argument("--version", action="version", version="RepoRelay 0.8.0")
    parser.add_argument(
        "--env", choices=ENVIRONMENTS, default="shared", help="独立的约定范围，默认 shared"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    demo_parser = actions.add_parser("demo", help="在临时目录离线演示")
    demo_parser.add_argument("--handoff", action="store_true", help="演示命令与约束的联动失效")
    for action, help_text in (("link", "按版本确认关系"), ("unlink", "撤销关系并保留边版本")):
        sub = actions.add_parser(action, help=help_text, allow_abbrev=False)
        sub.add_argument("kind", choices=list(Kind))
        endpoint = "键@事实版本" if action == "link" else "键"
        sub.add_argument("source", help="起点" + endpoint)
        sub.add_argument("target", help="终点" + endpoint)
        sub.add_argument("--expect", type=int, required=True, help="边版本，首次登记填 0")
    actions.add_parser("links", help="查看本分区的关系和边版本，含已撤销的关系")
    sub = actions.add_parser("diagnose", help="本机定位交接阻塞点，不输出正文或修改授权")
    sub.add_argument("--handoff", action="append", required=True, help="名称@版本，最多 4 组")
    sub.add_argument("--json", action="store_true")
    sub = actions.add_parser("plan", help="在本机查看交接需要的全部版本和依赖摘要")
    sub.add_argument("--source", action="append", required=True, help="起点键@版本，可指定多个起点")
    sub.add_argument("--budget", type=int, default=1200)
    sub.add_argument("--json", action="store_true")
    sub = actions.add_parser("compose", help="绑定同一环境下的多个来源版本")
    sub.add_argument("name")
    sub.add_argument("--source", action="append", required=True, help="键@版本，重复提供 2–16 次")
    sub.add_argument("--expect", type=int, required=True, help="交接版本，首次填 0")
    sub.add_argument("--graph-digest", help="存在必需关系时，请核对并填写 plan 返回的摘要")
    sub = actions.add_parser("handoff", help="按名字读取整组交接，失效时不展示任何正文")
    sub.add_argument("name")
    sub.add_argument("--budget", type=int, default=1200)
    sub.add_argument("--json", action="store_true")
    sub.add_argument("--revision", type=int, help="仅在当前交接仍是指定修订时读取")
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
    sub = actions.add_parser(
        "ask", allow_abbrev=False, help="预览交接范围，显式 --openai 才向模型提问"
    )
    sub.add_argument("question")
    sub.add_argument("--multi", action="store_true", help="逐问核对，问题每行一项，最多 4 问")
    sub.add_argument("--handoff", action="append", required=True, help="名称@版本，最多 4 组")
    sub.add_argument("--session", help="本地会话名，仅保留最近一次成功回答的引用")
    sub.add_argument("--budget", type=int, default=6000, help="每次动态 JSON 的字符上限")
    sub.add_argument("--openai", action="store_true", help="发送问题、目录、相关引用与选中组的值")
    sub.add_argument("--model", default="gpt-6-luna")
    sub.add_argument("--json", action="store_true")
    actions.add_parser("clear-session", help="清空引用并使在途写回失效").add_argument("session")
    sub = actions.add_parser("discover", help="本地查找已确认的交接，只显示版本和命中键")
    sub.add_argument("question")
    sub.add_argument("--multi", action="store_true", help="查原题和各子问，问题每行一项，最多 4 问")
    sub.add_argument("--limit", type=int, default=4, help="最多推荐几组，默认 4")
    sub.add_argument("--budget", type=int, default=1200, help="每组完整证据的字符上限")
    sub.add_argument("--bge", type=Path, help="本地 BGE 路径，启用混合检索")
    sub.add_argument("--json", action="store_true")
    sub = actions.add_parser("split", allow_abbrev=False, help="仅发送问题给 OpenAI，按原文分行")
    sub.add_argument("question")
    sub.add_argument("--openai", action="store_true", required=True, help="允许发送问题本身")
    sub.add_argument("--model", default="gpt-6-luna")
    sub.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.action == "demo":
        if args.handoff:
            demo_handoff()
        else:
            demo()
        return
    try:
        if args.action == "split":
            _split(args)
            return
        store = Ledger(
            Path.home() / ".reporelay" / "decisions.db",
            args.project,
            args.profile,
            environment=args.env,
            read_only=args.action in {"serve", "discover", "links", "plan", "diagnose"}
            or (args.action == "handoff" and args.revision is not None)
            or (args.action == "ask" and not (args.openai and args.session is not None)),
        )
        if args.action == "serve":
            from .bridge import serve

            asyncio.run(serve(store, Binding.parse(args.handoff, args.budget)))
        elif args.action == "discover":
            _discover(store, args)
        elif args.action == "ask":
            _ask(store, args)
        elif args.action == "clear-session":
            from .focus import clear

            print(f"已清空会话引用，当前版本 v{clear(store, args.session).revision}")
        elif args.action in {"link", "unlink", "links"}:
            _relations(store, args)
        elif args.action == "plan":
            _plan(store, args)
        elif args.action == "diagnose":
            _diagnose(store, args)
        elif args.action == "compose":
            rev = compose(
                store,
                args.name,
                _refs(args.source),
                expected=args.expect,
                graph_digest=args.graph_digest,
            )
            print(f"{args.name} v{rev} 已确认")
        elif args.action == "retire":
            rev = retire(store, args.name, expected=args.expect)
            print(f"{args.name} v{rev} 已撤销，来源保持不变")
        elif args.action == "handoff":
            result = resolve(store, args.name, budget=args.budget, expected_revision=args.revision)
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
                if any("required_by" in row for row in brief.records):
                    raise ValueError("单条选择会丢失依赖。请去掉 --mlx 或使用已确认交接和 ask")
                reader = LocalReader(args.mlx) if brief.records else None
                # 加载权重可能比检索耗时更长。发送前和返回后都复核独立性。
                verify_independent(store, brief.records)
                result_choice = asyncio.run(select_result(reader, args.question, brief, store.root))
                chosen = result_choice.record
                verify_independent(store, brief.records)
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
    except GraphError as exc:
        parser.error(f"{exc.reason.value} · {_HINTS[exc.reason.value]}")
    except (ValueError, sqlite3.Error, OSError, ImportError, RuntimeError) as exc:
        parser.error(str(exc))


def _relations(store: Ledger, args: argparse.Namespace) -> None:
    if args.action == "links":
        print(json.dumps([asdict(edge) for edge in relations.edges(store)], indent=2))
        return
    if args.action == "link":
        refs = _refs([args.source, args.target])
        (source, start), (target, end) = refs.items()
        edge = relations.link(
            store,
            Kind(args.kind),
            source,
            target,
            source_rev=start,
            target_rev=end,
            expected=args.expect,
        )
    else:
        edge = relations.unlink(
            store, Kind(args.kind), args.source, args.target, expected=args.expect
        )
    print(json.dumps(asdict(edge)))


def _plan(store: Ledger, args: argparse.Namespace) -> None:
    preview = plan(store, _refs(args.source), budget=args.budget)
    if args.json:
        print(json.dumps(asdict(preview), ensure_ascii=False, indent=2))
    elif preview.status == "ready":
        print(f"本机预览 · {preview.chars} 字符 · 尚未授权")
        for row in preview.records:
            print(f"  {row['key']}@{row['version']} · {row['source']} · {row['value']}")
        for edge in preview.requirements:
            print(f"  {edge.source} → {edge.target} · requires v{edge.revision}")
        if len(preview.references) < 2:
            print("交接至少需要两个来源，可在 plan 中再指定一个 --source。")
        else:
            print("确认时请逐条核对以下版本")
            print(" ".join(f"--source {k}@{v}" for k, v in preview.references.items()))
            if preview.graph_digest:
                print(f"--graph-digest {preview.graph_digest}")
    else:
        print("blocked", preview.reason, _HINTS.get(preview.reason, "请检查来源和预算。"))
    if preview.status == "blocked":
        raise SystemExit(1)


def _diagnose(store: Ledger, args: argparse.Namespace) -> None:
    from .review import diagnose

    issue = diagnose(store, args.handoff)
    if args.json:
        result = {"status": "blocked", **asdict(issue)} if issue else {"status": "ready"}
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif issue:
        print("blocked", issue.reason, "·", ", ".join(issue.bindings))
        if issue.keys:
            print("相关键", ", ".join(issue.keys))
        print(_HINTS.get(issue.reason, "请用 handoff 核对交接修订和来源。"))
        if issue.preview:
            print("同一项目、身份和环境下仅预览", " ".join(issue.preview))
    else:
        print("ready · 交接与关系当前有效。未检查具体问题、会话或外发预算。")
    if issue:
        raise SystemExit(1)


def _ask(store: Ledger, args: argparse.Namespace) -> None:
    from .agent import ask
    from .openai_agent import run_openai

    question, parts = _question(args)
    params = (store, question, args.handoff)
    options = dict(session=args.session, budget=args.budget, parts=parts)
    if args.openai:
        result = asyncio.run(run_openai(*params, model=args.model, **options))
    else:
        result = asyncio.run(ask(*params, **options))
    status = result["status"]
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif status == "preview":
        if parts:
            print("逐问核对", ", ".join(result["part_ids"]))
        print("本地预览 · 未联网，未写入。--openai 会发送问题、下列目录、上次引用和所读组的值。")
        for name, keys in result["catalog"].items():
            print(f"  {name} · {', '.join(keys)}")
        print("  上次引用", ", ".join(result["previous_refs"]) or "无")
        print(
            f"  首轮 {result['initial_chars']} 字符，全部加载 {result['all_chars']} 字符，"
            f"每轮上限 {args.budget}。请先用 handoff 核对允许外发的正文。"
        )
    elif status == "answered":
        print("已核对 · 仅供参考，不执行命令。★ 直接引用，+ 同组条件")
        for row in sorted(result["records"], key=lambda r: not r["selected"]):
            print(
                f"  {'★' if row['selected'] else '+'} {row['value']}"
                f"  [{row['binding']}/{row['key']} v{row['version']} · {row['source']}]"
            )
    else:
        print(status, result["reason"], "· 本次没有交付任何正文")
        print(_HINTS.get(result["reason"], "请核对交接、会话和问题范围后重试。"))
    if not args.json and "coverage" in result:
        print("逐问引用 · 编号和来源已核对，语义仍需判断")
        for key, refs in result["coverage"].items():
            label = "（仅共享依据）" if key in result["shared_only"] else ""
            print(f"  {key}{label} · " + (", ".join(refs) if refs else "缺少直接证据"))
    if status not in {"answered", "preview"}:
        raise SystemExit(1)


_HINTS = {
    "dependency_required": "请用 plan 核对完整依赖，再决定是否重新确认交接。",
    "dependency_changed": "依赖版本不一致。请核对 links 和当前事实版本。",
    "dependency_conflict": "材料包含互斥约定。请分开核对，不要合并使用。",
    "dependency_cycle": "依赖成环。请用 links 检查方向。",
    "dependency_limit": "完整依赖超过 16 项。请重新审视关系边界。",
    "graph_changed": "依赖摘要缺失或已变化。请重新 plan，核对后再确认。",
    "shared_evidence": "有子问只引用了其他问题的依据。请按版本查看原文，或补充独立材料。",
    "invalid_split": "模型未完整保留原文。请手工分行或使用原问题。",
    "missing_evidence": "请核对缺项，使用 discover 查找其他候选，人工确认后再指定版本。",
    "missing_api_key": "需要从进程环境读取 OPENAI_API_KEY，勿写入项目或命令参数。",
    "missing_agent_extra": "请先安装可选依赖 uv sync --frozen --extra agent。",
    "unsafe_sdk_config": "请核对官方地址和密钥，移除自定义请求头和 SDK 日志配置。",
    "timeout": "模型请求超时，未自动重试。请检查网络和服务状态。",
    "model_error": "模型调用未完成。请检查网络、模型名、访问权限及额度。",
    "model_access": "请核对 OpenAI 密钥、模型名和访问权限。",
    "rate_limit": "请检查 OpenAI 限流及可用额度，本次未自动重试。",
    "session_out_of_scope": "请核对本次授权，或使用新会话，或 clear-session 清除旧引用。",
    "session_changed": "会话在推理期间被更新或清空，请重新核对。",
    "context_budget": "请减少交接范围或提高 --budget，不能截断同组证据。",
    "source_changed": "来源文件已变化，请核对原文并重新确认交接。",
    "possible_secret": "可能包含凭据，请检查问题和各组内容。",
}


def _discover(store: Ledger, args: argparse.Namespace) -> None:
    from .discovery import discover

    question, parts = _question(args)
    result = discover(
        store, question, budget=args.budget, limit=args.limit, model_dir=args.bge, parts=parts
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result["status"] == "found":
        print("本地候选 · 请核对版本和完整内容后再选择，不会自动发送给模型。")
        for item in result["candidates"]:
            binding = item["binding"]
            name, rev = binding.split("@")
            keys = ", ".join(f"{key}@{version}" for key, version in item["matches"].items())
            print(f"  {binding} · 命中 {keys}")
            print(f"    同一范围内查看  handoff {name} --revision {rev} --budget {args.budget}")
    elif result.get("reason") == "ranking_failed":
        print("本地排序失败，请核对 FTS5 支持及所指定的 BGE 权重和依赖。")
    elif result["status"] == "unavailable":
        print("交接账本不可用。请检查账本是否存在并可读。")
    elif result["reason"] == "changed":
        print("候选在检索期间已失效，请重新查找。")
    elif result["reason"] == "no_eligible_groups":
        print("当前范围和预算下没有可完整读取的交接。请核对环境、来源和预算。")
    else:
        print("没有匹配的交接，请更换关键词。")
    if not args.json and parts:
        print("子问匹配 · 候选仍需核实正文")
        for part in result["parts"]:
            hits = ", ".join(part["matches"]) or "无候选"
            print(f"  {part['id']} · {part['status']} · {hits}")
    if result["status"] != "found":
        raise SystemExit(1)


def _question(args: argparse.Namespace) -> tuple[str, tuple[str, ...]]:
    from .questions import parse_parts

    if not args.multi:
        return args.question, ()
    parts = parse_parts(args.question)
    return " ".join(parts), parts


def _split(args: argparse.Namespace) -> None:
    import sys

    from .openai_agent import split_openai

    result = asyncio.run(split_openai(args.question, model=args.model))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result["status"] == "ready":
        print("\n".join(result["parts"]))
    else:
        # 命令替换时，不能让错误提示被当成新的问题。
        print(result["reason"], _HINTS.get(result["reason"], "拆题失败"), file=sys.stderr)
    if result["status"] != "ready":
        raise SystemExit(1)
