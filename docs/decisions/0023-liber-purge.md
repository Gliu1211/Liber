# 0023 — `liber purge`: delete everything, or one session

- Status: Accepted (owner, 2026-12-22)
- Date: 2026-12-05
- Implements: ARCHITECTURE.md §11 ("A `liber purge` command deletes all stored data")

## Context
§11 promises a `liber purge` command, and four ADRs name data it must delete:
- plan versions (0009, 0016);
- summaries and token counts (0013);
- kept code (0017).

The README says it's "planned". It was never built, so today the only way to delete anything is
to remove `~/.liber` by hand, all of it at once.

The owner asked for one session at a time as well (2026-12-05): a user should be able to remove
a single chat without losing the rest.

What Liber stores (§8, §11):
- **Per session**, in the database: `requests` (bodies, when recorded), `sessions`, `branches`,
  `chain_nodes`, `items` (descriptions, not content), `plan_versions` and `plans`.
  `plan_versions` holds summary text and pinned and kept code.
- **Shared, keyed by content:**
  - `exchange_summaries` and `exchange_tokens`, by exchange key. The same exchange in another
    session reuses them (§7).
  - `content_cache` and the blob files in `blobs/`, by content hash. They hold the originals of
    offloaded items and summarized ranges (ADR 0021), and another session with the same content
    uses the same blob for recall.
- **Not on disk:** the running proxy keeps the latest request of up to 8 recent conversations in
  memory (ADR 0007), and the worker queues jobs in memory.

Deleted rows aren't gone from an SQLite file: their bytes stay in free pages and in the
write-ahead log until those are overwritten.

## Options considered
1. **Everything only.** Simple, but a user who wants one chat gone loses all the others.
2. **Everything, or one session** (chosen, owner, 2026-12-05).
3. **A dashboard button too.** It needs the proxy running, but a purge needs it stopped (below).
   Left for later.

## Decision
1. **`liber purge`** deletes all of Liber's data: the database files (`liber.db`, its `-wal`,
   `-shm` and `-journal` files) and the `blobs/` directory. Other files in the data directory are
   left alone. Deleting the files is more thorough than deleting rows.
2. **`liber purge --session ID`** deletes one session. `ID` is the full id or a unique prefix of at
   least 8 characters. It deletes:
   - **all its rows** in `requests`, `sessions`, `branches`, `chain_nodes`, `items`,
     `plan_versions` and `plans`;
   - **the worker's results for its exchanges** (`exchange_summaries`, `exchange_tokens`), even if
     another session has the same exchange. They are caches: that session's worker writes them
     again on its next request. Until then, `liber plan create` there says "not ready" for that
     exchange. A plan already made from them is unaffected, since the text is fixed in the version.
   - **its originals:** the blobs and `content_cache` rows of its items' content hashes, except
     those another session's items still have. A blob can't be rewritten from a cache, so deleting
     a shared one would break that session's recall.
   - These deletes run in one transaction, with SQLite's `secure_delete` on. Then the blob files
     are deleted, each on its own, and the database is vacuumed and its write-ahead log truncated,
     so the deleted text doesn't stay in free pages. The vacuum runs even if a blob file couldn't
     be deleted.
   - **Not included:** requests Liber never tied to a session, because it couldn't read or
     identify them. They can hold conversation text, but nothing says whose. Purge counts them
     before asking, and only `liber purge` (everything) removes them.
   - **A partial purge says so.** Once the rows are committed the session can't be named again,
     so anything left undone is reported, with exit code 1: a blob file another program has open
     (Windows), or a vacuum another connection held back (SQLite reports that rather than
     raising). `liber purge --vacuum` finishes the vacuum later.
3. **Only while Liber is stopped.** If something answers on `LIBER_HOST:LIBER_PORT` (or
   `--port`, for a proxy started with `liber serve --port`), purge refuses and says to stop
   `liber serve` first. A running proxy holds recent conversations in memory and would record a
   chat again on its next request.
   - This is a courtesy check, not a lock. The write transaction (`BEGIN IMMEDIATE`) keeps other
     writers out, and the vacuum reports if another connection held it back.
   - `liber mcp` only reads, one call at a time. A call in progress makes the vacuum wait up to
     5 seconds.
4. **It asks first** (owner, 2026-12-05; this replaced a dry run without `--yes`).
   - Purge says what it will delete (sessions, requests, items, plan versions, cached results and
     blobs, plus shared blobs it keeps) and asks "Delete it? [y/N]". Anything but `y` or `yes`
     deletes nothing; so does Ctrl-D or Ctrl-C.
   - The question comes with how to turn it off: `--yes` skips it for one run, and
     `LIBER_PURGE_CONFIRM=false` stops it being asked at all. Purge then deletes straight after
     saying what.
   - Without a terminal to answer in (a script, a pipe), it deletes nothing unless given `--yes`.
     It doesn't wait for an answer that can't come.
   - Every "nothing deleted" ends with exit code 1, so a script can tell a purge that didn't
     happen from one that did. Before this change, running without `--yes` exited with 0.
   - The purge deletes the session that was shown, by its exact id. The counts are as of the
     question; the purge works them out again inside its write lock and deletes what's there then.
   - Working out what to say only reads: an older database's tables are upgraded only once the
     user has said yes.
5. **Everything is deleted file by file.** Each file is tried even if one fails, and what's left is
   named, with exit code 1.
6. **Not deleted:** anything outside the data directory, such as logs written by whatever runs
   Liber, and Tier 2 history, which is eval data, not conversations. Like any deleted file, the
   bytes may also remain on the disk itself until the filesystem reuses the space. The README says
   so.

## Consequences
- §11's promise is kept, and a user can remove one chat and keep the rest.
- A session's purge can make another session re-summarize an identical exchange. That costs a
  worker call, and is rare outside forks within one session.
- Purge means stopping the proxy for a moment.
- A chat that is still in use is recorded again, as a new session, on its next request through
  Liber.
