"""旧版交接可原地升级；服务只读打开不应迁移或修复缺损结构。"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from paicli.relay.graph_types import Closure, Edge, Kind, graph_available
from paicli.relay.handoff import resolve
from paicli.relay.store import Ledger


def test_upgrade_from_v07_keeps_pins_and_read_only_does_not_migrate(tmp_path):
    path = tmp_path / "legacy"
    view = Ledger(path, tmp_path, "dev", environment="local", read_only=True)
    refs = {"custom.a": 1, "custom.b": 1}
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""
            CREATE TABLE decisions(scope, name, rev, value, evidence, digest, created, expires,
                                   PRIMARY KEY(scope, name, rev));
            CREATE TABLE handoffs(scope, name, revision, refs, PRIMARY KEY(scope, name));
        """)
        for key in refs:
            conn.execute(
                "INSERT INTO decisions VALUES(?,?,1,?,NULL,NULL,0,NULL)", (view.scope, key, key)
            )
        conn.execute("INSERT INTO handoffs VALUES(?,'old',3,?)", (view.scope, json.dumps(refs)))
    original = path.read_bytes()
    before = resolve(view, "old", expected_revision=3)
    assert before["status"] == "ready" and before["references"] == refs
    assert path.read_bytes() == original

    def open_ledger(_):
        return Ledger(path, tmp_path, "dev", environment="local")

    with ThreadPoolExecutor(max_workers=3) as pool:
        books = list(pool.map(open_ledger, range(3)))
    for book in [*books, view]:
        assert resolve(book, "old", expected_revision=3) == before
        with book.connection() as conn:
            assert graph_available(conn)
            assert conn.execute("SELECT graph_digest FROM handoffs").fetchone()[0] == ""


def test_broken_graph_not_treated_as_legacy(tmp_path):
    path = tmp_path / "ledger"
    book = Ledger(path, tmp_path, "dev", environment="ci")
    with book.connection() as conn:
        conn.execute("DROP TABLE memory_edges")
    with pytest.raises(sqlite3.DatabaseError):
        Ledger(path, tmp_path, "dev", environment="ci")


def test_group_digest_is_local_order_independent_and_includes_edge_revisions():
    refs = (("custom.a", 1), ("custom.b", 2), ("custom.c", 1))
    ab = Edge(Kind.REQUIRES, "custom.a", "custom.b", 1, 2, 1, True)
    ac = Edge(Kind.REQUIRES, "custom.a", "custom.c", 1, 1, 1, True)
    renewed = Edge(Kind.REQUIRES, "custom.a", "custom.b", 1, 2, 3, True)
    assert Closure(refs, ()).digest == ""
    assert Closure(refs, (ab, ac)).digest == Closure(refs[::-1], (ac, ab)).digest
    assert Closure(refs, (ab, ac)).digest != Closure(refs, (renewed, ac)).digest
