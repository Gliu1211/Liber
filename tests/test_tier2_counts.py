"""What Tier 2 counts as an answer, and what it prices (docs/decisions/0029; tier2.py, tier2_api.py,
tier2_report.py).

From the owner's run of 2026-12-25:
- full context "failed" derived_pool_load 3 times out of 3 with empty answers. They look like
  requests the API declined (HTTP 200, no content, no output), graded as wrong answers;
- two repeats had no summary to use, and the page showed the third as "100% [1/3]";
- Liber's summary calls weren't in its cost, while client compaction's were.

Everything runs against fakes (hard rule 7), like tests/test_tier2.py, whose fakes these tests use.
"""

import json
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx2
import pytest

from liber.config import DEFAULT_PRICING, ModelPrice
from liber.evals import tier2, tier2_api, tier2_report
from liber.evals.tier2 import ConditionRun, Settings
from liber.evals.tier2_api import ApiResult, Usage, WorkerCall, WorkerMeter
from liber.worker.client import AnthropicModelClient
from tests.test_tier2 import (
    FIXED,
    TASKS,
    FakeApi,
    KeywordJudge,
    bound_to,
    quiet,
    run,
    saved_run,
    task_named,
    worker_model,
)

ONCE = Settings(model="claude-sonnet-5-6", judge_model="claude-opus-5-5", repeats=1)
# A request declined before any output, as the API docs show it ("Refusals and fallback").
DECLINED: dict[str, Any] = {
    "content": [],
    "stop_reason": "refusal",
    "stop_details": {"type": "refusal", "category": "reasoning_extraction", "explanation": "Asks for reasoning."},
    "usage": {"input_tokens": 400, "output_tokens": 0},
}
WHY_DECLINED = 'stop_reason refusal, category reasoning_extraction ("Asks for reasoning.")'


@pytest.fixture
def dead_end() -> tier2.Task:
    return task_named("dead_end_debugging")


class Answers(FakeApi):
    """FakeApi, except that `reply` may answer a request first (None: FakeApi does). `prompts` keeps
    what each request but the judge's asked last."""

    def __init__(self, reply: Callable[[list[dict[str, Any]]], dict[str, Any] | None]) -> None:
        super().__init__()
        self.reply = reply
        self.prompts: list[str] = []

    async def send(self, request: dict[str, Any], betas: tuple[str, ...]) -> ApiResult:
        if request.get("system") != tier2_api.JUDGE_SYSTEM:
            self.prompts.append(asked(request["messages"]))
            body = self.reply(request["messages"])
            if body is not None:
                return ApiResult(200, body)
        return await super().send(request, betas)


def asked(messages: list[dict[str, Any]]) -> str:
    last = messages[-1]["content"]
    return last if isinstance(last, str) else ""


def by_condition(runs: list[ConditionRun]) -> dict[str, ConditionRun]:
    assert len({r.condition for r in runs}) == len(runs)  # one repeat of one task
    return {r.condition: r for r in runs}


# --- An answer that isn't there -------------------------------------------------------------------------


async def test_a_declined_question_is_a_missing_answer_not_a_wrong_one(dead_end: tier2.Task) -> None:
    def full_context_only(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
        # Only full context still holds the thinking from before the question (as on 2026-12-25).
        thinking = any("Considered it" in json.dumps(m) for m in messages if m["role"] == "assistant")
        return DECLINED if thinking and asked(messages) == dead_end.probe_question else None

    api = Answers(full_context_only)
    runs = by_condition(await tier2.run_eval(api, worker_model(), [dead_end], ONCE, quiet))

    a = runs["A"]
    assert (a.success, a.needle_kept, a.answers) == (None, None, {})
    assert a.errors == [f"no answer: {WHY_DECLINED}: no content blocks"]
    # The second question isn't asked: a conversation that holds a declined turn is declined again.
    assert api.prompts.count(dead_end.probe_question) == 3  # A, B, C (D's comes with its summary)
    assert api.prompts.count(dead_end.needle_question) == 3  # B, C, D
    assert all(runs[c].success is not None for c in "BCD")


async def test_a_stop_reason_the_harness_doesnt_know_is_not_an_answer(dead_end: tier2.Task) -> None:
    async def stops(messages: list[dict[str, Any]]) -> ApiResult:
        content = [{"type": "text", "text": "ruled out: the pool was"}]
        return ApiResult(200, {"content": content, "stop_reason": "model_context_window_exceeded"})

    record = ConditionRun("t", "A", 1)

    assert await tier2.turn(stops, [], "q", dead_end, record) is None
    assert record.errors == [
        'no answer: stop_reason model_context_window_exceeded: text "ruled out: the pool was"',
    ]


async def test_a_reply_without_text_is_no_answer(dead_end: tier2.Task) -> None:
    # 2026-11-10, dead_end_debugging A #4: 174 output tokens, none of them text; graded as wrong.
    async def only_thinks(messages: list[dict[str, Any]]) -> ApiResult:
        content = [{"type": "thinking", "thinking": "Was it the pool?", "signature": "s"}]
        return ApiResult(200, {"content": content, "stop_reason": "end_turn"})

    record = ConditionRun("t", "A", 1)

    assert await tier2.questions(only_thinks, [], dead_end, record, {}) == (None, None)
    assert record.errors == ['no answer: the reply has no text: thinking "Was it the pool?"']


async def test_setup_goes_on_after_a_reply_without_text_since_nobody_grades_it(dead_end: tier2.Task) -> None:
    def only_thinks(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
        content = [{"type": "thinking", "thinking": "Noted.", "signature": bound_to(messages)}]
        return {"content": content, "stop_reason": "end_turn"} if asked(messages) == dead_end.turns[2] else None

    runs = await tier2.run_eval(Answers(only_thinks), worker_model(), [dead_end], ONCE, quiet)

    assert all(r.errors == [] and r.success is not None for r in runs)


async def test_setup_stops_at_a_declined_turn(dead_end: tier2.Task) -> None:
    # Adding turns to a conversation that holds one usually gets another refusal, say the API's docs.
    api = Answers(lambda messages: DECLINED if asked(messages) == dead_end.turns[2] else None)

    runs = await tier2.run_eval(api, worker_model(), [dead_end], ONCE, quiet)

    assert api.prompts[-1] == dead_end.turns[2]  # nothing more was paid for
    for r in runs:
        [error] = r.errors
        assert error.startswith("repeat failed") and "stop_reason refusal" in error
        assert r.success is None


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        (DECLINED, f"{WHY_DECLINED}: no content blocks"),
        (
            {"content": [{"type": "text", "text": "Summary: the ch"}], "stop_reason": "max_tokens"},
            'stop_reason max_tokens: text "Summary: the ch"',
        ),
        ({"content": [], "stop_reason": "end_turn"}, "stop_reason end_turn: no content blocks"),
    ],
)
async def test_client_compaction_without_a_whole_summary_asks_nothing(
    dead_end: tier2.Task, reply: dict[str, Any], why: str
) -> None:
    api = Answers(lambda messages: reply if asked(messages) == tier2.COMPACT_PROMPT else None)

    d = by_condition(await tier2.run_eval(api, worker_model(), [dead_end], ONCE, quiet))["D"]

    assert (d.success, d.needle_kept, d.answers) == (None, None, {})
    assert d.errors == [f"compaction failed: {why}"]
    assert api.prompts[-1] == tier2.COMPACT_PROMPT  # D comes last: neither question was asked


async def test_a_judge_that_didnt_finish_gives_no_verdict() -> None:
    class Judge:
        async def send(self, request: dict[str, Any], betas: tuple[str, ...]) -> ApiResult:
            text = '{"pass": true, "reason": "ok"}'  # the docs: discard it, even if it parses
            return ApiResult(
                200, {"content": [{"type": "text", "text": text}], "stop_reason": "schema_enforcement_failed"}
            )

    verdict, reason = await tier2_api.judge(Judge(), "judge", "q?", "rubric", "answer")

    assert (verdict, reason) == (None, "judge stopped: stop_reason schema_enforcement_failed")


def test_no_question_asks_the_model_for_its_reasoning() -> None:
    # Current models may decline that ("reasoning_extraction"); the docs say to ask for the evidence.
    for task in tier2.load_tasks(TASKS):
        for question in (task.probe_question, task.recall_probe_question, task.needle_question):
            assert "reasoning" not in question.lower(), task.name


# --- The report --------------------------------------------------------------------------------------------


def test_an_empty_answer_in_an_older_file_is_not_a_verdict() -> None:
    empty = {"probe": "", "needle": " "}
    runs = [run("t1", "A", i, False, 1000, needle=False, answers=empty) for i in (1, 2, 3)]
    runs += [run("t1", "B", i, i > 1, 600, answers={"probe": "x", "needle": "y"}) for i in (1, 2, 3)]

    stats = tier2_report.summarize(runs)["t1"]
    text = tier2_report.report(runs, {"date": "d", "repeats": 3})

    assert stats["A"].success.n == stats["A"].needle.n == 0
    assert stats["A"].input_tokens.n == 0  # nor do its tokens say what an answer takes
    assert stats["B"].success.mean == pytest.approx(2 / 3)
    assert "| A: full context | n/a [0/3] | n/a [0/3] |" in text
    assert "| A vs B | what dropping thinking costs | n/a | n/a | n/a |" in text  # success said -67%
    assert "- t1 A #1: the probe answer is blank\n- t1 A #1: the needle answer is blank\n" in text  # why


def test_missing_results_are_listed_before_any_average() -> None:
    runs = [run("t1", "A", i, None, 1000, needle=None) for i in (1, 2, 3)]
    runs += [run("t1", "B", i, True if i == 3 else None, 600) for i in (1, 2, 3)]
    runs += [run("t2", c, 1, True, 600) for c in "AB"]

    text = tier2_report.report(runs, {"date": "d", "repeats": 3})

    assert "\n- t1: A 0 of 3, B 1 of 3\n" in text
    assert text.index("## Missing results") < text.index("## Comparisons")
    assert "- t2" not in text.split("## Comparisons")[0]
    assert "## Missing results" not in tier2_report.report(FIXED, {"date": "d", "repeats": 3})


def test_a_missing_second_answer_is_a_missing_result_too() -> None:
    runs = [run("t1", "A", i, True, 1000) for i in (1, 2)]
    runs[1].update(needle_kept=None, errors=["no answer: stop_reason refusal: no content blocks"])

    text = tier2_report.report(runs, {"date": "d", "repeats": 2})

    assert "\n- t1: A 1 of 2\n" in text


def test_each_average_says_how_many_tasks_it_rests_on() -> None:
    runs = [run(task, c, 1, True, 600) for task in ("t2", "t3") for c in "AB"]
    runs += [run("t2", "E", 1, True, 600)]  # only t2 runs E
    runs += [run(task, "D", 1, True, 600) for task in ("t2", "t3")]
    runs[-1].update(binding_errors=["messages.1.content.0: bound elsewhere"])  # t3 D: a verdict, no token count

    text = tier2_report.report(runs, {"date": "d", "repeats": 1})

    assert "| A vs B | what dropping thinking costs | +0% | +0% | +0% |" in text  # both tasks: nothing to add
    one = "+0% (1 of 2 tasks)"
    assert f"| A vs E | what keeping chosen items leaves unrecovered | {one} | {one} | {one} |" in text
    assert f"| B vs D | Liber (thinking dropped) vs client compaction | +0% | {one} | {one} |" in text
    assert "| F vs B | what recall recovers | n/a | n/a | n/a |" in text


def test_the_page_says_why_the_judge_gave_no_verdict() -> None:
    record = run("t1", "A", 1, None, 1000, answers={"probe": "x", "needle": "y"})
    record["judge_reasons"] = {"probe": "judge stopped: stop_reason max_tokens", "needle": "states the fact"}

    text = tier2_report.report([record], {"date": "d", "repeats": 1})

    assert "- t1: A 0 of 1\n" in text
    assert "- t1 A #1: no verdict on the probe answer: judge stopped: stop_reason max_tokens\n" in text
    assert "states the fact" not in text


def test_trends_say_when_verdicts_are_missing(tmp_path: Path) -> None:
    runs = [run("t1", "B", i, True if i == 3 else None, 600) for i in (1, 2, 3)]
    runs += [run("t1", "D", i, True, 300) for i in (1, 2, 3)]
    (tmp_path / "2026-12-25.json").write_text(json.dumps({"date": "2026-12-25", "runs": runs}), encoding="utf-8")

    text = tier2_report.report(runs, {"date": "d", "repeats": 3}, tmp_path)

    assert "| t1 | 2026-12-25 | n/a · n/a | 100% [1/3] · 600 | n/a · n/a | 100% · 300 |" in text


def test_a_thinking_block_the_api_dropped_is_listed() -> None:
    runs = [run("t1", c, 1, True, 600) for c in "AB"]
    assert "the API dropped" not in tier2_report.report(runs, {"date": "d", "repeats": 1})

    runs[1]["usage"]["thinking_dropped"] = 2

    assert "(there should be none)\n\n- t1 B #1: 2\n" in tier2_report.report(runs, {"date": "d", "repeats": 1})


async def test_rejudge_doesnt_pay_to_grade_an_empty_answer() -> None:
    judge = KeywordJudge()
    saved = saved_run("A", "", "good fact", success=False)

    [graded] = await tier2.rejudge(judge, {"dead_end_debugging": task_named("dead_end_debugging")}, "judge", [saved])

    assert judge.calls == 1
    assert (graded["success"], graded["needle_kept"]) == (None, True)
    assert graded["judge_reasons"]["probe"] == "blank answer: nothing to grade"  # not the old verdict's reason


# --- Every call a condition needs, priced ---------------------------------------------------------------


def worker_on(meter: WorkerMeter, bad: dict[int, dict[str, Any]] | None = None) -> AnthropicModelClient:
    """The real worker client on a fake transport: worker_model()'s replies, except the summary calls
    numbered in `bad` (from 0), which get that response body instead."""
    writer, summaries = worker_model(), 0

    async def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal summaries
        if request.url.path.endswith("/count_tokens"):
            return httpx2.Response(200, json={"input_tokens": 7})
        body = json.loads(request.content)
        schema = body["output_config"]["format"]["schema"]
        reply: dict[str, Any] = {"stop_reason": "end_turn", "usage": {"input_tokens": 1000, "output_tokens": 100}}
        assert writer.reply is not None
        text = json.dumps(writer.reply({"schema": schema, "prompt": body["messages"][0]["content"]}))
        reply["content"] = [{"type": "text", "text": text}]
        if "summary" in schema["properties"]:
            reply = {**reply, **(bad or {}).get(summaries, {})}
            summaries += 1
        base = {"id": "m", "type": "message", "role": "assistant", "model": body["model"], "stop_sequence": None}
        return httpx2.Response(200, json={**base, **reply})

    return AnthropicModelClient(
        "test-key", "https://upstream.test", http_client=meter.http_client(transport=httpx2.MockTransport(handler))
    )


def text_reply(text: str, stop: str = "end_turn") -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "stop_reason": stop}


async def test_liber_pays_for_its_summaries_and_c_for_its_notes_too(dead_end: tier2.Task) -> None:
    meter = WorkerMeter()

    runs = by_condition(
        await tier2.run_eval(FakeApi(), worker_on(meter), [dead_end], ONCE, progress=quiet, meter=meter)
    )

    exchanges = len(dead_end.turns) - 1  # setup's last turn isn't finished until the next message
    assert runs["A"].summary_usage is None and runs["D"].summary_usage is None
    assert runs["B"].summary_usage == Usage(input_tokens=1000 * exchanges, output_tokens=100 * exchanges)
    assert runs["C"].summary_usage == Usage(input_tokens=2000 * exchanges, output_tokens=200 * exchanges)
    worker = exchanges * (1000 * 0.10 + 100 * 0.50) / 1e6  # Haiku 5.5's prices
    for condition, summaries in (("A", 0.0), ("B", worker), ("C", 2 * worker), ("D", 0.0)):
        asked_for = runs[condition].usage + runs[condition].overhead  # D's overhead: its compaction call
        chat = (asked_for.input_tokens * 2.0 + asked_for.output_tokens * 10.0) / 1e6  # Sonnet 5.6's
        assert runs[condition].total_cost == pytest.approx(chat + summaries), condition


async def test_an_unmetered_or_unpriced_run_has_no_cost_rather_than_a_low_one(dead_end: tier2.Task) -> None:
    unmetered = by_condition(await tier2.run_eval(FakeApi(), worker_model(), [dead_end], ONCE, quiet))
    # A user's own price table may leave output prices out (they came later).
    no_output = {"claude-sonnet-5-6": ModelPrice(input=2.0, cache_write=2.5, cache_read=0.1)}

    assert unmetered["A"].total_cost is not None and unmetered["D"].total_cost is not None
    assert unmetered["B"].total_cost is None and unmetered["C"].total_cost is None
    assert tier2.usage_cost(Usage(input_tokens=10), "claude-sonnet-5-6", no_output) is None
    assert tier2.usage_cost(Usage(input_tokens=10), "someone-elses-model", DEFAULT_PRICING) is None


def test_each_worker_call_is_priced_at_its_own_size() -> None:
    # Haiku 5.5 costs five times as much above 100k tokens: two calls of 60k each stay below.
    calls = [WorkerCall("summary", Usage(input_tokens=60_000, output_tokens=1000), "stop_reason end_turn", True, "")]
    record = ConditionRun("t", "B", 1)

    assert tier2.total_cost(record, calls * 2, ONCE) == pytest.approx(2 * (60_000 * 0.10 + 1000 * 0.50) / 1e6)


def test_a_sum_over_several_requests_isnt_priced_as_one_long_one() -> None:
    # Two questions of 60k tokens each on Haiku 5.5: neither is over its 100k limit, but the sum is.
    haiku = Settings(model="claude-haiku-5-5", judge_model="j")
    short, long = ConditionRun("t", "A", 1), ConditionRun("t", "A", 1)
    short.usage, long.usage = Usage(input_tokens=90_000), Usage(input_tokens=120_000)

    assert tier2.total_cost(short, None, haiku) == pytest.approx(90_000 * 0.10 / 1e6)
    assert tier2.total_cost(long, None, haiku) is None  # can't tell, so no price


def test_a_run_that_didnt_finish_has_no_cost() -> None:
    record = ConditionRun("t", "A", 1, usage=Usage(input_tokens=400), errors=["no answer: stop_reason refusal"])

    assert tier2.total_cost(record, None, ONCE) is None  # one question's cost isn't the condition's


@pytest.mark.parametrize("page", ["<html>busy</html>", "[]"])
async def test_listening_doesnt_change_what_the_worker_makes_of_a_bad_reply(page: str) -> None:
    def client(http: httpx2.AsyncClient) -> AnthropicModelClient:
        return AnthropicModelClient("test-key", "https://upstream.test", http_client=http)

    async def outcome(worker: AnthropicModelClient) -> str:
        with pytest.raises(Exception) as caught:
            await worker.structured("claude-haiku-5-5", "s", "p", {"type": "object"}, 10)
        return f"{type(caught.value).__name__}: {caught.value}"

    transport = httpx2.MockTransport(
        lambda request: httpx2.Response(200, text=page, headers={"content-type": "application/json"})
    )
    meter = WorkerMeter()

    heard = await outcome(client(meter.http_client(transport=transport)))

    assert heard == await outcome(client(httpx2.AsyncClient(transport=transport)))
    assert meter.calls == []


async def test_the_meter_hears_billed_replies_only() -> None:
    meter = WorkerMeter()
    answers = [
        httpx2.Response(529, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}),
        httpx2.Response(200, json={"input_tokens": 7}),
        httpx2.Response(
            200, json={"id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5"} | DECLINED
        ),
    ]
    http = meter.http_client(transport=httpx2.MockTransport(lambda request: answers.pop(0)))
    client = AnthropicModelClient("test-key", "https://upstream.test", http_client=http)
    ask = ("claude-haiku-5-5", tier2_api.NOTES_SYSTEM, "p", {"type": "object"}, 10)

    with pytest.raises(Exception, match="HTTP 529"):
        await client.structured(*ask)
    assert await client.count_tokens("claude-haiku-5-5", [{"role": "user", "content": "hi"}], []) == 7
    assert meter.calls == []
    with pytest.raises(Exception, match="stop_reason refusal"):
        await client.structured(*ask)

    assert meter.calls == [WorkerCall("notes", Usage(input_tokens=400), WHY_DECLINED, False, "")]


async def test_a_summary_reply_liber_couldnt_use_is_kept_for_a_look(dead_end: tier2.Task) -> None:
    # Asked for once more (docs/decisions/0028), so nothing is lost; the reply says what went wrong.
    meter = WorkerMeter()
    pasted = '{"topic": "logs", "keep_code": ["' + "x" * 900 + "THE END"
    worker = worker_on(meter, bad={0: text_reply(pasted, "max_tokens")})

    runs = await tier2.run_eval(FakeApi(), worker, [dead_end], ONCE, progress=quiet, meter=meter)
    found = by_condition(runs)
    text = tier2_report.report([asdict(r) for r in runs], {"date": "d", "repeats": 1})

    assert all(r.success is not None for r in runs)
    [kept] = found["B"].summary_replies
    assert kept.startswith('summary: stop_reason max_tokens, 100 output tokens: "{\\"topic\\": \\"logs\\"')
    assert kept.endswith('THE END"') and len(kept) < 800  # its start and its end
    assert found["A"].summary_replies == found["D"].summary_replies == []
    assert found["C"].summary_replies == [kept]
    assert "## Summary replies worth a look" in text and text.count("THE END") == 1  # once per repeat
    assert found["B"].summary_usage is not None
    assert found["B"].summary_usage.output_tokens == 100 * len(dead_end.turns)  # 3 summaries, 1 bad reply


async def test_when_a_summary_is_missing_every_reply_is_kept(dead_end: tier2.Task) -> None:
    meter = WorkerMeter()
    empty = text_reply('{"topic": "logs", "summary": " ", "keep_code": []}')  # ends normally, but says nothing

    runs = by_condition(
        await tier2.run_eval(
            FakeApi(), worker_on(meter, bad={0: empty, 1: empty}), [dead_end], ONCE, progress=quiet, meter=meter
        )
    )

    assert runs["B"].errors[0].startswith("plan refused: not ready")
    assert runs["B"].success is None and runs["D"].success is not None
    text = tier2_report.report([asdict(r) for r in runs.values()], {"date": "d", "repeats": 1})
    assert text.count('\\"summary\\": \\" \\"') == 2  # the same reply twice is two replies
    replies = runs["B"].summary_replies
    assert sum('\\"summary\\": \\" \\"' in reply for reply in replies) == 2
    assert len(replies) == len(meter.calls)


def test_the_report_shows_what_a_condition_cost_and_what_its_summary_took() -> None:
    worker = {"input_tokens": 6000, "output_tokens": 700, "cache_read": 0, "cache_write": 0, "thinking_dropped": 0}
    d = run("t2", "D", 1, True, 5000, total_cost=0.020)
    d["overhead"] = {**d["overhead"], "input_tokens": 4000, "output_tokens": 600}
    runs = [run("t2", "A", 1, True, 9000, total_cost=0.019), d]
    runs += [run("t2", "B", 1, True, 2000, total_cost=0.005, summary_usage=worker)]
    runs += [run("t2", "C", 1, True, 2000, total_cost=None)]  # as in a file from before costs were complete

    text = tier2_report.report(runs, {"date": "d", "repeats": 1})
    rows = {line.split(":")[0]: line for line in text.splitlines() if line.startswith(("| A:", "| B:", "| C:", "| D:"))}

    assert "| 6,000 in, 700 out | $0.0050 |" in rows["| B"]
    assert "| 4,000 in, 600 out | $0.0200 |" in rows["| D"]
    assert "| n/a | $0.0190 |" in rows["| A"] and "| n/a | n/a |" in rows["| C"]
    assert "| B vs D | Liber (thinking dropped) vs client compaction | +0% | -78% | -75% |" in text
    assert "| C vs D | Liber + carry-forward vs client compaction | +0% | -78% | n/a |" in text


# --- Running only some tasks --------------------------------------------------------------------------------


def test_only_runs_the_named_tasks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []

    async def remember(api: Any, worker: Any, tasks: list[tier2.Task], *args: Any, **kwargs: Any) -> list[ConditionRun]:
        ran.extend(task.name for task in tasks)
        assert isinstance(kwargs["meter"], WorkerMeter)
        return []

    monkeypatch.setattr(tier2, "run_eval", remember)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("CI", raising=False)
    live = ["--live", "--tasks", str(TASKS), "--out", str(tmp_path), "--only"]

    assert tier2.main([*live, "derived_pool_load", "migration_facts"]) == 0
    assert ran == ["derived_pool_load", "migration_facts"]
    assert tier2.main([*live, "derived_pool_laod"]) == 2
    said = capsys.readouterr().out
    assert "No such task: derived_pool_laod" in said and "code_reconstruction_reread" in said
    assert len(ran) == 2  # nothing was run
