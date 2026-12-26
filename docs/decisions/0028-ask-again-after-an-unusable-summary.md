# 0028 — Ask once more when a summary reply can't be used

- Status: Accepted (owner, 2026-12-25)
- Date: 2026-12-25

## Context
The worker gave up on an exchange after a single reply it couldn't use, and didn't try it again until
the proxy restarted (ADR 0013, decision 7). Until then `liber plan create` refuses every summary that
covers the exchange, so one bad reply keeps a chat from being summarized past that point.

It happened in the owner's Tier 2 run of 2026-12-25, where Claude Haiku 5.5 writes the summaries by
default: `worker_gave_up error=ModelReplyRejected what=summary`. A missing summary can cost a Tier 2
repeat every condition that uses Liber. It's rare: none of the 56 repeats in the two saved runs lost
one. The log named the error but not what was wrong with the reply, so the cause isn't known.

## Options considered
1. **Keep giving up after one reply.** A rare bad reply blocks a chat until a restart.
2. **Ask once more, right away (chosen).**
3. **Retry as for an outage** (four calls, with waits). There is no overload to wait out, and a
   reply that keeps failing would be paid for four times.
4. **Raise the token limit,** which the
   [API docs](https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons) suggest
   for a reply that is cut off. The longest of the 168 summaries in the saved runs has 113 words,
   roughly 200 of the 1,024 tokens allowed. So a reply that is cut off most likely went wrong rather
   than ran long, and more room wouldn't help.
5. **Forget the failure at the chat's next request.** An exchange that always fails would then be
   paid for on every request.

## Decision
- A reply Liber can't use is asked for once more: the same request, right away. That covers a reply
  that is cut off, isn't JSON, has the wrong shape or an empty field, or stops with
  `schema_enforcement_failed`. After a second one the worker gives up until a restart, as before. The
  same goes for carry-forward notes.
- **A refusal isn't asked for again.** The docs advise changing the request or trying another model.
- Outages are counted apart: their retries (after 1, 2 and 4 s) are unchanged.
- **The log says why.** `worker_retry` and `worker_gave_up` carry a `reason`, such as
  `stop_reason max_tokens`. Only Liber's own words are logged. Any other error is logged by name
  only, because its message can quote the conversation.

## Consequences
- At most one more call each time the worker writes a summary or its notes, and only after a bad
  reply: up to about 0.2 cents on Haiku 5.5.
- This changes ADR 0013, decision 7 ("a reply of the wrong shape" isn't tried again).
- One more try helps if bad replies come at random. If an exchange fails every time, the chat is
  still blocked there until a restart.
- **Revisit when the log shows reasons.** If `worker_gave_up` still appears with `stop_reason
  max_tokens`, look at option 4 again.
