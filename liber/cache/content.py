"""The content-addressed cache for replaced originals: content hash -> blob path (ARCHITECTURE.md §7).

Originals are those of offloaded items and of summarized ranges (docs/decisions/0021); recall
reads them back (cache/recall.py). Hashes never change, so an entry stays valid in every session
that contains the same content.
The worker's exact token counts, summaries and topics are kept per exchange, and per model,
in cache/exchanges.py (docs/decisions/0013).
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import cast

import structlog
from sqlalchemy import Connection, Table, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from liber.cache.blobs import BlobStore
from liber.model.items import Item
from liber.session import chain
from liber.session.store import ContentCacheRecord, Store

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ContentEntry:
    content_hash: str
    blob_path: str | None


def lookup(db: Connection, content_hash: str) -> ContentEntry | None:
    row = db.execute(
        select(ContentCacheRecord.__table__).where(ContentCacheRecord.content_hash == content_hash)
    ).first()
    if row is None:
        return None
    return ContentEntry(row.content_hash, row.blob_path)


def record_blob(db: Connection, content_hash: str, blob_path: str, now: datetime) -> None:
    values = {"blob_path": blob_path, "updated_at": now}
    db.execute(
        sqlite_insert(cast(Table, ContentCacheRecord.__table__))
        .values(content_hash=content_hash, **values)
        .on_conflict_do_update(index_elements=["content_hash"], set_=values)
    )


async def keep_originals(store: Store, blobs: BlobStore, items: list[Item]) -> int:
    """Store the originals of offloaded and summarized items and note where they are. Returns how
    many are stored (already there or written now).

    For the app's background tasks: file writes happen in a worker thread, never on the
    request path. An intact blob is left alone; each item is handled on its own, so one failure
    doesn't lose the others.
    """

    def write_all() -> list[tuple[str, str]]:
        stored = []
        for item in items:
            try:
                data = chain.canonical_block(item.block).encode("utf-8")  # what content_hash covers
                stored.append((item.content_hash, str(blobs.put(item.content_hash, data))))
            except Exception as exc:
                log.warning("original_not_stored", content_hash=item.content_hash, error=type(exc).__name__)
        return stored

    stored = await asyncio.to_thread(write_all)
    now = datetime.now(UTC)
    # A batch per transaction: identify() on the request path needs the same write lock, and a
    # summarized range can be thousands of items. Short transactions keep a request from waiting
    # long for it (or, past the busy timeout, going out without Liber's edits: StoreBusy).
    for start in range(0, len(stored), RECORD_BATCH):
        batch = stored[start : start + RECORD_BATCH]
        await store.run(partial(record_blobs, stored=batch, now=now))
    return len(stored)


RECORD_BATCH = 200  # blobs noted per transaction


def record_blobs(db: Session, stored: list[tuple[str, str]], now: datetime) -> None:
    """Note each (content hash, blob path) in the cache, unless it's already noted."""
    connection = db.connection()
    for content_hash, path in stored:
        entry = lookup(connection, content_hash)
        if entry is None or entry.blob_path != path:
            record_blob(connection, content_hash, path, now)
