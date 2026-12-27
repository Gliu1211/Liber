"""Tier 2 results: per-condition statistics, the three comparisons, trends (ARCHITECTURE.md §12).

Input is a list of runs as plain dicts (`asdict(tier2.ConditionRun)`), so a history file can be
re-read and re-reported without the runner. For each task and condition, over its repeats:

    success rate, needle rate   share of judged answers that passed. A binding break counts as a
                                fail (tier2.grade); a missing verdict (no answer, or an API or judge
                                failure) is left out, and every rate says how many verdicts it rests on.
    input tokens                all-in: uncached input + cache reads + cache writes, including D's
                                compaction call, averaged over complete runs (`complete`)
    cost                        dollars for every call the condition needs (tier2.total_cost)
    output, cache read/write, writing the summary, binding and other errors

each as mean, min, max and standard deviation ("spread"). Then the three comparisons §12 names:

    A vs B   what dropping thinking costs              success(A) - success(B)
    C vs B   how much carry-forward notes recover      success(C) - success(B)
    B/C vs D whether Liber beats client compaction     success(B) - success(D), success(C) - success(D)

and the ones for conditions E and F: A vs E, E vs B, E vs D (chosen items kept, ADR 0016), and
F vs B, A vs F (what recall recovers and what it leaves, ADR 0021; F also lists its recalls).
F's input tokens include its recalls' results, the tool's definition and the hint lines, so
"F vs B" prices recall as a whole, not the recalled text alone,

each with the change in input tokens and in cost, per task, and averaged separately over
reasoning-dependent tasks and the others (a factual task would otherwise water down what dropping
thinking costs). Before any average, the page lists where results are missing: an average over the
runs that happened to work can say the opposite of the whole (docs/decisions/0029).
`trends` reads every history file for success and input tokens per task and condition over time.
"""

import json
import statistics
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

CONDITION_NAMES = {
    "A": "full context",
    "B": "Liber, thinking dropped",
    "C": "Liber + carry_forward_reasoning",
    "D": "client auto-compaction (simulated)",
    "E": "Liber, chosen items kept",  # docs/decisions/0016; only tasks with keep_tool_results
    "F": "Liber + recall",  # docs/decisions/0021; only tasks with a recall_probe_question
}
CONDITIONS = tuple(CONDITION_NAMES)
COMPARISONS = (
    ("A vs B", "A", "B", "what dropping thinking costs"),
    ("C vs B", "C", "B", "how much carry-forward recovers"),
    ("B vs D", "B", "D", "Liber (thinking dropped) vs client compaction"),
    ("C vs D", "C", "D", "Liber + carry-forward vs client compaction"),
    ("A vs E", "A", "E", "what keeping chosen items leaves unrecovered"),
    ("E vs B", "E", "B", "the value of choosing what to keep"),
    ("E vs D", "E", "D", "what client compaction can't do"),
    ("F vs B", "F", "B", "what recall recovers"),
    ("A vs F", "A", "F", "what recall leaves unrecovered"),
)


@dataclass(frozen=True)
class Spread:
    mean: float | None
    low: float | None
    high: float | None
    stdev: float | None
    n: int


def spread(values: list[float]) -> Spread:
    if not values:
        return Spread(None, None, None, None, 0)
    deviation = statistics.stdev(values) if len(values) > 1 else 0.0
    return Spread(statistics.fmean(values), min(values), max(values), deviation, len(values))


def all_in(usage: dict[str, Any]) -> int:
    return int(usage["input_tokens"]) + int(usage["cache_read"]) + int(usage["cache_write"])


def total_input(run: dict[str, Any]) -> int:
    """All input tokens a condition used: its requests plus its own overhead (D's compaction call).
    Not the worker's calls: another, much cheaper model reads those, so they only count in the cost."""
    return all_in(run["usage"]) + all_in(run["overhead"])


def summary_usage(run: dict[str, Any]) -> dict[str, Any] | None:
    """What writing the summary took: D's compaction call, or the worker's calls for Liber's conditions."""
    usage = run["overhead"] if run["condition"] == "D" else run.get("summary_usage")
    return dict(usage) if usage is not None else None


def blank_answers(run: dict[str, Any]) -> set[str]:
    """The questions ("probe", "needle") whose saved answer is blank. Only files saved before
    2026-12-26 hold any, graded as wrong; most likely the API had declined the question
    (docs/decisions/0029)."""
    return {question for question, answer in (run.get("answers") or {}).items() if not answer.strip()}


def verdicts(run: dict[str, Any]) -> tuple[bool | None, bool | None]:
    """The judge's two verdicts, (success, needle kept), without any on a blank answer."""
    blank = blank_answers(run)
    return (None if "probe" in blank else run["success"], None if "needle" in blank else run["needle_kept"])


def problems(run: dict[str, Any]) -> list[str]:
    """What went wrong in a run besides binding errors, and why an answer has no verdict."""
    found, blank, reasons = list(run["errors"]), blank_answers(run), run.get("judge_reasons") or {}
    for question, verdict in zip(("probe", "needle"), verdicts(run), strict=True):
        if question in blank:
            found.append(f"the {question} answer is blank")
        elif verdict is None and question in reasons:
            found.append(f"no verdict on the {question} answer: {reasons[question]}")
    return found


def complete(run: dict[str, Any]) -> bool:
    """Every question of the run got an answer: its token counts cover the whole condition."""
    return not run["errors"] and not run["binding_errors"] and not blank_answers(run)


@dataclass(frozen=True)
class Stats:
    """One task's runs under one condition, over its repeats."""

    runs: int
    graded: int  # runs with a verdict on both questions
    success: Spread  # 1.0 = the judge passed it, 0.0 = it didn't
    needle: Spread
    input_tokens: Spread  # complete runs only
    output_tokens: Spread
    cache_read: Spread
    cache_write: Spread
    summary_input: Spread  # see `summary_usage`
    summary_output: Spread
    cost: Spread
    binding_errors: int
    errors: int
    summary_had_evidence: int  # B/C runs whose summary kept a task's evidence marker
    evidence_checked: int


def condition_stats(runs: list[dict[str, Any]]) -> Stats:
    whole = [r for r in runs if complete(r)]
    judged = [verdicts(r) for r in runs]
    wrote = [usage for r in whole if (usage := summary_usage(r)) is not None]
    checked = [r for r in runs if r.get("summary_has_evidence") is not None]
    return Stats(
        runs=len(runs),
        graded=sum(1 for success, kept in judged if success is not None and kept is not None),
        success=spread([float(success) for success, _ in judged if success is not None]),
        needle=spread([float(kept) for _, kept in judged if kept is not None]),
        input_tokens=spread([float(total_input(r)) for r in whole]),
        output_tokens=spread([float(r["usage"]["output_tokens"] + r["overhead"]["output_tokens"]) for r in whole]),
        cache_read=spread([float(r["usage"]["cache_read"]) for r in whole]),
        cache_write=spread([float(r["usage"]["cache_write"]) for r in whole]),
        summary_input=spread([float(all_in(usage)) for usage in wrote]),
        summary_output=spread([float(usage["output_tokens"]) for usage in wrote]),
        # Files saved before 2026-12-26 have no "total_cost" (their "cost" left calls and output out).
        cost=spread([float(r["total_cost"]) for r in whole if r.get("total_cost") is not None]),
        binding_errors=sum(len(r["binding_errors"]) for r in runs),
        errors=sum(len(problems(r)) for r in runs),
        summary_had_evidence=sum(1 for r in checked if r["summary_has_evidence"]),
        evidence_checked=len(checked),
    )


def summarize(runs: list[dict[str, Any]]) -> dict[str, dict[str, Stats]]:
    """task -> condition -> stats."""
    tasks = sorted({r["task"] for r in runs})
    return {
        task: {
            condition: condition_stats([r for r in runs if r["task"] == task and r["condition"] == condition])
            for condition in CONDITIONS
        }
        for task in tasks
    }


@dataclass(frozen=True)
class Comparison:
    name: str
    meaning: str
    success_delta: float | None  # first minus second, in success rate (-1..1): + means the first did better
    input_change: float | None  # first's input tokens relative to second's: + means the first used more
    cost_change: float | None  # the same for dollars

    def values(self) -> tuple[float | None, float | None, float | None]:
        return self.success_delta, self.input_change, self.cost_change


def relative(first: Spread, second: Spread) -> float | None:
    """How much more (+) or less (-) the first mean is than the second, as a share of the second."""
    return first.mean / second.mean - 1 if first.mean is not None and second.mean else None


def compare(stats: dict[str, Stats]) -> list[Comparison]:
    """The §12 comparisons for one task's stats."""
    result = []
    for name, first, second, meaning in COMPARISONS:
        a, b = stats[first], stats[second]
        delta = None
        if a.success.mean is not None and b.success.mean is not None:
            delta = a.success.mean - b.success.mean
        change, cost = relative(a.input_tokens, b.input_tokens), relative(a.cost, b.cost)
        result.append(Comparison(name, meaning, delta, change, cost))
    return result


def overall(per_task: dict[str, list[Comparison]]) -> list[Comparison]:
    """Each comparison averaged over the tasks that have a value for it."""
    result = []
    for index, (name, _, _, meaning) in enumerate(COMPARISONS):
        rows = [comparisons[index] for comparisons in per_task.values()]
        deltas = [c.success_delta for c in rows if c.success_delta is not None]
        changes = [c.input_change for c in rows if c.input_change is not None]
        costs = [c.cost_change for c in rows if c.cost_change is not None]
        result.append(Comparison(name, meaning, spread(deltas).mean, spread(changes).mean, spread(costs).mean))
    return result


def reasoning_tasks(runs: list[dict[str, Any]]) -> set[str]:
    return {r["task"] for r in runs if r.get("reasoning_dependent")}


def reread_tasks(runs: list[dict[str, Any]]) -> set[str]:
    """Tasks whose questions may use tools: their token counts include rereads."""
    return {r["task"] for r in runs if r.get("tools_in_questions")}


Trend = tuple[str, str, dict[str, Stats]]  # date, task, condition -> stats


def trends(history: Path) -> list[Trend]:
    """(date, task, condition -> stats) for every history file.

    Per task, so adding a task or changing repeats doesn't move an existing task's line. Sorted by
    task, then date ("2026-11-07" before "2026-11-07-110000").
    """
    points = []
    for path in history.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            runs = data["runs"]
        except (ValueError, KeyError, OSError):
            continue  # not a Tier 2 result
        points += [(str(data.get("date", path.stem)), task, stats) for task, stats in summarize(runs).items()]
    return sorted(points, key=lambda point: (point[1], point[0]))


# --- Markdown -----------------------------------------------------------------------------------------

NONE = "n/a"  # no value (no verdict, no price)


def pct(value: float | None) -> str:
    return NONE if value is None else f"{value:.0%}"


def signed_pct(value: float | None) -> str:
    return NONE if value is None else f"{value:+.0%}"


def number(value: float | None) -> str:
    return NONE if value is None else f"{value:,.0f}"


def dollars(value: float | None) -> str:
    return NONE if value is None else f"${value:.4f}"


def with_spread(s: Spread, show: Callable[[float | None], str] = number) -> str:
    if s.mean is None:
        return NONE
    if s.n < 2:
        return show(s.mean)
    return f"{show(s.mean)} ({show(s.low)} to {show(s.high)}, sd {show(s.stdev)})"


def rate(s: Spread, runs: int) -> str:
    """A pass rate and how many verdicts it rests on, e.g. "67% (0% to 100%, sd 58%) [3/3]"."""
    return f"{with_spread(s, pct)} [{s.n}/{runs}]"


def averaged_table(per_task: dict[str, list[Comparison]]) -> list[str]:
    """The comparisons averaged over these tasks. An average that rests on only some of them says so."""
    lines = ["| Comparison | Meaning | Success difference | Input tokens | Cost |", "|---|---|---|---|---|"]
    for index, average in enumerate(overall(per_task)):
        cells = []
        for column, value in enumerate(average.values()):
            count = sum(1 for comparisons in per_task.values() if comparisons[index].values()[column] is not None)
            partly = f" ({count} of {len(per_task)} tasks)" if 0 < count < len(per_task) else ""
            cells.append(signed_pct(value) + partly)
        lines.append(f"| {average.name} | {average.meaning} | {' | '.join(cells)} |")
    return lines


def task_table(comparisons: list[Comparison]) -> list[str]:
    lines = ["| Comparison | Success difference | Input tokens | Cost |", "|---|---|---|---|"]
    return lines + [f"| {c.name} | {' | '.join(signed_pct(value) for value in c.values())} |" for c in comparisons]


def missing_results(stats: dict[str, dict[str, Stats]]) -> list[str]:
    """Per task, the conditions where a run lacks a verdict on either question, and how many have both."""
    lines = []
    for task, by_condition in stats.items():
        short = [f"{c} {s.graded} of {s.runs}" for c, s in by_condition.items() if s.graded < s.runs]
        if short:
            lines.append(f"- {task}: {', '.join(short)}")
    return lines


def trend_cell(s: Stats) -> str:
    """Success and input tokens, and how many verdicts there are if some are missing."""
    partly = f" [{s.success.n}/{s.runs}]" if s.success.n < s.runs else ""
    return f"{pct(s.success.mean)}{partly} · {number(s.input_tokens.mean)}"


def report(runs: list[dict[str, Any]], meta: dict[str, Any], history: Path | None = None) -> str:
    stats = summarize(runs)
    per_task = {task: compare(s) for task, s in stats.items()}
    reasoning = reasoning_tasks(runs)
    lines = [
        f"# Tier 2 — {meta.get('date', '')}",
        "",
        f"Model `{meta.get('model')}`, judge `{meta.get('judge_model')}`, summaries `{meta.get('summary_model')}`, "
        f"{meta.get('repeats')} repeat(s) per condition. Spread: mean (min to max, sd); [k/n]: verdicts out of runs.",
        "Success difference: + means the first condition did better. Input tokens and cost: + means the first "
        "used more.",
    ]
    missing = missing_results(stats)
    if missing:
        lines += ["", "## Missing results", ""]
        lines += [
            "How many runs have a graded answer to both questions. The averages below leave out what's missing, "
            "so don't compare a condition listed here until it's complete (\"Other errors\" says what went "
            "wrong; `--only TASK` reruns a task).",
            "",
            *missing,
        ]
    rereads = reread_tasks(runs)
    # Averaged apart: a factual task would water down what dropping thinking costs, and a task with
    # rereads mixes "summary savings" with "what the reread cost" in its token change.
    groups = [
        ("reasoning-dependent tasks", {t: c for t, c in per_task.items() if t in reasoning and t not in rereads}),
        ("other tasks", {t: c for t, c in per_task.items() if t not in reasoning and t not in rereads}),
        (
            "tasks where the questions may reread (tokens include the rereads)",
            {t: c for t, c in per_task.items() if t in rereads},
        ),
    ]
    for label, chosen in groups:
        if chosen:
            lines += ["", f"## Comparisons, averaged over {label} ({', '.join(sorted(chosen))})", ""]
            lines += averaged_table(chosen)
    header = (
        "| Condition | Success | Needle kept | Input tokens | Output tokens | Cache reads | Cache writes "
        "| Writing the summary | Cost | Binding errors | Other errors | Summary had evidence |"
    )
    for task, by_condition in stats.items():
        kind = "reasoning-dependent" if task in reasoning else "factual"
        kind += "; questions may reread" if task in rereads else ""
        lines += ["", f"## {task} ({kind})", "", header, "|---" * 12 + "|"]
        for condition, s in by_condition.items():
            evidence = f"{s.summary_had_evidence}/{s.evidence_checked}" if s.evidence_checked else NONE
            wrote = f"{number(s.summary_input.mean)} in, {number(s.summary_output.mean)} out"
            cells = [
                rate(s.success, s.runs),
                rate(s.needle, s.runs),
                with_spread(s.input_tokens),
                with_spread(s.output_tokens),
                with_spread(s.cache_read),
                with_spread(s.cache_write),
                wrote if s.summary_input.n else NONE,
                with_spread(s.cost, dollars),
                str(s.binding_errors),
                str(s.errors),
                evidence,
            ]
            lines.append(f"| {condition}: {CONDITION_NAMES[condition]} | " + " | ".join(cells) + " |")
        lines += ["", *task_table(per_task[task])]
        if by_condition["B"].summary_had_evidence:
            lines += [
                "",
                "B's summary kept the evidence on some repeats: there, B's result measures the summary, "
                "not what dropping thinking costs.",
            ]
    failures = [(r["task"], r["condition"], r["repeat"], e) for r in runs for e in r["binding_errors"]]
    if failures:
        lines += ["", "## Binding errors (by failing path)", ""]
        lines += [f"- {task} {condition} #{repeat}: `{error}`" for task, condition, repeat, error in failures]
    others = [(r["task"], r["condition"], r["repeat"], e) for r in runs for e in problems(r)]
    if others:
        lines += ["", "## Other errors", ""]
        lines += [f"- {task} {condition} #{repeat}: {error}" for task, condition, repeat, error in others]
    # A repeat's Liber conditions share the worker's calls: list them from the first one only.
    replies: dict[tuple[str, int], list[str]] = {}
    for r in runs:
        if r.get("summary_replies"):
            replies.setdefault((r["task"], r["repeat"]), r["summary_replies"])
    if replies:
        lines += ["", "## Summary replies worth a look", ""]
        lines += [
            "What the summary model wrote when it didn't finish a reply. Liber then asks once more "
            "(docs/decisions/0028). If a summary is still missing, all of that repeat's replies are here.",
            "",
        ]
        lines += [f"- {task} #{repeat}: {reply}" for (task, repeat), group in replies.items() for reply in group]
    # Every request asks the API to fail rather than drop a thinking block, and Liber leaves old
    # thinking out by itself, so the API should never report dropping one.
    dropped = [r for r in runs if r["usage"]["thinking_dropped"]]
    if dropped:
        lines += ["", "## Thinking blocks the API dropped (there should be none)", ""]
        lines += [f"- {r['task']} {r['condition']} #{r['repeat']}: {r['usage']['thinking_dropped']}" for r in dropped]
    # A model that tried a tool during the questions got nothing back (tier2.turn), but say so.
    refused = [(r["task"], r["condition"], r["repeat"], r.get("refused_tool_calls") or []) for r in runs]
    refused = [(task, condition, repeat, calls) for task, condition, repeat, calls in refused if calls]
    if refused:
        lines += ["", "## Tool calls refused during the questions", ""]
        lines += [f"- {task} {condition} #{repeat}: {', '.join(calls)}" for task, condition, repeat, calls in refused]
    # Condition F: how often the model recalled, and how much that added (it stays in context).
    recalls = [r for r in runs if r["condition"] == "F" and r.get("recall_calls")]
    if recalls:
        lines += ["", "## Recalls (condition F)", ""]
        lines += [
            "F's input tokens include these results, the tool's definition and the hint lines: "
            '"F vs B" prices recall as a whole. The tokens below are the results alone.',
            "",
        ]
        lines += [
            f"- {r['task']} F #{r['repeat']}: {r['recall_calls']} recall(s), about {r.get('recall_tokens', 0):,} tokens"
            for r in recalls
        ]
    # Tasks that allow tools during the questions: rereads are part of the answer's cost (their requests
    # are in the token columns), so list who reread what.
    allowed = [r for r in runs if r.get("tools_in_questions")]
    if allowed:
        lines += ["", "## Rereads during the questions (allowed by the task; in the token counts)", ""]
        for task in sorted({r["task"] for r in allowed}):
            for condition in CONDITIONS:
                cell = [r for r in allowed if r["task"] == task and r["condition"] == condition]
                if cell:
                    reread = sum(1 for r in cell if r.get("question_tool_calls"))
                    calls = sum(len(r.get("question_tool_calls") or []) for r in cell)
                    lines.append(f"- {task} {condition}: reread in {reread} of {len(cell)} runs ({calls} tool calls)")
    if history is not None:
        points = trends(history)
        if points:
            columns = " | ".join(f"{c} success · input" for c in CONDITIONS)
            lines += ["", "## Trends", "", f"| Task | Date | {columns} |", "|---" * (len(CONDITIONS) + 2) + "|"]
            for date, task, by_condition in points:
                cells = [trend_cell(by_condition[c]) for c in CONDITIONS]
                lines.append(f"| {task} | {date} | " + " | ".join(cells) + " |")
    lines += [
        "",
        "Notes: the cost is every call a condition needs, input and output: its questions, D's compaction call,",
        "and for B, C, E and F the worker's summary calls (for C also its notes). The setup turns, the same for",
        "all, and the judge aren't in it. The tasks set no prompt-cache markers, so cache reads and writes are",
        "only what the API caches on its own. In a real chat most input is cached and far cheaper, so these",
        "costs compare the conditions here; they don't predict what a chat would save. All conditions share",
        "each repeat's history, so differences within a repeat are paired; the spread shown is per condition.",
        "",
    ]
    return "\n".join(lines)


def history_paths(directory: Path, now: datetime) -> tuple[Path, Path]:
    """evals/history/<date>.json and .md for a new run (a second run that day gets the time added)."""
    directory.mkdir(parents=True, exist_ok=True)
    stem = now.strftime("%Y-%m-%d")
    if (directory / f"{stem}.json").exists():
        stem = now.strftime("%Y-%m-%d-%H%M%S")
    return directory / f"{stem}.json", directory / f"{stem}.md"


def save_history(json_path: Path, report_path: Path, runs: list[dict[str, Any]], meta: dict[str, Any]) -> None:
    """Write (or rewrite, as the run goes on) the results and their report."""
    meta = {**meta, "date": json_path.stem}
    json_path.write_text(json.dumps({**meta, "runs": runs}, indent=2) + "\n", encoding="utf-8")
    report_path.write_text(report(runs, meta, json_path.parent), encoding="utf-8")


def write_history(
    directory: Path, runs: list[dict[str, Any]], meta: dict[str, Any], now: datetime
) -> tuple[Path, Path]:
    json_path, report_path = history_paths(directory, now)
    save_history(json_path, report_path, runs, meta)
    return json_path, report_path
