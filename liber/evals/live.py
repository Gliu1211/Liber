"""Live end-to-end check against the real API: owner-run, costs about 10 cents, never in CI.

    uv run python -m liber.evals.live [--model claude-sonnet-5-6]

It uses ANTHROPIC_API_KEY, or asks for the key.

Why it exists: every other test uses a fake upstream. This is the check that Liber works on real
traffic, and the real test of two decisions:
- ADR 0012: a compacted request with thinking must not be rejected, and the API must have nothing
  to drop;
- ADR 0025: the API must accept the one system message that a compaction merges the client's setup
  into, with text next to a `tool_addition` block, and the model must still go by it.

What it does, with a throwaway data directory so your real ~/.liber is untouched:
1. Starts `liber serve` on a spare port, with the background worker on (same key).
2. Holds a six-turn conversation through it with adaptive thinking, laid out like Claude Code's:
   rules in a reminder in the first user message, and system messages after some of the user's.
   One turn uses a tool, some turns stream, turn 1 plants a fact ("the needle") for later, and
   turn 3 makes another tool available.
3. Waits for the worker's summaries, then `liber plan create --summarize-through` (turns 1-4,
   including a ~2,000-token tool result) and `liber plan apply`.
4. Sends two more turns. The first asks for the needle; before sending it, the API counts that
   same request as the client sent it, so "context got smaller" compares like with like. The
   second asks for turn 3's tool, which the model only has if Liber kept the block that added it.
5. Reads Liber's own records and reports PASS/FAIL per check (see `evaluate`).

The decision logic (`opening`, `summary_end`, `kept_setup`, `evaluate`) is plain functions,
tested offline in tests/test_live_check.py.
"""

import argparse
import getpass
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from liber.config import Settings
from liber.model.anthropic import parse
from liber.model.items import Plan
from liber.plan.apply import apply_plan

PORT = 8499
NEEDLE_PROMPT = (
    "Remember this for later: the project codename is BLUE HERON and the deadline is March 3. Reply in one sentence."
)
NEEDLE_WORDS = ("blue heron", "march 3")
PROMPTS = [
    NEEDLE_PROMPT,
    "What's the weather in Paris over the next three days? Use the get_weather tool.",  # tool turn: tool pairing
    "Give me five name ideas for a coffee shop, each with a two-sentence pitch.",
    "In about 150 words, explain what a hash chain is and where git uses one.",
    "Write a one-line Python function that reverses a string.",
    "Briefly: what is 17 * 23?",
]
AFTER_PROMPTS = [
    "What was the project codename and the deadline I told you at the very start?",
    "Thanks. Last one: are there any weather alerts for Paris? Use the get_alerts tool.",
]
SUMMARIZED_TURNS = 4
STREAMED_TURNS = {2, 4, 6}  # 0-based turn numbers sent with streaming, like Claude Code does

# The client's setup, in the shapes Claude Code sends (ADR 0025).
SYSTEM = "You are a coding assistant. The app adds the project's rules in <system-reminder> tags: follow them."
# Only the question after the summary calls for this word. If every reply had it, the model could
# copy it from its own recent ones, with the rules long gone.
RULE_WORD = "TANGERINE"
RULES = (
    "<system-reminder>\nContents of CLAUDE.md: when asked for the project codename, end the reply with"
    f" the word {RULE_WORD}.\n</system-reminder>"
)
LATE_TOOL = "get_alerts"
SYSTEM_MESSAGES: dict[int, dict[str, Any]] = {  # 0-based turn -> the system message right after its prompt
    0: {
        "role": "system",
        "content": "Environment: Linux, bash. The working directory is /work.",
        "output_config": {"effort": "medium"},
    },
    2: {
        "role": "system",
        "content": [
            {"type": "text", "text": f"The {LATE_TOOL} tool is available from now on."},
            {"type": "tool_addition", "tool": {"type": "tool_reference", "name": LATE_TOOL}},
        ],
    },
    # The first turn that isn't summarized: two system messages in one place, so Liber has to merge.
    SUMMARIZED_TURNS: {"role": "system", "content": "The working directory is now /work/api."},
}
MERGED_MESSAGE = {
    "role": "system",
    "content": [
        {"type": "text", "text": SYSTEM_MESSAGES[0]["content"]},
        *SYSTEM_MESSAGES[2]["content"],
        {"type": "text", "text": SYSTEM_MESSAGES[SUMMARIZED_TURNS]["content"]},
    ],
    "output_config": SYSTEM_MESSAGES[0]["output_config"],
}
BETAS = ["mid-conversation-tool-changes-2026-07-01", "mid-conversation-output-config-2026-07-01"]

CITY = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
# Same tools on every request: they're part of the session's identity (D7: h_0 = H(system || tools)).
TOOLS = [
    {"name": "get_weather", "description": "Current weather for a city.", "input_schema": CITY},
    # Hidden from the model until a tool_addition block names it.
    {"name": LATE_TOOL, "description": "Weather alerts for a city.", "input_schema": CITY, "defer_loading": True},
]


def forecast() -> str:
    """A long tool result (~2,000 tokens), like the logs and file contents real sessions carry.

    Compaction only pays off when there is something sizeable to summarize; a one-line tool result
    would be shorter than its summary, and Liber now refuses such plans (owner, 2026-11-06).
    """
    hours = [
        {
            "time": f"day {day} {hour:02d}:00",
            "temp_c": 12 + (hour % 9),
            "rain_mm": round((hour * 7 % 5) / 4, 2),
            "wind_kmh": 8 + hour % 13,
        }
        for day in (1, 2, 3)
        for hour in range(24)
    ]
    return json.dumps({"city": "Paris", "hourly": hours})


def opening(turn: int, prompt: str) -> list[dict[str, Any]]:
    """The messages a turn starts with: the prompt (behind the rules in the first turn), then the
    turn's system message if it has one."""
    user: dict[str, Any] = {"role": "user", "content": prompt}
    if turn == 0:
        user["content"] = [{"type": "text", "text": RULES}, {"type": "text", "text": prompt}]
    return [user, SYSTEM_MESSAGES[turn]] if turn in SYSTEM_MESSAGES else [user]


def summary_end(messages: list[dict[str, Any]], turn_starts: list[int], through_turn: int) -> int:
    """Message index a summary of turns 0..through_turn ends at.

    `plan create` requires the message after the summary to be a user message that starts an
    exchange (not a tool_result), so the summary ends just before the next turn's first message.
    """
    nxt = turn_starts[through_turn + 1]
    first = messages[nxt]
    if first["role"] != "user" or not isinstance(first["content"], str):
        raise ValueError(f"message {nxt} doesn't start an exchange")
    return nxt - 1


def kept_setup(request_body: str, plan: str) -> list[dict[str, Any]]:
    """The two messages Liber keeps the client's setup in, as it sent them for a compacted request:
    the user message that holds the summary, and the system message after it.

    Liber doesn't store what it sends, so this makes the same edit again from what is on record: the
    client's request and the plan version. (The proxy also leaves out old thinking blocks; neither
    message has any.)
    """
    return apply_plan(parse(json.loads(request_body)), Plan.model_validate_json(plan))[:2]


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def evaluate(
    rows: list[dict[str, Any]],
    applied_at: int,
    needle_answer: str,
    worker_rows: int,
    original_tokens: int | None,
    sent: Sequence[dict[str, Any]] = (),
    tools_after: Sequence[str] = (),
    finished: bool = False,
) -> list[Check]:
    """Turn Liber's request records into PASS/FAIL checks.

    rows: the session's /v1/messages records in order; applied_at: index of the first row sent
    after `liber plan apply`; original_tokens: the API's token count for that first request as
    the client sent it, i.e. without Liber (the same request, so the comparison is fair); sent:
    that request's `kept_setup`; tools_after: the tools the model called from then on; finished:
    every turn got its reply.
    """
    after = rows[applied_at:]
    rendered = compacted(after)
    accepted = [r for r in rendered if r["status_code"] == 200]
    rejected = [(i, r) for i, r in enumerate(rows) if is_rejection(r["status_code"])]
    checks = [
        Check("chat finished", finished, "every turn got its reply" if finished else "stopped early, see above"),
        Check(
            "no request rejected",
            bool(rows) and not rejected,
            "; ".join(f"#{i}: {r['status_code']} {api_message(r)}" for i, r in rejected)
            or f"{sum(r['status_code'] == 200 for r in rows)} of {len(rows)} accepted, none rejected",
        ),
        Check(
            "no fallbacks",
            bool(rows) and not any(r["liber_outcome"] == "fallback" for r in rows),
            "; ".join(str(r["liber_error"]) for r in rows if r["liber_outcome"] == "fallback") or "none",
        ),
        Check(
            "compaction sent",
            bool(rendered),
            f"{len(rendered)} rendered request(s) after apply"
            + ("" if rendered else f"; edit_skipped: {[r['edit_skipped'] for r in after]}"),
        ),
    ]
    rules_first = bool(sent) and sent[0]["content"][:1] == [{"type": "text", "text": RULES}]
    setup_sent = rules_first and list(sent[1:]) == [MERGED_MESSAGE]
    blocks = " + ".join(block["type"] for block in MERGED_MESSAGE["content"])
    as_planned = f"the rules, then {blocks} in one system message"
    checks.append(
        Check("kept setup sent (ADR 0025)", setup_sent, as_planned if setup_sent else f"sent: {json.dumps(sent)}")
    )
    checks.append(
        Check(
            "merged system message accepted (ADR 0025)",
            setup_sent and bool(accepted) and not any(is_rejection(r["status_code"]) for r in rendered),
            f"{len(accepted)} of {len(rendered)} compacted request(s) accepted",
        )
    )
    dropped = [r for r in accepted if _thinking_dropped(r["input_transformations"])]
    checks.append(
        Check(
            "API dropped no thinking (ADR 0012)",  # if it did, Liber's stripping missed something
            bool(accepted) and not dropped,
            f"dropped on {len(dropped)} of {len(accepted)} accepted request(s) after apply",
        )
    )
    tokens = total_input(accepted[0]) if accepted else None
    detail = f"same request: {original_tokens} tokens without Liber, {tokens} with Liber"
    smaller = False
    if original_tokens and tokens is not None:
        smaller = tokens < original_tokens
        detail += f" ({1 - tokens / original_tokens:.0%} smaller)" if smaller else ""
    checks.append(Check("context got smaller", smaller, detail))
    checks.append(Check("worker wrote summaries", worker_rows > 0, f"{worker_rows} summary row(s)"))
    kept = all(word in needle_answer.lower() for word in NEEDLE_WORDS)
    checks.append(Check("summary kept the planted fact", kept, needle_answer.strip()[:160]))
    followed = RULE_WORD.lower() in needle_answer.lower()
    checks.append(Check("rules still followed after the summary", followed, f"the reply should hold {RULE_WORD}"))
    called = ", ".join(tools_after) or "none"
    checks.append(Check("tool added before the summary still works", LATE_TOOL in tools_after, f"called: {called}"))
    return checks


def compacted(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The requests Liber sent with a plan applied."""
    return [r for r in rows if r["liber_outcome"] == "rendered" and r["plan_version"] is not None]


def is_rejection(status: int | None) -> bool:
    """The API refused the request itself. "Busy" (429, 5xx) says nothing about it: the SDK retries."""
    return status is not None and 400 <= status < 500 and status != 429


def api_message(row: dict[str, Any]) -> str:
    """The API's own words for a rejected request: they name the block it objects to."""
    body = str(row.get("response_body") or "")
    try:
        return str(json.loads(body)["error"]["message"])
    except (ValueError, KeyError, TypeError):
        return body[:200]


def total_input(row: dict[str, Any]) -> int | None:
    """All input tokens of a request: usage's input_tokens leaves out cached ones."""
    if row["input_tokens"] is None:
        return None
    cached = int(row.get("cache_read_input_tokens") or 0) + int(row.get("cache_creation_input_tokens") or 0)
    return int(row["input_tokens"]) + cached


def _thinking_dropped(raw: str | None) -> bool:
    if not raw:
        return False
    entries = json.loads(raw)
    return any(isinstance(e, dict) and e.get("type") == "thinking_dropped" for e in entries)


# --- Everything below talks to the real API and a real proxy process. ---


def _wait_for_port(port: int, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise RuntimeError(f"liber serve didn't start on port {port}; see the log in the data directory")


def _send(client: Any, model: str, messages: list[dict[str, Any]], stream: bool) -> Any:
    kwargs: dict[str, Any] = {
        "model": model,
        "max_tokens": 2000,
        "system": SYSTEM,
        "thinking": {"type": "adaptive"},
        "tools": TOOLS,
        "messages": messages,
        "betas": BETAS,
    }
    if stream:
        with client.beta.messages.stream(**kwargs) as s:
            return s.get_final_message()
    return client.beta.messages.create(**kwargs)


def _turn(client: Any, model: str, messages: list[dict[str, Any]], start: list[dict[str, Any]], stream: bool) -> str:
    """One turn from its `opening` on, with a round trip for each tool call. Returns the reply text."""
    messages.extend(start)
    while True:
        reply = _send(client, model, messages, stream)
        # Echo the content exactly as received, thinking blocks included (preserved thinking).
        messages.append({"role": "assistant", "content": reply.content})
        if reply.stop_reason != "tool_use":
            return "".join(b.text for b in reply.content if b.type == "text")
        results = [
            {
                "type": "tool_result",
                "tool_use_id": b.id,
                "content": "No alerts." if b.name == LATE_TOOL else forecast(),
            }
            for b in reply.content
            if b.type == "tool_use"
        ]
        messages.append({"role": "user", "content": results})


def _count(direct: Any, model: str, messages: list[dict[str, Any]]) -> int | None:
    """The API's token count of a request. None if it won't say: that fails one check, not the run."""
    import anthropic

    try:
        counted = direct.beta.messages.count_tokens(
            model=model, system=SYSTEM, thinking={"type": "adaptive"}, tools=TOOLS, messages=messages, betas=BETAS
        )
    except anthropic.APIError as exc:
        print(f"  the API didn't count the original request: {exc.message}")
        return None
    return int(counted.input_tokens)


def _liber(data_dir: Path, *args: str) -> str:
    # UTF-8 both ways: a summary can hold any character, and a Windows pipe's default can't.
    env = {**os.environ, "LIBER_DATA_DIR": str(data_dir), "PYTHONUTF8": "1"}
    command = [sys.executable, "-m", "liber.cli", *args]
    out = subprocess.run(command, env=env, capture_output=True, text=True, encoding="utf-8")
    return (out.stdout + out.stderr).strip()


@dataclass
class Run:
    """What the checks need from the conversation. Filled in on the way, so that a run the API stops
    early still gets its report."""

    applied_at: int | None = None  # how many requests were sent before `liber plan apply`
    original_tokens: int | None = None
    needle_answer: str = ""
    tools_after: list[str] = field(default_factory=list)
    finished: bool = False


def _converse(client: Any, direct: Any, model: str, db: sqlite3.Connection, data_dir: Path, run: Run) -> None:
    """The conversation, with a compaction after its sixth turn. `direct` skips the proxy."""
    messages: list[dict[str, Any]] = []
    turn_starts: list[int] = []
    for n, prompt in enumerate(PROMPTS):
        turn_starts.append(len(messages))
        _turn(client, model, messages, opening(n, prompt), stream=n in STREAMED_TURNS)
        print(f"turn {n + 1}/{len(PROMPTS)} done")

    session = db.execute("SELECT id FROM sessions ORDER BY created_at LIMIT 1").fetchone()["id"]
    last = summary_end(messages, turn_starts, through_turn=SUMMARIZED_TURNS - 1)
    print(f"waiting for the worker's summaries, then summarizing messages 0-{last} ...")
    deadline = time.monotonic() + 180
    while True:
        out = _liber(data_dir, "plan", "create", "--session", session, "--summarize-through", str(last))
        if "not ready" not in out or time.monotonic() > deadline:
            break
        time.sleep(5)
    print(f"  {out}")
    print(f"  {_liber(data_dir, 'plan', 'apply', '--session', session)}")
    run.applied_at = db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]

    first, second = (opening(len(PROMPTS) + n, prompt) for n, prompt in enumerate(AFTER_PROMPTS))
    # What the first compacted request would have cost without Liber.
    run.original_tokens = _count(direct, model, [*messages, *first])
    before = len(messages)
    try:
        run.needle_answer = _turn(client, model, messages, first, stream=True)
        _turn(client, model, messages, second, stream=False)
    finally:  # a tool call still counts if the API then refuses its result
        replies = [message["content"] for message in messages[before:] if message["role"] == "assistant"]
        run.tools_after = [block.name for reply in replies for block in reply if block.type == "tool_use"]
    run.finished = True


def _checks(db: sqlite3.Connection, run: Run) -> list[Check]:
    """The report, from Liber's own records."""
    time.sleep(1)  # Liber writes a request's record just after its reply ends
    rows = [
        dict(r)
        for r in db.execute(
            "SELECT status_code, liber_outcome, liber_error, plan_version, edit_skipped, input_tokens,"
            " cache_read_input_tokens, cache_creation_input_tokens, input_transformations, request_body,"
            " response_body FROM requests ORDER BY id"
        )
    ]
    applied_at = len(rows) if run.applied_at is None else run.applied_at
    sent: list[dict[str, Any]] = []
    for row in compacted(rows[applied_at:])[:1]:
        plan = db.execute("SELECT plan FROM plan_versions WHERE version = ?", (row["plan_version"],)).fetchone()
        sent = kept_setup(row["request_body"], plan["plan"])
    worker_rows = db.execute("SELECT COUNT(*) FROM exchange_summaries").fetchone()[0]
    return evaluate(
        rows,
        applied_at,
        run.needle_answer,
        worker_rows,
        run.original_tokens,
        sent=sent,
        tools_after=run.tools_after,
        finished=run.finished,
    )


def _api_key() -> str:
    """The owner's key. Typed in rather than put in a command, it stays out of the shell's history."""
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key and sys.stdin.isatty():
        key = getpass.getpass("Anthropic API key (right-click to paste; not shown, not saved): ")
    return key.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    # Needs system messages with an effort setting: Opus 5, Sonnet 5.5, Haiku 5.5, Fable 5.1 or later.
    # The 5.6 models are the strictest: they reject thinking whose history changed on every account.
    parser.add_argument("--model", default="claude-sonnet-5-6")
    args = parser.parse_args()
    key = _api_key()
    if not key.startswith("sk-ant-"):
        print(
            "This needs an Anthropic API key (sk-ant-...), typed in or in ANTHROPIC_API_KEY. It costs about 10 cents."
        )
        return 2
    import anthropic  # imported here so the offline tests don't need it configured

    if isinstance(sys.stdout, io.TextIOWrapper):
        # Written to a file on Windows, the output can't hold every character a reply can.
        sys.stdout.reconfigure(errors="replace")
    data_dir = Path(tempfile.mkdtemp(prefix="liber-live-"))
    print(f"Records and proxy log: {data_dir}")
    log = (data_dir / "proxy.log").open("w")
    # Bodies are recorded whatever the owner's own setting: the checks read them.
    settings = {"LIBER_DATA_DIR": str(data_dir), "LIBER_WORKER_API_KEY": key, "LIBER_RECORD_BODIES": "true"}
    proxy = subprocess.Popen(
        [sys.executable, "-m", "liber.cli", "serve", "--port", str(PORT)],
        env={**os.environ, **settings},
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        _wait_for_port(PORT)
        db = sqlite3.connect(data_dir / "liber.db")
        db.row_factory = sqlite3.Row
        client = anthropic.Anthropic(api_key=key, base_url=f"http://127.0.0.1:{PORT}")
        # The address the proxy forwards to. ANTHROPIC_BASE_URL may name the owner's everyday Liber.
        direct = anthropic.Anthropic(api_key=key, base_url=Settings().upstream_base_url)
        run = Run()
        try:
            _converse(client, direct, args.model, db, data_dir, run)
        except Exception as exc:  # the run costs money, so whatever stopped it, print the report
            print(f"stopped early, so checks that need later turns fail too: {type(exc).__name__}: {exc}")
        checks = _checks(db, run)
    finally:
        proxy.terminate()
        proxy.wait(timeout=10)
        log.close()

    print()
    for c in checks:
        print(f"{'PASS' if c.ok else 'FAIL'}  {c.name}: {c.detail}")
    return 0 if all(c.ok for c in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
