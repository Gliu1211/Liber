# Liber — Architecture

Liber is a local API proxy that lets a user decide what stays in an LLM's context — keep, summarize, offload, or delete individual items — instead of relying on the client's blind auto-compaction.

Status legend: **Decided** = settled by the owner. **Provisional** = a reasoned default; implement it, but keep it easy to change and flag concerns in the PR.

---

## 1. System overview

```
 Client (Claude Code, any Anthropic-format app)
   │  ANTHROPIC_BASE_URL=http://127.0.0.1:<port>
   ▼
 Liber proxy (FastAPI) ──────────────► Model provider (Anthropic Messages API)
   │   ▲                                   │ streamed response (SSE)
   │   └───────────────────────────────────┘ passed straight back to client
   ├── Context store (SQLite + content blobs on disk, keyed by hash)
   ├── Background worker (token counts, summaries, topic labels)
   └── Dashboard UI (sessions, items, topic map, edit plan, apply/undo)
```

### The core idea

Model APIs are stateless: the client resends the **entire** conversation on every request. Liber never owns the history. It stores an **edit plan** per conversation and applies it as a **transform** to each request as it passes through. The client's own history is never modified, which makes undo trivial (drop or revert the plan).

---

## 2. Decision records

### D1 — Integration point: API proxy · Decided
- **Options:** (a) API proxy, (b) Claude Code hooks/transcript editing, (c) browser extension on chat apps.
- **Chosen:** (a). Sees the full context on every call; works with any client that can set a base URL.
- **Rejected:** (b) ties Liber to one tool; (c) consumer chat apps keep context server-side, out of reach.

### D2 — API format: Anthropic Messages API first · Decided
- Claude Code speaks this format, so the owner can dogfood Liber on daily work immediately.
- An OpenAI-compatible adapter comes later as a separate parse/render pair (see §4).

### D3 — Offload = pointer note + undo; recall through an MCP tool · Decided
- **Options:** (a) pointer + undo, (b) proxy re-inserts offloaded items via search before forwarding, (c) inject a `recall(id)` tool and run the tool loop inside the proxy.
- **Chosen:** (a) for v1. (c) as planned would require the proxy to intercept the model's tool call (the client doesn't know the tool exists), execute it, send a follow-up request, and stitch the streams.
- **Recall ([ADR 0021](docs/decisions/0021-recall-through-mcp.md), built) replaces (c):** a read-only `liber_recall` tool served by `liber mcp` over stdio (MCP; `claude mcp add liber -- liber mcp`). The client runs the tool loop itself, and the result arrives as a `tool_result` at the end of the conversation, so nothing earlier changes (no cache rebuild, no thinking dropped). Offloaded items are recalled by the content-hash prefix in their pointer note, and summarized ranges by a chain-hash handle on the frozen block (`recall="…"`); the originals of both are kept as blobs once a version that replaces them is in use. Whether notes and frozen blocks name the tool is fixed per operation when it's created (`LIBER_RECALL_HINTS`, default off), so applied versions keep their bytes (ADR 0004 A2). Clients without MCP keep (a). It relies on [ADR 0022](docs/decisions/0022-deferred-tools-out-of-h0.md) (deferred tools out of h_0).

### D4 — Stack: Python + FastAPI · Decided
- Owner's strongest language; streaming code must be explainable line by line in interviews.
- `httpx` (async) for upstream calls, SQLite via SQLAlchemy 2.0, `pydantic` v2 models.

### D5 — Cache-aware layout: append-only frozen blocks · Decided
- Provider prompt caching is a **prefix** cache: because of causal attention, a token's cached state depends on every token before it. Appending is cheap; editing earlier content invalidates everything after the edit point.
- Therefore the rendered context is laid out as:
  ```
  [ system prompt + tools ]   untouched → always cache-hits
  [ frozen blocks ]           append-only; Liber never auto-edits a frozen block
  [ live region ]             recent turns; where new messages and minor edits land
  ```
- Edits are applied **in batches at break points**, never automatically on every request (§6).

### D6 — Minor vs major compaction · Decided
- **Minor:** frequent, cheap; appends a new frozen block at the frozen/live boundary. (In dollars, it costs as much as a major one that leaves the same size: see D8.)
- **Major:** rare, expensive; rebuilds the whole rendered context (merge small frozen blocks, re-summarize). Triggered by user edits to early content or by idle time (cache already expired).
- Analogy: minor/major GC, or LSM-tree compaction.

### D7 — Session identification: message hash chain · Provisional
- Each client message is canonicalized (stable JSON, `cache_control` markers stripped) and hashed into a chain: `h_i = H(h_{i-1} || canonical(msg_i))`, with `h_0 = H(system || tools)`. h_0 leaves out two things the client changes mid-conversation: Claude Code's `x-anthropic-billing-header:` line (client version and entry point), so a client update doesn't start a new session ([ADR 0018](docs/decisions/0018-client-header-and-side-requests.md)); and tools sent with `defer_loading: true`, which Claude Code adds to `tools` when the model loads one, e.g. an MCP tool through ToolSearch ([ADR 0022](docs/decisions/0022-deferred-tools-out-of-h0.md)).
- On each request, find the stored chain with the **longest matching prefix**. That identifies the conversation and how many messages are already known; the rest are new.
- Conversations form a tree: a divergence creates a branch, not a corruption. (Same idea as git commit hashes.) A branch whose last message was replaced by a later sibling (e.g. Claude Code's recap side request) is listed as a side request, not a fork (ADR 0018).
- If the client rewrites its own history (e.g. the client's auto-compaction), the match will be short or zero → treat as a new branch/session. Recommend users turn off client-side auto-compaction while using Liber.

### D8 — Frozen-block rendering: prepend into the first live user message · Provisional
- Frozen blocks are rendered as leading text blocks of the **first user message of the live region**:
  `messages[0] = user: [frozen_1, frozen_2, …, frozen_k, <original first live user content>]`
- This keeps strict user/assistant alternation without inventing synthetic assistant messages, and appending `frozen_{k+1}` leaves the system prompt and `frozen_1…k` byte-identical. The provider's cache still hits only up to the system prompt: it has an entry only where a marker was, and none ends at the frozen blocks. So a further summary saves them again (checked with real requests, [ADR 0030](docs/decisions/0030-measure-cost-with-prompt-caching.md)).
- **The client's setup stays, in its own role** ([ADR 0025](docs/decisions/0025-keep-client-setup-through-a-summary.md)). Claude Code puts CLAUDE.md, its environment, skills and tool names inside `messages`, where a chat's first summary would replace them. Each summary's kept reminders (`R`) go right before its frozen block (`F`), and the kept system messages become one system message after the first live user message, joined with that turn's own if it has one:
  ```
  messages[0]  user    [R1, F1, R2, F2, …, <original first live user content>]
  messages[1]  system  [kept system text, oldest first, …, <that turn's own system text>]
  ```
- Each frozen block is clearly labeled, e.g. `<liber:summary block="3" covers="msgs 12–40">…</liber:summary>`.
- Because this edits history, the thinking after the edit point is dropped once per compaction (ADR 0004). Rendering must be byte-identical across requests (A2) so later reasoning stays valid.

### D9 — Token counting · Provisional
- Ground truth for totals: the `usage` fields in every API response (`input_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`, `output_tokens`).
- Per-item counts: computed by the worker via Anthropic's token-counting endpoint, cached by content hash; a fast local estimate is used until the exact count arrives. *(Verify the current endpoint against docs.claude.com.)*

### D10 — Summaries and topics via a cheap model in the background worker · Provisional
- Summarizer and topic labeler use a small, cheap model (configurable). They run **ahead of time**, so the request path never waits on an LLM.
- v1 topic map = LLM labels per item batch. Embedding clustering is a later option.
- **Accepted, not built yet** ([ADR 0033](docs/decisions/0033-what-a-summary-must-keep.md)): a summary says what words like "it" stand for, from what was said just before its exchange, and keeps the figures behind an answer. A check of the summary prompts comes first.

### D11 — Dashboard: FastAPI + Jinja + HTMX · Provisional
- Keeps the whole project in Python with minimal frontend tooling. A richer topic-map visualization can be added later.

### D12 — Auth: pass the client's credentials through, never store them · Decided by design
- Forward `x-api-key` / `authorization`, `anthropic-version`, `anthropic-beta` unchanged. Never persist or log credential headers.

---

## 3. Request path

For `POST /v1/messages`:

1. **Receive** the request; keep the raw JSON.
2. **Identify** the session via the hash chain (D7).
3. **Parse** into typed items (§4) and register any new items (ID, hash, estimated tokens).
4. **Render**: apply the session's *currently applied* edit plan → new request body (frozen blocks + transformed live region).
5. **Validate** the rendered body (§5). If invalid, log the error and **fall back to forwarding the original request unmodified** — Liber must never break the user's session.
6. **Forward** upstream with streaming; pass every SSE event straight back to the client as it arrives.
   - If the request used a plan version the API hasn't accepted yet, the answer's status is acted on first (§4 "On trial"): Liber notes that the version was accepted, or goes back. When it went back, the answer also gets `x-should-retry: true`, since the same request now goes out without the rejected version. Liber never repeats a request itself.
7. **Record** while streaming: reassemble the assistant reply into items, store the `usage` numbers (tokens, cache reads vs writes) and latency.

All other endpoints (e.g. token counting, model listing) are passed through unchanged.

**Latency budget:** steps 2–5 must add at most **20 ms at p95**, measured by the Tier 1 replay and the in-suite request-path test (ADR 0011); typical requests take a few milliseconds. The model itself takes seconds, so 20 ms is under 1% of the wait, while still catching real regressions. No LLM calls, no network calls other than the upstream forward.

---

## 4. Context model

### Items
Every content unit becomes an `Item`:

| Field | Meaning |
|---|---|
| `id` | stable ID (content hash + position in chain) |
| `session_id`, `msg_index`, `block_index` | where it lives in the client history |
| `role` | user / assistant |
| `kind` | text, tool_use, tool_result, image, document, thinking, other |
| `content_hash` | SHA-256 of canonical content |
| `tokens` | exact or estimated (flagged) |
| `topic` | label from the worker, optional |
| `depends_on` | e.g. a tool_result → its tool_use |
| `setup` | is it the client's setup, kept through a summary (ADR 0025): reminder, system, no, or unknown_field. In the database only |

### Operations (per item or contiguous range)
- **keep** — default.
- **summarize** — a range of whole exchanges becomes one frozen block (D5, D8).
  - **summarize, keeping chosen items** (pins, ADR 0016): items inside the range can be pinned (`liber plan create … --pin ID`). Their text is copied, as it was, into the frozen block under a labelled section after the summary, while the rest of the range is summarized.
    - Text, `tool_use` and `tool_result` items only. Never thinking (§5), and not images or documents (they can't become text).
    - Not escaped, so code and config read as they were. Only Liber's own `<liber:` tags are neutralized.
    - An item can't be both pinned and offloaded or deleted.
    - The text is read from the session's recorded request bodies and fixed in the plan version, like summary text (byte-identical on every request). It counts toward "a plan must make requests smaller" (§6).
  - **keeping the assistant's code** (ADR 0017): the summarizer picks which code that exists only in the conversation (fenced blocks in the assistant's replies) a later turn would need exactly, and Liber copies those bytes into the frozen block, word for word. Code written to files isn't kept (the model can reread the file), and tool output is never kept this way; it's the user's to pin. Capped per exchange and per range; kept code counts toward §6's rule.
  - **keeping the client's setup** (ADR 0025), always: text blocks that are one whole `<system-reminder>` in a user message that opens a turn, and system messages. Left out: reminders and system messages that are only a token count (the next one outdates it), and system messages with `clear_at` or with a field Liber doesn't know (`liber plan show` names those). The version stores only the item ids; the blocks are copied from each request, word for word. Setup the user deletes or offloads isn't kept. It counts toward §6's rule. Versions made before it render as they did; the next summary in such a chat restores what they lost.
- **offload** — content replaced by a pointer note; original stored on disk by hash. For a `tool_result`, keep the block and its `tool_use_id`, replace only its content, so pairing stays valid. Example note:
  `[Liber: offloaded item 3f2a91 — "npm install build log", 4,812 tokens. Stored locally; restore from the Liber dashboard.]`
- **delete** — remove the item. Deleting half of a tool pair deletes both; a deletion that would leave a message empty removes the message's whole exchange.

### Edit plans
- A plan is an ordered, versioned list of operations per session. Versions are immutable; undo = revert to a previous version.
- **Pending plan** (edited in the dashboard) vs **applied plan** (used by the proxy). Pending becomes applied only at a break point (§6).
- **On trial** ([ADR 0027](docs/decisions/0027-go-back-when-the-api-rejects-a-plan.md)): a version is on trial from when it takes effect until the API accepts it. Meanwhile Liber keeps the last state the API accepted: which version was in effect, and since which message. An undo is on trial too.
  - **Accepted:** the API answers a request that used the version with a 2xx. If noting that failed, a reply in the chat shows it too, if the version fits that chat and the reply answers a user message Liber first saw since the version took effect. From then on, a 400 changes nothing.
  - **Rejected:** the API answers a request that used it with a 400. Liber puts the kept state back, so the chat goes on as if the version had never been there, and drops a version still pending.
  - Any other answer says nothing about the version. Nor does the answer to a fallback, or to a request in a tool loop: a loop goes on the way it began (§6).
  - A request the version doesn't fit (the user went back in the chat, say) goes out as the kept state has it. So going back never changes what a reply was written after.

### Format adapters
`parse(request) → items` and `render(items, plan) → request` are the only format-specific code. Anthropic first; an OpenAI adapter implements the same pair later. For speed, `parse` can take the conversation's previous request and reuse its hashes for unchanged messages, with an identical result (ADR 0007).

---

## 5. Validity rules (validator)

The rendered request must satisfy the Messages API rules. At minimum:
- First message is from the user; roles alternate.
- Every `tool_use` in an assistant message has its matching `tool_result` in the following user message, and vice versa.
- No empty messages or empty content.
- **Never modify thinking / redacted_thinking blocks**, and never edit the in-flight tool loop (the latest assistant turn with tool calls plus its results; it starts after the system messages sent with the user message that opened the turn, which kept setup may join, ADR 0025). The one exception: once a plan version has taken effect in a session, the thinking blocks produced before that point are stale and are left out as a whole leading run, oldest first (ADR 0012). The validator checks that the thinking sent is exactly the tail of the client's.
- **Preserved thinking (ADR 0004):** on current models a thinking block is only valid if everything before it is unchanged. Any request Liber edits must carry the `thinking-binding-controls-2026-08-01` beta and `thinking.block_binding.prefix_mismatch_behavior: "drop_block"` (merged into the client's headers and `thinking` fields), unless ADR 0004 A3 says to strip or skip instead. Otherwise forward the original.
- Preserve the client's `cache_control` markers where their target still exists; drop markers on content that was removed; never exceed the API's maximum number of breakpoints; add one breakpoint at the end of the frozen region when there is room (not built: the owner decided against it, [ADR 0009](docs/decisions/0009-edit-plans-session-4a.md); D8 says what that costs). *(Verify the current breakpoint limit.)*

Compaction boundaries:
- A summarize range always covers **whole exchanges**: it starts at the beginning of the live region and ends just before a user message that starts a new exchange (one with no `tool_result` blocks).
- A range never splits a tool pair and never includes the in-flight tool loop.

If validation fails → forward the original request and record the failure.

---

## 6. Edit policy and break points

Edits move from pending to applied only at a **break point**, and only when the request ends at a **clean turn boundary**: its latest message is a user turn with no `tool_result` blocks (ADR 0004 A1). System messages after that turn are looked past, here and when finding the in-flight tool loop (§5): Claude Code adds them to the turn they follow. Otherwise the plan stays pending until the next clean boundary. The break points are:
1. **User clicks Apply** in the dashboard.
2. **Threshold:** context exceeds a configurable share of the window, set per model (default 70% for 200k windows, 20% for 1M windows). v1 behavior: the dashboard marks the chat and shows the suggested plan; auto-apply is **opt-in**, and creates and applies the suggested plan ([ADR 0020](docs/decisions/0020-suggested-plans.md)).
3. **Idle:** the session has been idle, on all its branches, longer than the provider keeps it in its prompt cache: 5 minutes or 1 hour, as the client asks in its cache markers ([ADR 0031](docs/decisions/0031-use-the-cache-lifetime-the-client-asks-for.md)), unless the user set a time (`LIBER_IDLE_APPLY_SECONDS`). The cache is already gone, so applying edits costs nothing extra. Pending edits are applied on the next request.

Only one other thing changes the version in effect: the API rejecting it while it is on trial (§4).

**A tool loop goes on the way it began.** When the version in effect changes on one branch of a chat, a loop already running on another branch keeps the version its turn began with, because its reasoning was written after that. Liber remembers this in memory only (`RecentTurns` in `plan/policy.py`).

Early edits (anything before the frozen/live boundary) trigger a **major compaction** and the dashboard shows, before applying:
- tokens that will be reprocessed, estimated one-time cost, estimated per-turn savings, and the payback period in turns.
- Pricing ratios come from a user-editable config table, not hard-coded claims. The one-time cost is for the cache the chat uses: writing to the 1-hour cache costs more than to the 5-minute one.

**A plan must make requests smaller** (owner, 2026-11-06). `liber plan create` estimates the request size with the applied version and with the new one (the same estimate `liber plan show` prints; thinking isn't counted on either side: a conservative choice by the owner, 2026-11-09, since leaving it out wasn't a measurable saving in one Tier 2 task, pending a `count_tokens` check) and refuses the new version unless it is smaller. Every compaction costs a cache restart and drops older reasoning; one that saves nothing isn't worth it. Typical cases: a summary of short exchanges, or offloading an item smaller than its pointer note.

**Suggested plans** ([ADR 0020](docs/decisions/0020-suggested-plans.md)). Liber proposes a summary whenever one would save enough, not only past the threshold. The proposal summarizes the oldest part of the live region, keeps the newest turns up to a token budget, and covers only what the worker has summarized. It is a dry run of `create`, so it passes the same checks. The user accepts it to apply after the next break (the idle break point: no extra cache cost) or at the next turn. Nothing about it is stored. After the API rejects a plan (§4), Liber suggests and auto-applies nothing until another version takes effect, since it would be the same plan again.

Optional v1 auto-rules (off by default, deterministic, no LLM): e.g. "offload tool results larger than N tokens that are older than K turns".

---

## 7. Caching (two layers)

1. **Provider prefix cache** — not controlled by Liber; designed around via D5/D6 and §6. Every request logs cache reads vs writes from `usage`, so what a request cost is measured, not estimated. What a whole chat would cost is calculated (§12).
2. **Liber's content-addressed cache** — fully controlled: `content_hash → {tokens, summary, topic, blob path}`. Hashes never change, so entries are reusable across sessions; LRU eviction for in-memory layers; summaries are never recomputed for identical content.

---

## 8. Storage

- SQLite database under `~/.liber/liber.db`; blobs under `~/.liber/blobs/<hash[:2]>/<hash>`.
- Tables (initial): `sessions`, `chain_nodes` (hash chain / branches), `items`, `plans` (which version is applied or pending; during a trial, also the state to go back to, §4), `plan_versions`, `frozen_blocks`, `content_cache`, `requests` (usage, latency, validation result, whether the API rejected the plan version).
- Migrations via Alembic once the schema settles; plain `create_all` is fine for the first sessions.

---

## 9. Worker

A background asyncio task (same process in v1) that processes new items:
- exact token counts (D9), summaries for candidate ranges, topic labels (D10);
- writes results to the content-addressed cache;
- never blocks the request path; failures are retried (outages with backoff, an unusable reply once, ADR 0028) and logged.

---

## 10. Dashboard (v1)

- Session list (with branches), item table: role, kind, tokens, topic, status.
- Topic map: items grouped by topic with token totals.
- Select items/ranges → offload / summarize / delete → **pending plan** with cost/payback preview → Apply → undo via version history.
- If the API rejected a plan version: which one, what the chat went back to and the API's message, until another version takes effect (§4).
- Per-session chart of input tokens, cache reads vs writes over time, with what Liber did with each request.
- Context meter per session: how full the window was on the latest request as sent (the API's count), what's left, and about how much it would be without Liber ([ADR 0019](docs/decisions/0019-context-meter.md)).

---

## 11. Security and privacy

- Bind to `127.0.0.1` only by default.
- Never store or log credential headers.
- Context often contains code and secrets: everything stays local; nothing is sent anywhere except the upstream provider the client already uses (and the summarizer model the user configures).
- **Cross-chat consults** ([ADR 0024](docs/decisions/0024-cross-chat-consults.md)) add one outbound call, from `liber mcp`, never from the proxy's request path. `liber_ask_chat` sends a named chat's own rendered context plus another chat's question to the same upstream, with the worker's key (`LIBER_WORKER_API_KEY`), never a client's. Only chats the owner has named (`liber name`) can be asked; the answer goes only to the MCP client that asked, and nothing is written to the chat asked.
- Recording request bodies is on by default for undo/evals and can be disabled with `LIBER_RECORD_BODIES=false`. That setting covers request/response bodies only: summaries, exact token counts, plan versions and the blobs of offloaded and summarized originals are always stored, because compaction and recall need them (owner, 2026-11-06, ADR 0013; ADR 0021). An API error's message can quote the conversation, so it counts as part of the response body: elsewhere in the database, and in the log, an error is named only by its type. (Until 2026-12-28 the message was stored with the request's error too, whatever the setting. Rows from before then keep it until they are purged.) `liber purge` deletes all stored data, all of these included; `liber purge --session ID` deletes one session's, keeping only originals another session also has, then vacuums the database so the deleted text doesn't stay in free pages ([ADR 0023](docs/decisions/0023-liber-purge.md)). It runs only while the proxy is stopped.
- Independently of recording, the running proxy keeps the latest decoded request of up to 8 recent conversations in memory (ADR 0007); nothing of it is written to disk.

---

## 12. Evaluation and tracing

Evaluation is **continuous**, not a final step. It runs as a loop: **trace → eval → diagnose → fix → gate.**

### Tier 1 — Offline gate (every change, every PR, deterministic, free)
Runs against recorded fixture sessions with a fake model; no network, no API keys.

| Metric | Gate |
|---|---|
| Validity rate: rendered requests passing the validator | must be 100% |
| Round-trip identity: empty plan reproduces the original request | must be 100% |
| Fallback rate: requests forwarded unmodified due to errors | must not increase |
| Token reduction on fixture sessions with standard plans | must not drop more than tolerance |
| Prefix stability: requests whose bytes up to the frozen/live boundary are unchanged after a minor compaction | must be 100% |
| Render determinism: the same history + plan version renders to identical bytes (ADR 0004 A2) | must be 100% |
| Request-path overhead (p95, steps 2–5 of §3) | must stay under budget (20 ms, ADR 0011) |

Results are written to `evals/results/latest.json` and compared to the committed `evals/baseline.json` by `scripts/eval_gate.py`. Any metric outside tolerance fails the gate.

**Baseline rule:** the baseline only changes in a dedicated PR that runs `make eval-baseline` and explains why the new numbers are correct. Never edit the baseline to make a failing change pass.

### Tier 2 — Quality evals (manual or scheduled, real models, costs money)
- **Task success replay (four-condition ablation, ADR 0004 A5):**

  | Condition | Represents |
  |---|---|
  | A. Full context, no compaction | upper bound |
  | B. Liber, thinking dropped | Liber's default |
  | C. Liber + `carry_forward_reasoning` | the carry-forward notes |
  | D. Client's own auto-compaction | the status quo |

  A vs B = cost of dropping thinking; C vs B = how much carry-forward recovers; B/C vs D = whether Liber beats the status quo. B and C use identical summaries apart from the notes. Each condition runs several times (outputs vary); report mean and spread. Fixtures include reasoning-dependent tasks (e.g. a debugging session where a dead end was ruled out only in the thinking). Two more conditions run on the tasks that define them: E, B with chosen items kept ([ADR 0016](docs/decisions/0016-keep-items-through-a-summary.md)), and F, B plus recall through `liber_recall` ([ADR 0021](docs/decisions/0021-recall-through-mcp.md); F vs B = what recall recovers).
- **Per condition:** task success, input and output tokens, and cost. A question that got no answer has no verdict, unless a binding break caused it (that counts as a failure), and the report lists what's missing before any average ([ADR 0029](docs/decisions/0029-tier2-missing-answers-and-full-cost.md)).
- **Binding checks:** Tier 2 sends `prefix_mismatch_behavior: "error"`, so an unintended binding break shows up as a 400 naming the failing block.
- **Summary faithfulness:** "needle" facts planted early in a session must stay answerable after compaction; an LLM judge scores each summary for omissions and errors.
- **Cost:** from the `usage` of every call a condition needs, input and output: its questions, the client's compaction call, and Liber's background summary calls. The tasks don't use prompt caching, so these costs compare conditions; they don't predict what a real chat saves.
- Tier 2 is a **release gate**, not a merge gate: results are tracked over time in `evals/history/`, and a regression blocks a release until diagnosed.

### The larger quality test (built in steps; [ADR 0032](docs/decisions/0032-a-larger-quality-test.md))
- Tier 2 has seven tasks. That's too few to say whether Liber's way of compacting keeps more than the API's own. This test has many more. Each is a **template**: a chat with gaps for names, numbers and files, which a seed fills in. After the chat was compacted, eight questions are drawn at random. Code grades the answers, not a judge.
- **So far** there are the format of the chats, the grading, and two of the templates (`liber/evals/compare/`). Nothing can be run or paid for yet; the ADR has the steps.
- `uv run python -m liber.evals.compare --show release_walkthrough` prints a chat with its questions, to read it before it's used.

### Cost with prompt caching (calculated, free; [ADR 0030](docs/decisions/0030-measure-cost-with-prompt-caching.md))
- Real chats use prompt caching, so what Liber saves in dollars depends on what is read from the cache and what is saved there again. `liber/evals/cost.py` sends scripted chats through Liber's real request path to a stand-in API that keeps a cache by the documented rules (`liber/evals/prompt_cache.py`).
- **Four ways per chat:** no compaction; the client's own; Liber with its suggestions applied after breaks; Liber with its suggestion applied past the threshold. Each with the five-minute and the one-hour cache. In both ways with Liber, the client still compacts if the chat gets that far.
- **Claims:** always both comparisons (with no compaction and with the client's own), always with the chats where Liber costs more, with the model, the cache and the date of the prices, and never one headline number. The ADR has the results for Opus 5.6. The paid check below passed on 2026-12-31. That was one chat on Opus 5.6 with the one-hour cache, without breaks and without the client's own compaction; it covers nothing else.
- **The paid check** (`--live`, `liber/evals/cost_check.py`; the owner runs it): about 40 real requests, in a chat that goes on from the same point without Liber and through Liber with two plans. It passes if what the calculator says is read and saved is within 500 tokens of what the API charges for, for every request.
- It's not a gate: CI runs its tests only.

### Tracing and diagnosis
- Every plan application and compaction decision is logged with before/after token counts, the plan version, and the validator result; Langfuse export is optional.
- When an eval regresses, the PR (or an issue) includes a short diagnosis: which fixture failed, which trace shows why, and what the fix changes.

Target resume line: "cut context tokens X% while retaining Y% task success across N tasks."

---

## 13. Module layout

```
liber/
  app.py              FastAPI app, routes, lifespan (starts worker)
  config.py           settings (port, upstream URL, thresholds, pricing table)
  proxy/
    forward.py        upstream httpx client, header passthrough, streaming
    sse.py            parse SSE events to reassemble the assistant reply
  model/
    items.py          Item, Operation, Plan models
    anthropic.py      parse() / render() for the Messages API
    setup.py          which blocks are the client's setup, kept through a summary (ADR 0025)
    cache_lifetime.py how long the provider keeps a chat in its prompt cache (§6, ADR 0031)
    validate.py       validity rules (§5)
  session/
    chain.py          canonicalization + hash chain (D7)
    store.py          DB access
    names.py          chat names: the opt-in to being consulted (ADR 0024)
  plan/
    apply.py          render plan onto items, frozen blocks (D8)
    versions.py       immutable plan versions, pending vs applied, undo (§4)
    trial.py          a version on trial: the API accepts it, or Liber goes back (§4, ADR 0027)
    policy.py         break points, minor/major compaction (§6)
    cost.py           reprocess/payback estimates
    commands.py       `liber plan show|create|apply|undo` (until the dashboard)
  cache/
    content.py        content-addressed cache
    blobs.py          on-disk blob store
    recall.py         liber_recall: handles, transcripts, search, pages (D3, ADR 0021)
  mcp_server.py       `liber mcp`: the stdio MCP server for recall and consults
  consult.py          liber_list_chats / liber_ask_chat: one chat asks another (ADR 0024)
  purge.py            `liber purge`: delete all stored data, or one session's (ADR 0023)
  worker/
    tokens.py  summarize.py  topics.py
  dashboard/          Jinja templates + HTMX routes
  evals/              harness, metrics, replay
    prompt_cache.py   the provider's caching rules: what a request reads and saves (§12, ADR 0030)
    cost.py           what scripted chats cost with prompt caching, with Liber and without (§12)
    cost_check.py     the same rules checked against the real API; the owner runs it (§12)
    compare/          the larger quality test, built in steps (§12, ADR 0032)
      chats.py        the format of its chats, and the tools in them
      checks.py       the questions after the compaction, and the code that grades the answers
      filler.py       long files, logs and reports, made from a seed
      templates/      the chats: one file per kind of task
      __main__.py     prints a chat, to read it (later, it runs the test)
tests/
  fixtures/           recorded requests/responses (scrubbed of keys)
evals/
  baseline.json       committed Tier 1 baseline (protected)
  results/            generated, git-ignored
  history/            Tier 2 results over time
scripts/eval_gate.py  compares results to baseline
docs/PROGRESS.md      session handoff log
docs/decisions/       ADRs
.claude/              settings, hooks, reviewer subagent
Makefile              setup, check, fmt, eval targets
```

---

## 14. Roadmap

- **v1 (complete, owner, 2026-11-11):** passthrough proxy → context model + validator → Tier 1 eval gate → plans + frozen blocks → worker → dashboard → Tier 2 quality evals. Every step after the gate exists must pass it.
- **v2:** recall through MCP (D3, [ADR 0021](docs/decisions/0021-recall-through-mcp.md) step 1 built, with [ADR 0022](docs/decisions/0022-deferred-tools-out-of-h0.md)), OpenAI adapter (D2), embedding-based topic map, smarter auto-rules.

## 15. Engineering practices and agent harness

Most code in this repo is written by coding agents in stateless sessions. The harness is designed so that quality comes from **deterministic checks and enforced workflow**, not from instructions an agent might forget.

### Principles
1. **One command, everywhere.** `make check` is the single definition of "done". Agents (via the Stop hook), the owner (locally), and CI all run the same command.
2. **Deterministic guardrails over prose.** Anything that must never happen is enforced by a hook, a test, or CI, not only written in `CLAUDE.md`.
3. **Progressive disclosure.** `CLAUDE.md` stays short and points here; agents read only the sections their task needs, which keeps their context focused.
4. **Small, reviewable units.** One task = one session = one PR. Conventional-commit titles (`feat:`, `fix:`, `refactor:`, `test:`, `docs:`, `chore:`).
5. **Tests first from acceptance criteria.** Each session prompt lists acceptance criteria; they become failing tests before implementation.
6. **Work isn't graded by its author.** An independent `reviewer` subagent with fresh context reviews every diff against this document before the PR.
7. **Explicit handoff between sessions.** Sessions share no memory, so state lives in the repo: `docs/PROGRESS.md` (log) and `docs/decisions/` (ADRs).
8. **Reproducible environment.** Dependencies are locked with `uv`; Python version pinned; CI uses the lockfile.
9. **Least privilege.** Agents can't read `.env` files, edit protected files, or run destructive git/shell commands (enforced in `.claude/settings.json` and hooks).
10. **Observability by default.** Structured logs (structlog) and per-request traces (§12) so failures can be diagnosed from evidence.

### `make check` (the quality gate)
| Step | Tool | Purpose |
|---|---|---|
| Format check | `ruff format --check` | consistent style, no diffs in review |
| Lint | `ruff check` | bugs and smells |
| Types | `mypy` on `liber/` | catches interface drift between modules |
| Tests | `pytest` (unit, property via Hypothesis, integration with fake upstream) | behavior |
| Eval gate | `scripts/eval_gate.py` | Tier 1 metrics vs baseline (§12); skipped until the harness exists |

### The inner loop
1. **Implement** the smallest next piece.
2. **Check:** `make check`.
3. **Diagnose** failures from the output before changing code; don't guess.
4. **Fix** and return to step 2.
5. **Stop** only when `make check` passes.

### Enforcement (`.claude/`)
| Hook | Event | What it enforces |
|---|---|---|
| `stop_check.sh` | Stop | Runs `make check`; blocks finishing (exit 2) and feeds the failure back while it fails. At most 3 blocks per failing streak, so it can never loop forever. |
| `guard.py` | PreToolUse (Edit/Write/Bash) | Blocks edits to protected files (`evals/baseline.json`, `.env*`, `.claude/`, `uv.lock` by hand) and destructive commands (`rm -rf` outside the repo, `git push --force`, `git reset --hard`, reading `.env`). |
| `format.sh` | PostToolUse (Edit/Write) | Auto-formats edited Python files with ruff; never blocks. |

The `reviewer` subagent (`.claude/agents/reviewer.md`) checks a diff for: violations of the hard rules, divergence from this document, missing tests for acceptance criteria, and code the owner couldn't explain.

CI (`.github/workflows/ci.yml`) runs `make check` on every push and PR, so the gate holds even if a hook is skipped.

### Handoff artifacts
- `docs/PROGRESS.md` — append-only session log: date, task, what was done, decisions, open issues, next step.
- `docs/decisions/NNNN-title.md` — ADRs for any decision not already in §2 (template in `0000-template.md`).
- PR description — "How it works" walkthrough, acceptance criteria checklist, anything stubbed or provisional.

### The owner's role
- Approves plans for multi-module tasks, reviews every PR line by line, and merges. Core modules (`model/`, `session/`, `plan/`) get the closest review; rewriting parts by hand is encouraged.

## 16. Open questions

- Summary quality checks (how to detect a summary that lost something important).
- Whether to merge small frozen blocks during minor compaction or only in major.
- How to present branches in the dashboard without confusing users.
