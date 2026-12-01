# 0020 — Suggested plans: Liber proposes a summary, the user accepts it

- Status: Proposed
- Date: 2026-12-01
- Builds on: §6 (the threshold break point's "propose a plan"), [ADR 0014](0014-dashboard.md) (the
  dashboard), [ADR 0019](0019-context-meter.md) (the context meter)

## Context
§6 says that when a chat passes the threshold (70% of the window by default), "v1 behavior: notify
and propose a plan in the dashboard; auto-apply is opt-in". Only part of that was built:
- Every request records its estimated share of the window (`requests.context_share`).
- `LIBER_THRESHOLD_AUTO_APPLY` applies a pending version at the threshold. It does nothing unless
  the user has already made one.
- Nothing proposes a plan. The 2026-11-04 PROGRESS entry (Session 4b) deferred it: proposing "needs
  summaries, Session 5". The worker has written summaries since Session 5.

So every compaction is manual. In the first real one (2026-11-19), the owner:
1. noticed the chat was large;
2. picked a message to summarize through;
3. clicked Summarize, then Apply;
4. queried the database to check it worked.

That request went from about 101k to 69k tokens.

What's already there:
- **Where a summary can end:** `views.summary_ends` lists the places, under §5's rules.
- **Every check `create` makes:** the range, worker readiness, and the §6 shrink check.
- **The preview:** `cost.estimate`, giving tokens per request now and after, the one-time cost,
  and the payback.
- **A free time to apply:** the idle break point applies a pending version at the next new turn
  after `LIBER_IDLE_APPLY_SECONDS`. The prompt cache has expired by then, so there's no extra
  cache cost. In the 2026-11-19 example, applying straight away wrote about 34k tokens to the
  cache again. By estimate, that pays back after about a dozen turns.

Two facts shape the design:
- **70% of a 1M window is 700k tokens.** The dogfooding chats ran at about 100k (10%). A proposal
  that only appears past the threshold would almost never appear.
- **Claude Code compacts on its own** near the end of its window, replacing the whole conversation
  with a summary. Liber's value is keeping the recent turns word for word while shrinking the
  rest. That's worth doing well before either limit.

## Options considered
1. **Propose only past the threshold** (§6 as written). Simple, but it would rarely appear with a
   1M window.
2. **Propose whenever a summary would save enough** (chosen). The threshold then only marks a
   chat as urgent.
3. **Apply automatically** at the threshold or when idle, without asking. That's an auto-rule,
   which §6 keeps opt-in and off by default. Left for later; see the open questions.
4. **Have the worker compute proposals in the background and log or notify.** That's the
   "notify" half of §6 with no dashboard open. Left for later: the dashboard is where the user
   decides, and the proposal is cheap to compute when the page loads.

## Decision
1. **What's proposed:** a summary of the oldest part of the live region, through an exchange end
   chosen by fixed rules (no model call):
   - **It keeps recent turns.** The newest `LIBER_SUGGEST_KEEP_EXCHANGES` completed exchanges
     (default 3) stay as they are, plus the turn in progress.
   - **It only covers what the worker has summarized.** The end is the latest one such that every
     exchange from the live region's start through it has its summary (and notes, with
     carry_forward_reasoning). If the newest exchanges are still waiting for the worker, the
     proposal stops before them.
   - **It must save enough.** The estimated saving per request (§6's sizes, thinking not counted)
     must be at least `LIBER_SUGGEST_MIN_SAVING_TOKENS` (default 10,000) and at least
     `LIBER_SUGGEST_MIN_SAVING_SHARE` (default 0.10) of the latest request's size, as the API
     counted it. A small saving isn't worth a cache restart and the reasoning it drops.
   - **It passes every check `create` makes**, the shrink check included, because it is built the
     same way: a dry run of `create`, with no version written.
   - **None while a version is pending.** The page shows the pending one instead, as now.
   - **No pins.** Kept code (ADR 0017) is part of the summaries anyway. Pins stay a manual choice
     (`liber plan create --pin`).
2. **Where it's shown:**
   - **Session page:** a box above the plan panel. It says "Suggested: summarize messages a–b
     (N exchanges, topics …), keeping the last 3 exchanges as they are", and shows the same
     preview as the Summarize form.
   - **Session list:** a "plan suggested" marker. It's computed only for the 10 most recently used
     sessions, so the page stays fast. A chat past the threshold, by the meter's exact count, is
     also marked "over 70%".
   - **CLI:** `liber plan suggest --session S` prints the same proposal and the `create` command
     for it.
3. **Accepting it.** Two buttons, both ordinary commands, so a stale page can't create anything
   `create` would refuse:
   - **"Apply when the cache has expired"** (the default below the threshold): `create` only. The
     idle break point applies it at the next new turn after a break, when applying costs nothing
     extra. The page says so.
   - **"Apply at the next turn"** (the default past the threshold): `create`, then `apply`, with
     the one-time cost shown.
   - No "Dismiss": nothing about a proposal is stored. It is worked out again on every page load,
     so it can't go stale. Ignoring it costs nothing.
4. **Unchanged:**
   - The request path, the break points, and `LIBER_THRESHOLD_AUTO_APPLY`, which still applies
     only a version that already exists.
   - Hard rule 5: a proposal only adds a frozen block after the existing ones (a minor
     compaction, D6). It never edits one.
5. **The defaults are starting points,** to be tuned while dogfooding: 3 exchanges kept, 10,000
   tokens and 10% saved, 10 sessions on the list.

## Implementation notes (for the build)
- **Split `commands.create_now`** into a read-only part that builds and checks the operations,
  and the write. `create` keeps its single `BEGIN IMMEDIATE` transaction. The proposal uses the
  read-only part in an ordinary read, so the dashboard never holds the write lock (hard rule 1).
- **`commands.suggest(store, session_id, settings) -> Suggestion | None`** is shared by the
  dashboard and the CLI, as `create`, `apply` and `undo` already are.
- **Tests:**
  - the chosen end: K exchanges kept, readiness fallback, nothing when too few exchanges;
  - the saving gate, at both minimums;
  - no proposal while a version is pending, and the shrink check;
  - both buttons, and accepting from a stale page;
  - the session list's limit, the threshold mark, and the CLI output.

## Consequences
- A chat gets a ready-made compaction without the user choosing a message. With the idle
  button, it costs no extra cache write.
- A dashboard load does a little more work: one dry run per session shown.
- Liber now suggests what to drop. The user still decides, and the preview says what it costs and
  drops. A poor default (too many or too few exchanges kept) would show up while dogfooding as
  proposals the owner never accepts, or regrets.
- The threshold becomes a marker of urgency, not the trigger. If it is kept as the trigger for
  `LIBER_THRESHOLD_AUTO_APPLY`, 70% may be too late for 1M windows.

## Open questions for the owner
1. **What to keep:** a fixed number of exchanges (3), or a token budget? Exchanges in Claude Code
   vary a lot in size, since one agentic task can be most of a chat.
2. **The default button below the threshold:** "when the cache has expired" (free, but later), or
   "at the next turn"?
3. **Auto-apply:** should `LIBER_THRESHOLD_AUTO_APPLY` (opt-in) also create the suggested version
   when none is pending? Auto-apply would then work without a manual plan.
4. **The threshold:** should 70% be lower for 1M windows, or set per model?
5. **Claude Code's own compaction:** if Claude Code measures its context from the API's usage
   (not checked), Liber's reductions also put it off. Is that wanted, or should Liber's proposals
   assume Claude Code may compact first?
