"""`liber purge`: everything, or one session (liber/purge.py, ARCHITECTURE.md §11, docs/decisions/0023)."""

import asyncio
import json
import shutil
import socket
import sqlite3
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, func, select

from liber import cli, pipeline, purge
from liber.cache.blobs import BlobStore
from liber.cache.content import keep_originals
from liber.config import Settings
from liber.plan import commands
from liber.session.store import (
    ChainNode,
    ContentCacheRecord,
    ExchangeSummaryRecord,
    ExchangeTokensRecord,
    RequestRecord,
    SessionRecord,
    Store,
)
from tests.helpers import summarize_now

FILLER = " - a sentence of ordinary conversation that a summary can say in far fewer words." * 6
SHARED = "The same reply in both chats" + FILLER  # one content hash, two sessions
PER_SESSION_TABLES = ("requests", "sessions", "branches", "chain_nodes", "items", "plan_versions", "plans")


def chat(first: str, marker: str) -> dict[str, Any]:
    texts = [first + FILLER, SHARED, f"Next ({marker})" + FILLER, "Fine." + FILLER, "And now?"]
    roles = ["user", "assistant"]
    return {
        "model": "claude-opus-5-5",
        "max_tokens": 100,
        "messages": [{"role": roles[i % 2], "content": text} for i, text in enumerate(texts)],
    }


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("LIBER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("LIBER_PORT", str(free_port()))  # nothing listens there: "the proxy is stopped"
    return Settings()


@pytest.fixture
async def store(settings: Settings) -> AsyncIterator[Store]:
    settings.data_dir.mkdir(parents=True)
    store = Store(settings.db_path)
    await store.create_tables()
    yield store
    await store.close()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


async def a_session(store: Store, blobs: BlobStore, first: str, marker: str) -> str:
    """A chat with a recorded request (its body holds `marker`), summaries, a plan summarizing its
    first exchange, and that exchange's originals kept as blobs."""
    request = chat(first, marker)
    prepared = await pipeline.prepare(store, json.dumps(request).encode())
    assert prepared.session_id is not None and prepared.parsed is not None
    session = prepared.session_id
    await store.add_request(
        RequestRecord(
            created_at=datetime.now(UTC),
            method="POST",
            path="/v1/messages",
            session_id=session,
            request_body=json.dumps(request),
        )
    )
    await summarize_now(store, session, prepared.parsed)
    await commands.create(store, session, summarize_through=1)
    await keep_originals(store, blobs, [item for item in prepared.parsed.items if item.msg_index <= 1])
    return session


async def rows(store: Store, table: Any, **where: str) -> int:
    def count(db: Any) -> int:
        query = select(func.count()).select_from(table)
        for column, value in where.items():
            query = query.where(getattr(table, column) == value)
        return int(db.scalar(query) or 0)

    return await store.run(count)


def without_secure_delete(store: Store) -> None:
    """New connections leave deleted bytes in place, so only the vacuum can remove them."""
    store.engine.dispose()  # pooled connections were opened before the listener

    def leave_bytes(connection: Any, record: Any) -> None:
        connection.execute("PRAGMA secure_delete = OFF")

    event.listen(store.engine, "connect", leave_bytes)


def stored_bytes(settings: Settings) -> bytes:
    """The database as it is on disk: the file and its write-ahead log."""
    return b"".join(
        Path(f"{settings.db_path}{suffix}").read_bytes()
        for suffix in ("", "-wal")
        if Path(f"{settings.db_path}{suffix}").exists()
    )


async def test_a_session_purge_deletes_its_data_and_keeps_what_another_session_uses(
    settings: Settings, store: Store
) -> None:
    blobs = BlobStore(settings.blobs_dir)
    gone = await a_session(store, blobs, "Set up the build", "MARKER-GONE")
    kept = await a_session(store, blobs, "Write the tests", "MARKER-KEPT")
    data = await purge.find_session_data(store, gone)
    gone_keys = data.exchange_keys
    kept_keys = (await purge.find_session_data(store, kept)).exchange_keys
    assert data.shared_hashes and data.own_hashes  # the shared reply, and the first message
    assert not gone_keys & kept_keys  # their exchanges differ (different first messages)

    # As on a SQLite build that leaves deleted rows' bytes in place (this one zeroes them by
    # default), with everything already copied from the log into the database file.
    without_secure_delete(store)
    await store.checkpoint()

    outcome = await purge.purge_session(store, blobs, gone)

    assert outcome.complete and outcome.message.startswith(f"Deleted session {gone}:")
    for table in PER_SESSION_TABLES:
        column = "id" if table == "sessions" else "session_id"
        sql = f"SELECT count(*) FROM {table} WHERE {column} = ?"  # table names from the list above
        left, other = [
            await store.run(lambda db, sid=sid, sql=sql: db.connection().exec_driver_sql(sql, (sid,)).scalar())
            for sid in (gone, kept)
        ]
        assert left == 0, table
        assert other, table  # the other session keeps all of its rows
    # The worker's results: the purged session's exchanges are gone, the other's are kept.
    for record in (ExchangeSummaryRecord, ExchangeTokensRecord):
        for key in gone_keys:
            assert await rows(store, record, exchange_key=key) == 0
        for key in kept_keys:
            assert await rows(store, record, exchange_key=key) == 1
    # Originals: the shared one stays (the other session's recall needs it), its own goes.
    for content_hash in data.own_hashes:
        assert blobs.get(content_hash) is None and await rows(store, ContentCacheRecord, content_hash=content_hash) == 0
    kept_blobs = [h for h in data.shared_hashes if await rows(store, ContentCacheRecord, content_hash=h)]
    assert kept_blobs and all(blobs.get(h) is not None for h in kept_blobs)
    # Vacuumed: the deleted text is nowhere in the database files, the other session's still is.
    # Checked with the database still open: closing it can rewrite pages and hide a leftover.
    on_disk = stored_bytes(settings)
    assert b"MARKER-GONE" not in on_disk and b"Set up the build" not in on_disk
    assert b"MARKER-KEPT" in on_disk


async def test_a_session_can_be_named_by_a_unique_prefix(settings: Settings, store: Store) -> None:
    blobs = BlobStore(settings.blobs_dir)
    session = await a_session(store, blobs, "Set up the build", "M1")

    found = await purge.find_session_data(store, session[:8])

    assert found.session_id == session
    with pytest.raises(purge.PurgeError, match="at least 8 characters"):
        await purge.find_session_data(store, session[:7])
    with pytest.raises(purge.PurgeError, match="no session starts with"):
        await purge.find_session_data(store, "zzzzzzzz")  # ids are hex: no session starts like this
    with pytest.raises(purge.PurgeError, match="no session 'x'"):
        await purge.find_session_data(store, "x")


async def test_an_ambiguous_prefix_is_refused(settings: Settings, store: Store) -> None:
    for session_id in ("abcdef1200000000", "abcdef1299999999"):
        await store.run(lambda db, i=session_id: db.add(SessionRecord(id=i, root_hash=i, created_at=datetime.now(UTC))))

    with pytest.raises(purge.PurgeError, match="more than one session starts with"):
        await purge.find_session_data(store, "abcdef12")


# --- The command --------------------------------------------------------------------------------


def run_cli(*argv: str) -> int:
    with pytest.raises(SystemExit) as finished:
        cli.main(["purge", *argv])
    code: int = finished.value.code  # type: ignore[assignment]
    return code


def seed(settings: Settings) -> str:
    async def make() -> str:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        store = Store(settings.db_path)
        await store.create_tables()
        session = await a_session(store, BlobStore(settings.blobs_dir), "Set up the build", "MARKER")
        await store.close()
        return session

    return asyncio.run(make())


def answering(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    """A terminal where the user types `answers`, in order; returns the questions asked."""
    asked: list[str] = []
    replies = iter(answers)

    def ask(question: str) -> str:
        asked.append(question)
        return next(replies)

    monkeypatch.setattr(cli, "stdin_is_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", ask)
    return asked


def test_purge_says_what_it_will_delete_and_asks_first(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = seed(settings)
    asked = answering(monkeypatch, "n", "", "no")

    assert run_cli("--session", session) == 1  # 1: nothing deleted
    out = capsys.readouterr().out
    assert out.startswith(f"liber purge will delete session {session}:")
    assert cli.SKIP_CONFIRM_HINT in out  # how to stop being asked
    assert out.rstrip().endswith("Nothing deleted.")
    assert run_cli() == 1  # Enter: the default is no
    assert "liber purge will delete all of Liber's data" in capsys.readouterr().out
    assert run_cli("--session", session[:8]) == 1

    assert asked == ["Delete it? [y/N] "] * 3
    assert settings.db_path.exists() and settings.blobs_dir.exists()
    assert b"MARKER" in stored_bytes(settings)  # nothing was deleted


@pytest.mark.parametrize("answer", ["y", "Y", " yes "])
def test_answering_yes_deletes(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], answer: str
) -> None:
    session = seed(settings)
    answering(monkeypatch, answer)

    assert run_cli("--session", session) == 0
    assert f"Deleted session {session}" in capsys.readouterr().out


def test_ctrl_d_or_ctrl_c_is_a_no(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(settings)
    monkeypatch.setattr(cli, "stdin_is_terminal", lambda: True)
    for interruption in (EOFError, KeyboardInterrupt):

        def interrupted(question: str, interruption: type[BaseException] = interruption) -> str:
            raise interruption

        monkeypatch.setattr("builtins.input", interrupted)
        assert run_cli() == 1
        assert capsys.readouterr().out.rstrip().endswith("Nothing deleted.")
    assert settings.db_path.exists()


def test_without_a_terminal_nothing_is_deleted_unless_yes(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    session = seed(settings)  # tests run without a terminal on stdin

    assert run_cli("--session", session) == 1
    out = capsys.readouterr().out
    assert "Nothing deleted: there's no terminal to answer in. Add --yes" in out
    assert settings.db_path.exists() and b"MARKER" in stored_bytes(settings)


def test_the_question_can_be_turned_off(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = seed(settings)
    asked = answering(monkeypatch)  # any question would fail: no answers are given
    monkeypatch.setenv("LIBER_PURGE_CONFIRM", "false")

    assert run_cli("--session", session) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"liber purge will delete session {session}:") and f"Deleted session {session}" in out
    assert cli.SKIP_CONFIRM_HINT not in out and asked == []


def test_answering_yes_to_a_full_purge_deletes_everything(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(settings)
    answering(monkeypatch, "y")

    assert run_cli() == 0
    assert "Deleted all of Liber's data" in capsys.readouterr().out
    assert not settings.db_path.exists() and not settings.blobs_dir.exists()


def test_yes_skips_the_question_even_on_a_terminal(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = seed(settings)
    asked = answering(monkeypatch)  # no answers: a question would fail the test

    assert run_cli("--session", session, "--yes") == 0
    assert asked == [] and f"Deleted session {session}" in capsys.readouterr().out


def test_without_a_terminal_a_full_purge_deletes_nothing(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(settings)

    assert run_cli() == 1
    assert "Nothing deleted: there's no terminal to answer in" in capsys.readouterr().out
    assert settings.db_path.exists() and settings.blobs_dir.exists()


@pytest.mark.parametrize(
    ("given", "says"),
    [
        ("zzzzzzzz", "no session starts with"),
        ("abc", "at least 8 characters"),
        ("abcdef12", "more than one session starts with"),
    ],
)
def test_a_bad_session_id_is_refused_before_any_question(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], given: str, says: str
) -> None:
    seed(settings)

    async def two_alike() -> None:
        store = Store(settings.db_path)
        for session_id in ("abcdef1200000000", "abcdef1299999999"):
            await store.run(
                lambda db, i=session_id: db.add(SessionRecord(id=i, root_hash=i, created_at=datetime.now(UTC)))
            )
        await store.close()

    asyncio.run(two_alike())
    asked = answering(monkeypatch)

    assert run_cli("--session", given) == 1
    assert says in capsys.readouterr().out and asked == []


def test_vacuum_never_asks(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(settings)
    assert run_cli("--vacuum") == 0  # no terminal: fine, nothing to confirm
    asked = answering(monkeypatch)

    assert run_cli("--vacuum") == 0
    assert asked == [] and "Vacuumed the database" in capsys.readouterr().out


def test_purge_everything_deletes_the_database_and_blobs_only(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(settings)
    other = settings.data_dir / "my-notes.txt"
    other.write_text("not Liber's")

    assert run_cli("--yes") == 0
    assert "Deleted all of Liber's data" in capsys.readouterr().out
    assert sorted(path.name for path in settings.data_dir.iterdir()) == ["my-notes.txt"]
    assert run_cli() == 0
    assert "Nothing to delete" in capsys.readouterr().out


def test_purge_one_session_from_the_command_line(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    session = seed(settings)

    assert run_cli("--session", session[:10], "--yes") == 0
    assert f"Deleted session {session}" in capsys.readouterr().out
    assert run_cli("--session", session, "--yes") == 1  # it's gone now
    assert "no session" in capsys.readouterr().out


def test_a_session_can_be_purged_before_an_older_database_is_upgraded(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    # Saying what will go only reads: until something is deleted, a newer column (ADR 0025) isn't there.
    session = seed(settings)
    with sqlite3.connect(settings.db_path) as connection:
        connection.execute("ALTER TABLE items DROP COLUMN setup")

    code = run_cli("--session", session, "--yes")

    assert (code, f"Deleted session {session}" in capsys.readouterr().out) == (0, True)


@pytest.fixture
def listening(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Something answering on Liber's port, as a running `liber serve` would."""
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        monkeypatch.setenv("LIBER_PORT", str(server.getsockname()[1]))
        yield


def test_purge_refuses_while_the_proxy_is_running(
    settings: Settings, listening: None, capsys: pytest.CaptureFixture[str]
) -> None:
    session = seed(settings)

    assert run_cli("--yes") == 1
    assert run_cli("--session", session, "--yes") == 1
    assert "Stop `liber serve` first" in capsys.readouterr().out
    assert settings.db_path.exists() and settings.blobs_dir.exists()


def test_a_session_purge_without_a_database_says_so(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_cli("--session", "abcdef1234", "--yes") == 1
    assert "no Liber database" in capsys.readouterr().out


# --- Edge cases (review of ADR 0023) ------------------------------------------------------------


async def test_like_wildcards_in_a_prefix_match_nothing(settings: Settings, store: Store) -> None:
    await a_session(store, BlobStore(settings.blobs_dir), "Set up the build", "M1")

    for wildcards in ("%%%%%%%%", "________", "%_%_%_%_"):
        with pytest.raises(purge.PurgeError, match="no session starts with"):
            await purge.find_session_data(store, wildcards)


async def test_every_branch_of_a_forked_session_is_purged(settings: Settings, store: Store) -> None:
    blobs = BlobStore(settings.blobs_dir)
    session = await a_session(store, blobs, "Set up the build", "M1")
    fork = chat("Set up the build", "M1")
    fork["messages"][2:] = [
        {"role": "user", "content": "A different question" + FILLER},
        {"role": "assistant", "content": "A different answer" + FILLER},
        {"role": "user", "content": "And then?"},
    ]
    prepared = await pipeline.prepare(store, json.dumps(fork).encode())
    assert prepared.session_id == session and prepared.parsed is not None  # the same session, a new branch
    await summarize_now(store, session, prepared.parsed)
    data = await purge.find_session_data(store, session)
    assert len(data.exchange_keys) == 3  # 0-1 shared by both branches, 2-3 on each

    assert (await purge.purge_session(store, blobs, session)).complete

    for key in data.exchange_keys:
        assert await rows(store, ExchangeSummaryRecord, exchange_key=key) == 0
    assert await rows(store, ChainNode, session_id=session) == 0


async def test_requests_tied_to_no_session_are_named_and_left_to_a_full_purge(settings: Settings, store: Store) -> None:
    session = await a_session(store, BlobStore(settings.blobs_dir), "Set up the build", "M1")
    await store.add_request(RequestRecord(created_at=datetime.now(UTC), method="POST", path="/v1/messages"))

    data = await purge.find_session_data(store, session)
    await purge.purge_session(store, BlobStore(settings.blobs_dir), session)

    assert data.unattributed_requests == 1
    assert "Not included: 1 request(s) Liber never tied to a session" in data.describe()
    assert await store.run(lambda db: db.scalar(select(func.count()).select_from(RequestRecord))) == 1


async def test_a_blob_that_cant_be_deleted_is_reported_and_the_vacuum_still_runs(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    blobs = BlobStore(settings.blobs_dir)
    gone = await a_session(store, blobs, "Set up the build", "MARKER-GONE")
    own = (await purge.find_session_data(store, gone)).own_hashes
    missing = sorted(own)[0]
    blobs.path_for(missing).unlink()  # already gone: that's fine
    unlink = Path.unlink

    def refuse(path: Path, missing_ok: bool = False) -> None:
        if path.name in own and path.name != missing:
            raise PermissionError("in use")  # as on Windows, for a file another program has open
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse)
    without_secure_delete(store)
    await store.checkpoint()

    outcome = await purge.purge_session(store, blobs, gone)

    assert not outcome.complete
    assert f"{len(own) - 1} blob file(s) couldn't be deleted" in outcome.message
    assert "liber purge --vacuum" in outcome.message
    assert b"MARKER-GONE" not in stored_bytes(settings)  # vacuumed all the same


async def test_a_vacuum_held_back_by_another_connection_is_reported(settings: Settings, store: Store) -> None:
    session = await a_session(store, BlobStore(settings.blobs_dir), "Set up the build", "M1")
    other = sqlite3.connect(settings.db_path)
    other.execute("BEGIN")
    other.execute("SELECT count(*) FROM sessions").fetchone()  # a reader holding the log back

    async def short_vacuum(busy_timeout_ms: int = 100) -> None:
        await Store.vacuum(store, busy_timeout_ms=100)

    store.vacuum = short_vacuum  # type: ignore[method-assign]
    try:
        held = await purge.purge_session(store, BlobStore(settings.blobs_dir), session)
        still_held = await purge.vacuum_only(store)
    finally:
        other.rollback()
        other.close()
    finished = await purge.vacuum_only(store)

    assert not held.complete and "couldn't be vacuumed (VacuumIncomplete)" in held.message
    assert not still_held.complete
    assert finished.complete


def test_a_full_purge_that_cant_delete_a_file_says_so(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(settings)

    def refuse(path: Any, *args: Any, **kwargs: Any) -> None:
        raise PermissionError("in use")

    monkeypatch.setattr(shutil, "rmtree", refuse)

    assert run_cli("--yes") == 1
    out = capsys.readouterr().out
    assert "Deleted only part of Liber's data" in out and "blobs (PermissionError)" in out
    assert not settings.db_path.exists() and settings.blobs_dir.exists()


def test_vacuum_from_the_command_line(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    seed(settings)

    assert run_cli("--vacuum") == 0
    assert "Vacuumed the database" in capsys.readouterr().out


def test_hashes_are_queried_in_batches() -> None:
    values = {f"{n:064x}" for n in range(1201)}

    sizes = [len(batch) for batch in purge.batches(values)]

    assert sizes == [500, 500, 201]
    assert [value for batch in purge.batches(values) for value in batch] == sorted(values)
