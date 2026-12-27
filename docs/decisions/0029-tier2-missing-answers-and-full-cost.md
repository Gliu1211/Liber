# 0029 — Tier 2: a missing answer isn't a wrong one, and every call is priced

- Status: Accepted (owner, 2026-12-27)
- Date: 2026-12-26

## Context
The owner's Tier 2 run of 2026-12-25 (chat model Sonnet 5.6) had three problems. All are in how Tier 2
measures, not in Liber's request path.

1. **Full context "failed" a task it most likely never got to answer.** All three A runs of
   `derived_pool_load` have blank answers: HTTP 200, no output tokens, no error recorded. The page
   scored them as wrong, so it said that dropping thinking *helps* on reasoning tasks (A vs B: −33%).
   - That's what a declined request looks like
     ([API docs](https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback)): HTTP
     200, `stop_reason: "refusal"`, empty `content`. `turn()` only knew `max_tokens` and `tool_use`,
     and took every other stop reason for a finished reply.
   - The question asked for "your reasoning". The docs name such prompts as the usual cause of the
     refusal category `reasoning_extraction`. Only A still had the earlier thinking in its context;
     B, C and D answered the same question. In November, on Sonnet 5.5, A answered it every time.
   - The run didn't save the stop reason, so this is the likely cause, not a proven one.
2. **Missing results were easy to miss.** On `code_reconstruction_reread`, B and C had a result on one
   repeat of three, because a summary was missing. The page said "100% [1/3]", and its averages said
   nothing.
3. **The cost favoured Liber.** It left out output tokens and the worker's summary calls, but included
   client compaction's own call (ADR 0015, decision 6).

## Options considered
- **Ask a declined question again.** The docs say the same request usually gets another refusal.
- **Let another model answer it** (the API's `fallbacks`). One condition would then mix two models.
- **Return usage from the worker's `ModelClient`** to price its calls. That changes the product for
  something only the eval needs. Listening on the HTTP client gives the same numbers from outside.

## Decision
1. **Only a reply that ended on its own is an answer** (`end_turn` or `stop_sequence`). After any other
   stop reason, or a reply without text to a question, there is no verdict. The run records an error
   with the stop reason, the refusal category and what the reply held.
   - A binding break, a 400 about a thinking block after Liber's edit, still counts as a failed answer
     (ADR 0015).
   - The needle question isn't asked after a declined probe: the docs expect another refusal.
   - The same rule covers client compaction's summary and the judge's reply. A declined setup turn
     ends the repeat.
   - Blank answers in older files count as missing too, in the trends as well. The files stay as they
     are.
2. **The report starts with what's missing.** Before any average, "Missing results" lists each condition
   where a run lacks a verdict on either question. An average that rests on only some of its tasks says
   so ("1 of 2 tasks"), and so do trend cells ("[1/3]"). "Other errors" also says why the judge gave no
   verdict.
3. **Every call a condition needs is priced, input and output** (`total_cost`): its two questions, D's
   compaction call, and the worker's calls: summaries for B, E and F, summaries and notes for C.
   - `Rates` gets an optional `output` price. If any part is unknown, the cost is "n/a" rather than
     too low.
   - Setup, which all conditions share, and the judge aren't included.
   - The saved field has a new name, because `cost` in older files means something else.
4. **Summary replies that went wrong are kept.** The run saves what the summary model wrote when it
   didn't finish, and all of a repeat's replies if a summary is missing. Tier 2's conversations are made
   up, so nothing private is in them. `liber serve` still never keeps such a reply (ADR 0028).
5. **`--only TASK [TASK ...]`** runs just those tasks, so a lost result can be made up cheaply.
6. **`derived_pool_load` asks for "the evidence behind them"** instead of "your reasoning", as the docs
   suggest.
7. **"Thinking dropped" is no longer a column.** It counts blocks the *API* reports dropping. Tier 2 asks
   the API to fail instead, and Liber leaves old thinking out by itself, so 0 is the expected value. The
   report now lists it only when it isn't 0.

## Consequences
- **Some earlier results read differently.** In the 2026-12-25 run, A vs B on reasoning tasks now rests
  on one task of two, at +0%. In the 2026-11-10 run, A on `dead_end_debugging` goes from 80% to 100% of
  4 answers.
- **What counting every call would change in the 2026-12-25 run.** An estimate: the run didn't save the
  worker's usage, so that part is worked out from the size of its requests and a guess at its replies.

  | Cost | Input only, without the worker | Every call |
  |---|---|---|
  | B vs client compaction, six tasks | -66% (-59%) | -66% (-64%) |
  | C vs client compaction, six tasks | -61% (-54%) | -61% (-59%) |
  | B vs full context, the five tasks it answered | -73% (-57%) | -62% (-45%) |
  | C vs full context, the five tasks it answered | -70% (-52%) | -56% (-38%) |

  First the tasks' costs added up, then in brackets the average of each task's own saving, which is how
  the report counts. So little changes against client compaction, and the saving against full context
  shrinks.
- **These costs still don't predict a real chat's.** Tier 2 sets no prompt-cache markers. In a real chat
  most input is read from the cache, for a twentieth of the price on Sonnet 5.6, so using fewer tokens
  saves less money there. That needs its own measurement.
- A question reworded since a run can't be graded again (`--rejudge` skips it), so older answers to the
  pool question keep their verdicts.
- This changes ADR 0015: decision 5 (which replies have no verdict), decision 6 (cost, thinking dropped)
  and the two follow-ups under Consequences.
