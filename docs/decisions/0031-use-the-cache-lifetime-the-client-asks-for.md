# 0031 — Use the cache lifetime that the client asks for

- Status: Accepted (owner, 2026-12-28)
- Date: 2026-12-28
- Amends: §6's idle break point, [ADR 0012](0012-strip-stale-thinking.md) (its "Branches and idle time")
  and [ADR 0020](0020-suggested-plans.md) (when a waiting plan applies on its own)

## Context
The API keeps a conversation in its prompt cache for five minutes or for one hour. The client asks for one
or the other in the cache markers of each request
([docs](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)). Claude Code asks for one hour
with a Claude subscription, and for five minutes with an API key
([docs](https://code.claude.com/docs/en/prompt-caching)).

Liber always assumed five minutes. In a chat on the one-hour cache, that was wrong twice:
- **A waiting plan applied too early.** It waits for a break long enough for the cache to expire, because
  applying it costs nothing extra then. After a break of 6 to 60 minutes the cache was still there, so
  the user paid the one-time cost they had chosen to avoid.
- **The price shown was too low.** Writing to the one-hour cache costs 2 times the input price, not 1.25
  times. The plan in ADR 0030's first example costs $0.22 once, not $0.13.

Liber also measured a break from the last request on the branch that the new one continues. Claude Code's
side requests (a recap, `/btw`, `/compact`) each end a branch of their own. So after two of them, Liber could
take a chat for unused that had just been read from the cache, with either lifetime.

One request alone doesn't say how long a chat is kept. This is what Claude Code 2.1.358 asks for (checked
offline, with made-up logins and a stand-in API):

| Request | Subscription | API key |
|---|---|---|
| A normal turn, `/btw` | 1 hour | 5 minutes |
| `/compact`, and the recap it writes three minutes after the user leaves | 5 minutes | 5 minutes |
| A session title | no marker | no marker |

So in a one-hour chat, the last request before a break can ask for five minutes, and so can the first one
after it.

## Options considered
1. **Read only the current request.** After a recap, or at a `/compact`, a plan would apply too early again.
2. **Take it from the API's reply,** which says how much was written for how long
   (`usage.cache_creation`). That is known only after the answer, needs another database write before the
   next request, and says nothing when a request only reads from the cache.
3. **Leave it to the user.** `LIBER_IDLE_APPLY_SECONDS=3600` fixes the break but not the price. It is also
   one value for every chat, and Claude Code's subagents use five minutes even with a subscription.
4. **Tell side requests apart** by where Claude Code puts their marker. That is one client's habit. If it
   changes, Liber would be wrong and nobody would notice.
5. **Read every request, and keep track of the cache as the API does (chosen).**

## Decision
1. **Liber reads the lifetime from the markers on the messages,** or from the request's own marker
   (automatic caching). Markers on the system prompt and the tools don't count, because a plan changes
   nothing there. If a request asks for both lifetimes, the longer one counts (`model/cache_lifetime.py`).
2. **It is stored with the chat's latest request** (`branches.cache_seconds`) and changes as the API's
   cache does:
   - While the cache is there, the longer lifetime counts. Reading an entry renews it for the time it was
     written for.
   - Once it has expired, the next request writes everything again, for as long as that request asks.
3. **A waiting plan applies on its own after a break longer than that.** Five minutes if Liber doesn't
   know, which is the API's default. The break counts from the chat's latest request on any branch: a plan
   counts for the whole chat, so applying it while another branch is cached would cost that branch its
   cache.
4. **`LIBER_IDLE_APPLY_SECONDS` still decides if it is set.** It is now unset by default.
5. **The price is for the cache the chat uses.** Every model on the
   [price list](https://platform.claude.com/docs/en/about-claude/pricing) charges 2 times its input price
   for a one-hour write. So Liber calculates it, and a table set in `LIBER_PRICING` still loads as it is.
   A consult is priced by what the API says it wrote for how long.
6. **The texts name the cache and the break** (`liber plan show`, `liber plan suggest`, the dashboard). If
   the setting is shorter than the lifetime, they no longer promise that applying costs nothing extra.

## Consequences
- With a Claude subscription, a waiting plan now needs a break of over an hour. `liber plan apply` applies
  it at the next turn instead, at the price shown.
- **Claude Code can get there first.** While it's open and the computer is awake, it compacts a chat on the
  one-hour cache by itself, once the context has reached 200,000 tokens and about an hour has passed since
  the last request ([docs](https://code.claude.com/docs/en/settings-reference#idlecompaction)). It does that
  before the cache expires, and the next message then sends its summary instead of the chat. So a plan
  waiting in that chat doesn't take effect. Either apply the plan at the next turn, or set
  `"idleCompaction": false` in Claude Code's settings.
- **Where Liber can be wrong, a plan usually waits too long, which costs nothing extra.** A chat that moves
  from one hour to five minutes for good (Claude Code does that when a subscription's limit is used up and
  usage credits pay) counts as one hour until its first break of over an hour. Its price is shown too high
  until then.
- A `ttl` other than the two in the docs counts as five minutes. If the API adds a longer one, plans apply
  too early in those chats until Liber knows it.
- Chats from before this change count as five minutes in the texts and the price until their next turn. Until
  then, each break is judged by what the request after it asks for. If that is a `/compact`, a plan can still
  apply too early.
- A chat that goes on in two places at once (a fork in a second window) has to be idle in both.
- The request path gets one more read by index, about 0.2 ms (the budget is 20 ms). The lifetime is written
  with the row that is updated anyway. Reading the markers takes about 0.1 ms in a chat with 1,500 content
  blocks.
- **Not verified on the real API:** that a request asking for five minutes renews a one-hour entry for
  another hour. The docs say that using an entry renews it, and give only the opposite example: a five-minute
  entry read by a request that asks for an hour keeps its five minutes. If it isn't so, a plan waits longer
  than it needs to.
