# 0032 — A larger quality test: does Liber's way of compacting keep more?

- Status: Accepted (owner, 2026-12-30)
- Date: 2026-12-30

## Context
Tier 2 (ARCHITECTURE.md §12, ADR 0015) shows that Liber's parts work. It can't show whether Liber's way of
compacting is better than a client's. The owner sent a proposal for a larger test: summary model and
strategy compared in a 2 × 3 table, 40 tasks in eight categories, a reliability suite and finer metrics, in
1,735 runs. This ADR says what to take over, what to change and why, and in which steps. Nothing is built or
paid for yet. What it says about the API's own compaction is from the docs; none of that has been tried.

**Why today's seven tasks can't answer it** (four paid runs; three are in `evals/history/`):
- In the last two runs, Liber with notes (C) and the simulated client (D) scored the same on all seven. Liber
  without notes (B) differed on one.
- Three tasks pass and two fail in every run, whichever of B, C and D compacted the chat. B, C and D never lost a
  planted fact.
- The comparison isn't even: Haiku writes Liber's summaries, Sonnet writes the client's.
- The chats have at most about 10,500 tokens and are compacted once. Real ones are compacted at 150,000 tokens
  (the [API's default](https://platform.claude.com/docs/en/build-with-claude/compaction-threshold)) or about
  367,000 (Claude Code with a 1M window, ADR 0030), and then again.
- Repeats say little: in 114 of 120 cases, all repeats of a task in one condition had the same result (blank
  answers left out, as in ADR 0029).

**Taken over from the proposal:** the same summary model on both sides; more tasks, not more repeats; names and
numbers filled in at random; questions drawn only after the compaction; checks in code, not by a judge;
differences per task, with an interval; missing results apart; Tier 2's history stays as it is.

**What should change** (checked for this ADR, all offline):

1. **More tasks and more checks per task help. Repeats don't.** Simulated, with repeats that agree as often as
   they did so far:

   | Tasks × repeats | Checks per task | Uncertainty of a difference (95%) |
   |---|---|---|
   | 15 × 3 | 1 | ±27 points |
   | 15 × 3 | 8 | ±14 points |
   | 40 × 1 | 8 | ±8 points |
   | 40 × 3 or 40 × 5 | 8 | ±8 points |

   (Points are percentage points of checks passed.) How much the tasks differ is an assumption. Other
   assumptions move the numbers, not their order.
2. **New names and numbers don't make a new task.** If eight templates with five variations each count as 40
   tasks, 13% to 37% of the comparisons show a difference that isn't there (simulated; the more alike the
   variations, the more). It should be 5%. So the template is what counts.
   [Anthropic's advice](https://www.anthropic.com/research/statistical-approach-to-model-evals) is the same:
   compare in pairs, and treat questions with a common source as one group.
3. **One average over all tasks would mostly show how they were mixed.** Two things should pull in opposite
   directions, and none of the seven tasks has either:
   - *Compacting several times* should favour Liber. A client's second summary
     [summarizes the first one again](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand).
     Liber never summarizes a frozen block again (D5).
   - *Long tool loops* should favour the client. Liber writes one summary per exchange, of at most 1,200
     characters (plus code from the replies, and notes if they're on). Its summary model gets only part of a long
     exchange (ADR 0013): with 20 tool results of 8,000 characters, 18% of the lines. A client's compaction reads
     them all.
4. **Liber's notes shouldn't be the main comparison.** They're off by default (ADR 0013), so a result with notes
   isn't what a user gets. But they matter: in the last two runs, Liber passed the calculation in
   `derived_pool_load` in 2 of 6 cases without notes and in 6 of 6 with them, like the client. So what notes add
   gets a result of its own.
5. **"Unexpected recall" can't tell the conditions apart.** No summary holds every setting of a 20,000-token
   file. The two tasks of this kind failed in every compacted chat that had no pins or recall. They belong in a
   comparison where both sides can look things up.
6. **The simulated client is too weak an opponent.** Its prompt is one paragraph of ours, and it keeps no recent
   turns. The API has [its own compaction](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand)
   (beta), with its own prompt, and an app can
   [keep the recent turns](https://platform.claude.com/docs/en/build-with-claude/compaction-keep-recent-turns).
7. **Most of the reliability suite exists.** Three tests are missing (table below).

## Options considered
1. **The proposal as it is.** About $475 with chats of 60,000 tokens, a new one for every repeat as in Tier 2
   (other sizes as under "Steps"). 1,240 of its 1,735 runs are repeats.
2. **More tasks in today's Tier 2.** Cheap, but the summary models stay uneven, the chats short, and each is
   compacted once.
3. **The owner's real chats.** Real, but nobody knows the right answers, and they're private.
4. **Real Claude Code through Liber.** The most realistic. But every run goes its own way, so no two conditions
   would have the same chat. Maybe later.
5. **A smaller test with the same aims (chosen).**

## Decision
A second suite beside Tier 2's seven tasks: `uv run python -m liber.evals.compare --live`. It's manual and paid,
and refuses to run in CI. It isn't a release gate: it's for this question, and for later changes to how Liber
summarizes.

### Conditions

| | Summaries by | The older part of the chat | Compacted |
|---|---|---|---|
| A | nobody | stays as it is (the upper bound) | never |
| B | Haiku 5.5 | Liber (default settings) | three times |
| C | Haiku 5.5 | Liber with notes | three times |
| G | Haiku 5.5 | the API's compaction | once, and three times |
| I | Sonnet 5.6 | Liber (default settings) | three times |
| H | Sonnet 5.6 | Liber with notes | three times |
| D | Sonnet 5.6 | the API's compaction | once, and three times |

- That's nine runs per chat. Liber needs only one each: compacted once or three times, it sends the same text,
  only grouped under more headings. That holds as long as the summaries keep at most 12,000 characters of code,
  the limit for one summary block (ADR 0017; tried offline). The command checks it for each chat, and runs Liber
  both ways where it doesn't hold.
- The letters are the proposal's. This D isn't Tier 2's D, which stays as it is.
- Sonnet 5.6 has the chat and answers the questions, in every condition.
- Each side writes its summaries as in real use: Liber one per exchange, with low effort; the API one for
  everything, with the chat's effort. That's part of what is compared.
- H and I rely on ADR 0026 (summary models that always think). It's still Proposed, and its code is in `main`.
  Without it, the test has only A, B, C and G.

### Chats
- About 60,000 tokens each. A chat is written once, live and with the full context, so the reasoning in it is
  real. Every condition gets the same one.
- Two kinds, half of the templates each. *Short exchanges:* about 20 of them. *Long tool loops:* three, each with
  about ten tool results of 8,000 characters. Liber's summary model sees 36% of the lines in such a loop today.
  (Note, 2027-01-02: 30 such results alone are about 67,000 tokens. So a chat with long tool loops has about
  80,000, not 60,000.)
- "Once" means at the end, "three times" means after each third. Each third ends with two short exchanges. A
  compaction keeps those two word for word, without their reasoning, as Liber has to (ADR 0012).
- Prompt caching is on, as in real clients.

### Tasks
Six kinds. A template is a task whose names, numbers, files and order of questions come from a seed: a number
that settles every random choice, so the same seed always gives the same task.

| Kind | In the proposal | After the compaction, the model has to |
|---|---|---|
| Facts | factual retention | give values that came up in passing |
| Reasons | reasoning preservation, derived knowledge | say what ruled a cause out; do a calculation again after one input changed |
| Dead ends | negative knowledge | go on debugging without trying the same fixes again |
| Rules | constraint preservation | write code that keeps to earlier rules |
| Changes of mind | temporal consistency | follow the latest of several versions |
| Several files | multi-file dependencies, long-horizon execution | finish a half-done migration |

- Eight checks per template. What they need was said early, in the middle or late in the chat, but before the
  last two exchanges.
- It must have come up in the chat, and not be in a file that the model can read again. Otherwise every
  condition passes, as in `code_reconstruction_reread`.
- The command compacts first. Only then does it draw the eight checks from a larger pool, the same for every
  condition.

### Asking and grading
- Each check is asked by itself, from the same point: the compacted chat plus one question. So an earlier answer
  can't help or hurt a later one, and a request that fails costs one check.
- The model has the chat's tools. They work on the template's files in memory, for at most five rounds, as in
  Tier 2.
- Code decides, not a judge: right, "don't know" or wrong. Values are asked for in a fixed form that allows
  "don't know". A wrong value that's somewhere in the chat was mixed up or is out of date; one that isn't was
  invented. The report counts them apart. A wrong result of a calculation is just wrong.
- Files that the model wrote are read with Python's own parsers (code, JSON, TOML) and never run. Running them
  would mean running a model's code on the owner's computer, and a separate process isn't a sandbox. If parsing
  turns out to be too weak, running tests in a container is a decision of its own.
- Every template has tests: the right answers pass, typical wrong ones fail.

### What is compared (fixed now, before anything is paid for)
- **Four main results:** Liber (default settings) minus the API's compaction, with the same summary model. Each
  is the average of B − G and I − D, in points: with short exchanges and with long tool loops, against one
  compaction and against three. There's no average over the four, and the report shows B − G and I − D next to
  each.
- **A fifth:** what notes add, the average of C − B and H − I over all chats. If the owner turns notes on by
  default after the pilot, the first four results use C and H instead. That's settled before the main run.
- Each comes from the differences per template, with a 99% interval (Student's t, the usual method for few
  cases). So there's at most a 5% chance that any of the five shows a difference that isn't there.
- **Also shown, as hints for later tests:** Haiku or Sonnet as the summary model; B − D and C − D, the choice a
  user has today; what compacting three times costs the client; each kind of task; what was said early or late.
- **Missing answers come first** (ADR 0029). `--resume` asks for them again. A check counts in a comparison only
  if every condition in it has an answer. The report also counts missing answers as failed. If that changes a
  main result, it's undecided.
- **Broken templates:** if A fails more than one check, the template doesn't count and is listed. A isn't part of
  any main result, so this favours neither side.
- **The proposal's metrics,** per condition:

  | In the proposal | Here |
  |---|---|
  | Task completion | tasks with all eight checks right |
  | Evidence retention | checks whose answer is still in the context |
  | Constraint adherence | the checks of "Rules" and "Changes of mind" |
  | Hallucination rate | invented values |
  | Redundant tool calls | files read, and fixes tried again |
  | Cost per successful task | dollars per right check, and per task with all eight right |
  | Recovery rate | step 8: answers that were gone and were found again |
  | Completion rate | missing answers |
  | Latency p50/p95 | the median and the longest (too few for a p95); how long a compaction makes the user wait |
  | Cache-adjusted cost | cached tokens count at their own price |

- **Tokens left and dollars** stand next to every main result. The dollars are worked out as if each condition
  had run alone: its first request saves the context in the cache, the others read it. They're the price of this
  test. What a whole chat costs is ADR 0030's question, and its rules for claims apply here too.

### Steps
Each is its own pull request, and the owner starts each one and each paid run.

| | Pull request | Then the owner runs | Price |
|---|---|---|---|
| 1 | The three missing reliability tests | | |
| 2 | Templates: the format, the checks, the first two | | |
| 3 | The conditions | | |
| 4 | Differences, intervals and the report | | |
| 5 | The command: limit, resume, saved chats | first run: 2 templates × 9 runs | $5 |
| 6 | Ten more templates | pilot: 12 templates × 9 runs | $30 |
| 7 | The test set: 24 to 36 new templates | main run, once: 216 to 324 runs | $60 to $90 |
| 8 | Looking things up: two more conditions, 12 more templates | 12 templates × 4 runs (A, G, K, L) | $10 |

Together that's 390 to 498 runs for about $105 to $135, at list prices. The sizes behind it are assumed: chats of
60,000 tokens, 14,000 of them written by the model; per run 14 requests, 4,000 tokens written and 10,000 read
from files. With clearly smaller or larger sizes it's $80 to $185. The first run will show.

- **First run:** does the API take all of this? Not known yet:
  - whether a compaction written by Haiku works in a chat with Sonnet (the docs allow another model);
  - whether it goes together with our strict check, where the API refuses a request whose reasoning doesn't fit
    the messages before it (`prefix_mismatch_behavior: "error"`);
  - whether Sonnet writes a summary within the worker's 60 seconds.

  If the first or second fails, D's and G's summaries both go in as plain text.
- **Pilot:** a template is rewritten if A fails more than one check, or if the other conditions together pass
  fewer than 10% or more than 90%. Never because of who is ahead. How much its differences vary decides the size
  of the main run: 24 templates if that gives ±15 points or better for each of the first four results, otherwise
  36. With six templates per kind of chat, that's a rough guess. If 36 aren't enough either, the owner decides
  whether to go on.
- **The pilot is for developing.** Liber may be changed because of what it shows, for example for long tool loops.
  A changed Liber runs again on the saved chats, so only its own conditions cost money (about $12). The pilot's
  templates don't count in the main run.
- **The test set is kept apart.** A new session writes it from the format, the six kinds and two examples. It's
  told not to open Liber's prompts and results, and its pull request lists what it read. That's an instruction,
  not a barrier: every session starts with ARCHITECTURE.md and PROGRESS.md. The test set goes into `main` together
  with the results. If Liber's summaries change after that, new claims need new templates.
- **Looking things up:** K is Liber (default settings) with recall, where the model can ask Liber for the original
  text. L is the API's compaction and a search over the old messages, with recall's limits. Haiku writes the
  summaries for both, and the chats are compacted three times. The 12 templates ask about details that nobody
  mentioned. Compared: K − L (which search finds more) and K − G (what recall adds over a client without a
  search), with a 97.5% interval each: ±14 to ±26 points.

### Code
A package, `liber/evals/compare/`:
- `chats.py`: `Template`, `Chat`, `Check`, and helpers that make long files, logs and tool results from a seed.
  (Note, 2027-01-02: built as three files. `checks.py` has the checks and the grading, `filler.py` the long files.)
- `templates/`: one file per kind.
- `conditions.py`: a chat and the points where it's compacted go in; the compacted messages come out, with
  tokens, seconds and `usage`. Liber's side runs its real request path in-process, as Tier 2 does.
- `results.py`: pairs, intervals, and what's missing. A test simulates many runs and checks that the interval
  holds the truth as often as it says.
- `report.py`, and `run.py` for the command.

The command:
- needs `--max-dollars`, and starts no request once the API's `usage` adds up to that;
- takes the key from the environment or asks for it, and never saves it;
- says what it expects to cost before it starts;
- saves after every run, and `--resume FILE` goes on from there;
- works on several templates at a time, because one takes more than 200 requests;
- keeps the chats on the owner's computer (git-ignored), so later conditions can use them again. Reasoning blocks
  only work with the same model and account;
- writes results to `evals/compare/`, so Tier 2's files and trends don't change.

### Reliability tests

| Scenario | Tests today | Missing |
|---|---|---|
| Cut-off summary, invalid JSON, refusal | `test_worker_client.py`, `test_worker.py` (ADR 0028) | |
| Worker timeout | the errors an API answers with | a call that really times out |
| Several compactions | two in a row, three once (`test_keep_setup.py`, Tier 1) | five in a row |
| Expired cache | `test_cache_lifetime.py` | |
| Requests at the same time | `test_chain.py`, `test_going_back.py`, `test_store_wal.py` | |
| Interrupted session | a client that hangs up; a restart with an older database, where the plan still applies | that a restart doesn't change the bytes sent |
| Conflicting summaries | their order (whether the model follows the latest is for "Changes of mind") | |
| Failed recall | `test_recall.py`, `test_mcp_server.py` | |

Liber already does the right thing in the three missing cases (tried offline for this ADR). The tests keep it
that way.

### What the results would mean

| Result | What follows |
|---|---|
| Liber keeps more after three compactions | Its main idea holds for chats like these. It may be claimed, with the interval and the tokens it needed, if B − G alone is above zero too (see below). |
| The API's compaction keeps more in long tool loops | Liber's summaries of long exchanges are too short. That needs an ADR, then new templates. |
| Notes add something | The owner decides whether they're on by default, with their price next to it. |
| No clear difference | This test found no reason in quality for or against Liber. A difference smaller than the interval may still exist. |
| Liber keeps less everywhere | The owner decides whether the approach should change. |

All results are kept and shown, also those against Liber.

## Consequences
- **It shows large differences only.** With 12 templates per main result (24 in all), the uncertainty is ±14 to
  ±26 points, depending on how much the templates differ. With 18 it's ±11 to ±20. At ±15, it finds a real
  difference of 20 points in about 8 of 10 cases.
- **It can't show that two ways are equally good.** That takes at least 40 templates per main result. So "the same
  quality for less money", the proposal's second goal, would need a larger test and ADR 0030's numbers.
- **What it says nothing about:** chats much longer than 60,000 tokens; other chat models; Claude Code's own
  compaction, which has another prompt and
  [puts some things back](https://code.claude.com/docs/en/context-window), such as the project's CLAUDE.md; how a
  chat goes on differently after its first compaction, because the chat is written with the full context.
- **What stays uneven:**
  - *For the client:* with Sonnet, the API's compaction reads the chat's reasoning. Liber's default never does.
    That's a real difference between the two.
  - *Against the client:* from the second compaction on, D can't read the newer reasoning. In a real chat it
    could. Here the chat was written with the full context, and reasoning is only valid after the messages it was
    written for (ADR 0012). B − G is free of this, because Haiku can't read Sonnet's reasoning at all (from the
    docs). That's why a claim also needs B − G alone to be above zero.
  - *Length:* with short exchanges, Liber will probably keep more text than one compaction does, and with long tool
    loops less. The report shows the tokens, but not how much of a difference comes from length alone.
- **The same AI writes Liber, the tasks and the checks.** That's why the comparisons are fixed here, the test set
  is written apart, and the owner reads the templates: 48 to 60 of them, perhaps 50 lines each. (Note, 2027-01-02:
  the first two have about 230 and 150 lines. Printed as a chat with its questions, they're 900 and 620 words.)
- **Decisions for the owner:** this design and its budget (about $35 up to and including the pilot), and ADR 0026.
  After the pilot: whether notes should be on by default, and what to do about long exchanges.
