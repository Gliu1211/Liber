"""Offline tests for the live check's decision logic (liber/evals/live.py). No network, no key."""

import io
import json
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest

from liber.evals import live
from liber.evals.live import AFTER_PROMPTS, MERGED_MESSAGE, PROMPTS, evaluate, kept_setup, opening, summary_end
from liber.model.anthropic import parse
from liber.model.items import Operation, OperationKind, Plan
from liber.plan.apply import setup_ids

# What a run that worked leaves behind for the ADR 0025 checks.
RULES_BLOCK = {"type": "text", "text": live.RULES}
SENT = [{"role": "user", "content": [RULES_BLOCK, {"type": "text", "text": "the summary"}]}, MERGED_MESSAGE]
ANSWER = "It was BLUE HERON, due March 3. TANGERINE"

SETUP_SENT = "kept setup sent (ADR 0025)"
ACCEPTED = "merged system message accepted (ADR 0025)"


def _row(
    status: int = 200, outcome: str = "passthrough", plan: int | None = None, tokens: int = 1000, **extra: Any
) -> dict[str, Any]:
    row = {
        "status_code": status,
        "liber_outcome": outcome,
        "liber_error": None,
        "plan_version": plan,
        "edit_skipped": None,
        "input_tokens": tokens,
        "input_transformations": None,
    }
    row.update(extra)
    return row


def _good_rows() -> list[dict[str, Any]]:
    before = [_row(tokens=t) for t in (500, 900, 1400)]
    after = [
        _row(outcome="rendered", plan=1, tokens=600, input_transformations="[]"),
        _row(outcome="rendered", plan=1, tokens=700),
    ]
    return before + after


def _by_name(checks: list[Any]) -> dict[str, bool]:
    return {c.name: c.ok for c in checks}


def test_a_healthy_run_passes_every_check() -> None:
    checks = evaluate(_good_rows(), 3, ANSWER, 4, 1500, sent=SENT, tools_after=["get_alerts"], finished=True)
    assert all(c.ok for c in checks), [c for c in checks if not c.ok]


def test_a_chat_cut_off_at_its_last_request_is_not_a_pass() -> None:
    """A busy API or a lost connection isn't a rejection, so no other check would show it."""
    checks = evaluate(_good_rows(), 3, ANSWER, 4, 1500, sent=SENT, tools_after=["get_alerts"], finished=False)
    assert [c.name for c in checks if not c.ok] == ["chat finished"]


def test_a_rejected_request_fails_with_the_apis_own_words() -> None:
    rows = _good_rows()
    message = "messages.1.content.2: tool_addition is not allowed here"
    rows[3].update(status_code=400, response_body=json.dumps({"type": "error", "error": {"message": message}}))
    checks = {c.name: c for c in evaluate(rows, 3, ANSWER, 4, 1500, sent=SENT, tools_after=["get_alerts"])}

    assert not checks["no request rejected"].ok
    assert f"#3: 400 {message}" in checks["no request rejected"].detail
    assert checks[SETUP_SENT].ok and not checks[ACCEPTED].ok  # Liber did its part; the API said no


def test_a_run_whose_only_compacted_request_was_refused_proves_nothing_about_thinking() -> None:
    rows = _good_rows()[:4]
    rows[3].update(status_code=400, input_transformations=None)
    assert _by_name(evaluate(rows, 3, "", 4, 1500, sent=SENT))["API dropped no thinking (ADR 0012)"] is False


def test_a_busy_api_is_not_a_rejection() -> None:
    """The SDK retries these, so they say nothing about Liber's request."""
    rows = [_row(status=529), _row(status=429), *_good_rows()]
    assert _by_name(evaluate(rows, 5, ANSWER, 4, 1500))["no request rejected"] is True


def test_a_run_without_any_request_is_not_a_pass() -> None:
    assert not any(c.ok for c in evaluate([], 0, "", 0, None))


def test_thinking_dropped_by_the_api_fails_adr_0012() -> None:
    rows = _good_rows()
    rows[3]["input_transformations"] = json.dumps([{"type": "thinking_dropped", "path": "messages.1.content.0"}])
    assert _by_name(evaluate(rows, 3, "blue heron march 3", 4, 1500))["API dropped no thinking (ADR 0012)"] is False


def test_other_transformation_types_are_not_counted_as_drops() -> None:
    rows = _good_rows()
    rows[3]["input_transformations"] = json.dumps([{"type": "something_new"}])
    assert _by_name(evaluate(rows, 3, "blue heron march 3", 4, 1500))["API dropped no thinking (ADR 0012)"] is True


def test_no_rendered_request_fails_compaction_and_the_drop_check() -> None:
    rows = [_row() for _ in range(5)]
    results = _by_name(evaluate(rows, 3, "blue heron march 3", 4, 1500))
    assert results["compaction sent"] is False
    assert results["API dropped no thinking (ADR 0012)"] is False  # can't pass vacuously


def test_context_is_compared_with_the_same_request_without_liber() -> None:
    rows = _good_rows()  # the first compacted request sent 600 tokens
    smaller = next(c for c in evaluate(rows, 3, "blue heron march 3", 4, 1500) if c.name == "context got smaller")
    bigger = _by_name(evaluate(rows, 3, "blue heron march 3", 4, 500))["context got smaller"]
    unknown = _by_name(evaluate(rows, 3, "blue heron march 3", 4, None))["context got smaller"]

    assert smaller.ok and "1500 tokens without Liber, 600 with Liber (60% smaller)" in smaller.detail
    assert bigger is False and unknown is False


def test_cached_input_tokens_count_toward_the_request_size() -> None:
    rows = _good_rows()
    rows[3].update(input_tokens=100, cache_read_input_tokens=1200, cache_creation_input_tokens=300)  # 1600 in all
    assert _by_name(evaluate(rows, 3, "blue heron march 3", 4, 1500))["context got smaller"] is False


def test_a_forgotten_needle_and_an_idle_worker_fail() -> None:
    results = _by_name(evaluate(_good_rows(), 3, "I don't recall.", 0, 1500))
    assert results["summary kept the planted fact"] is False
    assert results["worker wrote summaries"] is False


def test_summary_end_stops_before_the_next_turn_and_skips_tool_results() -> None:
    messages = [
        {"role": "user", "content": "turn 0"},
        {"role": "assistant", "content": []},
        {"role": "user", "content": "turn 1 asks for a tool"},
        {"role": "assistant", "content": []},
        {"role": "user", "content": [{"type": "tool_result"}]},
        {"role": "assistant", "content": []},
        {"role": "user", "content": "turn 2"},
        {"role": "assistant", "content": []},
    ]
    assert summary_end(messages, [0, 2, 6, 8], through_turn=1) == 5
    with pytest.raises(ValueError):
        summary_end(messages, [0, 2, 4, 8], through_turn=1)  # 4 is a tool_result, not a turn start


# --- The client's setup, kept through the summary (ADR 0025) --------------------------------------


def test_the_chat_makes_liber_merge_its_setup_with_text_next_to_a_tool_addition() -> None:
    """The run is only worth its cost if it sends the two shapes ADR 0025 couldn't check offline."""
    messages: list[dict[str, Any]] = []
    turn_starts = []
    for turn, prompt in enumerate(PROMPTS):
        turn_starts.append(len(messages))
        messages += [*opening(turn, prompt), {"role": "assistant", "content": f"reply {turn}"}]
    last = summary_end(messages, turn_starts, live.SUMMARIZED_TURNS - 1)
    request = {"model": "claude-sonnet-5-6", "messages": [*messages, *opening(len(PROMPTS), AFTER_PROMPTS[0])]}
    parsed = parse(request)
    summary = Operation(
        kind=OperationKind.SUMMARIZE,
        item_ids=tuple(item.id for item in parsed.items if item.msg_index <= last),
        summary="short",
        setup_item_ids=setup_ids(parsed, 0, last),
    )

    user, system = kept_setup(json.dumps(request), Plan(operations=(summary,)).model_dump_json())
    assert user["content"][0] == RULES_BLOCK
    assert system == MERGED_MESSAGE
    assert [block["type"] for block in system["content"]] == ["text", "text", "tool_addition", "text"]

    without_setup = summary.model_copy(update={"setup_item_ids": None})
    user, system = kept_setup(json.dumps(request), Plan(operations=(without_setup,)).model_dump_json())
    assert user["content"][0] != RULES_BLOCK and system != MERGED_MESSAGE


@pytest.mark.parametrize(
    ("changed", "failing"),
    [
        ({"sent": []}, [SETUP_SENT, ACCEPTED]),
        # The reminder is gone, but the model may still know the rule from the summary's text.
        ({"sent": [{"role": "user", "content": "the summary"}, MERGED_MESSAGE]}, [SETUP_SENT, ACCEPTED]),
        # The effort setting is gone.
        ({"sent": [SENT[0], {"role": "system", "content": MERGED_MESSAGE["content"]}]}, [SETUP_SENT, ACCEPTED]),
        ({"needle_answer": "BLUE HERON, March 3."}, ["rules still followed after the summary"]),
        ({"tools_after": ["get_weather"]}, ["tool added before the summary still works"]),
    ],
)
def test_lost_setup_fails_the_checks_that_cover_it(changed: dict[str, Any], failing: list[str]) -> None:
    run = {"needle_answer": ANSWER, "sent": SENT, "tools_after": ["get_alerts"], "finished": True, **changed}
    checks = evaluate(_good_rows(), applied_at=3, worker_rows=4, original_tokens=1500, **run)
    assert [c.name for c in checks if not c.ok] == failing


def test_a_count_that_never_arrives_costs_one_check_and_not_the_run() -> None:
    def unreachable(**_: Any) -> None:
        raise anthropic.APIConnectionError(request=httpx2.Request("POST", "http://127.0.0.1:1"))

    direct = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(count_tokens=unreachable)))
    assert live._count(direct, "claude-sonnet-5-6", []) is None


def test_only_the_question_after_the_summary_calls_for_the_rule_word() -> None:
    # Else the model could copy the word from its own recent replies, with the rules long gone.
    assert "codename" in live.RULES and "codename" in AFTER_PROMPTS[0]
    asks_before = [p for p in PROMPTS if "codename" in p and p != live.NEEDLE_PROMPT]
    assert asks_before == [] and "?" not in live.NEEDLE_PROMPT
    said_elsewhere = json.dumps([live.SYSTEM, PROMPTS, AFTER_PROMPTS, list(live.SYSTEM_MESSAGES.values())])
    assert live.RULE_WORD in live.RULES and live.RULE_WORD not in said_elsewhere


@pytest.mark.parametrize("key", ["", "\x16"])  # none, and what Ctrl+V types in some Windows terminals
def test_without_a_usable_key_nothing_is_started(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setattr("sys.argv", ["live"])
    monkeypatch.setattr("sys.stdin", io.StringIO())  # not a terminal, so there's nobody to ask
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("started the proxy"))
    assert live.main() == 2
