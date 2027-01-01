"""The paid check of the cost calculator (ARCHITECTURE.md §12, docs/decisions/0030 step 2).

    uv run python -m liber.evals.cost --live                              # about $2 on Opus 5.6
    uv run python -m liber.evals.cost --live --model claude-sonnet-5-6    # about $1

The owner runs it. It uses ANTHROPIC_API_KEY, or asks for the key. It never runs in CI.

Why it exists: the calculator (cost.py) knows the caching rules from the API's docs, and those leave two
questions open about exactly the requests that Liber changes (`answers`). Real requests show both. It passed on
Opus 5.6 on 2026-12-31, and docs/decisions/0030 has the result. Run it again if the API's caching rules change:
then no result of the calculator may be published before it has passed again.

What it does:
1. A chat about a made-up log grows to about 60,000 tokens. It goes through Liber, which has nothing to change
   yet.
2. From there it goes on twice, with the same questions: once without Liber, and once through Liber with a
   plan and then a second one.
3. Each request passes through `WatchedApi`. The API counts its tokens, which is free. The calculator says how
   many of them will be read from the cache and how many will be written to it. Then the request is sent, and
   the API says what it charged for.
4. The report puts the two side by side. The check has passed if they are at most 500 tokens apart, for every
   request.

Liber is the real app, but its summaries come from a stand-in (cost.StandInSummaryModel): what they say makes
no difference to the cache. Some of the calculator's rules never matter in a run this short: `NOT_COVERED`.
"""

import asyncio
import io
import json
import os
import secrets
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from liber.app import wait_for_pending_writes
from liber.config import ModelPrice, Settings
from liber.evals.cost import (
    Block,
    Charge,
    LiberBetween,
    Message,
    Way,
    dollars,
    in_one_piece,
    liber_between,
    like_claude_code,
    price_of,
    table,
)
from liber.evals.live import api_key
from liber.evals.prompt_cache import CacheUse, PromptCache
from liber.evals.replay import encode_like_a_client
from liber.evals.tier2_api import FINISHED, ApiResult, HttpMessagesApi, decoded, error_message, stopped
from liber.model.cache_lifetime import ONE_HOUR
from liber.plan import commands
from liber.plan.thinking import bind_thinking

TOLERANCE = 500  # tokens (ADR 0030)
MAX_OUTPUT = 8_000  # tokens per reply, with its reasoning. These questions need a small part of that
RESULTS = Path("evals/results")  # git ignores this folder
NOT_COVERED = (
    "Not covered: entries that expire, markers for five minutes, how far back a marker looks, the shortest text that "
    "is saved, and that each model has a cache of its own."
)
MESSAGES = "/v1/messages"
COUNT_TOKENS = "/v1/messages/count_tokens"

# The parts of the run.
GROWING = "growing"
NO_PLAN = "without a plan"
FIRST_PLAN = "with a plan"
SECOND_PLAN = "with a second plan"


# --- The chat's text ---------------------------------------------------------------------------------------
# Sizes are in tokens, at four characters each. The API counts more.

SYSTEM_PROMPT = 6500
LONG_PAGE = 3300  # while the chat grows
SHORT_PAGE = 800  # afterwards

DRIVERS = ("Ada", "Ben", "Cleo", "Dan", "Eve")
GOODS = ("apples", "bricks", "candles", "drums", "envelopes", "flutes", "gloves")
PLACES = ("farm", "harbour", "library", "market", "mill", "museum", "park", "school", "station", "theatre", "zoo")

QUESTION = (
    "Read some more of the delivery log with read_page. Start with page {page}. Each page ends with a number of "
    "boxes and, unless it's the last one, with the page to go on with. Then add up the boxes of the pages you have "
    "just read, and reply with nothing but the sum."
)


def page_number(count: int) -> int:
    """The number of the `count`th page to read. They jump, so that the model has to read a page to know the
    next one: it can't ask for several at once."""
    return 37 * count % 101


def log_page(page: int, tokens: int) -> str:
    """A page of the log: sentences that differ from line to line and from page to page."""
    lines = [f"Page {page} of the delivery log"]
    length = len(lines[0])
    while length < 4 * tokens:
        n = len(lines)
        start, end = PLACES[n % 11], PLACES[(n + 1 + page % 10) % 11]  # never the same place
        lines.append(f"{n}. {DRIVERS[(n + page) % 5]} took {GOODS[n * page % 7]} from the {start} to the {end}.")
        length += len(lines[-1]) + 1
    return "\n".join(lines)


SYSTEM = [
    {"type": "text", "text": "You help someone with a delivery log."},
    {
        "type": "text",
        "text": "The log is made up: this chat only checks how the prompt cache is billed. Do exactly what the user "
        "asks, and nothing else.",
    },
    {"type": "text", "text": f"This is what the log looks like.\n{log_page(0, SYSTEM_PROMPT)}"},
]


def read_page_tool() -> Block:
    """The model's only tool. Its description is the start of every request. It's different in each run, or a
    second run within an hour would find the first one's entries in the cache."""
    return {
        "name": "read_page",
        "description": f"Returns a page of delivery log {secrets.token_hex(4)}.",
        "input_schema": {"type": "object", "properties": {"page": {"type": "integer"}}, "required": ["page"]},
    }


# --- What the calculator says, and what the API charges for ------------------------------------------------


@dataclass(frozen=True)
class Checked:
    """One request."""

    part: str
    calculated: CacheUse
    charged: CacheUse
    output: int  # tokens, as the API counts them: the calculator only knows about the input
    reasoning: int  # of these

    @property
    def off_by(self) -> int:
        """The largest difference: in what was read, written for either lifetime, or not cached."""
        calculated, charged = self.calculated, self.charged
        return max(
            abs(calculated.read - charged.read),
            abs(calculated.written_1h - charged.written_1h),
            abs(calculated.written_5m - charged.written_5m),
            abs(calculated.uncached - charged.uncached),
        )


def charged_for(usage: dict[str, Any]) -> CacheUse:
    written = usage.get("cache_creation") or {}
    return CacheUse(
        read=usage.get("cache_read_input_tokens") or 0,
        written_5m=written.get("ephemeral_5m_input_tokens") or 0,
        written_1h=written.get("ephemeral_1h_input_tokens") or 0,
        uncached=usage["input_tokens"],
    )


class ApiError(Exception):
    """The API answered with an error, or no answer came (status 0)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class WatchedApi:
    """The real API, in the place of cost.StandInApi. Every request passes through `handle`, whether it comes
    from Liber or straight from the client."""

    def __init__(self, real: HttpMessagesApi, price: ModelPrice) -> None:
        self.real, self.price = real, price
        # It stops there: $3 on Opus 5.6, and in proportion on other models. A normal run costs about half of
        # that. If the cache didn't work at all, it would be more than three times that.
        self.limit = 0.75 * price.input
        self.cache = PromptCache()
        self.sent = 0  # requests that cost money
        self.requests: list[Checked] = []  # those that got their answer
        self.part = ""  # the script sets it
        self.system_sizes: list[int] = []  # tokens up to each of the two markers in the system prompt
        self.up_to_frozen_block = 0  # tokens up to the end of the first plan's frozen block
        # What cost.liber_between needs:
        self.bill: list[Charge] = []  # only Liber's stand-in summaries, which cost nothing
        self.meanwhile: Callable[[], Awaitable[None]] | None = None
        self.latest_size = 0

    @property
    def dollars(self) -> float:
        """What the API has charged so far, at list prices."""
        return sum(dollars(self.price, one.charged, one.output) for one in self.requests)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        betas = tuple(request.headers.get_list("anthropic-beta", split_commas=True))
        try:
            status, answer = 200, await self.watch(body, betas)
        except ApiError as error:  # it goes back to the client, like any answer
            status, answer = error.status or 502, {"type": "error", "error": {"message": str(error)}}
        headers = {"content-type": "application/json"}
        return httpx.Response(status, headers=headers, content=in_one_piece(answer))

    async def watch(self, body: dict[str, Any], betas: tuple[str, ...]) -> dict[str, Any]:
        """Has the request counted and calculated, sends it, and notes what it cost. Returns the answer."""
        if not self.system_sizes:
            await self.try_the_setting(body)
            self.system_sizes = await self.sizes_of_system_prompt(body)
        size = await self.count(body, betas)
        if self.part == FIRST_PLAN and not self.up_to_frozen_block:
            frozen = body["messages"][0]["content"][0]  # it's in front of all that is left of the chat (D8)
            only_frozen = {**body, "messages": [{"role": "user", "content": [frozen]}]}
            self.up_to_frozen_block = await self.count(only_frozen, betas)
        # The last marker is at the end of the request, so the size up to there is also the size in all.
        calculated = self.cache.send(body, time.time(), counted=[*self.system_sizes, size, size])
        self.sent += 1
        answer = await self.post(MESSAGES, body, betas)
        self.note(calculated, answer["usage"])
        if self.meanwhile is not None:
            await self.meanwhile()
        self.latest_size = size
        return answer

    def note(self, calculated: CacheUse, usage: dict[str, Any]) -> None:
        reasoning = (usage.get("output_tokens_details") or {}).get("thinking_tokens") or 0
        one = Checked(self.part, calculated, charged_for(usage), usage["output_tokens"], reasoning)
        self.requests.append(one)
        result = "as calculated" if one.off_by <= TOLERANCE else f"off by {one.off_by:,}"
        print(f"{len(self.requests):>3}. {one.part}: {calculated.total:,} tokens, {result}")

    async def count(self, body: dict[str, Any], betas: tuple[str, ...] = ()) -> int:
        """The API's own count of a request's input tokens."""
        without_limit = {key: value for key, value in body.items() if key != "max_tokens"}  # not accepted here
        return int((await self.post(COUNT_TOKENS, without_limit, betas))["input_tokens"])

    async def post(self, path: str, body: dict[str, Any], betas: tuple[str, ...]) -> dict[str, Any]:
        # If the answer to a paid request gets lost, it isn't sent again. The second try could find the first one
        # in the cache, and that would look as if a caching rule were different.
        result = await self.real.send(body, betas, path, never_twice=path == MESSAGES)
        if result.status != 200:
            status = f"status {result.status}" if result.status else "no answer"
            raise ApiError(result.status, f"{path}: {status}, {error_message(result)}")
        return result.body

    async def try_the_setting(self, body: dict[str, Any]) -> None:
        """The setting that Liber adds with a plan is first needed after 28 paid requests. If the API doesn't take
        it, that shows here, before the first one."""
        edited = bind_thinking(body)
        if edited.request is not None:
            await self.count(edited.request, edited.betas)

    async def sizes_of_system_prompt(self, body: dict[str, Any]) -> list[int]:
        """The tokens up to each of the two markers in the system prompt, with the tools before it. The API only
        counts requests that have a message. So a short one is added, and what it takes alone is taken off."""
        hello = {"role": "user", "content": "Hello"}
        alone = await self.count({"model": body["model"], "thinking": body["thinking"], "messages": [hello]})
        marked = [n for n, block in enumerate(body["system"], start=1) if "cache_control" in block]
        return [await self.count({**body, "system": body["system"][:n], "messages": [hello]}) - alone for n in marked]


# --- The script --------------------------------------------------------------------------------------------


@dataclass
class LiveChat:
    """Plays the client: asks the questions, and gives the model the pages it asks for."""

    model: str
    api: WatchedApi
    http: httpx.AsyncClient  # to Liber, or straight to the API
    liber: LiberBetween
    tools: list[Block] = field(default_factory=lambda: [read_page_tool()])
    messages: list[Message] = field(default_factory=list)
    pages: int = 0  # that the model has read

    async def ask(self, pages: int, tokens: int) -> None:
        """One turn: a question about the next `pages` pages. The model asks for them one by one."""
        last = self.pages + pages
        says: list[Block] = [{"type": "text", "text": QUESTION.format(page=page_number(self.pages + 1))}]
        while says:
            reply = await self.send(says)
            says = [self.look_up(block, last, tokens) for block in reply if block["type"] == "tool_use"]

    def look_up(self, call: Block, last: int, tokens: int) -> Block:
        """The next page, whichever number the model asked for."""
        if self.pages == last:
            text = "There are no more pages."
        else:
            self.pages += 1
            page = page_number(self.pages)
            next_page = "" if self.pages == last else f" Go on with page {page_number(self.pages + 1)}."
            text = f"{log_page(page, tokens)}\nBoxes on this page: {1000 + 13 * page}.{next_page}"
        return {"type": "tool_result", "tool_use_id": call["id"], "content": text}

    async def send(self, says: list[Block]) -> list[Block]:
        """One request with the whole chat so far, like Claude Code's. Returns the reply."""
        if self.api.dollars >= self.api.limit:
            raise RuntimeError(f"the limit is ${self.api.limit:.2f}, and the requests cost ${self.api.dollars:.2f}")
        self.messages.append({"role": "user", "content": says})
        request = like_claude_code(self.model, self.tools, SYSTEM, self.messages, len(self.messages) - 1, ONE_HOUR)
        content = encode_like_a_client({**request, "max_tokens": MAX_OUTPUT})
        response = await self.http.post("/v1/messages", content=content, headers={"content-type": "application/json"})
        await wait_for_pending_writes(self.liber.app)  # what Liber notes about this request, before the next one
        reply = decoded(response)
        if response.status_code != 200:
            raise RuntimeError(error_message(ApiResult(response.status_code, reply)))
        if reply["stop_reason"] not in ("tool_use", *FINISHED):
            raise RuntimeError(f"a reply didn't end on its own: {stopped(reply)}")
        # Exactly as it came, with its reasoning: the API checks that.
        self.messages.append({"role": "assistant", "content": reply["content"]})
        return list(reply["content"])


async def play(api: WatchedApi, model: str) -> None:
    async with liber_between(api, Way("Liber, with two plans", liber=True), record_bodies=True) as liber:
        api.part = GROWING
        chat = LiveChat(model, api, liber.http, liber)
        for _ in range(4):
            await chat.ask(pages=3, tokens=LONG_PAGE)

        api.part = NO_PLAN
        async with httpx.AsyncClient(transport=httpx.MockTransport(api.handle), base_url="http://api.invalid") as http:
            alone = replace(chat, http=http, messages=list(chat.messages))
            for _ in range(4):
                await alone.ask(pages=2, tokens=SHORT_PAGE)

        # Two kept pages make the first plan's frozen block large enough to see whether it's read.
        for number, part, through_turn, kept_pages in ((1, FIRST_PLAN, 2, 2), (2, SECOND_PLAN, 4, 0)):
            api.part = part
            await make_plan(liber, through_turn, kept_pages)
            for _ in range(2):
                await chat.ask(pages=2, tokens=SHORT_PAGE)
            if await liber.count_plans() != number:
                raise RuntimeError(f"plan {number} didn't take effect")


async def make_plan(liber: LiberBetween, through_turn: int, kept_pages: int) -> None:
    """What a user does with `liber plan create` and `liber plan apply`. The turns so far, up to
    `through_turn`, become a summary, with the first `kept_pages` pages as they were. It takes effect with the
    next question."""
    items = await liber.store.run(lambda db: commands.latest_branch_items(db, liber.session_id))
    pages = [item.id for item in items if item.kind == "tool_result"][:kept_pages]
    if len(pages) < kept_pages:
        raise RuntimeError(f"the model has read {len(pages)} pages, and the plan needs {kept_pages}")
    end = sorted(commands.exchange_ends(items))[through_turn - 1]
    await commands.create(liber.store, liber.session_id, summarize_through=end, pin=tuple(pages))
    await commands.apply(liber.store, liber.session_id)


# --- The report --------------------------------------------------------------------------------------------


def report(api: WatchedApi, model: str, when: datetime, stopped_by: str | None) -> str:
    """The result as a Markdown page."""
    count = len(api.requests)
    return "\n".join(
        [
            "# The cost calculator, checked against the real API",
            "",
            f"{model}, {when:%Y-%m-%d %H:%M} UTC: {count} requests, ${api.dollars:.2f} at list prices.",
            "",
            *result(api, stopped_by),
            "",
            "## The two open questions (ADR 0030)",
            "",
            *answers(api),
            "",
            "## By part",
            "",
            *table(PART_COLUMNS, part_rows(api)),
            "",
            "## Every request",
            "",
            'Input tokens. The calculation starts from the API\'s own count, which is free. "Off by" is the largest '
            "difference between what was calculated and what was charged.",
            "",
            *table(REQUEST_COLUMNS, [request_row(n, one) for n, one in enumerate(api.requests, start=1)]),
            "",
            NOT_COVERED,
        ]
    )


def result(api: WatchedApi, stopped_by: str | None) -> list[str]:
    count = len(api.requests)
    lines = []
    if stopped_by:
        lines.append(f"**Not passed.** The run stopped early: {stopped_by}")
        if api.sent > count:
            lines.append(
                "The last request got no usable answer, so it isn't in these numbers. It may have been billed."
            )
    if wrong := wrong_ones(api):
        lines.append(
            f"**Not passed.** {len(wrong)} of {count} requests {'is' if len(wrong) == 1 else 'are'} off by more than "
            f"{TOLERANCE} tokens: {', '.join(map(str, wrong))}. {reason(api, wrong)} No result of the calculator may "
            "be published until this is corrected and checked again."
        )
    if not lines:
        lines.append(
            f"**Passed.** For each of the {count} requests, the calculator is right within {TOLERANCE} tokens about "
            "what is read from the cache and what is written to it."
        )
    if api.requests:
        lines.append(f"The largest difference is {max(one.off_by for one in api.requests):,} tokens.")
    return lines


def wrong_ones(api: WatchedApi) -> list[int]:
    """The numbers of the requests that the calculator got wrong."""
    return [n for n, one in enumerate(api.requests, start=1) if one.off_by > TOLERANCE]


def reason(api: WatchedApi, wrong: list[int]) -> str:
    """The calculator can be wrong for two reasons, and only one of them is about its rules."""
    ones = [api.requests[n - 1] for n in wrong]
    miscounted = [one for one in ones if not close(one.calculated.total, one.charged.total)]
    if miscounted:
        return (
            f"For {len(miscounted)} of them, the token count that the calculation starts from is off as well, so that "
            "may be the reason."
        )
    return "Their token counts are right, so a caching rule is different from what the calculator expects."


def answers(api: WatchedApi) -> list[str]:
    """ADR 0030's questions 1 and 2. The first request with each plan shows them: it has a new start, so the
    API can only read what it already had of that."""
    system = max(api.system_sizes, default=0)  # all of the tools and the system prompt
    return [
        "1. Does the setting that Liber adds with a plan make the tools and the system prompt be written again? "
        + answer(api, FIRST_PLAN, if_yes=0, if_no=system),
        "2. Does a second plan still read the first one's frozen block from the cache? "
        + answer(api, SECOND_PLAN, if_yes=api.up_to_frozen_block, if_no=system),
    ]


def answer(api: WatchedApi, part: str, if_yes: int, if_no: int) -> str:
    first = next((one for one in api.requests if one.part == part), None)
    if first is None:
        return "Not answered: the run stopped before that."
    read = first.charged.read
    yes, no = close(read, if_yes), close(read, if_no)
    verdict = "Not clear" if yes == no else "Yes" if yes else "No"
    return (
        f"**{verdict}.** The first request {part} read {read:,} tokens from the cache. Yes would be {if_yes:,}, and no "
        f"{if_no:,}."
    )


def close(one: int, other: int) -> bool:
    return abs(one - other) <= TOLERANCE


PART_COLUMNS = ["Part", "Requests", "Output tokens", "Of these, reasoning", "Calculated", "Charged"]


def part_rows(api: WatchedApi) -> list[list[str]]:
    """What each part cost. The output is the API's in both amounts."""
    rows = []
    for part in (GROWING, NO_PLAN, FIRST_PLAN, SECOND_PLAN):
        ones = [one for one in api.requests if one.part == part]
        rows.append(
            [
                part,
                str(len(ones)),
                f"{sum(one.output for one in ones):,}",
                f"{sum(one.reasoning for one in ones):,}",
                f"${sum(dollars(api.price, one.calculated, one.output) for one in ones):.2f}",
                f"${sum(dollars(api.price, one.charged, one.output) for one in ones):.2f}",
            ]
        )
    return rows


REQUEST_COLUMNS = [
    "#",
    "Part",
    "In all: counted",
    "charged",
    "Read: calculated",
    "charged",
    "Written: calculated",
    "charged, for an hour",
    "charged, for five minutes",
    "Not cached: charged",
    "Off by",
]


def request_row(number: int, one: Checked) -> list[str]:
    calculated, charged = one.calculated, one.charged
    tokens = [
        calculated.total,
        charged.total,
        calculated.read,
        charged.read,
        calculated.written_1h,  # all of it: every marker asks for an hour, and the last one is at the end
        charged.written_1h,
        charged.written_5m,
        charged.uncached,
        one.off_by,
    ]
    return [str(number), one.part, *(f"{amount:,}" for amount in tokens)]


# --- The command -------------------------------------------------------------------------------------------


def main(model: str) -> int:
    if os.environ.get("CI"):
        print("The paid check never runs in CI (CLAUDE.md hard rule 7).")
        return 2
    key = api_key()
    if not key.startswith("sk-ant-"):
        print("This needs an Anthropic API key (sk-ant-...), typed in or in ANTHROPIC_API_KEY.")
        return 2
    return check(model, key)


def check(model: str, key: str, results: Path = RESULTS, transport: httpx.AsyncBaseTransport | None = None) -> int:
    """Run it and save the report. 0 if it passed. `transport`: tests pass a fake API."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        # Written to a file on Windows, the output can't hold every character that an error message can.
        sys.stdout.reconfigure(errors="replace")
    results.mkdir(parents=True, exist_ok=True)  # if that can't be done, it should show before it costs money
    url = Settings().upstream_base_url  # Liber's own. ANTHROPIC_BASE_URL may name the owner's everyday Liber
    api = WatchedApi(HttpMessagesApi(key, url, transport), price_of(model))
    host = httpx.URL(url).host  # where the key goes
    print(f"About 40 requests for {model} to {host}. It stops by itself at ${api.limit:.2f}, or with Ctrl+C.")
    stopped_by = None
    try:
        asyncio.run(play_and_close(api, model))
    except KeyboardInterrupt:  # what was sent has cost money, so there is always a report
        stopped_by = "Ctrl+C"
    except Exception as error:
        stopped_by = f"{type(error).__name__}: {error}"
    now = datetime.now(UTC)
    text = report(api, model, now, stopped_by)
    print(f"\n{text}\n")  # first, in case it can't be saved
    path = results / f"cost-check-{now:%Y-%m-%d-%H%M%S}.md"
    path.write_text(text + "\n", encoding="utf-8")
    print(f"Saved as {path}. Your key isn't in it.")
    return 0 if stopped_by is None and not wrong_ones(api) else 1


async def play_and_close(api: WatchedApi, model: str) -> None:
    try:
        await play(api, model)
    finally:
        await api.real.aclose()
