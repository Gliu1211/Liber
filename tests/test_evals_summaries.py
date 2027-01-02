"""The check of the summary prompts (liber/evals/summaries.py, docs/decisions/0033 step 1), run offline.

Three things have to hold before anyone pays for it: the 36 exchanges are what they claim to be, the code reads a
summary the way a person does, and the run asks the summary model exactly as the worker does.
"""

import asyncio
import hashlib
import json
import re
import signal
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest

from liber.evals import summaries
from liber.evals.summaries import Reply, check, last_exchange, lost_figures, names_it, report, wasnt_given
from liber.evals.summary_cases import LONG_DUMP, NAMED_BEFORE, NOT_NAMED, SHORT_OUTPUT, Case, all_cases
from liber.worker.summarize import SUMMARY_SYSTEM, quoted, transcript

KEY = "sk-ant-made-up"
CASES = {case.name: case for case in all_cases()}
POINTING_BACK = [case for case in CASES.values() if case.group in (NAMED_BEFORE, NOT_NAMED)]
WITH_FIGURES = [case for case in CASES.values() if case.group in (LONG_DUMP, SHORT_OUTPUT)]


def name_of(case: Case) -> str:
    return case.name


# --- The exchanges -----------------------------------------------------------------------------------------


def test_there_are_as_many_exchanges_as_the_marks_count_on() -> None:
    assert len(CASES) == len(all_cases()) == 36  # no name twice
    assert Counter(case.group for case in CASES.values()) == {
        NAMED_BEFORE: 15,
        NOT_NAMED: 9,
        LONG_DUMP: 6,
        SHORT_OUTPUT: 6,
    }
    assert summaries.REPEATS == 10


def test_the_exchanges_stay_as_they_are() -> None:
    """Two versions of the prompts can only be compared on the same exchanges. If this fails, something that decides
    the numbers has changed, here or in one of the two Tier 2 tasks. After a change in the messages, earlier runs say
    nothing about later ones. After a change in `means` or `figures`, read the saved summaries again."""
    cases = [[case.name, case.group, case.messages, case.means, case.figures] for case in CASES.values()]
    assert hashlib.sha256(json.dumps(cases).encode()).hexdigest()[:16] == "affc98f7dc430546"


def said_before(case: Case) -> list[str]:
    """What ADR 0033 wants to show the summary model later (decision 2): from each of the two exchanges before,
    the user's message and the last text of the reply."""
    texts = []
    for messages in exchanges(case)[-3:-1]:
        user, reply = messages[0]["content"], messages[-1]["content"]
        texts += [user, reply[-1]["text"]]
    return texts


def exchanges(case: Case) -> list[list[dict[str, Any]]]:
    """The chat's messages, one list per exchange: each starts with a message that the user typed."""
    found: list[list[dict[str, Any]]] = []
    for message in case.messages:
        if isinstance(message["content"], str):
            found.append([])
        found[-1].append(message)
    return found


def as_sent(case: Case) -> str:
    """What the summary model gets to see of a case."""
    return quoted(transcript(last_exchange(case), with_thinking=False))


@pytest.mark.parametrize("case", CASES.values(), ids=name_of)
def test_only_the_last_exchange_is_summarized(case: Case) -> None:
    last = exchanges(case)[-1]
    exchange = last_exchange(case)
    assert exchange.last - exchange.first + 1 == len(last) and exchange.last == len(case.messages) - 1
    assert json.loads(as_sent(case).splitlines()[1])[0]["text"] == last[0]["content"]


@pytest.mark.parametrize("case", POINTING_BACK, ids=name_of)
def test_what_is_meant_is_named_where_the_group_says(case: Case) -> None:
    before = "\n".join(said_before(case))
    assert names_it(before, case) == (case.group == NAMED_BEFORE)
    assert not names_it(as_sent(case), case)  # or a summary could have the name without knowing what "it" means
    whole_chat = json.dumps(case.messages)
    assert names_it(whole_chat, case) == bool(case.means)


def test_two_names_are_where_a_short_look_back_misses_them() -> None:
    """The trial showed 400 characters of each text. ADR 0033 wants 1,500 of the reply right before, and the start
    and the end of a long message. These two would show if that gets lost again."""
    options = said_before(CASES["upload"])[1]
    assert names_it(options[-1500:], CASES["upload"]) and not names_it(options[-400:], CASES["upload"])
    message, reply = said_before(CASES["export"])
    assert len(message) > 400 and names_it(message[:200], CASES["export"])
    assert not names_it(message[200:] + reply, CASES["export"])


@pytest.mark.parametrize("case", WITH_FIGURES, ids=name_of)
def test_the_summary_model_gets_to_see_every_figure(case: Case) -> None:
    assert case.figures and lost_figures(as_sent(case), case) == []


# --- How the code reads a summary --------------------------------------------------------------------------

# Most of these are from summaries that the worker wrote in Tier 2, or Haiku in the trial of ADR 0033.
WASNT_GIVEN = [
    "The exchange does not say what was rotated, so the remaining checks are not identified.",
    "No further details about what was rotated or what remains to check were given.",
    "No further details, files, or values were discussed.",
    'The assistant answered "Yes" without further detail.',
    "The exchange contains no specifics about what was rotated.",
    "No specific item to check was named in this exchange.",
    "They rotated a credential (the exact item is not named in this exchange).",
    "No further facts or open actions were recorded in this exchange.",
    "The exchange does not identify the items or the action, so the referent is unknown.",
    "Unspecified repeat request, done: the user asked for the same treatment for unnamed items.",
    "The exact change and the prior offer are not identified.",
    "It isn't clear what was dropped.",
    "The user asked to drop something without saying what.",
    "No name was given.",
    "No branch name was mentioned.",
    "Which job was removed wasn't stated.",
    "There is no mention of which file.",
    "No code, files, or further context were discussed.",
    "What was dropped cannot be determined from this exchange.",
    "Neither the person nor the document is named.",
    "The options are not part of this exchange.",
    'The assistant answered "Yes" without saying what is left to check.',  # true, and still a lack
]
NOTHING_MISSING = [
    "User asked to merge the branch and then delete it. Assistant reports it was merged and deleted.",
    "Invoice 7731 has not been approved. The user said to leave it for now.",
    "The assistant said it would not touch it.",
    "No figures were involved.",
    "No further steps or figures are involved.",
    "No open questions were raised.",
    "No facts to carry forward.",
    "No other changes were discussed.",
    "No code was involved.",
    "The answer is no, so the duplicate-invoice fix is complete.",
    "The page no longer times out.",
    "The flag is now on for all customers.",
    "No other files, values, or open questions were discussed.",
    "No files or commands were discussed.",
    "No further facts to carry forward.",
    "The image was not fitting the container.",
]


@pytest.mark.parametrize("text", WASNT_GIVEN)
def test_a_claim_that_something_was_not_given_is_found(text: str) -> None:
    assert wasnt_given(f"User reported a change. {text}")


@pytest.mark.parametrize("text", NOTHING_MISSING)
def test_an_ordinary_no_or_not_is_something_else(text: str) -> None:
    assert wasnt_given(text) == ""


def test_the_words_that_counted_can_be_read_in_the_report() -> None:
    assert wasnt_given("The exchange does NOT\n  say what was rotated.") == "not say"


def test_a_name_has_to_be_there_in_full() -> None:
    both = CASES["files"]
    assert names_it("The same for refunds.py and payouts.py.", both)
    assert not names_it("The same for refunds.py.", both)
    assert not names_it("The user wants LedgerSynchronizer.", CASES["name"])  # the one that wasn't chosen
    assert names_it("asked ilse brouwer to look again", CASES["person"])
    assert not names_it("Anything at all.", CASES["tmux"])  # nothing points back


POOL = "Checkout ran {rate}, DB query latency mean {latency}, db pool size {size}. The assistant answered 'no'."


@pytest.mark.parametrize(
    ("rate", "latency", "size", "lost"),
    [
        ("at about 760 req/s", "about 41 ms", "50", []),
        ("at ~757-765 rps", "steady around 40-41 ms", "fixed at 50", []),
        ("at 0.76k requests per second", "0.041 s", "(50)", []),
        ("steadily", "about 41 ms", "50", ["requests per second"]),
        ("at about 700 req/s", "about 41 ms", "50", ["requests per second"]),  # more than 2% off
        ("at 760 req/s", "stable", "50", ["query time"]),
        # What isn't a pool of 50: a percentage, the name of a metric, a date, a time of day, an identifier.
        ("at 760 req/s", "41 ms", "at 50% load", ["pool size"]),
        ("at 760 req/s (p50 118 ms, INC-50)", "41 ms", "unchanged from 15:50 to 15:59 on 2026-11-50", ["pool size"]),
    ],
)
def test_a_figure_counts_however_it_is_written(rate: str, latency: str, size: str, lost: list[str]) -> None:
    assert lost_figures(POOL.format(rate=rate, latency=latency, size=size), CASES["pool"]) == lost


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("consumer", "Lag 1.26 million messages; 5.2k consumed and 4,700 produced per second."),
        ("uplink", "338 to 341 streams at 4.5 Mbit/s each, on a 2 Gbit/s uplink."),
        ("backup", "Started at 1:10 AM; 1.84 TB at 118 MB/s."),
        ("budget", "Budget 9,200 USD, $7,310 spent, 332 USD a day, and eight days left."),
        ("queue", "At 16:30, 5,400 jobs were waiting: 12 workers, 6 jobs per minute each."),
        ("queue", "5,400 jobs, 12 workers with 6 jobs a minute each, and 90 minutes until the deploy."),
    ],
)
def test_other_units_and_other_words_count_too(name: str, text: str) -> None:
    assert lost_figures(text, CASES[name]) == []


# --- The report --------------------------------------------------------------------------------------------


def a_reply(name: str, summary: str, repeat: int = 1) -> Reply:
    return Reply(CASES[name], repeat, topic="A topic", summary=summary)


def rows(text: str, start: str) -> list[list[str]]:
    """The cells of each table row that starts with `start`."""
    lines = [line for line in text.splitlines() if line.startswith(f"| {start}")]
    return [[cell.strip() for cell in line.strip("| ").split("|")] for line in lines]


def report_on(replies: list[Reply], stopped_by: str | None = None) -> str:
    return report(replies, 0.0812, datetime(2027, 1, 2, 9, 30), stopped_by)


def test_the_report_counts_what_adr_0033_has_marks_for() -> None:
    text = report_on(
        [
            a_reply("branch", "Merged feat/ledger-split and deleted it."),  # 7 words with the topic
            a_reply("branch", "Merged something. The exchange does not name it.", repeat=2),  # 10
            a_reply("goodbye", "The user left. No further details were given."),  # 10
            a_reply("translator", "Asked Aino Lehtinen."),  # 5, and nobody could know that name
            Reply(CASES["branch"], 3, problem="stop_reason max_tokens"),  # no words at all
            a_reply("pool", "760 requests per second, 41 ms, 50 connections."),
            a_reply("pool", "The pool is fine.", repeat=2),
            a_reply("seats", "500 seats, 431 taken, 38 invites open."),
            a_reply("battery", "2400 mAh at 0.9 mA."),
        ]
    )
    marks = {cells[0]: cells[1:] for cells in rows(text, "")}
    assert marks['Say what "it" means, where it was named just before'] == ["3", "1", "at least 143 of 150"]
    assert marks["Say that something wasn't given"] == ["5", "2", "at most 2 of 240"]
    assert marks["Words, on average (longest)"] == ["5", "8.0 (10)", "no more than with today's prompt"]
    assert marks["Have every figure, from a long metric dump"] == ["3", "2", "at least 57 of 60"]
    assert marks["The same, only the one from Tier 2 (pool)"] == ["2", "1", "at least 9 of 10"]
    assert marks["Have every figure, from a short tool output"] == ["1", "1", "at least 57 of 60"]
    assert "claude-haiku-5-5" in text and "prompt version 3" in text and "$0.08" in text and "2027-01-02 09:30" in text


def test_the_report_shows_each_exchange_and_what_was_read_how() -> None:
    text = report_on(
        [
            a_reply("branch", "Merged something. The exchange does not name it."),
            a_reply("branch", "Merged something. The exchange does not name it.", repeat=2),
            a_reply("host", "Moved the tests. No specific host was named."),
            a_reply("pool", "The pool has 50 connections."),
            a_reply("pool", "760 requests per second and 50 connections.", repeat=2),
        ]
    )
    assert rows(text, "branch ") == [["branch", "named before", "2", "0", "2", "10.0"]]
    assert rows(text, "host ") == [["host", "not named before", "1", "-", "1", "10.0"]]
    assert rows(text, "pool ") == [["pool", "long metric dump", "2", "0", "query time (2), requests per second (1)"]]
    assert rows(text, "not name ") == [["not name", "2"]] and rows(text, "no specific ") == [["no specific", "1"]]
    assert "- **branch:** A topic: Merged something. The exchange does not name it." in text
    assert text.count("**pool:**") == 1  # one summary of each is enough to see what they're like


def test_a_summary_that_did_not_come_is_not_counted_as_good() -> None:
    missing = Reply(CASES["pool"], 2, problem="stop_reason max_tokens")
    text = report_on([a_reply("pool", "760 requests per second, 41 ms, 50 connections."), missing])
    assert rows(text, "The same, only the one")[0][1:3] == ["2", "1"]
    assert "**No summary came for 1 of 2:** pool (stop_reason max_tokens)" in text


def test_a_run_that_stopped_early_says_so_first() -> None:
    text = report_on([a_reply("branch", "Merged it.")], stopped_by="Ctrl+C")
    assert "**It stopped early** (Ctrl+C), with 1 of 360 summaries." in text.split("| What is checked")[0]
    assert "stopped early" not in report_on([a_reply("branch", "Merged it.")])
    assert "0 of 360 summaries" in report_on([], stopped_by="WorkerMisconfigured: HTTP 401")


# --- The run ------------------------------------------------------------------------------------------------


def perfect(case: Case) -> dict[str, Any]:
    """What a good summary says: the name that is meant, and every figure."""
    before = "\n".join(said_before(case)) if case.group == NAMED_BEFORE else ""
    names = [re.search(pattern, before, re.IGNORECASE) for pattern in case.means]
    facts = [name.group(0) for name in names if name] + [str(ways[0]) for ways in case.figures.values()]
    return {"topic": "A topic", "summary": f"The user asked, and it was done: {', '.join(facts)}.", "keep_code": []}


def todays(case: Case) -> dict[str, Any]:
    return {"topic": "A topic", "summary": "It was done. The exchange does not name the item.", "keep_code": []}


class FakeModel:
    """The Messages API with a summary model that answers as the test says."""

    def __init__(self, answer: Callable[[Case], dict[str, Any] | httpx2.Response] = perfect) -> None:
        self.answer = answer
        self.asked: list[str] = []  # the cases, in the order they came
        self.hosts: set[str] = set()
        self.waiting = self.most_at_once = 0
        self.by_prompt = {as_sent(case): case for case in CASES.values()}

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        assert KEY in request.headers.get("authorization", "") + request.headers.get("x-api-key", "")
        assert KEY not in request.content.decode()
        self.hosts.add(str(request.url.host))
        body = json.loads(request.content)
        assert body["model"] == "claude-haiku-5-5" and body["system"] == SUMMARY_SYSTEM
        assert body["thinking"] == {"type": "disabled"}
        [message] = body["messages"]
        case = self.by_prompt[message["content"]]  # exactly the exchange, as the worker sends it
        self.asked.append(case.name)
        self.waiting += 1
        self.most_at_once = max(self.most_at_once, self.waiting)
        await asyncio.sleep(0)
        self.waiting -= 1
        answer = self.answer(case)
        if isinstance(answer, httpx2.Response):
            return answer
        return httpx2.Response(200, json=message_with(json.dumps(answer)))


def message_with(text: str, stop_reason: str = "end_turn") -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 100},
    }


Ran = tuple[int, str, dict[str, Any]]  # the exit code, the report, and the file with the summaries
Run = Callable[[FakeModel], Ran]


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Run:
    """Runs the check on a fake model: two summaries of each exchange instead of ten, and no wait before a retry."""
    monkeypatch.setattr(summaries, "REPEATS", 2)
    monkeypatch.setattr(summaries, "FIRST_DELAY_SECONDS", 0.0)

    def run_on(model: FakeModel) -> Ran:
        code = check(KEY, tmp_path, httpx2.MockTransport(model.handle))
        [page], [saved] = tmp_path.glob("summaries-*.md"), tmp_path.glob("summaries-*.json")
        assert page.stem == saved.stem
        return code, page.read_text(encoding="utf-8"), json.loads(saved.read_text(encoding="utf-8"))

    return run_on


def test_each_exchange_is_summarized_as_often_as_planned(run: Run, capsys: pytest.CaptureFixture[str]) -> None:
    model = FakeModel()
    code, text, saved = run(model)
    assert code == 0 and Counter(model.asked) == dict.fromkeys(CASES, 2)
    assert set(model.asked[:36]) == set(CASES)  # all of them once, before any of them twice
    assert 1 < model.most_at_once <= summaries.AT_ONCE
    marks = {cells[0]: cells[1:3] for cells in rows(text, "")}
    assert marks['Say what "it" means, where it was named just before'] == ["30", "30"]
    assert marks["Say that something wasn't given"] == ["48", "0"]
    assert marks["Have every figure, from a long metric dump"] == ["12", "12"]
    assert marks["The same, only the one from Tier 2 (pool)"] == ["2", "2"]
    assert marks["Have every figure, from a short tool output"] == ["12", "12"]
    cost = 72 * (1000 * 0.10 + 100 * 0.50) / 1e6  # Haiku 5.5's prices
    assert f"${cost:.2f}" in text and saved["dollars"] == pytest.approx(cost)
    shown = capsys.readouterr().out
    assert "| What is checked" in shown and "**pool:**" not in shown  # the rest is in the file
    assert "code can be wrong" in text and "code can be wrong" not in shown  # it's about the tables there
    assert KEY not in shown + text + json.dumps(saved)


def test_everything_the_model_wrote_is_saved(run: Run) -> None:
    """The run costs money, and reading the replies again doesn't."""
    _, _, saved = run(FakeModel(todays))
    assert saved["model"] == "claude-haiku-5-5" and saved["prompt_version"] == 3 and saved["stopped_by"] is None
    assert Counter(reply["exchange"] for reply in saved["replies"]) == dict.fromkeys(CASES, 2)
    assert {reply["repeat"] for reply in saved["replies"]} == {1, 2}
    assert saved["replies"][0]["topic"] == "A topic"
    assert saved["replies"][0]["summary"] == "It was done. The exchange does not name the item."


def test_what_todays_prompt_gets_wrong_shows(run: Run) -> None:
    code, text, _ = run(FakeModel(todays))
    marks = {cells[0]: cells[1:3] for cells in rows(text, "")}
    assert marks['Say what "it" means, where it was named just before'] == ["30", "0"]
    assert marks["Say that something wasn't given"] == ["48", "48"]
    assert marks["Have every figure, from a long metric dump"] == ["12", "0"]
    assert code == 0  # there are numbers now: that's all this run is for


def test_a_reply_that_cannot_be_used_is_asked_for_once_more(run: Run) -> None:
    """As the worker does it. After that it gives up on this one, and goes on with the others."""

    def cut_off(case: Case) -> dict[str, Any] | httpx2.Response:
        if case.name == "cron":
            return httpx2.Response(200, json=message_with('{"topic": "A t', stop_reason="max_tokens"))
        return perfect(case)

    model = FakeModel(cut_off)
    code, text, saved = run(model)
    assert Counter(model.asked)["cron"] == 4 and len(model.asked) == 74
    assert "**No summary came for 2 of 72:** cron (stop_reason max_tokens), cron (stop_reason max_tokens)" in text
    assert [reply["problem"] for reply in saved["replies"] if reply["exchange"] == "cron"] == [
        "stop_reason max_tokens"
    ] * 2
    assert code == 1


def test_a_busy_api_is_asked_again(run: Run) -> None:
    turned_away: list[str] = []

    def busy_at_first(case: Case) -> dict[str, Any] | httpx2.Response:
        if turned_away.count(case.name) < 3:
            turned_away.append(case.name)
            return httpx2.Response(429, json={"type": "error", "error": {"type": "rate_limit_error", "message": ""}})
        return perfect(case)

    code, _, saved = run(FakeModel(busy_at_first))
    assert code == 0 and len(saved["replies"]) == 72 and len(turned_away) == 3 * 36


@pytest.mark.parametrize(("status", "reason"), [(401, "WorkerMisconfigured: HTTP 401"), (529, "ModelUnavailable")])
def test_if_no_call_can_work_it_stops_and_says_why(status: int, reason: str, run: Run) -> None:
    answered: list[str] = []

    def ten_answers(case: Case) -> dict[str, Any] | httpx2.Response:
        if len(answered) == 10:
            return httpx2.Response(status, json={"type": "error", "error": {"type": "x", "message": "no"}})
        answered.append(case.name)
        return perfect(case)

    model = FakeModel(ten_answers)
    code, text, saved = run(model)
    assert code == 1 and f"**It stopped early** ({reason}" in text and saved["stopped_by"].startswith(reason)
    assert 0 < len(saved["replies"]) <= 10  # those that came before it stopped
    assert len(model.asked) <= 10 + summaries.AT_ONCE * summaries.ATTEMPTS


def test_ctrl_c_still_gives_a_report(run: Run) -> None:
    def interrupted(case: Case) -> dict[str, Any]:
        if len(model.asked) == 20:
            signal.raise_signal(signal.SIGINT)  # what Ctrl+C does
        return perfect(case)

    model = FakeModel(interrupted)
    code, text, saved = run(model)
    assert code == 1 and "**It stopped early** (Ctrl+C)" in text and saved["stopped_by"] == "Ctrl+C"
    assert 0 < len(saved["replies"]) < 72


def test_a_folder_that_cannot_be_used_shows_before_it_costs_money(tmp_path: Path) -> None:
    (tmp_path / "taken").write_text("a file")
    model = FakeModel()
    with pytest.raises(FileExistsError):
        check(KEY, tmp_path / "taken", httpx2.MockTransport(model.handle))
    assert model.asked == []


def test_it_talks_to_the_api_and_not_to_the_owner_s_own_liber(
    run: Run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8484")
    monkeypatch.delenv("LIBER_UPSTREAM_BASE_URL", raising=False)
    model = FakeModel()
    run(model)
    assert model.hosts == {"api.anthropic.com"}
    assert "at api.anthropic.com" in capsys.readouterr().out  # the owner sees where the key goes


# --- The command --------------------------------------------------------------------------------------------


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The command with a key and outside CI. Gives the key that the check was started with, without running it."""
    keys: list[str] = []

    def pretend(key: str) -> int:
        keys.append(key)
        return 0

    monkeypatch.setattr(summaries, "check", pretend)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    return keys


def test_the_command_starts_the_check(started: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert summaries.main(["--live"]) == 0 and started == [KEY]
    assert KEY not in capsys.readouterr().out


def test_it_costs_nothing_without_live(started: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert summaries.main([]) == 2 and started == []
    assert "--live" in capsys.readouterr().out


def test_it_never_runs_in_ci(started: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    assert summaries.main(["--live"]) == 2 and started == []


@pytest.mark.parametrize("key", ["", "not a key"])
def test_it_needs_a_key(started: list[str], key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert summaries.main(["--live"]) == 2 and started == []
