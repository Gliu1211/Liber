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

## Step 2: the result (2026-12-31)
The owner ran the check on Opus 5.6, and **it passed.** For each of the 40 requests, the calculator was right about
what is read from the cache and what is saved in it, within 68 tokens; 500 were allowed. The run cost $1.54. So nothing
had to be corrected, and the calculator's results may be quoted, by the rules above and always with the model.

**The two questions:**
1. *Does the setting that Liber adds with a plan make the system prompt and the tools be written again?* **Not on Opus
   5.6.** The first request with a plan read them from the cache (9,447 tokens). For other models this is still open:
   by the docs, changed thinking settings can do that, depending on the model, and this one isn't mentioned.
2. *Does a second plan still read the first one's frozen block from the cache?* **No.** Its first request also read 9,447
   tokens; with the block it would have been 19,669. So the block's 10,154 tokens were saved again, for $0.08. That's
   what the docs say: the cache has an entry only where a marker was, and none ends there. A minor compaction (D6)
   therefore costs as much as a major one that leaves the same size. The results below count that already. What
   `liber plan show` and the dashboard say about a further summary doesn't: it's too low.

**Not covered by the check:**
- entries that expire, markers for five minutes, how far back a marker looks, the shortest text that is saved, and
  that each model has a cache of its own;
- the client's own compaction (Claude Code asks for five minutes there, in a one-hour chat too);
- reasoning: the model didn't reason in this run.

So it says nothing about results with the five-minute cache, after a break or on another model, or about what the
client's own compaction costs.

**What the calculator says,** for Opus 5.6 and the list prices of 2026-12-28. In brackets: compared with no
compaction / with the client's own. "Past the threshold" means with `LIBER_THRESHOLD_AUTO_APPLY`, which is off by
default.

With the one-hour cache (Claude Code with a subscription, where nobody pays per token: see "What counts as cost"):

| Chat | No compaction | The client's own | Liber, after breaks | Liber, past the threshold |
| --- | ---: | ---: | ---: | ---: |
| short | $2.36 | $2.36 | $2.37 (+0.3% / +0.3%) | $2.37 (+0.3% / +0.3%) |
| long, no breaks | $26.75 | $19.69 | $19.74 (-26% / +0.2%) | $16.63 (-38% / -16%) |
| a working day | $28.96 | $18.66 | $18.71 (-35% / +0.3%) | $17.82 (-38% / -5%) |
| several long days | $73.79 | $29.95 | $30.03 (-59% / +0.3%) | $31.73 (-57% / +6%) |
| several short days | $33.37 | $21.57 | $19.81 (-41% / -8%) | $20.18 (-40% / -6%) |
| few tool calls | $3.96 | $3.96 | $3.98 (+0.4% / +0.4%) | $3.98 (+0.4% / +0.4%) |

With the five-minute cache (Claude Code with an API key):

| Chat | No compaction | The client's own | Liber, after breaks | Liber, past the threshold |
| --- | ---: | ---: | ---: | ---: |
| short | $1.99 | $1.99 | $2.00 (+0.4% / +0.4%) | $2.00 (+0.4% / +0.4%) |
| long, no breaks | $25.18 | $18.09 | $18.14 (-28% / +0.3%) | $14.75 (-41% / -18%) |
| a working day | $40.13 | $28.48 | $18.25 (-55% / -36%) | $21.37 (-47% / -25%) |
| several long days | $67.29 | $34.80 | $35.12 (-48% / +0.9%) | $27.39 (-59% / -21%) |
| several short days | $29.26 | $20.65 | $20.34 (-30% / -1%) | $16.93 (-42% / -18%) |
| few tool calls | $5.72 | $5.72 | $5.11 (-11% / -11%) | $5.73 (+0.3% / +0.3%) |

The chats have 60 turns with 5 tool calls each, except: "short" has 10 turns, "several long days" 100, and "few tool
calls" has none. The system prompt and the tools take 40,000 tokens. "A working day" has ten breaks of 10 minutes and one
of 70, "several long days" and "several short days" have three of 14 hours, and "few tool calls" has five of 10 minutes.
Claude Code is left open in the breaks. So with the one-hour cache, it compacts a chat of 200,000 tokens or more by
itself in a break of an hour or longer.
- **Against no compaction,** Liber costs 26% to 59% less in the four long chats with tool calls. In 4 of these 16
  results no plan took effect, and what is saved is the client's own compaction. In 2 more, both compacted. In the
  chat without tool calls, it's between 11% less and 0.4% more, and in the short one up to 0.4% more.
- **Against the client's own,** it's between 36% less and 6% more. With the one-hour cache, if plans wait for a break,
  it costs about the same in five of the six chats, because no plan takes effect there.
- **If Claude Code is closed in the breaks** (`--closed-in-breaks`), the 6% more is 20% less.
- **Applying a suggestion at the next turn by hand isn't in the tables.** Done only once the chat is past the threshold,
  it costs the same as auto-apply. Done for every suggestion, it can cost more than these ranges say: with the one-hour
  cache, up to 17% more than no compaction ("few tool calls") and up to 22% more than the client's own ("several long
  days"). (Tried in these chats with a throwaway script.)
- These are scripts, not real chats, and the client's summary has an assumed size. Results a few percent apart are as
  good as equal. `uv run python -m liber.evals.cost` lists everything that is assumed, and where Liber costs more.

**Still open:** question 3, and step 3.
