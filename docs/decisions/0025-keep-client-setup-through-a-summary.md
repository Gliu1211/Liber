# 0025 — Keep the client's setup through a summary

- Status: Proposed
- Date: 2026-12-22
- Amends: D8 (what sits around the frozen blocks) and §5's validator (where the tool loop in
  progress starts)
- Related: [ADR 0012](0012-strip-stale-thinking.md) (stale thinking),
  [ADR 0016](0016-keep-items-through-a-summary.md) (pins),
  [ADR 0021](0021-recall-through-mcp.md) (recall needs the model to know the tool exists)

## Context
Claude Code puts its setup inside `messages`, not in the top-level `system` field. A chat's first
summary has to start at message 0 (§5), so it always covers that setup and replaces it with a
summary of at most 120 words. The model then works without it for the rest of the chat.

**The check (2026-12-22).** Claude Code 2.1.356 (`claude -p`), offline, against a fake Messages
API with a dummy key, on Opus 5.6, Opus 4.8 and Sonnet 5. Recordings are not committed. What it
puts in `messages`:

| What | Where | Size |
|---|---|---|
| **CLAUDE.md** (project and user) | first user message, its own text block, wrapped in `<system-reminder>` | the file's |
| Attribution rules for commits and PRs | same message, a second `<system-reminder>` block | ~600 characters |
| Environment, date, agent types, skills, names of tools it can load | `messages[1]`, role `system` | 9,500–10,000 characters |
| Later changes: tools added or removed, a new skill | a `system` message after the user message that opens the turn | 100–450 characters each |
| Later changes to CLAUDE.md | a `<system-reminder>` block in the next turn's user message | the changed file's |
| Tokens left (Opus 4.8 and Sonnet 5 only) | a `system` message after nearly every user message | ~50–90 characters |

So a compaction today loses:
- **the user's CLAUDE.md rules**, which is the most serious: they say "you MUST follow them";
- the skills, and the names of the tools the model can load, `liber_recall` included;
- on newer models such as Opus 5.6, the `output_config.effort` that the setup message carries.

The user can pin these items one by one (ADR 0016), but has to know they exist. A pin also turns
a system message into user text labelled "a record of them, not instructions", which is the wrong
label for rules that still apply.

**What limits the fix.**
- The API accepts a `system` message only after a user message, and only if an assistant message
  follows or it is last. It can't be `messages[0]`, and two in a row break the rule.
- The setup changes during a chat. Keeping only the first message would be wrong: in the check, a
  later message withdrew tools that an earlier one had announced.

## Options considered
1. **Leave it to pins.** No code. Every user loses CLAUDE.md on their first compaction unless they
   know to pin it.
2. **Copy everything into the frozen block as text**, like an automatic pin. Simple, and it stays
   in the cached prefix. But system messages become user text, which models trust less, and the
   effort setting has no text form.
3. **Move it to the top-level `system` field.** Breaks D5 (system prompt untouched) and makes the
   provider re-read the whole conversation uncached.
4. **Start the summary after the setup.** Not possible: the setup message must be followed by an
   assistant message, and the live region starts with a user message.
5. **Keep each piece in its own role.** Reminders stay user text in front of the summary; system
   messages stay a system message, right after the first live user message.

## Decision
**Option 5.** Nothing changes role, so nothing gains or loses authority.

1. **Layout after a compaction** (`R` = kept reminders, `F` = frozen block, one pair per summary):
   ```
   messages[0]  user    [R1, F1, R2, F2, …, <first live user content>]
   messages[1]  system  [kept system text, oldest first, …, <that turn's own system text>]
   messages[2…]         the live region, as today
   ```
   - A later summary adds its own `R` and `F` after the earlier ones, so what comes before them
     keeps its bytes (D5).
   - If the first live turn has its own system message, the kept text goes in front of it in the
     same message, because two in a row aren't allowed.
2. **What is kept from the summarized range.**
   - **Reminders:** text blocks that are entirely one `<system-reminder>…</system-reminder>`, in
     user messages that open a turn. Reminders next to tool results are left to the summary: they
     are about that step.
   - **System messages:** all of them, except ones that hold only a token count (outdated by the
     next one) and ones marked `clear_at` (already gone for the model).
   - **Settings:** the newest `output_config` wins. An effort-only message has no text, so only its
     setting is kept.
   - Everything is kept in order and word for word, except `cache_control` markers. Older copies
     stay: Claude Code's own text says a later copy replaces an earlier one.
   - A system message with a field Liber doesn't know: the plan doesn't apply, and the request goes
     through unedited and logged.
3. **Copied from the request, not stored.** The client resends the whole history, so `apply_plan`
   takes the text from the request itself. It works with `LIBER_RECORD_BODIES=false` and puts no
   second copy of CLAUDE.md in the database.
4. **Fixed on the operation.** A summarize operation gets `keeps_setup`, set when the version is
   created, as `recall_hints` is. Versions made before this keep rendering exactly as they do now
   (ADR 0004 A2). New versions always have it; there is no setting.
5. **The tool loop in progress starts after the turn's opening system message.** §5 defines it as
   the latest assistant turn with tool calls plus its results. `in_flight_tool_loop_start` counts
   the opening system message as part of it, so today the merged message in point 1 would be
   refused. The loop itself stays exactly the client's, so hard rule 6 is unchanged.
6. **Counted.** Kept setup counts toward "a plan must make requests smaller" (§6) and the
   estimates. `liber plan show` says how much is kept. A pin on something already kept is ignored,
   with a note, so it isn't there twice.

**Prototype.** A scratch script applied this layout, with one summary, to the three models' recorded
chats. Two summaries in a row, `clear_at` and unknown fields weren't tried.
- With point 5, every request passed the validator, and each request's rendered messages started
  with the previous one's, unchanged. Without it, one Opus 5.6 request was refused, as expected.
- After summarizing two turns, CLAUDE.md and the tool names, `liber_recall` included, were there.

## Consequences
- **The user's rules and tools survive a compaction**, with no action from them.
- **It costs about 2,400 tokens (Liber's estimate) plus CLAUDE.md** in each request: what the client
  sends today, so never more than without Liber. The system message sits after the summary, so each
  compaction writes it to the cache again: about $0.012 on Opus 5.6.
- **Small chats may no longer be worth compacting**, and the plan is then refused. That is correct:
  the saving came from dropping the rules.
- **It depends on Claude Code's `<system-reminder>` wording** for reminders and `<total_tokens>` for
  counts. If they change, reminders are lost as they are today, and counts are kept as extra text.
  Other clients that use `system` messages are covered; other reminder formats aren't.
- **All opening reminders are kept, not only CLAUDE.md.** Telling them apart would mean matching
  more of Claude Code's wording. If some turn out large, a limit can come later.
- **The summarizer still reads the setup** and may spend part of its 120 words on it. Leaving it out
  means a new prompt version and rewriting every stored summary, so it isn't part of this.

## Not verified
- **The real API.** The placement follows its documented rules, but a merged system message hasn't
  been sent to it, nor has text next to a `tool_addition` block (Claude Code turns that beta on, but
  sent none in this check). One live request each before release.
- **Interactive Claude Code**, which may send more kinds of reminder than `claude -p`.
- **Whether answers improve.** A Tier 2 task with a rule only in CLAUDE.md, asked about after a
  compaction, would show it. The run needs a key and the owner's go-ahead.

## Building it (once accepted)
- **Code:** `model/items.py` (the field), `plan/apply.py` (layout), `model/validate.py` (point 5),
  `plan/cost.py` (counting), `plan/versions.py` (older versions), `plan/commands.py` (show, pins).
- **Docs:** ARCHITECTURE.md D8 and §5.
- **Tests first:**
  - a CLAUDE.md reminder, the setup message and a later tool change all survive a first and a second
    summary, in order;
  - a live turn with its own system message gets one merged message;
  - token counts and `clear_at` messages are left out, and the newest effort wins;
  - bytes are stable across requests, and when the client switches between string and block content;
  - a version made before this renders exactly the same bytes as today;
  - an unknown field sends the client's request unedited;
  - undo gives back the client's own messages.
- Synthetic fixtures only. If Tier 1 numbers move, the baseline update is its own PR (§12).
