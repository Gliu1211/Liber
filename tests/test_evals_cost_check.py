"""The paid check of the cost calculator (liber/evals/cost_check.py), run offline.

A fake API counts tokens, keeps a cache, and answers like a model that reads the log. If it follows the
documented rules, the check has to pass. If it breaks one of them, the check has to fail and say which.
"""

import asyncio
import io
import json
import re
import signal
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx
import pytest

from liber.evals import cost, cost_check
from liber.evals.cost_check import TOLERANCE, Checked, WatchedApi, check, page_number
from liber.evals.prompt_cache import CacheUse, PromptCache, about_tokens, blocks_of
from liber.evals.tier2_api import HttpMessagesApi
from liber.plan import commands
from liber.plan.thinking import BINDING_BETA

KEY = "sk-ant-made-up"
OPUS = "claude-opus-5-6"
ONE_HOUR = {"type": "ephemeral", "ttl": "1h"}

Body = dict[str, Any]


class FakeApi:
    """The Messages API, as far as the check needs it."""

    def __init__(self) -> None:
        self.cache = PromptCache()
        self.sent: list[Body] = []  # the requests that cost money
        self.uses: list[CacheUse] = []  # what it charged for each of them
        self.outputs: list[int] = []  # and the tokens of its answers
        self.hosts: set[str] = set()

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == KEY
        assert KEY not in request.content.decode()
        self.hosts.add(str(request.url.host))
        body = json.loads(request.content)
        if "block_binding" in body.get("thinking", {}) and request.headers.get("anthropic-beta") != BINDING_BETA:
            return refused("thinking.block_binding: Extra inputs are not permitted")
        if request.url.path == "/v1/messages/count_tokens":
            if "max_tokens" in body:
                return refused("max_tokens: Extra inputs are not permitted")
            return httpx.Response(200, json={"input_tokens": self.count(body)})
        assert request.url.path == "/v1/messages"
        return self.answer(body)

    def answer(self, body: Body) -> httpx.Response:
        self.sent.append(body)
        use = self.cache.send(self.as_cached(body), at=len(self.sent))
        self.uses.append(use)
        thought = {"type": "thinking", "thinking": "", "signature": f"thought {len(self.sent)}, " * 50}
        content = [thought, *self.reply(body)]
        self.outputs.append(sum(about_tokens(block) for block in content))
        usage = {
            "input_tokens": use.uncached,
            "cache_read_input_tokens": use.read,
            "cache_creation_input_tokens": use.written_5m + use.written_1h,
            "cache_creation": {
                "ephemeral_5m_input_tokens": use.written_5m,
                "ephemeral_1h_input_tokens": use.written_1h,
            },
            "output_tokens": self.outputs[-1],
            "output_tokens_details": {"thinking_tokens": about_tokens(thought)},
        }
        stop = "tool_use" if content[-1]["type"] == "tool_use" else "end_turn"
        return httpx.Response(200, json={"role": "assistant", "content": content, "stop_reason": stop, "usage": usage})

    # --- What a test can change ---

    def count(self, body: Body) -> int:
        """The real count is "an estimate", so this one is a little off."""
        return size(body) + 3

    def as_cached(self, body: Body) -> Body:
        """The request as the cache sees it."""
        return body

    def reply(self, body: Body) -> list[Body]:
        """Asks for the page that the question or the last page names. After the last one, it answers."""
        asked = re.findall(r"(?:Start|Go on) with page (\d+)", json.dumps(body["messages"][-1]))
        return [self.call(int(asked[-1]))] if asked else [{"type": "text", "text": "4711"}]

    def call(self, page: int, number: int = 0) -> Body:
        call_id = f"toolu_{len(self.sent)}_{number}"
        return {"type": "tool_use", "id": call_id, "name": "read_page", "input": {"page": page}}


def size(body: Body) -> int:
    return sum(block.tokens for block in blocks_of(body, None))


def refused(message: str) -> httpx.Response:
    return httpx.Response(400, json={"type": "error", "error": {"message": message}})


@dataclass
class Ran:
    passed: bool
    report: str
    api: FakeApi

    def answer(self, question: int) -> str:
        """The line that answers one of the ADR's questions."""
        return next(line for line in self.report.splitlines() if line.startswith(f"{question}. "))

    def rows(self) -> list[list[int]]:
        """The table of all requests, without the column with the part's name: the number, the tokens as counted
        and as charged; read, calculated and charged; written, calculated, and charged for an hour and for five
        minutes; not cached; off by."""
        lines = [line for line in self.report.splitlines() if re.match(r"\| \d+ \|", line)]
        cells = [line.replace(",", "").strip("| ").split(" | ") for line in lines]
        return [[int(cell) for cell in [row[0], *row[2:]]] for row in cells]


def run(api: FakeApi, folder: Path, model: str = OPUS) -> Ran:
    code = check(model, KEY, folder, httpx.MockTransport(api.handle))
    (saved,) = folder.glob("cost-check-*.md")
    report = saved.read_text(encoding="utf-8")
    assert KEY not in report
    return Ran(code == 0, report, api)


@pytest.fixture(scope="module")
def as_documented(tmp_path_factory: pytest.TempPathFactory) -> Ran:
    """A run against an API that does what the docs say."""
    return run(FakeApi(), tmp_path_factory.mktemp("results"))


# --- What is sent --------------------------------------------------------------------------------------------


def is_edited(body: Body) -> bool:
    return "block_binding" in body["thinking"]


def questions(bodies: list[Body]) -> list[str]:
    """The last block of each request that starts a turn."""
    latest = [body["messages"][-1]["content"][-1] for body in bodies]
    return [block["text"] for block in latest if block["type"] == "text"]


def test_the_chat_goes_on_twice_from_the_same_point(as_documented: Ran) -> None:
    sent = as_documented.api.sent
    assert len(sent) == 40
    grown, alone, with_plans = sent[:16], sent[16:28], sent[28:]
    assert not any(is_edited(body) for body in [*grown, *alone])
    assert all(is_edited(body) for body in with_plans)
    # The one without a plan carries on where the first part ended.
    assert alone[0]["messages"][: len(grown[-1]["messages"])] == unmarked(grown[-1]["messages"])
    # The same questions about the same pages, once without a plan and once with.
    assert questions(alone) == questions(with_plans)
    assert len(set(questions(sent))) == 8
    # The one with plans knows nothing about the other.
    assert questions(alone)[0] in json.dumps(with_plans[0]["messages"])
    assert questions(alone)[1] not in json.dumps(with_plans[0]["messages"])


def unmarked(messages: list[Body]) -> list[Body]:
    """The messages without cache markers: the client moves its marker to the newest message."""
    return [
        {
            **message,
            "content": [{k: v for k, v in block.items() if k != "cache_control"} for block in message["content"]],
        }
        for message in messages
    ]


def test_every_request_has_claude_code_s_markers_for_one_hour(as_documented: Ran) -> None:
    for body in as_documented.api.sent:
        row = [*body["tools"], *body["system"], *(b for message in body["messages"] for b in message["content"])]
        marked = [n for n, block in enumerate(row) if "cache_control" in block]
        assert marked == [2, 3, len(row) - 1]  # one tool and three blocks of system prompt; the newest block
        assert all(row[n]["cache_control"] == ONE_HOUR for n in marked)


def test_it_is_large_enough_for_a_clear_answer(as_documented: Ran) -> None:
    """ADR 0030: about 60,000 tokens, and at least 5,000 for the system prompt with the tools, and for the
    first plan's frozen block. Four characters count as a token here. The real API counts more."""
    sent = as_documented.api.sent
    assert 45_000 <= size(sent[15]) <= 55_000
    assert sum(about_tokens(block) for block in [*sent[0]["tools"], *sent[0]["system"]]) >= 5000
    first, second = sent[28]["messages"][0]["content"], sent[34]["messages"][0]["content"]
    assert about_tokens(first[0]) >= 5000
    # The second plan leaves the first one's frozen block as it was (D5) and adds its own.
    assert second[0] == first[0]
    assert "summary" in second[1]["text"] and second[1] not in first


def test_the_model_has_to_read_a_page_to_know_the_next_one() -> None:
    """Otherwise it could ask for several at once, and there would be fewer requests to check."""
    pages = [page_number(count) for count in range(1, 31)]
    assert len(set(pages)) == 30
    assert all(abs(later - earlier) > 1 for earlier, later in pairwise(pages))


def test_a_second_run_within_the_hour_finds_nothing_of_the_first(tmp_path: Path) -> None:
    api = FakeApi()
    assert run(api, tmp_path / "first").passed
    again = run(api, tmp_path / "second")
    assert again.passed
    assert api.uses[40].read == 0


# --- What it says --------------------------------------------------------------------------------------------


def test_it_passes_if_the_api_follows_the_documented_rules(as_documented: Ran) -> None:
    assert as_documented.passed
    assert "**Passed.**" in as_documented.report
    assert "**No.**" in as_documented.answer(1)
    assert "**No.**" in as_documented.answer(2)


def test_the_report_has_what_the_api_charged_for(as_documented: Ran) -> None:
    api, rows = as_documented.api, as_documented.rows()
    assert [row[0] for row in rows] == list(range(1, 41))
    for row, use in zip(rows, api.uses, strict=True):
        _, counted, total, would_read, read, would_write, written_1h, written_5m, uncached, off_by = row
        assert CacheUse(read, written_5m, written_1h, uncached) == use
        assert total == use.total and counted == would_read + would_write == total + 3
        assert off_by == max(abs(would_read - read), abs(would_write - written_1h))


def test_what_the_calculator_says_does_not_come_from_what_was_charged(as_documented: Ran) -> None:
    """The fake API's count is 3 tokens too high, and that has to show. Except for the system prompt: what the
    count adds to every request is taken off there."""
    assert "The largest difference is 3 tokens" in as_documented.report
    numbers = re.search(
        r"read ([\d,]+) tokens from the cache\. Yes would be 0, and no ([\d,]+)\.", as_documented.answer(1)
    )
    assert numbers is not None and numbers[1] == numbers[2]


@pytest.mark.parametrize("kind", ["read", "written_5m", "written_1h", "uncached"])
def test_a_difference_of_any_kind_counts(kind: str) -> None:
    assert Checked("growing", CacheUse(), CacheUse(**{kind: 600}), output=0, reasoning=0).off_by == 600


class ResetByTheSetting(FakeApi):
    """Question 1 the other way: the thinking setting comes before the tools, so a new one changes it all."""

    def as_cached(self, body: Body) -> Body:
        return {**body, "tools": [{"name": "setting", **body["thinking"]}, *body["tools"]]}


class ReadsTheFrozenBlock(FakeApi):
    """Question 2 the other way: something is also saved at the end of the first plan's frozen block."""

    def as_cached(self, body: Body) -> Body:
        if not is_edited(body):
            return body
        first, *others = body["messages"]
        frozen, *rest = first["content"]
        return {**body, "messages": [{**first, "content": [{**frozen, "cache_control": ONE_HOUR}, *rest]}, *others]}


class ForgetsOnce(FakeApi):
    """Something else: the first request with the second plan finds nothing at all in the cache."""

    def answer(self, body: Body) -> httpx.Response:
        if len(self.sent) == 34:
            self.cache = PromptCache()
        return super().answer(body)


@pytest.mark.parametrize(
    ("api", "answers", "request_number"),
    [
        (ResetByTheSetting, ("Yes", "No"), 29),
        (ReadsTheFrozenBlock, ("No", "Yes"), 35),
        (ForgetsOnce, ("No", "Not clear"), 35),
    ],
)
def test_a_different_rule_is_found_and_named(
    api: type[FakeApi],
    answers: tuple[str, str],
    request_number: int,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ran = run(api(), tmp_path)
    assert not ran.passed
    assert f"**Not passed.** 1 of 40 requests is off by more than {TOLERANCE} tokens: {request_number}." in ran.report
    assert "so a caching rule is different" in ran.report
    assert f"**{answers[0]}.**" in ran.answer(1)
    assert f"**{answers[1]}.**" in ran.answer(2)
    # While it runs, too, that request is the only one that isn't as calculated.
    progress = [line for line in capsys.readouterr().out.splitlines() if line.endswith("tokens, as calculated")]
    assert len(progress) == 39 and not any(line.strip().startswith(f"{request_number}.") for line in progress)


class CountsNoReasoning(FakeApi):
    """The free count leaves out something that is charged for."""

    def count(self, body: Body) -> int:
        blocks = [block for message in body["messages"] for block in message["content"] if isinstance(block, dict)]
        return size(body) - sum(about_tokens(block) for block in blocks if block["type"] == "thinking")


def test_a_count_that_is_too_low_does_not_pass(tmp_path: Path) -> None:
    """And the report says that it's the count, because then no caching rule needs to be corrected."""
    ran = run(CountsNoReasoning(), tmp_path)
    assert not ran.passed
    assert "so that may be the reason" in ran.report and "a caching rule is different" not in ran.report


class KeptForFiveMinutes(FakeApi):
    """It saves the same tokens, but not for as long as it was asked to. The price is another one."""

    def answer(self, body: Body) -> httpx.Response:
        reply = super().answer(body)
        changed = reply.json()
        split = changed["usage"]["cache_creation"]
        split["ephemeral_5m_input_tokens"] = split.pop("ephemeral_1h_input_tokens")
        return httpx.Response(200, json=changed)


@pytest.fixture(scope="module")
def kept_for_five_minutes(tmp_path_factory: pytest.TempPathFactory) -> Ran:
    return run(KeptForFiveMinutes(), tmp_path_factory.mktemp("results"))


def test_saving_for_another_lifetime_does_not_pass(kept_for_five_minutes: Ran) -> None:
    ran = kept_for_five_minutes
    assert not ran.passed
    for (*_, written_1h, written_5m, _, _), use in zip(ran.rows(), ran.api.uses, strict=True):
        assert (written_1h, written_5m) == (0, use.written_1h)


def test_the_report_has_the_cost_of_each_part(kept_for_five_minutes: Ran) -> None:
    """Here what was charged is less than what was calculated."""
    ran = kept_for_five_minutes
    price = cost.price_of(OPUS)
    for_an_hour = [cost.dollars(price, use, out) for use, out in zip(ran.api.uses, ran.api.outputs, strict=True)]
    charged = [
        cost.dollars(price, CacheUse(read=use.read, written_5m=use.written_1h), out)
        for use, out in zip(ran.api.uses, ran.api.outputs, strict=True)
    ]
    first = 0
    for part, count in [("growing", 16), ("without a plan", 12), ("with a plan", 6), ("with a second plan", 6)]:
        ones = slice(first, first + count)
        line = next(line for line in ran.report.splitlines() if line.startswith(f"| {part} | {count} | "))
        assert f"| {sum(ran.api.outputs[ones]):,} |" in line
        assert line.endswith(f"| ${sum(for_an_hour[ones]):.2f} | ${sum(charged[ones]):.2f} |")
        first += count
    assert f"40 requests, ${sum(charged):.2f} at list prices" in ran.report


# --- When something goes wrong on the way ----------------------------------------------------------------


class KeepsNothing(FakeApi):
    def answer(self, body: Body) -> httpx.Response:
        self.cache = PromptCache()
        return super().answer(body)


@pytest.mark.parametrize(("model", "limit"), [(OPUS, 3.0), ("claude-sonnet-5-6", 1.5)])
def test_it_stops_before_it_gets_expensive(
    model: str, limit: float, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a cache, the whole run would cost more than three times as much."""
    ran = run(KeepsNothing(), tmp_path, model)
    assert not ran.passed
    price = cost.price_of(model)
    spent = sum(cost.dollars(price, use, 0) for use in ran.api.uses)
    assert 0.8 * limit < spent < 1.2 * limit  # it's one request over at most
    longest_reply = cost.dollars(price, CacheUse(), ran.api.sent[0]["max_tokens"])
    assert longest_reply < 0.1 * limit
    assert f"It stops by itself at ${limit:.2f}" in capsys.readouterr().out
    assert f"stopped early: RuntimeError: the limit is ${limit:.2f}" in ran.report
    assert "may have been billed" not in ran.report  # nothing was under way
    assert ran.answer(1).endswith("Not answered: the run stopped before that.")
    assert len(ran.rows()) == len(ran.api.sent)  # what was sent is in the report


class FailsAt(FakeApi):
    """An error instead of an answer, or instead of a token count."""

    def __init__(self, request_number: int, when_counting: bool, message: str = "made up for this test") -> None:
        super().__init__()
        self.request_number, self.when_counting, self.message = request_number, when_counting, message

    def handle(self, request: httpx.Request) -> httpx.Response:
        counting = request.url.path.endswith("count_tokens")
        if len(self.sent) + 1 == self.request_number and counting == self.when_counting:
            return refused(self.message)
        return super().handle(request)


@pytest.mark.parametrize("when_counting", [False, True])
@pytest.mark.parametrize("request_number", [1, 20, 29])  # the first one, one without Liber, the first with a plan
def test_after_an_error_there_is_still_a_report(request_number: int, when_counting: bool, tmp_path: Path) -> None:
    ran = run(FailsAt(request_number, when_counting), tmp_path)
    assert not ran.passed
    assert "stopped early" in ran.report and "made up for this test" in ran.report
    assert ("may have been billed" in ran.report) != when_counting  # counting is free
    assert len(ran.rows()) == request_number - 1


class LosesAnAnswer(FakeApi):
    """The connection breaks while an answer is on its way. By then the API has done the work."""

    def answer(self, body: Body) -> httpx.Response:
        reply = super().answer(body)
        if len(self.sent) == 10:
            raise httpx.ReadError("made up for this test")
        return reply


def test_a_request_with_a_lost_answer_is_not_sent_again(tmp_path: Path) -> None:
    """It would find its own first try in the cache. That would look as if a caching rule were different."""
    ran = run(LosesAnAnswer(), tmp_path)
    assert not ran.passed
    assert "no answer, network error: ReadError" in ran.report and "may have been billed" in ran.report
    assert "tokens: " not in ran.report  # no request is off
    assert (len(ran.api.sent), len(ran.rows())) == (10, 9)


class RefusesTheSetting(FakeApi):
    """An API that doesn't take what Liber adds with a plan."""

    def handle(self, request: httpx.Request) -> httpx.Response:
        if b"block_binding" in request.content:
            return refused("thinking.block_binding: Extra inputs are not permitted")
        return super().handle(request)


def test_a_setting_that_the_api_refuses_shows_before_it_costs_money(tmp_path: Path) -> None:
    ran = run(RefusesTheSetting(), tmp_path)
    assert not ran.passed
    assert "thinking.block_binding" in ran.report
    assert ran.api.sent == []


def test_a_folder_that_cannot_be_used_shows_before_it_costs_money(tmp_path: Path) -> None:
    api = FakeApi()
    (tmp_path / "results").write_text("a file, not a folder")
    with pytest.raises(FileExistsError):
        check(OPUS, KEY, tmp_path / "results", httpx.MockTransport(api.handle))
    assert api.sent == []


def test_a_report_that_cannot_be_saved_is_still_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def disk_full(path: Path, *args: Any, **kwargs: Any) -> int:
        raise OSError(f"{path.name}: made up for this test")

    monkeypatch.setattr(Path, "write_text", disk_full)
    with pytest.raises(OSError, match="cost-check-"):
        check(OPUS, KEY, tmp_path, httpx.MockTransport(FakeApi().handle))
    assert "**Passed.**" in capsys.readouterr().out


class ReadsNoPage(FakeApi):
    def reply(self, body: Body) -> list[Body]:
        return [{"type": "text", "text": "I'd rather not."}]


def test_a_model_that_reads_nothing_leaves_nothing_to_check(tmp_path: Path) -> None:
    ran = run(ReadsNoPage(), tmp_path)
    assert not ran.passed
    assert "the model has read 0 pages, and the plan needs 2" in ran.report


def test_a_plan_that_does_not_take_effect_stops_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without it, the requests would be the client's own, and they'd say nothing about plans."""

    async def do_nothing(*args: Any) -> None:
        pass

    monkeypatch.setattr(commands, "apply", do_nothing)
    ran = run(FakeApi(), tmp_path)
    assert not ran.passed
    assert "plan 1 didn't take effect" in ran.report


async def test_a_failing_network_is_an_error_like_any_other() -> None:
    def fails(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("made up for this test")

    real = HttpMessagesApi(KEY, transport=httpx.MockTransport(fails), delays=())
    body = {"model": OPUS, "max_tokens": 1, "thinking": {"type": "adaptive"}, "system": [], "messages": []}
    request = httpx.Request("POST", "http://api.invalid/v1/messages", content=json.dumps(body))
    response = await WatchedApi(real, cost.price_of(OPUS)).handle(request)
    assert response.status_code == 502
    assert b"network error: ConnectError" in await response.aread()


def test_any_message_can_be_printed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """On Windows, output that goes to a file can't hold every character."""
    out = io.BytesIO()
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(out, encoding="cp1252", write_through=True))
    ran = run(FailsAt(1, when_counting=False, message="max_tokens \u2264 8000"), tmp_path)
    assert "max_tokens \u2264 8000" in ran.report
    assert b"max_tokens ? 8000" in out.getvalue()


class CutOff(FakeApi):
    def answer(self, body: Body) -> httpx.Response:
        reply = super().answer(body)
        return httpx.Response(200, json={**reply.json(), "stop_reason": "max_tokens"})


def test_a_reply_that_did_not_end_on_its_own_stops_the_run(tmp_path: Path) -> None:
    ran = run(CutOff(), tmp_path)
    assert not ran.passed
    assert "stop_reason max_tokens" in ran.report
    assert len(ran.api.sent) == 1


class AsksForSeveralAtOnce(FakeApi):
    """A model that asks for more pages than it was told to, two at a time."""

    def reply(self, body: Body) -> list[Body]:
        if "no more pages" in json.dumps(body["messages"][-1]):
            return [{"type": "text", "text": "4711"}]
        return [self.call(1, 1), self.call(2, 2)]


def test_a_model_that_asks_for_several_pages_at_once_is_fine(tmp_path: Path) -> None:
    ran = run(AsksForSeveralAtOnce(), tmp_path)
    assert ran.passed
    assert "**No.**" in ran.answer(1) and "**No.**" in ran.answer(2)


def test_ctrl_c_still_gives_a_report(tmp_path: Path) -> None:
    """While it waits for an answer, which is nearly all of the time."""
    api = FakeApi()

    async def interrupted(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/messages" and len(api.sent) == 4:
            signal.raise_signal(signal.SIGINT)  # what Ctrl+C does
            await asyncio.sleep(60)
        return api.handle(request)

    code = check(OPUS, KEY, tmp_path, httpx.MockTransport(interrupted))
    (saved,) = tmp_path.glob("cost-check-*.md")
    ran = Ran(code == 0, saved.read_text(encoding="utf-8"), api)
    assert not ran.passed
    assert "stopped early: Ctrl+C" in ran.report and "may have been billed" in ran.report
    assert len(ran.rows()) == 4


# --- The command ---------------------------------------------------------------------------------------------


@pytest.fixture
def command(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The command with a key and outside CI. Gives what the check was started with, without running it."""
    started: list[tuple[str, str]] = []

    def pretend(model: str, key: str) -> int:
        started.append((model, key))
        return 0

    monkeypatch.setattr(cost_check, "check", pretend)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    return started


def test_the_command_starts_the_check(command: list[tuple[str, str]], capsys: pytest.CaptureFixture[str]) -> None:
    assert cost.main(["--live"]) == 0
    assert cost.main(["--live", "--model", "claude-sonnet-5-6"]) == 0
    assert command == [(OPUS, KEY), ("claude-sonnet-5-6", KEY)]
    assert KEY not in capsys.readouterr().out


def test_it_never_runs_in_ci(command: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    assert cost.main(["--live"]) == 2
    assert command == []


@pytest.mark.parametrize("key", ["", "not-a-key"])
def test_it_needs_a_key(command: list[tuple[str, str]], key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert cost.main(["--live"]) == 2
    assert command == []


def test_live_is_not_about_the_breaks(command: list[tuple[str, str]]) -> None:
    with pytest.raises(SystemExit):
        cost.main(["--live", "--closed-in-breaks"])
    assert command == []


def test_it_talks_to_the_api_and_not_to_the_owner_s_own_liber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8484")
    monkeypatch.delenv("LIBER_UPSTREAM_BASE_URL", raising=False)
    api = FailsAt(1, when_counting=False)
    run(api, tmp_path / "usual")
    assert api.hosts == {"api.anthropic.com"}
    # Liber's own setting for another address counts here too.
    monkeypatch.setenv("LIBER_UPSTREAM_BASE_URL", "https://gateway.invalid")
    other = FailsAt(1, when_counting=False)
    run(other, tmp_path / "gateway")
    assert other.hosts == {"gateway.invalid"}
    assert "to gateway.invalid." in capsys.readouterr().out  # the owner sees where the key goes
