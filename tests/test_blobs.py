"""Offloaded originals: the blob store and the content cache (ARCHITECTURE.md §4 offload, §7, §8)."""

import hashlib
import json
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from liber.cache import content
from liber.cache.blobs import BlobStore
from liber.model.anthropic import parse
from liber.model.items import Kind, Operation, OperationKind
from liber.plan import versions
from liber.session import chain
from liber.session.store import Store
from tests.helpers import FIXTURES, needs_unix_permissions, recorded


def test_blobs_are_stored_by_hash_once(tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "blobs")
    data = b'{"text":"a long build log","type":"text"}'
    digest = hashlib.sha256(data).hexdigest()

    path = blobs.put(digest, data)
    again = blobs.put(digest, data)

    assert path == again == tmp_path / "blobs" / digest[:2] / digest
    assert blobs.get(digest) == data
    assert [p.name for p in path.parent.iterdir()] == [digest]  # no temporary files left behind


@needs_unix_permissions
def test_blobs_are_readable_only_by_the_owner(tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "blobs")
    data = b"the original"
    digest = hashlib.sha256(data).hexdigest()

    path = blobs.put(digest, data)
    path.write_bytes(b"bit rot")
    blobs.put(digest, data)  # rewrites the damaged blob
    blobs.put(digest, data)  # finds it intact

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(blobs.root.stat().st_mode) == 0o700  # the store's root too


def test_a_blob_must_match_its_hash_and_names_cannot_escape_the_store(tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "blobs")

    with pytest.raises(ValueError, match="match"):
        blobs.put("0" * 64, b"not that")
    with pytest.raises(ValueError, match="SHA-256"):
        blobs.path_for("../../etc/passwd")
    assert blobs.get("f" * 64) is None


async def test_offloading_keeps_the_original_where_the_content_cache_says(
    app: FastAPI, client: httpx.AsyncClient, tmp_path: Path
) -> None:
    request = json.loads((FIXTURES / "requests" / "long_session_101.json").read_text(encoding="utf-8"))
    headers = {"content-type": "application/json"}
    await client.post("/v1/messages", content=json.dumps(request).encode(), headers=headers)
    [first] = await recorded(app)
    assert first.session_id is not None
    tool_result = next(i for i in parse(request).items if i.kind is Kind.TOOL_RESULT)
    store: Store = app.state.store
    await versions.create(store, first.session_id, (Operation(kind=OperationKind.OFFLOAD, item_ids=(tool_result.id,)),))
    await versions.apply(store, first.session_id)

    await client.post("/v1/messages", content=json.dumps(request).encode(), headers=headers)
    await recorded(app)  # waits for the background writes
    entry = await store.run(lambda db: content.lookup(db.connection(), tool_result.content_hash))

    assert entry is not None and entry.blob_path is not None
    stored = app.state.blobs.get(tool_result.content_hash)
    assert entry.blob_path == str(app.state.blobs.path_for(tool_result.content_hash))
    assert stored == chain.canonical_block(tool_result.block).encode("utf-8")
    assert hashlib.sha256(stored).hexdigest() == tool_result.content_hash


async def test_originals_are_noted_a_batch_per_transaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Short transactions: the request path's identify() needs the same write lock.
    monkeypatch.setattr(content, "RECORD_BATCH", 3)
    request = json.loads((FIXTURES / "requests" / "long_session_101.json").read_text(encoding="utf-8"))
    items = [i for i in parse(request).items if i.kind is not Kind.THINKING][:10]
    unique = {i.content_hash for i in items}
    store = Store(tmp_path / "liber.db")
    await store.create_tables()
    transactions = 0
    run = store.run

    async def counted(work: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal transactions
        transactions += 1
        return await run(work, *args, **kwargs)

    monkeypatch.setattr(store, "run", counted)
    try:
        stored = await content.keep_originals(store, BlobStore(tmp_path / "blobs"), items)
        entries = [await run(lambda db, h=h: content.lookup(db.connection(), h)) for h in unique]
    finally:
        await store.close()

    assert stored == len(items)
    assert transactions == 4  # 10 items, 3 per transaction
    assert all(entry is not None and entry.blob_path for entry in entries)


def test_find_lists_the_hashes_that_start_with_a_prefix(tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "blobs")
    digests = []
    for n in range(40):  # enough that some share their first two digits (one directory)
        data = f"blob {n}".encode()
        digests.append(hashlib.sha256(data).hexdigest())
        blobs.put(digests[-1], data)
    shared = next(d[:2] for d in digests if sum(other.startswith(d[:2]) for other in digests) > 1)
    some = digests[0]
    (blobs.root / some[:2] / f".tmp-{some}").write_bytes(b"a write in progress")

    assert blobs.find(some) == [some]
    assert blobs.find(some[:12]) == [some]
    assert blobs.find(shared) == sorted(d for d in digests if d.startswith(shared))
    unused = next(f"{n:02x}" for n in range(256) if not any(d.startswith(f"{n:02x}") for d in digests))
    assert blobs.find(unused) == []  # no such directory


@pytest.mark.parametrize("prefix", ["", "a", "../etc", "ABCDEF", "xyz123", "a" * 65, "ab/cd", "ab\ncd"])
def test_find_takes_only_a_hex_prefix(tmp_path: Path, prefix: str) -> None:
    # Recall checks the handle first; this is the second guard: no path out of the store.
    with pytest.raises(ValueError, match="hex prefix"):
        BlobStore(tmp_path / "blobs").find(prefix)


def test_a_damaged_blob_reads_as_missing_and_is_rewritten(tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "blobs")
    data = b"the original"
    digest = hashlib.sha256(data).hexdigest()
    path = blobs.put(digest, data)
    path.write_bytes(b"bit rot")

    assert blobs.get(digest) is None
    assert blobs.put(digest, data) == path and blobs.get(digest) == data
