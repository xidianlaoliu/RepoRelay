"""临时覆盖与正式替换的工程约束。对照 MemFSM/ValidMem 的两种时态，不评估模型。"""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from paicli.relay import handoff
from paicli.relay.extract import propose
from paicli.relay.store import Conflict, Ledger

COMMAND = "test.command"
POLICY = "custom.test.policy"


@pytest.fixture
def book(tmp_path):
    return Ledger(tmp_path / "ledger.db", tmp_path, "dev", environment="ci", clock=lambda: 100)


def test_expiry_explains_but_never_reactivates_old_handoff(book):
    book.write(COMMAND, "pytest -q", expected=0, ttl=60)
    book.write(POLICY, "隔离环境", expected=0)
    handoff.compose(book, "tests", {COMMAND: 1, POLICY: 1}, expected=0)
    book.write(COMMAND, "pytest -x", expected=1, ttl=10, temporary=True)
    assert book.lookup(COMMAND)["value"] == "pytest -x"
    assert book.explain(COMMAND)["review"] == "not_expired"
    with pytest.raises(Conflict, match="not_expired"):
        book.restore(COMMAND, expected=2, base=1)
    # 当前活动的临时约定也必须让接手人能看到绝对截止时间。
    assert book.brief("pytest").records[0]["expires_at"] == 110
    assert handoff.resolve(book, "tests")["records"] == []
    book.clock = lambda: 110
    assert book.lookup(COMMAND)["state"] == "expired"
    assert not book.brief("pytest").records
    assert not book.current(COMMAND, 1)
    assert book.explain(COMMAND)["review"] == "needs_confirmation"
    assert "recorded_value" not in book.explain(COMMAND)
    prior = book.explain(COMMAND, revision=1)
    assert prior["purpose"] == "explanation_only"
    assert prior["recorded_value"] == "pytest -q" and prior["superseded"]
    assert not prior["expired"]
    with pytest.raises(Conflict, match="base_mismatch"):
        book.restore(COMMAND, expected=2, base=2)
    assert book.restore(COMMAND, expected=2, base=1, operation_id="restore-1") == 3
    assert book.restore(COMMAND, expected=2, base=1, operation_id="restore-1") == 3
    restored = book.lookup(COMMAND)
    assert restored["version"] == 3 and restored["expires_at"] == 160
    assert restored["value"] == "pytest -q"
    assert book.explain(COMMAND)["change"] == "restored"
    past = book.explain(COMMAND, revision=2)
    assert past["expired"] and past["superseded"] and "review" not in past
    # 文本一样不表示用户确认的是同一组依据。
    assert handoff.resolve(book, "tests")["reasons"] == {COMMAND: "version_changed"}
    handoff.compose(book, "tests", {COMMAND: 3, POLICY: 1}, expected=1)
    assert handoff.resolve(book, "tests")["status"] == "ready"
    book.clock = lambda: 160
    assert handoff.resolve(book, "tests")["records"] == []


def test_standard_ttl_has_no_restore_link_and_old_receipts_survive(book):
    # 模拟升级前数据库，不重写原有历史和幂等回执。
    book.write(COMMAND, "pytest", expected=0, operation_id="original")
    with book.connection() as conn:
        conn.execute("DROP TABLE revision_links")
        # v0.2 的回执不含变更类型，临时标记不能改写普通操作的历史指纹。
        raw = b'["test.command", "pytest", 0, null, null, null]'
        fingerprint = conn.execute("SELECT fingerprint FROM receipts").fetchone()[0]
        assert fingerprint == hashlib.sha256(raw).hexdigest()
    upgraded = Ledger(book.db, book.root, "dev", environment="ci", clock=book.clock)
    assert upgraded.write(COMMAND, "pytest", expected=0, operation_id="original") == 1
    upgraded.write(COMMAND, "pytest -q", expected=1, ttl=10, operation_id="change")
    with pytest.raises(Conflict):
        upgraded.write(
            COMMAND, "pytest -q", expected=1, ttl=10, temporary=True, operation_id="change"
        )
    upgraded.clock = lambda: 110
    assert "review" not in upgraded.explain(COMMAND)
    with pytest.raises(Conflict, match="not_temporary"):
        upgraded.restore(COMMAND, expected=2, base=1)
    assert "value" not in upgraded.lookup(COMMAND)


def test_explicit_intent_scope_and_delete(book):
    with pytest.raises(Conflict):
        book.write(COMMAND, "pytest", expected=0, ttl=10, temporary=True)
    book.write(COMMAND, "pytest", expected=0)
    with pytest.raises(ValueError, match="ttl"):
        book.write(COMMAND, "pytest -x", expected=1, temporary=True)
    book.write("ci.test.command", "pytest -x", expected=1, temporary=True, ttl=10)
    with pytest.raises(Conflict, match="嵌套"):
        book.write(COMMAND, "pytest -s", expected=2, temporary=True, ttl=9)
    for other in (
        Ledger(book.db, book.root, "dev", environment="local"),
        Ledger(book.db, book.root, "another", environment="ci"),
    ):
        assert other.explain(COMMAND, revision=1)["state"] == "missing"
        with pytest.raises(Conflict):
            other.restore(COMMAND, expected=2, base=1)
    book.write(COMMAND, None, expected=2)
    assert book.explain(COMMAND)["state"] == "deleted"
    assert book.explain(COMMAND, revision=1)["state"] == "missing"
    assert "recorded_value" not in book.explain(COMMAND, revision=3)
    with book.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM revision_links").fetchone()[0] == 0
    with pytest.raises(Conflict):
        book.restore(COMMAND, expected=2, base=1)


def test_restore_rechecks_original_file_even_after_good_preview(book):
    p = book.root / "rules.md"
    p.write_text("old")
    book.write(COMMAND, "pytest", expected=0, evidence=p.name)
    book.write(COMMAND, "pytest -q", expected=1, temporary=True, ttl=3)
    book.clock = lambda: 103
    assert book.explain(COMMAND)["review"] == "needs_confirmation"
    p.write_text("updated")
    with pytest.raises(Conflict, match="source_changed"):
        book.restore(COMMAND, expected=2, base=1)
    assert book.explain(COMMAND, revision=1)["source_state"] == "source_changed"
    p.unlink()
    assert book.explain(COMMAND)["review"] == "source_missing"
    assert len(book.history(COMMAND)) == 2


def test_time_and_field_evidence_are_not_reset(tmp_path):
    store = Ledger(tmp_path / "db", tmp_path, "dev", environment="shared", clock=lambda: 10)
    path = tmp_path / "pyproject.toml"
    key = "python.requires"
    path.write_text('[project]\nrequires-python=">=3.11"\n')
    digest, fields = propose(tmp_path)
    store.write(key, fields[key], expected=0, ttl=15, evidence=path.name, reviewed_digest=digest)
    store.write(key, ">=3.12", expected=1, temporary=True, ttl=3)
    store.clock = lambda: 13
    path.write_text('[project]\nrequires-python=">=3.11"\nname="new"\n')
    store.restore(key, expected=2, base=1)
    assert store.lookup(key)["expires_at"] == 25
    assert store.history(key)[0]["digest"] == store.history(key)[2]["digest"]
    store.write(key, ">=3.13", expected=3, ttl=20, temporary=True)
    store.clock = lambda: 35
    with pytest.raises(Conflict, match="expired"):
        store.restore(key, expected=4, base=3)


def test_restore_competes_with_replacement(book):
    book.write(COMMAND, "pytest", expected=0)
    book.write(COMMAND, "pytest -x", expected=1, ttl=10, temporary=True)
    book.clock = lambda: 110
    gate = Barrier(2)

    def action(restore):
        gate.wait(timeout=8)
        try:
            if restore:
                return book.restore(COMMAND, expected=2, base=1)
            return book.write(COMMAND, "pytest -s", expected=2)
        except Conflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert set(pool.map(action, (True, False))) == {None, 3}
    assert len(book.history(COMMAND)) == 3
