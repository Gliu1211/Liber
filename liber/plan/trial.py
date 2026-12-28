"""A plan version on trial: the API accepts it, or Liber goes back (ARCHITECTURE.md §4 "Edit plans",
docs/decisions/0027).

Liber checks every request it edits before sending it (§5), but the API has the last word, and it
can answer an edited request with a 400. The version would stay in effect, and every later message
would be rejected the same way. So a version is on trial from when it takes effect
(versions.promote) until the API accepts it, and meanwhile Liber keeps the last state that the API
did accept:

    accepted  -> the API answers a request that used the version with a 2xx (`accept`), or a request
                 holds a reply written since it took effect (`end_if_replied`: the safety net for a
                 2xx that couldn't be written down)
    rejected  -> the API answers a request that used it with a 400 (`go_back`). The model has written
                 nothing with this version, so putting the kept state back loses nothing: the chat
                 goes on as if the version had never been there

The proxy does this before it passes the answer on (app.settle_trial), since a client can try again
within a few hundredths of a second. Any other status says nothing about the version.

Requests can overlap: two may use the version at once, and another version may take effect before
either is answered. So each request carries its own `Trial`, and an answer is always weighed against
what is in effect when it comes in.
"""

from collections.abc import Set
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import structlog
from sqlalchemy import Connection

from liber.plan.versions import PlanState, state_row, update_state, write_on_request_path
from liber.session.store import Store

log = structlog.get_logger(__name__)

# The `plans` columns of a trial, once it's over.
OVER = {"trial_started": None, "kept_version": None, "kept_activated_at": None, "kept_activated_hash": None}


@dataclass(frozen=True)
class Trial:
    """A request was sent the way a version on trial has it, so its answer decides about that version.

    `activated_at` and `activated_hash`: since which message it is in effect (versions.PlanState).
    Carried along because the version may have to come back after it was replaced.
    """

    session_id: str
    version: int
    activated_at: int | None
    activated_hash: str | None


# --- Inside a transaction -----------------------------------------------------------------------


def accept(db: Connection, trial: Trial, now: datetime) -> None:
    """The API accepted a request that used the version: it stays, or comes back."""
    row = state_row(db, trial.session_id)
    if row is None:
        return
    if row.applied_version == trial.version:
        update_state(db, trial.session_id, now, **OVER)
    elif row.rejected_version == trial.version:
        # The API rejected it for another request sent at the same time, so Liber went back. But a
        # reply written with it exists now, and what follows that reply has to be sent the same way.
        update_state(
            db,
            trial.session_id,
            now,
            applied_version=trial.version,
            activated_at=trial.activated_at,
            activated_hash=trial.activated_hash,
            rejected_version=None,
            **OVER,
        )
    elif row.trial_started is not None:
        # Another version took effect before this answer came. If the API rejects that one, this is
        # the state to go back to.
        update_state(
            db,
            trial.session_id,
            now,
            kept_version=trial.version,
            kept_activated_at=trial.activated_at,
            kept_activated_hash=trial.activated_hash,
        )


def go_back(db: Connection, trial: Trial, now: datetime) -> int | None:
    """The API rejected a request that used the version: put the kept state back.

    Returns the version in effect now, or None if the rejected one stays, because the API accepted it
    for another request meanwhile and a reply written with it may be in the chat.
    """
    row = state_row(db, trial.session_id)
    if row is None:
        return None
    in_effect: int = row.applied_version
    if in_effect != trial.version:
        return in_effect  # another request was rejected first, or another version took effect
    if row.trial_started is None:
        return None
    kept: int = row.kept_version
    update_state(
        db,
        trial.session_id,
        now,
        applied_version=kept,
        activated_at=row.kept_activated_at,
        activated_hash=row.kept_activated_hash,
        # A version made meanwhile was built on the rejected one, so it goes too.
        pending_version=None,
        apply_requested=False,
        rejected_version=trial.version,
        **OVER,
    )
    return kept


def end_if_replied(
    db: Connection, session_id: str, state: PlanState, item_ids: Set[str], asked_at: datetime, now: datetime
) -> PlanState:
    """End the trial if this request holds a reply written since the version took effect.

    Called while a request is identified (session/chain.py), if it goes on where the previous one on
    its branch ended, with the reply to that one. `asked_at` is when that previous one was sent:
    before the version took effect, its reply says nothing about the version. Neither does a reply in
    messages the version doesn't fit (`item_ids`), since Liber sent those without it.

    Never raises: a problem here must not stop the request from being identified.
    """
    try:
        # Both times come from the database, so they compare as they are.
        if state.trial_started is None or asked_at < state.trial_started:
            return state
        named = {item_id for operation in state.applied.plan.operations for item_id in operation.item_ids}
        if not named <= item_ids:
            return state
        update_state(db, session_id, now, **OVER)
        return replace(state, trial_started=None)
    except Exception as exc:
        log.warning("trial_check_failed", session_id=session_id, error=type(exc).__name__)
        return state


# --- One Store transaction each, on the request path ----------------------------------------------


async def note_accepted(store: Store, trial: Trial) -> None:
    now = datetime.now(UTC)
    await write_on_request_path(store, lambda db: accept(db.connection(), trial, now))


async def note_accepted_late(store: Store, trial: Trial) -> None:
    """Once more, in the background: with as long a wait for the write lock as the request's record gets."""
    now = datetime.now(UTC)
    await store.run(lambda db: accept(db.connection(), trial, now), immediate=True)


async def note_rejected(store: Store, trial: Trial) -> int | None:
    now = datetime.now(UTC)
    return await write_on_request_path(store, lambda db: go_back(db.connection(), trial, now))
