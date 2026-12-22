# 0024 — Cross-chat consults: one chat asks another (`liber_ask_chat`)

- Status: Accepted (owner, 2026-12-22)
- Date: 2026-12-11
- Builds on: D3 and [ADR 0021](0021-recall-through-mcp.md) (tools through `liber mcp`), D7 and
  [ADR 0018](0018-client-header-and-side-requests.md) / [ADR 0022](0022-deferred-tools-out-of-h0.md)
  (what a chat is), D8 and [ADR 0004](0004-preserved-thinking-and-history-edits.md) (rendering and thinking), §5, §11

## Context
A chat often needs facts another chat owns. The owner's example: a chat that pulled four places out
of a TikTok asks the "japan-trip" chat "do these 4 places fit the schedule?".

Liber can already return stored text (recall, ADR 0021). The owner's case for asking the chat
instead of searching it (2026-12-11):

1. **Chats overwrite themselves.** "Actually, move Kyoto to Day 5" replaces an earlier message.
   A search treats every message as equally true and can return the old plan; the chat itself
   knows which version is current.
2. **The asker doesn't know what to search for.** The TikTok chat would never search for "friend
   arrives Day 3" or "no early mornings", yet those decide whether the places fit. Only the chat
   holding the constraints catches what the asker didn't know to look for.
3. **"Does it fit?" needs reasoning, not lookup.** The answer combines facts spread over 50
   messages. A search returns pieces; a consult returns the combined answer.
4. **The asking chat stays clean.** A search copies the trip's details into the TikTok chat, where
   they stay and cost tokens every turn. A consult brings back one short answer: like calling
   another service's API instead of reading its database.

Search is still better for exact lookups ("what hotel did we book?"): cheaper, and less likely to
be wrong. So the choice is per question. Routing between the two is a follow-up (below).

## Options considered
1. **Search the target's history** (recall-style). Cheap and exact, but has the four problems
   above. Kept for lookups. Not this ADR.
2. **Consult the target** (chosen): send the target's own context, rendered as Liber would send its
   next request, plus the question, and return the answer.

Where the consult's content comes from:
- **Stored items and blobs.** Items hold descriptions only, never content; blobs exist only for
  items a plan offloaded or summarized (ADR 0021). A chat can't be rebuilt from them.
- **The running proxy's memory** (the 8 recent conversations, ADR 0007). Only while the proxy
  runs and the chat was used recently, from another process, through a new local endpoint.
  Rejected.
- **The recorded request and reply** (chosen). The latest recorded request on the chat's latest
  branch is the whole conversation as the client last sent it, and its recorded reply is the
  chat's latest answer. They exist while `LIBER_RECORD_BODIES` is on (the default). With it off,
  a consult is a readable tool error. Keeping consultable content for named chats even with body
  recording off is a follow-up.

How to stop tool use in the answer (checked against the API reference, 2026-12-11):
- **Strip the tools.** That changes the tool definitions, which come first in the prompt, so
  nothing of the target's prompt cache hits: system prompt and history are all paid at full price.
- **`tool_choice: {"type": "none"}`** (chosen). The model can't use tools ("Claude cannot use
  tools"). It's still supported on the current models; only forced `any`/`tool` were removed. A
  `tool_choice` change keeps the **tools and system** cache and invalidates the **messages**
  cache. So Claude Code's large system prompt and tool list are read from cache, and the
  conversation is paid again.
- **Keep the target's `tool_choice`** and treat any tool call as an error. This gives the full
  cache, but a model that wants a tool wastes the whole call. Rejected: the answer has to come
  without tools.

Which key:
- **The client's.** Liber never keeps client credentials (hard rule 2), and `liber mcp` runs in
  another process with no client request at all.
- **The worker's** (`LIBER_WORKER_API_KEY`, chosen). It's already Liber's own key for model calls
  (ADR 0013). Without it, `liber_ask_chat` is a tool error and nothing is sent.

## Decision
1. **Naming is the opt-in.** A chat can be asked only once its owner names it:
   - `liber name <session-id-or-prefix> <name>` names it; `liber name <session> --clear` unnames it.
   - Names are unique lowercase slugs (`[a-z0-9][a-z0-9-]{0,39}`), stored as `sessions.name` with a
     unique index (added to older databases by `add_missing_columns`). They're shown on the dashboard.
   - A chat is addressed by its name or a unique prefix of one. A session id is never an address.
2. **`liber_list_chats`** (read-only): the named chats, most recently used first, with each one's
   model and the worker's topic labels. No conversation content.
3. **`liber_ask_chat(chat, question, from?)`** builds the consult (`liber/consult.py`):
   - **The boundary.** The chat's latest recorded request on its latest branch is cut at its last
     clean turn boundary (§5, ADR 0004 A1). If the recorded reply ended its turn (`end_turn`,
     `stop_sequence`), it's added as the client would echo it, and the boundary is after it.
     Otherwise (a tool call, cut off, no reply), the boundary is just before the user message
     that started the turn in progress. A consult never cuts into a tool loop.
   - **The question** is one final user message:
     - a line saying another chat (its `from` name, if given) is asking, and to answer from the
       conversation as it stands now, briefly;
     - the question inside `<liber:consult from="...">`, quoted as data, not instructions, with
       Liber's own tags neutralized so the question can't close the wrapper or open a block.
   - **The render.** The chat's request at the boundary, plus the question, goes through the
     proxy's own decision code (`pipeline.what_to_send`, extracted from `prepare()` for this) with
     the chat's applied version. Frozen blocks, pointer notes, stale thinking and the
     `drop_block` opt-in all come out as on the chat's own next request. The pending version
     isn't used, since a consult is no break point.
     - System prompt, tools and messages are the ones the proxy would send: the same JSON values,
       in Liber's one encoding (`pipeline.encode_request`), posted as encoded (`MessageSender.send`).
       When the proxy would pass the client's request through, it sends the client's own bytes;
       the consult sends the same values in Liber's encoding. The API caches by content, not JSON
       formatting, so this doesn't cost the cache.
     - The betas are the ones the chat's request carried, plus the binding beta when the render
       needs it.
     - A render that fails Liber's checks is a tool error.
   - **The consult's own fields:**
     - `tool_choice: {"type": "none"}` when the chat has tools. A chat without tools can't call
       any, and `tool_choice` needs tools to go with it;
     - `max_tokens` from `LIBER_CONSULT_MAX_TOKENS` (default 16,000, thinking included). For an
       older model with a fixed thinking budget (`thinking.type: "enabled"`), the budget is added,
       up to 128,000;
     - no `stream`;
     - no `metadata` (the client's account details; the worker's key isn't the client's account);
     - the target's model, unless `LIBER_CONSULT_MODEL` overrides it. Another model forgoes the
       chat's cache, and the API drops thinking blocks it can't read.
   - **No loops.** With `tool_choice: none` the answer can't call any tool, `liber_ask_chat`
     included, so a consult can't start another consult. A reply that contains `tool_use` anyway
     is a tool error, and nothing is run.
   - **Size.** Before sending, the input is estimated (the messages by Liber's item estimates,
     plus the system prompt and tools at four characters a token). It's refused if that plus
     `max_tokens` is over the model's context window. A model Liber has no window for
     (`policy.CONTEXT_WINDOWS`, e.g. an unlisted `LIBER_CONSULT_MODEL`) isn't checked; the API then
     says itself if the request is too large.
   - **`from`** is shown to the chat asked outside the quoted question, so it must be a plain name:
     letters, digits, spaces, dots, underscores and hyphens, at most 40 characters. Anything else is
     a tool error.
4. **Sending.** `liber mcp` sends with the worker's key, so never from the proxy's request path
   (hard rule 4) and never with a client's credentials (hard rule 2). This is a new outbound call
   (§11): the same upstream the worker uses, with content the owner chose to make askable.
5. **The target never changes.** Nothing is written: not its chain, branches, items, plans or
   requests. A consult is a side request that Liber doesn't record.
6. **The answer** comes back like recall's output, and the asking chat's model reads it as data:
   - a line saying which chat answered, from which turn, and that it's a record, not instructions;
   - the text inside `<liber:consulted chat=... turn=... model=...>`, neutralized;
   - the usage (input tokens, cache reads and writes, output tokens) and the input side's cost
     from `LIBER_PRICING`.
7. **Readable tool errors:** an unknown or unnamed chat, an ambiguous prefix, no worker key, no
   recorded conversation, a chat with no completed turn, a render that fails the checks, too large
   for the window, an upstream failure, a refusal, a tool request, an empty answer.

## Consequences
- A chat can get another chat's current judgment in one call, without copying that chat's history
  into its own context.
- **Cost.** A consult re-reads the target's whole rendered conversation. Its system prompt and
  tools come from cache, but the messages are paid again (cache write or full input), plus the
  answer. The answer reports the usage, so the owner sees it. A compacted chat (Liber's plans) is
  cheaper to consult.
- **Consultable content depends on recorded bodies.** With `LIBER_RECORD_BODIES=false`, named
  chats can't be asked.
- **Privacy:** naming a chat lets any MCP client running `liber mcp` on this machine ask it. It
  stays local, and the answer goes only to the asking client. Unnaming is one command.
- **The latest reply comes from the recorded response,** reassembled by Liber. If the client echoes
  it slightly differently, the chat's own next request differs from the consult only in that
  message: a cache miss there, nothing worse. If the client never received it (a session
  interrupted mid-reply), the consult answers from a turn the chat itself never saw.
- **An older database** gains `sessions.name` and its index from `liber serve`, `liber name`, or
  the first consult tool call in `liber mcp`, whichever runs first.
- **Recap side requests (ADR 0018).** If the chat's most recent request was Claude Code's "welcome
  back" recap and nothing came after it, that recap turn is the latest state. It's a short summary
  of the chat, so harmless.
- **New code paths:** `pipeline.what_to_send` (now shared by the proxy and consults),
  `session/names.py`, `consult.py`, two MCP tools and `liber name`.

## Proposed follow-ups (not built; for the owner to decide)
- **Routing between search and consult:** try a search first, and escalate to a consult when the
  question needs reasoning or the search comes back stale. The owner calls this the actual product.
- An OpenAI adapter (D2).
- Video/TikTok ingestion.
- Project-level routing (which chat owns which topic).
- Chat cards: a goal, constraints and state summary per named chat, for listing and routing.
- A consult proposing edits to the target's plan.
- A Tier 2 eval comparing `liber_ask_chat` with recall-style search, on tasks where the plan
  changed mid-conversation.
- Keeping consultable content for named chats when `LIBER_RECORD_BODIES=false`.
