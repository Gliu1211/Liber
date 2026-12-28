"""`liber plan create|apply|undo|show`: the user's side of edit plans (§4, §10).

The dashboard (liber/dashboard/) calls these same functions, so a plan made in the browser goes
through exactly the checks a plan made on the command line does.

Each command works on the same database as the running proxy (SQLite allows that; the proxy's
busy timeouts cover the moment a command writes). Each returns the text to print, so tests can
call them directly; liber/cli.py only parses arguments.

Items are named by their ids, as `show` lists them. Summaries are given as "through message N":
the range starts where the live region starts and must end just before a user message that
starts a new exchange (§5); the request path checks the same rules again (plan/apply.py).

A summary's text comes from the background worker's per-exchange summaries (§9,
cache/exchanges.py). If one of the exchanges isn't summarized yet, `create` refuses and says so
(owner decision, Session 5): a plan never gets a placeholder in place of a summary.
"""

import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from liber.cache import exchanges
from liber.config import DEFAULT_PRICING, DEFAULT_SUMMARY_MODEL, ModelPrice
from liber.model.anthropic import parse
from liber.model.cache_lifetime import ONE_HOUR
from liber.model.items import ExchangeSummary, Operation, OperationKind, Plan, Setup
from liber.model.setup import KEPT
from liber.plan import cost, versions
from liber.plan.apply import (
    CODE_HEADING,
    PINNABLE,
    Pinned,
    pinned_text,
    summarize_operation,
)
from liber.plan.versions import PlanError
from liber.session.store import BranchRecord, ChainNode, ItemRecord, RequestRecord, Store, last_use
from liber.worker.summarize import summarizer_id

log = structlog.get_logger(__name__)


def latest_branch_items(db: Session, session_id: str) -> list[ItemRecord]:
    """The items of the session's most recently used branch, in conversation order."""
    branch = db.scalars(
        select(BranchRecord).where(BranchRecord.session_id == session_id).order_by(BranchRecord.last_seen_at.desc())
    ).first()
    if branch is None:
        return []
    rows = db.execute(select(ChainNode.hash, ChainNode.parent_hash).where(ChainNode.session_id == session_id))
    parents = {node_hash: parent_hash for node_hash, parent_hash in rows}
    on_branch = set()
    node = branch.head_hash
    while node in parents:  # walk from the branch's newest message back to its first
        on_branch.add(node)
        node = parents[node]
    items = db.scalars(
        select(ItemRecord)
        .where(ItemRecord.session_id == session_id, ItemRecord.node_hash.in_(on_branch))
        .order_by(ItemRecord.msg_index, ItemRecord.block_index)
    )
    return list(items)


@dataclass(frozen=True)
class SessionView:
    """Everything `show` and the dashboard (§10) know about one session, read in one place."""

    session_id: str
    items: list[ItemRecord]  # the latest branch's, in conversation order
    state: versions.PlanState
    model: str | None  # of the session's latest recorded request
    exchanges: list[Any]  # cache/exchanges.Exchange of ItemRecord: the completed ones, oldest first
    summaries: dict[str, ExchangeSummary]  # the worker's, by exchange key
    exact: dict[str, int]  # the worker's exact token counts, by exchange key
    estimate: cost.Estimate | None  # what applying the pending version costs and saves
    api_said: str | None = None  # the API's message when it rejected `state.rejected`, if bodies are recorded

    @property
    def exact_exchanges(self) -> int:
        return sum(exchange.key in self.exact for exchange in self.exchanges)


async def session_view(
    store: Store,
    session_id: str,
    pricing: dict[str, ModelPrice] | None = None,
    summary_model: str = DEFAULT_SUMMARY_MODEL,
) -> SessionView:
    items = await store.run(lambda db: latest_branch_items(db, session_id))
    if not items:
        raise PlanError(f"no session {session_id}")
    state = await versions.load_state(store, session_id)
    model = await store.run(lambda db: latest_model(db, session_id))
    done = exchanges.completed_exchanges(items)
    keys = [exchange.key for exchange in done]

    def read(db: Session) -> tuple[dict[str, int], dict[str, ExchangeSummary]]:
        exact = exchanges.cached_tokens(db.connection(), keys, model) if model else {}
        return exact, exchanges.cached_summaries(db.connection(), keys, summarizer_id(summary_model))

    exact, summaries = await store.run(read)
    api_said = None
    if (rejected := state.rejected) is not None:
        api_said = await store.run(lambda db: rejection_message(db, session_id, rejected))
    estimate = None
    if state.pending is not None:
        price = cost.price_for(model, pricing if pricing is not None else DEFAULT_PRICING)
        counted = cost.with_exact_counts(items, done, exact)
        kept = await store.run(lambda db: last_use(db.connection(), session_id).cache_seconds)
        estimate = cost.estimate(counted, state.applied.plan, state.pending.plan, price, state.activated_at, kept)
    return SessionView(session_id, items, state, model, done, summaries, exact, estimate, api_said)


async def show(
    store: Store,
    session_id: str | None = None,
    pricing: dict[str, ModelPrice] | None = None,
    summary_model: str = DEFAULT_SUMMARY_MODEL,
) -> str:
    if session_id is None:
        sessions = await store.list_sessions()
        if not sessions:
            return "No sessions yet."
        lines = ["session                           created              applied  pending"]
        for session in reversed(sessions):  # newest first
            state = await versions.load_state(store, session.id)
            pending = "-"
            if state.pending is not None:
                pending = f"{state.pending.number} (requested)" if state.apply_requested else str(state.pending.number)
            lines.append(f"{session.id}  {session.created_at:%Y-%m-%d %H:%M}  {state.applied.number:>7}  {pending}")
        return "\n".join(lines)

    view = await session_view(store, session_id, pricing, summary_model)
    state, keys = view.state, [exchange.key for exchange in view.exchanges]
    lines = [f"Session {session_id}", f"  applied plan version: {state.applied.number}"]
    lines += [f"  {line}" for line in describe_rejection(view)]
    lines.append(
        f"  completed exchanges: {len(keys)}; summarized: {sum(key in view.summaries for key in keys)}; "
        f"exact token counts: {view.exact_exchanges}"
    )
    if state.pending is not None:
        when = "at the next clean turn" if state.apply_requested else "not requested yet (liber plan apply)"
        lines.append(f"  pending plan version: {state.pending.number}, applies {when}")
    for version in (state.applied, state.pending):
        if version is not None and version.number:
            lines.append(f"  version {version.number} (built on {version.parent}):")
            lines += [f"    {line}" for line in describe_version(version, view)]
    if view.estimate is not None:
        lines += describe_estimate(view.estimate, exact_exchanges=view.exact_exchanges)
    lines.append("  msg block role       kind         tokens  id")
    lines += [
        f"  {i.msg_index:>3} {i.block_index:>5} {i.role:10} {i.kind:12} {i.tokens:>6}  {i.id}" for i in view.items
    ]
    return "\n".join(lines)


def describe_rejection(view: SessionView) -> list[str]:
    """That the API rejected a plan version and where the chat is now, for `show` and the dashboard,
    until another version takes effect (docs/decisions/0027). Nothing if it didn't."""
    state = view.state
    if state.rejected is None or state.rejected == state.applied.number:
        return []  # the same version: an undo that stands (trial.go_back)
    rejected, now = version_name(state.rejected), version_name(state.applied.number)
    if state.plan_rejected:
        line = f"The API rejected plan {rejected}, so this chat went back to {now}."
    else:
        line = f"The API rejected the undo to {rejected}, so this chat is still on {now}."
    return [line, f"The API's message: {view.api_said}"] if view.api_said else [line]


def version_name(number: int) -> str:
    return f"version {number}" if number else "version 0 (no plan)"


def rejection_message(db: Session, session_id: str, version: int) -> str | None:
    """What the API said when it rejected the session's plan `version`, on one line; None if Liber
    doesn't record bodies (LIBER_RECORD_BODIES), since the message can quote the conversation."""
    query = (
        select(RequestRecord.response_body)
        .where(
            RequestRecord.session_id == session_id,
            RequestRecord.plan_rejected.is_(True),
            func.coalesce(RequestRecord.plan_version, 0) == version,  # NULL: sent without a plan, after an undo
        )
        .order_by(RequestRecord.id.desc())
    )
    body = db.scalars(query).first()
    try:
        message = json.loads(body)["error"]["message"] if body else None
    except (ValueError, RecursionError, TypeError, KeyError):  # some other form, e.g. a gateway's own error page
        return None
    if not isinstance(message, str):
        return None
    # `show` prints it to a terminal: no line breaks, and no control characters that could act there.
    return "".join(c for c in " ".join(message.split()) if c.isprintable()) or None


def describe_version(version: versions.PlanVersion, view: SessionView) -> list[str]:
    """A plan version's operations, one line each, for `show` and the dashboard; then the system
    messages its summaries left out because of a field Liber doesn't know (docs/decisions/0025)."""
    tokens = {item.id: item.tokens for item in cost.with_exact_counts(view.items, view.exchanges, view.exact)}
    lines = [describe_operation(op, tokens) for op in version.plan.operations]
    summaries = [op for op in version.plan.operations if op.kind is OperationKind.SUMMARIZE]
    if any(op.setup_item_ids is not None for op in summaries):
        covered = {item_id for op in summaries for item_id in op.item_ids}
        unknown = {i.msg_index for i in view.items if i.id in covered and i.setup == Setup.UNKNOWN_FIELD}
        if unknown:
            numbers = ", ".join(str(index) for index in sorted(unknown))
            lines.append(f"not kept, for a field Liber doesn't know: system message(s) {numbers}")
    return lines


def describe_operation(operation: Operation, tokens: dict[str, int]) -> str:
    """One line for one operation. `tokens`: the items' tokens, for the size of the kept setup."""
    note = f' — "{operation.note}"' if operation.note else ""
    pins = f", keeping {len(operation.pinned_item_ids)} as is" if operation.pinned_item_ids else ""
    kept = operation.setup_item_ids or ()
    setup = f", {describe_setup(len(kept), sum(tokens.get(i, 0) for i in kept))}" if kept else ""
    return f"{operation.kind} {len(operation.item_ids)} item(s){pins}{setup}{note}"


def describe_setup(count: int, tokens: int) -> str:
    return f"keeping the client's setup (CLAUDE.md, system messages): {count} item(s), about {tokens:,} tokens"


def exchange_ends(items: list[ItemRecord]) -> set[int]:
    """Messages a summary may end at: each one just before a user message that starts an exchange (§5)."""
    starts = {i.msg_index for i in items if i.role == "user"} - {i.msg_index for i in items if i.kind == "tool_result"}
    return {start - 1 for start in starts if start > 0}


def latest_model(db: Session, session_id: str) -> str | None:
    """The model of the session's most recent recorded request (for its prices)."""
    query = select(RequestRecord.model).where(RequestRecord.session_id == session_id).order_by(RequestRecord.id.desc())
    return db.scalars(query).first()


def describe_estimate(
    estimate: cost.Estimate, exact_exchanges: int = 0, what: str = "the pending version"
) -> list[str]:
    """What applying `what` costs and saves (§6), for `show`, the dashboard and suggested plans."""
    kind = "minor (appends after the frozen blocks)" if estimate.minor else "major (rewrites earlier history)"
    source = (
        f"exact counts for {exact_exchanges} exchange(s), estimates elsewhere" if exact_exchanges else "token estimates"
    )
    cache = "1-hour" if estimate.cache_seconds == ONE_HOUR else "5-minute"
    lines = [
        f"  applying {what}: {kind} (estimates, from {source})",
        f"    tokens per request (thinking not counted): about {estimate.tokens_now:,} now, "
        f"{estimate.tokens_after:,} after",
        f"    reprocessed once: about {estimate.reprocessed_tokens:,} tokens, written to the {cache} prompt cache",
        f"    reasoning dropped: {estimate.dropped_thinking_blocks} thinking blocks "
        f"(about {estimate.dropped_thinking_tokens:,} tokens), left out from then on",
    ]
    if estimate.one_time_cost is None or estimate.saving_per_turn is None:
        lines.append("    estimated cost: no price for this session's model (see LIBER_PRICING)")
    else:
        payback = f"{estimate.payback_turns} turns" if estimate.payback_turns is not None else "never (it adds tokens)"
        lines.append(
            f"    estimated cost: ${estimate.one_time_cost:.4f} once, saves ${estimate.saving_per_turn:.4f} per turn; "
            f"pays back after {payback}"
        )
    return lines


async def create(
    store: Store,
    session_id: str,
    summarize_through: int | None = None,
    offload: tuple[str, ...] = (),
    delete: tuple[str, ...] = (),
    note: str | None = None,
    summary_model: str = DEFAULT_SUMMARY_MODEL,
    carry_forward_reasoning: bool = False,
    pin: tuple[str, ...] = (),
    recall_hints: bool = False,
) -> str:
    """Make a new pending plan version: the newest version plus these edits.

    `pin`: items inside the summarized range to keep as they were (docs/decisions/0016).
    `recall_hints`: the new operations' texts name liber_recall (LIBER_RECALL_HINTS,
    docs/decisions/0021); operations from earlier versions keep theirs.

    One transaction (BEGIN IMMEDIATE): two commands run at once can't both build on the same
    version and number their summaries alike.
    """
    now = datetime.now(UTC)
    pin = tuple(dict.fromkeys(pin))  # the same item twice is kept once
    # Pinned text is read before the write transaction: parsing recorded bodies can take a while,
    # and the proxy must not wait on the write lock meanwhile (hard rule 1).
    blocks = await store.run(lambda db: blocks_to_pin(db, session_id, pin)) if pin else {}
    writer = SummaryWriter(summarizer_id(summary_model), carry_forward_reasoning, pin, blocks, recall_hints)
    version = await store.run(
        lambda db: create_now(db, session_id, summarize_through, offload, delete, note, now, writer), immediate=True
    )
    kept_anyway = [item_id for item_id in pin if item_id in cost.kept_setup_ids(version.plan)]
    ignored = (
        f" Not pinned, because the client's setup is kept as it is anyway: {', '.join(kept_anyway)}."
        if kept_anyway
        else ""
    )
    return (
        f"Created plan version {version.number} (pending).{ignored} To use it: liber plan apply --session {session_id}"
    )


async def create_suggested(
    store: Store,
    session_id: str,
    through: int,
    at_next_turn: bool,
    summary_model: str = DEFAULT_SUMMARY_MODEL,
    carry_forward_reasoning: bool = False,
    recall_hints: bool = False,
) -> versions.PlanVersion:
    """Accept a suggested plan (docs/decisions/0020): one transaction, so nothing can slip in between.

    A suggestion is only made with no version pending. If the user made one since (an open page,
    the worker's auto-apply racing an Apply), building on it would put their version live along
    with this one, without their Apply. So it's refused, inside the same write lock that creates
    the version and, with `at_next_turn`, asks for this version, and no other, to be applied. The
    same goes for a plan the API rejected since: a suggestion must not make it again (ADR 0027).
    """
    now = datetime.now(UTC)
    writer = SummaryWriter(summarizer_id(summary_model), carry_forward_reasoning, recall_hints=recall_hints)

    def write(db: Session) -> versions.PlanVersion:
        state = versions.read_state(db.connection(), session_id)
        if state.pending is not None:
            raise PlanError(f"plan version {state.pending.number} is pending now: apply or undo it first")
        if state.plan_rejected:
            raise PlanError(no_suggestion_after(state))
        operations = checked_operations(db, session_id, through, (), (), None, writer)
        version = versions.create_version(db.connection(), session_id, operations, now)
        if at_next_turn:
            versions.request_apply(db.connection(), session_id, now)
        return version

    return await store.run(write, immediate=True)


def no_suggestion_after(state: versions.PlanState) -> str:
    """Why Liber suggests no plan after one was rejected (`state.plan_rejected`)."""
    return (
        f"the API rejected plan version {state.rejected}, so Liber suggests nothing until another version takes "
        "effect; you can still make one yourself"
    )


def create_now(
    db: Session,
    session_id: str,
    summarize_through: int | None,
    offload: tuple[str, ...],
    delete: tuple[str, ...],
    note: str | None,
    now: datetime,
    writer: "SummaryWriter",
) -> versions.PlanVersion:
    operations = checked_operations(db, session_id, summarize_through, offload, delete, note, writer)
    return versions.create_version(db.connection(), session_id, operations, now)


def checked_operations(
    db: Session,
    session_id: str,
    summarize_through: int | None,
    offload: tuple[str, ...],
    delete: tuple[str, ...],
    note: str | None,
    writer: "SummaryWriter",
) -> tuple[Operation, ...]:
    """The new version's operations, after every check `create` makes (PlanError if one fails).

    Only reads: `create` runs it in its write transaction, and a suggested plan (plan/suggest.py)
    as a dry run in an ordinary read, so the two can never disagree about what's allowed.
    """
    items = latest_branch_items(db, session_id)
    if not items:
        raise PlanError(f"no session {session_id}")
    by_id = {item.id: item for item in items}
    unknown = [item_id for item_id in offload + delete + writer.pin if item_id not in by_id]
    if unknown:
        raise PlanError(f"no such item in the session's latest branch: {', '.join(unknown)}")
    thinking = [item_id for item_id in offload + delete if by_id[item_id].kind == "thinking"]
    if thinking:  # §5, hard rule 6: the request path would refuse the version, so refuse it now
        raise PlanError(f"thinking blocks are never offloaded or deleted: {', '.join(thinking)}")
    if writer.pin and summarize_through is None:
        raise PlanError("--pin keeps items through a summary: give --summarize-through too")
    both = sorted(set(writer.pin) & set(offload + delete))
    if both:
        raise PlanError(f"an item can't be both kept and offloaded or deleted: {', '.join(both)}")

    connection = db.connection()
    state = versions.read_state(connection, session_id)
    operations: list[Operation] = []
    if summarize_through is not None:
        operations.append(summary_through(db, state, items, summarize_through, writer, offload, delete))
    if offload:
        operations.append(
            Operation(kind=OperationKind.OFFLOAD, item_ids=offload, note=note, recall_hints=writer.recall_hints)
        )
    if delete:
        operations.append(Operation(kind=OperationKind.DELETE, item_ids=delete))
    if not operations:
        raise PlanError("nothing to do: give --summarize-through, --offload or --delete")
    refuse_unless_smaller(db, session_id, items, state, tuple(operations))
    return tuple(operations)


def refuse_unless_smaller(
    db: Session, session_id: str, items: list[ItemRecord], state: versions.PlanState, operations: tuple[Operation, ...]
) -> None:
    """Refuse a version whose requests wouldn't be smaller than what is sent now (owner, 2026-11-06).

    Every compaction costs something once: the prompt cache restarts from the edit and older
    reasoning is dropped (ADR 0012). One that doesn't shrink the request pays that and gains
    nothing, e.g. a summary longer than the short exchanges it replaces, or a pointer note bigger
    than the item it offloads. Uses the same estimate `liber plan show` prints, so the numbers
    in the refusal match what show would say. Thinking isn't counted on either side (plan/cost.py):
    leaving it out isn't a saving the API was shown to give.
    """
    base = state.pending or state.applied  # a new version builds on the newest one
    candidate = Plan(operations=base.plan.operations + operations)
    model = latest_model(db, session_id)
    done = exchanges.completed_exchanges(items)
    exact = exchanges.cached_tokens(db.connection(), [e.key for e in done], model) if model else {}
    counted = cost.with_exact_counts(items, done, exact)
    # Compared with the applied version: that is what requests send today (a pending one isn't sent).
    estimate = cost.estimate(counted, state.applied.plan, candidate, None, state.activated_at)
    candidate_text = "".join(op.summary or "" for op in operations)
    if estimate.tokens_after >= estimate.tokens_now:
        raise PlanError(
            f"this plan wouldn't make the conversation smaller (about {estimate.tokens_now:,} tokens per "
            f"request now, {estimate.tokens_after:,} after, thinking not counted), so it isn't worth the "
            "cache restart. "
            + ("Kept code is part of the summary and counted too. " if CODE_HEADING in candidate_text else "")
            + (
                "The client's setup (CLAUDE.md, system messages) is kept and counted too. "
                if any(op.setup_item_ids for op in operations)
                else ""
            )
            + "Summarize a longer range, or offload or delete larger items."
        )


def live_start(state: versions.PlanState, items: list[ItemRecord]) -> int:
    """Where a new summary would start: after the last message the newest version summarizes."""
    base = state.pending or state.applied
    by_id = {item.id: item for item in items}
    summaries = [op for op in base.plan.operations if op.kind is OperationKind.SUMMARIZE]
    covered = [by_id[item_id].msg_index for op in summaries for item_id in op.item_ids if item_id in by_id]
    return max(covered, default=-1) + 1


@dataclass(frozen=True)
class SummaryWriter:
    """How a new plan version's texts are written: which of the worker's summaries it uses, and more."""

    summarizer: str  # summarizer_id(summary model)
    carry_forward_reasoning: bool  # include the notes (and wait for them)
    pin: tuple[str, ...] = ()  # items to keep through the summary
    pin_blocks: dict[str, dict[str, Any]] = field(default_factory=dict)  # their blocks (and their tool calls')
    recall_hints: bool = False  # name liber_recall in pointer notes and frozen blocks (docs/decisions/0021)


def summary_through(
    db: Session,
    state: versions.PlanState,
    items: list[ItemRecord],
    last: int,
    writer: SummaryWriter,
    offload: tuple[str, ...] = (),
    delete: tuple[str, ...] = (),
) -> Operation:
    """The summary of the live region through message `last`. `offload`, `delete`: the same command's
    other edits, since setup the user takes out isn't kept (docs/decisions/0025)."""
    first = live_start(state, items)
    base = state.pending or state.applied
    summaries = [op for op in base.plan.operations if op.kind is OperationKind.SUMMARIZE]
    if last < first:
        raise PlanError(f"messages up to {first - 1} are already summarized")
    if last not in exchange_ends(items):
        raise PlanError(f"a summary must end just before a user message that starts an exchange; {last + 1} isn't one")
    in_range = [e for e in exchanges.completed_exchanges(items) if first <= e.first and e.last <= last]
    if not in_range:
        raise PlanError(f"messages {first}-{last} hold no completed exchange to summarize")
    written = exchanges.cached_summaries(db.connection(), [e.key for e in in_range], writer.summarizer)
    missing = [
        e for e in in_range if e.key not in written or (writer.carry_forward_reasoning and written[e.key].notes is None)
    ]
    if missing:
        ranges = ", ".join(f"{e.first}-{e.last}" for e in missing)
        raise PlanError(
            f"not ready: the summaries of messages {ranges} aren't written yet. The background worker writes "
            "them while `liber serve` runs with LIBER_WORKER_API_KEY set, usually within a minute of the "
            "session's last request. If this persists, the proxy's log says why (look for worker_off or "
            "worker_gave_up); a summary the worker gave up on is tried again after the proxy restarts. "
            "Meanwhile you can summarize through an earlier message, or offload or delete items instead."
        )
    chosen = [exchanges.resolved(written[e.key], e) for e in in_range]  # kept code tied to this occurrence
    if not writer.carry_forward_reasoning:
        chosen = [replace(summary, notes=None) for summary in chosen]  # notes only with the setting on
    setup = setup_to_keep(items, base.plan, first, last, offload, delete)
    already_kept = set(setup) | cost.kept_setup_ids(base.plan)
    pins = tuple(item_id for item_id in writer.pin if item_id not in already_kept)  # `create` says so
    pinned = pinned_items(items, first, last, pins, writer.pin_blocks)
    return summarize_operation(
        items,
        first,
        last,
        len(summaries) + 1,
        summaries=chosen,
        pinned=pinned,
        recall_hints=writer.recall_hints,
        setup_item_ids=setup,
    )


def setup_to_keep(
    items: list[ItemRecord], base: Plan, first: int, last: int, offload: tuple[str, ...], delete: tuple[str, ...]
) -> tuple[str, ...]:
    """The client's setup that a new summary of messages first..last keeps (docs/decisions/0025).

    Besides its own range, it restores the setup lost by earlier summaries made before that ADR (even
    an item the user had pinned there: a pin is labelled a record, not instructions). Left out: what
    is kept already, and what the user deletes or offloads, in an earlier version or this command.
    """
    summaries = [op for op in base.operations if op.kind is OperationKind.SUMMARIZE]
    lost = {item_id for op in summaries if op.setup_item_ids is None for item_id in op.item_ids}
    covered = [item for item in items if first <= item.msg_index <= last or item.id in lost]
    if any(item.setup is None for item in covered):
        raise PlanError(
            "not ready: this chat was recorded by an older version of Liber, which didn't note what the "
            "client's setup is (CLAUDE.md, system messages), so a summary could lose it. Send a message in "
            "the chat, then try again."
        )
    # Only the items named, not what a deletion takes along: deleting one system message empties it,
    # which drops its whole exchange while it's live, but must not cost the user their CLAUDE.md here.
    edits = [op for op in base.operations if op.kind in (OperationKind.OFFLOAD, OperationKind.DELETE)]
    left_out = {item_id for op in edits for item_id in op.item_ids} | {*offload, *delete} | cost.kept_setup_ids(base)
    return tuple(item.id for item in covered if item.setup in KEPT and item.id not in left_out)


def pinned_items(
    items: list[ItemRecord], first: int, last: int, ids: tuple[str, ...], blocks: dict[str, dict[str, Any]]
) -> list[Pinned]:
    """The items to keep through the summary, with their text as it was (docs/decisions/0016).

    `blocks`: the items' blocks, read from recorded requests beforehand (`blocks_to_pin`).
    """
    if not ids:
        return []
    by_id = {item.id: item for item in items}
    for item_id in ids:
        item = by_id[item_id]
        if not first <= item.msg_index <= last:
            raise PlanError(f"{item_id} is in message {item.msg_index}, outside the summary (messages {first}-{last})")
        if item.kind not in PINNABLE:
            raise PlanError(f"a {item.kind} item can't be kept as text (only text, tool calls and tool results)")
    missing = [item_id for item_id in ids if item_id not in blocks]
    if missing:
        raise PlanError(
            f"can't keep {', '.join(missing)}: Liber finds an item's text only in the session's last "
            f"{RECORDED_REQUESTS_SEARCHED} recorded requests, and none holds it (is LIBER_RECORD_BODIES off?)"
        )
    pinned = []
    for item_id in sorted(ids, key=lambda i: (by_id[i].msg_index, by_id[i].block_index)):  # conversation order
        item = by_id[item_id]
        call = blocks.get(item.depends_on or "")
        name = call.get("name") if call is not None else None
        label, text = pinned_text(
            item.kind, item.role, blocks[item_id], item.msg_index, name if isinstance(name, str) else None
        )
        pinned.append(Pinned(item_id, label, text))
    return pinned


RECORDED_REQUESTS_SEARCHED = 50  # the session's newest requests; the newest normally holds everything


def blocks_to_pin(db: Session, session_id: str, ids: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    """The blocks of the items to pin, and of their tool calls (a tool result's label names its tool).

    The text of a conversation is kept only in the recorded request bodies (LIBER_RECORD_BODIES, on
    by default), so that's where it's read from. An item id covers the block's content and everything
    before it, so a block found under that id in any recorded request is the right one.
    """
    items = {item.id: item for item in latest_branch_items(db, session_id)}
    calls = {items[i].depends_on for i in ids if i in items and items[i].depends_on}
    return recorded_blocks(db, session_id, set(ids) | {c for c in calls if c is not None})


def recorded_blocks(db: Session, session_id: str, wanted: set[str]) -> dict[str, dict[str, Any]]:
    """item id -> the client's block, from the session's recorded request bodies, newest first.

    One body in memory at a time: the ids are listed first, then each body is loaded on its own.
    """
    query = (
        select(RequestRecord.id)
        .where(RequestRecord.session_id == session_id, RequestRecord.request_body.is_not(None))
        .order_by(RequestRecord.id.desc())
        .limit(RECORDED_REQUESTS_SEARCHED)
    )
    found: dict[str, dict[str, Any]] = {}
    for request_id in list(db.scalars(query)):
        body = db.scalar(select(RequestRecord.request_body).where(RequestRecord.id == request_id))
        if body is None:
            continue
        try:
            parsed = parse(json.loads(body))
        except Exception as exc:  # a body Liber couldn't parse is no source of blocks
            log.debug("pin_body_unreadable", request_id=request_id, error=type(exc).__name__)
            continue
        found.update({item.id: item.block for item in parsed.items if item.id in wanted and item.id not in found})
        if len(found) == len(wanted):
            break
    return found


async def apply(store: Store, session_id: str) -> str:
    version = await versions.apply(store, session_id)
    return f"Plan version {version.number} will be applied at the session's next request that starts a new turn."


async def undo(store: Store, session_id: str) -> str:
    version = await versions.undo(store, session_id)
    return f"Going back to plan version {version.number} at the session's next request that starts a new turn."
