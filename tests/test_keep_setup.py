"""The client's setup (CLAUDE.md, its system messages) survives a summary (docs/decisions/0025).

The chats are made up, in the shape Claude Code sends (the ADR's table). Everything is offline.
"""

import copy
import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text

from liber import consult, pipeline
from liber.dashboard import views
from liber.model.anthropic import RecentRequests, parse
from liber.model.items import Operation, OperationKind, Plan, Setup
from liber.model.setup import setup_of_blocks
from liber.model.validate import validate
from liber.plan import commands, cost, suggest, versions
from liber.plan.apply import PlanNotApplicable, apply_plan, setup_ids
from liber.plan.versions import PlanError
from liber.session import names
from liber.session.store import Store
from tests.helpers import FakeUpstream, recorded, summarize_now

Message = dict[str, Any]
FILLER = " - a sentence of ordinary conversation that a summary can say in far fewer words." * 20


def reminder(body: str) -> str:
    return f"<system-reminder>\n{body}\n</system-reminder>\n"


CLAUDE_MD = reminder("Contents of CLAUDE.md: always answer in French. You MUST follow this.")
ATTRIBUTION = reminder("End commit messages with a Co-Authored-By line.")
NEW_CLAUDE_MD = reminder("Contents of CLAUDE.md: always answer in Spanish.")
SETUP = "Environment: linux. Skills: none. Tools you can load: liber_recall, web_search."
TOOL_CHANGE = "No longer available: web_search."
COUNT = "<total_tokens>90000 tokens left</total_tokens>"
HIGH, LOW = {"effort": "high"}, {"effort": "low"}


def block(content: str, **extra: Any) -> dict[str, Any]:
    return {"type": "text", "text": content, **extra}


def user(*texts: str) -> Message:
    return {"role": "user", "content": [block(t) for t in texts]}


def system(content: Any, **extra: Any) -> Message:
    return {"role": "system", "content": content, **extra}


def answer(n: int) -> Message:
    return {"role": "assistant", "content": f"answer {n}" + FILLER}


def question(n: int) -> str:
    return f"question {n}" + FILLER


CALL = {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "ls", "input": {}}]}
RESULT = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}

CHAT = [
    user(CLAUDE_MD, ATTRIBUTION, question(0)),  # 0
    system(SETUP, output_config=HIGH),  # 1
    answer(0),  # 2
    user(NEW_CLAUDE_MD, question(1)),  # 3
    system([block(TOOL_CHANGE)]),  # 4
    answer(1),  # 5
    user(question(2)),  # 6
    answer(2),  # 7
    user("question 3"),  # 8
]


def request(messages: list[Message]) -> dict[str, Any]:
    return {"model": "claude-opus-5-6", "max_tokens": 1000, "messages": messages}


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    store = Store(tmp_path / "liber.db")
    await store.create_tables()
    yield store
    await store.close()


async def send(store: Store, messages: list[Message]) -> pipeline.Prepared:
    return await pipeline.prepare(store, json.dumps(request(messages)).encode(), RecentRequests())


async def a_session(store: Store, messages: list[Message]) -> str:
    prepared = await send(store, messages)
    assert prepared.session_id is not None and prepared.parsed is not None
    await summarize_now(store, prepared.session_id, prepared.parsed)
    return prepared.session_id


async def compacted(store: Store, messages: list[Message], *through: int, **options: Any) -> str:
    """A session of `messages` with a summary through each given message, applied on its last turn."""
    session = await a_session(store, messages)
    for last in through:
        await commands.create(store, session, summarize_through=last, **options)
    await commands.apply(store, session)
    return session


async def sent(store: Store, messages: list[Message]) -> list[Message]:
    """What goes upstream for `messages`, which must be an edited, valid request."""
    prepared = await send(store, messages)
    assert (prepared.outcome, prepared.violations, prepared.edit_skipped) == ("rendered", [], None)
    rendered: list[Message] = json.loads(prepared.body)["messages"]
    assert validate(request(rendered), original=request(messages)) == []
    return rendered


def texts(message: Message) -> list[str]:
    """The message's texts, each frozen block shortened to F1, F2..."""
    found = []
    for part in message["content"]:
        frozen = part["text"].startswith("<liber:summary block=")
        found.append("F" + part["text"].split('"')[1] if frozen else part["text"])
    return found


def item_id(messages: list[Message], msg_index: int, block_index: int = 0) -> str:
    items = parse(request(messages)).items
    return next(i.id for i in items if (i.msg_index, i.block_index) == (msg_index, block_index))


def summary(first: int, last: int, number: int = 1, keep: bool = True) -> Operation:
    """A summary of CHAT's messages first..last, with (or as before ADR 0025, without) its setup."""
    return summary_of(CHAT, first, last, number, keep)


def summary_of(messages: list[Message], first: int, last: int, number: int = 1, keep: bool = True) -> Operation:
    parsed = parse(request(messages))
    return Operation(
        kind=OperationKind.SUMMARIZE,
        item_ids=tuple(i.id for i in parsed.items if first <= i.msg_index <= last),
        summary=f'<liber:summary block="{number}">short</liber:summary>',
        setup_item_ids=setup_ids(parsed, first, last) if keep else None,
    )


def rendered(messages: list[Message], *operations: Operation) -> list[Message]:
    return apply_plan(parse(request(copy.deepcopy(messages))), Plan(operations=operations))


# --- What counts as setup ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (user(CLAUDE_MD, "hello"), ["reminder", "no"]),
        (user("hello " + CLAUDE_MD), ["no"]),
        (user(CLAUDE_MD + "and then " + ATTRIBUTION), ["no"]),  # other text between two reminders
        (user(reminder("Never print </system-reminder> alone.")), ["reminder"]),
        (user(reminder("a rule that quotes <system-reminder>x</system-reminder> tags")), ["reminder"]),
        # Haiku 4.5 and Opus 4.7: everything is a reminder in the user message, a new count each turn too
        (user(reminder(SETUP), reminder(COUNT), CLAUDE_MD, "hello"), ["reminder", "no", "reminder", "no"]),
        ({"role": "user", "content": [*RESULT["content"], block(CLAUDE_MD)]}, ["no", "no"]),  # about that step
        ({"role": "assistant", "content": [block(CLAUDE_MD)]}, ["no"]),
        (system([block(SETUP), {"type": "tool_addition", "tool": {}}]), ["system", "system"]),
        (system([block(COUNT)]), ["no"]),
        (system([block(reminder(COUNT))]), ["no"]),  # how Claude Code writes it on Sonnet 5
        (system([block(reminder(SETUP))]), ["system"]),  # and its setup there
        (system([block(COUNT)], output_config=LOW), ["system"]),  # not only a count
        (system([block(SETUP), block(COUNT)]), ["system", "system"]),
        (system([block(SETUP)], clear_at="next_user_message"), ["no"]),
        (system([block(SETUP)], clear_at="never"), ["system"]),  # the API's default
        (system([block(SETUP)], future_field=1), ["unknown_field"]),
        (system([block("")], output_config=LOW), ["no"]),
    ],
)
def test_what_counts_as_setup(message: Message, expected: list[str]) -> None:
    assert setup_of_blocks(message, message["content"]) == [Setup(value) for value in expected]


# --- The layout ------------------------------------------------------------------------------------


async def test_the_setup_survives_a_first_and_a_second_summary_in_order(store: Store) -> None:
    session = await compacted(store, CHAT, 2)
    first = await sent(store, CHAT)
    await commands.create(store, session, summarize_through=5)
    await commands.apply(store, session)
    second = await sent(store, CHAT)

    assert texts(first[0]) == [CLAUDE_MD, ATTRIBUTION, "F1", NEW_CLAUDE_MD, question(1)]
    assert first[1] == {"role": "system", "content": [block(SETUP), block(TOOL_CHANGE)], "output_config": HIGH}
    assert first[2:] == CHAT[5:]
    assert texts(second[0]) == [CLAUDE_MD, ATTRIBUTION, "F1", NEW_CLAUDE_MD, "F2", question(2)]
    assert second[1] == first[1] and second[2:] == CHAT[7:]
    assert second[0]["content"][:3] == first[0]["content"][:3]  # the cached prefix keeps its bytes (D5)


async def test_the_merged_message_stays_through_the_turns_tool_loop(store: Store) -> None:
    # The first live turn is the one in progress, and has its own system message.
    turn = [*CHAT[:8], user("question 3"), system("New skill: deploy.", output_config=LOW)]
    await compacted(store, turn, 7)
    opening = await sent(store, turn)
    mid_loop = await sent(store, [*turn, CALL, RESULT])

    assert len(opening) == 2
    assert opening[1]["content"] == [block(SETUP), block(TOOL_CHANGE), block("New skill: deploy.")]
    assert opening[1]["output_config"] == LOW  # the turn's own is the newest
    assert mid_loop == [*opening, CALL, RESULT]


async def test_a_chat_whose_setup_is_all_reminders_keeps_it_without_the_old_counts(store: Store) -> None:
    # Claude Code on Haiku 4.5 and Opus 4.7: no system messages, and a new token count every turn.
    count = reminder(COUNT)
    first = user(reminder(SETUP), count, CLAUDE_MD, question(0))
    chat = [first, answer(0), user(count, question(1)), answer(1), user(count, "question 2")]
    await compacted(store, chat, 3)
    opening = await sent(store, chat)
    mid_loop = await sent(store, [*chat, CALL, RESULT])

    assert [texts(m) for m in opening] == [[reminder(SETUP), CLAUDE_MD, "F1", count, "question 2"]]
    assert mid_loop == [*opening, CALL, RESULT]


def test_token_counts_and_cleared_messages_are_left_out_and_the_newest_effort_wins() -> None:
    chat = copy.deepcopy(CHAT)
    chat[1] = system(COUNT)
    chat[4] = system([block("only for this turn")], clear_at="next_user_message", output_config={"effort": "max"})
    chat.insert(3, system([], output_config=LOW))  # effort-only: no item names it

    result = rendered(chat, summary_of(chat, 0, 6))

    assert result[1] == {"role": "system", "content": [], "output_config": LOW}
    assert validate(request(result), original=request(chat)) == []


def test_the_newest_of_two_settings_in_the_summary_wins() -> None:
    chat = copy.deepcopy(CHAT)
    chat[4]["output_config"] = LOW  # after message 1's HIGH; the live turn has none

    assert rendered(chat, summary_of(chat, 0, 5))[1]["output_config"] == LOW


async def test_a_token_count_on_the_live_turn_stays_that_turns_own(store: Store) -> None:
    # Opus 4.8 and Sonnet 5: nearly every user message has one after it, tool results included.
    turn = [*CHAT[:8], user("question 3"), system([block(COUNT, cache_control={"type": "ephemeral"})])]
    await compacted(store, turn, 7)
    opening = await sent(store, turn)
    later = [*turn[:-1], system(COUNT), CALL, RESULT, system(COUNT)]
    mid_loop = await sent(store, later)

    assert texts(opening[1]) == texts(mid_loop[1]) == [SETUP, TOOL_CHANGE, COUNT]
    assert mid_loop[0] == opening[0] and mid_loop[2:] == [CALL, RESULT, system(COUNT)]


def test_an_effort_only_message_on_the_live_turn_joins_without_an_empty_block() -> None:
    for content in ("", []):
        chat = [*CHAT[:4], system(content, output_config=LOW), *CHAT[5:]]
        result = rendered(chat, summary_of(chat, 0, 2))

        assert result[1] == {"role": "system", "content": [block(SETUP)], "output_config": LOW}


def test_the_bytes_do_not_depend_on_how_the_client_writes_system_messages() -> None:
    as_blocks = copy.deepcopy(CHAT)
    as_blocks[1]["content"] = [block(SETUP, cache_control={"type": "ephemeral"})]
    as_blocks[0]["content"][0]["cache_control"] = {"type": "ephemeral"}
    as_string = copy.deepcopy(CHAT)
    as_string[4]["content"] = TOOL_CHANGE
    plan = summary(0, 2)

    expected = json.dumps(rendered(CHAT, plan))

    assert json.dumps(rendered(as_blocks, plan)) == expected == json.dumps(rendered(as_string, plan))


async def test_later_requests_start_with_the_earlier_ones_bytes(store: Store) -> None:
    await compacted(store, CHAT, 5)
    before = await sent(store, CHAT)
    after = await sent(store, [*CHAT, answer(3), user("question 4")])

    assert after[: len(before)] == before


def test_the_client_messages_are_never_edited() -> None:
    parsed = parse(request(copy.deepcopy(CHAT)))
    apply_plan(parsed, Plan(operations=(summary(0, 2),)))
    assert parsed.original["messages"] == CHAT


# --- What the user takes out ---------------------------------------------------------------------------


@pytest.mark.parametrize("edit", ["delete", "offload"])
@pytest.mark.parametrize("before", [True, False], ids=["an earlier version", "the same command"])
async def test_setup_the_user_removed_is_not_kept(store: Store, edit: str, before: bool) -> None:
    chat = copy.deepcopy(CHAT)
    chat[0]["content"][0]["text"] = reminder("a very long CLAUDE.md" + FILLER)
    session = await a_session(store, chat)
    removed: dict[str, Any] = {edit: (item_id(chat, 0, 0),)}
    if before:
        await commands.create(store, session, **removed)
        removed = {}
    await commands.create(store, session, summarize_through=2, **removed)
    await commands.apply(store, session)

    result = await sent(store, chat)

    assert texts(result[0])[:2] == [ATTRIBUTION, "F1"]


@pytest.mark.parametrize("before", [True, False], ids=["an earlier version", "the same command"])
@pytest.mark.parametrize(("deleted", "kept_system"), [(1, [TOOL_CHANGE]), (4, [SETUP]), (2, [SETUP, TOOL_CHANGE])])
async def test_deleting_a_whole_message_keeps_the_other_setup(
    store: Store, deleted: int, kept_system: list[str], before: bool
) -> None:
    # A system message is one block, so deleting it empties the message. While live, that drops the
    # whole exchange (§4); it must not cost the user CLAUDE.md once a summary covers it.
    session = await a_session(store, CHAT)
    removed: dict[str, Any] = {"delete": (item_id(CHAT, deleted),)}
    if before:
        await commands.create(store, session, **removed)
        removed = {}
    await commands.create(store, session, summarize_through=5, **removed)
    await commands.apply(store, session)

    result = await sent(store, CHAT)

    assert texts(result[0]) == [CLAUDE_MD, ATTRIBUTION, NEW_CLAUDE_MD, "F1", question(2)]
    assert texts(result[1]) == kept_system


async def test_a_deleted_first_live_exchange_does_not_lose_the_kept_setup(store: Store) -> None:
    session = await compacted(store, CHAT, 2)
    await commands.create(store, session, delete=(item_id(CHAT, 5),))
    await commands.apply(store, session)

    result = await sent(store, CHAT)

    assert texts(result[0]) == [CLAUDE_MD, ATTRIBUTION, "F1", question(2)]
    assert result[1] == {"role": "system", "content": [block(SETUP)], "output_config": HIGH}
    assert result[2:] == CHAT[7:]


async def test_a_pin_on_kept_setup_is_ignored_with_a_note(app: FastAPI, client: httpx.AsyncClient) -> None:
    store = app.state.store
    await client.post("/v1/messages", content=json.dumps(request(CHAT)).encode())
    [record] = await recorded(app)
    assert record.session_id is not None
    await summarize_now(store, record.session_id, parse(request(CHAT)))
    rules, answer_0 = item_id(CHAT, 0, 0), item_id(CHAT, 2)

    created = await commands.create(store, record.session_id, summarize_through=5, pin=(rules, answer_0))
    later = await commands.create(store, record.session_id, summarize_through=7, pin=(rules,))  # kept by the first

    state = await versions.load_state(store, record.session_id)
    assert state.pending is not None
    assert f"Not pinned, because the client's setup is kept as it is anyway: {rules}." in created
    assert rules in later and answer_0 not in created
    assert [op.pinned_item_ids for op in state.pending.plan.operations] == [(answer_0,), ()]


async def test_undo_gives_back_the_clients_own_messages(store: Store) -> None:
    session = await compacted(store, CHAT, 5)
    await sent(store, CHAT)
    await commands.undo(store, session)

    prepared = await send(store, CHAT)

    assert json.loads(prepared.body)["messages"] == CHAT


# --- Versions and databases from before --------------------------------------------------------------


def test_a_version_made_before_this_renders_as_it_did() -> None:
    old = summary(0, 5, keep=False)
    stored = json.loads(old.model_dump_json())
    del stored["setup_item_ids"]  # as an older Liber stored it

    result = rendered(CHAT, Operation.model_validate(stored))

    frozen = block(old.summary or "")
    assert result == [{"role": "user", "content": [frozen, block(question(2))]}, *CHAT[7:]]


def test_a_new_version_with_nothing_to_keep_adds_no_message() -> None:
    chat = [user(question(0)), answer(0), user("question 1"), system([block("x")], future_field=1)]
    operation = summary_of(chat, 0, 1)

    result = rendered(chat, operation)

    assert operation.setup_item_ids == ()
    assert len(result) == 2 and result[1] == chat[3]
    assert Operation.model_validate_json(operation.model_dump_json()).setup_item_ids == ()  # not None


def test_a_setting_alone_is_kept_by_a_new_version_only() -> None:
    chat = [user(question(0)), system([], output_config=LOW), answer(0), user("question 1")]
    new, old = summary_of(chat, 0, 2), summary_of(chat, 0, 2, keep=False)

    assert new.setup_item_ids == ()
    assert rendered(chat, new)[1:] == [system([], output_config=LOW)]
    assert len(rendered(chat, old)) == 1


async def test_the_next_summary_restores_an_older_ones_setup_once(store: Store) -> None:
    session = await a_session(store, CHAT)
    await versions.create(store, session, (summary(0, 2, keep=False),))
    await versions.apply(store, session)
    before = await sent(store, CHAT)
    await commands.create(store, session, summarize_through=5)
    await commands.create(store, session, summarize_through=7)
    await commands.apply(store, session)

    result = await sent(store, CHAT)

    assert before[1] == CHAT[4]  # the old version keeps none, and no effort either
    assert texts(result[0]) == ["F1", CLAUDE_MD, ATTRIBUTION, NEW_CLAUDE_MD, "F2", "F3", "question 3"]
    assert result[1] == {"role": "system", "content": [block(SETUP), block(TOOL_CHANGE)], "output_config": HIGH}


async def test_a_database_without_the_column_is_filled_in_after_the_next_request(tmp_path: Path) -> None:
    store = Store(tmp_path / "liber.db")
    await store.create_tables()
    session = await a_session(store, CHAT)
    await store.close()
    with sqlite3.connect(tmp_path / "liber.db") as connection:
        connection.execute("ALTER TABLE items DROP COLUMN setup")

    from liber.app import create_app
    from liber.config import Settings

    upstream = FakeUpstream()
    app = create_app(
        Settings(data_dir=tmp_path, upstream_base_url="https://upstream.test"), upstream_transport=upstream.transport
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://liber.test") as client:
            with pytest.raises(PlanError, match="Send a message in the chat"):
                await commands.create(app.state.store, session, summarize_through=2)

            await client.post("/v1/messages", content=json.dumps(request(CHAT[:4])).encode())  # an older point
            await recorded(app)
            partly = {i.msg_index: i.setup for i in await app.state.store.list_items(session)}
            await client.post("/v1/messages", content=json.dumps(request(CHAT)).encode())
            await recorded(app)

            assert partly[1] == "system" and partly[4] is None and session in app.state.setup_filled
            assert None not in {i.setup for i in await app.state.store.list_items(session)}
            await commands.create(app.state.store, session, summarize_through=2)


async def test_a_failure_to_fill_in_the_rows_never_reaches_the_client(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: Any) -> bool:
        raise RuntimeError("no")

    monkeypatch.setattr("liber.app.fill_setup", broken)
    response = await client.post("/v1/messages", content=json.dumps(request(CHAT)).encode())

    assert response.status_code == 200 and len(await recorded(app)) == 1


# --- Fields that can't be merged ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "why"),
    [({"clear_at": "next_user_message"}, "clear_at"), ({"future_field": 1}, "a field Liber doesn't know")],
)
async def test_a_live_system_message_that_cant_be_merged_skips_the_plan(
    store: Store, extra: dict[str, Any], why: str
) -> None:
    chat = [*CHAT[:8], user("question 3"), system("for now", **extra)]
    await compacted(store, chat, 7)

    prepared = await send(store, chat)

    assert prepared.outcome == "passthrough" and json.loads(prepared.body)["messages"] == chat
    assert prepared.edit_skipped is not None and why in prepared.edit_skipped


async def test_show_names_a_system_message_left_out_for_an_unknown_field(store: Store) -> None:
    chat = copy.deepcopy(CHAT)
    chat[4]["future_field"] = 1
    session = await compacted(store, chat, 5)

    shown = await commands.show(store, session)

    assert "not kept, for a field Liber doesn't know: system message(s) 4" in shown
    assert (await sent(store, chat))[1]["content"] == [block(SETUP)]


def test_setup_from_after_the_summary_does_not_fit() -> None:
    later = summary(0, 2).model_copy(update={"setup_item_ids": (item_id(CHAT, 4),)})
    with pytest.raises(PlanNotApplicable, match="up to its end"):
        rendered(CHAT, later)


# --- Counted and shown -----------------------------------------------------------------------------------


async def test_a_summary_that_no_longer_saves_anything_once_the_setup_is_counted_is_refused(store: Store) -> None:
    chat = [user(CLAUDE_MD, "hi"), system(SETUP + FILLER), {"role": "assistant", "content": "hello"}, *CHAT[3:]]
    session = await a_session(store, chat)

    with pytest.raises(PlanError, match=r"setup .* is kept and counted too"):
        await commands.create(store, session, summarize_through=2)


async def test_the_kept_setup_is_counted_and_shown_with_its_size(store: Store) -> None:
    session = await a_session(store, CHAT)
    items = parse(request(CHAT)).items
    kept = sum(i.tokens for i in items if (i.msg_index, i.block_index) in {(0, 0), (0, 1), (1, 0)})
    line = f"keeping the client's setup (CLAUDE.md, system messages): 3 item(s), about {kept:,} tokens"
    found = await suggest.suggest(store, session, suggest.SuggestPolicy(900, 50, 0.0))
    await commands.create(store, session, summarize_through=2)
    view = await commands.session_view(store, session)
    assert view.state.pending is not None and view.estimate is not None

    [operation] = view.state.pending.plan.operations
    rest = sum(i.tokens for i in items if i.msg_index > 2)
    assert view.estimate.tokens_after == rest + kept + cost.frozen_tokens(view.state.pending.plan)
    assert line in await commands.show(store, session)
    assert any(line in described for _, _, lines in views.plan_lines(view) for described in lines)
    rows = {row.id: row for row in views.item_rows(view)}
    assert rows[item_id(CHAT, 0, 0)].pending == "kept as setup (v1)"
    assert rows[item_id(CHAT, 0, 2)].pending == "summarized (v1)"
    assert isinstance(found, suggest.Suggestion) and found.last == 2 and operation.setup_item_ids is not None
    assert f"It's {line}." in suggest.describe(found)


def test_a_minor_compaction_reprocesses_the_system_text_but_not_the_reminders() -> None:
    items = parse(request(CHAT)).items
    applied, pending = Plan(operations=(summary(0, 2),)), Plan(operations=(summary(0, 2), summary(3, 5, 2)))

    estimate = cost.estimate(items, applied, pending, None)

    reminders = sum(i.tokens for i in items if (i.msg_index, i.block_index) in {(0, 0), (0, 1)})
    assert estimate.reprocessed_tokens == estimate.tokens_after - cost.frozen_tokens(applied) - reminders


def test_a_delete_after_the_summary_changes_neither_the_kept_setup_nor_its_count() -> None:
    items = list(parse(request(CHAT)).items)
    delete = Operation(kind=OperationKind.DELETE, item_ids=(item_id(CHAT, 0, 0),))
    with_delete = Plan(operations=(summary(0, 2), delete))

    assert rendered(CHAT, *with_delete.operations) == rendered(CHAT, summary(0, 2))
    assert cost.rendered_tokens(items, with_delete, set()) == cost.rendered_tokens(
        items, Plan(operations=(summary(0, 2),)), set()
    )
    assert views.what_plan_does(with_delete, 2)[item_id(CHAT, 0, 0)] == "kept as setup (v2)"


# --- Consults (ADR 0024) -----------------------------------------------------------------------------------


async def test_a_consults_question_can_be_the_first_live_message(
    app: FastAPI, client: httpx.AsyncClient, upstream: FakeUpstream
) -> None:
    store = app.state.store
    reply = {
        "type": "message",
        "role": "assistant",
        "stop_reason": "end_turn",
        "content": [block("answer 3")],
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }

    async def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=reply)

    upstream.handler = respond
    await client.post("/v1/messages", content=json.dumps(request(CHAT)).encode())
    [record] = await recorded(app)
    assert record.session_id is not None
    # Everything is summarized, so only the consult's question is live.
    whole = [*CHAT, {"role": "assistant", "content": reply["content"]}, user("next")]
    await versions.create(store, record.session_id, (summary_of(whole, 0, 9),))
    await store.run(lambda db: db.execute(text("UPDATE plans SET applied_version = 1, pending_version = NULL")))
    await names.set_name(store, record.session_id, "the-chat")

    built = await consult.build(store, "the-chat", "What are the rules?", None)

    assert isinstance(built, consult.Consult)
    messages = built.body["messages"]
    assert [m["role"] for m in messages] == ["user", "system"]
    assert texts(messages[0])[:4] == [CLAUDE_MD, ATTRIBUTION, NEW_CLAUDE_MD, "F1"]
    assert "What are the rules?" in texts(messages[0])[4]
    assert validate(built.body) == []
