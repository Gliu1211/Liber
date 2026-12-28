# 0027 — Go back when the API rejects a plan

- Status: Accepted (owner, 2026-12-25)
- Date: 2026-12-25
- Adds to: ARCHITECTURE.md §3 (what Liber does when the API answers), §4 "Edit plans" and §6. No hard
  rule changes.
- Related: [ADR 0012](0012-strip-stale-thinking.md) (what an undo costs),
  [ADR 0018](0018-client-header-and-side-requests.md) (Claude Code's side requests),
  [ADR 0020](0020-suggested-plans.md) (automatic plans),
  [ADR 0025](0025-keep-client-setup-through-a-summary.md) (two request forms the real API hasn't
  seen yet)

## Context
Liber checks every request it edits before sending it (§5). If a check fails, the client's own
request goes out instead (hard rule 1). Nothing says what to do when Liber's checks pass and **the
API** answers with a 400.

Today Liber does nothing. A plan version takes effect just before its first request is sent, so after
the 400 it is still in effect, and every later message is sent the same way and rejected again.

The real API hasn't rejected a compacted request so far (none in the saved Tier 2 runs). It could:
ADR 0025 sends two forms nobody has tried on it, and newer models reject something the worker used to
send (ADR 0026).

**The check (2026-12-25).** Offline: Claude Code 2.1.358 and the Python SDK 2.6.0, through
`liber serve`, to a stand-in API that rejects every request holding a summary. The error texts are
made up. What happens today depends on how the client reacts to the error:
- **The chat is stuck.** Every message fails with `API Error: 400 …` until the user runs
  `liber plan undo`. Seen with the SDK, and with Claude Code for one of the three error texts tried.
- **The plan is lost without a word.** For the other two, Claude Code rewrites its own request and
  tries again. It drops the reasoning written so far, or moves its setup so that Liber sees a new chat.
  The plan no longer fits and isn't used again, while `liber plan show` still lists it as applied.
- **Undo gets a stuck chat going, at a price.** It leaves out all reasoning written so far (ADR 0012),
  so the prompt cache starts over as well.

## Options considered
1. **Leave it as it is.** The user has to know about `undo`, and an unattended run just fails.
2. **Run `undo` automatically.** Little code, but it costs the reasoning and the cache for a plan that
   never worked.
3. **Put the exact earlier state back and let the client try again (chosen).** The model wrote nothing
   with the rejected version, so the chat goes on as if the plan had never been applied. There is one
   exception, for errors about reasoning (see Consequences).
4. **Liber sends the client's own request itself after the 400.** The client never sees an error, and
   if that request is rejected too, the plan wasn't to blame and can stay. But it is a second call on
   the request path, which hard rule 4 rules out.
5. **Try each plan in the background first.** Needs the worker's API key, which is optional, and the
   free token-counting call may not check the same rules (not tried).

Options 3 and 4 were tried in a throwaway copy of Liber, with the error text that leaves Claude Code
stuck:

| After the 400 | Claude Code, Opus 5.6 | Claude Code, Haiku 4.5 | Python SDK | Client that never tries again |
|---|---|---|---|---|
| Today | stuck | stuck | stuck | stuck |
| 3, with the 400 passed on as it is | goes on | one message fails | one message fails | one message fails |
| **3, plus a "try again" header** | goes on | goes on | goes on | one message fails |
| 4 | goes on | goes on | goes on | goes on |

With 3 and 4, the next request started with every message sent before the plan, unchanged. On Opus 5.6
that includes the reasoning (the stand-in's Haiku chats have none). It also held for going back to an
earlier plan. After an undo on Opus 5.6, only the first 2 of 12 messages were unchanged.

## Decision
**Option 3, with the header.** Until the API has accepted a request with the new version, nothing
depends on that version, so going back loses nothing.

1. **On trial.** A version is on trial from the moment it takes effect. Meanwhile Liber keeps the last
   accepted state: which version was in effect, and since which message.
2. **Accepted.** Either of two signs ends the trial, and the version stays:
   - The API answers a request that used the version with a 2xx. Liber notes this before it passes the
     answer on. If that write is lost, it tries again when it stores the request's record.
   - A request holds a reply written since the version took effect. This is for a note that was lost
     for good. It is also checked just before another version takes effect. Liber can't tell what a
     reply was written with, so any reply counts.
3. **Rejected.** A 400 to a request that used a version on trial. Liber puts the kept state back and
   notes the rejection, *before* it passes the answer on: a client can try again within a few
   hundredths of a second. A version still pending is dropped, because it was made from the rejected
   state.
4. **The answer then says `x-should-retry: true`**, a header Anthropic's SDKs
   [follow](https://platform.claude.com/docs/en/api/errors). The API can send `false` with a 400
   ([an example](https://github.com/anthropics/anthropic-sdk-typescript/issues/648)), since the same
   request would only fail again. Here the repeat goes out without the rejected version, so Liber
   replaces the value. The status and the message stay the API's. Liber does this only when that
   version is no longer in effect. Otherwise the client repeats a request that can't work: Claude Code
   was still trying after 45 seconds.
5. **If going back fails** (the database is locked, say), the answer is passed on as the API sent it.
   The chat is then no worse off than today.
6. **Two requests at once.** If the API rejects one and accepts the other, the version stays, or comes
   back: a reply written with it may be in the chat now.

**Which requests count.** A request *used* a version if Liber sent it the way that version has it. After
an undo to version 0, that is the full history without the old reasoning (ADR 0012). A fallback, sent
because one of Liber's checks failed, doesn't count. Claude Code's recap after a break (ADR 0018) does:
it is the whole chat plus a prompt, so a version can even take effect on it. Any other side request that
Liber sees as the same chat counts too. Titles don't: they are separate chats to Liber.

**Only a 400 counts**, whatever its cause. Other statuses (login, rate limit, overload) and a lost
connection say nothing about the plan, so it stays on trial.

**A later 400 changes nothing.** Once a version is accepted, a 400 probably has another cause, and going
back would cost the reasoning written since. `liber plan undo` stays the way out.

**What the user sees.** In the chat: nothing, or about a second of "retrying"; with a client that never
tries again, one error. `liber plan show` and the dashboard say "The API rejected plan version 2, so
this chat went back to version 1", with the API's message if Liber records bodies, until another version
takes effect. For an undo they say "The API rejected the undo to version 1, so this chat is still on
version 2". `liber serve` logs a warning.

**Liber doesn't make the same plan again.** After a rejected plan, the chat gets no suggestion and no
automatic plan until another version takes effect. Otherwise auto-apply would repeat the rejected plan
on every turn. The user can still make a plan by hand. A rejected undo doesn't stop suggestions.

## Consequences
- **Two hard rules pull in different directions here.** Rule 1 says to send the original request when
  Liber fails; rule 4 forbids a second call on the request path. Option 3 keeps rule 4 and leaves the
  sending to the client. With a client that never tries again, the user sees one error, and the next
  message works. Option 4 would follow rule 1 to the letter, but needs an exception to rule 4. It can
  still be added later, on top of this.
- **After an error about reasoning, the reasoning is lost anyway.** Claude Code then removes its
  earlier reasoning by itself before it tries again. So the prompt cache starts over, an earlier plan
  no longer fits, and there is no compaction to show for it. Only option 4 would prevent that.
- **Something else can cost a plan.** Some 400s have nothing to do with the plan: a bad image, or a spend
  limit the user has set. If one hits a plan's first request, the plan is marked as rejected and has
  to be made again. The API's message shows the real reason.
- **An undo is on trial too.** If the full chat has become too long, the API rejects it and Liber
  returns to the compacted version.
- **Two rare gaps are left:**
  - A fallback is answered during a trial. Its reply counts as a sign (rule 2), so if the API then
    rejects the version, the chat is stuck, as today.
  - Both notes of an acceptance are lost, and the user goes back to an earlier point in the chat and
    gets an unrelated 400 there. Liber then takes back a version that the other branch depends on. That
    branch fails until a new plan takes effect.
- **Privacy:** the API's message can quote the request. It stays where it is today, in the request's
  own record, which leaves it out with `LIBER_RECORD_BODIES=false`. The log never gets it.
- **Cost:** one more small database write for each version, before its first accepted answer is passed
  on.

## Not verified
- **The real API.** What Claude Code does depends on the wording of the error, and these were made up.
  That the prompt cache is used after going back follows from the unchanged messages; it wasn't
  measured. The API docs on errors, rate limits and pricing don't say if a rejected request is billed.
- **Other clients, and other versions of Claude Code.** Its interactive screen was tried with two of the
  three error texts, not with the one about reasoning.
- **The rarer cases**, such as a recap, a lost database write or two requests at once, were replayed in
  the throwaway copy with made-up chats, not with a real client.

## Building it (once accepted)
- **Code:** `session/store.py` (nullable columns on `plans` for the kept state and the rejected
  version), `plan/versions.py` (keep, accept, go back), `pipeline.py` (did this request use a version
  on trial, and does it hold a reply written since?), `app.py` (act on the status before passing the
  answer on), `plan/suggest.py`, `plan/commands.py` and the dashboard.
- **Docs:** ARCHITECTURE.md §3, §4, §6, §8 and §10, and the note in `proxy/forward.py` that the client
  gets the API's headers as sent.
- **A version still takes effect before its first request is sent.** If it waited for the answer and
  that write failed, the model's reply would build on an edit Liber doesn't know is in use.
- **Look for a reply, not for the same request.** If a version's first request fails for another reason,
  Claude Code sends that message again as one with the next. A rule that waited for the same request
  left the chat stuck.
- **Tests first**, offline:
  - after a rejection, the next request is byte for byte what it would have been without that version,
    with and without an earlier plan;
  - the state is back before the client gets the answer, and the header is there once, also when the API
    sent `false`;
  - any other status, a 400 once there is a reply, a fallback, or a request the version didn't fit:
    nothing changes;
  - the first request fails for another reason, and the API rejects the next message, whether it was
    merged with the failed one or sent from an earlier point in the chat: Liber goes back;
  - a recap as the first request: accepted, rejected or overloaded;
  - a lost database write, when going back or when noting an acceptance: the chat goes on, also when
    another version takes effect next, or the user goes back in the chat;
  - a second version takes effect before the first got any answer: Liber returns to the last state the
    API accepted;
  - an undo or a new plan made during the trial, and a rejected undo;
  - two requests at once: both rejected, or one accepted, in either order;
  - no suggestion and no automatic plan after a rejected plan until another version takes effect;
  - what `plan show`, the dashboard and the log say, with and without recorded bodies;
  - in a database from before this, versions already in effect count as accepted.

## Notes from building it (2026-12-28)
- **Privacy: what this ADR says about today was wrong.** Liber stored the API's whole error, message
  included, even with `LIBER_RECORD_BODIES=false`, and logged it. The build makes the sentence true:
  outside the response body, an error is now recorded and logged only by its type. So the message of an
  error that arrives in the middle of a streamed reply is no longer kept anywhere.
- **Which replies count (rule 2).** Liber knows when it first saw a message, but not when a reply was
  written. So a reply counts if the user's message it answers came in since the version took effect,
  and if the version fits the chat it stands in. After a message that was sent before and then again,
  it doesn't count: the client may have kept the older reply. The gap left by a fallback (Consequences)
  is also there for a request that went out unedited because of the client's own settings, or because
  Liber doesn't know the model.
- **Another branch during a trial.** The user goes back in the chat, past the messages the version is
  about, and goes on from there. Such a request now goes out the way the kept state has it. With
  Liber's usual rule it would lose its earlier reasoning, and once Liber went back, its reply would no
  longer fit. If the version is accepted instead, the usual rule is back from that branch's next turn.
- **A tool loop goes on the way it began.** While a loop runs on one branch of a chat, the version in
  effect can change on another. The loop's reasoning then no longer fitted, so the API dropped it, or
  rejected the loop's next request where dropping can't be asked for (Sonnet 5.5 with `between_tools`).
  That is older than this ADR, but a trial's end was one more way to get there. Liber now remembers how
  each turn went out, and sends the rest of its loop the same way. It does so for the latest 100 turns
  of all chats, in memory only. A loop it doesn't remember still has the old problem: after a restart
  in the middle of it, say, or if the turn's own request was a fallback. A request in a loop therefore
  says nothing about a version on trial, nor does a reply to tool results.
- **Going back waits for the database (rule 5),** up to 5 seconds. The rest of the request path gives up
  after a tenth of a second, so that Liber never slows a message down. Here the message has already
  failed: waiting costs nothing, and giving up would show the user the error.
- **Undoing a version that got no answer** leads to the version that was kept. If the API rejects that
  request too, the reasoning the undo left out comes back, but the version in effect is the same. So
  the answer doesn't say "try again" (rule 4), and no rejection is shown.
- **A 400 for a version that is no longer in effect** (another one took effect first, or another request
  was rejected first) also gets `x-should-retry: true`, as rule 4 says. The exception is the kept
  version. The API has accepted that one since, so the 400 has another cause, and where the newer
  version doesn't fit, the same request would go out just as before. A 400 that takes nothing back
  isn't logged or shown as a rejection.
- **A plan made while a request is being prepared** (a few milliseconds) replaces the version that
  request was about to use. The request then went out with a version that never took effect, so its
  reply didn't fit the next one. That is older than this ADR. Now the request goes out with the version
  that is in effect, also if the API rejected one in that moment.
