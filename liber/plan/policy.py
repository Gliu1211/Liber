"""When a plan takes effect: break points and clean turn boundaries (ARCHITECTURE.md §6, ADR 0004 A1).

A pending plan version becomes the applied one only at a break point, and only on a request
that ends at a clean turn boundary: its latest message (system messages aside) is a user turn
with no tool results, so no tool loop is in flight and no mid-task reasoning is lost. Once
applied, a version is used on every request, including those in the middle of a tool loop (the
plan never touches the current turn), so the rendered history doesn't flip between versions.
A loop running on another branch of the chat at that moment goes on without it (`RecentTurns`).

The break points (§6):
    1. the user asks for it: `liber plan apply`, or undo
    2. threshold: the request fills more than its model's threshold share of the context window
       (`threshold_for`: per model, docs/decisions/0020); recorded on every request, and applies
       the pending version only if `threshold_auto_apply` is on (v1: opt-in)
    3. idle: the conversation was idle longer than the provider keeps it in its prompt cache, so
       the cache is gone anyway and applying edits costs nothing extra; the pending version is
       applied on the next request, requested or not. Five minutes or one hour, whichever the
       client asks for (model/cache_lifetime.py, docs/decisions/0031), unless the user set a time

Major vs minor (§6, D6): a version that only adds operations to the applied one appends after
the frozen/live boundary (minor); anything else (an undo, a rebuilt or removed summary) changes
history before it and reprocesses everything after the system prompt (major).
"""

from dataclasses import dataclass, field, replace
from typing import Any

from liber.config import Settings
from liber.model.cache_lifetime import FIVE_MINUTES
from liber.model.items import Plan
from liber.model.validate import in_flight_tool_loop_start, last_turn, tool_results_in
from liber.plan.versions import EMPTY, PlanState, PlanVersion

# Context windows by model id prefix (checked 2026-11-04), for the threshold break point.
# A model not listed has no threshold.
CONTEXT_WINDOWS = (
    ("claude-haiku-4-5", 200_000),
    ("claude-fable-5", 1_000_000),
    ("claude-mythos-5", 1_000_000),
    ("claude-opus-5", 1_000_000),
    ("claude-opus-4-8", 1_000_000),
    ("claude-opus-4-7", 1_000_000),
    ("claude-opus-4-6", 1_000_000),
    ("claude-sonnet-5", 1_000_000),
    ("claude-sonnet-4-6", 1_000_000),
    ("claude-haiku-5-5", 1_000_000),
)


@dataclass(frozen=True)
class PlanPolicy:
    """The tunable parts of §6 (from Settings in the app; defaults elsewhere)."""

    idle_apply_seconds: float | None = None  # None: as long as the chat's prompt cache is kept (`idle_wait`)
    context_threshold: float = 0.7  # share of the context window, for a model without its own
    # Per model, by id prefix (docs/decisions/0020; the app passes Settings.context_thresholds).
    thresholds: dict[str, float] = field(default_factory=dict)
    threshold_auto_apply: bool = False  # v1: crossing the threshold applies nothing unless opted in


def threshold_for(policy: PlanPolicy, model: Any) -> float:
    """The model's threshold: its longest matching prefix in `policy.thresholds`, else the default."""
    matches = [prefix for prefix in policy.thresholds if isinstance(model, str) and model.startswith(prefix)]
    return policy.thresholds[max(matches, key=len)] if matches else policy.context_threshold


DEFAULT_POLICY = PlanPolicy()


def plan_policy(settings: Settings) -> PlanPolicy:
    """§6's break points and thresholds, from the settings (the app, the CLI, the dashboard)."""
    return PlanPolicy(
        idle_apply_seconds=settings.idle_apply_seconds,
        context_threshold=settings.context_threshold,
        thresholds=dict(settings.context_thresholds),
        threshold_auto_apply=settings.threshold_auto_apply,
    )


@dataclass(frozen=True)
class Candidate:
    """A plan version to try rendering this request with."""

    version: PlanVersion
    takes_effect: bool  # the pending version, taking effect on this request
    stale_thinking_before: int  # thinking before this message index is left out (ADR 0012)


class RecentTurns:
    """How the latest turns were sent, so that a tool loop goes on the way it began (§5, §6).

    Another branch of the chat can change what is in effect while a loop runs: a version takes
    effect there, or the API accepts or rejects one (docs/decisions/0027). The loop's reasoning was
    written after the history as the turn's requests had it so far, so the rest of the loop has to
    have it the same way.

    One per process (the app keeps it in app.state), for all chats, in memory only. For a loop that
    isn't in here `candidates` decides as usual, with the same result unless another branch changed
    something: Liber was restarted, `size` other turns were sent since the loop's last request, or
    its turn began with a request that wasn't sent the way a version has it (a fallback, say).

    A turn is given as the user message that began it: how many messages there are up to that one,
    and its chain hash.
    """

    def __init__(self, size: int = 100) -> None:
        self.size = size
        self.sent_as: dict[str, Candidate] = {}  # by chain hash, the latest last

    def find(self, turn: tuple[int, str]) -> Candidate | None:
        return self.sent_as.get(turn[1])

    def forget(self, turn: tuple[int, str]) -> None:
        self.sent_as.pop(turn[1], None)

    def remember(self, turn: tuple[int, str], chosen: Candidate) -> None:
        # Thinking is left out up to the user's message at most. A system message after it can be
        # missing from the loop's next request, and then a higher index would reach into the loop.
        stale_before = min(chosen.stale_thinking_before, turn[0])
        self.forget(turn)  # so that it goes to the end
        self.sent_as[turn[1]] = replace(chosen, takes_effect=False, stale_thinking_before=stale_before)
        if len(self.sent_as) > self.size:
            del self.sent_as[next(iter(self.sent_as))]


def at_clean_turn_boundary(messages: list[Any]) -> bool:
    """Does the request end with a user turn that starts a new exchange (ADR 0004 A1)?

    System messages after that turn don't count: they go out with it (`last_turn`).
    """
    turn = last_turn(messages)
    return isinstance(turn, dict) and turn.get("role") == "user" and not tool_results_in(turn)


def context_window(model: Any) -> int | None:
    """The model's context window in tokens, from CONTEXT_WINDOWS; None if it isn't listed."""
    if not isinstance(model, str):
        return None
    for prefix, window in CONTEXT_WINDOWS:
        if model.startswith(prefix):
            return window
    return None


def context_share(model: Any, estimated_tokens: int) -> float | None:
    """The estimated share of the model's context window the request fills; None if unknown."""
    window = context_window(model)
    return round(estimated_tokens / window, 4) if window is not None else None


def idle_wait(policy: PlanPolicy, cache_seconds: int | None) -> float:
    """How long a break must be for a pending version to take effect on its own (break point 3).

    `cache_seconds`: how long the provider keeps the chat in its prompt cache; None if Liber doesn't
    know, and then it's the provider's default.
    """
    if policy.idle_apply_seconds is not None:
        return policy.idle_apply_seconds
    return cache_seconds or FIVE_MINUTES


def describe_idle_wait(policy: PlanPolicy, cache_seconds: int | None) -> str:
    """That break in words, and what applying costs then, for the dashboard and the CLI."""
    wait = idle_wait(policy, cache_seconds)
    kept = cache_seconds or FIVE_MINUTES
    if wait >= kept:
        return (
            f"a break of over {wait / 60:g} minutes, when the prompt cache has expired anyway, so it costs "
            "nothing extra"
        )
    return (  # only if the user set a shorter time
        f"a break of over {wait / 60:g} minutes (LIBER_IDLE_APPLY_SECONDS). It costs nothing extra only after "
        f"{kept / 60:g} minutes, when the prompt cache has expired"
    )


def pending_takes_effect(
    state: PlanState,
    messages: list[Any],
    policy: PlanPolicy,
    idle_seconds: float | None,
    share: float | None,
    model: Any = None,
    cache_seconds: int | None = None,
) -> bool:
    """Is this the request where the pending version takes effect (a break point, at A1)?"""
    if state.pending is None or not at_clean_turn_boundary(messages):
        return False
    idle = idle_seconds is not None and idle_seconds > idle_wait(policy, cache_seconds)
    over_threshold = policy.threshold_auto_apply and share is not None and share >= threshold_for(policy, model)
    return state.apply_requested or idle or over_threshold


def stale_thinking_point(state: PlanState, messages: list[Any], chain_hashes: list[str]) -> int:
    """Thinking in messages before this index is stale and left out (ADR 0012).

    - A session that never had a plan version take effect: nothing (0), so it's sent as is.
    - A request that continues the request where the version took effect (same chain hash at
      that position): the thinking from before that point.
    - Any other request (another branch, an older request resent, or a version applied before
      activation points were recorded): all thinking before the tool loop in flight, if any.
      Liber can't tell which of it was produced against which rendering, and leaving out a
      leading run is always valid. The loop's own thinking was produced against exactly this
      rendering, since it is cut the same way on every request of the loop.
    """
    if state.activated_at is None and state.applied.number == 0:
        return 0
    at, last_hash = state.activated_at, state.activated_hash
    if at is not None and last_hash is not None and len(chain_hashes) >= at and chain_hashes[at - 1] == last_hash:
        return at
    loop_start = in_flight_tool_loop_start(messages)
    return len(messages) if loop_start is None else loop_start


def candidates(
    state: PlanState,
    messages: list[Any],
    chain_hashes: list[str],
    pending_now: bool,
    began_as: Candidate | None = None,
) -> list[Candidate]:
    """The versions to render this request with, best first; the empty plan is always last.

    In a tool loop, how the loop began (`began_as`, from RecentTurns). Otherwise the pending version
    first, if it takes effect now; then the applied one; then the empty plan,
    for a request the others don't work for (another branch, earlier history than the plan is
    about, or a plan that fails). Once any version has taken effect in the session, even the
    empty plan leaves out stale thinking: it was produced against Liber's rendering, not the
    client's history (ADR 0012).

    While the applied version is on trial (ADR 0027), a request it doesn't work for goes out the way
    the kept state has it. Liber may go back to that state, and the reply to this request has to
    fit then.
    """
    stale = stale_thinking_point(state, messages, chain_hashes)
    versions = [Candidate(state.applied, False, stale)]
    if state.kept is not None:
        versions += candidates(state.kept, messages, chain_hashes, pending_now=False)
    else:
        versions.append(Candidate(EMPTY, False, stale))
    if state.pending is not None and pending_now:
        # A clean turn: everything in it was produced before the new version, all of it stale.
        versions.insert(0, Candidate(state.pending, True, len(messages)))
    if began_as is not None:
        versions.insert(0, began_as)
    unique: list[Candidate] = []
    for candidate in versions:
        if candidate.version.number not in [chosen.version.number for chosen in unique]:
            unique.append(candidate)
        if candidate.version.number == 0:
            break  # the empty plan fits every request (e.g. undo back to it): nothing after it is needed
    return unique


def is_minor(applied: Plan, pending: Plan) -> bool:
    """Does `pending` only add operations to `applied` (D6 minor compaction)?"""
    return pending.operations[: len(applied.operations)] == applied.operations
