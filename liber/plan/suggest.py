"""Suggested plans: Liber proposes a summary, the user accepts it (ARCHITECTURE.md §6, docs/decisions/0020).

§6 says a chat past the threshold should get a proposed plan. A proposal here is a summary of the
oldest part of the live region, chosen by fixed rules (no model call, nothing stored):

    1. keep the newest turns as they are: the turn in progress and the newest completed
       exchanges, until they hold `keep_tokens` (whole exchanges, thinking not counted);
    2. summarize from where the live region starts through the exchange before them, but only as
       far as the worker has written summaries (the newest may still be waiting);
    3. build it as `create` would (`commands.checked_operations`, a dry run: every check, nothing
       written), and estimate it as `liber plan show` does;
    4. propose it only if it saves enough: `min_saving_tokens` per request, and `min_saving_share`
       of the latest request's size as the API counted it. A small saving isn't worth a cache
       restart and the reasoning it drops.

It's worked out again whenever it's asked for, so it can't go stale. While a version is pending
there is none: that version is what happens next. There is none after the API rejected a plan either,
until another version takes effect (ADR 0027): it would be the same plan again, on every turn with
auto-apply.

Accepting it (`accept`) is the ordinary `create`, plus `apply` for "at the next turn". Left
pending, the idle break point applies it after a break, when the prompt cache has expired and
applying costs nothing extra. With `LIBER_THRESHOLD_AUTO_APPLY`, the worker accepts it itself for
a chat past its threshold (worker/run.py).
"""

from dataclasses import dataclass, field
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from liber.cache import exchanges
from liber.config import DEFAULT_PRICING, DEFAULT_SUMMARY_MODEL, ModelPrice, Settings
from liber.model.items import Plan
from liber.plan import commands, cost, policy, versions
from liber.plan.policy import PlanPolicy
from liber.plan.versions import PlanError
from liber.session.store import RequestRecord, Store, input_tokens, last_use
from liber.worker.summarize import summarizer_id


@dataclass(frozen=True)
class SuggestPolicy:
    """When and what to suggest (from Settings in the app; these defaults elsewhere)."""

    keep_tokens: int = 20_000
    min_saving_tokens: int = 10_000
    min_saving_share: float = 0.10
    summary_model: str = DEFAULT_SUMMARY_MODEL
    carry_forward_reasoning: bool = False
    recall_hints: bool = False  # LIBER_RECALL_HINTS (docs/decisions/0021)
    plan_policy: PlanPolicy = policy.DEFAULT_POLICY  # for the per-model thresholds
    pricing: dict[str, ModelPrice] = field(default_factory=lambda: dict(DEFAULT_PRICING))  # the preview's cost


def suggest_policy(settings: Settings, plan_policy: PlanPolicy) -> SuggestPolicy:
    return SuggestPolicy(
        keep_tokens=settings.suggest_keep_tokens,
        min_saving_tokens=settings.suggest_min_saving_tokens,
        min_saving_share=settings.suggest_min_saving_share,
        summary_model=settings.summary_model,
        carry_forward_reasoning=settings.carry_forward_reasoning,
        recall_hints=settings.recall_hints,
        plan_policy=plan_policy,
        pricing=dict(settings.pricing),
    )


@dataclass(frozen=True)
class Suggestion:
    session_id: str
    first: int  # the first message it summarizes
    last: int  # the last one: `liber plan create --summarize-through LAST`
    exchanges: int
    kept_tokens: int  # estimated tokens of the newer messages left as they are (thinking not counted)
    estimate: cost.Estimate
    exact_exchanges: int  # exchanges whose tokens the worker counted exactly (for the estimate's wording)
    latest_tokens: (
        int | None
    )  # the latest request's input, as the API counted it (None: none sent with the applied version)
    threshold: float | None  # the model's threshold share; None when its window isn't known
    window: int | None
    setup_items: int  # the client's setup it keeps (docs/decisions/0025), and its tokens
    setup_tokens: int
    left_pending: str  # the break after which it's applied by itself, in words (policy.describe_idle_wait)

    @property
    def saving(self) -> int:
        return self.estimate.tokens_now - self.estimate.tokens_after

    @property
    def over_threshold(self) -> bool:
        if self.threshold is None or self.window is None or self.latest_tokens is None:
            return False
        return self.latest_tokens >= self.threshold * self.window


@dataclass(frozen=True)
class NoSuggestion:
    reason: str  # why there's none now, for the dashboard and the CLI


async def suggest(store: Store, session_id: str, rules: SuggestPolicy) -> Suggestion | NoSuggestion:
    """The suggested plan for the session now, or why there is none. Reads only."""
    return await store.run(lambda db: suggest_now(db, session_id, rules))


def suggest_now(db: Session, session_id: str, rules: SuggestPolicy) -> Suggestion | NoSuggestion:
    state = versions.read_state(db.connection(), session_id)
    if state.pending is not None:
        return NoSuggestion(f"plan version {state.pending.number} is pending: apply or undo it first")
    if state.plan_rejected:
        return NoSuggestion(commands.no_suggestion_after(state))
    items = commands.latest_branch_items(db, session_id)
    if not items:
        return NoSuggestion(f"no session {session_id}")
    model = commands.latest_model(db, session_id)
    # Exchanges of ItemRecord rows (typed loosely, as commands.SessionView does).
    done: list[Any] = exchanges.completed_exchanges(cast(list[Any], items))
    keys = [exchange.key for exchange in done]
    exact = exchanges.cached_tokens(db.connection(), keys, model) if model else {}
    written = exchanges.cached_summaries(db.connection(), keys, summarizer_id(rules.summary_model))
    ready = {key for key, summary in written.items() if summary.notes is not None or not rules.carry_forward_reasoning}
    counted = cost.with_exact_counts(items, done, exact)
    tokens = {item.id: item.tokens for item in counted if item.kind != "thinking"}  # thinking isn't counted (§6)

    first = commands.live_start(state, items)
    live = [exchange for exchange in done if exchange.first >= first]
    if not live:
        return NoSuggestion("no completed exchange left to summarize")
    # The turn in progress (after the newest completed exchange) is never summarized: always kept.
    in_progress = sum(tokens.get(item.id, 0) for item in items if item.msg_index > done[-1].last)
    chosen = end_to_suggest(live, tokens, in_progress, rules.keep_tokens, ready, commands.exchange_ends(items))
    if isinstance(chosen, NoSuggestion):
        return chosen
    last, count = chosen

    writer = commands.SummaryWriter(
        summarizer_id(rules.summary_model), rules.carry_forward_reasoning, recall_hints=rules.recall_hints
    )
    try:
        operations = commands.checked_operations(db, session_id, last, (), (), None, writer)
    except PlanError as exc:
        return NoSuggestion(f"summarizing through message {last} isn't possible: {exc}")
    candidate = Plan(operations=state.applied.plan.operations + operations)
    price = cost.price_for(model, rules.pricing)
    kept = last_use(db.connection(), session_id).cache_seconds
    estimate = cost.estimate(counted, state.applied.plan, candidate, price, state.activated_at, kept)
    saving = estimate.tokens_now - estimate.tokens_after

    latest = latest_usage(db, session_id)
    # Only a request sent with the applied version measures the chat as it is now. Right after a
    # version takes effect, the newest recorded usage is still from before it (the worker's job
    # starts before the reply's usage is recorded): trusting it would suggest a second compaction.
    measured = (
        input_tokens(latest) if latest is not None and (latest.plan_version or 0) == state.applied.number else None
    )
    size = measured if measured is not None else estimate.tokens_now
    if saving < rules.min_saving_tokens or saving < rules.min_saving_share * size:
        return NoSuggestion(
            f"summarizing messages {first}-{last} would save only about {saving:,} tokens per request; a "
            f"suggestion needs at least {rules.min_saving_tokens:,} and {rules.min_saving_share:.0%} of the "
            f"latest request ({size:,} tokens)"
        )
    window = policy.context_window(model)
    setup = [item_id for operation in operations for item_id in operation.setup_item_ids or ()]
    return Suggestion(
        session_id=session_id,
        first=first,
        last=last,
        exchanges=count,
        kept_tokens=sum(tokens.get(item.id, 0) for item in items if item.msg_index > last),
        estimate=estimate,
        exact_exchanges=sum(exchange.key in exact for exchange in done),
        latest_tokens=measured,
        threshold=policy.threshold_for(rules.plan_policy, model) if window is not None else None,
        window=window,
        setup_items=len(setup),
        setup_tokens=sum(tokens.get(item_id, 0) for item_id in setup),
        left_pending=policy.describe_idle_wait(rules.plan_policy, kept),
    )


def end_to_suggest(
    live: list[Any],  # cache/exchanges.Exchange of ItemRecord
    tokens: dict[str, int],
    in_progress: int,
    keep_tokens: int,
    ready: set[str],
    allowed: set[int],
) -> tuple[int, int] | NoSuggestion:
    """(the last message to summarize, how many exchanges), or why there's nothing to summarize.

    `live`: the completed exchanges not summarized yet, oldest first. `tokens`: per item, thinking
    left out. `in_progress`: the turn in progress's tokens (kept, and counted toward the budget).
    `ready`: exchange keys with their summaries written. `allowed`: where a summary may end (§5).
    """
    kept = in_progress
    older = list(live)
    while older and kept < keep_tokens:
        kept += sum(tokens.get(item.id, 0) for item in older.pop().items)  # keep the newest exchange
    if not older:
        return NoSuggestion(f"nothing old enough to summarize (the newest {kept:,} tokens are kept as they are)")
    last = None
    count = 0
    for number, exchange in enumerate(older, start=1):
        if exchange.key not in ready:
            break  # a summary covers a contiguous range: it can't skip one the worker hasn't done
        if exchange.last in allowed:  # always, for a completed exchange today; a guard if §5's rule changes
            last, count = exchange.last, number
    if last is None:
        return NoSuggestion(f"waiting for the worker to summarize messages {older[0].first}-{older[0].last}")
    return last, count


def latest_usage(db: Session, session_id: str) -> RequestRecord | None:
    """The session's newest request the API reported usage for."""
    query = (
        select(RequestRecord)
        .where(RequestRecord.session_id == session_id, RequestRecord.input_tokens.is_not(None))
        .order_by(RequestRecord.id.desc())
    )
    return db.scalars(query).first()


def describe(suggestion: Suggestion) -> list[str]:
    """The suggestion and its §6 preview, for the dashboard and `liber plan suggest`."""
    lines = [
        f"Suggested: summarize messages {suggestion.first}-{suggestion.last} ({suggestion.exchanges} exchange(s)), "
        f"keeping the newest ~{suggestion.kept_tokens:,} tokens as they are."
    ]
    if suggestion.setup_items:
        lines.append(f"It's {commands.describe_setup(suggestion.setup_items, suggestion.setup_tokens)}.")
    if suggestion.over_threshold and suggestion.threshold is not None:
        lines.append(f"This chat is past its model's threshold ({suggestion.threshold:.0%} of the context window).")
    lines += [
        line.strip()
        for line in commands.describe_estimate(suggestion.estimate, suggestion.exact_exchanges, "this suggestion")
    ]
    return lines


def describe_for_cli(found: Suggestion | NoSuggestion) -> str:
    """`liber plan suggest`: the suggestion and the commands that accept it, or why there's none."""
    if isinstance(found, NoSuggestion):
        return f"No suggested plan: {found.reason}."
    session, last = found.session_id, found.last
    return "\n".join(
        [
            *describe(found),
            "To use it:",
            f"  liber plan create --session {session} --summarize-through {last}",
            f"Left pending, it's applied at your first new turn after {found.left_pending}.",
            "To apply it at the next turn instead:",
            f"  liber plan apply --session {session}",
        ]
    )


async def accept(store: Store, session_id: str, through: int, at_next_turn: bool, rules: SuggestPolicy) -> str:
    """Create the suggested version (every check `create` makes, again, and none pending), and
    with `at_next_turn` ask for it to be applied. Otherwise it's applied after a break (the idle
    break point). One transaction: see `commands.create_suggested`."""
    version = await commands.create_suggested(
        store,
        session_id,
        through,
        at_next_turn,
        rules.summary_model,
        rules.carry_forward_reasoning,
        rules.recall_hints,
    )
    if at_next_turn:
        return f"Created plan version {version.number}. It will be applied at the session's next new turn."
    kept = await store.run(lambda db: last_use(db.connection(), session_id).cache_seconds)
    after_a_break = policy.describe_idle_wait(rules.plan_policy, kept)
    return f"Created plan version {version.number}. It will be applied at your first new turn after {after_a_break}."
