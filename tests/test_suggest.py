"""Suggested plans (liber/plan/suggest.py, docs/decisions/0020), per-model thresholds, and the
worker's opt-in auto-apply. Offline: the worker's model is a fake (hard rule 7)."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from liber import cli, pipeline
from liber.config import DEFAULT_CONTEXT_THRESHOLDS, Settings
from liber.model.anthropic import parse
from liber.plan import commands, policy, suggest, versions
from liber.plan.policy import PlanPolicy
from liber.plan.suggest import NoSuggestion, Suggestion, SuggestPolicy
from liber.plan.versions import PlanError
from liber.session.store import RequestRecord, Store
from liber.worker.run import Worker
from tests.helpers import FakeModel, summarize_now

# About 130 estimated tokens per message: big enough that a summary is much shorter.
FILLER = " - a sentence of ordinary conversation that a summary can say in far fewer words." * 6
NAMES = ["u0", "a0", "u1", "a1", "u2", "a2", "u3", "a3", "u4"]  # four completed exchanges, then u4
TURNS = [name + FILLER for name in NAMES]
# Small numbers to match the small conversation; the defaults are for real chats.
RULES = SuggestPolicy(keep_tokens=300, min_saving_tokens=50, min_saving_share=0.0)


def chat(*texts: str) -> dict[str, Any]:
    roles = ["user", "assistant"]
    return {
        "model": "claude-opus-5-5",
        "max_tokens": 100,
        "messages": [{"role": roles[i % 2], "content": text} for i, text in enumerate(texts)],
    }


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    store = Store(tmp_path / "liber.db")
    await store.create_tables()
    yield store
    await store.close()


async def a_session(store: Store, turns: list[str] = TURNS, summarized: list[str] | None = None) -> str:
    """A session of `turns`. The worker has summarized the exchanges of `summarized` (a prefix of
    the turns; all of them by default)."""
    prepared = await pipeline.prepare(store, json.dumps(chat(*turns)).encode())
    assert prepared.session_id is not None and prepared.parsed is not None
    done = turns if summarized is None else summarized
    await summarize_now(store, prepared.session_id, parse(chat(*done)))
    return prepared.session_id


async def record_usage(
    store: Store, session: str, tokens: int, model: str = "claude-opus-5-5", plan_version: int | None = None
) -> None:
    """A recorded request with the API's usage: the latest request's size, and the session's model."""
    await store.add_request(
        RequestRecord(
            created_at=datetime.now(UTC),
            method="POST",
            path="/v1/messages",
            model=model,
            session_id=session,
            plan_version=plan_version,
            input_tokens=10,
            cache_read_input_tokens=tokens - 10,
            cache_creation_input_tokens=0,
        )
    )


async def test_suggests_the_oldest_exchanges_and_keeps_the_newest_tokens(store: Store) -> None:
    session = await a_session(store)

    found = await suggest.suggest(store, session, RULES)

    # Kept: u4 (the turn in progress, ~130) is under 300, so the newest exchange (messages 6-7)
    # is kept too; the three before it are summarized.
    assert isinstance(found, Suggestion)
    assert (found.first, found.last, found.exchanges) == (0, 5, 3)
    assert found.latest_tokens is None and not found.over_threshold  # no recorded usage: sized by estimate
    assert 300 <= found.kept_tokens < 600
    assert found.saving == found.estimate.tokens_now - found.estimate.tokens_after > 0


async def test_a_bigger_budget_keeps_more_and_one_too_big_leaves_nothing(store: Store) -> None:
    session = await a_session(store)

    more = await suggest.suggest(store, session, SuggestPolicy(keep_tokens=700, min_saving_tokens=50))
    everything = await suggest.suggest(store, session, SuggestPolicy(keep_tokens=100_000, min_saving_tokens=50))

    assert isinstance(more, Suggestion) and (more.last, more.exchanges) == (1, 1)
    assert isinstance(everything, NoSuggestion) and "nothing old enough to summarize" in everything.reason


async def test_only_what_the_worker_has_summarized_is_suggested(store: Store) -> None:
    session = await a_session(store, summarized=TURNS[:5])  # exchanges 0-1 and 2-3 only
    waiting = await a_session(store, turns=[n + " other" + FILLER for n in NAMES], summarized=[])

    found = await suggest.suggest(store, session, RULES)
    none_yet = await suggest.suggest(store, waiting, RULES)

    assert isinstance(found, Suggestion) and (found.last, found.exchanges) == (3, 2)
    assert isinstance(none_yet, NoSuggestion) and "waiting for the worker to summarize messages 0-1" in none_yet.reason


async def test_a_suggestion_must_save_enough(store: Store) -> None:
    session = await a_session(store)
    await record_usage(store, session, 50_000)

    too_little = await suggest.suggest(store, session, SuggestPolicy(keep_tokens=300, min_saving_tokens=100_000))
    too_small_a_share = await suggest.suggest(
        store, session, SuggestPolicy(keep_tokens=300, min_saving_tokens=50, min_saving_share=0.5)
    )

    for found in (too_little, too_small_a_share):
        assert isinstance(found, NoSuggestion) and "would save only about" in found.reason
    assert isinstance(too_small_a_share, NoSuggestion) and "latest request (50,000 tokens)" in too_small_a_share.reason


async def test_a_suggestion_is_a_dry_run_and_there_is_none_while_a_version_is_pending(store: Store) -> None:
    session = await a_session(store)

    await suggest.suggest(store, session, RULES)
    untouched = await versions.load_state(store, session)
    await commands.create(store, session, summarize_through=1)
    pending = await suggest.suggest(store, session, RULES)

    assert untouched.pending is None and untouched.applied.number == 0
    assert isinstance(pending, NoSuggestion) and "plan version 1 is pending" in pending.reason


async def test_after_a_summary_the_next_suggestion_starts_where_it_ended(store: Store) -> None:
    session = await a_session(store)
    await commands.create(store, session, summarize_through=1)
    await commands.apply(store, session)
    await pipeline.prepare(store, json.dumps(chat(*TURNS)).encode())  # the version takes effect

    found = await suggest.suggest(store, session, RULES)

    assert isinstance(found, Suggestion) and (found.first, found.last, found.exchanges) == (2, 5, 2)


async def test_accepting_now_or_after_a_break(store: Store, tmp_path: Path) -> None:
    now_session = await a_session(store)
    later_session = await a_session(store, turns=[n + " later" + FILLER for n in NAMES])

    now = await suggest.accept(store, now_session, 5, at_next_turn=True, rules=RULES)
    later = await suggest.accept(store, later_session, 5, at_next_turn=False, rules=RULES)

    now_state = await versions.load_state(store, now_session)
    later_state = await versions.load_state(store, later_session)
    assert now_state.pending is not None and now_state.apply_requested and "will be applied" in now
    assert later_state.pending is not None and not later_state.apply_requested
    assert "after a break of over 5 minutes" in later and "costs nothing extra" in later
    # Accepting the same suggestion again (a page left open) is refused: a version is pending now.
    with pytest.raises(PlanError, match="plan version 1 is pending now"):
        await suggest.accept(store, now_session, 5, at_next_turn=True, rules=RULES)


async def test_the_suggestion_is_described_with_its_preview_and_commands(store: Store) -> None:
    session = await a_session(store)
    await record_usage(store, session, 250_000)
    rules = SuggestPolicy(
        keep_tokens=300,
        min_saving_tokens=50,
        min_saving_share=0.0,
        plan_policy=PlanPolicy(thresholds={"claude-opus-5": 0.2}),
    )

    found = await suggest.suggest(store, session, rules)

    assert isinstance(found, Suggestion) and found.over_threshold and found.window == 1_000_000
    text = suggest.describe_for_cli(found)
    assert text.startswith("Suggested: summarize messages 0-5 (3 exchange(s))")
    assert "past its model's threshold (20% of the context window)" in text
    assert "tokens per request" in text  # the §6 preview
    assert f"liber plan create --session {session} --summarize-through 5" in text
    assert suggest.describe_for_cli(NoSuggestion("why")) == "No suggested plan: why."


async def test_accepting_is_refused_if_a_version_was_made_meanwhile(store: Store) -> None:
    """Building on it would put the user's own pending version live without their Apply (ADR 0020)."""
    session = await a_session(store)
    found = await suggest.suggest(store, session, RULES)
    assert isinstance(found, Suggestion)
    await commands.create(store, session, summarize_through=1)  # e.g. from another page

    with pytest.raises(PlanError, match="plan version 1 is pending now"):
        await suggest.accept(store, session, found.last, at_next_turn=True, rules=RULES)

    state = await versions.load_state(store, session)
    assert state.pending is not None and state.pending.number == 1 and not state.apply_requested


async def test_usage_from_before_the_applied_version_isnt_trusted(store: Store) -> None:
    """Right after a version takes effect, the newest recorded usage is from before it."""
    session = await a_session(store)
    await commands.create(store, session, summarize_through=1)
    await commands.apply(store, session)
    await pipeline.prepare(store, json.dumps(chat(*TURNS)).encode())  # version 1 takes effect
    rules = SuggestPolicy(
        keep_tokens=300,
        min_saving_tokens=50,
        min_saving_share=0.0,
        plan_policy=PlanPolicy(thresholds={"claude-opus-5": 0.2}),
    )

    await record_usage(store, session, 250_000)  # sent before version 1: not the chat as it is now
    stale = await suggest.suggest(store, session, rules)
    await record_usage(store, session, 250_000, plan_version=1)
    current = await suggest.suggest(store, session, rules)

    assert isinstance(stale, Suggestion) and stale.latest_tokens is None and not stale.over_threshold
    assert isinstance(current, Suggestion) and current.latest_tokens == 250_000 and current.over_threshold


async def test_with_carry_forward_the_notes_must_be_written_too(store: Store) -> None:
    session = await a_session(store)  # summaries written without notes
    rules = SuggestPolicy(keep_tokens=300, min_saving_tokens=50, min_saving_share=0.0, carry_forward_reasoning=True)

    found = await suggest.suggest(store, session, rules)

    assert isinstance(found, NoSuggestion) and "waiting for the worker to summarize messages 0-1" in found.reason


async def test_a_suggestion_create_would_refuse_isnt_made(store: Store) -> None:
    session = await a_session(store, turns=list(NAMES))  # one word each: no summary is shorter

    found = await suggest.suggest(store, session, SuggestPolicy(keep_tokens=0, min_saving_tokens=0))

    assert isinstance(found, NoSuggestion)
    assert "isn't possible" in found.reason and "wouldn't make the conversation smaller" in found.reason


async def test_a_tool_loop_in_progress_is_never_summarized(store: Store) -> None:
    request = chat(*TURNS)
    call = {"type": "tool_use", "id": "t1", "name": "read", "input": {}}
    result = {"type": "tool_result", "tool_use_id": "t1", "content": "file contents" + FILLER}
    request["messages"] += [{"role": "assistant", "content": [call]}, {"role": "user", "content": [result]}]
    prepared = await pipeline.prepare(store, json.dumps(request).encode())
    assert prepared.session_id is not None and prepared.parsed is not None
    await summarize_now(store, prepared.session_id, prepared.parsed)

    found = await suggest.suggest(store, prepared.session_id, SuggestPolicy(keep_tokens=0, min_saving_tokens=50))

    # Messages 8-10 (u4, its tool call and the result) are the turn in progress: kept.
    assert isinstance(found, Suggestion) and found.last == 7


def test_the_cli_prints_the_suggestion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LIBER_SUGGEST_KEEP_TOKENS", "300")
    monkeypatch.setenv("LIBER_SUGGEST_MIN_SAVING_TOKENS", "50")

    async def seed() -> str:
        store = Store(Settings().db_path)
        await store.create_tables()
        session = await a_session(store)
        await store.close()
        return session

    session = asyncio.run(seed())
    with pytest.raises(SystemExit) as shown:
        cli.main(["plan", "suggest", "--session", session])

    assert shown.value.code == 0
    assert "--summarize-through 5" in capsys.readouterr().out


# --- Per-model thresholds ---------------------------------------------------------------------


def test_each_model_has_its_own_threshold() -> None:
    rules = PlanPolicy(context_threshold=0.7, thresholds={"claude-opus-5": 0.2, "claude-opus-5-5": 0.3})

    assert policy.threshold_for(rules, "claude-opus-5-5-20261101") == 0.3  # the longest prefix wins
    assert policy.threshold_for(rules, "claude-opus-5-1") == 0.2
    assert policy.threshold_for(rules, "claude-haiku-4-5") == 0.7  # no entry: the default
    assert policy.threshold_for(rules, None) == 0.7
    # Every model with a known window has a default threshold.
    assert set(DEFAULT_CONTEXT_THRESHOLDS) == {prefix for prefix, _ in policy.CONTEXT_WINDOWS}


def test_thresholds_are_read_from_the_environment_and_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIBER_CONTEXT_THRESHOLDS", '{"claude-opus-5": 0.25}')
    assert Settings().context_thresholds == {"claude-opus-5": 0.25}
    monkeypatch.setenv("LIBER_CONTEXT_THRESHOLDS", '{"claude-opus-5": 1.5}')
    with pytest.raises(ValidationError):
        Settings()
    monkeypatch.delenv("LIBER_CONTEXT_THRESHOLDS")
    assert Settings().context_thresholds["claude-opus-5"] == 0.2


def test_the_threshold_break_point_uses_the_models_threshold() -> None:
    state = versions.PlanState(versions.EMPTY, versions.PlanVersion(1, versions.EMPTY.plan), apply_requested=False)
    messages = [{"role": "user", "content": "next"}]
    rules = PlanPolicy(context_threshold=0.9, thresholds={"claude-opus-5": 0.2}, threshold_auto_apply=True)

    assert policy.pending_takes_effect(state, messages, rules, None, 0.25, "claude-opus-5-5")
    assert not policy.pending_takes_effect(state, messages, rules, None, 0.25, "claude-haiku-4-5")


# --- The worker's opt-in auto-apply -------------------------------------------------------------


async def test_auto_apply_creates_and_applies_the_suggestion_past_the_threshold(store: Store) -> None:
    past = await a_session(store)
    under = await a_session(store, turns=[n + " under" + FILLER for n in NAMES])
    await record_usage(store, past, 250_000)
    await record_usage(store, under, 150_000)
    rules = SuggestPolicy(
        keep_tokens=300,
        min_saving_tokens=50,
        min_saving_share=0.0,
        plan_policy=PlanPolicy(thresholds={"claude-opus-5": 0.2}),
    )
    worker = Worker(store, FakeModel(), "claude-haiku-5-5", auto_apply=rules)
    off = Worker(store, FakeModel(), "claude-haiku-5-5")

    await off.apply_suggestion(past)
    untouched = await versions.load_state(store, past)
    await worker.apply_suggestion(past)
    await worker.apply_suggestion(under)
    await worker.apply_suggestion(past)  # again: a version is pending now, so nothing more

    applied = await versions.load_state(store, past)
    assert untouched.pending is None  # auto-apply is opt-in
    assert applied.pending is not None and applied.pending.number == 1 and applied.apply_requested
    assert (await versions.load_state(store, under)).pending is None  # 15% is under 20%


async def test_a_failing_suggestion_doesnt_stop_the_worker(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    first = await pipeline.prepare(store, json.dumps(chat(*TURNS)).encode())
    second = await pipeline.prepare(store, json.dumps(chat(*[n + " two" + FILLER for n in NAMES])).encode())
    assert first.session_id and first.parsed and second.session_id and second.parsed
    worker = Worker(store, FakeModel(), "claude-haiku-5-5", auto_apply=RULES)
    tried: list[str] = []

    async def broken(session_id: str) -> None:
        tried.append(session_id)
        raise RuntimeError("a bug")

    monkeypatch.setattr(worker, "apply_suggestion", broken)
    task = asyncio.create_task(worker.run())
    worker.submit(first.session_id, first.parsed)
    worker.submit(second.session_id, second.parsed)
    for _ in range(200):
        if len(tried) == 2:
            break
        await asyncio.sleep(0.01)

    assert tried == [first.session_id, second.session_id] and not task.done()  # the loop carried on
    task.cancel()


async def test_the_worker_runs_auto_apply_after_each_job(store: Store) -> None:
    prepared = await pipeline.prepare(store, json.dumps(chat(*TURNS)).encode())
    assert prepared.session_id is not None and prepared.parsed is not None
    await record_usage(store, prepared.session_id, 250_000)
    rules = SuggestPolicy(
        keep_tokens=300,
        min_saving_tokens=50,
        min_saving_share=0.0,
        plan_policy=PlanPolicy(thresholds={"claude-opus-5": 0.2}),
    )
    worker = Worker(store, FakeModel(), "claude-haiku-5-5", auto_apply=rules)
    task = asyncio.create_task(worker.run())

    worker.submit(prepared.session_id, prepared.parsed)  # summaries first, then the suggestion
    for _ in range(200):
        state = await versions.load_state(store, prepared.session_id)
        if state.pending is not None:
            break
        await asyncio.sleep(0.01)
    task.cancel()

    assert state.pending is not None and state.apply_requested
