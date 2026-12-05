# 0022 — Leave deferred tools out of h_0

- Status: Accepted (owner, 2026-12-01)
- Date: 2026-12-01
- Amends: [ADR 0005](0005-conversation-identity-details.md) and
  [ADR 0018](0018-client-header-and-side-requests.md) (what h_0 covers). D7 is Provisional.
- Needed by: [ADR 0021](0021-recall-through-mcp.md) (recall through MCP).

## Context
h_0 = H(system ‖ tools) is the root every chain hash builds on (D7). A change to `tools` partway
through a chat therefore changes every message hash and item id after it: Liber registers a new
session, and an applied plan no longer applies (the same failure ADR 0018 fixed for Claude Code's
version header).

**The check (2026-12-01).** Before drafting ADR 0021 I ran Claude Code 2.1.333 offline:
- **Setup:**
  - a scratch HOME and config directory, with a dummy API key;
  - `ANTHROPIC_BASE_URL` pointed at a fake API that records every request and scripts the
    model's replies;
  - a minimal stdio MCP server with one tool, `liber_recall`.
- **The scripted replies:** the fake model called `ToolSearch` when the MCP tool wasn't
  available, then the MCP tool, then answered. I made two runs: default, and
  `ENABLE_TOOL_SEARCH=true`.
- **Findings, the same in both runs:**
  - **MCP tools are deferred.** The first request's `tools` (12 entries) had no MCP tool, only
    a `DeferredToolPlaceholder` with `defer_loading: true`. After the model called `ToolSearch`
    ("Tool loaded."), every later request carried `mcp__liber__liber_recall` with
    `defer_loading: true` (13 entries). Nothing was removed, and the 11 up-front tools were
    byte-identical.
  - **So h_0 changed mid-chat** (`a50e4d…` → `53c1cb…`). Replaying the three recorded requests
    through `session/chain.identify` gives request #0 → session A, and request #1, the first
    after the tool load, → a **new session** B with 0 known messages.
  - **Leaving `defer_loading` tools out of h_0 keeps it stable** across all three requests in
    both runs (`2a01b9…`, `56997f…`).
- **This isn't specific to MCP.** Claude Code defers other tools too (the placeholder above,
  and in real use, tools such as web fetch and task tools). Every deferred tool the model loads
  is a session split for Liber today. For the API it costs nothing: deferred tools aren't
  rendered into the prompt until they're referenced, so the prompt cache is unaffected. Only
  Liber's identity breaks.

**A second observation (not fixed here).** On the request after the MCP call, Claude Code had
merged the `ToolSearch` round into the next tool round: one assistant message with both
`tool_use` blocks, and one user message with both results. That rewrites messages 2–3. Liber
records it as a fork at message 2, a branch rather than a lost session. It's worth confirming on
real traffic before acting on it. A1 (plans apply only at clean turn boundaries) means no plan
ever targets those in-loop messages.

## Options considered
1. **Leave tools marked `defer_loading: true` out of h_0.** They aren't part of what the model
   sees up front; they're added as they're loaded. The up-front tools still count, so two agents
   with different tool sets stay different conversations. Chosen.
2. **Leave all tools out of h_0.** Too broad, for the same reason ADR 0018 rejected leaving the
   system prompt out: different agents opening with the same words would merge.
3. **Match sessions by `metadata.user_id`.** Already rejected in ADR 0018: item ids would still
   change with h_0, so plans would need re-keying.

## Decision
In `session/chain.py:root_hash`, skip tool definitions whose `defer_loading` is `true` before
hashing. Nothing else changes, and the request is still forwarded byte for byte; this only
affects what Liber hashes.

**Implementation note (build, 2026-12-01).**
- "Up-front tools" is defined once, `chain.up_front_tools`. Only a dict tool whose
  `defer_loading` is the JSON value `true` is deferred (`chain.is_deferred`); `"true"`, `1`,
  `null` and a missing key are not.
- ADR 0007's `RecentRequests.find` uses the same function to match a conversation's previous
  request, so the request right after a tool load still reuses the previous parse instead of
  paying for a full one.
- That's safe because equal up-front tools mean an equal h_0, and `parse` reuses a message's
  work only when its chain hashes match: a wrong match can only cost hashing.

## Consequences
- A chat whose model loads a deferred tool stays one session, with the same item ids, so its
  plan keeps applying.
- Sessions stored before the change hashed their deferred tools, so each existing chat starts a
  new session once on its next request (owner's test data only, as with ADR 0018).
- A tool moving from up-front to deferred (or back) between requests still starts a new session.
  That's rare and correct: the model's up-front view changed.
- **Tests for the build:**
  - a synthetic request pair where the second adds a deferred tool: same session and branch,
    and a plan made before still applies;
  - a deferred tool's definition changing doesn't split;
  - an up-front tool change still does.

  The recorded requests from the check contain Claude Code's full system prompt and this
  container's paths, so they stay out of the repo. The fixture should be synthetic.
