# 0030 — Measure what Liber costs with prompt caching

- Status: Accepted (owner, 2026-12-28)
- Date: 2026-12-28

## Context
Tier 2 shows that Liber uses fewer tokens, but its tasks don't use prompt caching (§12). Real chats do:
Claude Code marks its requests, so nearly all input is read from the cache, for a twentieth of the
input price on Opus 5.6. A plan changes the history, so what follows the system prompt is written to
the cache again, for 1.25 or 2 times the input price. So fewer tokens don't have to mean less money, and
we can't say yet when they do.

What could be found out for free, before planning:

- **A real chat's cost can be calculated.** The
  [caching rules](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) in short: a request
  reads what the previous one sent and writes the rest; once the cache has expired, everything is written
  again. For a long Claude Code chat without Liber, this gives an input cost 2.3% above the real one (988
  requests on Opus 5.5 and 5.6; only sizes and times were used). It doesn't test a history that Liber has
  changed.
- **Liber can make a chat cheaper or more expensive.** Two scripted chats went through Liber's real
  request path to a stand-in API that follows the rules. Input only, at Opus 5.6 prices, with 40,000 tokens
  of system prompt and tools:

  | Chat | Cache lifetime | Without Liber | With Liber |
  |---|---|---|---|
  | 30 turns with 5 tool calls each; one plan | 5 minutes | $7.18 | $5.62 (-22%) |
  | | 1 hour | $8.03 | $6.55 (-18%) |
  | 60 turns without tool calls, a 10-minute break after every 10; three plans, each after a break | 5 minutes | $3.75 | $2.97 (-21%) |
  | | 1 hour | $2.09 | $2.40 (**+15%**) |

  That's why this needs measuring; it isn't a result. The scripts were throwaway, and question 1 below could
  make the first plan cost more.
- **Claude Code uses both lifetimes:** one hour for the main chat with a Claude subscription, five minutes
  with an API key ([docs](https://code.claude.com/docs/en/prompt-caching)). It does so through Liber too
  (checked offline with version 2.1.358 and made-up logins).
- **Liber's own estimate** (`liber plan show`, the dashboard) **is off:**
  - It assumes five minutes. With one hour, the first chat's plan costs $0.22 once, not $0.13, and a plan
    waiting "until the cache has expired" takes effect while the cache is still alive.
  - It says "turn" where it means request. With a five-minute cache, the first chat's plan has paid for
    itself after 7 requests, little more than one turn. Liber says 10 turns.
  - It doesn't count the reasoning that a plan leaves out, "pending a check" (§6). In the real chat above,
    reasoning is billed again on later requests, and it was 29% of what the chat grew by.

Only real requests can show:
1. Whether the setting that Liber adds with a plan (`thinking.block_binding`, ADR 0012) also makes the
   system prompt and tools be written again. Changed thinking settings can do that on some models
   ([docs](https://platform.claude.com/docs/en/build-with-claude/thinking/reference/context-and-caching));
   this one isn't mentioned.
2. Whether a second plan still reads the first one's frozen blocks from the cache, as Liber's estimate
   assumes. By the docs it doesn't: the cache has an entry only where an earlier request had a marker, and
   none ends there. Then a minor compaction (D6) costs as much as a major one that leaves the same size.
3. Whether the model works differently after a plan: more requests, or more reasoning.

## Options considered
1. **Only paid runs:** long chats with and without Liber, and compare the bills. Real, but every long chat
   costs several dollars, the model takes a different path each time, and a result holds for one kind of
   chat at one price list.
2. **Only calculate.** Free, but for exactly the requests that Liber changes, it rests on the docs alone.
3. **Calculate, check the calculation with a few real requests, then use it for many chats.**

## Decision
Option 3, in three steps. Each is its own pull request.

**Step 1: a calculator. Offline and free.**
- `liber/evals/prompt_cache.py`: the caching rules in one small class. A request and its time go in; the
  tokens read, written (for 5 minutes or 1 hour) and not cached come out. Each rule has a test with an
  example worked out by hand.
- `liber/evals/cost.py`: sends scripted chats through Liber's real request path and prices each in four ways:
  - no compaction;
  - the client's own, at Claude Code's default of about 367,000 tokens
    ([docs](https://code.claude.com/docs/en/model-config), models with a 1M window);
  - Liber, with every suggestion applied after the next break (the dashboard's usual button);
  - Liber, with the suggestion applied once the chat is past its threshold (200,000 tokens on those models),
    as auto-apply does.
- In both Liber runs, the client's own compaction still happens if the chat gets that far.
- The chats: a short one, a long one without breaks, a working day with breaks, several days, and one with
  few tool calls. Each with both lifetimes.

**Step 2: a check on the real API. The owner runs it, for $2 to $2.50 on Opus 5.6.**
- `uv run python -m liber.evals.cost --live`: a scripted chat grows to about 60,000 tokens, with markers like
  Claude Code's and the one-hour lifetime. From there it goes on once without a plan, and once through Liber
  with two plans. About 40 requests in all.
- The API's free token count gives the sizes; the calculator predicts how much of each request is read and
  how much is written. It passes if both are within 500 tokens, for every request. That answers questions 1
  and 2. To make the answers clear, the system prompt with the tools gets at least 5,000 tokens, and so do
  the first plan's frozen blocks.
- If a rule turns out to be different, the calculator is corrected and checked again before any result is
  published.

**Step 3: the owner's real chats. Free, on the owner's computer.**
- The calculator reads sizes and times from `~/.liber/liber.db` and, for chats without Liber, from Claude
  Code's own logs. It prints numbers only. Nothing is sent anywhere, and nothing is committed unless the
  owner says so.
- A chat where a plan took effect: its cost as it ran, against its cost without compaction and with the
  client's own. All three are calculated, so that an error of the calculator doesn't look like a saving; the
  real cost stands beside them. What the plan took out is known only from Liber's token estimates.
- This needs `LIBER_RECORD_BODIES` on (the default), because only the recorded replies say for which lifetime
  the cache was written.
- Other chats: what Liber's suggestions would have changed. They have no summaries, so how long those are is
  an assumption, taken from Tier 2.
- A chat counts only if the calculator explains its real cost within 5%. The others are listed too, with
  whether they had a plan: a surprise caused by Liber would show up there.

**What counts as cost:** input and output at list prices, including the summary model's calls and the
client's own compaction call. With a subscription nobody pays per token. There the numbers only hint at how
fast the plan's limits fill up, because Anthropic doesn't say how cached input counts.

**What we may claim afterwards:** "In chats like X, Liber costs A% less than no compaction, and B% less than
the client's own", with the cache lifetime and the date of the prices. Always both comparisons, always with
the chats where Liber costs more, and no single headline number. Whether the answers stay as good is Tier 2's
question.

**Question 3 stays open.** The calculation assumes that the model does the same work after a plan. So each
result also says how much extra output would use up the saving (in the first chat, about 500 tokens per
request), and step 3 shows requests and output per turn before and after a plan. A real comparison needs
long paid runs, which would be a separate decision.

## Consequences
- $2 to $2.50 for the owner on Opus 5.6, or about $1 on Sonnet 5.6, and again only if the caching rules
  change. CI runs the calculator's tests, never the paid check.
- Nothing changes on the request path. The errors in Liber's estimate aren't fixed here; `docs/PROGRESS.md`
  lists them as proposed follow-ups.
- Later, the calculator can say when a suggested plan is worth it. Today's minimum is 10,000 tokens saved per
  request. On Opus 5.6, if 22,000 tokens stay, that takes about 50 requests to pay off with a five-minute
  cache, and about 85 with a one-hour one.
