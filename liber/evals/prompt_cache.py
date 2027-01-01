"""The API's prompt cache, as a calculator (ARCHITECTURE.md §12, docs/decisions/0030 step 1).

Why it exists: what a chat costs depends mostly on the prompt cache. Text that the API still has in its
cache costs a fraction of the input price; text that it saves costs more than the input price. A plan
changes the history, so part of it is saved again. This class says how much of a request is which, without
sending anything: `liber/evals/cost.py` uses it for whole chats.

The rules, from https://platform.claude.com/docs/en/build-with-claude/prompt-caching (read on 2026-12-29).
Each has a test with an example worked out by hand (tests/test_prompt_cache.py):

1. The cache sees a request as one row of blocks: the tools, the system prompt, then the messages.
2. A `cache_control` marker on a block saves the row up to and including that block, as one entry. Nothing
   else is saved. An entry is found again only if everything up to its end is the same. Each model has its
   own cache.
3. A request looks for entries from each of its markers backwards, over at most 20 blocks, the marker's own
   included. A run of tool calls counts as one block, and so does a run of tool results.
4. It reads the longest entry that it finds, and saves what comes after it, up to its last marker. What
   comes after the last marker is plain input.
5. An entry is kept for five minutes, or for an hour if the marker says `"ttl": "1h"`. That time starts
   again whenever a request uses the entry, and it's counted from the start of that request.
6. A five-minute entry isn't used if a one-hour marker comes after it, because then everything up to that
   marker has to be saved for an hour.
7. A start that is shorter than the model's minimum isn't saved.

One thing the docs don't say: that reading a one-hour entry renews it for an hour, also when the request's
own markers ask for five minutes. They say it only the other way round.

Left out, because the scripted chats don't do it: settings that make the cache miss when they change
(thinking, effort, tool choice, fast mode), automatic caching (an error here), and requests that overlap.
Liber adds a setting with a plan (`thinking.block_binding`). On Opus 5.6 it doesn't make the tools and the
system prompt be saved again; other models weren't checked.

Compared with 40 real requests to Opus 5.6 on 2026-12-31 (cost_check.py): what they read and saved was never
more than 68 tokens away from what this class says. Not covered by that: entries that expire, markers for five
minutes, how far back a marker looks, the shortest start that is saved, and that each model has its own cache.
"""

import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from itertools import accumulate
from typing import Any

from liber.model.cache_lifetime import FIVE_MINUTES, ONE_HOUR

LOOKBACK = 20  # blocks a marker looks back over, its own included
MOST_MARKERS = 4
RUNS = ("tool_use", "tool_result")  # neighbours of the same one of these kinds count as one block

# The shortest start that is saved, in tokens. By model id prefix; the longest match counts.
MINIMUM_TOKENS = {
    "claude-fable-5": 512,
    "claude-mythos-5": 512,
    "claude-opus-5": 512,
    "claude-sonnet-5-6": 512,
    "claude-sonnet-5-5": 512,
    "claude-haiku-5-5": 512,
    "claude-sonnet-5": 1024,
    "claude-sonnet-4-6": 1024,
    "claude-opus-4-8": 1024,
    "claude-opus-4-7": 2048,
    "claude-opus-4-6": 4096,
    "claude-opus-4-5": 4096,
    "claude-haiku-4-5": 4096,
}


@dataclass(frozen=True)
class CacheUse:
    """A request's input tokens, by what the cache did with them. Each kind has its own price."""

    read: int = 0
    written_5m: int = 0
    written_1h: int = 0
    uncached: int = 0

    @property
    def total(self) -> int:
        return self.read + self.written_5m + self.written_1h + self.uncached


@dataclass(frozen=True)
class Block:
    """One block of a request, as the cache sees it."""

    start: str  # a hash of the row up to and including this block: the same only if all of that is the same
    tokens: int
    kind: str  # its `type`; "" for a tool definition
    lifetime: int  # the seconds that its marker asks for; 0 without a marker


@dataclass
class Entry:
    """A saved row of blocks."""

    tokens: int
    lifetime: int  # seconds
    last_used: float


class PromptCache:
    """Give it a chat's requests in order, each with the time it starts at."""

    def __init__(self, count_tokens: Callable[[dict[str, Any]], int] | None = None) -> None:
        """`count_tokens`: the size of a block. Without it, four characters count as a token."""
        self.count_tokens = count_tokens
        self.entries: dict[str, Entry] = {}  # by Block.start

    def send(self, request: dict[str, Any], at: float, counted: list[int] | None = None) -> CacheUse:
        """What a request that starts at `at` (in seconds) reads and saves. Later ones find what it leaves.

        `counted`: how many tokens the request has up to each of its markers, and in all, if the API has
        counted them. Without it, the sizes of the blocks are added up."""
        blocks = blocks_of(request, self.count_tokens)
        refuse_what_the_api_refuses(request, blocks)
        marked = [n for n, block in enumerate(blocks, start=1) if block.lifetime]
        # up_to[n]: the size of the first n blocks. It's needed only where a marker is, or was, and at the end.
        if counted is None:
            up_to = dict(enumerate(accumulate((block.tokens for block in blocks), initial=0)))
        else:
            up_to = {0: 0, **dict(zip([*marked, len(blocks)], counted, strict=True))}
        shortest = minimum_tokens(request["model"])
        markers = [n for n in marked if up_to[n] >= shortest]

        # A, B and C, as the docs call them. As counts of blocks: read up to `a`, saved for an hour up to
        # `b`, and for five minutes up to `c`.
        a = max((self.entry_before(blocks, marker, at) for marker in markers), default=0)
        if a and self.entries[blocks[a - 1].start].lifetime == FIVE_MINUTES and asks_for_an_hour(blocks, markers, a):
            a = max(self.entry_before(blocks, marker, at, only_one_hour=True) for marker in markers)
        b = max((n for n in markers if n > a and blocks[n - 1].lifetime == ONE_HOUR), default=a)
        c = max((n for n in markers if n > b), default=b)
        if a:
            up_to[a] = self.entries[blocks[a - 1].start].tokens  # an earlier request may have had its marker there

        for n in markers:
            block = blocks[n - 1]
            if n > a or not self.alive(block.start, at):
                self.entries[block.start] = Entry(up_to[n], block.lifetime, last_used=at)
        used = [*markers, a] if a else markers
        for n in used:
            self.entries[blocks[n - 1].start].last_used = at  # it keeps the lifetime it was saved for
        return CacheUse(
            read=up_to[a],
            written_1h=up_to[b] - up_to[a],
            written_5m=up_to[c] - up_to[b],
            uncached=up_to[len(blocks)] - up_to[c],
        )

    def entry_before(self, blocks: list[Block], marker: int, at: float, only_one_hour: bool = False) -> int:
        """The nearest entry looking back from block number `marker`, as the number of blocks that it
        covers; 0 if there is none within reach."""
        steps = 0
        kind_after = ""  # the kind of the block just looked at, which comes after this one
        for n in range(marker, 0, -1):
            block = blocks[n - 1]
            if block.kind not in RUNS or block.kind != kind_after:
                steps += 1
            if steps > LOOKBACK:
                return 0
            if self.alive(block.start, at) and not (only_one_hour and self.entries[block.start].lifetime != ONE_HOUR):
                return n
            kind_after = block.kind
        return 0

    def alive(self, start: str, at: float) -> bool:
        entry = self.entries.get(start)
        return entry is not None and at - entry.last_used <= entry.lifetime


def asks_for_an_hour(blocks: list[Block], markers: list[int], after: int) -> bool:
    return any(n > after and blocks[n - 1].lifetime == ONE_HOUR for n in markers)


def blocks_of(request: dict[str, Any], count_tokens: Callable[[dict[str, Any]], int] | None) -> list[Block]:
    """The request as the cache sees it: the tools, the system prompt, then the messages."""
    row = [("tools", tool) for tool in request.get("tools") or []]
    row += [("system", block) for block in as_blocks(request.get("system") or [])]
    row += [(message["role"], block) for message in request["messages"] for block in as_blocks(message["content"])]
    blocks = []
    start = request["model"]
    for place, block in row:
        # Hashed with everything before it. In the order of its keys: the docs warn that clients which
        # shuffle the keys of a tool call miss the cache.
        text = text_of(block)
        start = hashlib.sha256(f"{start} {place} {text}".encode()).hexdigest()
        marker = block.get("cache_control")
        lifetime = 0 if not marker else ONE_HOUR if marker.get("ttl") == "1h" else FIVE_MINUTES
        tokens = count_tokens(block) if count_tokens else tokens_in(text)
        blocks.append(Block(start, tokens, str(block.get("type") or ""), lifetime))
    return blocks


def as_blocks(content: str | list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def text_of(block: dict[str, Any]) -> str:
    """The block as compact JSON, without its marker: a marker isn't part of what is compared."""
    content = {key: value for key, value in block.items() if key != "cache_control"}
    return json.dumps(content, ensure_ascii=False, separators=(",", ":"))


def about_tokens(block: dict[str, Any]) -> int:
    return tokens_in(text_of(block))


def tokens_in(text: str) -> int:
    """Four characters to a token, as Liber's own estimates have it (model/anthropic.estimate_tokens)."""
    return math.ceil(len(text) / 4)


def minimum_tokens(model: str) -> int:
    matches = [prefix for prefix in MINIMUM_TOKENS if model.startswith(prefix)]
    if not matches:
        raise ValueError(f"no minimum length is known for {model}: see MINIMUM_TOKENS")
    return MINIMUM_TOKENS[max(matches, key=len)]


def refuse_what_the_api_refuses(request: dict[str, Any], blocks: list[Block]) -> None:
    """The API answers these with an error, so they can't have a price."""
    if request.get("cache_control"):
        raise ValueError("automatic caching (a marker on the request itself) isn't covered")
    asked = [block.lifetime for block in blocks if block.lifetime]
    if len(asked) > MOST_MARKERS:
        raise ValueError(f"{len(asked)} markers: the API allows {MOST_MARKERS}")
    if asked != sorted(asked, reverse=True):
        raise ValueError("a one-hour marker after a five-minute one: the API wants them the other way round")
    for block in (block for message in request["messages"] for block in as_blocks(message["content"])):
        blank = block.get("type") == "text" and not block["text"]
        if block.get("cache_control") and (blank or block.get("type") == "thinking"):
            raise ValueError(f"a {'blank text' if blank else 'thinking'} block can't be marked")
