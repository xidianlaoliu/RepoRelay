"""单机研发交接记忆。先判断有效性，再排序。过期、失效和删除都不能让旧版本复活。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import lifecycle
from .extract import evidence_digest, reviewed_field
from .graph_types import graph_available
from .retrieval import rank
from .scope import ENVIRONMENTS, canonical


class Conflict(ValueError):
    """当前版本与用户读到的版本不同。"""


@dataclass(frozen=True)
class Brief:
    records: list[dict]
    excluded: dict[str, str]
    payload: str


def _serialize(row: dict) -> str:
    return (
        json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        .replace("<", r"\u003c")
        .replace(">", r"\u003e")
    )


class Ledger:
    def __init__(
        self,
        db: Path,
        project: Path,
        profile: str,
        *,
        environment: str | None = None,
        clock: Callable[[], float] = time.time,
        read_only: bool = False,
    ):
        self.root = project.resolve(strict=True)
        if not self.root.is_dir() or not re.fullmatch(r"[\w.-]{1,64}", profile):
            raise ValueError("需要项目目录和有效的本机账号别名")
        if environment is not None and environment not in ENVIRONMENTS:
            raise ValueError("未知环境")
        self.environment = environment
        identity = [profile, str(self.root)]
        if environment is not None:
            identity.append(environment)
        self.scope = json.dumps(identity)
        self.db, self.clock = db, clock
        self.read_only = read_only
        if read_only:
            # 服务模式不能建库、迁移或写账本。不存在时由读工具返回不可用。
            return
        db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.connection() as c:
            # 同一写事务完成旧账本迁移，避免两个进程同时判断缺列。
            c.execute("BEGIN IMMEDIATE")
            c.execute("""CREATE TABLE IF NOT EXISTS decisions(
              scope TEXT NOT NULL, name TEXT NOT NULL, rev INTEGER NOT NULL,
              value TEXT, evidence TEXT, digest TEXT, created REAL NOT NULL, expires REAL,
              PRIMARY KEY(scope,name,rev))""")

            c.execute("""CREATE TABLE IF NOT EXISTS receipts(
              scope TEXT NOT NULL, operation TEXT NOT NULL, fingerprint TEXT NOT NULL,
              revision INTEGER NOT NULL, PRIMARY KEY(scope,operation))""")

            # NULL refs 为撤销标记；交接只引用本分区的键和修订，不复制来源正文。
            c.execute("""CREATE TABLE IF NOT EXISTS handoffs(
              scope TEXT NOT NULL, name TEXT NOT NULL, revision INTEGER NOT NULL,
              refs TEXT, PRIMARY KEY(scope,name))""")

            lifecycle.ensure_links(c)
            if not graph_available(c):
                c.execute("ALTER TABLE handoffs ADD COLUMN graph_digest TEXT NOT NULL DEFAULT ''")
                # 键删除时必须保留依赖约束。不能随 decisions 级联删除，更不能复制正文。
                c.execute("""CREATE TABLE memory_edges(
                    scope TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('requires','conflicts_with')),
                    source TEXT NOT NULL, target TEXT NOT NULL,
                    source_rev INTEGER NOT NULL CHECK(source_rev > 0),
                    target_rev INTEGER NOT NULL CHECK(target_rev > 0),
                    revision INTEGER NOT NULL CHECK(revision > 0),
                    active INTEGER NOT NULL CHECK(active IN (0,1)),
                    CHECK(source <> target),
                    CHECK(kind <> 'conflicts_with' OR source < target),
                    PRIMARY KEY(scope,kind,source,target)
                )""")

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            # as_uri 也会转义数据库路径中可能改变 URI 参数含义的 ? 和 #。
            c = sqlite3.connect(self.db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            c.execute("PRAGMA query_only = ON")
        else:
            c = sqlite3.connect(self.db, timeout=5)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys = ON")
        try:
            with c:
                yield c
        finally:
            c.close()

    def _digest(self, source: str) -> str:
        path = self.root / source
        if (
            Path(source).is_absolute()
            or path.resolve() != path
            or any(part.startswith(".") for part in Path(source).parts)
            or path.suffix.lower() not in {".md", ".toml", ".yml", ".yaml", ".py", ".lock", ".txt"}
            or not path.is_file()
            or path.stat().st_size > 2_000_000
        ):
            raise ValueError("依据须为项目内非隐藏普通文档或源码，且不超过 2 MB")
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    def _status(self, row: sqlite3.Row) -> str:
        return self._status_at(row, self.clock())

    def _status_at(self, row: sqlite3.Row, now: float, source_state: str | None = None) -> str:
        if row["value"] is None:
            return "deleted"
        if row["expires"] is not None and row["expires"] <= now:
            return "expired"
        source_state = source_state or self._source_status(row)
        return "current" if source_state in {"verified", "manual"} else source_state

    def _source_status(self, row: sqlite3.Row) -> str:
        if row["evidence"]:
            try:
                if row["digest"].startswith("field-v1:"):
                    if not (self.root / "pyproject.toml").is_file():
                        return "source_missing"
                    try:
                        actual = "field-v1:" + evidence_digest(self.root, row["name"])
                    except ValueError:
                        return "source_changed"
                else:
                    actual = self._digest(row["evidence"])
                if actual != row["digest"]:
                    return "source_changed"
            except (OSError, ValueError):
                return "source_missing"
            return "verified"
        return "manual"

    def _commit(
        self,
        key: str,
        expected: int,
        operation_id: str | None,
        request: list[object],
        apply: Callable[[sqlite3.Connection, sqlite3.Row | None, float], int],
    ) -> int:
        """三条写路径共用版本比较和回执。回执只证明操作发生过，不授予当前资格。"""
        if type(expected) is not int or not 0 <= expected < 2**63 - 1:
            raise ValueError("预期版本必须是有效的非负整数")
        if operation_id is not None and not re.fullmatch(r"[A-Za-z0-9._-]{1,96}", operation_id):
            raise ValueError("操作编号格式不正确")
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", key):
            raise ValueError("请用小写稳定键，如 test.command")
        fingerprint = hashlib.sha256(json.dumps(request, ensure_ascii=False).encode()).hexdigest()
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")
            if operation_id is not None:
                saved = c.execute(
                    "SELECT fingerprint,revision FROM receipts WHERE scope=? AND operation=?",
                    (self.scope, operation_id),
                ).fetchone()
                if saved is not None:
                    if saved["fingerprint"] != fingerprint:
                        raise Conflict("操作编号已用于不同请求")
                    return saved["revision"]
            prev = lifecycle.revision(c, self.scope, key)
            rev = prev["rev"] if prev else 0
            if expected != rev:
                raise Conflict(f"版本已变化，当前为 v{rev}，请先核对 history")
            new_rev = apply(c, prev, self.clock())
            if operation_id is not None:
                c.execute(
                    "INSERT INTO receipts VALUES (?,?,?,?)",
                    (self.scope, operation_id, fingerprint, new_rev),
                )
            return new_rev

    def write(
        self,
        key: str,
        value: str | None,
        *,
        expected: int,
        evidence: str | None = None,
        ttl: int | None = None,
        reviewed_digest: str | None = None,
        operation_id: str | None = None,
        temporary: bool = False,
    ) -> int:
        """普通更新永久取代前一版本。临时覆盖必须显式指定，并绑定一个有效基础版本。"""
        key = canonical(key, self.environment)
        if value is not None:
            value = value.strip()
            if not value or len(value) > 2048 or not value.isprintable():
                raise ValueError("请提供 1 到 2048 个可打印字符的约定")
        if ttl is not None and (type(ttl) is not int or not 0 < ttl <= 31536000):
            raise ValueError("有效期为 1 秒至 365 天")
        if type(temporary) is not bool or (temporary and (value is None or ttl is None)):
            raise ValueError("临时覆盖须提供正文和 --ttl 有效秒数")
        if evidence is not None and (
            not evidence or len(evidence) > 256 or not evidence.isprintable()
        ):
            raise ValueError("无效依据路径")
        # 普通写入保留 v0.2 的请求指纹，升级前已经成功的请求仍可安全重试。
        request: list[object] = [key, value, expected, evidence, ttl, reviewed_digest]
        if temporary:
            request.append("temporary")

        def apply(c: sqlite3.Connection, prev: sqlite3.Row | None, now: float) -> int:
            if temporary:
                if prev is None or self._status_at(prev, now) != "current":
                    raise Conflict("临时覆盖需要一个当前有效的基础版本")
                link = lifecycle.relation(c, prev)
                if link and link["kind"] == "temporary":
                    raise Conflict("不支持嵌套临时覆盖，请先确认长期约定")
            if reviewed_digest is not None:
                if evidence != "pyproject.toml" or value is None:
                    raise ValueError("只能确认已预览的 pyproject.toml 字段")
                whole, text, field = reviewed_field(self.root, key)
                if reviewed_digest != whole or text != value:
                    raise Conflict("提取后文件已变化，请重新 scan")
                digest = "field-v1:" + field
            else:
                digest = self._digest(evidence) if evidence else None
            if value is None:
                if not prev or prev["value"] is None:
                    raise ValueError("无可删除的约定")
                # 外键级联删除变更关系，保留无正文版本标记和幂等回执。
                c.execute("DELETE FROM decisions WHERE scope=? AND name=?", (self.scope, key))
            elif (
                prev
                and prev["value"] == value
                and prev["evidence"] == evidence
                and prev["digest"] == digest
                and prev["expires"] is None
                and ttl is None
            ):
                return expected
            rev = expected + 1
            c.execute(
                "INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?)",
                (
                    self.scope,
                    key,
                    rev,
                    value,
                    evidence if value else None,
                    digest if value else None,
                    now,
                    now + ttl if value and ttl else None,
                ),
            )
            if temporary:
                lifecycle.bind(c, self.scope, key, rev, "temporary", expected)
            return rev

        return self._commit(key, expected, operation_id, request, apply)

    def restore(
        self, key: str, *, expected: int, base: int, operation_id: str | None = None
    ) -> int:
        """人工确认到期的临时覆盖。只复制所绑定的基础修订，不延长原有效期。"""
        key = canonical(key, self.environment)
        if type(base) is not int or not 1 <= base < 2**63:
            raise ValueError("基础版本必须是有效的正整数")

        def apply(c: sqlite3.Connection, prev: sqlite3.Row | None, now: float) -> int:
            if prev is None:
                raise Conflict("没有可复核的临时覆盖")
            state, original = lifecycle.review_base(self, c, prev, base, now)
            if original is None:
                raise Conflict(f"无法恢复基础版本，原因 {state}")
            rev = expected + 1
            # 复制的是原证据指纹和绝对到期时间。不能用今天的新文件给昨天的值背书。
            c.execute(
                "INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?)",
                (
                    self.scope,
                    key,
                    rev,
                    original["value"],
                    original["evidence"],
                    original["digest"],
                    now,
                    original["expires"],
                ),
            )
            lifecycle.bind(c, self.scope, key, rev, "restored", base)
            return rev

        return self._commit(key, expected, operation_id, ["restore", key, expected, base], apply)

    def explain(self, key: str, *, revision: int | None = None) -> dict:
        """说明修订、期限、来源和恢复资格，不把历史正文放进 Brief。"""
        return lifecycle.explain(self, key, revision_id=revision)

    def history(self, key: str) -> list[dict]:
        key = canonical(key, self.environment)
        with self.connection() as c:
            rows = c.execute(
                """SELECT * FROM decisions WHERE scope=? AND name=?
                ORDER BY rev DESC""",
                (self.scope, key),
            ).fetchall()
        return [
            {
                **{k: r[k] for k in dict(r) if k != "scope"},
                "state": "superseded" if i else self._status(r),
            }
            for i, r in enumerate(rows)
        ]

    def _heads(self) -> dict[str, sqlite3.Row]:
        with self.connection() as c:
            # SQLite 的单个 max 对应同一行；用显式连接使版本规则易于迁移。
            rows = c.execute(
                """SELECT d.* FROM decisions d JOIN (
                SELECT scope,name,MAX(rev) AS rev FROM decisions WHERE scope=? GROUP BY scope,name
                ) h USING(scope,name,rev) ORDER BY d.name""",
                (self.scope,),
            )
            return {r["name"]: r for r in rows}

    def _head(self, key: str) -> sqlite3.Row | None:
        with self.connection() as conn:
            return lifecycle.revision(conn, self.scope, key)

    def current(self, key: str, revision: int) -> bool:
        row = self._head(canonical(key, self.environment))
        return bool(row and row["rev"] == revision and self._status(row) == "current")

    def lookup(self, key: str) -> dict:
        key = canonical(key, self.environment)
        row = self._head(key)
        state = self._status(row) if row else "missing"
        result = {"key": key, "environment": self.environment, "state": state}
        if row:
            result["version"] = row["rev"]
            if row["expires"] is not None:
                result["expires_at"] = row["expires"]
            if state == "current":
                result.update(value=row["value"], source=row["evidence"] or "manual")
        return result

    def brief(
        self, query: str, *, budget: int = 1200, limit: int = 4, model_dir: Path | None = None
    ) -> Brief:
        if not query.strip() or not 1 <= budget <= 6000 or not 1 <= limit <= 20:
            raise ValueError("问题不能为空，预算 1–6000 字符，条目 1–20")
        heads = self._heads()
        excluded = {}
        documents = {}
        for key, row in heads.items():
            state = self._status(row)
            if state != "current":
                excluded[key] = state
            else:
                documents[key] = f"{key} {row['value']}"
        hits = rank(query, documents, model_dir=model_dir) if documents else []
        # 向量检索可能较慢，不能把计算前的旧快照直接塞回 Prompt。
        latest = self._heads()
        records: list[dict] = []
        lines: list[str] = []
        for hit in hits:
            key = hit.key
            row = heads[key]
            if key not in latest or latest[key]["rev"] != row["rev"]:
                excluded[key] = "version_changed"
                continue
            state = self._status(row)
            if state != "current":
                excluded[key] = state
                continue
            item = {
                "key": key,
                "version": row["rev"],
                "value": row["value"],
                "source": row["evidence"] or "manual",
            }
            if row["expires"] is not None:
                item["expires_at"] = row["expires"]
            if self.environment is not None:
                item["environment"] = self.environment
            text = _serialize(item)
            if len(records) >= limit:
                excluded[key] = "top_k"
            elif len("\n".join([*lines, text])) > budget:
                excluded[key] = "budget"
            else:
                lines.append(text)
                records.append(
                    {
                        **item,
                        "lexical_rank": hit.lexical_rank,
                        "semantic_rank": hit.semantic_rank,
                        "score": round(hit.score, 6),
                    }
                )
        for k in documents.keys() - {h.key for h in hits}:
            excluded[k] = "no_match"
        return Brief(records, excluded, "\n".join(lines))
