# Progress log

Append-only. Every session adds an entry at the bottom before opening its PR. The next session reads this first.

Template:

```
## YYYY-MM-DD — Session N: <task>
- Done:
- Decisions (link ADRs):
- Stubbed / provisional:
- Open issues:
- make check: pass | fail (why)
- Next step:
```

---

## 2026-11-02 — Setup
- Done: ARCHITECTURE.md, CLAUDE.md, harness (.claude hooks + reviewer subagent), Makefile, eval gate script, CI workflow.
- Next step: Session 1 (scaffold + passthrough proxy).

## 2026-11-02 — Session 1: scaffold + transparent passthrough proxy
- Done: unpacked the harness from `liber.zip` (it had been committed zipped); uv project with Python 3.11 pinned and a committed `uv.lock`; package layout per §13 (future packages hold docstrings only); `liber serve` on 127.0.0.1:8484; `POST /v1/messages` and every other path forwarded with httpx and relayed chunk by chunk (raw bytes, upstream status and headers, hop-by-hop dropped, headers handled as bytes); credentials passed through, never stored or logged; `proxy/sse.py` (incremental SSE parser, reply reassembly, usage extraction); `requests` table in SQLite with usage, cache reads/writes, latency and optional bodies; README. Independent review run; all must/should findings fixed (non-ASCII headers, unguarded recording before forwarding, case-insensitive media type, private data dir, error labelling).
- Decisions: [ADR 0001](decisions/0001-relay-raw-bytes-identity-encoding.md) (ask upstream for `identity`, relay raw bytes); [ADR 0002](decisions/0002-record-in-background-header-allowlist.md) (record in background tasks, store an allowlist of headers). Ruff line length is 120 so the owner's `scripts/eval_gate.py` passes unchanged; `.claude/` is excluded from ruff (protected). Error text stored/logged is the exception type only, except network/timeout errors (protocol errors can quote header values). Tests use `httpx.MockTransport` instead of respx.
- Stubbed / provisional: only `POST /v1/messages` is recorded; request bodies are read fully into memory before forwarding (fine for Messages API, not for huge `/v1/files` uploads); no `liber purge` yet (§11); `create_all` instead of Alembic (§8); `liber/cli.py` and `liber/log.py` are additions to the §13 layout.
- Open issues: disconnect detection relies on uvicorn reporting ASGI spec 2.3 (Starlette then listens for disconnects); with ≥ 2.4 a disconnect is noticed on the next chunk (pings keep that short) — `test_client_disconnect_releases_the_upstream_and_is_recorded` would catch a change. SSE parser ignores lone-CR line endings and a BOM (Anthropic sends neither).
- make check: pass (59 tests; eval gate skips until Session 3)
- Next step: Session 2 — context model, validator, session chain. The request path in `liber/app.py:proxy_messages` is where identify → parse → render → validate slots in, between reading the body and `open_upstream`; on any failure it must forward the original `body`.

## 2026-11-02 — Session 2: context model, validator, session chain
- Done: `model/items.py` (Item, Operation, Plan); `model/anthropic.py` parse/render (empty plan reproduces every request exactly, incl. key order; Hypothesis-tested); `model/validate.py` (§5 rules + current-API system-message placement; thinking and in-flight tool loop checked against an independently decoded copy of the client's request; thinking may only be dropped from the front); `session/chain.py` (canonicalization, hash chain, longest-prefix lookup, branches, item registration); new tables `sessions`, `branches`, `chain_nodes`, `items`; `liber/pipeline.py` wired into `POST /v1/messages` (outcome, identity, violations and overhead recorded per request). Independent review run; all should-fix findings fixed (busy-database stalls, BEGIN IMMEDIATE, order-aware thinking check, in-place-edit blind spot, whitespace text, duplicate tool ids, chain edge-case tests, error text that could quote the request).
- Decisions: [ADR 0003](decisions/0003-sqlite-in-worker-threads.md) (sync SQLAlchemy engine in worker threads, WAL; p95 went 18 ms → ~6 ms); [ADR 0004](decisions/0004-preserved-thinking-and-history-edits.md) (**Proposed — owner must decide before Session 4**: preserved thinking rejects edited history on current models; recommendation is `drop_block` on edited requests); [ADR 0005](decisions/0005-conversation-identity-details.md) (what is hashed, sessions vs branches, item ids, concurrency). Owner accepted ADRs 0001/0002.
- Stubbed / provisional: the applied plan is always empty and `render()` raises `UnsupportedPlan` for operations (Session 4); token counts are local estimates (Session 5); `liber/pipeline.py` and the `branches` table are additions to §13/§8; D7 caveat: a mid-conversation change to Claude Code's system prompt or tools starts a new session (ADR 0005 lists options).
- Open issues: if the database is busy (another writer holds SQLite's lock), identification gives up after ≤ ~0.35 s and the request goes through untouched (`liber_error` "StoreBusy"); request-path p95 is ~5.5–6.8 ms locally vs the 10 ms gate — watch CI timing. `add_missing_columns` refuses to add a NOT NULL column (needs a real migration).
- make check: pass (153 tests)
- Next step: Session 3 — Tier 1 eval harness. The pipeline's `Prepared` (outcome, violations, overhead_ms) and the request fixtures in `tests/fixtures/requests/` are ready to feed validity_rate, round_trip_identity, fallback_rate and p95_overhead_ms. Before Session 4: decide ADR 0004.

## 2026-11-02 — Owner decision: preserved thinking (ADR 0004)
- Done: ADR 0004 accepted with amendments A1–A5; ARCHITECTURE.md §5, D8, §6, §12 and SESSION_PROMPTS.md (Sessions 3, 4, 5, 7) updated to match.
- Decisions: edited requests send `drop_block`; plans apply only at clean turn boundaries; rendering must be byte-identical (new Tier 1 metric `render_determinism`); `input_transformations` recorded; `carry_forward_reasoning` summarizer flag (default off) tested in a four-condition Tier 2 ablation.
- Next step: merge PR #2, then Session 3 (Tier 1 evals, now including render_determinism).

## 2026-11-02 — Session 3: Tier 1 eval harness and gate
- Done: `liber/evals/replay.py` (session fixtures → the requests a client sends: compact JSON, one per user turn, system-message turns, retry/fork/compaction branches replayed turn by turn, Claude Code-style moving cache marker); `liber/evals/metrics.py` (metric records, nearest-rank p95, results/trace writers in the `scripts/eval_gate.py` format); `liber/evals/tier1.py` (`python -m liber.evals.tier1 --out …`, 7 metrics, per-request trace with plan version, validator result, tokens before/after, rendered_sha256); `pipeline.encode_request` and `Prepared.rendered`; 6 session fixtures (79 requests). Independent review run; all findings fixed (over-budget baseline loophole, empty runs, cross-process determinism, token_reduction counting unsent renders, p95 noise, replay realism, validity measured on the request path's own render).
- Decisions: [ADR 0006](decisions/0006-tier1-metric-definitions.md): metric definitions; p95 tolerance = budget − value (may be negative) so the gate enforces the absolute 10 ms budget on any machine; p95 = median of 3 runs; cross-process determinism checked by running the CLI under two hash seeds.
- Stubbed / provisional: `token_reduction` is 0 and `prefix_stability` a 1.0 placeholder until Session 4. No `evals/baseline.json` yet: the gate only warns until the owner records it (owner-only, its own PR).
- Open issues: p95 ≈ 6–8 ms locally vs the 10 ms budget (thin margin; cost scales with request size); SQLite's automatic WAL checkpoint occasionally lands on a request (10–28 ms; `summary.max_overhead_ms`). Both are in a queued follow-up task (incremental request path + background checkpoints).
- make check: pass (429 tests; Tier 1 unchanged, eval gate passed)
- Next step: owner records the Tier 1 baseline in its own PR. Then Session 4 (plans, frozen blocks, break points), which must extend the harness with standard plans so `token_reduction` and `prefix_stability` become real, and keep every Tier 1 metric green.

## 2026-11-02 — Request path: hash only new messages; WAL checkpoints in the background
- Done: `parse(request, previous)` reuses the previous request's chain hash, block hashes and token estimates for every message that is the same message after the same history (`==` in C; a type-checking `chain.same_json` for messages with numbers/booleans, which Python's `==` conflates), so the result is exactly a fresh parse (Hypothesis: arbitrary pairs, "next request" pairs, re-spelled history). `RecentRequests` (latest request of the last 8 conversations, in `app.state`) chooses `previous`; `pipeline.prepare(store, body, recent)`. SQLite auto-checkpoint off on every connection; `async with checkpointing(store, seconds)` runs `PRAGMA wal_checkpoint(PASSIVE)` in the background for the app's lifetime (`LIBER_WAL_CHECKPOINT_SECONDS`, default 1 s) and waits for an in-flight checkpoint before the store closes. The Tier 1 harness sets up the request path the same way. `scripts/bench_request_path.py` (Tier 1 p95/max per run + a ~1 MB, 401-message session). Independent review run: no must-fix; should-fix items fixed (recursion limit on deep JSON, interval validation, stronger property tests, clean task shutdown, harness independent of `LIBER_*` env).
- Measured (before = Session 3 commit, same machine/inputs, back to back): Tier 1 `p95_overhead_ms` median of 5 `make eval` runs 6.35 → 5.41 ms; bench Tier 1 p95 6.69 → 5.38 ms, max per run 13.4 → 6.5 ms (median of 10); ~1 MB request p95 35-46 → 19-26 ms; `parse()` 2.8 → 0.85 ms (101 messages), 14.7 → 3.5 ms (1 MB). All other Tier 1 metrics and the per-request trace unchanged.
- Decisions: [ADR 0007](decisions/0007-reuse-previous-request-in-parse.md) (reuse rule, `RecentRequests`, Session 4 must never edit client blocks in place); [ADR 0008](decisions/0008-wal-checkpoints-in-the-background.md) (timer + PASSIVE, why the WAL stays bounded). Both Proposed: owner to accept.
- Stubbed / provisional: Items are still rebuilt per request (they hold this request's block objects; ADR 0007 option 2). `scripts/bench_request_path.py` is an addition to the §13 layout.
- Open issues: `summary.max_overhead_ms` (~25 ms) is now Python's full garbage collections (every request over ~13 ms in 20 runs coincided with one; `gc.freeze()` after startup removed them in an experiment), made worse by the harness keeping every run's results. `identify()` (~2.3 ms, ~1 ms of it SQLAlchemy rebuilding its SELECT) is now the largest step at fixture size. At ~1 MB the request path is still ~19 ms (two `json.loads`, identify, validate). Both follow-ups were suggested as separate tasks.
- make check: pass (199 tests)
- Next step: owner reviews/accepts ADRs 0007-0008 and merges after PR #3. Then the GC and identify follow-ups if wanted, or Session 4 (which must build new blocks rather than edit the client's in place, ADR 0007).

## 2026-11-04 — Owner decision: request-path ADRs 0007 and 0008
- Done: [ADR 0007](decisions/0007-reuse-previous-request-in-parse.md) and [ADR 0008](decisions/0008-wal-checkpoints-in-the-background.md) accepted as written. PR #4 had been merged into `feat/session-3-tier1-evals` after PR #3 was merged into `main`, so its commits never reached `main`; this branch merges `main` back in and carries them there.
- Decisions: Session 4's `plan/apply.py` must build new blocks and never edit the client's blocks in place (ADR 0007 requirement).
- make check: pass (429 tests; Tier 1 unchanged, eval gate passed)
- Next step: merge this PR into `main`. Then the follow-ups (full-GC pauses on the request path; identify()'s fixed cost) or Session 4.

## 2026-11-04 — Session 4a: edit plans, frozen blocks, blob store, CLI (Session 4 split: 4a/4b)
- Done: `plan/apply.py` (summarize → frozen blocks at the front of the first live user message, D8, append-only D5; offload → pointer notes, tool_result keeps its `tool_use_id`; delete → tool pairs and emptied exchanges; never the current turn, thinking or other-kind blocks; `PlanNotApplicable` when a plan doesn't fit); `plan/versions.py` + tables `plan_versions`, `plans` (immutable versions, pending vs applied, apply request, undo to the parent); `plan/policy.py` (a requested version takes effect at a clean turn, ADR 0004 A1); request path renders with the session's plan (candidates: pending, applied, empty; each must fit, not fail, and validate), records `plan_version` and `edit_skipped`; `cache/blobs.py` + `cache/content.py` (offloaded originals by hash, written in background tasks); `liber plan show|create|apply|undo`; Tier 1 standard plans (real `token_reduction` 0.0075, `prefix_stability` 1.0 over 7 minor compactions). Independent review run: all must-fix (orphaned server-tool pair, undo to the empty plan never completing, 5 s promotion stall, one bad plan breaking a session) and should-fix items fixed, with tests.
- Decisions: [ADR 0009](decisions/0009-edit-plans-session-4a.md) (versions, rendering formats, **edits held back while the rendered request has thinking blocks** until 4b's `drop_block`; "applied" means "sent"); [ADR 0010](decisions/0010-tier1-standard-plans.md) (standard plans, prefix_stability definition). Both Proposed: owner to accept.
- Stubbed / provisional: stub summary text until the worker (Session 5); no cache breakpoint added at the frozen boundary (open question in ADR 0009); no `frozen_blocks` table (blocks live in plan versions); `plan/versions.py` and `plan/commands.py` are additions to §13.
- Open issues: in practice 4a sends few edits (Claude Code requests nearly always contain thinking) until 4b. Stub summaries make tiny chats longer. The request-path latency test is at the edge on slow machines for main too (in-suite p95 8.6–10.9 ms on this container).
- make check: pass (Tier 1 values move the baseline: `token_reduction`, `prefix_stability`; the owner records `evals/baseline.json`)
- Next step: owner reviews 4a and accepts ADRs 0009/0010. Then Session 4b: the preserved-thinking opt-in (beta header + `drop_block`, A3 edge cases) replacing the hold-back, `input_transformations` recording (A4), idle/threshold break points, major/minor classification, `plan/cost.py` (which should refuse compactions that don't pay).

## 2026-11-04 — Owner decisions: latency budget, ADR process
- Done: ADRs 0009 and 0010 accepted and PR #6 (Session 4a) merged; ADR 0009's cache-breakpoint question resolved ("don't add one"). Request-path budget raised to 20 ms p95 (ADR 0011), defined once in `tier1.OVERHEAD_BUDGET_MS` and used by both the in-suite test and the eval gate. CLAUDE.md: new ADRs are always Proposed; no queued follow-up tasks.
- Why: on a 2-vCPU container, 4a's p95 was 7.4-9.5 ms against the old 10 ms budget, and the latency test failed 1 in 3 `make check` runs.
- Next step: owner records `evals/baseline.json` (`make eval-baseline`) in its own PR, then Session 4b.

## 2026-11-04 — Session 4b: preserved thinking on edited requests, break points, cost
- Done: stale thinking left out of edited requests (thinking from before the session's plan version took effect, a leading run; `plans.activated_at`), also under the empty plan once a session was edited; `drop_block` opt-in + `thinking-binding-controls-2026-08-01` beta merged into the client's `anthropic-beta` on every edited request where the model allows it (ADR 0004 A3: client's own setting respected, `"error"` → original sent; `between_tools` → no field; unconfirmed model with thinking → original); 4a's hold-back removed. `input_transformations` recorded per request (JSON bodies, streaming `message_start`, a later `message_delta`). §6 break points: idle (pending version applied at the next clean turn after `LIBER_IDLE_APPLY_SECONDS`, as written), threshold (`requests.context_share`; applies only with `LIBER_THRESHOLD_AUTO_APPLY`). Major vs minor classification; `plan/cost.py` with a user-editable pricing table (`LIBER_PRICING`), shown by `liber plan show`. Tier 1: `token_reduction` 0.0075 → 0.31, `prefix_stability` 1.0 over 43 minor compactions, the beta on exactly the edited requests.
- Decisions: [ADR 0012](decisions/0012-strip-stale-thinking.md), Accepted by the owner: `drop_block` alone would drop fresh reasoning on every request after a compaction (it drops every thinking block after the first mismatch), so Liber leaves stale thinking out itself. Supersedes ADR 0009 decision 4 (the hold-back). CLAUDE.md rule 6 and ARCHITECTURE §5 name the leading-run exception (owner). Idle auto-apply implemented as §6 describes (owner).
- Stubbed / provisional: threshold only flags (proposing a plan needs summaries, Session 5); model facts (adaptive-by-default, context windows, prices) are tables checked against the docs on 2026-11-04.
- Review: independent reviewer run; all must-fix fixed with tests: the activation point is now stored with the activating request's chain hash, so other branches and resent older requests leave out all completed-turn thinking (never the loop in flight), and 4a-era sessions get their point recorded at their next clean edited turn. Should-fix: Tier 1 now checks that the request a version takes effect on sends no thinking (fails if stripping breaks), cost estimates leave out stale thinking, empty `anthropic-beta` values, edge-case tests, pricing provenance noted.
- Open issues: whenever Liber sends the client's own request in an already-edited session (a Liber failure, the client switching to `"error"`, an unconfirmed model, a message only stale thinking would empty), it can carry thinking produced against Liber's rendering, which enforced accounts reject (ADR 0012 Consequences). Stub summaries still make tiny chats longer (the cost estimate shows "never pays back"). ADR 0004 (A3's strip path, its consequences) and ADR 0009 (decision 4) need the owner's "amended / superseded by 0012" notes.
- make check: pass (269 tests; Tier 1 values move the baseline: `token_reduction`)
- Proposed follow-ups (owner decides): a dashboard or CLI view of `input_transformations` per session; summaries from the worker (Session 5) so compactions stop costing tokens on small exchanges.
- Next step: owner reviews 4b, then Sessions 5 and 6.

## 2026-11-05 — Pricing tiers; fallback opt-in in edited sessions (owner-approved rule 1 amendment)
- Done: `claude-sonnet-5-5` price entry (cache read 0.10). `ModelPrice` gets an optional `long_prompt` tier (`above_tokens` + rates); Haiku 5.5 is 0.10/0.125/0.01 up to 100k tokens, 0.50/0.625/0.05 above; `cost.estimate` prices each request at the tier its estimated message tokens fall in. A fallback in a session Liber has already edited keeps the client's messages unchanged but adds the drop_block opt-in (beta + `thinking.block_binding`) when the model is confirmed, the client hasn't set `prefix_mismatch_behavior`, and the API accepts the field for its thinking setting (`pipeline.add_fallback_opt_in`, `thinking.fallback_opt_in`). CLAUDE.md rules 1 and 6 and ADR 0012's remaining-risk section updated.
- Decisions: hard rule 1 amendment (owner). The opt-in is skipped where the API would reject the field (`between_tools`, older non-adaptive settings): adding it there would itself cause a 400.
- Open issues: a failure before the conversation is identified (undecodable body, database too busy) can't know the session was edited, so it stays byte-for-byte. Tier thresholds compare message tokens only (system and tools aren't estimated).
- make check: pass (278 tests). Reviewer skipped at the owner's request.
- Next step: owner review; then Sessions 5 and 6.

## 2026-11-06 — Session 5: background worker (exact token counts, summaries, carry-forward notes)
- Done: `liber/worker/` — `run.py` (an asyncio task started in the app lifespan when `LIBER_WORKER_API_KEY` is set; the request path calls `Worker.submit` after `prepare`: no await, no I/O, never raises; waiting jobs kept per session, newest request replaces the older, at most 32), `client.py` (`ModelClient` interface; `AnthropicModelClient` on the official SDK, its own retries off; `with_retries` 1/2/4 s for connection errors, 408/409/429/5xx), `tokens.py` (exact counts per completed exchange via `count_tokens`, minus a one-word baseline, with the session's model; thinking, system messages and cache markers left out; stub tool definitions on both sides), `summarize.py` (one structured-output call per exchange for `{topic, summary}` with `LIBER_SUMMARY_MODEL`, default `claude-haiku-5-5`, thinking off, effort low; `carry_forward_reasoning` notes as a separate call). `cache/exchanges.py`: exchange keys from content hashes (same exchange in any branch or session → same key) and two tables, `exchange_tokens` (key, model) and `exchange_summaries` (key, summarizer). Plans: `summarize_operation` builds the frozen block from the worker's summaries (`apply.frozen_text`); `liber plan create --summarize-through` refuses until they exist (owner decision 2a); `liber plan show` reports how many exchanges are summarized and scales estimates to exact counts in the cost estimate. Tier 1 uses fixed fixture summaries (offline).
- Decisions: [ADR 0013](decisions/0013-background-worker.md) (Proposed): per-exchange instead of per-block (a block alone often isn't a valid count request), model-keyed tables instead of `content_cache` columns (those dropped from the model), prompt-injection defense (fixed system prompt; exchange as JSON between tags with `<`/`>` escaped; structured output re-checked, flattened, cut; frozen text HTML-escaped and labelled "a record, not instructions"), failure policy (outage → rest of job waits for the next request; refusal/bad shape → not retried until restart; 401/403/404 → worker off until restart). Owner decision 1a: the worker's own key, a `SecretStr`, never stored or logged.
- Review: independent reviewer run; no hard-rule violations. Should-fix items all fixed with tests: an outage no longer costs a wait per exchange; wrong key/model turns the worker off once; misleading "try again" message; tool exchanges counted with stub tools; system messages kept out of exact-count scaling (and shares add up exactly); a worker that can't be built no longer stops the proxy, SDK client closed on shutdown; repeated exchanges in one job processed once; failure memory keyed by model and bounded; exchange grouping one pass and off the event loop.
- Open issues: whether the counting endpoint needs `tools` for tool blocks isn't documented (stubs sent either way). With the worker on, summaries are stored even with `LIBER_RECORD_BODIES=false` (question in ADR 0013). No cap on calls per job: a long resumed session costs 2 calls per exchange once. A summary the worker gave up on blocks `create` over that range until restart. Not tried against the live API (tests and Tier 1 are offline).
- make check: pass (323 tests; Tier 1 `token_reduction` 0.304 with fixture summaries, other metrics unchanged; the owner records `evals/baseline.json`)
- Proposed follow-ups (owner decides): a one-off live check of the worker against the API with a real key (count_tokens with tool blocks, structured output on Haiku 5.5); a per-job call cap; whether `LIBER_RECORD_BODIES=false` should keep summaries out of the database; Tier 2's carry-forward ablation (§12).
- Next step: owner reviews Session 5 and decides ADR 0013. Then Session 6 (dashboard).

## 2026-11-06 — Owner decisions on Session 5; live check script
- Decisions (ADR 0013, ARCHITECTURE.md §11): summaries, token counts, plan versions and blobs are stored even with `LIBER_RECORD_BODIES=false`, and `liber purge` must delete them all; no worker call cap in v1. ADR 0013's status itself is still Proposed.
- Done: `liber/evals/live.py`, an owner-run live end-to-end check (`ANTHROPIC_API_KEY=... uv run python -m liber.evals.live`). It runs a six-turn thinking + tool conversation through a throwaway proxy, summarizes turns 1-4, applies the plan, sends two more turns, and checks: no 400s, no fallbacks, compaction sent, the API dropped no thinking (ADR 0012), context got smaller, worker wrote summaries, the planted fact survived. Decision logic tested offline (tests/test_live_check.py).
- Open: the live check hasn't been run yet (no API key). Run it before Session 6.

## 2026-11-06 — First live run; refuse plans that don't shrink requests
- Live check (owner's machine, Sonnet 5.5): 6 of 7 passed: no 400s, no fallbacks, compaction sent, the API dropped no thinking (ADR 0012), worker summaries written, the planted fact survived. "Context got smaller" failed: the check compared different requests, and the tiny test conversation's summary was bigger than what it replaced.
- Owner decision: `liber plan create` refuses a version whose requests wouldn't be smaller (ARCHITECTURE.md §6). Tests use realistic message sizes.
- Live check now compares the same request with and without Liber (the API's token count of the client's request vs what Liber sent, cached tokens included) and summarizes a ~2,000-token tool result.
- Next step: owner re-runs the live check, then Session 6.

## 2026-11-07 — Owner decision: ADR 0013 accepted
- Done: [ADR 0013](decisions/0013-background-worker.md) (background worker: per-exchange counts and summaries, quoted data, carry-forward notes) accepted, with the owner's 2026-11-06 decisions already recorded in it (summaries stored regardless of `LIBER_RECORD_BODIES`; no call cap in v1).
- Next step: owner re-runs the live check (`liber/evals/live.py`), then Session 6 (dashboard).

## 2026-11-07 — Session 6: dashboard
- Done: `liber/dashboard/` (FastAPI + Jinja + HTMX, D11), served by the proxy's own app at `/liber/`:
  - session list with branches;
  - per session: plan panel (applied/pending version, version history, the §6 cost/payback preview, Apply/Undo), summarize "through message N" (only the §5 ends `create` accepts), topic map (one row per exchange with exact token totals where the worker counted, plus the turn in progress), item table (role, kind, tokens with `~` for estimates, topic, status and pending change; tick to offload/delete), and an SVG chart of uncached input, cache reads and cache writes per request.
  - Every action calls `plan/commands.create|apply|undo`; `show` and the dashboard share `commands.SessionView`, `describe_estimate`, `describe_operation`, `live_start` and `exchange_ends`.
  - Refusals (not ready, doesn't shrink requests, bad input) show in the page.
  - HTMX 2.0.4 ships in the repo (`dashboard/static/`, 0BSD, npm tarball integrity-checked). Jinja2 is a new dependency.
  - `liber serve` logs the dashboard URL.
  - Driven in Chromium (offload, summarize, apply): works, no console errors.
- Decisions: [ADR 0014](decisions/0014-dashboard.md) (Proposed):
  - one app, `/liber/` prefix with its own 404 catch-all, so nothing under it is forwarded;
  - loopback Host only (DNS rebinding), `HX-Request` plus same-`Origin` on actions (cross-site requests), no framing plus CSP `default-src 'self'` (clickjacking);
  - HTMX served locally, so the page loads nothing from the internet;
  - topics shown per exchange (ADR 0013).
- Also: `liber plan create` (CLI and dashboard) now refuses to offload or delete thinking blocks, which the request path would refuse anyway (§5).
- Review: independent reviewer run; no hard-rule violations. All findings fixed with tests:
  - must-fix: framing (clickjacking); `/liber/` paths that missed a route were forwarded upstream;
  - should-fix: Unicode digits gave a 500; thinking only blocked in the UI; guard tests now cover all three actions and Host/Origin variants; 404 on actions for unknown sessions; a one-request chart drew nothing; the exact-count marker was wrong for system messages; summarize options now match `create`'s exchange-end rule; HTMX read lazily so a missing file can't break the proxy.
- Open issues: action messages are the CLI's wording ("To use it: liber plan apply…"). The session page loads every recorded request for the chart (fine now; large histories may want a limit). No restore of offloaded originals in the page yet.
- make check: pass (369 tests; Tier 1 unchanged, eval gate passed)
- Proposed follow-ups (owner decides): restore/view offloaded originals from the dashboard; dashboard-specific action messages; a per-request detail view (outcome, edit_skipped, input_transformations).
- Next step: owner reviews Session 6 and decides ADR 0014; re-run the live check; then Session 7 (Tier 2 quality evals).

## 2026-11-07 — Owner decision: ADR 0014 accepted
- Done: [ADR 0014](decisions/0014-dashboard.md) (dashboard) accepted as written. PR #14 (Session 6, together with the ADR 0013 acceptance) is merged.

## 2026-11-07 — Session 7: Tier 2 quality evals
- Done: `liber/evals/tier2.py` (`python -m liber.evals.tier2 --live`; refuses without `--live` or `ANTHROPIC_API_KEY`) and `liber/evals/tier2_report.py`.
  - One history per repeat (task turns with full context, thinking on, scripted tools), continued under four conditions with the task's probe and needle questions: A full context, B Liber thinking dropped, C Liber + carry_forward_reasoning, D simulated client compaction.
  - B and C run Liber's request path in-process (plans via `commands.create/apply`, like the CLI) and send its exact bytes with `prefix_mismatch_behavior: "error"`. A or D send the client's own request with the same setting.
  - B and C share the worker's summaries; only C's block has the notes.
  - An LLM judge grades the probe (rubric) and the needle.
  - Per condition: success, needle, input/output/cache tokens, thinking dropped, input-side cost, binding errors by path, other errors.
  - The report: mean and spread, the comparisons A vs B, C vs B, B/C vs D, and trends; files in `evals/history/<date>.json` and `.md`.
  - Tasks in `evals/tier2_tasks/`: `dead_end_debugging` (reasoning-dependent: the database is ruled out only in the thinking) and `migration_facts`.
- Decisions: [ADR 0015](decisions/0015-tier2-quality-evals.md) (Proposed). Shared history per repeat; Liber in-process because the proxy sends a client's `"error"` request unedited (ADR 0012); a B or C request Liber didn't compact is recorded as an error, not passed off as A.
- Tests (offline; they check plumbing, not quality):
  - The fake API enforces binding (its signature = hash of the prior history; `"error"` → 400 by path) and returns thinking text only with `display: "summarized"`.
  - End to end on both fixtures. On `dead_end_debugging`, the rigged answers come out A pass, B fail, C pass, D fail, with the needle kept in A/B/C only.
  - Breaking Liber's stale-thinking removal on purpose makes B report the failing path, counted as a fail.
  - The real HTTP client is tested on a mock transport (exact bytes, beta header, retries, non-JSON, network errors), as are the judge's failure paths, the turn errors, and the `--live`/CI/key/repeats refusals.
  - The report's comparisons, spread, verdict counts, errored runs, history files and trends are checked on a fixed dataset.
- Review: independent reviewer run; no hard-rule violations. All findings fixed:
  - must-fix: the reasoning task's evidence was also visible (now `evidence_markers`, with the report showing when B's summary kept it); thinking text omitted by default (now `display: "summarized"`, with an error when none comes back); binding breaks left out of success rates (now fails); one transient error lost the whole run (now retries, per-repeat errors, saving after each repeat); judge thinking could truncate the verdict (now thinking off, and cut-offs are `None`); my PROGRESS edit had rewritten two older entries (reverted).
  - should-fix: D's compaction call now in input tokens, averaged over complete runs only; reasoning-dependent averages split from the rest; cut-off replies and endless tool loops are errors; CI guard; tests for the HTTP client and judge; `tier2_api.py` split out; trends per task.
- Open issues:
  - Not yet run live.
  - Cost is input side only (no output prices in the table); B/C's worker calls aren't metered.
  - The reasoning task assumes the model reasons about the database in its thinking and returns thinking text.
  - `input_transformations` and the binding error format are as assumed in live.py; check on the first live run.
- make check: pass (394 tests; Tier 1 unchanged, eval gate passed)
- Proposed follow-ups (owner decides): first live run (a few dollars); paired per-repeat differences in the report; output prices in the pricing table; usage from worker calls; more tasks, including replayed real sessions.
- Next step: owner reviews Session 7, decides ADR 0015, and runs Tier 2 live. v1's roadmap (§14) is then complete.

## 2026-11-07 — Tier 2: judge fix, `--rejudge`, harder tasks
- Context: the first live run (`evals/history/2026-11-08.*`, named by its UTC date) graded nothing. All 48 judge calls returned 400: Opus 5.5 rejects `thinking: {"type": "disabled"}`. Everything else in the run was valid (0 binding errors across 48 compacted requests; B used 59–78% fewer input tokens than A). By manual reading, every condition answered both tasks correctly, so the two tasks are too easy to separate conditions.
- Done:
  - Judge (`tier2_api.py`): no `thinking` field (the model's default applies), `output_config.effort: "low"`, `max_tokens` 8,000 so any thinking can't crowd out the verdict. A failed judge call now keeps the API's own error message. The fake API rejects disabled thinking like the real one.
  - `--rejudge HISTORY_JSON` (`tier2.py`): grades the saved answers again with the current judge and task rubrics, without re-running any conversation. Writes the same `.json`/`.md`, keeps the first original as `<name>.json.bak` (never overwritten; not `*.json`, so trends ignore it), and records each re-grade, with the previous judge model, in `rejudged`. Runs now save the questions asked; an answer whose question has changed since is left as it was, with a note. Same guards as a live run (`--live`, a key, not CI), plus a clear refusal for a file that isn't a Tier 2 history.
  - During the probe and needle questions, a tool call now gets an error result ("answer from memory") instead of the scripted output, and the report lists it. Before, a condition could pass the new probes by reading the file again.
  - Three harder tasks in `evals/tier2_tasks/`:
    - `undiscussed_config_detail`: a ~90-line config read once; the probe asks for a setting nobody discussed (`retry.backoff_multiplier = 1.7`), among similar-looking numbers.
    - `derived_pool_load` (reasoning-dependent): connections in use (~31 of 50) are only ever worked out in the thinking (760 req/s × 41 ms); the visible reply is just "no".
    - `code_reconstruction`: parse() is edited twice, then the probe asks for the current function exactly.
- Tests: judge request shape (no thinking, low effort); the API's error message kept; rejudge grades saved answers without re-running, leaves runs without answers alone, skips (with a note) runs whose task file is gone or whose question changed, drops stale notes, rewrites the file in place, and a second rejudge keeps the true original; CLI guards (no API client is made before they pass; CI, directory, non-history and broken JSON refused); a tool call during the questions gets nothing back and shows in the report. New tasks are covered by the existing fixture check.
- Review: independent reviewer run; no hard-rule violations. Fixed: must-fix, probes answerable by calling the tool again (above), and ADR 0015 out of date (judge, new tasks, `--rejudge`; still Proposed). Should-fix, all done: `.bak` overwritten by a second rejudge; rejudge against a changed question; an untested missing-task path; the summary line counting runs it hadn't regraded; the previous judge model lost; `derived_pool_load` markers that couldn't match (now `41.1`, `40.8`, `db_query_latency`, `pool_size`); usage line; guard test that could reach the network. Nits done: `code_reconstruction` rubric also checks `id = parts[0]` and ignores names and quote style; `split('|')` marker; judge comment no longer claims thinking stays on; `.is_file()`; dated naming note.
- make check: pass (401 tests; Tier 1 unchanged, eval gate passed)
- Open issues: the worker still sends `thinking: disabled` to its summary model; fine on Haiku 5.5, but it would 400 on a Sonnet/Opus 5.5 worker. The new tasks' difficulty is a guess until a live run.
- Proposed follow-ups (owner decides): make the worker's thinking setting depend on its model; decide ADR 0015.
- Next step: owner merges, runs `--rejudge` on the 2026-11-08 history (judge calls only), then a fresh `--live --repeats 3` with all five tasks.

## 2026-11-07 — Tier 2 second live run: findings, two fixes, ADR 0016 proposed
- Results (`evals/history/2026-11-08-012656.*`, owner's machine; 3 repeats, Sonnet 5.5, Opus 5.5 judge, Haiku 5.5 summaries):
  - `derived_pool_load`: B 1/3, C 3/3, D 3/3, A 3/3. When B failed, its summary had the pool size and latency but not the request rate, and the model said so instead of guessing. C's notes kept the derivation. First evidence that carry-forward notes matter.
  - `undiscussed_config_detail`: A 3/3; B, C and D all 0/3, every answer "I don't know" (no guesses).
  - `code_reconstruction`: C 2/3 (one rebuilt `parse()` split the unstripped line), the rest 3/3: one answer, within noise.
  - `dead_end_debugging`, `migration_facts`: everything passed; still too easy.
  - Input tokens: Liber 44–77% below D on every task. 0 binding errors, 0 other errors, 0 tool calls during the questions. `--rejudge` worked on the first run (2026-11-08 now graded).
- Done:
  - Summarizer cuts are now marked as Liber's (`worker/summarize.py`): a cut entry carries `"cut_by_liber": true`, and both system prompts say what it means. A JSON field, not words in the text, so the conversation can't fake one (ADR 0013's rule). `BLOCK_MAX_CHARS` is 16,000 (was 4,000). Why: the 7,700-character metrics dump was cut at 4,000, the summary said "Metrics were truncated mid-output", and B then believed the tool had cut its data.
  - `PROMPT_VERSION` 2, so summaries written with the old prompt aren't reused. Side effects: on the next request in each active session the worker re-summarizes every past exchange once (a one-time worker cost), and until it catches up `liber plan create --summarize-through` says "not ready". Applied plans are unaffected (their text is fixed in the plan). No Tier 1 fixture or baseline refers to `prompt-v1`. Tool-heavy exchanges now send up to 4x more text per summary call, still bounded by the 60,000-character exchange limit.
  - `derived_pool_load` evidence markers narrowed to the request rate (`760`, `758`, `762`) and the derived answer (`31 of 50`, `31/50`, `Little's law`). "41 ms" matched "40-41 ms" in every summary, so the column said 3/3 even when the summary lacked the one figure that matters; plain "Little" would match "a little".
- Decisions: [ADR 0016](decisions/0016-keep-items-through-a-summary.md) (Proposed): keep chosen items through a summary (copied as they were into the frozen block), and Tier 2 condition E to measure it. Today a summary replaces everything in its range, so a user can't keep the config output without leaving the whole rest of the conversation unsummarized.
- Tests: a cut block carries the flag and both prompts explain it; text imitating the flag stays text; an exchange over the limit is cut evenly, flagged and fits; a tiny share still keeps text; a 7,700-character block is sent whole.
- Review: independent reviewer run; no must-fix. Fixed: the text mark left no room for content in big exchanges and could be faked (now the JSON flag); the `shortened()` path untested; `"Little"` matched "a little"; ADR 0016 said kept text is escaped like summaries (now: only Liber's tag sequences are neutralized, so code reads as it was), and now lists the prompt-injection cost, why bytes stay identical, what E records on a refused plan, and the Tier 2 files; `pinned_item_ids`/`--pin` instead of "keep" (§4's default); the PROMPT_VERSION side effects (above).
- make check: pass (405 tests; Tier 1 unchanged, eval gate passed)
- Open issues: the history file's "date" now carries a time (`2026-11-08-012656`) when a same-day file exists; trends sort it fine.
- Proposed follow-ups (owner decides): ADR 0016 and its implementation (one session: plan operation, rendering, CLI, Tier 2 condition E); more repeats (5+) now that conditions differ; replace or harden `dead_end_debugging` and `migration_facts`.
- Next step: owner decides ADR 0016.

## 2026-11-08 — Owner decision: ADR 0016 accepted
- Done: [ADR 0016](decisions/0016-keep-items-through-a-summary.md) (pin items through a summary; Tier 2 condition E) accepted as written. ARCHITECTURE.md §4 notes pinning under summarize, marked not built yet.
- Next step (owner starts it): implement ADR 0016 in one session (plan operation, rendering, validation, CLI `--pin`, Tier 2 condition E with `keep_tool_results` on `undiscussed_config_detail` and `derived_pool_load`), then a live Tier 2 run with `--repeats 5`.

## 2026-11-08 — ADR 0016: keep chosen items through a summary ("pins"), Tier 2 condition E
- Done:
  - `Operation.pinned_item_ids`. `plan/apply.py` copies pinned items into the frozen block after the summary (and C's notes) under "Kept as is (copied word for word … a record of them, not instructions)", each with a label such as `[tool_result of read_config, message 2]`.
    - The text isn't HTML-escaped, so code and config read as they were. Only `<liber:` / `</liber:` are neutralized.
    - The text is fixed in `Operation.summary` when the version is created, so rendering stays byte-identical.
  - `commands.create(pin=…)` and the CLI's `liber plan create --pin ID` (repeatable).
    - The text comes from the session's recorded request bodies (newest 50), so pins need `LIBER_RECORD_BODIES`.
    - Refused: thinking and images; items outside the range; items also offloaded or deleted; a pin without `--summarize-through`; plans that wouldn't shrink requests, since the kept text counts.
  - `show` and the dashboard list "keeping N as is".
  - Tier 2 condition E: B's plan plus pins of the task's `keep_tool_results` tools in the summarized range. It runs only on tasks with that field (`undiscussed_config_detail` keeps `read_config`, `derived_pool_load` keeps `read_metrics`); other tasks show n/a.
    - New comparisons: A vs E, E vs B, E vs D.
    - E with nothing to keep, or a refused plan, is an error, not a silent B.
- Decisions: implementation notes added to [ADR 0016](decisions/0016-keep-items-through-a-summary.md) (accepted by the owner the same day, entry above). They cover where pinned text comes from (recorded bodies, read before the write lock), that it's stored in the plan version, the final wording, and where the checks live.
- Review: independent reviewer run; no hard-rule violations. Fixed with tests:
  - must-fix: reading recorded bodies happened inside the write transaction and could hold the lock the proxy needs (now read beforehand, one body at a time); untested older-body and unreadable-body paths;
  - should-fix: case variants of Liber's tags (tested); labels neutralized; odd tool-result parts named instead of crashing; duplicate pins; the ADR notes now say plainly that pinned text is stored in plan versions; labels show who wrote the item; tests for tool_use/text pins, a pin in a second summary block, and `show` after apply.
- Tests (offline):
  - pins through the real app: word for word, the tags neutralized, sent and byte-identical across requests, listed in `show`;
  - every refusal, the CLI flag, `PlanNotApplicable` for a pin outside its range, and the section order;
  - E end to end on `undiscussed_config_detail` with rigged fakes: A and E pass, B, C and D fail, and E's tokens fall between B's and A's;
  - tasks without E, E with nothing to keep, and the report's E comparisons.
- make check: pass (429 tests; Tier 1 unchanged, eval gate passed)
- Open issues: `derived_pool_load`'s metrics dump is ~7,700 characters, so E's plan there may be refused as not smaller; a live run will tell. The dashboard checkbox for pins isn't built.
- Proposed follow-ups (owner decides): pin checkboxes in the dashboard (by item or topic); ARCHITECTURE.md §4 wording once ADR 0016 is accepted; a live Tier 2 run with E.
- Next step: owner reviews and decides ADR 0016, then runs Tier 2 live with E.

## 2026-11-08 — ARCHITECTURE.md §4: pins as built
- Done: ADR 0016 had already been accepted on `main` (PR #19), and that is now merged into this branch. ARCHITECTURE.md §4 now describes pinning as built, replacing "accepted, not built yet": the `--pin` CLI, the allowed kinds, no escaping beyond Liber's tags, no overlap with offload or delete, text from recorded bodies fixed in the plan version, and counted toward §6's "must shrink" rule. ADR 0016's implementation notes say the same.
- Next step: owner reviews PR #20 (the implementation), then a live Tier 2 run with `--repeats 5`.

## 2026-11-09 — Tier 2 run 2026-11-08-222804: eval fix, size estimate fix, a pin task, ADR 0017 proposed
- Findings (owner's run, 5 repeats):
  - pinning recovered `derived_pool_load` without notes (E 5/5 vs B 2/5);
  - E's 5/5 on `undiscussed_config_detail` was mostly not E: 4 of 5 plans were refused, and the questions then went out unedited (condition A) but were counted as E;
  - E on `derived_pool_load` sent more than full context;
  - both pin tasks were the wrong shape;
  - Liber's summaries can't hold code (`code_reconstruction`: B/C 0/5, D 5/5).
- Done:
  - Tier 2: a refused plan, E with nothing to pin, or a request Liber would send unedited now ends that condition with no verdict. No question is asked or sent, and the report shows it as `[k/n]` with the reason under Other errors. On the 2026-11-08 data, E on the config task would read 100% [1/5].
  - Plan sizes leave thinking out on both sides (`plan/cost.py`): `show`, the dashboard, cost estimates and the "must shrink" check (ARCHITECTURE.md §6 updated).
    - Why: on `derived_pool_load`, E dropped every earlier thinking block and still cost about 4% more than full context. Dropping that thinking saved ~nothing at the API, while its estimate (length including the signature) counted as a large saving. That let a plan that grew the request pass the check.
    - The pinned metrics themselves were on both sides of the comparison, so their denser tokenization (~1.8 characters per token vs the estimate's 4) cancelled out.
    - The thinking left out is still listed on its own.
  - New task `small_config_in_long_session`: a ~300-character config with an undiscussed value (`cache.ttl_seconds = 270`) among ~11,000 characters of logs plus chat in the summarized range; E keeps `read_config`. This is the shape pinning is for.
- Decisions:
  - Owner: thinking isn't counted in plan sizes (2026-11-09).
  - [ADR 0017](decisions/0017-keep-code-in-summaries.md) (Proposed, not built): keep the assistant's code word for word in summaries. The summarizer chooses candidate ids (fenced code in assistant replies, code fields of assistant tool calls) and Liber copies the bytes. Tool output is excluded (pins cover it). Capped at 4,000 characters per exchange, with a Tier 2 control (E pinning the assistant's code) first.
- Tests:
  - the refused plan asks nothing and gets no verdict (`n/a [0/1]`);
  - an unedited Liber request isn't sent (with an unconfirmed model, the probe still goes out compacted and the needle request doesn't);
  - plan sizes ignore dropped thinking;
  - the new task end to end with rigged fakes: E's plan is accepted and keeps the value for under half of A's tokens.
- Review: independent reviewer run; no must-fix. Fixed with tests:
  - the docs (cost.py, §6) now call leaving thinking out a conservative owner choice pending a real count, and name its cost: where thinking is billed, its saving isn't shown;
  - `rendered_tokens`' parameter is renamed `uncounted`;
  - the comment says the no-verdict rule covers B, C and E;
  - `--rejudge` gives no verdict to older runs whose plan was refused (the 2026-11-08 E runs), so re-reporting that file no longer shows the inflated E;
  - stronger assertions, plus tests for an unsent probe (no questions at all), the shrink check refusing a plan whose only "saving" is thinking, and `show`'s wording;
  - ADR 0017's gaps closed: a per-range budget, what happens to a block over the limit, overlap with pins, ids checked in code, bytes from decoded strings, and cache interplay.
- make check: pass (437 tests; Tier 1 unchanged, eval gate passed)
- Open issues:
  - What prior-turn thinking costs at the API is inferred from totals on one task. A `count_tokens` call on the same request with and without its thinking would settle it (needs a key).
  - Absolute size estimates still use 4 characters per token, which undercounts number-dense content.
- Proposed follow-ups (owner decides): decide ADR 0017; a live Tier 2 run including `small_config_in_long_session`; that `count_tokens` check; scaling estimates by the worker's exact counts in the shrink check.
- Next step: owner reviews this PR and decides ADR 0017.

## 2026-11-09 — Owner decision: ADR 0017 accepted
- Done: [ADR 0017](decisions/0017-keep-code-in-summaries.md) (keep the assistant's code word for word in summaries) accepted as written. ARCHITECTURE.md §4 notes it under summarize, marked not built yet.
- Next step (owner starts it): the Tier 2 control first: condition E on `code_reconstruction`, pinning the assistant's last full `parse()` reply, through a task field such as `keep_assistant_text_of_turns`. It shows what keeping the code is worth. Then build ADR 0017:
  - candidates: fenced code in assistant replies, and code fields of file-writing tool calls;
  - `keep_code` in the summary call, with ids checked in code;
  - the "Code kept as is" section in the frozen block;
  - the 4,000-character per-exchange and 12,000-character per-range limits;
  - a `PROMPT_VERSION` bump;
  - a Claude Code-shaped Tier 2 task that writes code through `Write`/`Edit`.

## 2026-11-09 — ADR 0017 amended (conversation-only code); Tier 2 task where the model may reread the file
- Done:
  - [ADR 0017](decisions/0017-keep-code-in-summaries.md) amended at the owner's request: candidates are only fenced code blocks in the assistant's replies, i.e. code that exists just in the conversation. Code written to files through tool calls (`Write`/`Edit`) is out, because the model can reread the file exactly and on demand. Tool output stays the user's to pin. The decision text is edited in place, with an Amendment section saying what changed and why. ARCHITECTURE.md §4's note follows. Still not built.
  - Tier 2 runner:
    - a task can declare `files`, a simulated workspace: `read_file` returns a file's current content and `write_file` replaces it. Setup's edits stay on "disk", and each condition starts from its own copy of the workspace as setup left it;
    - a task can set `questions_may_use_tools`, letting the probe and needle questions use tools. Such tool calls are recorded per run (`question_tool_calls`), listed in the report, and their requests count in the token columns;
    - both are off by default, so existing tasks are unchanged.
  - New task `code_reconstruction_reread`: `code_reconstruction`'s edits, saved with `write_file`, and a probe that may read `etl/parser.py`. It's the on-disk twin, measuring whether compaction still costs success when the code is on disk, and what the reread costs.
- Tests:
  - the workspace: read, a missing file, `./` and `/` paths, write, a bad write, the task's own files untouched, and each condition starting from its own copy;
  - the reread task end to end with rigged fakes: A answers from context; B, C and D reread and pass, with the reread recorded;
  - tasks with files still refuse tools unless allowed;
  - a setup that left the file wrong gets no verdict, and a missing workspace fails loudly;
  - the report's reread counts and separate averages;
  - the fixture check counts workspace tools and rejects overlap.
- Review: independent reviewer run; no hard-rule issues. Fixed:
  - must-fix: the twin's setup replies printed `parse()`, so once ADR 0017 is built, the summary would carry the code and hide the reread (now replies of just 'saved', so the only copies of the code are the `write_file` inputs and the file); nothing checked that setup's saves happened (`workspace_checks`: otherwise no verdict, since a stale file would look like a compaction failure); a task with files given no workspace fell back silently to "(no output)" (now raises);
  - should-fix: the report averages tasks with rereads apart and counts rereads per condition; paths are normalised and a missing file lists the available ones; the fixture check rejects tools the workspace would shadow; ADR 0017's amendment says plainly that the Claude Code case is left to rereads, with the twin as its evidence.
- make check: pass (444 tests; Tier 1 unchanged, eval gate passed)
- Next step: a live Tier 2 run with both code tasks side by side (conversation-only vs on disk); then the ADR 0017 control (E pinning the assistant's code on `code_reconstruction`) and the build.

## 2026-11-10 — Tier 2: a pin task that discriminates; the ADR 0017 control
- Owner's run (after #24, 5 repeats):
  - `code_reconstruction_reread`: 5/5 everywhere; B, C and D reread in every run. Liber was about 40% below auto-compact with the reread included (5,685 vs 9,526). This supports ADR 0017's narrowing.
  - `code_reconstruction`: B and C 2/5, D 3/5. Conversation-only code is still a weakness, for auto-compact too.
  - `derived_pool_load`: C 5/5, B 3/5 (13/13 vs 6/13 over three runs).
  - The fixes held: refused pin plans read `n/a [0/5]`, and the metrics pin is now correctly refused.
  - `small_config_in_long_session` didn't discriminate: B, C and D also got 5/5, because Haiku listed the small config's values in passing.
- Done:
  - New task `obscure_setting_in_big_config`, replacing `small_config_in_long_session`:
    - 65 settings in 13 sections (~1,500 characters) among ~16,700 characters of logs plus chat;
    - the probe asks for `[cache.suggest] stale_while_revalidate_s` (45), a name that also appears in two other sections with other values (40, 50);
    - a 120-word summary can't list them all, and the pin is under a tenth of the range;
    - E keeps `read_config`.
  - The ADR 0017 control: a task field `keep_assistant_text_of_turns` (setup turns whose assistant text replies E pins, checked to lie inside the summary). `code_reconstruction` sets `[2]`, the reply that printed the final `parse()`. E there shows what keeping conversation-only code is worth before the summarizer change is built.
  - E removed from `derived_pool_load` and `undiscussed_config_detail`: their pin plans are correctly refused every time (the pinned item is most of the range).
- Tests (rigged fakes, plumbing only):
  - E on the new task: accepted, keeps the obscure value, logs not kept, under half of A's tokens; A and E pass, B, C and D fail;
  - E on `code_reconstruction`: pins only turn 2's reply; A and E pass, B, C and D fail;
  - a kept turn outside the summary is rejected when tasks load;
  - the E tests that used `undiscussed_config_detail` now use the new task.
- Review: independent reviewer run; no must-fix. Fixed:
  - the probed value is 35, not 45, so it isn't the midpoint of the 40/50 decoys;
  - the task description counts the config in the range;
  - kept-turn indexes must be real integers;
  - `kept_replies` documents that it pins all of the assistant's text in the turn (a preamble before a tool call too), with a test;
  - a stronger plumbing assertion.
- Reading the next run:
  - E on `code_reconstruction` has a thin margin under "must shrink" (by estimate: the range is ~830 tokens; E's block is ~450 with short summaries and could reach ~750 if Haiku writes 120 words for each of the three exchanges). So E reading `n/a` there means "the pin plus long summaries didn't shrink the range", not "ADR 0017 untested"; the refusal message under Other errors gives the numbers.
  - The "E vs B" average in the report's "other tasks" group mixes the ADR 0017 control (`code_reconstruction`) with the pinning task (`obscure_setting_in_big_config`): read their per-task tables.
  - D may pass the new task if its own, uncapped summary keeps the whole config; the task is built to separate B and C from E.
- make check: pass (447 tests; Tier 1 unchanged, eval gate passed)
- Next step: owner runs Tier 2 live (`--repeats 5`). If E clearly beats B on `code_reconstruction`, build ADR 0017 with B approaching E as the target.

## 2026-11-11 — Tier 2 run 2026-11-10; ADR 0017 built (keep conversation-only code in summaries)
- Run (`evals/history/2026-11-10.*`, owner's machine, 5 repeats):
  - **Pinning proven:** `obscure_setting_in_big_config` gave E 5/5 against B, C and D 0/5. E sent 4,368 input tokens, 67% fewer than D's 13,413.
  - **The ADR 0017 control:** on `code_reconstruction`, E (the assistant's final `parse()` reply pinned) passed 5/5 at 2,971 tokens. B and C passed 1/5 (2,767 and 3,010), D 3/5 (5,621).
  - **Rereads:** `code_reconstruction_reread` passed everywhere that got a verdict. B, C and D reread in every run; one B run hit the 5-round tool limit and has no verdict.
  - **Notes:** C stays ahead on the reasoning tasks.
- Done: ADR 0017 is built.
  - The summarizer is shown each fenced code block in the assistant's replies as a candidate (`code-1`, … listed in the entry's `code_blocks`). Its reply's `keep_code` names the ones a later turn needs exactly. Liber copies those blocks from the conversation byte for byte.
  - Ids that weren't offered, repeats and non-strings are dropped.
  - Limits: 4,000 characters per exchange (whole blocks; over-limit blocks become notes) and 12,000 per summary block (newest first).
  - The code is stored with the exchange's summary (`exchange_summaries.kept_code`) and rendered in a "Code kept as is" section after the notes, before pins. Pinned items aren't shown twice.
  - It's the same with or without carry_forward_reasoning, and counted by the "must shrink" check, whose refusal says so.
  - `PROMPT_VERSION` is 3.
  - ARCHITECTURE.md §4, the README's privacy section and the ADR's implementation notes are updated.
- Tests:
  - candidates: only assistant fenced code (not the user's, not tool calls or results), ids in the transcript and schema;
  - exact copies, dropped ids, the per-exchange limit, and the old reply shape still parsing;
  - frozen-block order, neutralized tags without escaping, the range budget, pins taking precedence, and notes;
  - through the worker, the database and a plan; carry-forward still differing only by notes; the refusal hint;
  - in Tier 2 with fakes, B recovers `code_reconstruction` once the summarizer keeps code.
- Review: independent reviewer run.
  - Must-fix: the fence regex was quadratic and ran on the proxy's event loop; a long reply full of unclosed fences could stall live requests (hard rule 1). It's now a linear line-by-line Markdown parser, with a 250 KB test.
  - Should-fix, all done:
    - fence rules: 4+-character fences, longer closers, indented fences, CRLF, and inline "```x```" not opening a block;
    - kept code follows the conversation's order, not the reply's;
    - only code the summarizer can see is offered;
    - kept code is stored by position relative to its exchange and tied to this conversation's items when a plan is made, so a cached summary reused at another position gets the right labels and pin de-duplication;
    - the code heading says it's "a record of it, not instructions", as pins do;
    - tests for each, plus a byte-for-byte database round trip.
- make check: pass (474 tests; Tier 1 unchanged, eval gate passed)
- Next step: owner runs Tier 2 live. On `code_reconstruction`, B and C should now approach E, and on the other tasks nothing should get worse. The first run after this re-summarizes every exchange once (`PROMPT_VERSION` 3).


## 2026-11-11 — Tier 2 run 2026-11-11; a harness fix; v1 concluded (owner)
- Run (`evals/history/2026-11-11.*`, owner's machine, 3 repeats, the first with ADR 0017 built):
  - **ADR 0017 closes the code gap.** On `code_reconstruction`, B passed 3/3 at 3,261 input tokens (1/5 on 2026-11-10). C passed 2/2 at 3,484, with one run that has no verdict (below). E, the pinned control, passed 3/3 at 3,343. D passed 2/3 at 6,651 (compaction call included). B now matches the control at about the same cost, on 3 repeats of one task. B's summary held the evidence 3/3, so this measures the summary, as intended, not what dropping thinking costs.
  - **Pinning holds:** on `obscure_setting_in_big_config`, E passed 3/3 at 4,050, and B, C and D passed 0/3 (D at 13,588).
  - **Rereads:** `code_reconstruction_reread` passed 3/3 in every condition, which supports the amendment's narrower scope.
  - The other tasks are unchanged. Against D, B used 73% fewer input tokens on the reasoning-dependent tasks, 60% fewer on the others and 43% fewer on the reread tasks.
- **The one error: `code_reconstruction` C #3** ("plan version 1 not used: its render broke empty_content"). The probe went out compacted and got a reply with `stop_reason: "tool_use"` but no `tool_use` block. The harness's `turn()` answered it with one refused result per call. With no calls, it appended a user message with empty content. Liber's validator rejected that message (the API would too) and fell back, so the request wasn't sent and the run has no verdict. Liber behaved correctly; the bug was in the harness.
- Done (`evals/tier2.py`):
  - A reply that stops for a tool call but holds none now ends the turn with an error, and nothing is sent.
  - The error describes the reply, since the run JSON keeps no raw replies: its block types in order, plus the text and thinking text, JSON-quoted on one line and cut at 300 characters per block, with the length when cut (`described_reply`). Signatures and tool inputs are left out.
  - Tests: with and without tools in the questions, the turn sends once, keeps the reply, records the described reply (no signature) and asks no needle question; a turn with no run to record on also just ends.
- make check: pass (477 tests; Tier 1 unchanged, eval gate passed)
- **v1 concluded (owner, 2026-11-11).** ARCHITECTURE.md §14 marks v1 complete.
- Proposed follow-ups, for the owner to decide (none started):
  - If the tool_use-without-a-call reply happens again, its error now shows what the model sent; decide then whether it's a model quirk worth handling.
  - Plan sizes still leave thinking out on both sides, pending a `count_tokens` check (owner's conservative choice, 2026-11-09).
  - v2 per §14: `recall` (D3c), which would also let kept code and pins become pointers; the OpenAI adapter (D2); an embedding-based topic map; smarter auto-rules.
  - Code the user pastes into their own messages isn't a kept-code candidate yet (ADR 0017 amendment, "Out of scope").

## 2026-11-23 — Dogfooding fix: resumed chats keep their session; side requests folded (ADR 0018, Proposed)
- Found while using Liber with Claude Code (owner's machine). A read-only script compared the stored requests.
  - **A resumed chat became a new session and lost its applied plan.** The only difference from the old session's last request was the system prompt's first line, `x-anthropic-billing-header: cc_version=2.1.325.157; …` → `2.1.326.2f5`: Claude Code had updated itself in between. h_0 covers the system prompt, so every chain hash and item id changed. `metadata.user_id`, tools and all 90 earlier messages were identical.
  - **Sessions forked almost every turn.** Each fork replaced Claude Code's "welcome back" recap side request ("The user stepped away and is coming back. Recap in under 40 words…"). Harmless for plans, but the branch list was unreadable.
- Done:
  - `session/chain.py`: h_0 ignores the first line of the first system block when it starts with `x-anthropic-billing-header:` (`without_client_header`). The request is still forwarded byte for byte.
  - `dashboard/views.side_branches` and the session list: a branch whose newest message has no continuation, and whose last message was replaced by a sibling used later (in the same session), is listed under a collapsed "side requests (last message replaced)" line, not as a fork. A branch that diverged further back, or one the user went back to, stays listed. The dashboard loads only the branch heads and their neighbours (two queries), not every stored message.
- Decisions: [ADR 0018](decisions/0018-client-header-and-side-requests.md) (Proposed), amending ADR 0005's h_0. Chosen over matching by `metadata.user_id`, which would still change every item id.
- Tests: a client version bump keeps session, branch and item ids, and a plan made before it still applies after; a CLI/IDE switch and a plain-string system prompt are handled; the header in another block, other system changes, and lines after the header still count. Side requests: the recap, two last messages, a deeper rewind stays listed, one-message sessions under one system prompt aren't folded, a branch the user went back to is listed again, ties and unknown heads fold nothing; the session list folds a recap side request.
- Review: independent reviewer run. Fixed: must-fix, one-message sessions sharing a root were folded as side requests (siblings are now per session); a revisited branch stayed folded; the dashboard read every stored message (now two small queries); the header was stripped from any system block (now the first only, as documented); missing tests. Noted in the ADR: one full parse after a client update (ADR 0007's cache compares the system prompt), and the D7 wording to change if accepted.
- make check: pass (491 tests; Tier 1 unchanged, eval gate passed)
- Open issues: sessions stored before this change hashed the header, so each existing chat starts a new session once on its next request (owner's test data only). `chain_nodes.parent_hash` has no index, so the dashboard's child query scans the table; fine at local scale, worth an index if the dashboard slows.
- Next step: owner decides ADR 0018, and keeps dogfooding.

## 2026-11-27 — Context meter in the dashboard (ADR 0019, Proposed)
- Asked by the owner: every chat should show how much context is left, after Liber's reduction too, the way Claude Code shows it.
- Done:
  - **Session list:** each chat's latest request, e.g. `claude-opus-5-5 · 69.3k/1.0M tokens (6.9%) · 930.7k left · without Liber ~100.3k (10.0%)`.
    - Used is the API's count (uncached + cache reads + writes), so it's exact.
    - Without Liber adds the estimated saving: message tokens without the applied plan minus with it, thinking on neither side, as in the §6 preview.
  - **Session page:** the same line, plus a `/context`-style grid (10 × 10 for 200k, 20 × 10 for 1M) and legend. The parts are:
    - "System prompt, tools and thinking": the rest of the API's count;
    - messages (~);
    - Liber's summaries (~);
    - freed by Liber (~, outlined squares at the start of the free space);
    - free space.
  - **Usage chart:** a dot per request for what Liber did (sent with the plan, sent unchanged, fell back), so checking a plan took effect needs no database query.
  - `policy.context_window`, shared with `context_share`.
- Decisions (ADR 0019, Proposed):
  - The saving and the breakdown are worked out only for a request sent with the applied version. After an undo, only the totals are shown, and the page says the saving isn't known.
  - A plan that grew the messages shows no saving.
  - The session list loads a session's items only when its latest request was edited with the applied version.
- Tests:
  - views:
    - sent unchanged, edited, sent with another version or with none, a grown plan, a fallback;
    - an unknown model (no grid), a 200k window with overflow cut, compact numbers;
    - the chart's dots.
  - routes:
    - the list and the page before and after a summary takes effect, with the grid's 200 squares and one dot per request;
    - a session whose only request failed ("no usage yet");
    - a model without a known window.
- Review: independent reviewer run.
  - Must-fix: after an undo, the breakdown was drawn from the applied plan, not the one the request was sent with. Now only the totals are shown.
  - Should-fix, all done:
    - a negative saving is clamped to none;
    - the session list skips loading items it can't use, and survives a session without stored items;
    - the unknown-window line also says when the saving isn't known;
    - the tests above.
  - Nits done: a theme colour for the grey squares; the dots' docstring.
- make check: pass (501 tests; Tier 1 unchanged, eval gate passed)
- Open issues / proposed follow-ups (owner to decide):
  - `CONTEXT_WINDOWS` lists Opus and Sonnet at 1M. A client running them at 200k shows "left" too high, and for those models the 10 × 10 grid never appears. A per-session or configured window may be wanted.
  - The grey part lumps the system prompt, tools and thinking together. Splitting it, as `/context` does, would need estimates from the recorded body.
  - A "without Liber" line for every past request on the chart would need the message estimate as sent, recorded on the request path.
  - Claude Code's own meter may count the client's full conversation rather than what Liber sent. Not checked.
- Next step: owner reviews ADR 0019 and tries the meter on a live session.

## 2026-12-01 — ADR 0020 drafted: suggested plans (Proposed, not built)
- Asked by the owner after v1: what to build next. The finding: §6's "propose a plan in the dashboard" at the threshold was never built. The threshold only records a share of the window, and auto-apply needs a version the user already made. So every compaction is manual.
- Drafted [ADR 0020](decisions/0020-suggested-plans.md):
  - Liber proposes a summary of the oldest part of the live region, keeping the last 3 exchanges as they are. It only covers ranges the worker has summarized, and only when it saves at least 10,000 tokens and 10% per request.
  - The proposal is a dry run of `create`, so it passes the same checks.
  - It's shown on the session page, as a marker on the session list (10 most recent sessions), and by `liber plan suggest`.
  - Two ways to accept it: "apply when the cache has expired" (the idle break point, no extra cache cost) or "apply at the next turn".
  - Nothing is stored and nothing is applied automatically. The threshold becomes a marker of urgency, since 70% of a 1M window is 700k tokens and the dogfooding chats ran at about 100k.
- Open questions for the owner are listed in the ADR: exchanges or a token budget to keep; the default button; whether opt-in auto-apply should create the suggested version; the threshold for 1M windows; Claude Code's own compaction.
- No code changed. make check: pass (docs only).
- Next step: owner decides ADR 0020 and its open questions; then build it.

## 2026-12-01 — Suggested plans and per-model thresholds built (ADR 0020, Proposed)
- Owner's answers to ADR 0020's open questions (2026-12-01), recorded in the ADR:
  1. keep a token budget, not a count of exchanges;
  2. below the threshold, apply when the cache has expired;
  3. opt-in auto-apply creates the suggested plan;
  4. thresholds are set per model;
  5. Liber's reductions putting off Claude Code's own compaction is wanted.
- Done:
  - **`plan/suggest.py`:** the suggestion is worked out on demand, and nothing is stored.
    - It keeps the turn in progress and the newest completed exchanges until they hold `LIBER_SUGGEST_KEEP_TOKENS` (20,000; whole exchanges, thinking not counted).
    - It summarizes from the live region's start as far as the worker has written summaries (and notes, with carry_forward_reasoning).
    - It's built by `commands.checked_operations`, which was split out of `create_now`, so it's a dry run of `create`, with every check, in an ordinary read.
    - It's suggested only if the saving is at least `LIBER_SUGGEST_MIN_SAVING_TOKENS` (10,000) and `LIBER_SUGGEST_MIN_SAVING_SHARE` (10%) of the latest request's API count.
    - There's none while a version is pending. When there's none, `NoSuggestion` says why.
    - `accept` is `create`, plus `apply` for "at the next turn".
  - **Per-model thresholds:** `LIBER_CONTEXT_THRESHOLDS` (0.7 for 200k windows, 0.2 for 1M windows), with `LIBER_CONTEXT_THRESHOLD` as the fallback. `policy.threshold_for` serves the request path's break point (now given the model) and the dashboard. `policy.plan_policy(settings)` builds the policy for the app, the CLI and the dashboard.
  - **Worker:** with `LIBER_THRESHOLD_AUTO_APPLY`, after each job it creates and applies the suggested plan for a chat past its threshold, by the latest request's API count (`apply_suggestion`; logs `plan_suggested_and_applied`). Off by default.
  - **Dashboard:**
    - a suggestion box with its §6 preview and two buttons (`POST /liber/sessions/{id}/suggestion`, same guards as the other actions). "Apply when the cache has expired" comes first below the threshold, "Apply at the next turn" past it;
    - a "No suggested plan: …" line saying why when there's none;
    - on the session list, "plan suggested" for the 10 most recently used sessions, and "over N%" past the model's threshold (the context meter now knows the threshold).
  - **CLI:** `liber plan suggest --session S`.
  - **The §6 preview** names what it describes ("applying this suggestion").
  - **Docs:** README (the CLI and settings), ARCHITECTURE.md §6.
- Tests:
  - suggestions: the budget kept, a bigger budget, nothing old enough;
  - only summarized exchanges, or waiting for the worker;
  - both saving minimums, the dry run, none while pending, the next suggestion after a summary;
  - accepting now or after a break, and a stale accept refused;
  - the description and CLI output;
  - per-model thresholds: longest prefix, fallback, a default for every known window, environment JSON and its validation, the break point using the model's threshold;
  - auto-apply: off by default, past vs under the threshold, at most one version, run after each job;
  - dashboard: the box and its buttons, accepting it, a stale page and a bad choice refused, the list marker, the "over N%" mark and the button order past the threshold.
- Review: independent reviewer run.
  - Must-fix: accepting a suggestion built on a version the user had made meanwhile, and "now" or auto-apply then applied both without the user's Apply. Fixed: `commands.create_suggested` refuses if a version is pending, creates the version and requests its apply in one transaction.
  - Should-fix, all done:
    - Usage from before the applied version took effect isn't trusted. Otherwise auto-apply could compact twice in a row.
    - A failing suggestion shows as a line on the dashboard, not a 500.
    - The worker uses `LIBER_PRICING` (pricing is carried in the suggestion rules).
    - Tests: carry-forward readiness, a suggestion `create` would refuse, a tool loop in progress, the list limit, the route's guards, the worker surviving a failing suggestion, and the stale-usage rule.
  - Nits done: a comment on the always-true end check; the README says auto-apply needs the worker's key.
- make check: pass
- Open issues / proposed follow-ups (owner to decide):
  - The defaults (20,000 kept; 10,000 and 10% saved; 10 sessions on the list; 0.2 for 1M windows) are starting points to tune while dogfooding.
  - Auto-apply only reconsiders a chat when the worker gets a job, i.e. on the chat's next request, using the latest recorded usage.
  - A custom `LIBER_CONTEXT_THRESHOLDS` replaces the whole table, so a model left out falls back to `LIBER_CONTEXT_THRESHOLD` (0.7). That's documented. A startup log line naming such models could help.
  - The request path's threshold compares the request's estimated message tokens, while the dashboard and the worker compare the API's count, which includes the system prompt and tools. They can disagree near the threshold. ADR 0020 notes it.
- Next step: owner decides ADR 0020 (and 0018, 0019) and tries suggestions on a live session.

## 2026-12-01 — Owner decision: ADRs 0018, 0019 and 0020 accepted
- Done: [ADR 0018](decisions/0018-client-header-and-side-requests.md) (client header out of h_0; side requests folded), [ADR 0019](decisions/0019-context-meter.md) (context meter) and [ADR 0020](decisions/0020-suggested-plans.md) (suggested plans, with the owner's answers already recorded in it) accepted as written.
- ARCHITECTURE.md: "Proposed" marks removed from §6 and §10. D7 now says h_0 leaves out Claude Code's billing-header line, and that replaced last messages are listed as side requests. ADR 0005 notes that 0018 amends it.
- No code changed.

## 2026-12-01 — ADR 0021 (recall through MCP) and ADR 0022 (deferred tools out of h_0) drafted
- Asked by the owner: how an MCP server for Liber would work, starting with recall (D3's v2 item).
- **The check first.** I ran Claude Code 2.1.333 offline in this container:
  - **Setup:**
    - a scratch HOME/config with a dummy key;
    - `ANTHROPIC_BASE_URL` pointed at a fake API that records requests and scripts the model's replies;
    - a minimal stdio MCP server with a `liber_recall` tool;
    - two runs, default and `ENABLE_TOOL_SEARCH=true`.
  - **The loop works:** the model calls the tool, Claude Code runs it over MCP, and the result comes back as a `tool_result`.
  - **Claude Code defers MCP tools.** They're absent until the model calls `ToolSearch`, then present with `defer_loading: true`. So `tools` changes mid-chat. Replaying the recorded requests through `session/chain.identify` showed the request after the tool load **starts a new session**.
  - This happens for any deferred tool Claude Code loads, not only MCP ones. Leaving `defer_loading` tools out of h_0 keeps it stable across the whole chat in both runs.
  - Also seen: Claude Code merged the `ToolSearch` round into the next tool round (rewriting messages 2–3), which Liber records as a fork. Worth confirming on real traffic.
  - The recordings contain Claude Code's system prompt and this container's paths, so they were not committed.
- Drafted (both **Proposed**):
  - [ADR 0022](decisions/0022-deferred-tools-out-of-h0.md): `root_hash` skips tools marked `defer_loading: true`.
    - A small change, and it fixes session splits Liber has today.
    - It's needed before recall.
  - [ADR 0021](decisions/0021-recall-through-mcp.md): a read-only `liber_recall(handle, search, page)` tool, served by `liber mcp` over stdio.
    - **Handles:** offloaded items use their content-hash prefix (already in the pointer note). Summaries get a `recall` attribute: the chain-hash prefix of the range's last message.
    - **Originals:** summarized ranges' originals are kept as blobs at apply time, so recall doesn't depend on `LIBER_RECORD_BODIES`.
    - **Hints:** naming the tool in notes and summaries is fixed per plan version (`LIBER_RECALL_HINTS`), so applied versions keep rendering byte-identically (A2).
    - **Evals:** a Tier 2 condition F (B + recall).
    - **Open questions for the owner:** transport, MCP SDK vs hand-written server, the hint flag, the summary recall format, and size defaults.
- No code changed.
- Proposed follow-ups (owner to decide):
  - build ADR 0022;
  - then ADR 0021 step 1 (recall only), once its open questions are answered;
  - confirm the `ToolSearch` merge on a real recorded chat.
- Next step: owner decides ADRs 0021 and 0022.

## 2026-12-01 — Owner decision: ADRs 0021 and 0022 accepted
- Done: [ADR 0021](decisions/0021-recall-through-mcp.md) (recall through MCP) and [ADR 0022](decisions/0022-deferred-tools-out-of-h0.md) (deferred tools out of h_0) accepted. The owner took the recommendations for 0021's open questions; they're recorded in the ADR:
  - stdio `liber mcp`;
  - a per-version hint flag (`LIBER_RECALL_HINTS`, default off);
  - a plain transcript for summaries;
  - about 4,000 tokens per page, 3 lines of context, at most 20 matches per call.
- **The library (question 2) had no recommendation in the draft.** At acceptance it was set to the official MCP Python SDK through its low-level server API, with a hand-written server as the fallback. This is flagged in the ADR for the owner to confirm before the recall build.
- ARCHITECTURE.md: D3 now says recall goes through an MCP tool (accepted, not built yet), and §14's v2 line points at ADRs 0021 and 0022.
- Next step (owner asked for it): build ADR 0022. Then ADR 0021.

## 2026-12-01 — ADR 0022 built: deferred tools out of h_0
- Done:
  - **`session/chain.py`:** `is_deferred` and `up_front_tools`, the one definition of "up-front". `root_hash` hashes only up-front tools, so a chat in which the model loads a deferred tool (an MCP tool through ToolSearch, or one of Claude Code's own) stays one session, with the same item ids and its plan.
  - **`model/anthropic.py`:** `RecentRequests.find` (ADR 0007) matches a conversation's previous request by up-front tools too. The request after a tool load therefore reuses the previous parse instead of a full one; a wrong match can only cost hashing.
  - **Docs:** h_0 comments in `store.py` and `anthropic.py`; ARCHITECTURE.md D7; an implementation note in ADR 0022.
- Tests:
  - `tests/test_chain.py`, with tool shapes modeled on the 2026-12-01 recordings:
    - a load keeps the session, branch and item ids, and a plan made before still applies;
    - a deferred tool's definition change doesn't split;
    - an up-front change, and a tool moving between up-front and deferred, still do;
    - `parse` reuse works across a load;
    - only `defer_loading: true` defers a tool (`"true"`, `1`, `null`, missing and non-dicts don't);
    - missing or odd `tools` hash like no tools;
    - a chat stored before the change starts a new session once, then stays.
  - `tests/test_model_anthropic.py`:
    - `find` works across a load, but not after an up-front change;
    - missing and empty `tools` are treated alike.
- Review: independent reviewer run. No must-fix. Should-fix, all done:
  - the up-front rule was defined twice (`find`'s safety depends on it matching `root_hash`);
  - the ADR didn't mention the `find` change;
  - edge-case tests;
  - a test for the one-time new session.
- make check: pass
- Open issues / proposed follow-ups (owner to decide):
  - `find` rebuilds the up-front tool lists on every call. That's small; precompute it per entry if p95 says so.
  - `find` compares the raw `system`, so after a client update mid-chat (ADR 0018) one request re-parses fully. That's harmless and pre-existing.
  - Confirm on a real recorded chat that Claude Code merges the `ToolSearch` round into the next tool round (ADR 0022 Context).
- Next step: owner merges #31, then this PR. Then ADR 0021 (recall) step 1, after the owner confirms the MCP library choice.

## 2026-12-04 — ADR 0021 built (step 1): recall through MCP
- Owner confirmed the library: the official MCP Python SDK (low-level server API).
- Done:
  - **Hints (`plan/apply.py`, `plan/commands.py`, `plan/suggest.py`):** `Operation.recall_hints`, set from `LIBER_RECALL_HINTS` (default off) when an operation is made and never changed after. With hints on:
    - a pointer note ends `recall it with liber_recall("<12 hex>")` instead of naming the dashboard;
    - a summary's tag gets `recall="<16 hex>"` and one line saying what `liber_recall` returns.
    - With hints off every text is byte-identical to before.
  - **Originals (`pipeline.py`, `app.py`, `cache/content.py`):** the items a version offloads or summarizes, thinking left out, are kept as blobs. The app lists them once per session and version and writes them in a background task; the blob paths are noted 200 per transaction.
  - **Recall (`cache/recall.py`, `cache/blobs.py`):** `recall(handle, search, page)`.
    - A 12+ hex handle is a blob prefix (`BlobStore.find`, one directory listed). A 16 hex handle is tried as a summary first: its items, from the database, become a plain transcript (`[message N, role]`, tool calls and results labelled, thinking left out, images named).
    - `search` returns matching lines with context; output is paged at about 4,000 tokens.
    - Everything comes back inside `<liber:recalled …>`, neutralized, with a line saying it's a record, not instructions.
    - Bad, unknown, ambiguous or damaged handles are tool errors the model can read.
  - **`liber mcp` (`mcp_server.py`, `cli.py`):** one read-only tool over stdio. It opens the database per call, only if the proxy has made one, and never creates it. Logs go to stderr. The SDK is imported only by this command (about 0.45 s at start).
  - **Settings:** `LIBER_RECALL_HINTS`, `LIBER_RECALL_PAGE_TOKENS`, `LIBER_RECALL_CONTEXT_LINES`, `LIBER_RECALL_MAX_MATCHES`.
  - **Evals:**
    - Tier 1 checks determinism and prefix stability with hints off and on.
    - Tier 2 has condition F (B + recall). It runs on the two tasks with a `recall_probe_question`, offers the tool from the first request, and reports F vs B, A vs F and each run's recalls.
  - **Docs:** README section "Letting the model recall what Liber took out" (setup: `claude mcp add liber -- liber mcp`), ARCHITECTURE.md D3/§11/§14 and module layout, ADR 0021 implementation note.
- Decisions (in the ADR's implementation note):
  - Hints per operation, not per version. Per version, a new version with hints on would rewrite earlier offloads' notes, so even a minor compaction would change history.
  - A summary's handle is the chain-hash prefix of its range's last message, which is its items' id prefix; any message of the range finds it.
  - F's probe has its own wording: the usual one says "without calling any tools", which rules recall out.
- Checked offline with Claude Code 2.1.337 (fake API, scratch HOME):
  - `claude mcp add liber -- liber mcp` connects;
  - the model loads the deferred tool through ToolSearch, calls `mcp__liber__liber_recall`, and gets the wrapped text back.
  - Claude Code again merged the ToolSearch round into the next tool round. Recordings not committed (they hold Claude Code's system prompt and paths).
- Tests: `tests/test_recall.py`, `tests/test_mcp_server.py` (in-process and a real stdio subprocess), and additions to `test_blobs.py`, `test_evals_tier1.py`, `test_tier2.py`.
- Review: independent reviewer run. No hard-rule violations. Fixed:
  - the PROGRESS entry (this one);
  - blob paths noted in one long transaction → 200 per transaction;
  - originals listed on every request of a version → once per version, from the app;
  - two concurrent first requests both wrote → the version is marked when its write starts and unmarked if it fails;
  - `liber mcp`: the database opened outside the `try`, a hard-coded version;
  - an invalid handle echoed back in full → cut at 80 characters;
  - Tier 2's recall stand-in could abort a repeat on an exception → a tool error, as in `liber mcp`;
  - missing tests: `BlobStore.find`, the once-per-version memo and its retry, an unreadable database, a failing recall in Tier 2, batched records;
  - wording: F's token cost includes the tool definition and hints (report and docstring); why one session is enough for a summary lookup; `result_text` readability.
  - Not changed: the reviewer's partial-range concern. A version renders only for requests that have every item it names (`apply_plan` raises `PlanNotApplicable` otherwise), so each request of a version replaces the same items; the reason is now in `spawn_keep_originals`'s docstring.
- make check: pass (619 tests; Tier 1 unchanged, baseline untouched).
- Open issues / proposed follow-ups (owner to decide):
  - Run Tier 2 live with F (needs a real key; not run here).
  - Tune the recall defaults (page size, context, matches) while dogfooding.
  - Images in recalled content come back as `[image: not returned by recall]`; MCP can return image content, if that's wanted.
  - Other MCP tools (status, suggestions, plan edits) are out of ADR 0021's scope: a later ADR, once recall has data.
  - Confirm the ToolSearch merge on a real recorded chat (still open from ADR 0022).
- Next step: owner merges #32 (ADR 0022), then this PR (stacked on it).

## 2026-12-05 — `liber purge` built: everything, or one session (ADR 0023, Proposed)
- Found while reviewing what's left: ARCHITECTURE.md §11 promised `liber purge`, and ADRs 0009, 0013, 0016 and 0017 named data it must delete. The README said "planned". It was never built.
- Owner's choice (2026-12-05): purge everything, and also one session at a time ("works better for user freedom").
- Done:
  - **`liber/purge.py`:**
    - `liber purge` deletes the database files (`liber.db` and its `-wal`, `-shm` and `-journal` files) and `blobs/`. Other files in the data directory are left alone.
    - `liber purge --session ID` takes the full id or a unique prefix of 8+ characters. In one write transaction it deletes the session's rows in `requests`, `sessions`, `branches`, `chain_nodes`, `items`, `plan_versions` and `plans`, plus the worker's results for its exchanges on every branch, even if another session shares an exchange (they're caches).
    - It also deletes its originals (blobs and `content_cache` rows), except content another session's items also have: a blob can't be rewritten, and that session's recall needs it.
    - It then vacuums the database and truncates the write-ahead log (`Store.vacuum`).
    - Both refuse while something answers on `LIBER_HOST:LIBER_PORT`. Without `--yes` they only say what they'd delete.
  - **CLI:** `purge [--session ID] [--yes]` (`cli.run_purge`).
  - **Docs:** ADR 0023, ARCHITECTURE.md §11 and §13, README privacy section.
- Tests (`tests/test_purge.py`):
  - a session's purge between two sessions sharing a reply: every per-session table emptied for it and kept for the other; its exchanges' cached results gone, the other's kept; its own blobs gone, the shared one kept;
  - the deleted text not in the database files afterwards. The test turns SQLite's `secure_delete` off, since this build zeroes deleted rows by default and many don't. It was checked to fail without the vacuum;
  - prefixes: unique, too short, unknown, ambiguous;
  - the CLI: a dry run, everything (other files kept, then "Nothing to delete"), one session by prefix, refusing while a port is open, no database.
- Review: independent reviewer run. No hard-rule violations. Fixed:
  - Must-fix:
    - a blob that couldn't be deleted (e.g. open on Windows) stopped the purge before the vacuum. Each blob is now tried on its own, the vacuum runs regardless, and what's left is reported with exit 1;
    - `Store.vacuum` ignored `wal_checkpoint(TRUNCATE)`'s busy result. It now raises `VacuumIncomplete`, reported with exit 1, and `liber purge --vacuum` finishes it later;
    - a full purge had no error handling. It now goes file by file and names what's left;
    - requests tied to no session were silently left. The dry run now counts them, and the ADR and README say only a full purge removes them.
  - Should-fix:
    - a dry run no longer upgrades an older database's tables;
    - errors print only their type, since a database error can quote content;
    - `--port` for a proxy started on another port; the ADR says the port check is a courtesy, not a lock;
    - `secure_delete` on for the delete transaction;
    - empty blob directories pruned;
    - wording ("original(s)", "all of Liber's data");
    - tests: LIKE wildcards in a prefix, a forked session's branches, unattributed requests, a blob that can't be deleted (vacuum still runs), a vacuum held back by a reader, a partial full purge, `--vacuum`, batching past 500.
- make check: pass
- Open issues / proposed follow-ups (owner to decide):
  - A dashboard "Delete session" button: the dashboard runs inside the proxy, which a purge needs stopped. It would need a different design, e.g. the proxy dropping the session from memory itself.
  - Blobs orphaned by an interrupted write or purge are only removed by a full purge.
- Next step: owner decides ADR 0023.

## 2026-12-05 — `liber purge` asks before deleting (ADR 0023 amended, still Proposed)
- Asked by the owner: a confirmation before purging, with a message on how to turn it off.
- Done:
  - `liber purge` and `liber purge --session ID` say what they will delete, then ask "Delete it? [y/N]" (`cli.confirm`). Anything but `y`/`yes` deletes nothing, and so do Ctrl-D and Ctrl-C.
  - With the question comes how to stop it: "(To skip this question: add --yes for this run, or set LIBER_PURGE_CONFIRM=false to stop being asked.)"
  - `--yes` skips it for one run. The new setting `LIBER_PURGE_CONFIRM` (default `true`) turns it off.
  - With no terminal on stdin (a script, a pipe), nothing is deleted without `--yes`; it doesn't hang waiting for an answer.
  - This replaces the earlier dry run without `--yes`. `--vacuum` deletes nothing, so it doesn't ask.
  - **A change for scripts:** every "nothing deleted" (a no, Ctrl-C, no terminal) now exits with 1. Running without `--yes` used to exit 0 after the dry run.
  - The purge deletes the session shown in the question, by its exact id, so a prefix can't name another session by the time the user answers.
  - README (purge paragraph and settings table) and ADR 0023 decision 4 updated.
- Tests:
  - the question and its hint; no, Enter, `y`/`Y`/` yes `; Ctrl-D/Ctrl-C;
  - no terminal, for one session and for everything;
  - `LIBER_PURGE_CONFIRM=false` deleting without asking, and `--yes` on a terminal;
  - a full purge answered yes;
  - a bad session id refused before any question;
  - `--vacuum` never asking.
- Review: independent reviewer run. No must-fix. Done: the tests above; the exact session id kept from question to purge; exit code 1 for every "nothing deleted", recorded in the ADR; stale "dry run" wording.
- make check: pass
- Next step: owner decides ADR 0023.

## 2026-12-11 — Cross-chat consults: `liber_ask_chat` (ADR 0024, Proposed)
- Asked by the owner: let one chat ask another a question and get an answer built from that chat's own context. Why (owner): a chat overwrites itself, so a search can return superseded messages; the asker doesn't know what to search for; "does it fit?" needs reasoning, not lookup; and the asking chat stays clean. Search stays better for exact lookups.
- Done:
  - **Naming (the opt-in):**
    - `liber name <session> <name>` / `--clear` (`session/names.py`, `cli.run_name`);
    - unique lowercase slugs in `sessions.name`, with a unique index added to older databases by `add_missing_columns`;
    - shown on the session list and the session page;
    - a chat is addressed by its name or a unique prefix of one, never by its id. `purge.find_session` now uses the shared `names.find_session`.
  - **`liber_list_chats`:** named chats, most recent first, with last use, model and the worker's topic labels. No content.
  - **`liber_ask_chat(chat, question, from?)`** (`consult.py`):
    - takes the chat's latest recorded request on its latest branch, plus the recorded reply if that turn completed, cut at the last clean turn boundary (never mid tool loop);
    - adds the question as one labelled user message, quoted as data, with Liber's tags neutralized;
    - renders it through `pipeline.what_to_send`, extracted from `prepare()` with no behaviour change, with the applied version;
    - sets `tool_choice: none`, `max_tokens` (`LIBER_CONSULT_MAX_TOKENS`, 16,000), no `stream`, no `metadata`, and the model (`LIBER_CONSULT_MODEL` or the chat's own);
    - refuses before sending if it's over the model's window;
    - sends the encoded bytes with the worker's key (`AnthropicModelClient.send`), copying the chat's betas;
    - wraps the answer with the chat, turn, usage and input cost. Nothing is written for the target.
  - **`liber mcp`** serves the two tools alongside `liber_recall`. Tests can inject a fake sender.
  - **Docs:** ADR 0024, ARCHITECTURE.md §11 (the new outbound call from `liber mcp`) and §13, README "Naming chats and asking one from another" and settings.
- **Decisions (ADR 0024):**
  - Content comes from recorded bodies, not items and blobs (items hold no content; blobs cover only edited items). With `LIBER_RECORD_BODIES=false`, a consult is a readable error.
  - `tool_choice: none` over stripping tools. Checked against the API reference bundled with Claude Code: `none` is supported on current models, and a `tool_choice` change keeps the tools and system cache but invalidates the messages cache. Stripping tools would lose all of it.
  - The worker's key, never a client's. The SDK (2.6) sends it as `authorization`.
- Tests (`tests/test_consult.py`, 57 after the review; `tests/test_mcp_server.py` updated for three tools):
  - naming: set, rename, clear, slugs, uniqueness, prefixes; unnamed chats neither listed nor askable; the CLI;
  - list_chats without content;
  - a consult with the same system prompt, tools and messages as the proxy's render (checked with `pipeline.prepare` on a copy of the database), plus one question, passing the validator;
  - mid tool loop: the last clean turn;
  - the target unchanged (rows and branch heads);
  - a `tool_use` reply is an error and nothing runs;
  - no worker key: an error, and nothing is sent;
  - client credentials never used;
  - injection can't change the system prompt or tools;
  - unknown or ambiguous chats; an upstream failure; too large for the window; no recorded bodies; a model override;
  - the dashboard shows names;
  - in-process MCP calls, and `liber mcp` over stdio against a fake Messages API on localhost (the real client, offline).
- Review: independent reviewer run. No hard-rule violations; the `prepare()` refactor confirmed behaviour-preserving. Fixed:
  - Must-fix:
    - `tool_choice` is set only when the chat has tools;
    - `from` was shown outside the quoted question unfiltered. It must now be a plain name (letters, digits, spaces, `._-`, at most 40), or the call is a tool error, and `question_message` filters it too;
    - missing tests: the boundary edge cases (`stop_sequence`, `max_tokens`, `refusal`, `pause_turn`, an error body, no reply, an empty completed reply, a first turn); a chat with no completed turn; `stream` and `metadata` dropped, and no tools; refusal, empty and cut-off answers; a streamed chat with signed thinking and a plan (stale thinking left out, the binding as the proxy sends it); an unedited (passthrough) chat; a forked chat; a render that fails the checks; an older database gaining the column and unique index; a race for one name; client credential headers in the stdio test.
  - Should-fix:
    - `liber mcp` migrates an older database before a consult tool call;
    - the window check includes `max_tokens`;
    - an enabled thinking budget is capped at 128,000;
    - "byte for byte" reworded: the same JSON values in Liber's encoding;
    - consult errors are logged by type only;
    - stored times read as UTC;
    - a unique-index race maps to the same readable error.
  - Kept: prefix addressing (the owner's spec names "ambiguous prefix"; an exact name always wins), and the one query per chat in `named_chats` (fine at local scale).
- make check: pass (705 tests; Tier 1 unchanged, baseline untouched)
- Proposed follow-ups (owner to decide; see ADR 0024):
  - routing between search and consult (search first, escalate when reasoning is needed or the search is stale);
  - an OpenAI adapter;
  - video/TikTok ingestion;
  - project-level routing;
  - chat cards (goal, constraints, state summary);
  - a consult proposing edits to the target's plan;
  - a Tier 2 eval comparing ask_chat with recall-style search on tasks where the plan changed mid-conversation;
  - consultable content for named chats with `LIBER_RECORD_BODIES=false`.
- Not done: the dashboard "keep as is" checkboxes. The owner's "Keep item as is" wasn't confirmed as a request.
- Next step: owner decides ADR 0024.

## 2026-12-22 — Owner decision: ADRs 0023 and 0024 accepted; Opus 5.6 checked
- Done: [ADR 0023](decisions/0023-liber-purge.md) (`liber purge`) and [ADR 0024](decisions/0024-cross-chat-consults.md) (cross-chat consults) accepted. Both were already built and merged (#34, #35). ARCHITECTURE.md §11 no longer calls them Proposed. ADR 0024's follow-ups are still the owner's to decide.
- **Asked by the owner: does Liber work with the latest models (Opus 5.6)?** Checked offline; no code changed.
  - **Setup:** Claude Code 2.1.356 with `--model claude-opus-5-6` → `liber serve` → a fake Messages API, with a scratch HOME and a dummy key. The fake enforces Opus 5.6's rule (on every account, a thinking block sent back after earlier history changed is a 400). As a control, a request with edited history did get the 400. Recordings not committed (they hold Claude Code's prompts).
  - **It works.** 12 turns, 24 requests, one session:
    - before a plan, everything passed through;
    - after a compaction, and again after its undo, stale thinking was left out, the `drop_block` opt-in was sent, and no block mismatched.
  - The model tables match by prefix, so the 5.6 models, Fable 5.2 and Mythos 5.2 get the right context window (1M), threshold and thinking handling.
- **Problems found (not fixed; owner to decide):**
  1. **Prices are out of date for the newest models.** This affects only the cost estimates (CLI, dashboard, consults), not what is sent. In dollars per million tokens, input / 5-minute cache write / cache read:
     - `claude-opus-5-6` uses Opus 5's 5 / 6.25 / 0.50; it should be 4 / 5 / 0.20;
     - `claude-sonnet-5-6` uses Sonnet 5's 2 / 2.50 / 0.20; its cache read should be 0.10;
     - `claude-fable-5-2` uses Fable 5's 10 / 12.50 / 0.25; it should be 8 / 10 / 0.20;
     - `claude-mythos-5-2` (and every Mythos 5.x) and `claude-haiku-4-5` have no price.
     - Source: the API reference bundled with Claude Code (cached 2026-12-10). Until fixed, `LIBER_PRICING` works around it, but it replaces the whole table, so it must list every model in use.
  2. **A compaction from the start of a chat removes Claude Code's setup message.** Claude Code sends a `system` message of about 9,700 characters as `messages[1]`: environment, date, agent types, skills and the names of deferred tools. A summary covering it replaces it. The summarizer reads the message, but the whole exchange gets at most 120 words, about what the user asked and what was done, so most of the setup is lost. That includes, most likely, the line saying `liber_recall` can be loaded through ToolSearch, which recall depends on. (The offline check used the tests' fake summarizer, so what a real summary keeps wasn't measured.) Not specific to Opus 5.6: Opus 5.5, Sonnet 5.5 and Opus 4.8 get the same message.
  3. **`LIBER_SUMMARY_MODEL` can't be a 5.5 or 5.6 Opus or Sonnet.** `worker/client.structured` sends `thinking: disabled`, which those models reject. The default (Haiku 5.5) is fine.
- **Not checked:** the real API (needs a key), and Tier 2 on a 5.6 model (it defaults to Sonnet 5.5, judged by Opus 5.5).
- Review: independent reviewer run. No must-fix; wording fixes above.
- Checks: lint, types and the Tier 1 gate pass. `test_the_answer_is_wrapped_with_its_source_and_cost` failed once, while four check processes ran at the same time, then passed on every rerun. Likely a race in the test helper: `a_compacted_chat` takes the last request row written as the chat's latest, and rows are written in the background. Not confirmed, not fixed.
- Next step: owner decides which of the three to fix, each its own PR. Suggested order: 2, 1, 3.

## 2026-12-22 — ADR 0025 drafted: keep the client's setup through a summary
- Done: [ADR 0025](decisions/0025-keep-client-setup-through-a-summary.md) drafted for problem 2 of the previous entry. The owner asked for the draft. No code changed.
- **The problem is bigger than that entry says:**
  - Claude Code sends **CLAUDE.md** as a text block in the first user message, so a compaction from the start of a chat loses the user's own rules too. The earlier checks couldn't see this: Claude Code doesn't load CLAUDE.md from a scratchpad folder, which is where they ran.
  - The setup isn't one message. Later `system` messages add and withdraw tools and skills, so all of them have to be kept, in order.
- Proposed: reminders stay user text in front of each frozen block; system messages stay one system message right after the first live user message. Prototyped in a scratch script on recorded chats from Opus 5.6, Opus 4.8 and Sonnet 5. Not tried on the real API.
- **Found on the way (not fixed; owner to decide, its own PR): on Opus 4.8 and Sonnet 5, a pending plan never takes effect.**
  - Claude Code ends every turn's first request to these models with a `system` message (tokens left, or a tool change). `policy.at_clean_turn_boundary` needs the last message to be the user's, so it is never true and the plan stays pending. Requests go through unedited, but compaction doesn't work there.
  - On Opus 5.6 it only delays a plan, on turns where Claude Code announces a change. Other models weren't run for more than one turn.
  - **A related gap in hard rule 6:** when a request ends in a system message after tool results, `validate.in_flight_tool_loop_start` finds no loop. The validator then skips its loop check, and `policy.stale_thinking_point` can leave out the current loop's own thinking. That needs a plan that already took effect plus a request that doesn't continue from it, such as a branch or a switch of model mid-chat.
  - Likely fix: ignore trailing system messages in both functions, with a test for `stale_thinking_point` too. Fixing only the first would make the second easier to reach.
- **Owner decision (2026-12-22): ADR 0025 accepted**, and the Opus 4.8 and Sonnet 5 fix comes first, as its own PR.
- Review: the reviewer found four must-fix gaps in the first draft (estimates can't see text, merging fields, deleted setup coming back, the rule 6 gap above); all are addressed.
- Next step: the Opus 4.8 and Sonnet 5 fix (small, and ADR 0025 depends on it there), then building ADR 0025. Still the owner's to decide: prices, then `LIBER_SUMMARY_MODEL`.
## 2026-12-22 — Model prices corrected
- Done: problem 1 of the previous entry. Every rate in `DEFAULT_PRICING` was checked against [Anthropic's pricing page](https://platform.claude.com/docs/en/about-claude/pricing), read 2026-12-22, and the ones that differed were corrected. Only cost estimates change (CLI, dashboard, consults, suggested plans, Tier 2 reports), not what is sent. In dollars per million tokens, input / 5-minute cache write / cache read:

  | Model | Was | Now |
  | --- | --- | --- |
  | `claude-opus-5-6` | 5 / 6.25 / 0.50 (Opus 5's) | 4 / 5 / 0.20 |
  | `claude-sonnet-5-6` | 2 / 2.50 / 0.20 (Sonnet 5's) | 2 / 2.50 / 0.10 |
  | `claude-fable-5-2` | 10 / 12.50 / 0.25 (Fable 5's entry) | 8 / 10 / 0.20 |
  | `claude-fable-5` | 10 / 12.50 / 0.25 (Fable 5.1's cache read) | 10 / 12.50 / 1 |

  - The Fable 5 error wasn't in the previous entry. Fable 5.1 keeps 0.25 through its own entry.
  - The other entries already matched, including both Haiku 5.5 tiers.
- Tests: `test_default_prices_match_the_published_ones` checks every table entry by full model id, except Haiku 5.5, which has its own test (it replaces the Sonnet 5.5 test and covers the same cases). The four corrected models failed before the change.
- Decisions: figures only, so no ADR.
- Not changed (owner to decide):
  - Models with no price still show none: Mythos 5.x, Haiku 4.5, and the retired Sonnet 4 and 4.5. Published: Mythos 5.2 8 / 10 / 0.20; Mythos 5.1 10 / 12.50 / 0.25; Mythos 5 10 / 12.50 / 1; Haiku 4.5 1 / 1.25 / 0.10.
  - Opus 4 and 4.1 match the `claude-opus-4` entry (5 / 6.25 / 0.50), but cost 15 / 18.75 / 1.50. Both are retired from the Claude API and remain only on some cloud platforms.
- Review: independent reviewer run. No must-fix. Its one should-fix is noted in the table's comment: the `claude-fable-5-2` prefix would also match a dated Fable 5 id (`claude-fable-5-2026…`). Anthropic's current ids for these models carry no date.
- make check: pass (718 tests; Tier 1 gate passed, baseline untouched)
- Next step: owner reviews the PR. Problems 2 and 3 of the previous entry are still open.
## 2026-12-22 — Opus and Sonnet 5.5/5.6 can write summaries (ADR 0026, Proposed)
- Fixes problem 3 of the previous entry. Started by the owner from the project's setup card.
- **Cause, confirmed** in `worker/client.structured` and in Anthropic's docs (links in the ADR): it sent `thinking: {"type": "disabled"}` to every model. Opus and Sonnet 5.5 and 5.6 (and every Fable and Mythos) answer that with a 400 at every effort, and the worker gives up on the exchange.
- Done:
  - `thinking: disabled` goes only to the models documented to accept it (`THINKING_CAN_BE_OFF`, whole ids, snapshot dates ignored). The default, Haiku 5.5, is on the list: its request is unchanged.
  - Other models, unknown ones included, get no `thinking` field, the same low effort, and 4,000 more `max_tokens`, since thinking counts toward that limit.
  - A reply stopped with `schema_enforcement_failed` (new on models after 5.5) is rejected, as the docs say to.
  - `PROMPT_VERSION` not raised, so summaries already written are kept.
  - README settings table; [ADR 0026](decisions/0026-summary-models-that-always-think.md).
- Tests (`tests/test_worker_client.py`), written first and seen failing: a summary written through a fake API that enforces the documented rules (400 on disabled thinking, thinking counted toward `max_tokens`) for Opus and Sonnet 5.5 and 5.6, Fable 5.2 and an unknown model; the models that can skip thinking still send `disabled` and the same `max_tokens`; the new stop reason.
- **Not checked against the real API** (needs a key):
  - that these models accept the new request, and how good their summaries are;
  - how much they think at low effort, so whether 4,000 tokens is enough and a call ends within the worker's 60-second timeout;
  - what it costs.
- Review: independent reviewer run. No must-fix. Done: the cost of a repeated timeout written into the ADR; a test case for every listed model; README says it's untried live. For the owner, if ADR 0026 is accepted: point ADR 0013 decision 4 ("thinking off") at it.
- make check: pass (718 tests; Tier 1 unchanged, baseline untouched). After the review only docs and four test cases changed; lint, types and that test file were rerun and pass (722 tests in all).
- Proposed follow-up (owner to decide): a live run of the worker with `LIBER_SUMMARY_MODEL=claude-sonnet-5-6`.
- Next step: owner reviews the PR and decides ADR 0026.

## 2026-12-22 — Request rows are saved in order (the flaky consult tests)
- Done: consult tests failed now and then on a busy machine, also in CI (#41, a README-only change). **The cause was in the product code, not the tests.**
  - Each `requests` row is saved by its own background task in its own thread, so a slow write could be overtaken by the next turn's and get the higher id.
  - Consults, `liber plan`, suggested plans, the chat list and the dashboard all take the highest id as a chat's latest request. In real use, a consult could answer from the turn before the last one. The tests hit it because their turns follow each other within milliseconds.
  - In the tests, the helper summarized the chat as it was one or two turns earlier, and making the plan then failed with "the summaries of messages 0-1 aren't written yet".
- Fix: `Store.add_request` saves one row at a time, first come, first served. Still in the background after the reply, so no client waits. A row's 5 s wait for a locked database now counts from when it was handed over, so queued rows don't each add 5 s at shutdown.
- Decision: order the writes, rather than sort by `created_at` in every place that looks for the latest request. One place to get right, and those queries stay as they are. No ADR.
- Limit, unchanged: the order is the one replies finish in. For requests that overlap, the last to finish counts as the latest.
- Tests: a slow write before the last turn (row order, and what a consult answers from); time spent queueing. The first two failed before the fix. No retries or longer waits were added, and the helper is unchanged.
- Measured with 8 busy loops on 4 cores:
  - quick 6-turn chats: 29 of 641 had rows out of order before, 0 of 635 after;
  - with the first turn's write slowed by 0.3 s: 18 consult tests fail before, all pass after;
  - `tests/test_consult.py`, 8 at a time: 1 of 48 runs failed before; 0 of 40 after (24 of them on the final code).
- Review: independent reviewer run. No must-fix; its should-fix (the wait at shutdown) is fixed above.
- make check: pass (708 tests; Tier 1 unchanged, baseline untouched)
- Next step: owner reviews the PR.

## 2026-12-22 — Fix: plans never took effect on Opus 4.8 and Sonnet 5
- Done, as the owner asked (before building ADR 0025). Claude Code ends these models' requests with a `system` message, and Liber judged a request by its last message.
  - `validate.last_turn` finds the last user or assistant message, looking past `system` messages at the end. `policy.at_clean_turn_boundary` (can a plan take effect here?) and `validate.in_flight_tool_loop_start` (is a tool loop in progress?) both use it.
  - The activation point (ADR 0012) is now the user's message, not a `system` message after it. If a client ever drops or rewrites that one, later reasoning is still kept.
  - The second function closes the hard rule 6 gap: the validator checks such a loop again, and `stale_thinking_point` keeps its thinking.
- Decision: no new ADR. ADR 0004 A1's rule and its reason (no tool loop in flight) are unchanged; dated notes say what "latest message" means there, and where the activation point now stops in ADR 0012. ARCHITECTURE.md §6 says the same as the first.
- Tests: `tests/test_trailing_system_messages.py`; 16 of its 21 cases fail on the old code.
- Checked end to end, offline: Claude Code 2.1.356 → `liber serve` → the fake API that rejects thinking whose history changed. Opus 4.8 and Sonnet 5, 6 turns each: the plan took effect on the next turn, stayed through the tool loops, and undo worked. Every request got a 200, no thinking mismatched, one session per chat.
- Not checked: the real API.
- **What this changes for users on these models:** plans that were stuck start working.
  - One already requested (`liber plan apply`, the dashboard, an accepted suggestion, an undo) takes effect on the next new turn.
  - One left pending takes effect by itself after 5 idle minutes, as §6 says and as it already did on other models. So does one past the threshold, if `threshold_auto_apply` is on.
- Review: independent reviewer run, no must-fix. Its should-fix items are done: the activation point above, tests for the idle break point and for server tools, and the note for users.
- Open (found by the reviewer, older than this change, owner to decide): if the API pauses one of its own tools (`server_tool_use`) inside a client tool loop, no loop is recognised, so a request that doesn't continue from the plan could lose that turn's thinking.
- The consult tests sometimes failed when the machine was busy. This entry first blamed the test helper; the cause was in Liber (rows saved out of order), and #44 fixed it ("Request rows are saved in order", above).
- Next step: build ADR 0025 (accepted).

## 2026-12-22 — ADR 0025 built: the client's setup survives a summary
- Done: [ADR 0025](decisions/0025-keep-client-setup-through-a-summary.md), on top of the branch `fix/turn-ends-in-system-message` (#38), which it needs and which wasn't merged yet.
  - `model/setup.py` (new) says which blocks are setup: whole `<system-reminder>` blocks in a user message that opens a turn, and system messages. The answer is stored in the new nullable column `items.setup` when a message is recorded.
  - `Operation.setup_item_ids` lists what a summary keeps, chosen by `liber plan create` (`commands.setup_to_keep`). `plan/apply.py` copies those blocks from the request: reminders in front of each frozen block, system text in one system message after the first live user message.
  - Old rows are filled in by the background write that logs a request (`chain.fill_setup`). Until then `create` refuses a summary and says to send a message.
  - Old versions (`None`) render as before; the next summary restores what they lost, once.
  - `validate.in_flight_tool_loop_start` now starts after the turn's opening system messages. Two expected values in `tests/test_trailing_system_messages.py` changed for that (7 to 8).
  - The kept setup is in every estimate, and shown with its size by `plan show`, suggestions and the dashboard.
  - Tier 1's standard plans keep setup too. Its numbers stay within tolerance; the baseline is untouched.
- Decisions: small ones the ADR left open are listed at its end ("Notes from building it"). No new ADR.
- Tests: `tests/test_keep_setup.py`, made-up chats only.
- Review: independent reviewer run, no hard-rule violation. Fixed, with tests: deleting one system message also dropped CLAUDE.md from the kept setup; a CLAUDE.md quoting a lone closing tag wasn't kept; missing tests for the newest setting, a setting alone, and a token count on the live turn. Filling in old rows now only looks at the messages that need it. Not changed: `cache_control` on a whole system message counts as an unknown field (the API docs don't list it).
- make check: pass (Tier 1 gate passed, baseline untouched)
- Next step: owner reviews and merges #37, #38, then this. Then the two live requests before a release, if wanted.
- **Not checked against the real API:**
  - a merged system message, and one holding text next to a `tool_addition` block (one live request each before release, as the ADR says);
  - adding and withdrawing the same tool in one message;
  - whether tools already loaded stay loaded after a summary;
  - interactive Claude Code, or a real Claude Code run with this code (the prototype in the ADR was checked against recordings; this build only against made-up chats);
  - whether answers improve.

## 2026-12-25 — #38 made ready for `main`; old token counts no longer pile up in the kept setup
- Done, as the owner asked:
  - Merged `main` into `fix/turn-ends-in-system-message`. Only this file conflicted. #38 still pointed at #37's branch, which is merged, so it now targets `main`. #43 (the ADR 0025 build) had been merged into this branch, so #38 carries both changes.
  - **Fix: the kept setup collected every old token count.** `model/setup.py` only knew the bare form. Claude Code also wraps the count in `<system-reminder>` tags: in a system message on Sonnet 5, and in the user message on Haiku 4.5 and Opus 4.7, where the whole setup is reminders. Both are left out now (a note in ADR 0025 says so). The made-up chats in the tests couldn't show this.
  - **Fix: `liber purge --session` and recall failed on an older database** until the new `liber serve` had started once (`no such column: items.setup`; found by the reviewer). Both only read, so they now leave that column out.
- Checked end to end, offline: Claude Code 2.1.358 → `liber serve` → a fake API that rejects thinking whose history changed, and system messages where the documented rules don't allow them. 7 chats, 106 requests, all accepted, no thinking mismatched.
  - Opus 4.8, Opus 5.6, Sonnet 5 and Haiku 4.5, 8 turns each with two summaries and an undo: the project's and the user's CLAUDE.md, a rule added mid-chat and the environment were in every request; so was the effort setting on Opus 5.6.
  - A chat summarized on `main` and then upgraded gets its CLAUDE.md back with its next summary.
  - **Haiku 5.5 had the stuck-plan bug too:** on `main`, a plan never took effect there either.
- **Owner to decide: a plan still pending from before this change takes effect without CLAUDE.md.** ADR 0025 says versions made before it render as they did, so that is what was accepted, but on the models where plans were stuck it now happens on the next new turn. A pending plan can't be cancelled (undo needs one in effect). The way back works, checked on Opus 4.8 and Haiku 5.5: undo once it has taken effect, then make the plan again.
  - Proposed: don't let a version made before ADR 0025 take effect if it never has; say why in `edit_skipped` and ask for a new plan. Nothing was sent with it yet, so no bytes have to stay the same.
- Tests: the wrapped counts in both places, a chat whose setup is all reminders, and purge and recall on a database without the column. All but the all-reminders chat were seen failing first.
- Review: independent reviewer run on the whole combined change (the two halves had only been reviewed apart). No must-fix; its should-fix items are done: purge and recall, the all-reminders test, §4's wording. Also done: stricter matching of the wrapped counts, clearer names, and a note in ADR 0025 that recall does keep CLAUDE.md's original. Not changed: a chat with rows from an abandoned branch is looked at again on every request, which is cheap and in the background.
- Not checked: the real API; interactive Claude Code; whether answers improve.
- make check: all its parts pass, run side by side: format, lint, types, 817 tests, Tier 1 gate (baseline untouched).
- Next step: owner reviews and merges #38. Before a release, the two live requests ADR 0025 asks for.

## 2026-12-25 — The live check covers ADR 0025's two requests; it still has to be run
- The owner asked to run the live checks. A cloud session can't: it has no API key, and a saved network secret doesn't work for Anthropic's own hosts. So `liber/evals/live.py`, the script the owner ran on 2026-11-06, now makes both requests from the owner's computer.
- Done:
  - The chat is laid out like Claude Code's: a rule in a `<system-reminder>`, a system message with an effort setting, and one with **text next to a `tool_addition` block**. The first turn after the summary has a system message of its own, so Liber has to send a **merged system message**.
  - New checks: Liber sent the rule and exactly the merged message ADR 0025 describes; the API accepted it; the rule is still followed; a tool that only the kept `tool_addition` block makes available can still be called; the chat got to its end.
  - Whatever stops the chat, the report still prints, with the API's own words for a rejected request. A busy API (429, 5xx) no longer counts as a rejection.
  - It uses Sonnet 5.6 by default: the 5.6 models reject thinking whose history changed on every account, so they're the strictest test. Same price as Sonnet 5.5.
  - It asks for the key when `ANTHROPIC_API_KEY` isn't set, so the key needn't be in a command. The key isn't printed or saved.
- To run it: `uv run python -m liber.evals.live`. About 10 cents (an estimate from the request sizes), 25 at most.
- Checked offline only: the whole script, against a stand-in API that applies the documented rules for system messages, tool changes and thinking. Seven situations: all accepted; either request refused; busy once; busy at the end; connection lost mid-reply; last tool result refused. The report was right each time.
- **A chat gets stuck if the API rejects its compacted request.** Seen with the stand-in: Liber passes the 400 on, and every later message fails the same way until `liber plan undo`. What Liber should do then has since been decided: ADR 0027, see the next entry (accepted, not built yet).
- Tests: 14 more, offline. Each new check was seen failing first.
- Review: independent reviewer run twice, no hard-rule violation. Fixed: the rule check could pass with the reminder lost; the token count could go to the owner's own running Liber (`ANTHROPIC_BASE_URL`); a lost connection or an odd character lost the report; the effort setting wasn't checked; a chat cut off at its last request could still pass.
- make check: all its parts pass, run side by side: format, lint, types, 831 tests, Tier 1 gate (baseline untouched).
- **Not checked: the real API.** Adding and withdrawing one tool in the same message isn't in the script either.
- Next step: owner runs it. The result then goes here and into ADR 0025's "Not verified".

## 2026-12-25 — ADR 0027 drafted: go back when the API rejects a plan
- Done: [ADR 0027](decisions/0027-go-back-when-the-api-rejects-a-plan.md) drafted, as the owner asked. No code changed.
- **Owner decision (2026-12-25): ADR 0027 accepted** as written. So Liber makes no second call of its own, and hard rule 4 stays without an exception.
- Proposed: a plan version is on trial from the moment it takes effect until the API accepts a request that used it. If the API answers with a 400 instead, Liber puts back exactly what was in effect before, then passes the answer on with `x-should-retry: true`, so the client tries again by itself. Liber makes no extra call, so no hard rule changes.
- What the check showed (offline: Claude Code 2.1.358 and the Python SDK through `liber serve`, against a stand-in API with made-up errors):
  - Today a rejected plan leaves the chat stuck until `liber plan undo`. For some errors Claude Code rewrites its request instead; the plan is then never used again, while `plan show` still lists it as applied.
  - `undo` isn't free: it leaves out all reasoning so far, and the prompt cache starts over. So the ADR doesn't simply run it.
  - In a throwaway copy with the proposal, the SDK and Claude Code (Opus 5.6 and Haiku 4.5) went on without an error. `claude -p` was tried with all three errors on Opus 5.6 and two on Haiku 4.5, the interactive screen with two of the three. Every earlier message was unchanged, except after an error about reasoning: Claude Code then drops its earlier reasoning by itself.
- Review: independent reviewer run twice, on the first draft and on the rewritten rules. It confirmed the claims about today's behaviour and the numbers. The gaps it found are closed, or named in the ADR:
  - which requests count (a fallback doesn't, Claude Code's recap does);
  - a lost database write or two requests at once could have made Liber go back past a reply, which would have left the chat worse off than today;
  - what happens to an undo or a new plan made in the meantime, and to the version before it.
- The final rules were tried in the throwaway copy: 25 made-up sequences and the real clients. One more gap came up there: after a failed request, Claude Code sends that message again as one with the next, so Liber must look for a reply and not for the same request.
- Not checked: the real API and its error texts, and other clients.
- Open issue / proposed follow-up (owner to decide): **a plan that takes effect on Claude Code's recap costs the chat its earlier reasoning.** The recap after a break is the whole chat plus a prompt (ADR 0018), so a waiting plan can take effect on it. The next real message no longer matches that point, so Liber leaves out all earlier reasoning on every later message, until another plan takes effect. Nothing is rejected and no text is lost. Seen on `main` in an offline replay with a made-up recap: 0 reasoning blocks in each of the next six messages, instead of 0, 1, 2, 3, 4 and 5. A fix changes ADR 0012's rule for which reasoning is stale, so it needs its own ADR.
- make check: all its parts pass, run side by side: format, lint, types, 817 tests, Tier 1 gate (baseline untouched).
- Next step: building ADR 0027, as its own PR (not started). Option 4 (Liber sends the original request itself) would also cover clients that never try again; it can be added later, but needs an exception to hard rule 4. Still the owner's to decide: the recap follow-up above.

## 2026-12-25 — Fix: one unusable summary reply no longer blocks a chat
- Found in the owner's Tier 2 run: `worker_gave_up error=ModelReplyRejected what=summary`. The summary model answered with something Liber couldn't use, and the worker gave up on that exchange until a restart. In Tier 2 that can cost a repeat every condition that uses Liber; in a real chat, no summary can cover that exchange until Liber restarts.
- Done, as the owner asked ([ADR 0028](decisions/0028-ask-again-after-an-unusable-summary.md)):
  - **Owner decision (2026-12-25): ADR 0028 accepted** as written.
  - **Asked for once more.** A reply that is cut off, isn't JSON, or has the wrong shape or an empty field is asked for again, right away. After a second one the worker gives up until a restart, as before. A refusal isn't asked for again. Retries for outages are unchanged and counted apart.
  - **The log says why:** `worker_retry` and `worker_gave_up` carry a `reason`, such as `stop_reason max_tokens`. For errors that aren't Liber's own, only the name is logged, because their messages can quote the conversation.
- Checked end to end, offline: the Tier 2 command against a stand-in API. One bad reply: every condition gets its verdict. An exchange that always fails: two calls, then given up. A refusal: one call.
- Tests: 11 more, and four older ones adjusted. Each new behaviour was seen failing first.
- Review: independent reviewer run, no must-fix. Its should-fix is done: mixed sequences of bad replies and outages are now tested. So are its smaller points: the reasons for empty fields are tested, and the wording is more exact.
- make check: all its parts pass, run side by side: format, lint, types, 828 tests, Tier 1 gate (baseline untouched).
- **Not known: why the reply was unusable.** The old log didn't say; the next run's will. It's rare: none of the 56 repeats in the two saved runs lost a summary. If it was cut off, that probably isn't for lack of room: the longest of their 168 summaries has 113 words.
- Next step: the owner's Tier 2 results. A task that lost a repeat to a missing summary can be rerun alone.

## 2026-12-26 — Tier 2 run of 2026-12-25: what it shows, and fixes to how it's measured
- The owner sent the run's results (Sonnet 5.6, seven tasks, 3 repeats) with an analysis of them. Checked against the raw data: the analysis's numbers are right, and two of its warnings are problems in the harness.
- **What the run shows,** on the six tasks without rereads:

  | | Right answers | Input tokens per run |
  |---|---|---|
  | A: full context | 15 of 15, and 3 that never came | 8,899 (the 15 answered) |
  | B: Liber | 11 of 18 | 2,367 |
  | C: Liber with notes | 12 of 18 | 2,692 |
  | D: client compaction | 12 of 18 | 6,882 |
  | E: pins (two tasks) | 6 of 6 | 3,545 |
  | F: recall (two tasks) | 6 of 6 | 4,845 |

  - Liber with notes did as well as the client's own compaction, on about 60% fewer tokens.
  - `obscure_setting_in_big_config`: every summary lost the value (B, C and D: 0 of 3). Pins and recall got it back (3 of 3 each).
  - No binding errors in 105 requests edited by Liber.
  - It's a small sample: one more right answer moves a task by 33 points.
- **What was wrong with the measuring,** fixed as [ADR 0029](decisions/0029-tier2-missing-answers-and-full-cost.md):
  - **Owner decision (2026-12-27): ADR 0029 accepted** as written.
  - Full context's answers on `derived_pool_load` were blank in all three runs, and graded as wrong. Most likely the API declined the question, which asked for "your reasoning". This was a mistake in the harness from the start: it also graded one blank answer as wrong on 2026-11-10.
  - B and C had only one result of three on `code_reconstruction_reread`, because a summary was missing, and the page hardly said so.
  - The cost left out output tokens and Liber's summary calls.
- Done:
  - A declined, cut-off or blank answer has no verdict. The report lists missing results before any average, and averages say how many tasks they rest on.
  - Every call is priced. An estimate for this run: against client compaction little changes (B is about 66% cheaper in total either way), and against full context B's saving shrinks from 73% to 62%. ADR 0029 has the table, also with each task counted equally, which gives smaller savings.
  - The summary model's unusable replies are saved, so the next run shows why one fails.
  - `--only TASK` reruns chosen tasks. The pool question now asks for "the evidence behind them".
  - `evals/history/2026-12-25.json` is as the run saved it. Its `.md` is regenerated with the new rules and says so at the top.
- Checked end to end, offline: the real command against a stand-in API that declines the pool question and cuts a summary off twice, then a clean run with `--only`. In the 14 repeats where every condition finished, the costs match the stand-in's own log; in the other 4, the conditions that didn't finish have none.
- Review: independent reviewer run, no must-fix; its should-fix items are done. Missing answers to the second question are listed too, every column of an average says how many tasks it rests on, the page says why the judge gave no verdict, and the cost figures above say how they are averaged.
- make check: all its parts pass, run side by side: format, lint, types, 870 tests, Tier 1 gate (baseline untouched).
- **Not known:**
  - Whether the reworded question is still declined. If it is, the report now says so.
  - Why the summary failed. It was the same exchange both times (messages 0-5: read a file, write it back whole), so asking once more (ADR 0028, not in this run yet) may not be enough. A guess: with no code to offer, `keep_code` is still a required list of free text, and the summary model pastes the file into it until it hits its limit.
- **Proposed follow-ups (owner to decide):**
  - Rerun the two tasks with missing results.
  - If the saved replies confirm the guess, leave `keep_code` out of the request when there is no code to offer.
  - Measure cost with prompt caching, as real chats use it. Until then, no claim about money saved.
  - A condition with notes, pins and recall together. Liber can already make such a plan; no eval measures it.
  - More tasks, more of them with recall, and longer chats with several summaries, before any headline number.
  - Choosing pins automatically: new behaviour, so it needs an ADR. E's 100% is an upper bound, because its pins were chosen knowing the question.
- Next step: the owner reruns the two tasks. For the product: build ADR 0027 (accepted, not started).

## 2026-12-28 — ADR 0027 built: Liber goes back when the API rejects a plan
- Done, as the owner asked: [ADR 0027](decisions/0027-go-back-when-the-api-rejects-a-plan.md).
  - `plan/trial.py` (new): a version is on trial from when it takes effect until the API accepts it. `accept` and `go_back` act on the API's answer; `end_if_replied` finds a reply that shows the version was accepted, for when noting that failed.
  - `versions.promote` starts the trial and keeps the last accepted state, in five new nullable columns on `plans` (and `requests.plan_rejected` marks the rejected request). In an older database, a version already in effect counts as accepted.
  - `app.settle_trial` acts on the answer's status before the client gets the answer. After going back, the answer also says `x-should-retry: true`.
  - No suggestion and no automatic plan after a rejected plan, until another version takes effect. `liber plan show` and the dashboard say what happened, with the API's message; `liber serve` logs a warning.
- **Fix: the API's error message was always stored, and logged too,** also with `LIBER_RECORD_BODIES=false`. It can quote the conversation. ADR 0027 said it was left out, which was wrong. Outside the response body, an error is now recorded only by its type (a dated note in the ADR says so). The message of an error in the middle of a streamed reply is therefore no longer kept.
- Decisions: the small ones are in the ADR's notes from building it. No new ADR.
- **Found before the pull request, and fixed** (by the independent review in four rounds, and by random chats):
  - A reply could count as a sign although it was older than the version: a question was asked again with the new version, got no answer, and the client kept the old reply. The next rejection then left the chat stuck.
  - After going back, another branch of the chat could get stuck, if the user had gone on there during the trial.
  - A 400 could tell the client to try again though the same request would go out unchanged.
  - A very late answer for an older version could change which state Liber goes back to, or be logged as a rejection that took nothing back.
  - Older than this work: **a tool loop could lose its reasoning, or fail, when the version in effect changed on another branch.** A trial's end was one more way to get there. Now a loop goes on the way it began (`policy.RecentTurns`, in memory only). The first version of that rule had a fault of its own: a loop lost its summary if the client dropped a system message after the user's.
  - Older than this work: a plan made in the few milliseconds while a request is prepared. The request went out with a version that never took effect, and the chat could get stuck. Now it goes out with the version that is in effect.
  - Going back gave up if the database was locked for more than 0.1 seconds, so the user saw the error. Now it waits up to 5 seconds.
- Tests: `tests/test_going_back.py`, chats through the whole proxy against a stand-in API that checks reasoning as the real one does. Written first: 42 of the first 48 cases failed before the build, and 27 new ones before the fixes above. Then each rule was broken on purpose, one at a time (79 ways), and a test fails for every one.
- Random chats, offline, through the proxy: 1,126 on the final code, each with 16 random steps (plans, undos, forks, side requests, two requests at once, tool loops, system messages, overloads, lost database writes). No message failed without a reason of its own. In 845 of them the stand-in was stricter than the real API: it rejected any reasoning that didn't fit, even where Liber's opt-in asks the API to drop it. So this also holds for `between_tools`, where Liber can't ask.
- Checked end to end, offline, with made-up errors: Claude Code 2.1.358 → `liber serve` → the stand-in API. 11 chats on the command line and 3 on the interactive screen (Opus 5.6 and Haiku 4.5), and 2 with the Python SDK.
  - Every chat went on after the rejection, except where the message itself was the reason. Without an earlier plan, every later request was exactly what the client had sent. The SDK with retries turned off showed one error, as the ADR says.
  - On `main`, the same chats are stuck after a rejected plan: every later message fails.
- Cost: one database write (about 1.2 ms) before a version's first accepted answer is passed on. Nothing on other requests.
- Not checked: the real API and its error texts, and other clients.
- Idea for later, not started: undoing a version that got no answer could cost nothing. No reply was written with it, so Liber could put the kept state back, reasoning included. Now it costs what any undo costs (ADR 0012).

## 2026-12-28 — Plan for measuring cost with prompt caching (ADR 0030)
- Done, as the owner asked: [ADR 0030](decisions/0030-measure-cost-with-prompt-caching.md). Only the plan: no code, no paid runs.
- **Owner decision (2026-12-28): ADR 0030 accepted** as written.
  - Three steps: a calculator that follows the API's caching rules (offline); a check of it on the real API, run by the owner (about 40 requests, $2 to $2.50); then the owner's real chats, on their computer, numbers only.
- Found while planning (details in the ADR):
  - The same kind of plan can save or cost money. In scripted chats, Liber made the input 22% cheaper or 15% more expensive, depending on the chat and on how long the cache lives.
  - With a Claude subscription, Claude Code asks for a one-hour cache, through Liber too. Liber assumes five minutes: in the price of a plan, and in the rule that applies a waiting plan after a break.
  - On Opus 5.5 and 5.6, earlier reasoning is billed again on every request. Each token of it added 1.03 tokens to the next request's input (164 requests in tool loops), and it stayed after a new user message (39 of 39). This answers, from one chat's log, the question that the owner's choice of 2026-11-09 left open (don't count left-out reasoning as a saving yet).
- How it was checked: throwaway scripts, all offline. Scripted chats through the real request path, against a stand-in API that keeps a cache by the documented rules; Claude Code 2.1.358 with made-up logins; and sizes and times from the log of one long Claude Code chat. The ADR quotes totals from that chat, nothing else.
- Review: independent reviewer run on the plan. Fixed: step 2's pass rule was too loose to answer the question about frozen blocks; step 3 left out what it needs and what it assumes, and could have hidden chats where Liber causes a surprise; the extra output that uses up a saving is about 500 tokens per request, not 900.
- make check: all its parts pass, run side by side: format, lint, types, 970 tests, Tier 1 gate (baseline untouched).
- **Not known:** the ADR's three questions that only real requests can answer.
- **Proposed follow-ups (owner to decide):**
  - Use the cache lifetime that the client asks for (`ttl` on its cache markers), for the price of a plan and for the break after which a waiting plan applies. Until then, with a Claude subscription, set `LIBER_IDLE_APPLY_SECONDS=3600`.
  - The estimate says "per turn" but means "per request". Say so, or multiply by the chat's requests per turn.
  - Count left-out reasoning as a saving. The API reports its exact size with each reply (`usage.output_tokens_details.thinking_tokens`).
  - ADR 0009 decided against a cache marker after the frozen blocks, because the client's own markers cover caching. By the docs, they don't when a second plan is applied, and the estimate assumes they do. The amounts are small (about 1,700 tokens in the scripted chat), so this can wait for step 2.
- Next step: step 1 of ADR 0030, as its own PR (not started). The cache lifetime (first follow-up above) is best fixed before it; otherwise step 1 measures a rule that is about to change. That fix is still the owner's to decide.

## 2026-12-28 — Liber uses the cache lifetime that the client asks for (ADR 0031)
- Done, as the owner asked: [ADR 0031](decisions/0031-use-the-cache-lifetime-the-client-asks-for.md). Liber always assumed that a chat stays in the prompt cache for five minutes. Now it reads from each request whether the client asks for five minutes or one hour.
  - A waiting plan applies on its own only after a break longer than that: over an hour with a Claude subscription in Claude Code, over five minutes with an API key.
  - The price of applying a plan is for the cache the chat uses. `liber plan show`, `liber plan suggest` and the dashboard name the cache and the break.
  - A consult is priced by what the API says it wrote for how long.
- **Owner decision (2026-12-28): ADR 0031 accepted** as written.
- **Fixed with it: a break is counted from the chat's latest request on any branch.** Liber looked only at the branch that the new message continues. Claude Code's side requests (a recap, `/btw`, `/compact`) each end a branch of their own, so after two of them a plan could apply minutes after the chat was last used, with an API key too.
- **`LIBER_IDLE_APPLY_SECONDS` is now unset by default.** If you set it to 3600, as the entry above advised, you can remove it. Set, it still decides, for every chat.
- Where: `model/cache_lifetime.py` (new) reads the lifetime and follows the API's cache from one request to the next; `session/chain.py` and `session/store.py` keep it with each branch (one new nullable column, `branches.cache_seconds`) and find the chat's latest request (`last_use`); `plan/policy.py` has the break and its wording; `plan/cost.py` and `config.py` the price.
- Found on the way: one request alone doesn't say how long a chat is kept. In a one-hour chat, Claude Code's recap and `/compact` ask for five minutes. That's why Liber remembers the lifetime.
- Tests: `tests/test_cache_lifetime.py`, 77 cases, all offline. Each fix had failing tests first (33 of the first 67 cases failed before the break and the price were built). Then each rule was broken on purpose, one at a time (42 ways), and a test fails for every one.
- Random chats through Liber's request path, next to a cache that follows the documented rules, with a waiting plan in each (turns, tool calls, recaps, `/btw`, `/compact`, rewinds, breaks, changes of lifetime). On `main`, 71 of 218 plans applied while the chat was still cached. Now none of 524 did. This check found the branch problem.
- Checked end to end, offline: the interactive Claude Code 2.1.358 → `liber serve` → a stand-in API, with made-up logins. Each break was simulated by moving back the time the chat was last used. Every chat had a waiting plan:

  | Chat | Before (`main`) | Now |
  |---|---|---|
  | Subscription: a recap after 3 minutes, the user back 20 minutes later | plan applied | still waiting |
  | The same chat, after another break of 61 minutes | (already applied) | plan applied |
  | Subscription: `/compact` after 20 minutes | plan applied | still waiting |
  | API key: `/btw`, a recap 4 minutes later, the user back after 4 more | plan applied | still waiting |
  | API key: the user back after 6 minutes | plan applied | plan applied |

- Cost on the request path: about 0.2 ms, for one more read by index. Tier 1, seven runs each: 3.4 → 3.6 ms for the median request, 4.9 → 5.1 ms at the 95th percentile (the budget is 20 ms). Reading the markers takes about 0.1 ms in a chat with 1,500 content blocks.
- Review: independent reviewer run twice. Fixed: for a chat from before this change, a recap could fix the lifetime at five minutes; markers inside a tool result weren't read; two statements in the docs were too strong. Not changed: the button "Apply when the cache has expired" (the owner's wording, ADR 0020). With a setting shorter than the lifetime it isn't true, but the line under it says what happens.
- **Not verified on the real API:** that a request asking for five minutes renews a one-hour entry for another hour (the docs don't say). If it doesn't, a plan waits longer than it needs to.
- **Know this:** on a subscription, Claude Code compacts a chat of 200,000 tokens or more by itself after about an hour, if it's left open. That is just before the cache expires, so a plan waiting in that chat doesn't take effect. The README says what to do.
- **Proposed follow-ups (owner to decide):**
  - A consult copies the chat's cache markers. In a one-hour chat, the worker's key then pays 2 times the input price to write the whole chat, not 1.25 times. Consults could ask for five minutes instead.
  - The suggestion could say when Claude Code will compact the chat first (last point above).
- Next step: step 1 of ADR 0030 (the calculator), as its own PR (not started). The rule it was waiting for is fixed now. It's the owner's to start.

## 2026-12-29 — A calculator for cost with prompt caching (ADR 0030, step 1)
- Done, as the owner asked: `uv run python -m liber.evals.cost` says what six scripted chats cost with prompt caching, without Liber and with it. It needs no key, sends nothing, and takes about 1.5 minutes on four cores.
  - `liber/evals/prompt_cache.py`: the API's caching rules, from its docs. A request and its time go in; the tokens read, saved and not cached come out.
  - `liber/evals/cost.py`: plays each chat in ADR 0030's four ways, through Liber's real request path and worker, against a stand-in API. It adds up input and output at list prices, with Liber's summary calls and the client's own compactions.
- **Its numbers aren't in this entry on purpose.** ADR 0030 allows no published result before step 2 has checked the rules, and this repo is public. The command prints them.
- Decisions:
  - **The client's own compaction includes what Claude Code does in a long break.** With the one-hour cache, it compacts a chat of 200,000 tokens or more after about an hour, if it's left open. ADR 0030 names only the limit of 367,000 tokens. But this is Claude Code's default, and without it Liber would look better than it is in most cases. `--closed-in-breaks` leaves it out.
  - **A suggestion is accepted as soon as there is one.** That's the plain reading of the ADR, and not the best moment for the user (first follow-up below).
  - "Several days" is there twice. After a long day the chat is past those 200,000 tokens, after a short one it isn't, and that decides who shortens it at night: Claude Code or Liber.
  - Sizes and times are assumptions, and the report lists them. Other sizes moved a result by up to 6.5 points (tried: reasoning and answers 10% longer and shorter, a system prompt of 11,000 tokens instead of 40,000, a summary by Claude Code of half and twice the size). "Cheaper" never turned into "dearer" or the other way round. Still, results that are a few points apart are as good as equal.
- How it was checked, besides 91 tests (throwaway scripts, all offline):
  - The two chats of ADR 0030 again, with the old throwaway cache and the new one side by side: they agree on each of 960 requests, and give the ADR's eight amounts.
  - More than 180,000 random requests, against a second version of the caching rules that compares whole texts instead of hashes: no difference.
  - The 24 bills without Liber, worked out again from sizes and times alone: no difference. In the 24 with Liber, every request reads what the one before it left, or a plan, a compaction or a break explains why not.
  - "Extra reasoning", in eight cases where the model really reasons that much more after the first plan: after breaks, the saving is gone to the cent. Past the threshold, 5% to 29% of it is left, because the plans come sooner.
  - Each rule in both files was broken on purpose, one at a time (110 ways). A test fails for all but one, which changes no bill.
- Review: independent reviewer run. Fixed: this entry had the numbers in it, and said that sizes hardly matter; the report didn't list what it assumes; "extra output" was right only for reasoning; a note about the summaries' cost could be wrong; no test had both a plan and the client's compaction.
- **Not verified:** anything on the real API. That's step 2. Until then, the report also says what a chat would cost more if a plan makes the system prompt and the tools be saved again (the ADR's question 1).
- **Proposed follow-ups (owner to decide):**
  - **A waiting plan doesn't grow.** While it waits for a break, there are no new suggestions, so what has become old since then stays in the chat. Accepted right before each break, the same button costs less than accepted as soon as possible, in all five cases where such a plan took effect. Liber could offer the newer, larger plan while the old one waits, or extend it when the break comes. This needs an ADR.
  - With the one-hour cache, the suggestion could say when Claude Code will compact the chat first (already proposed on 2026-12-28).
- make check: all its parts pass, run side by side: format, lint, types, 1,152 tests, Tier 1 gate (baseline untouched).
- Next step: step 2 of ADR 0030 (`--live`: about 40 real requests, $2 to $2.50, run by the owner), as its own PR (not started). It's the owner's to start.

## 2026-12-29 — `make check` passes on Windows
- Done, for the owner's PC, where `make check` failed and the Stop hook blocked the session: three tests compare Unix permission bits (`0o600`, `0o700`), and Windows has none. Only tests changed.
  - `needs_unix_permissions` (`tests/helpers.py`) skips a test where there are no such bits. Two tests have it: the data folder's (`tests/test_proxy.py`) and a new one for the blob store (`tests/test_blobs.py`).
  - The blob store's permission checks were part of two tests about other things. Now they have a test of their own, so the rest of those two still runs on Windows.
- On Linux, and so in CI, every permission check still runs, after the same writes as before: a new blob, a damaged one that is rewritten, and an intact one.
- **Found on the way (not fixed): with an older Python, Liber doesn't make its data folder private on Windows.** By Python's docs, `mkdir(mode=0o700)` does that there only since 3.11.10 (on 3.12, since 3.12.4). On the owner's PC, the project uses 3.11.9, so a new folder gets the access list of the folder it's in. Checked there: 3.11.9 doesn't make it private, 3.13.12 and 3.14.3 do, and none of them changes a folder that already exists.
  - `~/.liber` is private anyway, because the user's profile folder is. On that PC, only the owner, SYSTEM and administrators can open it.
  - With `LIBER_DATA_DIR` outside the profile, it may not be. On that PC, every signed-in user can change what's in a new folder directly under `C:\`.
- **Proposed follow-up (owner to decide):** use a newer 3.11 on Windows (uv has 3.11.18), and say in the README's Privacy section that a data folder made before that is only as private as the folder it's in.
- Review: independent reviewer run, and a second agent checked the claims. No must-fix. Fixed: this entry first said that the mode has no effect on Windows with any Python, and the moved checks ran after one write only.
- make check: all its parts pass on Windows, run side by side: format, lint, types, 1,151 tests (2 skipped), Tier 1 gate (baseline untouched).
- Next step: unchanged, step 2 of ADR 0030.

## 2026-12-30 — The paid check of the cost calculator is built (ADR 0030, step 2). The owner has to run it
- Done, as the owner asked: `uv run python -m liber.evals.cost --live` compares the calculator's caching rules with the real API. **It hasn't been run yet**, so nothing is confirmed, and the calculator's numbers still can't be published.
  - `liber/evals/cost_check.py` (new): a chat about a made-up log grows to about 60,000 tokens. From there it goes on twice with the same questions: 12 requests without Liber, and 12 through Liber with two plans. With the 16 before that, it's 40 requests.
  - For each request, the API counts the tokens (free), the calculator says how many will be read from the cache and how many saved in it, and the API's `usage` says what was charged for.
  - The report says whether it passed, answers the ADR's questions 1 and 2, and lists every request. If something is off, it says whether that's a caching rule or the token count.
- Decisions:
  - The calculator now takes the API's own counts (`PromptCache.send(counted=...)`). It only needs the sizes at the cache markers, so one count per request is enough, and two for the system prompt.
  - The model reads the log page by page with a tool, and each page names the next one. That makes many small requests, like a real chat's, and the model can't take a shortcut.
  - Liber's summaries come from the calculator's stand-in, not from a model. What they say makes no difference to the cache. Two pinned pages make the first plan's frozen block larger than 5,000 tokens, as the ADR asks.
  - It stops by itself at $3 on Opus 5.6, and in proportion on other models. Without a working cache, the whole run would cost more than three times that.
  - **A paid request whose answer gets lost isn't sent again.** The API may have done the work, and the second try would find the first one in the cache. That would look as if a caching rule were different. The check stops instead, and says that the request may have been billed. Rate limits and overloads are still tried again. (`never_twice` in `tier2_api.py`; Tier 2 retries as before.)
  - Before the first paid request, the API counts one request with the setting that Liber adds with a plan. If it refuses the setting, that shows before it costs money, not after 28 requests.
  - A request that is off doesn't stop the run: the ones that answer the two questions come last.
  - Two runs within an hour don't find each other's text in the cache: the tool's description, which comes first in every request, is different in each run.
- How it was checked, all offline (nothing was sent to the API):
  - Tests against a fake API (43 cases). If it follows the documented rules, the check passes. If it breaks a rule (five ways) or counts wrong, the check doesn't pass, and the report names the requests.
  - The real command over HTTP, against a second stand-in: other token sizes, and the second version of the caching rules from step 1. Also with server errors, an overload, a connection that breaks, a refused setting, Ctrl+C and Sonnet 5.6.
  - 250 runs with random token sizes, replies and amounts of reasoning, and with a changed rule in about half of them: 232 ended as they should, and 18 reached the limit. That happens if the model reasons about 1,500 tokens or more per request. Asking for the next page should take far less.
  - Each rule in the new code was broken on purpose, one at a time (128 ways). A test fails for each, except for one line that only guards against a race.
  - The calculator's own report is the same as before, byte for byte.
- Review: independent reviewer run. Fixed: a request that was sent twice after a network error looked like a wrong caching rule; the setting was first tried after 28 paid requests; the report was lost if it couldn't be saved; a request without a usable answer wasn't mentioned; the table left out the totals, and a test would have passed with "calculated" and "charged" swapped; "not covered" was too short. Not done: stopping as soon as a request is off (see above).
- **Not covered by the check:** entries that expire, markers for five minutes, how far back a marker looks, the shortest text that is saved, and that each model has a cache of its own. The calculator still has these from the docs alone.
- **Not verified:** that the real API takes these requests, and what a run costs. The amounts in the README are the ADR's estimate.
- make check: all its parts pass, run side by side: format, lint, types, 1,204 tests, Tier 1 gate (baseline untouched).
- Next step: the owner runs it and shares the report (`evals/results/cost-check-*.md`). If it passed, the two answers go into the docs, and the notes that say "don't quote these numbers yet" can go. If not, the calculator is corrected first. Step 3 of the ADR (the owner's real chats) is the owner's to start.

## 2026-12-30 — Plan for a larger quality test (ADR 0032)
- Done: the owner sent a proposal for a larger evaluation (summary model and strategy compared in a 2 × 3 table, 40 tasks, a reliability suite, 1,735 runs) and asked for an ADR and a plan before anything is paid for. That's [ADR 0032](decisions/0032-a-larger-quality-test.md). **Nothing is built, and nothing was sent to the API.**
- **Owner decision (2026-12-30): ADR 0032 accepted** as written.
- What checking the proposal showed (all offline: the results of the past runs, simulations, and the API's docs):
  - Today's seven tasks can't tell Liber with notes from the simulated client's compaction: in the last two runs both scored the same on all seven. Repeats add almost nothing: in 114 of 120 cases they all agreed (blank answers left out).
  - Most of the proposal is right and is taken over. What changes: one run per task instead of two to five, Liber's default settings in the main comparison with a result of its own for notes, four kinds of comparison reported apart instead of one average, the API's own compaction as the opponent instead of our one-paragraph prompt, and no judge. That's 390 to 498 runs for about $105 to $135, where the proposal would cost about $475.
  - Three reliability tests are missing: a call of the worker that really times out, five compactions in a row, and that a restart doesn't change the bytes sent. Liber already does the right thing in all three (tried with throwaway tests).
- **Liber's default lost something that notes kept:** in the last two runs it passed the calculation in `derived_pool_load` in 2 of 6 cases, and in 6 of 6 with notes, like the simulated client. One task proves little. The pilot would show more, and then the owner can decide whether notes should be on by default.
- **Found on the way (not fixed): Liber's summary model sees only part of a long exchange.** It gets at most 60,000 characters of one exchange and writes at most 1,200 (plus code from the replies, and notes if they're on). Every entry gets the same share, and short entries such as tool calls leave most of theirs unused. So with 10 tool results of 8,000 characters it sees 36% of the lines, with 20 it's 18%, and with 60 it's 5%. Claude Code's exchanges can be that long. The limit is ADR 0013's; that it leaves out this much wasn't written down, and no test has such a chat.
- An independent reviewer read it twice and found six serious problems. Each led to a change. Two examples: notes were part of every main result although they're off by default, and the last step compared Haiku with Sonnet.
- **Not verified:** everything about the API's compaction comes from its docs. The prices rest on assumed sizes. The first run (about $5) checks both.
- **Proposed follow-ups (owner to decide):**
  - ADR 0026 (summary models that always think) is still Proposed, and two of the seven conditions rely on it.
  - Long exchanges, a small fix: let long entries use the room that short ones leave. The summary model would see about twice as much within the same limit (calculated, not built).
  - Long exchanges, the larger one: summarize them in parts. It needs an ADR of its own.
  - The run of 2026-12-28 isn't in `evals/history/`; the owner has the files.
- Next step: step 1 of ADR 0032 (the three missing reliability tests), as its own PR (not started). It's the owner's to start. Still open: the owner's run of the paid check (ADR 0030, step 2) and the decision on ADR 0026.

## 2026-12-31 — The three missing reliability tests (ADR 0032, step 1)
- Done, as the owner asked: the three cases that ADR 0032 found without a test have one now, in `tests/test_reliability.py` (new, 5 test cases, about 2 seconds). Liber already did the right thing in all three, so **nothing in `liber/` changed**.
  - **A call of the worker that times out.** The worker's real calls go to a server on the same machine that takes them and never answers. After the time limit, a call counts as an outage: it's worth another try, and it was sent only once. While a call waits, the chat goes on unchanged, and Liber stops without waiting for the answer.
  - **Five compactions in a row.** After each one, every exchange is there once, in full or as a block with its own summary. The client's setup is there once (reminders and system messages), and so is the reasoning written since the compaction. A compaction only adds: everything up to the end of the summary before it stays the same, byte for byte.
  - **A restart.** The same chat runs twice, once with a restart before each of its 12 steps, and the API gets the same requests, headers included. On the way, a plan waits, takes effect, gets no answer, is rejected and is undone, and one restart falls in the middle of a tool loop. Liber either stops properly or is just gone, as if it had been killed.
- How it was checked, all offline:
  - Liber was broken on purpose in 23 ways, one at a time, in copies of the project. The new tests catch all 23. The 1,204 existing tests miss 12 of them. Two examples: only the newest four summaries are sent, and after a restart Liber no longer knows which reasoning is out of date.
  - The same chat through the real program. `liber serve` was killed (SIGKILL) before each step, and in another run during each of the 11 requests, after the API had it and before the client got the answer. The API got the same requests in both, also when the client sent a cut-off request again.
  - Also on Python 3.11.9 (the owner's version, but on Linux) and 3.13, and twelve times at once on a busy computer.
- Review: independent reviewer run, twice. It broke Liber in more ways, and the first version of the tests missed some of them. Fixed:
  - If Liber hung forever while stopping, the test passed. `asyncio.timeout` cancels, and `running()` in `worker/run.py` ignores being cancelled while it waits for the worker, so the time limit's error got lost. The test now asks the limit itself (`expired()`).
  - Empty summaries passed, and so did a summary that is there twice. So did a restart that loses the beta header, because only the bodies were compared. The setup in the user's messages wasn't checked.
  - The known exception below was described too narrowly.
  - Not done: a tighter limit than 10 seconds for "doesn't wait" (the call itself could take 60), because a slow computer would then fail for no reason.
- Found on the way, and fine as it is: a kill right after an answer can lose Liber's record of that request (its tokens, and the saved copy of the request and the reply). Liber writes it in the background, so that no request waits for it. With automatic plans off (the default), nothing that's sent for the chat depends on it; with them on, the next plan can come a request later. The dashboard, and another chat that consults this one, miss that turn until the next one.
- **Not covered:**
  - The one known exception: during a tool loop, another branch of the chat changes what is in effect (a version takes effect there, or the API accepts or rejects one), and Liber restarts before the loop ends (ADR 0027).
  - What only a new process changes, because the tests restart Liber within the same one. The check with the real program covers that, but it isn't part of the suite.
  - A power cut, which can cost the database its last few writes (ADR 0003).
  - Not run on Windows yet.
- `tests/test_going_back.py`: `proxied` can take a model for the worker, `Chat.make_plan` makes a plan without applying it, and `Sent` also keeps the headers.
- make check: all its parts pass, run side by side: format, lint, types, 1,209 tests, Tier 1 gate (baseline untouched).
- Next step: step 2 of ADR 0032 (templates for the test chats: the format, the checks, the first two), as its own PR. It's the owner's to start. Still open for the owner: the run of the paid check (ADR 0030, step 2), and the decisions on ADR 0026 and ADR 0033 (its own pull request).

## 2026-12-30 — ADR 0033: what Liber's summaries lose
- Done, as the owner asked, after their Tier 2 run of 2026-12-30: [ADR 0033](decisions/0033-what-a-summary-must-keep.md). **Nothing is built.**
- **Owner decision (2026-12-31): ADR 0033 accepted** as written.
- What the runs show (all saved ones, read again and counted):
  - **Summaries lose what "it" means.** The summary model sees one exchange only. After "Done, I rotated it", none of December's 21 summaries says what was rotated, and 13 guess wrong. In 14 of 42 answers, the model then corrected its own note for no reason. All 14 passed, so no score shows it.
  - **Summaries lose figures that an answer rests on.** The pool summary lost the request rate in 19 of 42 repeats. Without notes, that decided every result.
- A trial with 24 made-up exchanges (Haiku 5.5 as a subagent, not the worker's real call): with what was said just before and a field of its own, "it" was named in 24 of 24 summaries (12 exchanges, twice), with today's prompt in 0 of 18. The lost figures didn't show up in the trial, so what helps there isn't known yet. The exchanges, checks and answers are in `evals/results/adr-0033-trial/` on the owner's computer (git-ignored).
- Proposed: first a check of the summary prompts for about 10 cents a run, then what "it" means, then the figures. Each is its own pull request.
- **Found on the way (not fixed), about Tier 2's tasks:**
  - `dead_end_debugging` no longer tests the notes. On Sonnet 5.6, the exchange that rules out the database comes back without reasoning text. So none of the 21 December repeats has a note about it (24 of 24 on Sonnet 5.5). The harness only checks that some exchange has such text.
  - `derived_pool_load` has no upper bound. The full context gave no answer in all 21 December repeats, also with the question as reworded for ADR 0029.
  - So neither shows what leaving out the reasoning costs.
  - The judge's verdicts hold up. Two agents graded the 146 December answers of these two tasks without seeing them, and agreed on 145. The one exception is `dead_end_debugging` C #3 of 2026-12-30: "no wait", without a figure, passed for B and failed for C. The rubric leaves that open.
  - `summary_has_evidence` was true for a summary that had lost the request rate, because "31 of 50" counts as evidence too. Without the markers for the result, it would match right and wrong in all 41 December cases.
- Review: the independent reviewer and a second agent read the first draft, and a third checked their 30 findings. 29 led to a change. The worst: a cut that would have dropped the list behind "the second one"; marks that a wrong name would have passed; a last test on the wrong chat model, where it couldn't fail; and a worker that would have written only one summary for the same words after two different things. A second reading found two small gaps, both closed.
- make check: all its parts pass, run side by side: format, lint, types, 1,207 tests on Windows (2 skipped), Tier 1 gate (baseline untouched). That includes the reliability tests of 2026-12-31, which hadn't run on Windows yet. Only docs changed.
- **Proposed follow-ups (owner to decide):**
  - One line in the rubric of `dead_end_debugging`, and the markers of `derived_pool_load`. Both are small.
- Next step: step 1 of ADR 0033 (the check of the summary prompts), as its own PR (not started). It's the owner's to start, and steps 1 to 3 come before ADR 0032's pilot. Still open for the owner: the run of the paid check (ADR 0030, step 2), and the decision on ADR 0026.

## 2026-12-31 — The paid check passed, so the cost calculator may be quoted (ADR 0030, step 2)
- Done, as the owner asked, after their run of `uv run python -m liber.evals.cost --live` on Opus 5.6: 40 requests, $1.54. **It passed.** What the calculator said about the cache was never more than 68 tokens off (500 were allowed). The report's sums were worked out again from its table, and they're right.
- **The two questions of ADR 0030:**
  - On Opus 5.6, the setting that Liber adds with a plan doesn't make the system prompt and the tools be saved again. Other models weren't checked.
  - A second plan does **not** read the first one's frozen block from the cache. Its 10,154 tokens were saved again, for $0.08.
- What changed:
  - [ADR 0030](decisions/0030-measure-cost-with-prompt-caching.md) has the result, and the calculator's tables for Opus 5.6.
  - The notes that said not to quote the numbers are gone (README, ARCHITECTURE.md §12, the calculator's report). In their place is how to quote them, and what the check was: one chat on Opus 5.6 with the one-hour cache, without breaks and without the client's own compaction. It covers nothing else.
  - The report's column for "if the setting resets the cache" is gone, with its function. The check has answered that for Opus 5.6.
  - ARCHITECTURE.md said that a further summary finds the earlier blocks in the cache (D8). It doesn't, and now it says so, and so do the comments that had repeated it. ADR 0009 has a note. Two more places there are right again: the cache marker of §5 was never built (ADR 0009), and what a whole chat costs is calculated, not measured (§7).
- **What the numbers say** is in ADR 0030, with the chats, the model, the cache and the date of the prices. In short, for these scripted chats on Opus 5.6 with the one-hour cache: if plans wait for a break, none takes effect in five of the six, and Liber only adds the cost of its summaries. Most of what it saves there against the client's own comes from plans applied while the cache is alive: by auto-apply (off by default), or with "Apply at the next turn" once the chat is past the threshold. Both cost the same, to the cent. (The calculator doesn't have the button; that was tried with a throwaway script.)
- **Found (not fixed):** `plan/cost.py` counts the earlier frozen blocks as cached when a further summary is applied. So `liber plan show`, the suggestions and the dashboard show too low a one-time cost for every further summary, and so for every suggestion after the first plan.
- **Proposed follow-ups (owner to decide):**
  - A cache marker at the end of the frozen blocks. ADR 0009 decided against it for two reasons: the client's own markers were thought to be enough, and a marker that isn't in every request would change the blocks' bytes (A2). With it, the estimate in `plan/cost.py` would be right for a further summary. Without it, the estimate has to change. The amounts are small: cents per plan.
  - Step 3 of ADR 0030: the owner's real chats. It's free and runs on the owner's computer.
- Review: two independent reviewers, one for the change and one for its numbers, and a third one that checked their 16 findings. 15 were right and led to a change, all of it in comments, docs, the report's text and the test for that text. The most important ones:
  - This entry said that most of what Liber saves with the one-hour cache needs auto-apply. That's wrong: the button does the same.
  - The rules for quoting left out the model, and "never one number alone". The model matters: for "a working day" with the one-hour cache, past the threshold, the calculator says +4% against the client's own on Fable 5.1, and -5% on Opus 5.6.
  - The limits named only the five-minute cache and breaks. The client's own compaction wasn't in the check either, and it's in every comparison with the client's own where the chat got long enough.
  - Five comments still said that the earlier blocks stay cached.
  - Then two new readers went over the corrected version, and a third one over what they found: 6 more small changes. One of them: "everything else rests on the docs" wasn't true for other models, because the docs don't say what Liber's setting does there.
- make check: all its parts pass, run side by side: format, lint, types, 1,206 tests on Windows (2 skipped), Tier 1 gate (baseline untouched).
- Next step: step 1 of ADR 0033 (the check of the summary prompts) and step 2 of ADR 0032 (templates for the test chats), each as its own PR, and the follow-ups above. All are the owner's to start. Still open for the owner: the decision on ADR 0026.

## 2027-01-02 — The first two test chats of the larger quality test (ADR 0032, step 2)
- Done, as the owner asked: the format of the test chats, the code that grades the answers, and the first two templates, all in `liber/evals/compare/` (new). It's offline and free. Nothing that runs in a session changed.
  - **`release_walkthrough`** (changes of mind; 21 short exchanges): user and model go through a project file by file before its release. On the way, the user says what changes, and some of it changes again later. The files only say what holds today, so reading them again gives an old answer. 12 questions, of which eight are drawn.
  - **`slow_service`** (dead ends; three exchanges with ten tool results each, and six short ones): 30 settings are tried to make a slow service faster. One helps in each part, one helps but makes requests fail, one crashes the service, and the rest do nothing or make it slower. 15 questions, for example to start one more try, with one new change among four old ones.
  - **Grading:** an answer is right, "don't know", or wrong. A wrong value that the chat has somewhere is counted apart from an invented one. Files that the model writes are only parsed, never run.
- **To read one:** `uv run python -m liber.evals.compare --show release_walkthrough` (or `slow_service`) prints the user's side, and each question with its right answer. `--seed 2` gives another chat, `--full` adds the files and the tools' results.
- Decisions:
  - That command isn't in the ADR. A template has about 150 or 230 lines of code, not the 50 that the ADR guessed, and the owner wants to read 48 to 60 of them. As a chat, one has 620 or 900 words.
  - In `slow_service`, the result stands at a random place in each report. Of a long tool result, Liber's summary model only gets the start: 35% here, or 23% if the model writes something before each call. Either way, it sees 3 in 10 of the results. With all results at the top the template would favour Liber, with all of them at the end the API's compaction.
  - The model writes its side of a chat freely. So it can skip a file, or repeat an old decision in the last two exchanges, which every compaction keeps. `unusable` finds the questions that this spoils, so that they aren't drawn.
  - The tests check the rules for every template in the list, each with four seeds. So a new template is tested as soon as it's in the list. Only for questions that ask for a file, it needs right and wrong samples.
- **Size and price:** about 47,000 and 67,000 tokens per chat, before the model writes anything. That's an estimate: an old public tokenizer, corrected by the real counts of Tier 2's runs. So the long chats are larger than the ADR's "about 60,000": 30 results of 8,000 characters don't fit into that. They keep that length, because such loops are what this kind of chat is about. By the ADR's own calculation, the whole test then costs about $111 to $142, not $105 to $135. The first run (step 5) will show the real numbers.
- How it was checked, all offline:
  - Graders, format and templates were broken on purpose in 81 ways, one at a time. The tests notice all of them.
  - The same seed gives the same chats on Python 3.11.9 (the owner's version, but on Linux), 3.11.18 and 3.13.
  - Both chats went through Liber's real request path, with made-up replies and summaries, and were compacted after each third. Each time, the last two exchanges stayed word for word, and a question could be asked afterwards.
- Review: independent reviewer run, twice. It answered 63 questions from the chats, all of them right (but it had read the templates before), and tried replies that a real model might give. Fixed:
  - **Two answers counted as a right one** if the right one came first: "8482, or 8855", "Ines, Jonas". The first fix had holes of its own: "8482 (I don't know why it changed)" became "don't know". Now the question says that nothing else belongs in the answer line. If a model adds something all the same, a remark is fine ("8482, not 8855"), and a second answer isn't. Tried with about 350 made-up replies; a few odd ones still get through, such as "8482, otherwise 8855".
  - In `release_walkthrough`, the user said how long files are kept, and the config file said something else. It sounded like a contradiction, and a model might have pointed it out. Now it's clear that the user means the time after the release.
  - Two questions had the same answer in every chat (SQLite and Excel), so they could be guessed. The seed decides them now, and a test checks that for every template.
  - Old values in `limits.py` were just wrong, not "mixed up".
  - Right answers in a slightly other form were wrong: "ANSWER:" in the middle of a line or with the value in the next one, `db_pool = 40` with spaces.
  - The last third always got two of the eight questions, and the others three. Now it's random which one gets two.
  - Not changed: answers in another form than the question asks for, such as "02:40 UTC" for HH:MM, stay wrong. If the first run shows that real models do that, the saved answers can be graded again for free.
- **Not known yet:**
  - Whether the questions are too easy or too hard. Only real answers show that: the first run, and then the pilot (step 6).
  - For step 4: "checks whose answer is still in the context" (the ADR's evidence retention) will look too good for `slow_service`. The user lists the settings, so a summary can still have their names and not say any more how they went.
  - "A wrong result of a calculation is just wrong" (ADR 0032) isn't built. It comes with the first template that has a calculation ("Reasons", step 6).
  - Not run on Windows yet.
- make check: all its parts pass, run side by side: format, lint, types, 1,365 tests, Tier 1 gate (baseline untouched).
- Next step: step 3 of ADR 0032 (the conditions), and step 1 of ADR 0033 (the check of the summary prompts), each as its own PR. Both are the owner's to start. ADR 0033's steps 1 to 3 come before ADR 0032's pilot. Still open for the owner: the decision on ADR 0026, which two of the conditions need.
