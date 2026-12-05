# 0021 — Recall offloaded and summarized content through an MCP tool

- Status: Accepted (owner, 2026-12-01), with the answers to its open questions below
- Date: 2026-12-01
- Amends: D3 (recall moves from v2's proxy-run tool loop, option c, to a tool the client runs).
- Depends on: [ADR 0022](0022-deferred-tools-out-of-h0.md). Without it, the first recall in a
  chat starts a new session.

## Context
D3 chose "pointer note + undo" for v1 and left recall for v2 as option (c): inject a `recall`
tool into the request, catch the model's call in the proxy, run it, send a follow-up request,
and stitch the two streams. The client wouldn't know the tool exists, which is what made it hard.

What the model can't get back today:

| Replaced by | What the model sees | Where the original is kept |
|---|---|---|
| Offload | `[Liber: offloaded item 3f2a91c0d4e5 — "label", 4,812 tokens. Stored locally; restore from the Liber dashboard.]` (`plan/apply.py:pointer_note`) | Blob store, by SHA-256 of the item's canonical JSON (`cache/blobs.py`) |
| Summary | `<liber:summary block="3" covers="msgs 12-40">` and one line per exchange (`plan/apply.py:frozen_text`) | Only the recorded request bodies (`commands.recorded_blocks`), and nothing when `LIBER_RECORD_BODIES=false` |

Pins (ADR 0016) and kept code (ADR 0017) are copies, so the model still has them.

**Evidence that recall matters.** In the 2026-11-11 Tier 2 run, `obscure_setting_in_big_config`
passed 0/3 in conditions B, C and D. Only E, where the user had pinned the config in advance,
passed (3/3). Pinning means guessing ahead of time what will be needed; recall lets the model
fetch it when it turns out to be needed.

**Why recall beats undo for getting content back.** Undo restores content in place. That's a
history edit, which costs a prompt-cache rebuild after the edit point and drops thinking (ADR
0004). A recall result arrives as a `tool_result` at the end of the conversation, so nothing
earlier changes: the cache holds, no thinking is dropped, and no plan version is involved.

**Why MCP makes it small.** With an MCP server, the client knows the tool and runs the loop
itself: the model calls it, Claude Code sends JSON-RPC `tools/call` to Liber, and Liber returns
text. Nothing changes on the request path. The offline check in ADR 0022 confirmed the full loop
with Claude Code 2.1.333 and a stdio MCP server. It also showed that MCP tools are deferred and
loaded through `ToolSearch`, which is why this ADR needs 0022.

## Options considered
1. **Keep D3(a): pointer and undo only.** The Tier 2 gap stays, and getting content back keeps
   costing a cache rebuild and dropped thinking.
2. **D3(c) as planned: recall run inside the proxy.** It works for any client, but it's the most
   complex option on the request path. The proxy would have to:
   - catch a tool call the client doesn't know about;
   - make an extra upstream call mid-response;
   - stitch the streams;
   - re-insert the recall exchange on every later request, because the client never stored it.
3. **D3(b): the proxy re-inserts content it guesses is needed.** This edits history (cache and
   thinking cost), and the guess can be wrong.
4. **An MCP tool served by Liber.** Chosen. Recall works for MCP-capable clients (Claude Code
   is the one being dogfooded). Other clients keep pointer and undo.

## Decision (proposed)
1. **One read-only tool, `liber_recall`**, served by a new CLI subcommand `liber mcp` over stdio.
   Claude Code starts it as a subprocess (`claude mcp add liber -- liber mcp`).
   - It opens the same database and blob store as the CLI does. The proxy doesn't need to be
     running, and Liber gains no new network endpoint.
   - An HTTP alternative at `/liber/mcp` is open question 1.
2. **Inputs:** `handle` (required), `search` (optional), `page` (optional, default 1).
   - **Output:** quoted data in a labelled wrapper:
     `<liber:recalled handle="…" page="1/3">…</liber:recalled>`.
   - **Size control:** `search` returns only matching lines (case-insensitive substring), with
     a few lines of context around each, capped. Without `search`, the item comes back in pages
     of about 4,000 tokens. A whole 5,000-token log shouldn't come back just to find one line:
     that would bring back the cost Liber saved.
3. **Handles:**
   - **Offloaded item:** the 12-character content-hash prefix already in the pointer note.
     Recall looks up the blob whose name starts with it. If two blobs ever share the prefix
     (48 bits), it asks for a longer one.
   - **Summarized range:** a new `recall="…"` attribute on the frozen block's tag. Its value is
     the 16-character chain-hash prefix of the range's last message, which identifies the
     conversation and the position. Recall returns messages `first..last` as a plain transcript:
     role, then text; tool calls as `[tool_use name {input}]`; tool results as text. Thinking is
     left out.
   - **Recall needs no "which conversation" lookup.** A content hash *is* the content, and a
     chain hash covers everything before its message. A handle from another of the same user's
     chats also works, which is fine for local, single-user data.
4. **Originals of summarized ranges are kept as blobs.** At apply time each covered item's block
   goes to the blob store, by the same off-request-path background write offload already uses.
   Recall then doesn't depend on `LIBER_RECORD_BODIES`.
5. **The hint text is fixed per plan version, to keep A2.** Pointer notes and frozen blocks name
   the tool only when the version was created with recall hints on, e.g. "… recall it with
   `liber_recall("3f2a91c0d4e5")`" in place of "restore from the Liber dashboard", plus the
   `recall` attribute. The flag is stored on the version, so versions that are already applied
   keep rendering byte-identically (ADR 0004 A2): no cache rebuild and no thinking dropped
   because of this change. A new setting, `LIBER_RECALL_HINTS` (default off), decides it for new
   versions. Naming a tool the client doesn't have would only confuse the model.
6. **Safety:**
   - Read-only. It returns only content the same user's client already sent through Liber.
   - The text it returns was in the conversation before, so it carries no new prompt-injection
     exposure. It's still labelled as quoted data.
   - Claude Code's permission prompt applies; the user can allow the tool.
   - stdio means no listening socket.
7. **Evals:**
   - **Tier 2:** new condition **F = B + recall.** The harness offers the tool definition and
     answers `liber_recall` calls itself, alongside its other tools in `turn()`, from the run's
     blob store. It records how many recalls happened and the tokens they added. First tasks:
     `obscure_setting_in_big_config`, `code_reconstruction`.
   - **Tier 1:** `render_determinism` and `prefix_stability` must stay 1.0 with hints on and off.
8. **Out of scope:**
   - other MCP tools (status, suggestions, plan edits): a later ADR, once recall has data;
   - pins and kept code becoming pointers;
   - an HTTP transport.

**Implementation note (build, 2026-12-04, step 1).**
- **Library:** the MCP Python SDK 2.3. Its low-level `Server` takes the handlers as constructor
  arguments, so there are no decorators at all. The tool's description and input schema live in
  `cache/recall.py` (Tier 2 offers the same tool), and `liber/mcp_server.py` wraps them. The SDK is
  imported only by `liber mcp`: it adds about half a second to a start.
- **Hints are recorded per operation, not per version** (`Operation.recall_hints`). A version is
  its operations, and a later version copies the earlier ones as they are. Per version, making a
  new version with hints on would rewrite the pointer notes of offloads made before, so even a
  minor compaction would change history. Per operation, an existing operation's text never
  changes. Plans stored before the field read as no hints.
- **Handles:**
  - **Offloaded items:** 12 hex characters; a longer prefix, up to the full hash, works too.
  - **Summaries:** 16 hex characters, tried as a summary first, then as a blob prefix.
  - **Finding a summary:** the items whose id starts with the handle give the session; its plan
    versions give the summarize operation covering that message, whose item ids are the range.
    So any message of the range finds it.
- **Originals:** the replaced items, offloaded and summarized, with thinking left out
  (`Prepared.originals`). The app lists them once per session and plan version in each process,
  and writes them in the background: a version renders only for a request that has all its
  items, so each of its requests replaces the same ones. The blob paths are noted 200 per transaction, so
  a long range doesn't hold the write lock that the request path's `identify()` needs.
- **`liber mcp`** opens the database only if the proxy has created one, per call, and never
  creates it. Offloaded items come back without it.
- **Tier 2 F:**
  - The tool is offered from F's first request, not deferred, so F stays one session. Claude
    Code's deferred loading is ADR 0022's case.
  - F asks its own wording of the probe (`recall_probe_question`). The usual one says "without
    calling any tools", which rules recall out. The task's own tools stay refused.
  - The harness answers recall calls with the default limits.
- **Tier 1:** the standard plans are checked with hints off and on. A request counts for
  `render_determinism` and `prefix_stability` only if both hold. The request path runs with hints
  off, so metric names and the baseline are unchanged.

## Consequences
- **D3 changes:** (a) stays; (c) is replaced by this; (b) stays rejected. ARCHITECTURE.md D3 and
  §14 say so (updated at acceptance).
- **Build order:** ADR 0022 first. It's small and also fixes splits Liber has today.
- **Recalled content costs tokens until it's compacted.** It's resent every turn until a later
  plan compacts it again. That shows on the context meter (ADR 0019), and a suggested plan
  (ADR 0020) will pick it up like any other old turn.
- **One new dependency:** the MCP Python SDK (answer 2 below).

## Open questions: the owner's answers (2026-12-01)
The owner accepted the ADR and took the recommendations.
1. **Transport:** stdio, `liber mcp`. There's no network surface, and it works without the proxy
   running.
2. **Library:** the official MCP Python SDK, using its low-level server API, so each tool's name,
   description and input schema are written out by hand rather than generated by decorators.
   - The draft gave no recommendation here, so this choice was made at acceptance, for
     maintained protocol handling (version negotiation, errors) over owning a hand-written server.
   - Revisit if the SDK's dependencies or API get in the way; a hand-written server stays the
     fallback.
   - The owner confirmed this choice on 2026-12-04, before the build.
3. **Hints:** a per-version flag, set from `LIBER_RECALL_HINTS` (default off) when a version is
   created.
4. **Summary recall format:** a plain transcript.
5. **Defaults:** about 4,000 tokens per page, 3 lines of context around each search match, and
   at most 20 matches per call. Each is a setting, so dogfooding can tune it.
