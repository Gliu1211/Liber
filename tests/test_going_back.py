"""Going back when the API rejects a plan (docs/decisions/0027, liber/plan/trial.py).

Every test is a chat through the whole proxy. The stand-in API checks reasoning as the real one does
where that check is enforced: a thinking block is only valid behind exactly the history it was
written after. So "the chat goes on" also shows that the right history was put back.
"""

import asyncio
import hashlib
import html
import json
import logging
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from liber import pipeline
from liber.app import create_app, wait_for_pending_writes
from liber.config import Settings
from liber.model.anthropic import parse
from liber.plan import commands, suggest, trial, versions
from liber.plan.policy import Candidate, PlanPolicy, RecentTurns
from liber.plan.versions import PlanError
from liber.session.store import Store, StoreBusy
from liber.worker.client import ModelClient
from liber.worker.run import Worker
from tests.helpers import FakeModel, FakeUpstream, recorded, summarize_now

LONG = " The details: every step is written out in full, so a summary of them is clearly shorter." * 10
API_SAID = 'messages.0: something about "question 1"'  # an error message can quote the request
RECAP = "The user stepped away and is coming back. Recap in under 40 words."
RULES = suggest.SuggestPolicy(keep_tokens=100, min_saving_tokens=10, min_saving_share=0.0)

Messages = list[dict[str, Any]]
Rule = Callable[[dict[str, Any]], Awaitable[int]]  # the status the API answers a request with


def reject(when: Callable[[dict[str, Any]], bool], status: int = 400) -> Rule:
    async def rule(body: dict[str, Any]) -> int:
        return status if when(body) else 200

    return rule


def summaries(body: dict[str, Any]) -> int:
    return json.dumps(body["messages"]).count("<liber:summary")


def compacted(body: dict[str, Any]) -> bool:
    return summaries(body) > 0


def everything(body: dict[str, Any]) -> bool:
    return True


def bad_image(body: dict[str, Any]) -> bool:
    """A mistake of the client's own, in its newest message."""
    return "bad image" in json.dumps(body["messages"][-1])


ACCEPT = reject(lambda body: False)

AN_ANSWER: dict[str, Any] = {"type": "text", "text": "Answer." + LONG}
A_TOOL_CALL: dict[str, Any] = {"type": "tool_use", "id": "toolu_1", "name": "look", "input": {}}


def seal(messages: Messages) -> str:
    return hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).hexdigest()


def reasoning(messages: Messages) -> int:
    """How many thinking blocks the messages hold."""
    return json.dumps(messages).count('"type": "thinking"')


def misplaced_reasoning(body: dict[str, Any]) -> bool:
    """Is a thinking block behind another history than the one it was written after?"""
    if "block_binding" in body["thinking"]:
        return False  # the opt-in: the API drops such a block instead of rejecting the request
    messages = body["messages"]
    return any(
        block["type"] == "thinking" and block["signature"] != seal(messages[:index])
        for index, message in enumerate(messages)
        if isinstance(message["content"], list)
        for block in message["content"]
    )


@dataclass
class Sent:
    """A request as the API got it."""

    raw: bytes
    body: dict[str, Any]
    headers: dict[str, str]
    status: int


class Chat:
    """A client's side of one chat through the proxy, and the API's."""

    def __init__(self, app: FastAPI, http: httpx.AsyncClient, api: FakeUpstream) -> None:
        self.app, self.http, self.api = app, http, api
        api.handler = self.answer
        self.store: Store = app.state.store
        self.session = ""
        self.messages: Messages = []
        self.settings: dict[str, Any] = {}  # request fields besides the messages
        self.rule = ACCEPT
        self.reply = AN_ANSWER  # what follows the reasoning
        self.model = FakeModel()  # writes the summaries for `make_plan`
        self.asked: list[bytes] = []  # each request as the client sent it
        self.sent: list[Sent] = []

    async def answer(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        status = await self.rule(body)
        if status == 200 and misplaced_reasoning(body):
            status = 400
        self.sent.append(Sent(request.content, body, dict(request.headers), status))
        if status != 200:
            error = {"type": "invalid_request_error" if status == 400 else "api_error", "message": API_SAID}
            return httpx.Response(status, headers={"x-should-retry": "false"}, json={"type": "error", "error": error})
        content = [{"type": "thinking", "thinking": "", "signature": seal(body["messages"])}, self.reply]
        usage = {"input_tokens": 9, "output_tokens": 9}
        return httpx.Response(200, json={"type": "message", "role": "assistant", "content": content, "usage": usage})

    async def post(self, messages: Messages) -> httpx.Response:
        raw = json.dumps({**request(messages), **self.settings}).encode()
        self.asked.append(raw)
        return await self.http.post("/v1/messages", content=raw, headers={"content-type": "application/json"})

    async def ask(self, messages: Messages) -> httpx.Response:
        """Send it as the SDKs do: again while the answer says so, up to three times."""
        for _ in range(3):
            answer = await self.post(messages)
            await wait_for_pending_writes(self.app)
            if answer.headers.get("x-should-retry") != "true":
                break
        return answer

    async def say(self, text: str) -> httpx.Response:
        """The user's next message. A reply joins the chat; a message that failed doesn't."""
        asked = [*self.messages, user(text)]
        answer = await self.ask(asked)
        if answer.status_code == 200:
            self.messages = [*asked, reply_in(answer)]
        return answer

    async def recap(self) -> httpx.Response:
        """Claude Code's side request after a break (ADR 0018): the whole chat plus a prompt. Its
        reply never becomes part of the chat."""
        return await self.ask([*self.messages, user(RECAP)])

    async def make_plan(self, through: int) -> None:
        """`liber plan create --summarize-through`, once the worker has written the summaries."""
        await summarize_now(self.store, self.session, parse(request([*self.messages, user("next")])), model=self.model)
        await commands.create(self.store, self.session, summarize_through=through)

    async def plan(self, through: int) -> None:
        """The same, and `liber plan apply`."""
        await self.make_plan(through)
        await commands.apply(self.store, self.session)

    async def state(self) -> versions.PlanState:
        return await versions.load_state(self.store, self.session)

    async def in_effect(self) -> tuple[int, bool]:
        """(the version in effect, is it still on trial?)"""
        state = await self.state()
        return state.applied.number, state.trial_started is not None

    async def until_on_trial(self, version: int) -> None:
        async def on_trial() -> bool:
            return await self.in_effect() == (version, True)

        await until(on_trial)


async def until(check: Callable[[], Awaitable[bool]]) -> None:
    """Wait for something that happens in another task. A test must fail if it never does, not hang."""
    for _ in range(1000):
        if await check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("waited 10 seconds for something that didn't happen")


def user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text}


def result(content: str) -> dict[str, Any]:
    """What A_TOOL_CALL's tool gave back."""
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": content}]}


def reply_in(answer: httpx.Response) -> dict[str, Any]:
    """The API's answer as a message of the chat."""
    return {"role": "assistant", "content": answer.json()["content"]}


def request(messages: Messages) -> dict[str, Any]:
    return {"model": "claude-opus-5-6", "max_tokens": 999, "thinking": {"type": "adaptive"}, "messages": messages}


@asynccontextmanager
async def proxied(data_dir: Path, model_client: ModelClient | None = None) -> AsyncIterator[Chat]:
    """Liber on this data directory, and an empty chat through it. No worker without a `model_client`."""
    api = FakeUpstream()
    app = create_app(Settings(data_dir=data_dir, upstream_base_url="https://api.test"), api.transport, model_client)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8484") as http,
    ):
        yield Chat(app, http, api)


async def three_questions(chat: Chat) -> None:
    for number in (1, 2, 3):
        await chat.say(f"question {number}" + LONG)
    [session] = await chat.store.list_sessions()
    chat.session = session.id


@pytest.fixture
async def chat(tmp_path: Path) -> AsyncIterator[Chat]:
    """A chat three questions in: messages 0-5, all answered, no plan yet."""
    async with proxied(tmp_path / "liber") as chat:
        await three_questions(chat)
        yield chat


def as_the_client_wrote_it(chat: Chat) -> bool:
    return chat.sent[-1].raw == chat.asked[-1]


def nothing_misplaced(chat: Chat) -> bool:
    """Would the API take the last request with all its reasoning, even without the opt-in?"""
    return not misplaced_reasoning({**chat.sent[-1].body, "thinking": {}})


# --- Rejected: the chat goes on as if the version had never been there ----------------------------


async def test_after_a_rejected_plan_requests_are_the_clients_own_bytes_again(chat: Chat) -> None:
    await chat.plan(through=3)
    chat.rule = reject(compacted)

    await chat.say("question 4")
    await chat.say("question 5")

    assert [sent.status for sent in chat.sent[3:]] == [400, 200, 200]  # one rejection, seen only by the client
    assert [sent.raw for sent in chat.sent[4:]] == chat.asked[4:]
    assert reasoning(chat.sent[-1].body["messages"]) == 4  # none of it lost
    assert await chat.in_effect() == (0, False)


async def test_after_a_rejected_second_plan_requests_are_as_the_first_one_has_them(chat: Chat, tmp_path: Path) -> None:
    async def talk(chat: Chat) -> None:
        await chat.plan(through=1)
        await chat.say("question 4" + LONG)
        await chat.say("question 5" + LONG)

    await talk(chat)
    await chat.plan(through=5)
    chat.rule = reject(lambda body: summaries(body) > 1)
    await chat.say("question 6")
    await chat.say("question 7")

    # The same chat without the second plan shows what should be sent.
    async with proxied(tmp_path / "without") as other:
        await three_questions(other)
        await talk(other)
        await other.say("question 6")
        await other.say("question 7")

    assert [sent.status for sent in chat.sent[5:]] == [400, 200, 200]
    assert [sent.raw for sent in chat.sent[6:]] == [sent.raw for sent in other.sent[5:]]
    assert reasoning(chat.sent[-1].body["messages"]) == 3  # what was written since the first plan
    assert await chat.in_effect() == (1, False)


@pytest.mark.parametrize("from_the_api", [None, "false", "true"])
async def test_the_state_is_back_before_the_client_gets_an_answer_that_says_try_again(
    chat: Chat, from_the_api: str | None
) -> None:
    seen: list[tuple[int, bool]] = []  # the version in effect as the answer's first byte leaves

    async def watched(scope: Any, receive: Any, send: Any) -> None:
        async def sending(message: Any) -> None:
            if message["type"] == "http.response.start":
                seen.append(await chat.in_effect())
            await send(message)

        await chat.app(scope, receive, sending)

    async def rejecting(request: httpx.Request) -> httpx.Response:
        headers = {"X-Should-Retry": from_the_api} if from_the_api else {}
        error = {"type": "invalid_request_error", "message": API_SAID}
        return httpx.Response(400, headers=headers, json={"type": "error", "error": error})

    await chat.plan(through=3)
    chat.api.handler = rejecting
    chat.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=watched), base_url="http://127.0.0.1")
    async with chat.http:
        answer = await chat.post([*chat.messages, user("question 4")])

    assert seen == [(0, False)]
    assert answer.status_code == 400 and answer.json()["error"]["message"] == API_SAID  # the API's own
    assert answer.headers.get_list("x-should-retry") == ["true"]


# --- What says nothing about the version -----------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403, 404, 408, 413, 429, 500, 529])
async def test_any_other_error_leaves_the_version_on_trial(chat: Chat, status: int) -> None:
    await chat.plan(through=3)
    chat.rule = reject(compacted, status)

    failed = await chat.say("question 4")
    after_the_error = await chat.in_effect()
    chat.rule = ACCEPT
    await chat.say("question 4")

    assert failed.status_code == status and failed.headers.get_list("x-should-retry") == ["false"]
    assert after_the_error == (1, True)
    assert compacted(chat.sent[-1].body) and await chat.in_effect() == (1, False)


async def test_a_lost_connection_leaves_the_version_on_trial(chat: Chat) -> None:
    async def unreachable(body: dict[str, Any]) -> int:
        raise httpx.ConnectError("refused")

    await chat.plan(through=3)
    chat.rule = unreachable

    assert (await chat.say("question 4")).status_code == 502
    assert await chat.in_effect() == (1, True)


async def test_once_a_version_is_accepted_a_400_changes_nothing(chat: Chat) -> None:
    await chat.plan(through=3)
    await chat.say("question 4")
    accepted = await chat.in_effect()
    chat.rule = reject(bad_image)

    answer = await chat.say("bad image")
    await chat.say("question 5")

    assert accepted == (1, False) == await chat.in_effect()
    assert answer.status_code == 400 and answer.headers.get_list("x-should-retry") == ["false"]
    assert compacted(chat.sent[-1].body) and chat.sent[-1].status == 200
    assert (await chat.state()).rejected is None


@pytest.mark.parametrize("step", ["what_to_send", "encode_request"])  # before and after the version is chosen
async def test_a_fallback_says_nothing_about_the_version(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    def broken(*args: Any) -> None:
        raise RuntimeError("a bug in Liber")

    await chat.plan(through=3)
    chat.rule = reject(compacted, 529)
    await chat.say("question 4")  # in effect, but not answered yet
    chat.rule = reject(everything)
    with monkeypatch.context() as patched:
        patched.setattr(pipeline, step, broken)
        answer = await chat.say("question 4")

    assert not compacted(chat.sent[-1].body) and answer.headers.get_list("x-should-retry") == ["false"]
    assert await chat.in_effect() == (1, True)


@pytest.mark.parametrize("status", [200, 400])
async def test_a_request_whose_edit_isnt_sent_says_nothing_about_the_version(chat: Chat, status: int) -> None:
    await chat.plan(through=3)
    chat.rule = reject(compacted, 529)
    await chat.say("question 4")
    chat.rule = reject(everything, status)

    # The client doesn't want edits that touch its reasoning, so its own request goes out (ADR 0004).
    chat.settings = {"thinking": {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "error"}}}
    answer = await chat.ask([*chat.messages, user("question 4")])

    assert as_the_client_wrote_it(chat)
    assert answer.status_code == status and answer.headers.get("x-should-retry") != "true"
    assert await chat.in_effect() == (1, True)


@pytest.mark.parametrize("status", [200, 400])
async def test_a_request_the_version_doesnt_fit_says_nothing_about_it(chat: Chat, status: int) -> None:
    await chat.plan(through=3)
    chat.rule = reject(compacted, 529)
    await chat.say("question 4")
    chat.rule = reject(everything, status)

    # The user goes back to the second question: the summarized messages aren't in this request.
    answer = await chat.ask([*chat.messages[:2], user("another second question")])

    assert as_the_client_wrote_it(chat)
    assert answer.status_code == status and answer.headers.get("x-should-retry") != "true"
    assert await chat.in_effect() == (1, True)


@pytest.mark.parametrize("with_an_accepted_plan", [False, True])
async def test_a_branch_the_version_doesnt_fit_goes_on_as_if_it_werent_there(
    chat: Chat, with_an_accepted_plan: bool
) -> None:
    """Otherwise going back would change what the replies on that branch were written after."""
    if with_an_accepted_plan:
        await chat.plan(through=1)
        await chat.say("question 4" + LONG)
    before = await chat.in_effect()
    fork = chat.messages
    await chat.say("question 5" + LONG)
    await chat.say("question 6" + LONG)
    wanted = summaries(chat.sent[-1].body)
    await chat.plan(through=len(fork) + 1)
    chat.rule = reject(lambda body: summaries(body) > wanted, 529)
    await chat.say("question 7")  # the version is in effect, but not answered yet
    first_branch = chat.messages

    # The user goes back past the messages it summarizes, and the chat goes on from there.
    chat.messages = fork
    await chat.say("another question 5")
    second_branch = chat.messages
    on_trial = await chat.in_effect()
    chat.messages = first_branch
    chat.rule = reject(lambda body: summaries(body) > wanted)
    await chat.say("question 7")  # rejected, so Liber goes back
    chat.messages = second_branch
    answer = await chat.say("another question 6")

    assert on_trial == (before[0] + 1, True) and await chat.in_effect() == before
    sent = chat.sent[-1].body
    assert answer.status_code == 200 and summaries(sent) == wanted
    assert reasoning(sent["messages"]) == (2 if with_an_accepted_plan else 4)  # with a plan: since that took effect
    assert not misplaced_reasoning({**sent, "thinking": {}})  # nothing the API would drop


# --- A tool loop goes on the way it began, whatever happens on another branch -----------------------


async def a_loop_begins(chat: Chat, question: str) -> Messages:
    """The model calls a tool. Returns that branch of the chat; `chat.messages` stays where it was."""
    before, chat.reply = chat.messages, A_TOOL_CALL
    await chat.say(question)
    loop, chat.messages, chat.reply = chat.messages, before, AN_ANSWER
    return loop


@pytest.mark.parametrize("status", [200, 400])
async def test_a_loop_the_version_on_trial_doesnt_fit_goes_on_when_the_trial_is_over(chat: Chat, status: int) -> None:
    await chat.plan(through=3)
    chat.rule = reject(compacted, 529)
    await chat.say("question 4")
    first_branch, chat.messages = chat.messages, chat.messages[:2]
    loop = await a_loop_begins(chat, "another question 2")

    chat.messages, chat.rule = first_branch, reject(compacted, status)
    await chat.say("question 4")
    over = await chat.in_effect()
    answer = await chat.ask([*loop, result("found")])

    assert over == ((1, False) if status == 200 else (0, False))
    assert answer.status_code == 200 and as_the_client_wrote_it(chat) and nothing_misplaced(chat)


@pytest.mark.parametrize("status", [200, 400, 529])
async def test_a_version_never_starts_in_the_middle_of_another_branchs_loop(chat: Chat, status: int) -> None:
    loop = await a_loop_begins(chat, "another question 4")
    await chat.plan(through=3)
    chat.rule = reject(compacted, status)
    await chat.say("question 4")
    chat.rule = ACCEPT

    answer = await chat.ask([*loop, result("found")])
    in_the_loop = (answer.status_code, as_the_client_wrote_it(chat), nothing_misplaced(chat))
    chat.messages = [*loop, result("found"), reply_in(answer)]
    answer = await chat.say("another question 5")

    assert in_the_loop == (200, True, True)
    # The loop is over: from here on, this branch uses the version too, if it is in effect.
    assert answer.status_code == 200 and nothing_misplaced(chat)
    assert compacted(chat.sent[-1].body) == (status != 400)


async def test_a_loop_keeps_its_version_when_another_branch_goes_back_to_the_full_chat(chat: Chat) -> None:
    await chat.plan(through=3)
    await chat.say("question 4")
    loop = await a_loop_begins(chat, "question 5")
    await commands.undo(chat.store, chat.session)
    await chat.say("another question 5")

    answer = await chat.ask([*loop, result("found")])

    assert await chat.in_effect() == (0, False)
    assert answer.status_code == 200 and compacted(chat.sent[-1].body) and nothing_misplaced(chat)
    assert reasoning(chat.sent[-1].body["messages"]) == 2  # the answer to question 4, and the tool call


async def test_a_reply_inside_a_loop_from_before_the_version_doesnt_make_it_accepted(chat: Chat) -> None:
    loop = await a_loop_begins(chat, "another question 4")
    await chat.plan(through=3)
    chat.rule = reject(compacted, 529)
    await chat.say("question 4")
    chat.reply = A_TOOL_CALL
    second_call = await chat.ask([*loop, result("found")])  # sent without the version

    chat.reply = AN_ANSWER
    await chat.ask([*loop, result("found"), reply_in(second_call), result("found more")])
    on_trial = await chat.in_effect()
    chat.rule = reject(compacted)
    answer = await chat.say("question 4")

    assert on_trial == (1, True)
    assert answer.status_code == 200 and as_the_client_wrote_it(chat)
    assert await chat.in_effect() == (0, False)


async def test_a_loop_from_before_a_plan_says_nothing_about_the_plans_undo(chat: Chat) -> None:
    """Both are version 0, but the undo leaves out the earlier reasoning and the loop still has it."""
    loop = await a_loop_begins(chat, "another question 4")
    await chat.plan(through=3)
    await chat.say("question 4")
    await commands.undo(chat.store, chat.session)
    chat.rule = reject(lambda body: not compacted(body), 529)
    await chat.say("question 5")

    chat.rule = ACCEPT
    answer = await chat.ask([*loop, result("found")])
    on_trial = await chat.in_effect()
    chat.rule = reject(lambda body: not compacted(body))
    await chat.say("question 5")

    assert answer.status_code == 200 and nothing_misplaced(chat)
    assert on_trial == (0, True)
    assert await chat.in_effect() == (1, False)


async def test_a_loop_keeps_its_summary_if_the_client_drops_a_system_message(chat: Chat) -> None:
    """Such as the tokens left, which Claude Code adds after the user's message."""
    await chat.plan(through=3)
    chat.reply = A_TOOL_CALL
    asked = [*chat.messages, user("question 4")]
    answer = await chat.ask([*asked, {"role": "system", "content": "Tokens left: 9000."}])
    await chat.ask([*asked, reply_in(answer), result("found")])

    sent = chat.sent[-1].body
    assert compacted(sent) and reasoning(sent["messages"]) == 1


async def test_a_loop_doesnt_go_on_with_a_rejected_version_if_its_turn_then_fell_back(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    await chat.plan(through=3)
    chat.reply = A_TOOL_CALL

    async def rule(body: dict[str, Any]) -> int:
        if not compacted(body):
            return 200

        async def busy(*args: Any) -> None:
            monkeypatch.undo()
            raise StoreBusy("the database is locked")

        monkeypatch.setattr(pipeline, "identify", busy)  # when the client tries again
        return 400

    chat.rule = rule
    await chat.say("question 4")
    fell_back = (await recorded(chat.app))[-1].liber_outcome
    answer = await chat.ask([*chat.messages, result("found")])

    assert fell_back == "fallback" and [sent.status for sent in chat.sent[3:]] == [400, 200, 200]
    assert answer.status_code == 200 and as_the_client_wrote_it(chat) and nothing_misplaced(chat)


def test_only_the_latest_turns_are_remembered() -> None:
    turns = RecentTurns(size=2)
    a, b, c = (5, "a"), (5, "b"), (5, "c")  # each turn began with message 5
    turns.remember(a, Candidate(versions.EMPTY, True, 3))
    turns.remember(b, Candidate(versions.EMPTY, True, 3))
    turns.remember(a, Candidate(versions.EMPTY, True, 3))  # its loop goes on
    turns.remember(c, Candidate(versions.EMPTY, True, 6))  # with a system message after message 5

    assert turns.find(b) is None
    # A version takes effect when a turn begins, not again on the loop's next requests.
    assert turns.find(a) == Candidate(versions.EMPTY, False, 3)
    assert turns.find(c) == Candidate(versions.EMPTY, False, 5)


# --- The version's first request isn't answered ----------------------------------------------------


@pytest.mark.parametrize(
    ("kept_messages", "then"),
    [
        (6, [user("question 4\n\nquestion 5")]),  # Claude Code sends the failed message as one with the next
        (4, [user("question 3, asked differently")]),  # or the user goes back in the chat first
        # The failed message again, now with a message from the system: new in the chat, but no reply.
        (6, [user("question 4"), {"role": "system", "content": "Tokens left: 9000."}]),
    ],
)
async def test_a_version_is_rejected_on_a_later_request_than_its_first(
    chat: Chat, kept_messages: int, then: Messages
) -> None:
    await chat.plan(through=3)
    chat.rule = reject(compacted, 529)
    await chat.say("question 4")
    chat.rule = reject(compacted)

    answer = await chat.ask([*chat.messages[:kept_messages], *then])

    assert answer.status_code == 200 and as_the_client_wrote_it(chat)
    assert await chat.in_effect() == (0, False)


async def test_a_recap_can_be_the_first_request_and_be_accepted(chat: Chat) -> None:
    await chat.plan(through=3)
    recap = await chat.recap()
    chat.rule = reject(bad_image)

    await chat.say("bad image")  # for a reason of its own
    answer = await chat.say("question 4")

    assert recap.status_code == answer.status_code == 200
    assert compacted(chat.sent[-1].body) and await chat.in_effect() == (1, False)


async def test_a_recap_can_be_the_first_request_and_be_rejected(chat: Chat) -> None:
    await chat.plan(through=3)
    chat.rule = reject(compacted)

    recap = await chat.recap()
    answer = await chat.say("question 4")

    assert recap.status_code == answer.status_code == 200
    assert as_the_client_wrote_it(chat) and await chat.in_effect() == (0, False)


async def test_a_recap_that_isnt_answered_leaves_the_version_on_trial(chat: Chat) -> None:
    await chat.plan(through=3)
    chat.rule = reject(compacted, 529)
    await chat.recap()
    chat.rule = reject(compacted)

    answer = await chat.say("question 4")

    assert answer.status_code == 200 and as_the_client_wrote_it(chat)
    assert await chat.in_effect() == (0, False)


async def test_replies_from_before_the_version_dont_make_it_accepted(chat: Chat) -> None:
    """Two branches of a chat go on side by side (a fork). The version takes effect on one and isn't
    answered there. The other is longer, and all its replies are older than the version."""
    before_the_fork = list(chat.messages)
    await chat.say("question 4")
    await chat.say("question 5")
    await chat.plan(through=3)
    chat.rule = reject(compacted, 529)
    await chat.ask([*before_the_fork, user("a question in the fork")])
    chat.rule = reject(compacted)

    answer = await chat.say("question 6")

    assert answer.status_code == 200 and as_the_client_wrote_it(chat)
    assert await chat.in_effect() == (0, False)


async def test_another_reply_to_an_earlier_question_doesnt_make_it_accepted(chat: Chat) -> None:
    """Question 3 has two replies, both older than the version. The version takes effect behind one
    of them and isn't answered. Then the chat goes on from the other."""
    thinking, _ = chat.messages[5]["content"]
    other_reply = {"role": "assistant", "content": [thinking, {"type": "text", "text": "Another answer."}]}
    await chat.plan(through=3)
    chat.rule = reject(compacted, 529)
    await chat.say("question 4")
    chat.messages = [*chat.messages[:5], other_reply]
    chat.rule = reject(compacted)

    answer = await chat.say("question 4")

    assert answer.status_code == 200 and as_the_client_wrote_it(chat)
    assert await chat.in_effect() == (0, False)


async def test_an_older_reply_to_a_message_sent_again_doesnt_make_it_accepted(chat: Chat) -> None:
    """The client asks question 4 again, now with the version. That isn't answered, so it keeps the reply it had."""
    await chat.say("question 4")
    await chat.plan(through=3)
    chat.rule = reject(compacted, 529)
    await chat.ask(chat.messages[:-1])
    chat.rule = reject(compacted)

    answer = await chat.say("question 5")

    assert answer.status_code == 200 and as_the_client_wrote_it(chat)
    assert await chat.in_effect() == (0, False)


async def test_a_reply_where_the_version_doesnt_fit_doesnt_make_it_accepted(chat: Chat) -> None:
    await chat.plan(through=3)
    chat.rule = reject(compacted, 529)
    await chat.say("question 4")
    first_branch = chat.messages

    # The user goes back past the summarized messages, and the chat goes on from there without it.
    chat.messages = chat.messages[:2]
    await chat.say("another second question")
    await chat.say("another third question")
    after_a_reply = await chat.in_effect()
    chat.messages = first_branch
    chat.rule = reject(compacted)
    answer = await chat.say("question 4")

    assert after_a_reply == (1, True)
    assert answer.status_code == 200 and as_the_client_wrote_it(chat)
    assert await chat.in_effect() == (0, False)


# --- A database write is lost ----------------------------------------------------------------------


@contextmanager
def locked_from_the_answer_on(chat: Chat, status: int) -> Iterator[None]:
    """Another process takes the database's write lock just before the API answers with `status`."""
    other = sqlite3.connect(chat.app.state.settings.db_path, isolation_level=None)

    async def rule(body: dict[str, Any]) -> int:
        other.execute("BEGIN IMMEDIATE")
        return status

    chat.rule = rule
    try:
        yield
    finally:
        other.rollback()
        other.close()
        chat.rule = ACCEPT


async def test_going_back_waits_for_another_writer_so_the_user_sees_no_error(chat: Chat) -> None:
    """Longer than the rest of the request path does: the message has failed already."""
    await chat.plan(through=3)
    other = sqlite3.connect(chat.app.state.settings.db_path, isolation_level=None)

    async def rule(body: dict[str, Any]) -> int:
        if not compacted(body):
            return 200
        other.execute("BEGIN IMMEDIATE")
        asyncio.get_running_loop().call_later(0.5, other.rollback)
        return 400

    chat.rule = rule
    answer = await chat.say("question 4")
    other.close()

    assert answer.status_code == 200 and as_the_client_wrote_it(chat)
    assert await chat.in_effect() == (0, False)


@pytest.mark.parametrize("then", ["the same message", "another version", "an earlier point in the chat"])
async def test_if_going_back_fails_the_answer_is_passed_on_and_the_next_400_tries_again(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, then: str
) -> None:
    monkeypatch.setattr(trial, "GO_BACK_TIMEOUT_MS", 100)  # so that the test doesn't take 5 seconds
    await chat.plan(through=1)
    with locked_from_the_answer_on(chat, 400):
        answer = await chat.post([*chat.messages, user("question 4")])
    stuck = await chat.in_effect()
    chat.rule = reject(compacted)

    if then == "another version":
        await chat.plan(through=3)
    if then == "an earlier point in the chat":
        chat.messages = chat.messages[:4]
    goes_on = await chat.say("question 4")

    assert answer.status_code == 400 and answer.headers.get_list("x-should-retry") == ["false"]
    assert stuck == (1, True)
    assert goes_on.status_code == 200 and as_the_client_wrote_it(chat)
    assert await chat.in_effect() == (0, False)


async def test_an_acceptance_that_couldnt_be_noted_is_noted_with_the_requests_record(chat: Chat) -> None:
    await chat.plan(through=3)
    with locked_from_the_answer_on(chat, 200):
        answer = await chat.post([*chat.messages, user("question 4")])
        meanwhile = await chat.in_effect()
    await wait_for_pending_writes(chat.app)

    assert answer.status_code == 200  # the client got its reply
    assert meanwhile == (1, True)
    assert await chat.in_effect() == (1, False)


@pytest.fixture
def no_note(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """Acceptances can't be noted, neither at first nor with the request's record (until `undo`)."""

    def locked(*args: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patched:
        patched.setattr(trial, "accept", locked)
        yield patched


@pytest.mark.parametrize("sent_with_it", [[], [{"role": "system", "content": "Tokens left: 9000."}]])
async def test_if_both_notes_are_lost_the_reply_in_the_chat_is_the_sign(
    chat: Chat, no_note: pytest.MonkeyPatch, sent_with_it: Messages
) -> None:
    await chat.plan(through=3)
    asked = [*chat.messages, user("question 4")]
    chat.messages = [*asked, reply_in(await chat.ask([*asked, *sent_with_it]))]  # a system message isn't kept
    lost = await chat.in_effect()
    no_note.undo()
    chat.rule = reject(bad_image)

    answer = await chat.say("bad image")  # going back now would leave reasoning that no longer fits
    await chat.say("question 5")

    assert lost == (1, True)
    assert answer.headers.get_list("x-should-retry") == ["false"]
    assert compacted(chat.sent[-1].body) and chat.sent[-1].status == 200
    assert await chat.in_effect() == (1, False)


async def test_if_both_notes_are_lost_a_tool_call_in_the_chat_is_the_sign(
    chat: Chat, no_note: pytest.MonkeyPatch
) -> None:
    await chat.plan(through=3)
    chat.reply = A_TOOL_CALL
    await chat.say("question 4")
    no_note.undo()
    chat.rule = reject(bad_image)

    failed = await chat.ask([*chat.messages, result("bad image")])  # in the middle of the tool loop
    answer = await chat.ask([*chat.messages, result("a good one")])

    assert failed.status_code == 400 and failed.headers.get_list("x-should-retry") == ["false"]
    assert answer.status_code == 200 and compacted(chat.sent[-1].body)
    assert not misplaced_reasoning({**chat.sent[-1].body, "thinking": {}})
    assert await chat.in_effect() == (1, False)


async def test_if_both_notes_are_lost_a_rejected_second_version_goes_back_to_the_first(
    chat: Chat, no_note: pytest.MonkeyPatch
) -> None:
    await chat.plan(through=1)
    await chat.say("question 4" + LONG)
    no_note.undo()
    await chat.plan(through=3)
    chat.rule = reject(lambda body: summaries(body) > 1)

    answer = await chat.say("question 5")

    assert answer.status_code == 200 and summaries(chat.sent[-1].body) == 1
    assert reasoning(chat.sent[-1].body["messages"]) == 1  # the reply to question 4, written with the first
    assert await chat.in_effect() == (1, False)


async def test_after_one_lost_note_going_back_in_the_chat_is_safe(chat: Chat) -> None:
    await chat.plan(through=3)
    with locked_from_the_answer_on(chat, 200):
        answer = await chat.post([*chat.messages, user("question 4")])
    await wait_for_pending_writes(chat.app)
    branch = [*chat.messages, user("question 4"), reply_in(answer)]
    chat.rule = reject(bad_image)

    await chat.ask([*chat.messages, user("bad image")])  # question 4 is edited: no reply in this request
    chat.messages = branch
    back = await chat.say("question 5")

    assert back.status_code == 200 and await chat.in_effect() == (1, False)


# --- More than one version -------------------------------------------------------------------------


@pytest.mark.parametrize("with_an_accepted_plan", [False, True])
async def test_a_second_version_before_the_first_got_an_answer_goes_back_past_both(
    chat: Chat, with_an_accepted_plan: bool
) -> None:
    if with_an_accepted_plan:
        await chat.plan(through=1)
        await chat.say("question 4" + LONG)
        await chat.say("question 5" + LONG)
    before = await chat.in_effect()
    wanted = summaries(chat.sent[-1].body)
    chat.rule = reject(lambda body: summaries(body) > wanted, 529)
    await chat.plan(through=3)
    await chat.say("next question")
    await chat.plan(through=5)
    chat.rule = reject(lambda body: summaries(body) > wanted)

    answer = await chat.say("next question")

    assert answer.status_code == 200 and summaries(chat.sent[-1].body) == wanted
    assert await chat.in_effect() == before
    assert (await chat.state()).rejected == before[0] + 2


async def test_a_version_accepted_late_is_where_the_next_ones_rejection_goes_back_to(chat: Chat) -> None:
    """The first version's request is still waiting for its answer when a second one takes effect."""
    held = asyncio.Event()

    async def slow_with_one_summary(body: dict[str, Any]) -> int:
        if summaries(body) == 1:
            await held.wait()
        return 200

    await chat.plan(through=1)
    chat.rule = slow_with_one_summary
    first = asyncio.create_task(chat.post([*chat.messages, user("question 4")]))
    await chat.until_on_trial(1)
    await chat.plan(through=3)
    second_held = asyncio.Event()

    async def reject_two(body: dict[str, Any]) -> int:
        await second_held.wait()
        return 400

    chat.rule = reject_two
    second = asyncio.create_task(chat.post([*chat.messages, user("question 4, again")]))
    await chat.until_on_trial(2)

    held.set()
    accepted = await first
    second_held.set()
    rejected = await second

    # The first one's reply may be in the chat, so its requests go on as they were.
    chat.rule = ACCEPT
    chat.messages += [user("question 4"), reply_in(accepted)]
    answer = await chat.say("question 5")

    assert (accepted.status_code, rejected.status_code) == (200, 400)
    assert await chat.in_effect() == (1, False)
    assert answer.status_code == 200 and summaries(chat.sent[-1].body) == 1
    assert reasoning(chat.sent[-1].body["messages"]) == 1


@pytest.mark.parametrize("status", [200, 400])
async def test_a_late_answer_for_a_version_accepted_long_ago_changes_nothing(
    chat: Chat, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    """One of the first version's requests is answered only when a third version is on trial."""
    held = asyncio.Event()

    async def rule(body: dict[str, Any]) -> int:
        if "slow question" in json.dumps(body["messages"][-1]):
            await held.wait()
            return status
        return 529 if summaries(body) > 2 else 200

    chat.rule = rule
    await chat.plan(through=1)
    slow = asyncio.create_task(chat.post([*chat.messages, user("slow question")]))
    await chat.until_on_trial(1)
    for through in (3, 5):  # accepted: version 1 with question 4, version 2 with question 5
        await chat.say("another question" + LONG)
        await chat.plan(through)
    await chat.say("question 6")
    on_trial = await chat.in_effect()
    held.set()
    late = await slow
    chat.rule = reject(lambda body: summaries(body) > 2)
    logged = caplog.text
    answer = await chat.say("question 6")

    assert on_trial == (3, True)
    assert late.status_code == status and '"plan_rejected"' not in logged
    assert [record.plan_version for record in await recorded(chat.app) if record.plan_rejected] == [3]
    # Back to the last version the API accepted, not to the one it answered last.
    assert answer.status_code == 200 and summaries(chat.sent[-1].body) == 2
    assert await chat.in_effect() == (2, False)


async def test_no_try_again_if_the_same_request_would_go_out_just_like_before(chat: Chat) -> None:
    """A slow request on another branch: its version has been accepted since, and the next one doesn't fit it."""
    held = asyncio.Event()

    async def rule(body: dict[str, Any]) -> int:
        if bad_image(body):
            await held.wait()
            return 400
        return 529 if summaries(body) > 1 else 200

    await chat.plan(through=1)
    chat.rule = rule
    fork = chat.messages
    slow = asyncio.create_task(chat.ask([*fork, user("bad image")]))
    await chat.until_on_trial(1)
    await chat.say("question 4" + LONG)
    await chat.say("question 5" + LONG)
    await chat.plan(through=len(fork) + 1)
    await chat.say("question 6")
    on_trial = await chat.in_effect()
    held.set()
    answer = await slow

    assert on_trial == (2, True) and await chat.in_effect() == (2, True)
    assert answer.status_code == 400 and answer.headers.get_list("x-should-retry") == ["false"]
    assert [summaries(sent.body) for sent in chat.sent if bad_image(sent.body)] == [1]


@pytest.mark.parametrize("meanwhile", ["undo", "a new plan"])
async def test_a_version_made_during_the_trial_is_dropped_with_it(chat: Chat, meanwhile: str) -> None:
    await chat.plan(through=1)

    async def rule(body: dict[str, Any]) -> int:
        if not compacted(body):
            return 200
        if meanwhile == "undo":
            await commands.undo(chat.store, chat.session)
        else:
            await chat.plan(through=3)
        return 400

    chat.rule = rule
    await chat.say("question 4")
    state = await chat.state()

    assert [sent.status for sent in chat.sent[3:]] == [400, 200] and as_the_client_wrote_it(chat)
    assert (state.applied.number, state.pending, state.apply_requested) == (0, None, False)


@pytest.mark.parametrize("to_version", [0, 1])
async def test_a_rejected_undo_leaves_the_chat_on_its_plan(chat: Chat, to_version: int) -> None:
    for through in (1, 3)[: to_version + 1]:
        await chat.plan(through)
        await chat.say("another question" + LONG)
    plans = summaries(chat.sent[-1].body)
    await commands.undo(chat.store, chat.session)
    chat.rule = reject(lambda body: summaries(body) < plans)  # e.g. too long without the summary

    answer = await chat.say("question 6")
    await chat.say("question 7")

    assert answer.status_code == 200 and summaries(chat.sent[-1].body) == plans
    assert reasoning(chat.sent[-1].body["messages"]) == 2  # the undo would have left out all of it
    assert await chat.in_effect() == (to_version + 1, False)
    assert (await chat.state()).rejected == to_version


async def test_after_undoing_a_version_without_an_answer_a_400_is_no_reason_to_try_again(
    chat: Chat, caplog: pytest.LogCaptureFixture
) -> None:
    """The undo leads to the version that was kept. It stays in effect, so the same request can't work."""
    await chat.plan(through=1)
    await chat.say("question 4" + LONG)
    await chat.plan(through=3)
    chat.rule = reject(lambda body: summaries(body) > 1, 529)
    await chat.say("question 5")
    await commands.undo(chat.store, chat.session)
    chat.rule = reject(everything)

    answer = await chat.say("question 5")
    tries = [sent.status for sent in chat.sent[5:]]
    seen = await what_the_user_sees(chat)
    chat.rule = ACCEPT
    await chat.say("question 5")

    assert tries == [400] and answer.headers.get_list("x-should-retry") == ["false"]
    assert '"plan_rejected"' not in caplog.text
    assert not any("rejected" in text for text in seen)  # the chat shows the error itself
    # As before the second version: the reasoning since the first one is back.
    assert summaries(chat.sent[-1].body) == 1 and reasoning(chat.sent[-1].body["messages"]) == 1
    assert await chat.in_effect() == (1, False)


# --- Two requests at once ---------------------------------------------------------------------------


async def at_once(chat: Chat, *statuses: int) -> list[httpx.Response]:
    """The version's first request twice at once. The API answers one, then the other."""
    gates = [asyncio.Event() for _ in statuses]
    arrived = 0

    async def rule(body: dict[str, Any]) -> int:
        nonlocal arrived
        mine = arrived
        arrived += 1
        await gates[mine].wait()
        return statuses[mine]

    chat.rule = rule
    waiting = {asyncio.create_task(chat.post([*chat.messages, user("question 4")])) for _ in statuses}

    async def both_arrived() -> bool:
        return arrived == len(statuses)

    await until(both_arrived)
    answers = []
    for gate in gates:
        gate.set()
        done, waiting = await asyncio.wait(waiting, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        answers += [task.result() for task in done]
    await wait_for_pending_writes(chat.app)
    chat.rule = ACCEPT
    return answers


async def test_two_at_once_both_rejected(chat: Chat) -> None:
    await chat.plan(through=3)

    answers = await at_once(chat, 400, 400)

    assert [answer.headers["x-should-retry"] for answer in answers] == ["true", "true"]
    assert await chat.in_effect() == (0, False)


@pytest.mark.parametrize("statuses", [(200, 400), (400, 200)])
async def test_two_at_once_and_one_is_accepted(
    chat: Chat, statuses: tuple[int, int], caplog: pytest.LogCaptureFixture
) -> None:
    await chat.plan(through=3)

    answers = await at_once(chat, *statuses)
    [accepted] = [answer for answer in answers if answer.status_code == 200]
    [rejected] = [answer for answer in answers if answer.status_code == 400]
    # The accepted one's reply is in the chat, and was written after the summary.
    chat.messages += [user("question 4"), reply_in(accepted)]
    answer = await chat.say("question 5")

    # Only while the version is out of effect does the same request have a chance.
    assert rejected.headers.get_list("x-should-retry") == ["false" if statuses[0] == 200 else "true"]
    assert answer.status_code == 200 and compacted(chat.sent[-1].body)
    assert reasoning(chat.sent[-1].body["messages"]) == 1
    assert await chat.in_effect() == (1, False) and (await chat.state()).rejected is None
    assert "going_back_failed" not in caplog.text  # staying is no failure


async def test_two_at_once_both_prepared_before_the_version_is_in_effect(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    both_prepared = asyncio.Barrier(2)
    promote = versions.promote_pending

    async def together(*args: Any) -> bool:
        await both_prepared.wait()
        return await promote(*args)

    await chat.plan(through=3)
    monkeypatch.setattr(versions, "promote_pending", together)
    await at_once(chat, 200, 200)

    assert [compacted(sent.body) for sent in chat.sent[3:]] == [True, True]
    assert await chat.in_effect() == (1, False)


async def test_two_at_once_on_two_branches_and_the_version_comes_back_for_the_accepted_one(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It took effect on the message that was then rejected, so its place in the chat changes too."""
    shorter = chat.messages[:4]
    both_prepared, both_sent = asyncio.Barrier(2), asyncio.Barrier(2)
    in_effect = asyncio.Event()
    promote = versions.promote_pending

    async def the_longer_one_first(store: Store, session: str, version: int, turn: tuple[int, str], *args: Any) -> bool:
        await both_prepared.wait()
        if turn[0] == len(shorter) + 1:
            await in_effect.wait()
        used = await promote(store, session, version, turn, *args)
        in_effect.set()
        return used

    async def went_back() -> bool:
        return await chat.in_effect() == (0, False)

    async def rule(body: dict[str, Any]) -> int:
        await both_sent.wait()
        if body["messages"][-1] == user("question 4"):
            return 400
        await until(went_back)
        return 200

    await chat.plan(through=1)
    monkeypatch.setattr(versions, "promote_pending", the_longer_one_first)
    chat.rule = rule
    rejected, accepted = await asyncio.gather(
        chat.post([*chat.messages, user("question 4")]), chat.post([*shorter, user("another question")])
    )
    await wait_for_pending_writes(chat.app)
    chat.rule = ACCEPT
    chat.messages = [*shorter, user("another question"), reply_in(accepted)]
    await chat.say("question 5")

    assert (rejected.status_code, accepted.status_code) == (400, 200)
    assert await chat.in_effect() == (1, False)
    assert compacted(chat.sent[-1].body) and nothing_misplaced(chat)
    assert reasoning(chat.sent[-1].body["messages"]) == 1  # the accepted reply's


@pytest.mark.parametrize("statuses", [(200, 400), (400, 200)])
async def test_two_at_once_after_undoing_a_version_without_an_answer(chat: Chat, statuses: tuple[int, int]) -> None:
    await chat.plan(through=3)
    chat.rule = reject(compacted, 529)
    await chat.say("question 4")
    await commands.undo(chat.store, chat.session)

    answers = await at_once(chat, *statuses)
    [accepted] = [answer for answer in answers if answer.status_code == 200]
    # Its reply is in the chat, and was written without the earlier reasoning, as after any undo.
    chat.messages += [user("question 4"), reply_in(accepted)]
    answer = await chat.say("question 5")

    assert answer.status_code == 200 and reasoning(chat.sent[-1].body["messages"]) == 1
    assert await chat.in_effect() == (0, False)


@pytest.mark.parametrize("with_an_accepted_plan", [False, True])
async def test_if_another_plan_is_made_while_a_request_is_prepared_the_version_in_effect_is_used(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, with_an_accepted_plan: bool
) -> None:
    """The version the request was going to use is no longer the pending one, so it can't take effect."""
    if with_an_accepted_plan:
        await chat.plan(through=1)
        await chat.say("question 4" + LONG)
    before = await chat.in_effect()
    promote = versions.promote_pending

    async def a_moment_too_late(*args: Any) -> bool:
        monkeypatch.undo()
        await commands.create(chat.store, chat.session, summarize_through=5)
        return await promote(*args)

    await chat.plan(through=3)
    monkeypatch.setattr(versions, "promote_pending", a_moment_too_late)
    sent = []
    for number in (5, 6):
        answer = await chat.say(f"question {number}")
        assert answer.status_code == 200 and nothing_misplaced(chat)
        sent.append(summaries(chat.sent[-1].body) if with_an_accepted_plan else as_the_client_wrote_it(chat))

    assert sent == ([1, 1] if with_an_accepted_plan else [True, True])
    record = (await recorded(chat.app))[-2]  # the first of the two
    assert (record.liber_outcome, record.plan_version) == (
        ("rendered", 1) if with_an_accepted_plan else ("passthrough", None)
    )
    assert record.edit_skipped == f"plan version {before[0] + 1} not used: replaced or rejected in the meantime"
    state = await chat.state()
    assert await chat.in_effect() == before
    assert state.pending is not None and state.pending.number == before[0] + 2


async def test_a_version_that_is_rejected_while_a_request_is_prepared_isnt_used(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pending version, which was built on it, is gone then as well."""
    await chat.plan(through=1)
    chat.rule = reject(compacted, 529)
    await chat.say("question 4")  # no answer, so version 1 is still on trial
    await chat.plan(through=3)
    promote = versions.promote_pending

    async def a_moment_too_late(*args: Any) -> bool:
        monkeypatch.undo()
        state = await chat.state()
        # The answer to another request.
        await trial.note_rejected(chat.store, trial.Trial(chat.session, 1, state.activated_at, state.activated_hash))
        return await promote(*args)

    monkeypatch.setattr(versions, "promote_pending", a_moment_too_late)
    chat.rule = ACCEPT
    await chat.say("question 5")

    assert as_the_client_wrote_it(chat)
    assert await chat.in_effect() == (0, False)


# --- Liber doesn't make the same plan again ---------------------------------------------------------


async def test_no_suggestion_after_a_rejected_plan_until_another_version_takes_effect(chat: Chat) -> None:
    await chat.plan(through=1)
    offered = await suggest.suggest(chat.store, chat.session, RULES)
    chat.rule = reject(compacted)
    await chat.say("question 4" + LONG)

    refused = await suggest.suggest(chat.store, chat.session, RULES)
    with pytest.raises(PlanError, match="the API rejected plan version 1"):  # e.g. from a page left open
        await suggest.accept(chat.store, chat.session, 3, at_next_turn=True, rules=RULES)
    chat.rule = ACCEPT
    await chat.plan(through=1)  # by hand
    await chat.say("question 5" + LONG)
    await chat.say("question 6" + LONG)
    await summarize_now(chat.store, chat.session, parse(request(chat.messages)))
    again = await suggest.suggest(chat.store, chat.session, RULES)

    assert isinstance(offered, suggest.NoSuggestion) and "pending" in offered.reason
    assert isinstance(refused, suggest.NoSuggestion) and "the API rejected plan version 1" in refused.reason
    assert (await chat.state()).applied.number == 2
    assert isinstance(again, suggest.Suggestion), again.reason


async def test_auto_apply_doesnt_repeat_a_rejected_plan(chat: Chat) -> None:
    rules = suggest.SuggestPolicy(
        keep_tokens=100, min_saving_tokens=10, min_saving_share=0.0, plan_policy=PlanPolicy(context_threshold=0.0)
    )
    worker = Worker(chat.store, FakeModel(), "claude-haiku-5-5", auto_apply=rules)
    await summarize_now(chat.store, chat.session, parse(request([*chat.messages, user("next")])))
    await worker.apply_suggestion(chat.session)
    made = await chat.state()
    chat.rule = reject(compacted)
    await chat.say("question 4")

    await worker.apply_suggestion(chat.session)

    assert made.pending is not None and made.apply_requested
    assert (await chat.state()).pending is None


async def test_a_rejected_undo_doesnt_stop_suggestions(chat: Chat) -> None:
    await chat.plan(through=1)
    await chat.say("question 4" + LONG)
    await commands.undo(chat.store, chat.session)
    chat.rule = reject(lambda body: not compacted(body))
    await chat.say("question 5" + LONG)
    await summarize_now(chat.store, chat.session, parse(request(chat.messages)))

    found = await suggest.suggest(chat.store, chat.session, RULES)

    assert (await chat.state()).rejected == 0
    assert isinstance(found, suggest.Suggestion), found.reason


# --- What the user sees -----------------------------------------------------------------------------


async def what_the_user_sees(chat: Chat) -> tuple[str, str]:
    """`liber plan show` and the chat's dashboard page, as text."""
    page = await chat.http.get(f"/liber/sessions/{chat.session}")
    return await commands.show(chat.store, chat.session), html.unescape(page.text)


@pytest.mark.parametrize("record_bodies", [True, False])
async def test_show_and_the_dashboard_say_what_happened_until_another_version_takes_effect(
    chat: Chat, record_bodies: bool
) -> None:
    chat.app.state.settings.record_bodies = record_bodies
    await chat.plan(through=3)
    chat.rule = reject(compacted)
    await chat.say("question 4" + LONG)
    rejected = await what_the_user_sees(chat)
    chat.rule = ACCEPT
    await chat.plan(through=3)
    planned = await what_the_user_sees(chat)
    await chat.say("question 5")
    in_effect = await what_the_user_sees(chat)

    for text in (*rejected, *planned):
        assert "The API rejected plan version 1, so this chat went back to version 0 (no plan)." in text
        assert (API_SAID in text) == record_bodies
    for text in in_effect:
        assert "rejected" not in text


async def test_show_and_the_dashboard_tell_a_rejected_undo_apart(chat: Chat) -> None:
    await chat.plan(through=1)
    await chat.say("question 4" + LONG)
    await chat.plan(through=3)
    await chat.say("question 5" + LONG)
    await commands.undo(chat.store, chat.session)
    chat.rule = reject(lambda body: summaries(body) < 2)
    await chat.say("question 6")

    for text in await what_the_user_sees(chat):
        assert "The API rejected the undo to version 1, so this chat is still on version 2." in text


async def rejected_by_count(request: httpx.Request) -> httpx.Response:
    """A rejection whose message says how many summaries the request holds."""
    message = f"no, with {summaries(json.loads(request.content))} summaries"
    error = {"type": "invalid_request_error", "message": message}
    return httpx.Response(400, json={"type": "error", "error": error})


async def test_show_and_the_dashboard_quote_the_error_of_the_version_that_was_rejected(chat: Chat) -> None:
    await chat.plan(through=1)
    await chat.say("question 4" + LONG)
    await chat.plan(through=3)
    chat.api.handler = rejected_by_count
    await chat.post([*chat.messages, user("question 5")])  # version 2 is rejected
    await wait_for_pending_writes(chat.app)
    plan_rejected = await what_the_user_sees(chat)
    await commands.undo(chat.store, chat.session)
    await chat.post([*chat.messages, user("question 5")])  # and then the undo to version 0
    await wait_for_pending_writes(chat.app)
    undo_rejected = await what_the_user_sees(chat)

    for text in plan_rejected:
        assert "The API's message: no, with 2 summaries" in text
    for text in undo_rejected:
        assert "The API's message: no, with 0 summaries" in text


async def test_an_older_versions_late_rejection_isnt_quoted_for_a_newer_one(chat: Chat) -> None:
    """The first version's request waits for its answer. Meanwhile the second one is rejected."""
    held = asyncio.Event()

    async def first_one_late(request: httpx.Request) -> httpx.Response:
        if summaries(json.loads(request.content)) == 1:
            await held.wait()
        return await rejected_by_count(request)

    await chat.plan(through=1)
    chat.api.handler = first_one_late
    first = asyncio.create_task(chat.post([*chat.messages, user("question 4")]))
    await chat.until_on_trial(1)
    await chat.plan(through=3)
    await chat.post([*chat.messages, user("question 4, again")])
    held.set()
    late = await first
    await wait_for_pending_writes(chat.app)

    assert late.headers.get_list("x-should-retry") == ["true"]  # the version is out of effect
    for text in await what_the_user_sees(chat):
        assert "The API rejected plan version 2, so this chat went back to version 0 (no plan)." in text
        assert "The API's message: no, with 2 summaries" in text


async def test_show_and_the_dashboard_dont_quote_an_older_error(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    """The second rejected request couldn't be recorded, so only the first one's error is there."""
    await chat.plan(through=1)
    chat.rule = reject(compacted)
    await chat.say("question 4")
    await chat.plan(through=3)
    monkeypatch.setattr("liber.app.spawn_write", lambda *args: None)
    await chat.say("question 5")

    for text in await what_the_user_sees(chat):
        assert "The API rejected plan version 2" in text and "The API's message" not in text


@pytest.mark.parametrize(
    ("body", "quoted"),
    [
        (b'{"type": "error", "error": {"message": "one\\n two\\u001b[2J"}}', "The API's message: one two[2J"),
        (b"<html>400 Bad Request</html>", None),  # a gateway's own error page
        (b'["error"]', None),
        (b'{"type": "error", "error": "bad request"}', None),
        (b'{"type": "error", "error": {"message": null}}', None),
        (b"[" * 100_000, None),
        (b"", None),
    ],
)
async def test_the_apis_message_is_shown_on_one_line_and_only_if_there_is_one(
    chat: Chat, body: bytes, quoted: str | None
) -> None:
    async def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, headers={"content-type": "application/json"}, content=body)

    await chat.plan(through=3)
    chat.api.handler = answer
    await chat.post([*chat.messages, user("question 4")])
    await wait_for_pending_writes(chat.app)

    shown, page = await what_the_user_sees(chat)

    assert "The API rejected plan version 1" in shown and "The API rejected plan version 1" in page
    lines = [line.strip() for line in shown.splitlines() if "The API's message" in line]
    assert lines == ([quoted] if quoted else [])


@pytest.mark.parametrize("record_bodies", [True, False])
async def test_the_log_warns_but_never_has_the_apis_message(
    chat: Chat, caplog: pytest.LogCaptureFixture, record_bodies: bool
) -> None:
    caplog.set_level(logging.DEBUG)
    chat.app.state.settings.record_bodies = record_bodies
    await chat.plan(through=3)
    chat.rule = reject(compacted)
    await chat.say("question 4")

    lines = [record.getMessage() for record in caplog.records]
    [warning] = [json.loads(line) for line in lines if '"plan_rejected"' in line]
    assert (warning["level"], warning["session_id"]) == ("warning", chat.session)
    assert (warning["plan_version"], warning["now_on"]) == (1, 0)
    assert not any("something about" in line for line in lines)


# --- A database from before this --------------------------------------------------------------------


async def test_in_an_older_database_a_version_in_effect_counts_as_accepted(tmp_path: Path) -> None:
    async with proxied(tmp_path / "liber") as chat:
        await three_questions(chat)
        await chat.plan(through=3)
        await chat.say("question 4")
    with sqlite3.connect(tmp_path / "liber" / "liber.db") as older:
        for column in ("trial_started", "kept_version", "kept_activated_at", "kept_activated_hash", "rejected_version"):
            older.execute(f"ALTER TABLE plans DROP COLUMN {column}")
        older.execute("ALTER TABLE requests DROP COLUMN plan_rejected")

    async with proxied(tmp_path / "liber") as upgraded:
        upgraded.session, upgraded.messages = chat.session, chat.messages
        upgraded.rule = reject(bad_image)
        answer = await upgraded.say("bad image")
        await upgraded.say("question 5")

        assert answer.headers.get_list("x-should-retry") == ["false"]
        assert compacted(upgraded.sent[-1].body) and upgraded.sent[-1].status == 200
        assert await upgraded.in_effect() == (1, False)
