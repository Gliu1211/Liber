"""How good the worker's summary prompts are (ARCHITECTURE.md §12, docs/decisions/0033 step 1).

    uv run python -m liber.evals.summaries --live     # about 10 cents

The owner runs it. It uses ANTHROPIC_API_KEY, or asks for the key. It never runs in CI.

Why it exists: Tier 2 shows what a chat is worth after it was summarized, but not which words of the prompt made
the difference. This looks at the summaries themselves. ADR 0033 wants to change the prompts in two steps, and the
check comes before them, so that there are numbers to compare with.

What it does:
1. 36 made-up exchanges (summary_cases.py) go through the worker's own call, `summarize`, ten times each. The same
   exchange gets a different summary each time, so a single one says little.
2. Code reads the summaries:
   - `names_it`: does it say what a word such as "it" stands for? With today's prompt it can't know: the summary
     model sees nothing but the exchange.
   - `wasnt_given`: does it say that something wasn't said, or isn't known?
   - `lost_figures`: which of the figures behind the reply are gone?
3. The report has the counts next to ADR 0033's marks. The summaries themselves are saved with it: they cost money,
   and reading them again doesn't.
"""

import argparse
import asyncio
import io
import json
import os
import re
import sys
from collections import Counter, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import httpx
import httpx2  # the HTTP library the Anthropic SDK is built on; it comes with the SDK

from liber.cache.exchanges import Exchange, completed_exchanges
from liber.config import DEFAULT_PRICING, DEFAULT_SUMMARY_MODEL, Settings
from liber.evals.cost import table
from liber.evals.live import api_key
from liber.evals.summary_cases import LONG_DUMP, NAMED_BEFORE, NOT_NAMED, SHORT_OUTPUT, Case, all_cases
from liber.evals.tier2 import usage_cost
from liber.evals.tier2_api import WorkerMeter
from liber.model.anthropic import parse
from liber.model.items import Item
from liber.worker.client import AnthropicModelClient, ModelClient, ModelReplyRejected, with_retries
from liber.worker.summarize import PROMPT_VERSION, summarize

MODEL = DEFAULT_SUMMARY_MODEL
REPEATS = 10
AT_ONCE = 6  # requests at the same time
# More patient than the worker. A rate limit counts per minute, and a run that has cost money should get to its end.
ATTEMPTS = 8
FIRST_DELAY_SECONDS = 2.0  # then twice as long each time
RESULTS = Path("evals/results")  # git ignores this folder


@dataclass(frozen=True)
class Reply:
    """What the summary model made of one exchange."""

    case: Case
    repeat: int
    topic: str = ""
    summary: str = ""
    problem: str = ""  # why there is no summary

    @property
    def text(self) -> str:
        """As it stands in a frozen block (plan/apply.py)."""
        return f"{self.topic}: {self.summary}" if self.summary else ""


# --- Reading a summary -------------------------------------------------------------------------------------


def names_it(text: str, case: Case) -> bool:
    """Does the text name what "it" stands for in this exchange?"""
    return bool(case.means) and all(re.search(pattern, text, re.IGNORECASE) for pattern in case.means)


# Says that the summary lacks something that was said or done: a name, a value, a reason, "further details". It counts
# even if it's true, as in "answered yes without saying what". If nothing is lacking, it doesn't count: "no other files
# were discussed", "no open questions", "it hasn't been approved". Seven ways to put it, each with examples.
#
# Made with 132 summaries that were read and labelled first: 48 by the worker in Tier 2 ("Done, I rotated it"), and 84
# from the trial in ADR 0033, without the 6 that had other advice. It finds the same 54 that say it, but that's no test
# on new ones. On 45 other real ones ("should we page the database team?") it first found 32 of 40, and one pattern was
# widened for that. Haiku may still find other words. The report shows the words that counted, and all summaries are
# saved, so the others can be read, too.
TELLING = (
    "say|said|state|stating|specif|name|naming|identif|mention|give|giving|provid|describ|detail|discuss|includ"
    "|contain(?!er)|show|record|indicat|explain|clarif|confirm|appear|clear|known|determin|elaborat"
)
WASNT_GIVEN = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # "an unnamed item", "the change is unknown"
        r"\bun(?:specified|named|identified|stated|known|clear)\b",
        # "does not name it", "isn't clear", "cannot be determined", "without saying what", "without further detail"
        rf"(?:\b(?:not|never|cannot|without)|n't)\s+(?:\w+\s+){{0,2}}?(?:{TELLING})\w*",
        # "the options are not part of this exchange"
        r"\bnot\s+(?:in|part\s+of)\s+(?:this|the)\s+exchange\b",
        # "no specific item was named", "no mention of which file"
        r"\bno\s+(?:specific|particular|exact|mention|indication)\b",
        # "no specifics about what was rotated"
        r"\bno\s+(?:\w+\s+)?(?:details?|specifics|information|context)\s+(?:about|on|of|regarding)\b",
        # "no name was given", "neither the person nor the document is named"
        r"\b(?:no|nothing|neither)\b[^.;:]{0,80}?\b(?:was|were|is|are|been)\s+(?:\w+\s+)?"
        r"(?:given|named|specified|stated|provided|identified|described|explained)\b",
        # "no further facts were recorded", "no code, files, or further context were discussed"
        r"\bno\b[^.;:]{0,40}?\b(?:details?|specifics|information|context|facts|names?)\b"
        r"[^.;:]{0,60}?\b(?:discussed|mentioned|recorded|included|shown)\b",
    )
]


def wasnt_given(text: str) -> str:
    """The words with which the text says that something wasn't given, or "" if it doesn't say so."""
    for pattern in WASNT_GIVEN:
        if found := pattern.search(text):
            return " ".join(found.group(0).lower().split())
    return ""


DATE_OR_TIME = re.compile(r"\d{4}-\d\d-\d\d|\d{1,2}:\d\d(?::\d\d)?")
NUMBER = re.compile(
    r"""
    (?<![A-Za-z_.\d]) (?<![A-Za-z]-)                 # not a part of a name: p50, INC-5502
    (\d{1,3}(?:,\d{3})+(?:\.\d+)? | \d+(?:\.\d+)?)   # 1,260,000 or 760 or 4.5
    (?! \d | \.\d | \s?% | \s?percent )              # not a percentage
    (?: \s?(million|[Mk](?![A-Za-z])) )?             # 1.26 million or 5.2k, but not 64 kB
    """,
    re.VERBOSE,
)
TIMES = {"": 1, "k": 1e3, "M": 1e6, "million": 1e6}


def lost_figures(text: str, case: Case) -> list[str]:
    """Which of the figures behind the reply the text doesn't have. A number may be rounded: up to 2% off is still
    the same figure.

    Tier 2 has 45 summaries of the "pool" exchange. Read one by one, 21 of them lack the requests per second, and
    this finds the same 21. Another number of about the same size can hide a loss, though, such as 41 ms of garbage
    collection for 41 ms per query."""
    numbers = [
        float(number.replace(",", "")) * TIMES[unit] for number, unit in NUMBER.findall(DATE_OR_TIME.sub(" ", text))
    ]

    def is_there(way: float | str) -> bool:
        if isinstance(way, str):
            return way in text
        return any(abs(number - way) <= 0.02 * way for number in numbers)

    return [figure for figure, ways in case.figures.items() if not any(is_there(way) for way in ways)]


# --- Asking for the summaries ------------------------------------------------------------------------------


def last_exchange(case: Case) -> Exchange[Item]:
    """The exchange to summarize, cut out of the chat as Liber does it."""
    # It only counts as complete once the user has said something else.
    request = {"model": MODEL, "messages": [*case.messages, {"role": "user", "content": "(the next turn)"}]}
    return completed_exchanges(parse(request).items)[-1]


async def ask(client: ModelClient, case: Case, repeat: int) -> Reply:
    """One summary, as the worker asks for it."""
    call = partial(summarize, client, MODEL, last_exchange(case))
    try:
        written = await with_retries(call, ATTEMPTS, FIRST_DELAY_SECONDS)
    except ModelReplyRejected as error:  # the second time, or a refusal: the worker gives up here, too
        return Reply(case, repeat, problem=str(error))
    return Reply(case, repeat, written.topic, written.summary)


async def ask_for_all(client: AnthropicModelClient, replies: list[Reply]) -> None:
    """Every exchange once, then every exchange again, and so on. So if the run stops early, all of them have been
    asked about equally often."""
    cases = all_cases()
    waiting = deque((case, repeat) for repeat in range(1, REPEATS + 1) for case in cases)

    async def one_after_another() -> None:
        while waiting:
            case, repeat = waiting.popleft()
            replies.append(await ask(client, case, repeat))
            if len(replies) % len(cases) == 0:
                print(f"{len(replies)} of {len(cases) * REPEATS} summaries")

    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(AT_ONCE):
                group.create_task(one_after_another())
    except ExceptionGroup as failed:  # one of them failed for good, and the group has stopped the others
        raise failed.exceptions[0] from None
    finally:
        await client.aclose()


# --- The report --------------------------------------------------------------------------------------------


def report(replies: list[Reply], dollars: float, when: datetime, stopped_by: str | None) -> str:
    """The result as a Markdown page. What matters most comes before the first "##"."""
    cases = all_cases()
    order = {case.name: number for number, case in enumerate(cases)}
    replies = sorted(replies, key=lambda reply: order[reply.case.name])
    pointing_back = in_groups(replies, NAMED_BEFORE, NOT_NAMED)
    first = {reply.case.name: reply for reply in reversed(replies) if reply.summary}
    return "\n".join(
        [
            "# The summary prompts, checked (ADR 0033)",
            "",
            f"{MODEL} with prompt version {PROMPT_VERSION}, {when:%Y-%m-%d %H:%M} UTC: {len(replies)} summaries of "
            f"{len(cases)} made-up exchanges, ${dollars:.2f} at list prices.",
            "",
            *what_is_missing(replies, len(cases) * REPEATS, stopped_by),
            *table(["What is checked", "Summaries", "Result", "Good enough"], marks(replies)),
            "",
            "\"Good enough\" is for the prompts of ADR 0033's steps 2 and 3. Today's prompt isn't expected to get "
            "there: its numbers are the ones to compare with. One mark isn't in the table, that at most 2 of the 90 "
            'summaries "not named before" name something. It\'s about a field that comes with step 2.',
            "",
            '## Exchanges with a word such as "it"',
            "",
            "Code read these summaries, and code can be wrong. These tables show what it made of them.",
            "",
            *table(
                ["Exchange", "Group", "Summaries", "Say what it means", "Say it wasn't given", "Words"],
                [pointing_back_row(name, those) for name, those in by_exchange(pointing_back)],
            ),
            "",
            "## Exchanges with figures behind the reply",
            "",
            *table(
                ["Exchange", "Group", "Summaries", "Have every figure", "Lost"],
                [figures_row(name, those) for name, those in by_exchange(in_groups(replies, LONG_DUMP, SHORT_OUTPUT))],
            ),
            "",
            '## What was read as "it wasn\'t given"',
            "",
            *table(
                ["Words", "Summaries"],
                [[words, str(n)] for words, n in Counter(filter(None, map(denial, pointing_back))).most_common()],
            ),
            "",
            "## One summary of each exchange",
            "",
            *(f"- **{name}:** {reply.text}" for name, reply in sorted(first.items(), key=lambda one: order[one[0]])),
        ]
    )


def in_groups(replies: list[Reply], *groups: str) -> list[Reply]:
    return [reply for reply in replies if reply.case.group in groups]


def by_exchange(replies: list[Reply]) -> list[tuple[str, list[Reply]]]:
    names = dict.fromkeys(reply.case.name for reply in replies)  # each once, in the order of the exchanges
    return [(name, [reply for reply in replies if reply.case.name == name]) for name in names]


def denial(reply: Reply) -> str:
    return wasnt_given(reply.text)


def is_whole(reply: Reply) -> bool:
    """Does it have every figure? One that didn't come has none."""
    return not lost_figures(reply.text, reply.case)


def word_counts(replies: list[Reply]) -> list[int]:
    return [len(reply.text.split()) for reply in replies if reply.summary]


def average(numbers: list[int]) -> float:
    return sum(numbers) / len(numbers) if numbers else 0.0


def what_is_missing(replies: list[Reply], planned: int, stopped_by: str | None) -> list[str]:
    """Comes first, because it makes the numbers mean less (docs/decisions/0029)."""
    lines = []
    if stopped_by:
        lines += [f"**It stopped early** ({stopped_by}), with {len(replies)} of {planned} summaries.", ""]
    if missing := [f"{reply.case.name} ({reply.problem})" for reply in replies if not reply.summary]:
        lines += [f"**No summary came for {len(missing)} of {len(replies)}:** {', '.join(missing)}", ""]
    return lines


def marks(replies: list[Reply]) -> list[list[str]]:
    """The marks of ADR 0033, and where the summaries stand. One that didn't come is never in "Result"."""
    named, dumps, short = (in_groups(replies, group) for group in (NAMED_BEFORE, LONG_DUMP, SHORT_OUTPUT))
    both = in_groups(replies, NAMED_BEFORE, NOT_NAMED)
    pool = [reply for reply in dumps if reply.case.name == "pool"]
    lengths = word_counts(both)

    def row(what: str, those: list[Reply], result: int | str, good_enough: str) -> list[str]:
        return [what, str(len(those)), str(result), good_enough]

    return [
        row(
            'Say what "it" means, where it was named just before',
            named,
            sum(names_it(reply.text, reply.case) for reply in named),
            "at least 143 of 150",
        ),
        row("Say that something wasn't given", both, sum(bool(denial(reply)) for reply in both), "at most 2 of 240"),
        row(
            "Words, on average (longest)",
            both,
            f"{average(lengths):.1f} ({max(lengths, default=0)})",
            "no more than with today's prompt",
        ),
        row("Have every figure, from a long metric dump", dumps, sum(map(is_whole, dumps)), "at least 57 of 60"),
        row("The same, only the one from Tier 2 (pool)", pool, sum(map(is_whole, pool)), "at least 9 of 10"),
        row("Have every figure, from a short tool output", short, sum(map(is_whole, short)), "at least 57 of 60"),
    ]


def pointing_back_row(name: str, replies: list[Reply]) -> list[str]:
    case = replies[0].case
    return [
        name,
        case.group,
        str(len(replies)),
        str(sum(names_it(reply.text, case) for reply in replies)) if case.group == NAMED_BEFORE else "-",
        str(sum(bool(denial(reply)) for reply in replies)),
        f"{average(word_counts(replies)):.1f}",
    ]


def figures_row(name: str, replies: list[Reply]) -> list[str]:
    case = replies[0].case
    lost = Counter(figure for reply in replies if reply.summary for figure in lost_figures(reply.text, case))
    return [
        name,
        case.group,
        str(len(replies)),
        str(sum(map(is_whole, replies))),
        ", ".join(f"{figure} ({count})" for figure, count in lost.most_common()),
    ]


# --- The command -------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m liber.evals.summaries", description=(__doc__ or "").split("\n\n")[0]
    )
    parser.add_argument("--live", action="store_true", help="really ask the summary model (about 10 cents)")
    args = parser.parse_args(argv)
    if not args.live:
        print("This asks a real model for 360 summaries, which costs about 10 cents. Run it with --live.")
        return 2
    if os.environ.get("CI"):
        print("The check of the summary prompts never runs in CI (CLAUDE.md hard rule 7).")
        return 2
    key = api_key()
    if not key.startswith("sk-ant-"):
        print("This needs an Anthropic API key (sk-ant-...), typed in or in ANTHROPIC_API_KEY.")
        return 2
    return check(key)


def check(key: str, results: Path = RESULTS, transport: httpx2.AsyncBaseTransport | None = None) -> int:
    """Run it, and save the summaries and the report. 0 if every summary came. `transport`: tests pass a fake API."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        # Written to a file on Windows, the output can't hold every character that a summary can.
        sys.stdout.reconfigure(errors="replace")
    results.mkdir(parents=True, exist_ok=True)  # if that can't be done, it should show before it costs money
    url = Settings().upstream_base_url  # Liber's own. ANTHROPIC_BASE_URL may name the owner's everyday Liber
    meter = WorkerMeter()
    http = meter.http_client() if transport is None else meter.http_client(transport=transport)
    client = AnthropicModelClient(key, url, http_client=http)
    print(f"Asking {MODEL} at {httpx.URL(url).host} for {len(all_cases()) * REPEATS} summaries. Ctrl+C stops it.")
    replies: list[Reply] = []
    stopped_by = None
    try:
        asyncio.run(ask_for_all(client, replies))
    except KeyboardInterrupt:  # what was sent has cost money, so there is always a report
        stopped_by = "Ctrl+C"
    except Exception as error:
        stopped_by = f"{type(error).__name__}: {error}"
    now = datetime.now(UTC)
    dollars = sum(usage_cost(call.usage, MODEL, DEFAULT_PRICING) or 0.0 for call in meter.calls)
    text = report(replies, dollars, now, stopped_by)
    top, _, _ = text.partition("\n## ")
    print(f"\n{top}")
    path = results / f"summaries-{now:%Y-%m-%d-%H%M%S}.md"
    saved = {
        "date": now.isoformat(timespec="seconds"),
        "model": MODEL,
        "prompt_version": PROMPT_VERSION,
        "dollars": dollars,
        "stopped_by": stopped_by,
        "replies": [
            {
                "exchange": reply.case.name,
                "repeat": reply.repeat,
                "topic": reply.topic,
                "summary": reply.summary,
                "problem": reply.problem,
            }
            for reply in replies
        ],
    }
    path.with_suffix(".json").write_text(json.dumps(saved, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    path.write_text(text + "\n", encoding="utf-8")
    print(f"Saved as {path}, with all summaries in the .json file next to it. Your key isn't in them.")
    return 0 if stopped_by is None and all(reply.summary for reply in replies) else 1


if __name__ == "__main__":
    sys.exit(main())
