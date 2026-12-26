import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from paicli.relay import focus
from paicli.relay.store import Conflict, Ledger

REFS = ("tests@1/test.command", "tests@1/custom.policy")
SESSION = "Review-1.A_b"


@pytest.fixture
def book(tmp_path):
    return Ledger(tmp_path / "ledger.db", tmp_path, "dev", environment="local")


def write(book, expected=0, refs=REFS):
    with book.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return focus.save(conn, book.scope, SESSION, expected=expected, refs=refs)


def test_read_only_legacy_ledger_and_caller_rollback(book):
    reader = Ledger(book.db, book.root, "dev", environment="local", read_only=True)
    with reader.connection() as conn:
        assert focus.load(conn, reader.scope, SESSION) == focus.Focus()
    with book.connection() as conn:
        with pytest.raises(ValueError):
            focus.save(conn, book.scope, SESSION, expected=0, refs=REFS)
        conn.execute("BEGIN IMMEDIATE")
        focus.save(conn, book.scope, SESSION, expected=0, refs=REFS)
        assert focus.load(conn, book.scope, SESSION) == focus.Focus(1, REFS)
        conn.rollback()
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='session_focus'").fetchone()


def test_only_refs_persist_within_scope_and_session(book, tmp_path):
    book.write("test.command", "PRIVATE COMMAND", expected=0)
    assert write(book) == focus.Focus(1, REFS)
    other = tmp_path / "other"
    other.mkdir()
    others = [
        Ledger(book.db, other, "dev", environment="local"),
        Ledger(book.db, tmp_path, "someone", environment="local"),
        Ledger(book.db, tmp_path, "dev", environment="ci"),
    ]
    with book.connection() as conn:
        row = conn.execute("SELECT * FROM session_focus").fetchone()
        assert tuple(row) == (book.scope, SESSION, 1, json.dumps(REFS))
        assert focus.load(conn, book.scope, SESSION) == focus.Focus(1, REFS)
        assert focus.load(conn, book.scope, "other") == focus.Focus()
        for ledger in others:
            assert focus.load(conn, ledger.scope, SESSION) == focus.Focus()


def test_only_one_writer_can_advance_the_same_revision(book):
    def submit(ref):
        try:
            return write(book, 0, (ref,))
        except Conflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, REFS))
    assert results.count(None) == 1
    with book.connection() as conn:
        assert focus.load(conn, book.scope, SESSION) in results


def test_delayed_reply_cannot_overwrite_another_reply_or_clear(book):
    assert focus.clear(book, SESSION) == focus.Focus(1)
    with pytest.raises(Conflict):
        write(book, 0)
    assert write(book, 1) == focus.Focus(2, REFS)
    with pytest.raises(Conflict):
        write(book, 1, REFS[:1])
    assert focus.clear(book, SESSION) == focus.Focus(3)
    with pytest.raises(Conflict):
        write(book, 2)
    with book.connection() as conn:
        assert focus.load(conn, book.scope, SESSION) == focus.Focus(3)
    assert write(book, 3, REFS[:1]) == focus.Focus(4, REFS[:1])


def test_valid_limits(book):
    refs = tuple(f"{'t' * 64}@{2**63 - 1}/{'a' * 62}{i:02d}" for i in range(64))
    with book.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        focus.save(conn, book.scope, "s" * 64, expected=0, refs=refs)
        assert focus.load(conn, book.scope, "s" * 64) == focus.Focus(1, refs)


def test_invalid_input_does_not_create_state(book):
    with book.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for session in ("", "a" * 65, "全角", "a b", "a/b", None):
            with pytest.raises(ValueError):
                focus.load(conn, book.scope, session)
            with pytest.raises(ValueError):
                focus.save(conn, book.scope, session, expected=0, refs=REFS)
        for expected in (True, -1, 1.5, 2**63):
            with pytest.raises(ValueError):
                focus.save(conn, book.scope, SESSION, expected=expected, refs=REFS)
        for refs in (
            list(REFS),
            REFS * 33,
            (None,),
            ("Test@1/key",),
            ("t@1/Key",),
            ("t@1/key/value",),
            ("t@0/key",),
            ("t@01/key",),
            (f"t@{2**63}/key",),
            ("t@1/key\n",),
        ):
            with pytest.raises(ValueError):
                focus.save(conn, book.scope, SESSION, expected=0, refs=refs)
        assert focus.load(conn, book.scope, SESSION) == focus.Focus()


@pytest.mark.parametrize(
    "revision,refs",
    [(0, "[]"), (1.5, "[]"), (1, "{"), (1, "{}"), (1, '["plain text"]'), (1, b"[]")],
)
def test_corrupt_state_cannot_be_read_or_overwritten(book, revision, refs):
    write(book)
    with book.connection() as conn:
        conn.execute("UPDATE session_focus SET revision=?,refs=?", (revision, refs))
        with pytest.raises(ValueError):
            focus.load(conn, book.scope, SESSION)
    with pytest.raises(ValueError):
        write(book, 1)
