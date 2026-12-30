"""What a whole chat costs with prompt caching, with Liber and without (ARCHITECTURE.md §12,
docs/decisions/0030 step 1).

    uv run python -m liber.evals.cost                            # on Opus 5.6
    uv run python -m liber.evals.cost --model claude-sonnet-5-6
    uv run python -m liber.evals.cost --closed-in-breaks         # see IDLE_COMPACTS_FROM
    uv run python -m liber.evals.cost --live                     # costs money: the check in cost_check.py

Why it exists: Liber sends fewer tokens (Tier 2), but fewer tokens don't have to cost less. With prompt
caching, nearly all of a chat is read from the cache for a fraction of the input price. A plan changes the
history, so what follows the system prompt is saved again, for more than the input price. This plays
scripted chats and adds up what they cost. It's free: nothing leaves this process.

    ScriptedClient    plays Claude Code and its user: sends the whole chat with every request
      -> Liber        the real app, with a throwaway database (not in the two ways without it)
      -> StandInApi   answers what the script says, and charges by the caching rules (prompt_cache.py)

Each chat is played in four ways (ADR 0030): without compaction; with the client's own; with Liber, where
the user accepts every suggestion as soon as there is one and it takes effect after the next break; and with
Liber applying its suggestion itself once the chat is past its threshold. With Liber, the client still
compacts if the chat gets that far.

What the numbers are not:
- Real chats. The scripts are plain on purpose, and what they assume is below, in one place. Another size
  here or there moves a result by a few percent, so results that close to each other are as good as equal.
- Complete. Claude Code also sends small requests of its own, like a recap when the user is away. They would
  cost a little more in a chat that isn't kept short.
- Checked. The caching rules are the documented ones; `--live` compares them with real requests (step 2 of the
  ADR). Until that has passed, the report also says what adding a plan would cost if one open question goes the
  wrong way (`if_the_setting_resets_the_cache`).
- A comparison of the work. The model does the same in all four ways here. Whether it still finds what it
  needs is Tier 2's question. Whether it needs more requests or more reasoning after a plan isn't known, so
  the report says how much more it could reason before a saving is gone (`extra_reasoning`).

Any failure on the way (a fallback, a missing summary) ends the run: the bill would be for something else.
"""

import argparse
import asyncio
import json
import sys
import tempfile
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ProcessPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from itertools import pairwise
from multiprocessing import get_context
from pathlib import Path
from typing import Any, Protocol

import httpx
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.orm import Session

from liber.app import create_app, create_worker, wait_for_pending_writes
from liber.config import DEFAULT_PRICING, PRICING_DATE, ModelPrice, Rates, Settings
from liber.evals.prompt_cache import CacheUse, PromptCache, about_tokens, as_blocks, text_of
from liber.evals.replay import encode_like_a_client
from liber.model.cache_lifetime import FIVE_MINUTES, ONE_HOUR
from liber.plan import suggest
from liber.plan.cost import price_for
from liber.plan.policy import context_window, plan_policy, threshold_for
from liber.session.store import BranchRecord

Block = dict[str, Any]
Message = dict[str, Any]

MINUTE = 60
HOUR = 60 * MINUTE

# --- What the scripts assume ------------------------------------------------------------------------------
# Sizes are in tokens, times in seconds.

SECONDS_PER_REQUEST = 10
SECONDS_TO_TYPE = 20  # from an answer to the next question, if there's no break

# Claude Code, by its docs (https://code.claude.com/docs/en/model-config and /prompt-caching, read on
# 2026-12-29) and by what version 2.1.358 sent to a stand-in API:
COMPACTS_AT = 367_000  # the latest request with its reply; on models with a 1M context window
# If it's left open in a break, it compacts a chat that is kept for an hour before that hour is over.
IDLE_COMPACTS_FROM = 200_000
IDLE_COMPACTS_AFTER = 55 * MINUTE
COMPACT_INSTRUCTION = 1500
COMPACT_SUMMARY = 6000  # not documented: a guess for a chat this long
CLAUDE_MD = 2000  # sent in the first message, and again after a compaction
ENVIRONMENT = 3000  # the same, as a system message: the folder, the skills, ...

LIBER_SUMMARY = 150  # one turn's summary: "at most 120 words" (worker/summarize.py)


@dataclass(frozen=True)
class Chat:
    """What the user and the model do in a scripted chat."""

    name: str
    turns: int
    calls: int  # tool calls per turn, one after the other, so a turn has one request more than that
    breaks: dict[int, int] = field(default_factory=dict)  # turn -> the break before it
    question: int = 60
    result: int = 1200  # what a tool call returns
    reply: int = 300  # the answer at the end of a turn
    thinking: int = 250  # the reasoning in every reply
    fixed: int = 40_000  # system prompt and tools (about 11,000 in Claude Code without plugins or MCP servers)
    left_open: bool = True  # in the breaks, so Claude Code can compact the chat there


CHATS = (
    Chat("short", turns=10, calls=5),
    Chat("long, no breaks", turns=60, calls=5),
    # Ten minutes after every fifth turn, and lunch after half of them.
    Chat("a working day", turns=60, calls=5, breaks={**dict.fromkeys(range(6, 61, 5), 10 * MINUTE), 31: 70 * MINUTE}),
    # Four days with a night in between. At the end of a long day, the chat is past the size from which Claude
    # Code compacts it in a break (IDLE_COMPACTS_FROM); at the end of a short one, it isn't.
    Chat("several long days", turns=100, calls=5, breaks=dict.fromkeys((26, 51, 76), 14 * HOUR)),
    Chat("several short days", turns=60, calls=5, breaks=dict.fromkeys((16, 31, 46), 14 * HOUR)),
    Chat("few tool calls", turns=60, calls=0, reply=1250, breaks=dict.fromkeys(range(11, 61, 10), 10 * MINUTE)),
)
LIFETIMES = {
    FIVE_MINUTES: "five-minute cache",  # Claude Code with an API key
    ONE_HOUR: "one-hour cache",  # Claude Code with a subscription
}


@dataclass(frozen=True)
class Way:
    """How a chat is kept short."""

    name: str
    client_compacts: bool = True
    liber: bool = False
    past_threshold: bool = False  # Liber applies its suggestion itself (LIBER_THRESHOLD_AUTO_APPLY)


NO_COMPACTION = Way("No compaction", client_compacts=False)
CLIENTS_OWN = Way("The client's own")
AFTER_BREAKS = Way("Liber, after breaks", liber=True)
PAST_THRESHOLD = Way("Liber, past the threshold", liber=True, past_threshold=True)
WAYS = (NO_COMPACTION, CLIENTS_OWN, AFTER_BREAKS, PAST_THRESHOLD)


# --- The bill ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Charge:
    """One request to a model."""

    what: str  # "chat", "compaction" (the client's) or "summary" (Liber's summary model)
    use: CacheUse
    output: int
    dollars: float
    edited: bool = False  # it has the setting that Liber adds to every request of a chat with a plan


@dataclass(frozen=True)
class Played:
    """A chat, played to its end in one way."""

    bill: list[Charge]
    plans: int = 0  # plan versions that took effect

    @property
    def dollars(self) -> float:
        return sum(charge.dollars for charge in self.bill)

    @property
    def compactions(self) -> int:
        return sum(charge.what == "compaction" for charge in self.bill)

    @property
    def largest_request(self) -> int:
        return max(charge.use.total for charge in without_summaries(self.bill))


def without_summaries(bill: list[Charge]) -> list[Charge]:
    """The requests that carry the chat."""
    return [charge for charge in bill if charge.what != "summary"]


def price_of(model: str) -> ModelPrice:
    price = price_for(model, DEFAULT_PRICING)
    if price is None:
        raise ValueError(f"no price is known for {model}: see DEFAULT_PRICING")
    return price


def dollars(price: ModelPrice, use: CacheUse, output: int) -> float:
    rates = price.rates_for(use.total)
    per_million = (
        use.read * rates.cache_read
        + use.written_5m * rates.cache_write
        + use.written_1h * rates.cache_write_1h
        + use.uncached * rates.input
        + output * output_rate(rates)
    )
    return per_million / 1_000_000


def output_rate(rates: Rates) -> float:
    if rates.output is None:  # only in a table of the user's own, and those aren't used here
        raise ValueError("the price has no output rate")
    return rates.output


def write_rate(rates: Rates, use: CacheUse) -> float:
    """What this request pays for saving a token, for as long as it asked."""
    return rates.cache_write_1h if use.written_1h else rates.cache_write


def extra_reasoning(saving: float, bill: list[Charge], price: ModelPrice) -> float | None:
    """How much more the model could reason in every request from the first plan on, in tokens, before
    `saving` (in dollars) is gone. None without a plan or a saving.

    One token more is paid for as output. From then on it's part of the history: the next request saves
    it in the cache and later ones read it there, or save it again once the cache has expired. A plan or a
    compaction takes all earlier reasoning out. Such a request is shorter than the one before it; all others
    are longer.

    That's exact as long as the plans and compactions stay where they are. Where they come at a certain size,
    it's on the low side: a chat that grows faster gets there sooner, so its history holds less than is counted
    here.
    """
    requests = without_summaries(bill)
    first = next((n for n, charge in enumerate(requests) if charge.edited), None)
    if first is None or saving <= 0:
        return None
    price_of_one = 0.0  # one token more in each request, in dollars per million
    in_history = 0  # how many of these tokens the history holds
    size_before = 0
    for charge in requests[first:]:
        rates = price.rates_for(charge.use.total)
        if charge.use.total < size_before:
            in_history = 0
        size_before = charge.use.total
        is_new = in_history if charge.use.read == 0 else min(in_history, 1)  # to the cache
        price_of_one += is_new * write_rate(rates, charge.use) + (in_history - is_new) * rates.cache_read
        if charge.what == "chat":
            price_of_one += output_rate(rates)
            in_history += 1
    return saving * 1_000_000 / price_of_one


def if_the_setting_resets_the_cache(bill: list[Charge], price: ModelPrice) -> float:
    """What the chat would cost more, at most, if question 1 of ADR 0030 goes the wrong way.

    With a plan, Liber adds a setting (`thinking.block_binding`) to every request. The docs don't say
    whether that makes the system prompt and the tools be saved again. If so, the first request with the
    setting saves what it would have read; and the same for the first one without it, once the client has
    compacted the chat.
    """
    extra = 0.0
    for before, charge in pairwise(without_summaries(bill)):
        if charge.edited != before.edited:
            rates = price.rates_for(charge.use.total)
            extra += charge.use.read * (write_rate(rates, charge.use) - rates.cache_read)
    return extra / 1_000_000


# --- The script's text --------------------------------------------------------------------------------------


def fill(block: Block, key: str, tokens: int, words: str, around: str = "{}") -> Block:
    """`block` with text under `key`, as much as it takes for the whole block to have `tokens` tokens.

    `words` are repeated. They should differ from block to block, as real text does: Liber recognizes
    chats and turns by their content.
    """
    room = 4 * tokens - len(text_of({**block, key: around.format("")}))
    if room < 0:
        raise ValueError(f"a {block.get('type', 'tool')} block needs more than {tokens} tokens")
    repeated = f"{words}. " * (room // len(words) + 1)
    return {**block, key: around.format(repeated[:room])}


def text(tokens: int, words: str) -> Block:
    return fill({"type": "text"}, "text", tokens, words)


def reasoning(tokens: int, words: str) -> Block:
    """Reasoning as current models return it: the text is empty, the signature holds it."""
    return fill({"type": "thinking", "thinking": ""}, "signature", tokens, words)


def tool_call(number: int) -> Block:
    return {"type": "tool_use", "id": f"call_{number:05}", "name": "look", "input": {"line": f"{number:05}"}}


def tool_result(call: Block, tokens: int) -> Block:
    return fill({"type": "tool_result", "tool_use_id": call["id"]}, "content", tokens, f"what {call['id']} found")


CALL = about_tokens(tool_call(0))  # the same for each of them
CLAUDE_MD_BLOCK = fill(
    {"type": "text"}, "text", CLAUDE_MD, "a rule of the project", around="<system-reminder>{}</system-reminder>"
)
ENVIRONMENT_MESSAGE = {"role": "system", "content": [text(ENVIRONMENT, "about the environment")]}


# --- The stand-ins -----------------------------------------------------------------------------------------


class Upstream(Protocol):
    """Where Liber sends its requests here: the stand-in below, or the real API (cost_check.py)."""

    bill: list[Charge]
    meanwhile: Callable[[], Awaitable[None]] | None  # called while it answers
    latest_size: int  # input tokens of the latest request that has its answer

    async def handle(self, request: httpx.Request) -> httpx.Response: ...


class StandInApi:
    """Stands in for the API. It gives the answer that the script has ready, and charges for the request."""

    def __init__(self, price: ModelPrice) -> None:
        self.price = price
        self.cache = PromptCache()
        self.clock = 0.0  # seconds since the chat began: the script moves it
        self.bill: list[Charge] = []
        # The script sets these before each request.
        self.what = "chat"
        self.answer: list[Block] = []
        self.meanwhile: Callable[[], Awaitable[None]] | None = None
        self.latest_size = 0

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        use = self.cache.send(body, at=self.clock)
        output = sum(about_tokens(block) for block in self.answer)
        edited = "block_binding" in body["thinking"]  # plan/thinking.py adds it
        self.bill.append(Charge(self.what, use, output, dollars(self.price, use, output), edited))
        if self.meanwhile is not None:
            await self.meanwhile()
        self.latest_size = use.total
        usage = {
            "input_tokens": use.uncached,
            "cache_read_input_tokens": use.read,
            "cache_creation_input_tokens": use.written_5m + use.written_1h,
            "output_tokens": output,
        }
        message = {"type": "message", "role": "assistant", "content": self.answer, "usage": usage}
        # As a stream, like a real answer: Liber relays the body piece by piece.
        return httpx.Response(200, headers={"content-type": "application/json"}, content=in_one_piece(message))


async def in_one_piece(message: dict[str, Any]) -> AsyncIterator[bytes]:
    yield json.dumps(message).encode()


class StandInSummaryModel:
    """Stands in for the model that writes Liber's summaries (worker/client.ModelClient). Its calls go on
    the same bill. Counting tokens is free."""

    def __init__(self, bill: list[Charge]) -> None:
        self.bill = bill

    async def count_tokens(self, model: str, messages: list[Message], tools: list[Block]) -> int:
        blocks = [block for message in messages for block in as_blocks(message["content"])]
        return sum(about_tokens(block) for block in [*tools, *blocks])

    async def structured(
        self, model: str, system: str, prompt: str, schema: dict[str, Any], max_tokens: int
    ) -> dict[str, Any]:
        summary = text(LIBER_SUMMARY, f"what happened, part {len(self.bill)}")["text"]
        reply = {"topic": "a scripted turn", "summary": summary, "keep_code": []}
        use = CacheUse(uncached=about_tokens({"system": system, "prompt": prompt, "schema": schema}))
        output = about_tokens(reply)
        self.bill.append(Charge("summary", use, output, dollars(price_of(model), use, output)))
        return reply


# --- Liber, between the two --------------------------------------------------------------------------------


class LiberBetween:
    """Liber's real app in this process. Only two things are different from `liber serve`: the
    background worker takes its turn when the stand-in API answers, so that every run is the same, and time
    passes when the script says so."""

    def __init__(self, app: FastAPI, settings: Settings, http: httpx.AsyncClient, api: Upstream) -> None:
        worker = create_worker(settings, app.state.store, StandInSummaryModel(api.bill))
        if worker is None:
            raise RuntimeError("Liber's worker could not start")
        self.app, self.http, self.api, self.store, self.worker = app, http, api, app.state.store, worker
        app.state.worker = worker  # from now on each request is handed to it
        self.rules = suggest.suggest_policy(settings, plan_policy(settings))
        self.session_id = ""  # the chat's latest: after the client's compaction it's a new one for Liber

    async def work(self) -> None:
        """The worker's part, as in `Worker.run`. In real life, too, it's done while the API answers."""
        while self.worker.waiting:
            self.session_id, job = self.worker.waiting.popitem()
            await self.worker.process(job)
            # The next step does nothing unless the latest request with an answer was past the threshold. To
            # find that out it looks through the whole chat, which takes as long as all the rest, so here it's
            # left out until then.
            threshold = threshold_for(self.rules.plan_policy, job.model) * (context_window(job.model) or 0)
            if self.api.latest_size >= threshold:
                await self.worker.apply_suggestion(self.session_id)

    async def time_passes(self, seconds: float) -> None:
        """Liber measures a break by the computer's clock, from the chat's latest request. So that nobody
        has to wait, that request is moved into the past."""

        def move_back(db: Session) -> None:
            for branch in db.scalars(select(BranchRecord)):
                branch.last_seen_at -= timedelta(seconds=seconds)

        await self.store.run(move_back)

    async def accept_suggestion(self) -> None:
        """The user looks at the dashboard. If there's a suggestion, they press its usual button: it takes
        effect after the next break that is longer than the cache's lifetime."""
        found = await suggest.suggest(self.store, self.session_id, self.rules)
        if isinstance(found, suggest.Suggestion):
            await suggest.accept(self.store, self.session_id, found.last, at_next_turn=False, rules=self.rules)

    async def count_plans(self) -> int:
        """How many plan versions took effect. Raises if any request didn't go the way it should."""
        records = await self.store.list_requests()
        for record in records:
            problem = record.liber_error or record.edit_skipped or record.error
            if record.liber_outcome == "fallback" or problem:
                raise RuntimeError(f"request {record.id} went through Liber as a {record.liber_outcome}: {problem}")
        if self.worker.gave_up or self.worker.disabled:
            raise RuntimeError("a summary or a token count failed")
        return len({(record.session_id, record.plan_version) for record in records if record.plan_version})


@asynccontextmanager
async def liber_between(api: Upstream, way: Way, record_bodies: bool = False) -> AsyncIterator[LiberBetween]:
    """`record_bodies`: keep the requests' texts, which only a plan with pinned items needs."""
    # Windows can't delete a file that is still open. Better a leftover folder than a lost run.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        # model_construct takes only what's given here, and the defaults. Settings(...) would also read the
        # developer's own LIBER_* variables: their limits, and a real key.
        settings = Settings.model_construct(
            data_dir=Path(folder),
            upstream_base_url="https://api.invalid",
            record_bodies=record_bodies,
            log_level="ERROR",
            threshold_auto_apply=way.past_threshold,
        )
        app = create_app(settings, httpx.MockTransport(api.handle))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://liber.invalid") as http,
        ):
            liber = LiberBetween(app, settings, http, api)
            api.meanwhile = liber.work
            yield liber


# --- The client --------------------------------------------------------------------------------------------


def like_claude_code(
    model: str, tools: list[Block], system: list[Block], messages: list[Message], marked: int, lifetime: int
) -> dict[str, Any]:
    """A request with Claude Code's three cache markers: two in the system prompt (three blocks, the first
    one without), and one at the end of `messages[marked]`."""
    marker = {"type": "ephemeral", "ttl": "1h"} if lifetime == ONE_HOUR else {"type": "ephemeral"}
    *earlier, last = messages[marked]["content"]
    with_marker = {**messages[marked], "content": [*earlier, {**last, "cache_control": marker}]}
    return {
        "model": model,
        "max_tokens": 32_000,
        "thinking": {"type": "adaptive"},
        "tools": tools,
        "system": [system[0], *({**block, "cache_control": marker} for block in system[1:])],
        "messages": [*messages[:marked], with_marker, *messages[marked + 1 :]],
    }


class ScriptedClient:
    """Plays Claude Code and its user."""

    def __init__(
        self,
        chat: Chat,
        lifetime: int,
        way: Way,
        model: str,
        api: StandInApi,
        http: httpx.AsyncClient,
        liber: LiberBetween | None = None,
    ) -> None:
        self.chat, self.lifetime, self.way, self.model = chat, lifetime, way, model
        self.api, self.http, self.liber = api, http, liber
        # Most of it is tool definitions, as in Claude Code.
        self.system = [text(20, "who you are"), text(20, "what this is"), text(chat.fixed // 5, "how to work")]
        look = {"name": "look", "input_schema": {"type": "object"}}
        self.tools = [fill(look, "description", chat.fixed - 40 - chat.fixed // 5, "what the tool does")]
        self.messages: list[Message] = []
        self.environment_due = True  # it goes out after the first message, and after a compaction again
        self.size = 0  # the latest request with its reply, as the API counted them
        self.replies = 0

    async def play(self) -> None:
        for turn in range(1, self.chat.turns + 1):
            await self.rest(self.chat.breaks.get(turn, SECONDS_TO_TYPE))
            says = [text(self.chat.question, f"question {turn}")]
            if turn == 1:
                says = [CLAUDE_MD_BLOCK, *says]
            for _ in range(self.chat.calls):
                call = tool_call(self.replies)
                await self.ask(says, call)
                says = [tool_result(call, self.chat.result)]
            await self.ask(says, text(self.chat.reply, f"answer {turn}"))
            if self.way == AFTER_BREAKS and self.liber is not None:
                await self.liber.accept_suggestion()

    async def ask(self, says: list[Block], answer: Block) -> None:
        """Send what the user or a tool `says`, with the whole chat before it. The model reasons a little and
        gives the `answer`."""
        if self.way.client_compacts and self.size >= COMPACTS_AT:
            await self.compact(says)
        self.messages.append({"role": "user", "content": says})
        if self.environment_due:
            self.messages.append(ENVIRONMENT_MESSAGE)
            self.environment_due = False
        self.replies += 1
        reply = [reasoning(self.chat.thinking, f"thought {self.replies}"), answer]
        await self.send("chat", self.messages, len(self.messages) - 1, self.lifetime, reply)
        self.messages.append({"role": "assistant", "content": reply})

    async def rest(self, seconds: float) -> None:
        """The user is away, or typing. Claude Code doesn't let a long chat's one-hour cache expire
        unused: shortly before, it compacts the chat."""
        expires_unused = self.lifetime == ONE_HOUR and seconds >= ONE_HOUR and self.size >= IDLE_COMPACTS_FROM
        if self.way.client_compacts and self.chat.left_open and expires_unused:
            await self.time_passes(IDLE_COMPACTS_AFTER)
            await self.compact([])
            seconds -= IDLE_COMPACTS_AFTER
        await self.time_passes(seconds)

    async def compact(self, unsent: list[Block]) -> None:
        """Claude Code's own compaction: one more request, which asks for a summary of the chat. The chat
        goes on with CLAUDE.md, the summary and the latest reply without its reasoning. `unsent`, what the user
        or a tool says next, is part of that request, and follows afterwards."""
        instruction = text(COMPACT_INSTRUCTION, "summarize the chat")
        summary = text(COMPACT_SUMMARY, f"the chat up to reply {self.replies}")
        reply = [reasoning(self.chat.thinking, "how to sum it up"), summary]
        messages = [*self.messages, {"role": "user", "content": [*unsent, instruction]}]
        # Its last marker is on the latest reply, and it asks for five minutes, whatever the chat has.
        await self.send("compaction", messages, len(self.messages) - 1, FIVE_MINUTES, reply)
        latest = self.messages[-1]["content"][-1]
        self.messages = [
            {"role": "user", "content": [CLAUDE_MD_BLOCK, summary]},
            {"role": "assistant", "content": [latest]},
        ]
        self.environment_due = True
        self.size = 0

    async def send(self, what: str, messages: list[Message], marked: int, lifetime: int, answer: list[Block]) -> None:
        """One request, with the last marker at the end of `messages[marked]`."""
        await self.time_passes(SECONDS_PER_REQUEST)
        request = like_claude_code(self.model, self.tools, self.system, messages, marked, lifetime)
        self.api.what, self.api.answer = what, answer
        headers = {"content-type": "application/json"}
        response = await self.http.post("/v1/messages", content=encode_like_a_client(request), headers=headers)
        if response.status_code != 200:
            raise RuntimeError(f"the request failed with {response.status_code}: {response.text}")
        if self.liber is not None:
            await wait_for_pending_writes(self.liber.app)  # so that Liber knows this request's size
        self.size = sum(response.json()["usage"].values())

    async def time_passes(self, seconds: float) -> None:
        self.api.clock += seconds
        if self.liber is not None:
            await self.liber.time_passes(seconds)


async def play(chat: Chat, lifetime: int, way: Way, model: str) -> Played:
    """Play the chat to its end in one way."""
    api = StandInApi(price_of(model))
    if way.liber:
        async with liber_between(api, way) as liber:
            await ScriptedClient(chat, lifetime, way, model, api, liber.http, liber).play()
            return Played(api.bill, await liber.count_plans())
    async with httpx.AsyncClient(transport=httpx.MockTransport(api.handle), base_url="http://api.invalid") as http:
        await ScriptedClient(chat, lifetime, way, model, api, http).play()
        return Played(api.bill)


# --- The report --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Result:
    chat: Chat
    lifetime: int
    played: dict[str, Played]  # by Way.name


def percent(now: float, before: float) -> str:
    change = 100 * (now / before - 1)
    return f"{change:+.0f}%" if abs(change) >= 1 else f"{change:+.1f}%"


def report(results: list[Result], model: str) -> str:
    """The results as a Markdown page."""
    chats: list[Chat] = []  # each of them once
    for result in results:
        if result.chat not in chats:
            chats.append(result.chat)
    lines = [
        "# What Liber costs with prompt caching",
        "",
        f"Scripted chats on {model}, calculated with the list prices of {PRICING_DATE}. Nothing was sent to the "
        "API. **Don't quote these numbers yet:** the caching rules are the documented ones, and nobody has "
        "compared them with real requests so far (ADR 0030, step 2).",
        "",
        "## The chats",
        "",
        *table(CHAT_COLUMNS, [chat_row(chat) for chat in chats]),
        "",
        "All of this is assumed; sizes are in tokens. "
        f"CLAUDE.md ({CLAUDE_MD:,} tokens) and the environment ({ENVIRONMENT:,} tokens) come on top, at the start "
        "and after each of the client's compactions. The client's summary of the chat has "
        f"{COMPACT_SUMMARY:,} tokens (a guess), and Liber's summary of a turn has {LIBER_SUMMARY:,} tokens.",
        "",
        "## The four ways",
        "",
        "- No compaction: the chat just grows.",
        "- The client's own: as Claude Code compacts. It does so at about 367,000 tokens; and with a one-hour "
        "cache also in a break of an hour or more, from 200,000 tokens, if it's left open.",
        "- Liber, after breaks: the user accepts every suggestion as soon as there is one. It takes effect after "
        "the next break that is longer than the cache's lifetime.",
        "- Liber, past the threshold: Liber applies its suggestion itself, once a request is past 200,000 tokens "
        "(LIBER_THRESHOLD_AUTO_APPLY). In both ways with Liber, the client still compacts too.",
    ]
    for lifetime, cache in LIFETIMES.items():
        lines += [
            "",
            f"## Dollars per chat, with the {cache}",
            "",
            "Input and output, with Liber's summary model and the client's compactions. In brackets: compared "
            "with no compaction / with the client's own.",
            "",
            *table(
                ["Chat", *(way.name for way in WAYS)],
                [cost_row(result) for result in results if result.lifetime == lifetime],
            ),
        ]
    price = price_of(model)
    lines += [
        "",
        "## Behind the numbers",
        "",
        "Only where something was compacted.",
        "",
        "- Extra reasoning: how many tokens more the model could reason in every request after the first plan "
        "before the saving is gone, compared with no compaction / with the client's own. Past the threshold it "
        "could be somewhat more, because the next plan would come sooner.",
        "- If the setting resets the cache: what the chat would cost more, at most, if the setting that Liber adds "
        "with a plan makes the system prompt and the tools be saved again (ADR 0030, question 1).",
        "",
        *table(DETAIL_COLUMNS, [row for result in results for row in detail_rows(result, price)]),
        "",
        "## Where Liber costs more",
        "",
        *(where_liber_costs_more(results) or ["In none of these chats."]),
    ]
    return "\n".join(lines)


def table(head: list[str], rows: list[list[str]]) -> list[str]:
    """A Markdown table, with everything but the first column to the right."""
    lines = [head, ["---", *["---:"] * (len(head) - 1)], *rows]
    return ["| " + " | ".join(cells) + " |" for cells in lines]


CHAT_COLUMNS = [
    "Chat",
    "Turns",
    "Tool calls per turn",
    "Breaks",
    "System prompt and tools",
    "Question",
    "Tool result",
    "Answer",
    "Reasoning per reply",
]


def chat_row(chat: Chat) -> list[str]:
    """What the chat is like: a result only says something about chats like it (ADR 0030)."""
    return [
        chat.name,
        str(chat.turns),
        str(chat.calls),
        breaks_in_words(chat),
        f"{chat.fixed:,}",
        str(chat.question),
        f"{chat.result:,}" if chat.calls else "-",
        f"{chat.reply:,}",
        str(chat.thinking),
    ]


def breaks_in_words(chat: Chat) -> str:
    if not chat.breaks:
        return "none"
    lengths = []
    for seconds, count in Counter(chat.breaks.values()).items():
        length = f"{seconds // HOUR} hours" if seconds % HOUR == 0 else f"{seconds // MINUTE} minutes"
        lengths.append(f"{count} x {length}")
    return f"{', '.join(lengths)} (client {'left open' if chat.left_open else 'closed'})"


def cost_row(result: Result) -> list[str]:
    none, own = (result.played[way.name].dollars for way in (NO_COMPACTION, CLIENTS_OWN))
    cells = [result.chat.name, f"${none:.2f}", f"${own:.2f}"]
    for way in (AFTER_BREAKS, PAST_THRESHOLD):
        liber = result.played[way.name].dollars
        cells.append(f"${liber:.2f} ({percent(liber, none)} / {percent(liber, own)})")
    return cells


def case(result: Result, way: Way) -> str:
    return f"{result.chat.name}, {LIFETIMES[result.lifetime]}: {way.name}"


DETAIL_COLUMNS = [
    "Case",
    "Plans",
    "Client's compactions",
    "Largest request",
    "Summary model",
    "Extra reasoning",
    "If the setting resets the cache",
]


def detail_rows(result: Result, price: ModelPrice) -> list[list[str]]:
    rows = []
    for way in WAYS:
        played = result.played[way.name]
        if not played.plans and not played.compactions:
            continue
        summaries = sum(charge.dollars for charge in played.bill if charge.what == "summary")
        savings = [result.played[other.name].dollars - played.dollars for other in (NO_COMPACTION, CLIENTS_OWN)]
        extra = [extra_reasoning(saving, played.bill, price) for saving in savings]
        rows.append(
            [
                case(result, way),
                str(played.plans),
                str(played.compactions),
                f"{played.largest_request:,}",
                f"${summaries:.2f}",
                " / ".join("-" if tokens is None else f"{tokens:,.0f}" for tokens in extra) if played.plans else "",
                f"+${if_the_setting_resets_the_cache(played.bill, price):.2f}" if played.plans else "",
            ]
        )
    return rows


def where_liber_costs_more(results: list[Result]) -> list[str]:
    """A line for each such case, the largest difference first."""
    cases = []
    for result in results:
        none, own = (result.played[way.name].dollars for way in (NO_COMPACTION, CLIENTS_OWN))
        for way in (AFTER_BREAKS, PAST_THRESHOLD):
            liber = result.played[way.name]
            more = []
            if liber.dollars > none:
                more.append(f"{percent(liber.dollars, none)} compared with no compaction")
            if liber.dollars > own:
                # Without a plan, Liber sent what the client sent. Only its summaries come on top.
                why = "" if liber.plans else " (no plan took effect: this is what the summaries cost)"
                more.append(f"{percent(liber.dollars, own)} compared with the client's own{why}")
            if more:
                cases.append((liber.dollars / min(none, own), f"- {case(result, way)}: {', '.join(more)}"))
    return [line for _, line in sorted(cases, reverse=True)]


# --- The command -------------------------------------------------------------------------------------------

Job = tuple[Chat, int, Way, str]


def play_job(job: Job) -> Played:
    return asyncio.run(play(*job))


def in_parallel(jobs: list[Job]) -> list[Played]:
    """The chats side by side, as many at a time as the computer has cores."""
    # "spawn" is how Windows and macOS start a process, so it works the same everywhere.
    with ProcessPoolExecutor(mp_context=get_context("spawn")) as pool:
        return list(pool.map(play_job, jobs))


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="What chats cost with prompt caching, with Liber and without.")
    parser.add_argument("--model", default="claude-opus-5-6", help="the chats' model (default: %(default)s)")
    one_of = parser.add_mutually_exclusive_group()
    one_of.add_argument(
        "--closed-in-breaks",
        action="store_true",
        help="as if Claude Code were closed in every break, so that it doesn't compact there",
    )
    one_of.add_argument(
        "--live",
        action="store_true",
        help="check the calculation with about 40 real requests instead. It needs an API key and costs money: about "
        "$2 on Opus 5.6, $1 on Sonnet 5.6",
    )
    options = parser.parse_args(arguments)
    model = options.model
    if context_window(model) != 1_000_000 or price_for(model, DEFAULT_PRICING) is None:
        parser.error(f"{model}: only models with a known price and a context window of 1M tokens")
    if options.live:
        from liber.evals import cost_check  # here because it imports this module, and only this needs an API client

        return cost_check.main(model)
    chats = [replace(chat, left_open=not options.closed_in_breaks) for chat in CHATS]
    kinds = [(chat, lifetime) for chat in chats for lifetime in LIFETIMES]
    played = in_parallel([(chat, lifetime, way, model) for chat, lifetime in kinds for way in WAYS])
    results = []
    for n, (chat, lifetime) in enumerate(kinds):
        in_each_way = played[n * len(WAYS) : (n + 1) * len(WAYS)]
        results.append(Result(chat, lifetime, {way.name: one for way, one in zip(WAYS, in_each_way, strict=True)}))
    print(report(results, model))
    return 0


if __name__ == "__main__":
    sys.exit(main())
