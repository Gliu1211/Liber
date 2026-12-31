"""Three cases that had no test yet (docs/decisions/0032, "Reliability tests"):

- a call of the background worker that never gets an answer (ARCHITECTURE.md §9);
- five compactions in a row (§2, D5);
- Liber stops and starts again in the middle of a chat (§8: its plans are in the database).

Liber did the right thing in all three before these tests were written. They keep it that way.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from anthropic import DefaultAsyncHttpxClient

from liber.plan import commands
from liber.worker.client import AnthropicModelClient, ModelUnavailable
from liber.worker.summarize import SUMMARY_SCHEMA
from tests.test_going_back import (
    A_TOOL_CALL,
    ACCEPT,
    AN_ANSWER,
    LONG,
    Chat,
    Sent,
    everything,
    nothing_misplaced,
    proxied,
    reasoning,
    reject,
    reply_in,
    result,
    summaries,
    until,
    user,
)

# --- The chat: questions, with the setup that Claude Code sends ---------------------------------------


def question(number: int) -> str:
    return f"question {number}" + LONG


def reminder(number: int) -> str:
    return f"<system-reminder>Reminder {number}.</system-reminder>"


def instruction(number: int) -> str:
    return f"Instruction {number}."


async def ask_with_setup(chat: Chat, number: int) -> None:
    """An exchange of three messages. Claude Code sends its setup in two ways (ADR 0025): as reminders in
    the user's message, and as system messages after it."""
    texts = [{"type": "text", "text": text} for text in (reminder(number), question(number))]
    asked = [*chat.messages, {"role": "user", "content": texts}, {"role": "system", "content": instruction(number)}]
    chat.messages = [*asked, reply_in(await chat.ask(asked))]


async def three_questions(chat: Chat) -> None:
    for number in (1, 2, 3):
        await ask_with_setup(chat, number)
    [session] = await chat.store.list_sessions()
    chat.session = session.id


# --- A call of the worker that never gets an answer --------------------------------------------------


@asynccontextmanager
async def silent_server() -> AsyncIterator[tuple[str, list[str]]]:
    """A server on this machine that takes every call and never answers: its address, and the calls so far.

    A real connection, because the fake ones in the other tests have no time limits.
    """
    calls: list[str] = []

    async def take(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        calls.append((await reader.readline()).decode().strip())
        await reader.read()  # returns when the caller hangs up
        writer.close()

    server = await asyncio.start_server(take, "127.0.0.1", 0)
    async with server:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", calls


def model_at(address: str, timeout_seconds: float) -> AnthropicModelClient:
    # trust_env=False: never through a proxy that the environment names.
    http = DefaultAsyncHttpxClient(trust_env=False)
    return AnthropicModelClient("test-key", address, timeout_seconds, http)


async def test_a_call_that_gets_no_answer_in_time_is_worth_another_try() -> None:
    async with asyncio.timeout(10), silent_server() as (address, calls):
        client = model_at(address, timeout_seconds=0.3)
        with pytest.raises(ModelUnavailable):
            await client.count_tokens("claude-opus-5-6", [user("question 1")], [])
        with pytest.raises(ModelUnavailable):
            await client.structured("claude-haiku-5-5", "the instructions", "an exchange", SUMMARY_SCHEMA, 512)
        await client.aclose()

    # Each went out once: when to try again is the worker's decision (with_retries), not also the SDK's.
    assert calls == ["POST /v1/messages/count_tokens HTTP/1.1", "POST /v1/messages HTTP/1.1"]


async def test_a_call_without_an_answer_holds_up_neither_the_chat_nor_a_stop(tmp_path: Path) -> None:
    async with (
        asyncio.timeout(10) as limit,  # for the chat and the stop, while the call itself may take 60 seconds
        silent_server() as (address, calls),
        proxied(tmp_path / "liber", model_at(address, timeout_seconds=60)) as chat,
    ):
        await three_questions(chat)

        async def the_worker_waits() -> bool:
            return len(calls) == 1

        await until(the_worker_waits)
        await chat.say("question 4")

    # Asked here, because the limit's own error can get lost: while it stops, Liber ignores being cancelled.
    assert not limit.expired()
    assert [sent.status for sent in chat.sent] == [200, 200, 200, 200]
    assert [sent.raw for sent in chat.sent] == chat.asked  # nothing is summarized yet, so nothing is changed


# --- Five compactions in a row -----------------------------------------------------------------------


def which_question(call: dict[str, Any]) -> dict[str, str]:
    """The summary model's reply for an exchange: which question it was about."""
    return {"topic": "the chat", "summary": "answered " + re.findall(r"question \d+", call["prompt"])[0]}


async def test_five_compactions_in_a_row_lose_nothing_and_only_add_to_the_end(tmp_path: Path) -> None:
    async with proxied(tmp_path / "liber") as chat:
        chat.model.reply = which_question
        await three_questions(chat)

        up_to_the_newest_block = ""
        for compactions in range(1, 6):
            # Messages 0-2 are the first exchange, 3-5 the second. Each compaction takes the oldest one left.
            await chat.plan(through=3 * compactions - 1)
            newest = 2 * compactions + 3
            await ask_with_setup(chat, newest - 1)  # the plan takes effect here
            await ask_with_setup(chat, newest)  # and the chat goes on

            sent, raw = chat.sent[-1], chat.sent[-1].raw.decode()
            # Each exchange is there once: the first ones as a block with their own summary, the others in full.
            blocks = re.findall(r"msgs (\d+-\d+).*?answered question (\d+)", raw)
            assert blocks == [(f"{3 * n - 3}-{3 * n - 1}", str(n)) for n in range(1, compactions + 1)]
            assert raw.count("answered question") == compactions
            in_full = [raw.count(question(n)) for n in range(1, newest + 1)]
            assert in_full == [0] * compactions + [1] * (newest - compactions)
            # All the setup stays, each part once.
            assert [raw.count(reminder(n)) for n in range(1, newest + 1)] == [1] * newest
            assert [raw.count(instruction(n)) for n in range(1, newest + 1)] == [1] * newest
            # So does the reasoning since the compaction, and it still fits what comes before it.
            assert reasoning(sent.body["messages"]) == 1 and nothing_misplaced(chat) and sent.status == 200
            # Up to the end of the last block, not one byte changes: the prompt cache still has all that (D5).
            assert raw.startswith(up_to_the_newest_block)
            up_to_the_newest_block = raw[: raw.rindex("</liber:summary>")]

        assert await chat.in_effect() == (5, False)


# --- Liber stops and starts again in the middle of a chat ---------------------------------------------


async def a_tool_call(chat: Chat) -> None:
    chat.reply = A_TOOL_CALL
    await chat.say("question 4")
    chat.reply = AN_ANSWER


async def its_result(chat: Chat) -> None:
    asked = [*chat.messages, result("found")]
    chat.messages = [*asked, reply_in(await chat.ask(asked))]


async def no_answer(chat: Chat) -> None:
    chat.rule = reject(everything, 529)
    await chat.say("question 6")
    chat.rule = ACCEPT


async def rejected(chat: Chat) -> None:
    chat.rule = reject(lambda body: summaries(body) == 2)
    await chat.say("question 6")
    chat.rule = ACCEPT


# One chat, step by step, with what the API gets in each: (summaries, blocks of reasoning) for every request.
STEPS: list[tuple[Callable[[Chat], Awaitable[Any]], list[tuple[int, int]]]] = [
    (three_questions, [(0, 0), (0, 1), (0, 2)]),
    (lambda chat: chat.plan(through=2), []),  # waits for the next question
    (a_tool_call, [(1, 0)]),  # takes effect
    (its_result, [(1, 1)]),  # the middle of a tool loop
    (lambda chat: chat.make_plan(through=5), []),  # a second version, which nobody has applied yet
    (lambda chat: chat.say("question 5"), [(1, 2)]),
    (lambda chat: commands.apply(chat.store, chat.session), []),
    (no_answer, [(2, 0)]),  # in effect, but on trial (ADR 0027): the API hasn't accepted it yet
    (rejected, [(2, 0), (1, 3)]),  # back to the first version, and the client asks once more
    (lambda chat: commands.undo(chat.store, chat.session), []),
    (lambda chat: chat.say("question 7"), [(0, 0)]),  # no plan any more
    (lambda chat: chat.say("question 8"), [(0, 1)]),
]


async def all_that_is_sent(folder: Path, restart: str | None = None) -> list[Sent]:
    """What the API gets in that chat. `restart`: Liber is "shut down" or "killed" before each step, and starts again.

    That's a new Liber in the same Python process. So it misses what only a new process changes: a module's
    variables would be lost, and a set of strings would have another order.
    """
    async with AsyncExitStack() as running:  # every Liber that is still open; it closes them at the end
        chat = await running.enter_async_context(proxied(folder))
        for step, _ in STEPS:
            if restart == "shut down":
                await running.aclose()
            if restart:
                # "killed": the one before is still open, so nothing that Liber does when it stops has happened.
                before, chat = chat, await running.enter_async_context(proxied(folder))
                chat.messages, chat.session, chat.sent = before.messages, before.session, before.sent
            await step(chat)
    return chat.sent


@pytest.mark.parametrize("restart", ["shut down", "killed"])
async def test_a_restart_changes_nothing_that_is_sent(tmp_path: Path, restart: str) -> None:
    """Some things Liber keeps in memory only, such as how each turn began. No request may depend on them.

    One known case does, and isn't here: during a tool loop, another branch of the chat changes what is in
    effect (a version takes effect there, or the API accepts or rejects one), and Liber restarts before the
    loop ends (ADR 0027, "A tool loop goes on the way it began").
    """
    expected = await all_that_is_sent(tmp_path / "one")

    # Without this, both chats could also be the same because no plan ever took effect.
    held = [(summaries(sent.body), reasoning(sent.body["messages"])) for sent in expected]
    assert held == [request for _, requests in STEPS for request in requests]

    assert await all_that_is_sent(tmp_path / "two", restart) == expected
