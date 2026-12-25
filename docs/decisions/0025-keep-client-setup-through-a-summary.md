# 0025 — Keep the client's setup through a summary

- Status: Accepted (owner, 2026-12-22)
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
   - "First live" means the first user message actually sent, as for frozen blocks today: if a plan
     deletes the first live exchange, the kept setup goes with the next one.
   - The system message is always sent as a list of blocks, so its bytes don't depend on how the
     client wrote it.
2. **What counts as setup.**
   - **Reminders:** text blocks that are entirely one `<system-reminder>…</system-reminder>`, in
     user messages that open a turn. Reminders next to tool results are left to the summary: they
     are about that step.
   - **System messages:** every block of all of them, except ones that hold only a token count
     (outdated by the next one), ones marked `clear_at` (already gone for the model), and ones with
     a field Liber doesn't know.
   - Everything is kept in order and word for word, except `cache_control` markers. Older copies
     stay: Claude Code's own text says a later copy replaces an earlier one.
3. **Decided once, when the version is created.**
   - A new nullable column on `items`, `setup`, says `reminder`, `system` or `no`. It is filled in
     when Liber records the message; no text is stored. The database rows hold no text, so without
     it neither `plan create` nor the estimates could tell what will be kept.
   - The summarize operation gets `setup_item_ids: tuple[str, ...] | None`. `None` means a version made
     before this; an empty tuple means a new one with nothing to keep. `apply_plan` copies those
     blocks from the request, which always holds the whole history. So it works with
     `LIBER_RECORD_BODIES=false`, and CLAUDE.md isn't stored a second time.
   - Rows from before this have no value, and Liber only records messages it hasn't seen
     (`register_new_messages`), so they need their own step: once per chat, the background write that
     logs a request also fills them in. The request path does no extra work. Until then
     `plan create` refuses a summary and says to send a message first.
   - Versions made before this render exactly as they do now (ADR 0004 A2). The next summary in such
     a chat also keeps the setup lost by its older summaries, the ones with `None`. So these ids may
     come from any message up to the summary's end, unlike pins. The restored text counts too, so
     that summary can be refused for not making requests smaller.
4. **The user still decides.** An item the plan deletes or offloads, before or in the same command,
   isn't kept. That is how to leave out a large one. A pin on something already kept is ignored,
   with a note, so it isn't there twice. Once the summary is in effect, the way to remove a kept item
   is to undo and create the plan again: a later delete inside a summarized range has no effect today.
5. **Merging into the turn's own system message** (two in a row aren't allowed).
   - Kept text goes first, then the turn's own blocks, unchanged.
   - `output_config` is taken whole from the newest message that has one, so the turn's own wins. It is
     read from the request's own system messages in the summarized range, since a setting isn't an
     item; ones left out by point 2 don't count. If only a setting is left to keep, the message is
     effort-only (empty content). Operations with `None` never add one.
   - If the turn's own message has `clear_at` or a field Liber doesn't know, merging could clear or
     change the setup, so the plan doesn't apply. The request then takes today's path for a plan that
     doesn't fit (the next candidate, ending at the empty plan), and `edit_skipped` says why. Claude
     Code sent no such message in the check.
6. **The tool loop in progress starts after the turn's opening system message.** §5 defines it as
   the latest assistant turn with tool calls plus its results. `in_flight_tool_loop_start` counts
   the opening system message as part of it, so today a merged message would be refused. The loop
   itself stays exactly the client's, so hard rule 6 is unchanged.
7. **Counted.** Kept setup counts toward "a plan must make requests smaller" (§6) and every
   estimate. `liber plan show`, suggestions and the dashboard show it as kept, with its
   size, and `plan show` names any system message left out for a field Liber doesn't know.

**Prototype.** A scratch script applied this layout, with one summary, to the three models' recorded
chats. Two summaries in a row, deletes, `clear_at` and unknown fields weren't tried.
- With point 6, every request passed the validator, and each request's rendered messages started
  with the previous one's, unchanged. Without it, one Opus 5.6 request was refused, as expected.
- After summarizing two turns, CLAUDE.md and the tool names, `liber_recall` included, were there.

## Consequences
- **The user's rules and tools survive a compaction**, with no action from them.
- **On Opus 4.8 and Sonnet 5 it does nothing until another bug is fixed.** A pending plan never takes
  effect there, because every turn's first request ends in a system message (PROGRESS, 2026-12-22).
  That fix is its own PR and should come first.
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
- **Tools the model already loaded.** If Claude Code loads them through blocks inside tool results,
  summarizing those results may unload them. Their names stay listed, so the model can load them again.
- **Adding and withdrawing a tool in one message**, which merging can produce if a client uses
  `tool_addition` and `tool_removal` blocks.
- **Interactive Claude Code**, which may send more kinds of reminder than `claude -p`.
- **Whether answers improve.** A Tier 2 task with a rule only in CLAUDE.md, asked about after a
  compaction, would show it. The run needs a key and the owner's go-ahead.

## Building it (once accepted)
- **Code:** `session/store.py` and the code that records items (the column), `model/items.py` (the
  field), `plan/apply.py` (layout), `model/validate.py` (point 6), `plan/cost.py` (counting),
  `plan/commands.py` (create, show, pins), `plan/suggest.py`, the dashboard, and `evals/tier1.py`,
  which builds its own summaries.
- **Docs:** ARCHITECTURE.md D8, §4 and §5.
- **Tests first:**
  - a CLAUDE.md reminder, the setup message and a later tool change all survive a first and a second
    summary, in order;
  - a live turn with its own system message gets one merged message, also when that turn is the one
    in progress, mid-loop;
  - token counts and `clear_at` messages are left out, and the newest effort wins;
  - a deleted or offloaded setup item isn't kept, and a deleted first live exchange doesn't lose it;
  - bytes are stable across requests, and when the client switches between string and block content;
  - a version made before this renders exactly the same bytes and gets no effort message, a new one
    with nothing to keep behaves as new, and the next summary restores the old one's setup once;
  - a database without the column opens, and its rows are filled in after the chat's next request;
  - `clear_at` or an unknown field on the live turn's message: the plan is skipped with a reason; an
    unknown field inside the summarized range: `plan show` says it was left out;
  - a plan that no longer makes requests smaller once the setup is counted is refused;
  - a consult (ADR 0024) whose question becomes the first live user message is valid;
  - undo gives back the client's own messages.
- Synthetic fixtures only. If Tier 1 numbers move, the baseline update is its own PR (§12).

## Notes from building it (2026-12-22)
Details the decision left open, or that the API docs settled:
- The column has a fourth value, `unknown_field`, for a system message left out for a field Liber
  doesn't know. Without it `plan show` couldn't name those messages: the rows hold no text.
- `clear_at: "never"` is the API's default, the same as no `clear_at`, so such a message is kept.
- A token count that also carries `output_config` holds more than a count, so it is kept.
- (2026-12-25) A token count is left out in every form Claude Code 2.1.358 writes it: bare, or inside
  `<system-reminder>` tags (Sonnet 5). On Haiku 4.5 and Opus 4.7 the whole setup is reminders in the
  user message, with a new count each turn, so the rule covers reminders too.
- (2026-12-25) Point 3 says CLAUDE.md isn't stored a second time. That holds for the plan version only:
  recall keeps the originals of everything summarized except thinking (ADR 0021), so the kept setup too.
- An empty text block (an effort-only message written as `"content": ""`) isn't kept: only its setting.
- If the first live turn has several system messages in a row, the kept setup joins all of them.
- Only the items the user names are left out. Deleting a system message empties it, which drops its
  whole exchange while that is live (§4); once a summary covers it, the rest of its setup is kept.
- A block that mentions the reminder tags is still one reminder, unless one closes and another opens.
- An effort-only message with an unknown field has no item, so `plan show` can't name it.
- Setup the user had pinned in an older summary is restored as well, since the pin labels it "a record,
  not instructions". Its text is then there twice.
