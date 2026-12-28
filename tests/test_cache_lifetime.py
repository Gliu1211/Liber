"""How long the provider keeps a chat in its prompt cache (docs/decisions/0031, ARCHITECTURE.md §6).

The client asks for it: Claude Code for one hour with a Claude subscription, for five minutes with an API
key. A waiting plan mustn't take effect on its own before the chat's cache has expired, and what applying a
plan costs depends on which cache is written. All offline (hard rule 7).
"""

import json
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from liber import consult, pipeline
from liber.config import DEFAULT_PRICING, ModelPrice, Settings
from liber.model.anthropic import parse
from liber.model.cache_lifetime import FIVE_MINUTES, ONE_HOUR, lifetime_after, lifetime_asked
from liber.model.items import Operation, OperationKind, Plan
from liber.plan import commands, cost, suggest
from liber.plan.policy import PlanPolicy, plan_policy
from liber.plan.suggest import Suggestion, SuggestPolicy
from liber.session.store import BranchRecord, RequestRecord, Store
from tests.helpers import FakeUpstream, summarize_now

LONG = " The details: the build cache keeps every artifact keyed by its inputs, so a rebuild reuses them." * 8
TURNS = [
    text + LONG
    for text in (
        "Set up the build",
        "Done.",
        "Now the tests",
        "They pass.",
        "Ship it",
        "Shipped.",
        "Clean up",
        "Clean.",
    )
]
RECAP = "The user stepped away and is coming back. Recap in under 40 words."
HX = {"HX-Request": "true"}


def marker(ttl: str) -> dict[str, str]:
    """As Claude Code writes it: five minutes is the marker without a `ttl`."""
    return {"type": "ephemeral"} if ttl == "5m" else {"type": "ephemeral", "ttl": ttl}


def chat(count: int, ttl: str | None, extra: str | None = None) -> dict[str, Any]:
    """The chat's first `count` messages as Claude Code sends them, its cache marker on the newest one.

    `extra`: the message of a side request, after them. It has no marker, since the chat doesn't go on from it.
    """
    roles = ["user", "assistant"]
    messages: list[dict[str, Any]] = [
        {"role": roles[i % 2], "content": [{"type": "text", "text": text}]} for i, text in enumerate(TURNS[:count])
    ]
    if ttl is not None:
        messages[-1]["content"][-1]["cache_control"] = marker(ttl)
    if extra is not None:
        messages.append({"role": "user", "content": [{"type": "text", "text": extra}]})
    return {"model": "claude-opus-5-6", "max_tokens": 100, "messages": messages}


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    store = Store(tmp_path / "liber.db")
    await store.create_tables()
    yield store
    await store.close()


async def send(store: Store, request: dict[str, Any], rules: PlanPolicy | None = None) -> pipeline.Prepared:
    return await pipeline.prepare(store, json.dumps(request).encode(), plan_policy=rules or PlanPolicy())


async def pause(store: Store, minutes: float) -> None:
    """Let the time pass: every branch was last used `minutes` earlier than it says."""

    def age(db: Any) -> None:
        for branch in db.scalars(select(BranchRecord)):
            branch.last_seen_at -= timedelta(minutes=minutes)

    await store.run(age)


async def with_a_waiting_plan(store: Store, ttl: str | None) -> str:
    """A chat of three messages, and a plan for it that nobody asked to apply: it waits for a break."""
    prepared = await send(store, chat(3, ttl))
    assert prepared.session_id is not None
    await summarize_now(store, prepared.session_id, parse(chat(3, ttl)))
    await commands.create(store, prepared.session_id, summarize_through=1)
    return prepared.session_id


async def kept_for(store: Store) -> list[int | None]:
    return await store.run(lambda db: list(db.scalars(select(BranchRecord.cache_seconds))))


# --- When a waiting plan takes effect ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ttl", "minutes", "applies"),
    [
        ("1h", 6, False),  # a five-minute cache would have expired; this chat's hasn't
        ("1h", 59, False),
        ("1h", 61, True),
        ("5m", 4, False),
        ("5m", 6, True),
        (None, 4, False),  # a client that doesn't say: five minutes, the provider's default
        (None, 6, True),
    ],
)
async def test_a_waiting_plan_applies_once_the_chats_cache_has_expired(
    store: Store, ttl: str | None, minutes: float, applies: bool
) -> None:
    await with_a_waiting_plan(store, ttl)
    await pause(store, minutes)

    request = chat(5, ttl)
    prepared = await send(store, request)

    if applies:
        assert (prepared.outcome, prepared.plan_version) == ("rendered", 1)
    else:
        assert (prepared.outcome, prepared.plan_version) == ("passthrough", None)
        assert prepared.body == json.dumps(request).encode()


async def test_a_recap_during_the_break_doesnt_shorten_an_hours_cache(store: Store) -> None:
    """Claude Code writes a recap three minutes after you leave. The recap asks for five minutes, but it reads
    the chat's one-hour cache, and that keeps it for another hour."""
    await with_a_waiting_plan(store, "1h")

    await pause(store, 3)
    recap = await send(store, chat(4, "5m", extra=RECAP))
    await pause(store, 30)
    back = await send(store, chat(5, "1h"))
    await pause(store, 61)
    after_lunch = await send(store, chat(7, "1h"))

    assert (recap.plan_version, back.plan_version, after_lunch.plan_version) == (None, None, 1)


@pytest.mark.parametrize("extra", [RECAP, "Summarize the conversation so far."], ids=["recap", "compaction"])
async def test_a_side_request_after_a_break_is_not_where_the_cache_ended(store: Store, extra: str) -> None:
    # The first request after 20 minutes asks for five minutes, but what it reads was kept for an hour.
    await with_a_waiting_plan(store, "1h")
    await pause(store, 20)

    prepared = await send(store, chat(4, "5m", extra=extra))

    assert prepared.plan_version is None


async def test_the_lifetime_goes_with_the_chat_to_another_branch(store: Store) -> None:
    # The recap's message is replaced by the user's next one, so the chat goes on in a new branch.
    await with_a_waiting_plan(store, "1h")
    await send(store, chat(4, "5m", extra=RECAP))
    await send(store, chat(5, "1h"))

    assert await kept_for(store) == [ONE_HOUR, ONE_HOUR]


async def test_every_request_of_the_chat_counts_as_a_use_of_its_cache(store: Store) -> None:
    """A question on the side and then a recap: each replaces the message after the same reply, so each ends a
    branch of its own. Both read the chat from the cache, and that keeps it for longer."""
    await with_a_waiting_plan(store, "5m")
    await send(store, chat(4, "5m", extra="What's the goal here?"))
    await pause(store, 4)
    await send(store, chat(4, "5m", extra=RECAP))

    await pause(store, 4)
    back = await send(store, chat(5, "5m"))
    await pause(store, 6)
    later = await send(store, chat(7, "5m"))

    assert (back.plan_version, later.plan_version) == (None, 1)


async def test_a_plan_waits_while_another_branch_of_the_chat_is_cached(store: Store) -> None:
    # A plan counts for every branch, so applying it now would cost the other one its cache.
    await with_a_waiting_plan(store, "1h")
    await pause(store, 50)
    await send(store, chat(2, "1h", extra="Let's try something else."))
    await pause(store, 20)

    prepared = await send(store, chat(5, "1h"))  # back to the first branch, unused for 70 minutes

    assert prepared.plan_version is None


async def test_another_chat_doesnt_keep_this_one_in_the_cache(store: Store) -> None:
    await with_a_waiting_plan(store, "5m")
    await pause(store, 6)
    await send(store, chat(0, None, extra="A chat of its own."))

    prepared = await send(store, chat(5, "5m"))

    assert prepared.plan_version == 1


async def test_a_chat_that_moves_to_a_one_hour_cache_is_kept_for_an_hour_from_then_on(store: Store) -> None:
    await with_a_waiting_plan(store, "5m")
    await pause(store, 2)
    await send(store, chat(4, "1h", extra="What's the goal here?"))
    await pause(store, 20)

    prepared = await send(store, chat(5, "1h"))

    assert prepared.plan_version is None


async def test_an_expired_five_minute_cache_counts_even_if_the_client_asks_for_an_hour_now(store: Store) -> None:
    # What matters is how long the chat was kept until now, not what this request asks for.
    await with_a_waiting_plan(store, "5m")
    await pause(store, 20)

    prepared = await send(store, chat(5, "1h"))

    assert prepared.plan_version == 1
    assert await kept_for(store) == [ONE_HOUR]


@pytest.mark.parametrize(
    ("setting", "ttl", "minutes", "applies"), [(60, "1h", 2, True), (3600, "5m", 20, False), (3600, "5m", 61, True)]
)
async def test_the_setting_decides_if_there_is_one(
    store: Store, setting: float, ttl: str, minutes: float, applies: bool
) -> None:
    await with_a_waiting_plan(store, ttl)
    await pause(store, minutes)

    prepared = await send(store, chat(5, ttl), PlanPolicy(idle_apply_seconds=setting))

    assert prepared.plan_version == (1 if applies else None)


def test_without_the_setting_the_chat_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LIBER_IDLE_APPLY_SECONDS", raising=False)
    unset = plan_policy(Settings())
    monkeypatch.setenv("LIBER_IDLE_APPLY_SECONDS", "900")

    assert unset.idle_apply_seconds is None and PlanPolicy().idle_apply_seconds is None
    assert plan_policy(Settings()).idle_apply_seconds == 900


@pytest.mark.parametrize(
    ("ttl", "recap", "applies"),
    [
        ("1h", False, False),
        ("1h", True, False),  # the recap asks for five minutes, but that says nothing about the chat
        ("5m", False, True),
        ("5m", True, True),
    ],
)
async def test_a_chat_from_before_this_was_kept_goes_by_its_next_turn(
    tmp_path: Path, ttl: str, recap: bool, applies: bool
) -> None:
    """A database made by an older Liber has no such column. The chat's plan still doesn't apply too early."""
    path = tmp_path / "liber.db"
    store = Store(path)
    await store.create_tables()
    await with_a_waiting_plan(store, ttl)
    await store.close()
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE branches DROP COLUMN cache_seconds")

    store = Store(path)
    await store.create_tables()
    assert await kept_for(store) == [None]
    if recap:
        await pause(store, 3)
        assert (await send(store, chat(4, "5m", extra=RECAP))).plan_version is None
    await pause(store, 20)
    back = await send(store, chat(5, ttl))
    await store.close()

    assert back.plan_version == (1 if applies else None)


# --- Reading the lifetime from a request ---------------------------------------------------------------


def with_marks(*places: tuple[str, Any]) -> dict[str, Any]:
    """A request with cache markers in the given places: "request", "tools", "system", or a message's index."""
    request = chat(3, None)
    request["tools"] = [{"name": "read_file", "input_schema": {"type": "object"}}]
    request["system"] = [{"type": "text", "text": "Be brief."}]
    for place, value in places:
        if place == "inside a tool result":
            inner = {"type": "text", "text": "3 files", "cache_control": value}
            result = {"type": "tool_result", "tool_use_id": "t1", "content": [inner]}
            request["messages"].append({"role": "user", "content": [result]})
            continue
        target = {"request": request, "tools": request["tools"][0], "system": request["system"][0]}.get(place)
        if target is None:
            target = request["messages"][int(place)]["content"][0]
        target["cache_control"] = value
    return request


@pytest.mark.parametrize(
    ("places", "seconds"),
    [
        ([], None),
        ([("2", {"type": "ephemeral"})], FIVE_MINUTES),
        ([("2", {"type": "ephemeral", "ttl": "5m"})], FIVE_MINUTES),
        ([("2", {"type": "ephemeral", "ttl": "1h"})], ONE_HOUR),
        ([("request", {"type": "ephemeral"})], FIVE_MINUTES),  # automatic caching
        ([("request", {"type": "ephemeral", "ttl": "1h"})], ONE_HOUR),
        # The longer one first is the only order the API takes. Most of the chat is kept for an hour.
        ([("0", {"type": "ephemeral", "ttl": "1h"}), ("2", {"type": "ephemeral"})], ONE_HOUR),
        # A plan changes only messages: how long the system prompt and the tools are kept says nothing.
        ([("system", {"type": "ephemeral", "ttl": "1h"}), ("2", {"type": "ephemeral"})], FIVE_MINUTES),
        ([("tools", {"type": "ephemeral", "ttl": "1h"}), ("system", {"type": "ephemeral", "ttl": "1h"})], None),
        # A tool result's own blocks can have markers too.
        ([("1", {"type": "ephemeral"}), ("inside a tool result", {"type": "ephemeral", "ttl": "1h"})], ONE_HOUR),
        # What the API would refuse is read without an error.
        ([("2", None)], None),
        ([("2", "1h")], None),
        ([("2", {"type": "ephemeral", "ttl": ["1h"]})], FIVE_MINUTES),
        ([("request", ["1h"])], None),
    ],
)
def test_the_markers_on_the_messages_say_how_long(places: list[tuple[str, Any]], seconds: int | None) -> None:
    assert lifetime_asked(with_marks(*places)) == seconds


def test_plain_text_has_no_marker() -> None:
    contents: list[Any] = ["3 files", ["3 files"], None]  # the second is one the API would refuse
    results = [{"type": "tool_result", "tool_use_id": "t1", "content": content} for content in contents]
    messages = [{"role": "user", "content": "Hello"}, {"role": "user", "content": results}]

    assert lifetime_asked({"messages": messages}) is None


async def test_a_request_with_an_odd_marker_goes_out_as_it_came(store: Store) -> None:
    for odd in (None, "1h", 3600, ["1h"], {"type": "ephemeral", "ttl": {"seconds": 3600}}):
        raw = json.dumps(with_marks(("2", odd), ("request", odd))).encode()
        prepared = await pipeline.prepare(store, raw)

        assert (prepared.outcome, prepared.error, prepared.body) == ("passthrough", None, raw)


@pytest.mark.parametrize(
    ("before", "asked", "idle", "after"),
    [
        (None, FIVE_MINUTES, None, FIVE_MINUTES),  # a new chat
        (None, None, None, None),
        (ONE_HOUR, FIVE_MINUTES, 200, ONE_HOUR),  # reading an entry renews it for its own lifetime
        (FIVE_MINUTES, ONE_HOUR, 200, ONE_HOUR),  # with a new message, the whole chat is written for an hour
        (ONE_HOUR, FIVE_MINUTES, 3601, FIVE_MINUTES),  # expired: everything is written as this request asks
        (FIVE_MINUTES, FIVE_MINUTES, 301, FIVE_MINUTES),
        (ONE_HOUR, None, 200, ONE_HOUR),  # no marker: the cache isn't used, nothing changes
        # A chat from before this was kept: five minutes can be a side request's.
        (None, ONE_HOUR, 200, ONE_HOUR),
        (None, FIVE_MINUTES, 200, None),
    ],
)
def test_a_chats_lifetime_follows_what_the_provider_does(
    before: int | None, asked: int | None, idle: float | None, after: int | None
) -> None:
    assert lifetime_after(before, asked, idle) == after


# --- What applying a plan costs ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "one_hour"),
    [
        # The price list's one-hour column: https://platform.claude.com/docs/en/about-claude/pricing (2026-12-28).
        ("claude-fable-5-2", 16.0),
        ("claude-fable-5-1", 20.0),
        ("claude-fable-5", 20.0),
        ("claude-opus-5-6", 8.0),
        ("claude-opus-5-5", 8.0),
        ("claude-opus-5", 10.0),
        ("claude-opus-4-8", 10.0),
        ("claude-opus-4-5-20251101", 10.0),
        ("claude-sonnet-5-6", 4.0),
        ("claude-sonnet-5-5", 4.0),
        ("claude-sonnet-5", 4.0),
        ("claude-sonnet-4-6", 6.0),
        ("claude-haiku-5-5", 0.20),
    ],
)
def test_one_hour_writes_cost_what_the_price_list_says(model: str, one_hour: float) -> None:
    price = cost.price_for(model, DEFAULT_PRICING)

    assert price is not None and price.cache_write_1h == one_hour


def test_one_hour_writes_have_a_long_prompt_price_too() -> None:
    assert DEFAULT_PRICING["claude-haiku-5-5"].rates_for(100_001).cache_write_1h == 1.0


def test_the_one_time_cost_is_for_the_cache_the_chat_uses() -> None:
    items = [cost.CountedItem("old", "text", 0, 90_000), cost.CountedItem("rest", "text", 1, 50_000)]
    pending = Plan(operations=(Operation(kind=OperationKind.DELETE, item_ids=("old",)),))
    price = ModelPrice(input=4.0, cache_write=5.0, cache_read=0.2)

    short, hour, unknown = (
        cost.estimate(items, Plan(), pending, price, cache_seconds=kept) for kept in (FIVE_MINUTES, ONE_HOUR, None)
    )

    assert short.one_time_cost == pytest.approx(50_000 * (5.0 - 0.2) / 1_000_000)
    assert hour.one_time_cost == pytest.approx(50_000 * (8.0 - 0.2) / 1_000_000)
    assert hour.saving_per_turn == short.saving_per_turn  # reading costs the same from either
    assert (short.payback_turns, hour.payback_turns) == (14, 22)
    assert unknown == short


async def test_the_preview_says_which_cache_it_prices(store: Store) -> None:
    session = await with_a_waiting_plan(store, "1h")
    await store.add_request(a_record(session, "claude-opus-5-6"))
    view = await commands.session_view(store, session)

    shown = await commands.show(store, session)

    assert view.estimate is not None and view.estimate.cache_seconds == ONE_HOUR
    assert view.estimate.one_time_cost == pytest.approx(view.estimate.reprocessed_tokens * (8.0 - 0.2) / 1_000_000)
    assert "tokens, written to the 1-hour prompt cache" in shown


async def test_a_recap_doesnt_change_the_price_shown(store: Store) -> None:
    session = await with_a_waiting_plan(store, "1h")
    await send(store, chat(4, "5m", extra=RECAP))

    assert "written to the 1-hour prompt cache" in await commands.show(store, session)


async def test_the_price_is_for_the_branch_used_last(store: Store) -> None:
    session = await with_a_waiting_plan(store, "5m")
    await send(store, chat(2, "5m", extra="Let's try something else."))  # a second branch
    await send(store, chat(4, "1h", extra="What's the goal here?"))  # back on the first one

    assert await kept_for(store) == [ONE_HOUR, FIVE_MINUTES]
    assert "written to the 1-hour prompt cache" in await commands.show(store, session)


def a_record(session: str, model: str) -> RequestRecord:
    """The latest request's row, for the chat's model and so its prices."""
    return RequestRecord(
        created_at=datetime.now(UTC), method="POST", path="/v1/messages", model=model, session_id=session
    )


@pytest.mark.parametrize(
    ("created", "dollars"),
    [
        ({"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 100_000}, "$0.8000"),
        ({"ephemeral_5m_input_tokens": 100_000, "ephemeral_1h_input_tokens": 0}, "$0.5000"),
        ({"ephemeral_5m_input_tokens": 40_000, "ephemeral_1h_input_tokens": 60_000}, "$0.6800"),
        (None, "$0.5000"),  # a gateway that doesn't say: five minutes, as before
        ("odd", "$0.5000"),
    ],
)
def test_a_consult_prices_each_part_of_what_it_wrote(created: Any, dollars: str) -> None:
    usage = {"input_tokens": 0, "output_tokens": 5, "cache_creation_input_tokens": 100_000, "cache_creation": created}

    assert f"input cost about {dollars}" in consult.usage_line(usage, "claude-opus-5-6", DEFAULT_PRICING)


# --- What the user reads -------------------------------------------------------------------------------

RULES = SuggestPolicy(keep_tokens=100, min_saving_tokens=10, min_saving_share=0.0)
FREE_AFTER = "after a break of over {} minutes, when the prompt cache has expired anyway, so it costs nothing extra"


@pytest.mark.parametrize(("ttl", "minutes"), [("1h", 60), ("5m", 5), (None, 5)])
async def test_a_suggestion_names_the_break_it_waits_for(store: Store, ttl: str | None, minutes: int) -> None:
    session = (await send(store, chat(5, ttl))).session_id
    assert session is not None
    await summarize_now(store, session, parse(chat(5, ttl)))

    found = await suggest.suggest(store, session, RULES)
    on_the_command_line = suggest.describe_for_cli(found)
    accepted = await suggest.accept(store, session, 1, at_next_turn=False, rules=RULES)

    assert isinstance(found, Suggestion)
    assert FREE_AFTER.format(minutes) in " ".join(on_the_command_line.split())
    assert FREE_AFTER.format(minutes) in accepted


async def test_a_setting_shorter_than_the_cache_isnt_called_free(store: Store) -> None:
    session = (await send(store, chat(5, "1h"))).session_id
    assert session is not None
    await summarize_now(store, session, parse(chat(5, "1h")))
    rules = SuggestPolicy(100, 10, 0.0, plan_policy=PlanPolicy(idle_apply_seconds=600))

    accepted = await suggest.accept(store, session, 1, at_next_turn=False, rules=rules)

    assert "after a break of over 10 minutes (LIBER_IDLE_APPLY_SECONDS)" in accepted
    assert "costs nothing extra only after 60 minutes, when the prompt cache has expired" in accepted


async def test_the_dashboard_names_the_break_and_the_cache(app: FastAPI, upstream: FakeUpstream) -> None:
    small = {"suggest_keep_tokens": 100, "suggest_min_saving_tokens": 10, "suggest_min_saving_share": 0.0}
    app.state.settings = app.state.settings.model_copy(update=small)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8484") as client:
        await client.post("/v1/messages", json=chat(5, "1h"))
        store: Store = app.state.store
        session = (await store.list_sessions())[0].id
        await summarize_now(store, session, parse(chat(5, "1h")))

        page = await client.get(f"/liber/sessions/{session}")
        accepted = await client.post(
            f"/liber/sessions/{session}/suggestion", data={"when": "idle", "through": "1"}, headers=HX
        )

    assert FREE_AFTER.format(60) in page.text
    assert "written to the 1-hour prompt cache" in page.text
    assert FREE_AFTER.format(60) in accepted.text
