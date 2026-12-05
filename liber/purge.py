"""`liber purge`: delete Liber's stored data, all of it or one session (ARCHITECTURE.md §11, docs/decisions/0023).

    liber purge                     everything: the database files and the blobs directory
    liber purge --session ID        one session (full id, or a unique prefix of 8+ characters)

Without `--yes`, both only say what they would delete.

What one session leaves behind and what it doesn't:
- its rows in every per-session table go: requests, sessions, branches, chain_nodes, items,
  plan_versions (summary text, pinned and kept code) and plans;
- the worker's results for its exchanges go too, even if another session has the same exchange:
  they're caches, and that session's worker writes them again;
- its originals (blobs, content_cache rows) go, except those another session's items still have:
  a blob can't be written again from a cache, and recall in that session needs it;
- then the database is vacuumed and its log emptied, so the deleted text isn't left in free pages.

Purge refuses while something answers on Liber's address: a running proxy keeps recent
conversations in memory and would record a chat again, and vacuuming needs the database to itself.
"""

import shutil
import socket
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from liber.cache import exchanges
from liber.cache.blobs import HASH, BlobStore
from liber.config import Settings
from liber.session.store import (
    BranchRecord,
    ChainNode,
    ContentCacheRecord,
    ExchangeSummaryRecord,
    ExchangeTokensRecord,
    ItemRecord,
    PlanStateRecord,
    PlanVersionRecord,
    RequestRecord,
    SessionRecord,
    Store,
)

DATABASE_SUFFIXES = ("", "-wal", "-shm", "-journal")  # liber.db and SQLite's files beside it
SHORTEST_PREFIX = 8  # a session id prefix shorter than this is too easy to get wrong
BATCH = 500  # values per IN (...): SQLite limits the parameters of one statement


class PurgeError(Exception):
    """Purge can't go ahead; the message says why."""


def batches(values: set[str] | frozenset[str]) -> Iterator[list[str]]:
    ordered = sorted(values)
    for start in range(0, len(ordered), BATCH):
        yield ordered[start : start + BATCH]


def proxy_running(host: str, port: int) -> bool:
    """Does something answer on Liber's address? Then purge waits for it to be stopped."""
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


# --- Everything ---------------------------------------------------------------------------------


def stored_files(settings: Settings) -> list[Path]:
    """Liber's files in the data directory: the database's, and the blobs directory."""
    database = [Path(f"{settings.db_path}{suffix}") for suffix in DATABASE_SUFFIXES]
    return [path for path in [*database, settings.blobs_dir] if path.exists()]


def describe_everything(settings: Settings) -> str:
    files = stored_files(settings)
    if not files:
        return f"Nothing to delete: no Liber data in {settings.data_dir}."
    size = sum(file_size(path) for path in files)
    names = ", ".join(path.name for path in files)
    return f"All of Liber's data in {settings.data_dir}: {names} ({size:,} bytes)."


def purge_everything(settings: Settings) -> str:
    """Delete the database files and the blobs directory; other files there are left alone."""
    files = stored_files(settings)
    for path in files:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    return f"Deleted all of Liber's data in {settings.data_dir} ({len(files)} file(s) or folder(s))."


def file_size(path: Path) -> int:
    if path.is_dir():
        return sum(child.stat().st_size for child in path.rglob("*") if child.is_file())
    return path.stat().st_size


# --- One session --------------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionData:
    """What a session's purge deletes, worked out before anything is deleted."""

    session_id: str
    requests: int
    items: int
    plan_versions: int
    exchange_keys: frozenset[str]  # its exchanges: their summaries and token counts go
    own_hashes: frozenset[str]  # content only this session has: its blobs go
    shared_hashes: frozenset[str]  # content another session has too: its blobs stay

    def describe(self) -> str:
        return (
            f"session {self.session_id}: {self.requests} request(s), {self.items} item(s), "
            f"{self.plan_versions} plan version(s), the worker's results for {len(self.exchange_keys)} "
            f"exchange(s), and the originals of {len(self.own_hashes)} item(s) only it has "
            f"(the originals of {len(self.shared_hashes)} that another session also has are kept)."
        )


def find_session(db: Session, given: str) -> str:
    """The session `given` names: its full id, or a prefix only one session has."""
    if db.get(SessionRecord, given) is not None:
        return given
    if len(given) < SHORTEST_PREFIX:
        raise PurgeError(f"no session {given!r} (give the full id, or at least {SHORTEST_PREFIX} characters of it)")
    pattern = given.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    found = list(db.scalars(select(SessionRecord.id).where(SessionRecord.id.like(pattern, escape="\\")).limit(2)))
    if not found:
        raise PurgeError(f"no session starts with {given!r}")
    if len(found) > 1:
        raise PurgeError(f"more than one session starts with {given!r}: give more of the id")
    return found[0]


def session_data(db: Session, session_id: str) -> SessionData:
    def count(table: Any, column: Any) -> int:
        return int(db.scalar(select(func.count()).select_from(table).where(column == session_id)) or 0)

    items = list(
        db.scalars(
            select(ItemRecord)
            .where(ItemRecord.session_id == session_id)
            .order_by(ItemRecord.msg_index, ItemRecord.block_index)
        )
    )
    hashes = {item.content_hash for item in items}
    shared: set[str] = set()
    for batch in batches(hashes):
        shared |= set(
            db.scalars(
                select(ItemRecord.content_hash)
                .where(ItemRecord.content_hash.in_(batch), ItemRecord.session_id != session_id)
                .distinct()
            )
        )
    return SessionData(
        session_id=session_id,
        requests=count(RequestRecord, RequestRecord.session_id),
        items=len(items),
        plan_versions=count(PlanVersionRecord, PlanVersionRecord.session_id),
        exchange_keys=frozenset(exchange_keys(db, session_id, items)),
        own_hashes=frozenset(hashes - shared),
        shared_hashes=frozenset(shared),
    )


def exchange_keys(db: Session, session_id: str, items: list[ItemRecord]) -> set[str]:
    """The keys of the completed exchanges on every branch of the session (cache/exchanges.py)."""
    rows = db.execute(select(ChainNode.hash, ChainNode.parent_hash).where(ChainNode.session_id == session_id))
    parents = {node_hash: parent_hash for node_hash, parent_hash in rows}
    by_node: dict[str, list[ItemRecord]] = {}
    for item in items:  # in conversation order, so each branch's items stay in order
        by_node.setdefault(item.node_hash, []).append(item)
    keys: set[str] = set()
    for head in db.scalars(select(BranchRecord.head_hash).where(BranchRecord.session_id == session_id)):
        on_branch = set()
        node = head
        while node in parents:  # from the branch's newest message back to its first
            on_branch.add(node)
            node = parents[node]
        branch_items = sorted(
            (item for node_hash in on_branch for item in by_node.get(node_hash, [])),
            key=lambda item: (item.msg_index, item.block_index),
        )
        keys |= {exchange.key for exchange in exchanges.completed_exchanges(cast(list[Any], branch_items))}
    return keys


def delete_session_rows(db: Session, data: SessionData) -> None:
    """Every row of the session, its exchanges' cached results and its own originals' entries."""
    session_id = data.session_id
    for table, column in (
        (RequestRecord, RequestRecord.session_id),
        (ItemRecord, ItemRecord.session_id),
        (ChainNode, ChainNode.session_id),
        (BranchRecord, BranchRecord.session_id),
        (PlanVersionRecord, PlanVersionRecord.session_id),
        (PlanStateRecord, PlanStateRecord.session_id),
        (SessionRecord, SessionRecord.id),
    ):
        db.execute(delete(table).where(column == session_id))
    for batch in batches(data.exchange_keys):
        db.execute(delete(ExchangeSummaryRecord).where(ExchangeSummaryRecord.exchange_key.in_(batch)))
        db.execute(delete(ExchangeTokensRecord).where(ExchangeTokensRecord.exchange_key.in_(batch)))
    for batch in batches(data.own_hashes):
        db.execute(delete(ContentCacheRecord).where(ContentCacheRecord.content_hash.in_(batch)))


async def find_session_data(store: Store, given: str) -> SessionData:
    def work(db: Session) -> SessionData:
        return session_data(db, find_session(db, given))

    return await store.run(work)


async def purge_session(store: Store, blobs: BlobStore, given: str) -> str:
    """Delete one session; returns what was deleted. One write transaction, then the blobs, then a vacuum."""

    def work(db: Session) -> SessionData:
        # Worked out again inside the write lock, so it's exactly what's deleted.
        data = session_data(db, find_session(db, given))
        delete_session_rows(db, data)
        return data

    data = await store.run(work, immediate=True)
    removed = 0
    for content_hash in sorted(data.own_hashes):
        if not HASH.fullmatch(content_hash):
            continue  # not a blob name (an old or odd row): nothing on disk to delete
        path = blobs.path_for(content_hash)
        if path.exists():
            path.unlink()
            removed += 1
    await store.vacuum()
    return f"Deleted {data.describe()} Blob files removed: {removed}."
