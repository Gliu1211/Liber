# 0020 — Suggested plans: Liber proposes a summary, the user accepts it

- Status: Accepted (owner, 2026-12-01); the owner's answers to its open questions are marked in the Decision;
  amended by [ADR 0031](0031-use-the-cache-lifetime-the-client-asks-for.md) (how long a break has to be before a waiting plan applies)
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
2. **Propose whenever a summary would save enough** (chosen). The threshold then marks a chat as
   urgent, and is what the opt-in auto-apply acts on.
3. **Apply automatically, without asking.** §6 keeps that opt-in and off by default. Chosen only
   behind `LIBER_THRESHOLD_AUTO_APPLY` (owner, 2026-12-01; see 4 below).
4. **Have the worker compute proposals in the background and notify.** That's the "notify" half of
   §6 with no dashboard open. Left for later: the dashboard is where the user decides, and the
   proposal is cheap to compute when the page loads.

## Decision
1. **What's proposed:** a summary of the oldest part of the live region, through an exchange end
   chosen by fixed rules (no model call):
   - **It keeps a token budget of recent turns** (owner, 2026-12-01). The turn in progress and the
     newest completed exchanges stay as they are, until they hold at least
     `LIBER_SUGGEST_KEEP_TOKENS` (default 20,000 estimated tokens, thinking not counted). Whole
     exchanges only, so the oldest one kept may take the total past the budget. A count of
     exchanges was rejected because exchanges vary so much in size: one agentic task can be most
     of a chat.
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
2. **The threshold is set per model** (owner, 2026-12-01).
   - `LIBER_CONTEXT_THRESHOLDS` is a table of shares by model id prefix (longest prefix wins, as
     for prices). Its defaults:
     - 0.7 for 200k windows (140k tokens);
     - 0.2 for 1M windows (200k tokens: about where a 200k model would stop, and twice the size of
       the dogfooding chats).
   - `LIBER_CONTEXT_THRESHOLD` (0.7) stays the fallback for a model with a known window but no
     entry.
   - The request path's threshold break point uses the same table.
3. **Where it's shown:**
   - **Session page:** a box above the plan panel. It says "Suggested: summarize messages a–b
     (N exchanges), keeping the newest ~K tokens as they are", and shows the same preview as the
     Summarize form.
   - **Session list:** a "plan suggested" marker. It's computed only for the 10 most recently used
     sessions, so the page stays fast. A chat past its model's threshold, by the meter's exact
     count, is marked "over N%".
   - **CLI:** `liber plan suggest --session S` prints the same proposal and the `create` command
     for it.
4. **Accepting it.** Two buttons, both ordinary commands, so a stale page can't create anything
   `create` would refuse:
   - **"Apply when the cache has expired"** (the default below the threshold; owner, 2026-12-01):
     `create` only. The idle break point applies it at the next new turn after a break, when
     applying costs nothing extra. The page says so.
   - **"Apply at the next turn"** (the default past the threshold): `create`, then `apply`, with
     the one-time cost shown.
   - No "Dismiss": nothing about a proposal is stored. It is worked out again on every page load,
     so it can't go stale. Ignoring it costs nothing.
5. **Opt-in auto-apply creates the suggested version** (owner, 2026-12-01).
   - With `LIBER_THRESHOLD_AUTO_APPLY` on, when a chat is past its threshold and has no pending
     version, the background worker creates the suggested version and asks for it to be applied.
     It's applied at the next clean turn, as Apply is.
   - The worker checks after it finishes a session's job, by the latest request's exact count, so
     the version is made only once the summaries it needs exist. It does this off the request path
     (hard rule 4), and logs `plan_suggested_and_applied`.
   - Off by default, as §6 requires. Without it, nothing is created unless the user accepts.
6. **Claude Code's own compaction** (owner, 2026-12-01): if Claude Code measures its context from
   the API's usage, Liber's reductions also put off its own compaction. That's wanted. Proposals
   don't try to act before Claude Code does.
7. **Unchanged:**
   - The request path, apart from the threshold coming from the per-model table.
   - The break points.
   - Hard rule 5: a proposal only adds a frozen block after the existing ones (a minor
     compaction, D6). It never edits one.
8. **The defaults are starting points,** to be tuned while dogfooding: 20,000 tokens kept, 10,000
   tokens and 10% saved, 10 sessions on the list, and the thresholds.

## Implementation notes (for the build)
- **Split `commands.create_now`** into a read-only part that builds and checks the operations,
  and the write. `create` keeps its single `BEGIN IMMEDIATE` transaction. The proposal uses the
  read-only part in an ordinary read, so the dashboard never holds the write lock (hard rule 1).
- **`plan/suggest.py`** holds `suggest(store, session_id, …) -> Suggestion | NoSuggestion`, shared
  by the dashboard, the CLI and the worker, as `create`, `apply` and `undo` already are.
  `NoSuggestion` says why there's none.
- **Accepting is one transaction** (`commands.create_suggested`):
  - it refuses if a version is pending;
  - it creates the version;
  - with "at the next turn", it asks for that version to be applied.

  So a version the user made meanwhile (an open page, or the worker racing an Apply) is never
  applied with it, without their Apply.
- **Only current usage counts.** The latest request's size, used for "past the threshold" and the
  saving's share, is trusted only if that request was sent with the applied version. Right after
  a version takes effect, the newest recorded usage is still from before it, because the worker's
  job starts before the reply's usage is recorded. Trusting it would suggest a second compaction
  at once.
- **On the dashboard, a failed suggestion is a line, not an error page.** The plan panel, with Undo,
  stays usable.
- **Tests:**
  - the chosen end: the token budget kept, readiness fallback, nothing when too little is left;
  - the saving gate, at both minimums;
  - no proposal while a version is pending, and the shrink check;
  - per-model thresholds;
  - both buttons, and accepting from a stale page;
  - auto-apply on and off;
  - the session list's limit, the threshold mark, and the CLI output.

## Consequences
- A chat gets a ready-made compaction without the user choosing a message. With the idle
  button, it costs no extra cache write.
- A dashboard load does a little more work: one dry run per session shown.
- Liber now suggests what to drop. The user still decides, unless they turned auto-apply on, and
  the preview says what it costs and drops. A poor budget would show up while dogfooding as
  proposals the owner never accepts, or regrets.
- The threshold marks urgency, and is what auto-apply acts on. With the per-model defaults, a 1M
  chat is marked at 200k tokens, not 700k.
- The request path's threshold compares the request's estimated message tokens (system and tools
  aren't estimated), while the dashboard and the worker use the API's exact count. Near the
  threshold the two can disagree by the size of the system prompt and tools.
