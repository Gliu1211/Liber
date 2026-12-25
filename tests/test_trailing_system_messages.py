"""Requests that end in a system message (ARCHITECTURE.md §5, §6; ADR 0004 A1).

Claude Code can add a mid-conversation `system` message after the user message that ends a request:
on Opus 4.8 and Sonnet 5 one after nearly every user message (the tokens left), on newer models when
its tools or skills change. The user message is still the last turn, so a plan can take effect
there; and when that turn carries tool results, the tool loop is still in flight (hard rule 6).
"""

import copy
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from liber import pipeline
from liber.evals.tier1 import fixture_summaries
from liber.model.anthropic import RecentRequests, parse
from liber.model.validate import in_flight_tool_loop_start, validate
from liber.plan import versions
from liber.plan.apply import summarize_operation
from liber.plan.policy import PlanPolicy, at_clean_turn_boundary
from liber.session.store import Store

Message = dict[str, Any]


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    store = Store(tmp_path / "liber.db")
    await store.create_tables()
    yield store
    await store.close()


def user(text: str) -> Message:
    return {"role": "user", "content": text}


def answer(n: int) -> Message:
    return {"role": "assistant", "content": [thinking(n), {"type": "text", "text": f"answer {n}"}]}


def thinking(n: int) -> dict[str, Any]:
    return {"type": "thinking", "thinking": f"reasoning {n}", "signature": f"sig-{n}"}


def tool_call(n: int) -> Message:
    call = {"type": "tool_use", "id": f"t{n}", "name": "ls", "input": {}}
    return {"role": "assistant", "content": [thinking(n), call]}


def tool_result(n: int) -> Message:
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{n}", "content": "ok"}]}


def tokens_left(n: int, newest: bool = False) -> Message:
    """As Claude Code sends it: a block with a cache marker while it's the newest, then a plain string."""
    text = f"<total_tokens>{n} tokens left</total_tokens>"
    marked = [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]
    return {"role": "system", "content": marked if newest else text}


SERVER_TOOL_CALL: Message = {
    "role": "assistant",
    "content": [{"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "x"}}],
}
RESULT_AND_TEXT: Message = {"role": "user", "content": [*tool_result(1)["content"], {"type": "text", "text": "also"}]}
EFFORT_ONLY: Message = {"role": "system", "content": [], "output_config": {"effort": "low"}}

HISTORY = [user("question 0"), tokens_left(90), answer(0), user("question 1"), tokens_left(80), answer(1)]
NEW_TURN = [*HISTORY, user("question 2"), tokens_left(70, newest=True)]
MID_LOOP = [*HISTORY, user("question 2"), tokens_left(70), tool_call(2), tool_result(2), tokens_left(60, newest=True)]


def request(messages: list[Message], model: str = "claude-opus-4-8") -> dict[str, Any]:
    return {"model": model, "max_tokens": 1000, "thinking": {"type": "adaptive"}, "messages": messages}


async def send(store: Store, recent: RecentRequests, sent: dict[str, Any]) -> pipeline.Prepared:
    return await pipeline.prepare(store, json.dumps(sent).encode(), recent)


async def with_summary_requested(store: Store, recent: RecentRequests, model: str = "claude-opus-4-8") -> str:
    """A chat that has seen its first two questions, with a summary of exchange 0 (messages 0-2) requested."""
    first = await send(store, recent, request(HISTORY[:5], model))
    assert first.session_id is not None
    items = parse(request(NEW_TURN, model)).items
    summary = summarize_operation(items, first=0, last=2, block_number=1, summaries=fixture_summaries(1))
    await versions.create(store, first.session_id, (summary,))
    await versions.apply(store, first.session_id)
    return first.session_id


def thinking_texts(sent: dict[str, Any]) -> list[str]:
    blocks = [block for m in sent["messages"] if isinstance(m["content"], list) for block in m["content"]]
    return [block["thinking"] for block in blocks if block.get("type") == "thinking"]


# --- A plan takes effect ------------------------------------------------------------------------


@pytest.mark.parametrize("model", ["claude-opus-4-8", "claude-sonnet-5", "claude-opus-5-6"])
async def test_a_plan_takes_effect_on_a_new_turn_that_ends_in_a_system_message(store: Store, model: str) -> None:
    recent = RecentRequests()
    session = await with_summary_requested(store, recent, model)

    prepared = await send(store, recent, request(NEW_TURN, model))
    sent = json.loads(prepared.body)
    state = await versions.load_state(store, session)

    assert (prepared.outcome, prepared.plan_version, prepared.edit_skipped) == ("rendered", 1, None)
    assert sent["messages"][0]["content"][0]["text"].startswith('<liber:summary block="1"')
    assert sent["messages"][-2:] == NEW_TURN[-2:]  # the turn itself is exactly the client's
    assert thinking_texts(sent) == []  # all of it was produced before the plan (ADR 0012)
    assert (state.applied.number, state.activated_at) == (1, len(NEW_TURN) - 1)  # at the user's message


async def test_the_plan_stays_in_effect_through_the_turns_tool_loop(store: Store) -> None:
    recent = RecentRequests()
    session = await with_summary_requested(store, recent)
    first = json.loads((await send(store, recent, request(NEW_TURN))).body)

    prepared = await send(store, recent, request(MID_LOOP))
    sent = json.loads(prepared.body)

    # The system message lost its cache marker and became a string: still the same conversation.
    assert (prepared.session_id, prepared.plan_version, prepared.violations) == (session, 1, [])
    assert sent["messages"][: len(first["messages"]) - 1] == first["messages"][:-1]
    assert sent["messages"][-3:] == MID_LOOP[-3:]
    assert thinking_texts(sent) == ["reasoning 2"]  # produced after the plan: kept


async def test_a_pending_plan_takes_effect_by_itself_after_the_idle_time(store: Store) -> None:
    # §6's idle break point: nobody ran `liber plan apply`. An idle time of -1 means "always idle".
    recent = RecentRequests()
    first = await send(store, recent, request(HISTORY[:5]))
    assert first.session_id is not None
    items = parse(request(NEW_TURN)).items
    summary = summarize_operation(items, first=0, last=2, block_number=1, summaries=fixture_summaries(1))
    await versions.create(store, first.session_id, (summary,))

    always_idle = PlanPolicy(idle_apply_seconds=-1)
    prepared = await pipeline.prepare(store, json.dumps(request(NEW_TURN)).encode(), recent, always_idle)

    assert (prepared.outcome, prepared.plan_version) == ("rendered", 1)


@pytest.mark.parametrize("replacement", [[], [tokens_left(1)]], ids=["dropped", "rewritten"])
async def test_later_thinking_is_kept_if_the_client_changes_that_system_message(
    store: Store, replacement: list[Message]
) -> None:
    recent = RecentRequests()
    await with_summary_requested(store, recent)
    await send(store, recent, request(NEW_TURN))
    later = [*NEW_TURN[:-1], *replacement, answer(2), user("question 3"), tokens_left(50, newest=True)]

    prepared = await send(store, recent, request(later))

    assert (prepared.plan_version, prepared.violations) == (1, [])
    assert thinking_texts(json.loads(prepared.body)) == ["reasoning 2"]  # produced after the plan


async def test_undo_takes_effect_on_such_a_turn_too(store: Store) -> None:
    recent = RecentRequests()
    session = await with_summary_requested(store, recent)
    await send(store, recent, request(NEW_TURN))
    await versions.undo(store, session)

    later = [*NEW_TURN[:-1], tokens_left(70), answer(2), user("question 3"), tokens_left(50, newest=True)]
    sent = json.loads((await send(store, recent, request(later))).body)

    assert sent["messages"][0] == HISTORY[0]
    assert (await versions.load_state(store, session)).applied.number == 0


# --- The tool loop in flight is still protected ----------------------------------------------------


async def test_a_plan_still_waits_while_a_tool_loop_ends_in_a_system_message(store: Store) -> None:
    recent = RecentRequests()
    session = await with_summary_requested(store, recent)

    prepared = await send(store, recent, request(MID_LOOP))
    state = await versions.load_state(store, session)

    assert prepared.outcome == "passthrough" and prepared.plan_version is None
    assert state.pending is not None and state.applied.number == 0


async def test_a_request_from_elsewhere_keeps_the_thinking_of_its_tool_loop(store: Store) -> None:
    # An older point of the chat, resent: it doesn't continue from where the plan took effect, so
    # earlier thinking goes, but never the loop's own (hard rule 6).
    recent = RecentRequests()
    await with_summary_requested(store, recent)
    await send(store, recent, request(NEW_TURN))
    elsewhere = [*HISTORY, user("another question"), tokens_left(70), *MID_LOOP[-3:]]

    prepared = await send(store, recent, request(elsewhere))
    sent = json.loads(prepared.body)

    assert prepared.outcome == "rendered" and prepared.violations == []
    assert thinking_texts(sent) == ["reasoning 2"]
    assert sent["messages"][-3:] == elsewhere[-3:]


def test_the_validator_checks_a_tool_loop_that_ends_in_a_system_message() -> None:
    original = request(MID_LOOP)
    changed = copy.deepcopy(original)
    changed["messages"][-2]["content"][0]["content"] = "[Liber: offloaded]"

    assert validate(original, original=original) == []
    assert {violation.rule for violation in validate(changed, original=original)} == {"in_flight_loop"}


# --- The two questions, on their own ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("messages", "new_turn", "loop_start"),
    [
        (NEW_TURN, True, None),
        (MID_LOOP, False, 8),  # after "question 2" and the system message sent with it (ADR 0025)
        ([*NEW_TURN[:-1], EFFORT_ONLY], True, None),
        ([*NEW_TURN, EFFORT_ONLY], True, None),  # more than one at the end
        ([*MID_LOOP, EFFORT_ONLY], False, 8),
        ([*HISTORY, EFFORT_ONLY], False, None),  # the last turn is the assistant's
        ([user("search"), SERVER_TOOL_CALL, tokens_left(5)], False, None),  # the API's own tool, still running
        ([user("list"), tool_call(1), RESULT_AND_TEXT, tokens_left(5)], False, 1),  # still answering the tool
        ([EFFORT_ONLY], False, None),
        ([], False, None),
    ],
)
def test_system_messages_at_the_end_are_looked_past(
    messages: list[Message], new_turn: bool, loop_start: int | None
) -> None:
    assert at_clean_turn_boundary(messages) is new_turn
    assert in_flight_tool_loop_start(messages) == loop_start
