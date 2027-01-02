# Liber

Liber is a local API proxy that lets you decide what stays in an LLM's context (keep,
summarize, offload, or delete individual items) instead of relying on the client's blind
auto-compaction. The design lives in [ARCHITECTURE.md](ARCHITECTURE.md); progress is logged in
[docs/PROGRESS.md](docs/PROGRESS.md).

**Status:** v1 is complete, and the first v2 features are in. Liber forwards every request to the
Anthropic API, streams the answer back as it arrives, and records token usage, cache reads and
writes, and latency in a local SQLite database. A session that has never had a plan take effect
goes upstream byte for byte. Once one does (when you apply it, or after a break long enough for
the prompt cache to expire), Liber summarizes, offloads or deletes what the plan names and sends
the edited request. If Liber fails on a request, your client's own messages are sent instead. You
make plans in a local dashboard or on the command line, or accept one Liber suggests.

Added since v1: suggested plans, a context meter, recall of offloaded and summarized content
through Liber's MCP server, questions from one chat to another, and `liber purge` to delete stored
data. Summaries and questions between chats need `LIBER_WORKER_API_KEY`. Only the Anthropic
Messages API is supported so far. Known problems and open decisions are in the latest entries of
[docs/PROGRESS.md](docs/PROGRESS.md).

## Setup

Requires [uv](https://docs.astral.sh/uv/). uv installs the pinned Python (3.11) itself.

```bash
make setup        # uv sync: creates .venv from the locked dependencies
```

## Run it and point Claude Code at it

```bash
uv run liber serve          # listens on http://127.0.0.1:8484
```

In another terminal:

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8484
claude
```

That's all. Claude Code keeps using its own credentials (an API key or your subscription
login): Liber passes the `x-api-key` / `authorization` headers through untouched and never
stores or logs them. To check it's working, look for `messages_request` lines in Liber's
output, or query the database:

```bash
sqlite3 ~/.liber/liber.db \
  "select created_at, model, status_code, input_tokens, cache_read_input_tokens,
          cache_creation_input_tokens, output_tokens, duration_ms from requests order by id desc limit 5"
```

Any client that speaks the Anthropic Messages API and lets you set a base URL works the same way
(for the Anthropic SDKs, `ANTHROPIC_BASE_URL` or `base_url=`).

### What Liber records

| Table | One row per |
|---|---|
| `requests` | `POST /v1/messages`: usage, latency, and what Liber did (`liber_outcome`, `session_id`, `known_messages`/`new_messages`, `violations`, `overhead_ms`) |
| `sessions`, `branches`, `chain_nodes` | conversation (with its name, if you gave it one), path through it, message (by hash: [D7](ARCHITECTURE.md), [ADR 0005](docs/decisions/0005-conversation-identity-details.md)) |
| `items` | content block: role, kind, position, content hash, estimated tokens. Never the content itself. |
| `plan_versions`, `plans` | a session's edit-plan versions, and which is applied or pending ([ADR 0009](docs/decisions/0009-edit-plans-session-4a.md)) |
| `content_cache` | content hash → where an offloaded or summarized original is kept |
| `exchange_tokens`, `exchange_summaries` | completed exchange: the background worker's exact token count, and its summary and topic ([ADR 0013](docs/decisions/0013-background-worker.md)) |

`liber_outcome` is `rendered` when Liber sent an edited request (your session's plan applied, or
after an undo, older thinking left out), `passthrough` when it sent your request unchanged (no
plan, or an edit it couldn't send: `edit_skipped` says why), or
`fallback` when Liber stepped aside because something failed. To see fallbacks and why:

```bash
sqlite3 ~/.liber/liber.db \
  "select created_at, liber_error, violations from requests where liber_outcome = 'fallback' order by id desc limit 10"
```

### Editing a session's context

While `liber serve` runs, the dashboard is at <http://127.0.0.1:8484/liber/>
([ADR 0014](docs/decisions/0014-dashboard.md)). It lists sessions and their branches, with how
much of the context window each one's latest request used, what's left, and about how much it
would have used without Liber ([ADR 0019](docs/decisions/0019-context-meter.md)). For each session
it shows:
- a context meter like Claude Code's `/context`: a grid of the window, with the system prompt,
  tools and thinking, messages, Liber's summaries, the space Liber freed, and the free space;
- a topic map with token totals;
- every item, with its tokens, topic and status;
- a chart of input tokens, cache reads and cache writes per request, with a dot for what Liber
  did with each one (sent with the plan, sent unchanged, or fell back).

From there you can offload, delete or summarize into a pending plan version, see what applying
it costs and saves, and apply or undo it. The dashboard answers only on `127.0.0.1` or
`localhost`, and loads nothing from the internet.

The same plans can be made from the command line, against the database the proxy uses
([ADR 0009](docs/decisions/0009-edit-plans-session-4a.md)):

```bash
liber plan show                       # sessions, newest first
```

```bash
liber plan show --session SESSION     # its items (message, block, kind, tokens, id) and plan versions
```

```bash
liber plan create --session SESSION --summarize-through 9 --offload ITEM_ID --note "build log"
```

```bash
liber plan apply --session SESSION    # takes effect at the session's next new turn
```

A summary normally replaces everything in its range. To keep chosen items as they were, pin
them; their text is copied into the summary block
([ADR 0016](docs/decisions/0016-keep-items-through-a-summary.md)):

```bash
liber plan create --session SESSION --summarize-through 9 --pin ITEM_ID --pin ITEM_ID
```

Claude Code's own setup needs no pin: CLAUDE.md, the other reminders that open a turn, and its system
messages (environment, skills, tool names) are kept through every summary
([ADR 0025](docs/decisions/0025-keep-client-setup-through-a-summary.md)). To leave out a large one,
delete or offload it before the summary or in the same command.

Text, tool calls and tool results can be pinned, not thinking or images. The text is read from
the session's recorded requests, so pinning needs `LIBER_RECORD_BODIES` on (the default).

```bash
liber plan undo --session SESSION     # back to the previous version, also at the next new turn
```

If the API rejects a new version (a 400, before it has accepted any request sent with it), Liber goes
back by itself to what was in effect before, and the chat goes on as if that version had never been
there ([ADR 0027](docs/decisions/0027-go-back-when-the-api-rejects-a-plan.md)). Claude Code and
Anthropic's SDKs then repeat the request on their own; with another client you may see one error, and
the next message works. `liber plan show` and the dashboard say what happened, with the API's message
if Liber records bodies. Liber suggests no plan for that chat until another version takes effect, but
you can still make one.

Liber also suggests a plan itself ([ADR 0020](docs/decisions/0020-suggested-plans.md)): a summary
of the oldest part of the conversation that keeps the newest turns as they are (about
`LIBER_SUGGEST_KEEP_TOKENS`), covers only what the worker has summarized, and saves enough to be
worth a cache restart. The session page shows it with its preview and two buttons: apply it
after your next break, when the prompt cache has expired and applying costs nothing extra, or at
the next turn. The session list marks chats that have one (it checks the 10 most recently used),
and chats past their model's threshold. From the command line:

```bash
liber plan suggest --session SESSION  # the suggestion and the commands that accept it, or why there's none
```

Summaries are written ahead of time by Liber's background worker, which needs its own API key
(`LIBER_WORKER_API_KEY`, [ADR 0013](docs/decisions/0013-background-worker.md)). It summarizes each
completed exchange once with a cheap model and counts its tokens exactly. `liber plan show` says
how many exchanges are summarized; `create --summarize-through` refuses until the ones it covers
are.

A plan takes effect only when a request starts a new turn, never in the middle of a tool loop:
when you ask for it (`apply`, `undo`), or on its own once the conversation was idle longer than
the prompt cache lasts (§6). `liber plan show` estimates what applying the pending version costs:
tokens reprocessed once, the saving per turn, the payback in turns, and the reasoning it drops.

How long the prompt cache lasts is up to your client, and Liber reads it from each request
([ADR 0031](docs/decisions/0031-use-the-cache-lifetime-the-client-asks-for.md)). Claude Code asks for
one hour with a Claude subscription, and for five minutes with an API key.

On the one-hour cache, Claude Code can get there first. If you leave it open, it compacts a chat of 200,000
tokens or more by itself after about an hour
([its docs](https://code.claude.com/docs/en/settings-reference#idlecompaction)). That is before the cache
expires, so a plan waiting in that chat doesn't take effect. Apply the plan at the next turn instead, or
put `"idleCompaction": false` in Claude Code's settings.

Edited requests keep thinking valid on current models ([ADR 0012](docs/decisions/0012-strip-stale-thinking.md)):
thinking blocks from before the plan took effect are left out, and the request carries the
`drop_block` opt-in with its beta merged into your `anthropic-beta` header. What the API changed
in a request, if anything, is recorded in `requests.input_transformations`. Offloaded originals
are kept in `~/.liber/blobs/`.

### Letting the model recall what Liber took out

Offloading and summarizing take content out of the model's context. With Liber's MCP server added
to Claude Code, the model can fetch it back when it turns out to be needed
([ADR 0021](docs/decisions/0021-recall-through-mcp.md)):

```bash
claude mcp add liber -- liber mcp
```

`liber mcp` serves a read-only tool, `liber_recall`, over stdio, next to the two tools for
[asking another chat](#naming-chats-and-asking-one-from-another). Claude Code starts it when it
starts. It reads Liber's data directory directly, so the proxy needn't be running for it, and it
opens no network port. The model passes a handle:
- an offloaded item's, the 12 characters in its pointer note
  (`[Liber: offloaded item 3f2a91c0d4e5 — ...]`);
- a summary's, the `recall="..."` value on its `<liber:summary>` block. Recall returns the
  range's original messages as a plain transcript, thinking left out.

With `search`, only the matching lines come back, with a few lines around each. Without it,
the content comes back in pages of about 4,000 tokens. The result arrives at the end of the
conversation, so nothing earlier changes: the prompt cache holds and no reasoning is dropped,
unlike `liber plan undo`. A recalled result stays in context, and costs tokens, until a later
plan compacts it.

The model learns about recall from the notes themselves. Set `LIBER_RECALL_HINTS=true` once
the MCP server is added: new plan versions then say "recall it with `liber_recall("...")`" in
pointer notes and add the handle to summary blocks. Versions made before keep their wording,
so they keep their cached bytes. Liber keeps the originals of offloaded items and summarized
ranges in `~/.liber/blobs/` from the first request that uses the version, whatever
`LIBER_RECORD_BODIES` says.

### Naming chats and asking one from another

One chat can ask another a question and get an answer built from that chat's own context
([ADR 0024](docs/decisions/0024-cross-chat-consults.md)). For example, a chat that pulled four
places out of a video asks the trip chat "do these 4 places fit the schedule?". The trip chat
answers from its plan as it stands now: its latest changes, its constraints and its reasoning.
A search of its history could return a plan it has since changed.

A chat can be asked only once you name it. Naming is the opt-in:

```bash
liber name 7ac45c60 japan-trip        # the session id from the dashboard or `liber plan show`, or 8+ characters of it
```

```bash
liber name 7ac45c60 --clear           # it can't be asked any more
```

With `claude mcp add liber -- liber mcp` set up (as for recall), the model in any chat has two more
tools:
- `liber_list_chats` lists the named chats: when each was last used, its model and its topics. No
  conversation content.
- `liber_ask_chat(chat, question, from?)` asks one.

How a consult works:
- **What's sent.** Liber sends the named chat's conversation, as Liber would send its next request
  (with its plan applied), plus the question as a final message. It cuts the conversation at the
  last completed turn, never inside a tool loop. The question is labelled as coming from another
  chat and quoted as data, not instructions.
- **No tools.** The answer can't use tools (`tool_choice: none`), so a consult can't start
  another.
- **The answer** comes back quoted, with which turn it answered from, its token usage and the
  input cost.
- **Nothing changes in the chat asked.**
- **What it needs:**
  - `LIBER_WORKER_API_KEY` where `liber mcp` runs. Liber never uses your client's credentials.
  - `LIBER_RECORD_BODIES` on (the default), since the conversation is rebuilt from what Liber
    recorded.
- **Cost.** A consult costs about one request to that chat. Its conversation is paid again. Its
  system prompt and tools are read from the prompt cache only if the cache is still warm and
  `LIBER_WORKER_API_KEY` shares it with your client's credentials.

## Configuration

Settings are environment variables prefixed with `LIBER_` (see `liber/config.py`).

| Variable | Default | Meaning |
|---|---|---|
| `LIBER_HOST` | `127.0.0.1` | Interface to bind. Keep it on loopback: anyone who can reach the port can spend your API key. |
| `LIBER_PORT` | `8484` | Port to listen on. `liber serve --port` overrides it. |
| `LIBER_UPSTREAM_BASE_URL` | `https://api.anthropic.com` | Where requests are forwarded. |
| `LIBER_DATA_DIR` | `~/.liber` | Holds `liber.db` and `blobs/` (the originals of offloaded and summarized content). |
| `LIBER_RECORD_BODIES` | `true` | Store request/response bodies. Usage and latency are always stored. |
| `LIBER_PURGE_CONFIRM` | `true` | `liber purge` asks "Delete it? [y/N]" before deleting. `false`: it deletes without asking (`--yes` does that for one run). |
| `LIBER_UPSTREAM_READ_TIMEOUT` | `600` | Longest silence (seconds) tolerated while streaming. |
| `LIBER_IDLE_APPLY_SECONDS` | unset | After this long idle, a pending plan version takes effect at the next new turn (§6). Unset: after as long as the chat's prompt cache lasts, five minutes or one hour, as your client asks ([ADR 0031](docs/decisions/0031-use-the-cache-lifetime-the-client-asks-for.md)). Set, it counts for every chat. |
| `LIBER_CONTEXT_THRESHOLDS` | 0.7 for 200k windows, 0.2 for 1M windows | Per model (JSON, model id prefix → share of the context window): past it, a chat is marked in the dashboard and, with auto-apply, compacted ([ADR 0020](docs/decisions/0020-suggested-plans.md)). Replaces the whole table. |
| `LIBER_CONTEXT_THRESHOLD` | `0.7` | The threshold for a model with a known window but no entry in `LIBER_CONTEXT_THRESHOLDS`. |
| `LIBER_THRESHOLD_AUTO_APPLY` | `false` | For a chat past its threshold, the background worker (so `LIBER_WORKER_API_KEY` is needed) creates the suggested plan and applies it at the next new turn; a pending version is applied there too. |
| `LIBER_SUGGEST_KEEP_TOKENS` | `20000` | A suggested plan keeps the newest turns as they are until they hold this many tokens (whole exchanges). |
| `LIBER_SUGGEST_MIN_SAVING_TOKENS` | `10000` | A plan is suggested only if it saves at least this many tokens per request… |
| `LIBER_SUGGEST_MIN_SAVING_SHARE` | `0.1` | …and at least this share of the latest request's size. |
| `LIBER_PRICING` | see `liber/config.py` | Prices per model for plan cost estimates (JSON: model prefix → `input`, `cache_write`, `cache_read` in $/MTok; `output` is optional, only the evals use it). `cache_write` is the price for the five-minute cache; for the one-hour cache, Liber takes 2 × `input`. Replaces the whole default table. |
| `LIBER_WORKER_API_KEY` | unset | API key for the background worker (summaries, exact token counts) and for consults (`liber_ask_chat`). Unset: the worker is off, plans can't summarize and chats can't be asked. Never stored or logged. |
| `LIBER_SUMMARY_MODEL` | `claude-haiku-5-5` | The model that writes summaries and topic labels. Models that always think (such as Opus and Sonnet 5.5 and 5.6) are supported (not yet tried against the real API); their thinking is billed as output ([ADR 0026](docs/decisions/0026-summary-models-that-always-think.md)). |
| `LIBER_CARRY_FORWARD_REASONING` | `false` | Experiment (ADR 0004 A5): add "earlier decisions and why" notes, from the summarized turns' thinking text, to each summary. |
| `LIBER_RECALL_HINTS` | `false` | New plan versions name the `liber_recall` tool in pointer notes and summary blocks ([ADR 0021](docs/decisions/0021-recall-through-mcp.md)). Turn it on once `claude mcp add liber -- liber mcp` is set up. |
| `LIBER_RECALL_PAGE_TOKENS` | `4000` | `liber_recall` returns content in pages of about this many tokens. |
| `LIBER_RECALL_CONTEXT_LINES` | `3` | With a search, lines shown before and after each matching line. |
| `LIBER_RECALL_MAX_MATCHES` | `20` | With a search, at most this many matching lines per call. |
| `LIBER_CONSULT_MAX_TOKENS` | `16000` | The most a `liber_ask_chat` answer may use, thinking included ([ADR 0024](docs/decisions/0024-cross-chat-consults.md)). |
| `LIBER_CONSULT_MODEL` | unset | A model for every consult instead of the chat's own. The chat's own keeps its prompt cache and thinking blocks. |
| `LIBER_WAL_CHECKPOINT_SECONDS` | `1.0` | How often a background task copies SQLite's write-ahead log into `liber.db`. Requests never do it ([ADR 0008](docs/decisions/0008-wal-checkpoints-in-the-background.md)). |
| `LIBER_LOG_LEVEL` | `INFO` | Log level. |

## Development

| Command | What it does |
|---|---|
| `make setup` | Install locked dependencies with uv |
| `make check` | Format check, lint, type check (mypy strict), tests, Tier 1 eval gate. Same as CI. |
| `make fmt` | Auto-format and auto-fix lint |
| `make test` | Tests only |
| `make eval` | Tier 1 offline evals: replay the session fixtures, write `evals/results/latest.json` |

Tests run fully offline. A fake upstream is plugged into the proxy's httpx client, plus a real
uvicorn server on localhost for the streaming-timing tests. No API key is needed.

How the work is organized (sessions, hooks, the reviewer agent, the eval gate) is described in
[CLAUDE.md](CLAUDE.md) and ARCHITECTURE.md §15. Design decisions not already in ARCHITECTURE.md
are recorded in [docs/decisions/](docs/decisions/).

### Tier 1 evals (the merge gate's numbers)

`make eval` replays every session in `tests/fixtures/sessions/` as the requests a client would
send, through Liber's model functions and its real request path, and writes:

- `evals/results/latest.json`: seven metrics (validity, round trip, fallbacks, token reduction,
  prefix stability, render determinism, p95 overhead), each with a direction and a tolerance.
  Definitions are in [ADR 0006](docs/decisions/0006-tier1-metric-definitions.md).
- `evals/results/latest.trace.jsonl`: one line per replayed request (outcome, validator result,
  token estimates, overhead), for diagnosing a failing metric.

`make check` runs it, then `scripts/eval_gate.py` compares the results with the committed
`evals/baseline.json` and fails if any metric got worse than its tolerance allows. Only the owner
records the baseline, with the Makefile's baseline target, in a dedicated PR that explains the
new numbers (§12). To add a session, see `tests/fixtures/README.md`.

`uv run python scripts/bench_request_path.py` times the request path beyond what the gate
checks: p95 and max of each Tier 1 replay run, and a synthetic ~1 MB, 401-message conversation.
It reports and doesn't gate.

### Tier 2 evals (quality, real models, costs money)

```bash
ANTHROPIC_API_KEY=... uv run python -m liber.evals.tier2 --live
```

Runs each task in `evals/tier2_tasks/` under these conditions (§12, [ADR 0015](docs/decisions/0015-tier2-quality-evals.md)):
- **A:** full context;
- **B:** Liber with thinking dropped;
- **C:** Liber with `carry_forward_reasoning`;
- **D:** simulated client auto-compaction;
- **E:** B plus the task's chosen items kept as they were: tool results (`keep_tool_results`) or
  the assistant's replies from given setup turns (`keep_assistant_text_of_turns`). Only tasks
  that name some run E ([ADR 0016](docs/decisions/0016-keep-items-through-a-summary.md));
- **F:** B plus recall: the plan is made with recall hints, the `liber_recall` tool is offered,
  and the harness answers its calls from the run's own blob store. Only tasks with a
  `recall_probe_question` (the probe worded to allow recall) run F. The report counts the recalls
  and the tokens they added ([ADR 0021](docs/decisions/0021-recall-through-mcp.md)).

A task can also give the model a small simulated workspace (`files`: `read_file` and `write_file`
on real contents) and let the final questions use tools (`questions_may_use_tools`), as
`code_reconstruction_reread` does. Rereads made then are listed in the report and counted in its
tokens.

Each condition runs 3 times by default (`--repeats`), and `--only TASK [TASK ...]` runs just the
tasks you name. An LLM judge grades task success and whether the planted "needle" fact survived.
Every request asks the API to fail, not drop, on thinking bound to other history, so a Liber
mistake shows up as a 400 naming the block.

Results go to `evals/history/<date>.json`, with a markdown report beside it: per-condition mean
and spread, the comparisons (A vs B, C vs B, B and C vs D, and those for E and F), and trends
over earlier runs. Two things to know when reading it
([ADR 0029](docs/decisions/0029-tier2-missing-answers-and-full-cost.md)):
- **"Missing results" comes first.** An answer that never came, for example because the model
  declined the question or a summary wasn't written, isn't counted as wrong. (If the API rejected
  a thinking block after Liber's edit, it is.) Rerun what's missing before comparing.
- **The cost covers every call a condition needs,** including Liber's own summary calls. The tasks
  don't use prompt caching, which real chats rely on, so it doesn't tell you what a chat would save.

It refuses to run without `--live` and never runs in CI.

### What a chat costs with prompt caching (calculated, free)

```bash
uv run python -m liber.evals.cost
```

With prompt caching, fewer tokens don't have to cost less: a plan changes the history, so most of it is
saved in the cache again. This plays six scripted chats through Liber to a stand-in API that keeps a cache by
Anthropic's documented rules, and prints what each chat would cost in four ways
([ADR 0030](docs/decisions/0030-measure-cost-with-prompt-caching.md)):
- without any compaction;
- with the client's own, as Claude Code does it;
- with Liber, where you accept every suggestion and it takes effect after the next break;
- with Liber applying its suggestion itself past the threshold (`LIBER_THRESHOLD_AUTO_APPLY`).

Each for the five-minute cache (Claude Code with an API key) and the one-hour cache (with a subscription).
The report also lists where Liber costs more. It needs no key, sends nothing, and takes a minute or two.

- `--model claude-sonnet-5-6`: another model. It has to be in the price table and have a 1M context window.
- `--closed-in-breaks`: as if you closed Claude Code in every break. Left open, with the one-hour cache, it
  compacts a chat of 200,000 tokens or more by itself after about an hour.

It uses the built-in prices (`liber/config.py`), not your `LIBER_PRICING`.

**If you quote a number,** say that it's a scripted chat, which chat, which model and which cache it's for. Give both
comparisons (with no compaction and with the client's own) and the date of the prices, say where Liber costs more, and
never give one number alone. [ADR 0030](docs/decisions/0030-measure-cost-with-prompt-caching.md) has the results for
Opus 5.6. Two limits:
- **What is checked:** the caching rules passed the check below. That was one chat on Opus 5.6 with the one-hour
  cache, without breaks and without Claude Code's own compaction. It covers nothing else.
- **What the numbers are:** the chats are scripts. They show when Liber pays off, not what yours would cost. And with
  a subscription nobody pays these amounts: they only hint at how fast its limits fill up.

### Checking that calculation against the real API (costs money)

```bash
uv run python -m liber.evals.cost --live
```

Sends about 40 real requests, for about $2 on Opus 5.6, or about $1 with `--model claude-sonnet-5-6`. They are
a chat about a made-up log. From its middle it goes on twice: once without Liber, and once through Liber with
two plans. For each request, the report has what the calculator says is read from the cache and saved in it,
and what the API charged for. The check has passed if the two are never more than 500 tokens apart.

**It passed on 2026-12-31:** on Opus 5.6, the two were never more than 68 tokens apart. It's only needed again if
Anthropic changes the caching rules.

- It needs an Anthropic API key, from `ANTHROPIC_API_KEY` or typed in when it asks. The key is only sent to the
  API.
- It stops by itself once it has cost $3 on Opus 5.6 ($1.50 on Sonnet 5.6). Ctrl+C stops it, too.
- If a line says "off by", let it go on: the requests that tell most come last.
- However it ends, it saves a report in `evals/results/`, which git ignores.
- It never runs in CI.

### Checking the summary prompts (costs about 10 cents)

```bash
uv run python -m liber.evals.summaries --live
```

Has the summary model write 360 summaries through the worker's own call: 36 made-up exchanges, ten times each.
Code then reads them and counts ([ADR 0033](docs/decisions/0033-what-a-summary-must-keep.md)):
- how many say what a word such as "it" means, where one of the two exchanges before names it. With today's prompt
  that's hardly possible, because the summary model sees only the exchange itself;
- how many say that something wasn't given, or isn't known;
- how long they are;
- how many have every figure of the tool output that a bare "yes" or "no" rests on.

The report puts the counts next to the marks of the ADR. Those are for the prompts it plans. A run with today's
prompt isn't expected to reach them: it gives the numbers to compare with.

- It needs an Anthropic API key, from `ANTHROPIC_API_KEY` or typed in when it asks. The key is only sent to the
  API.
- It takes a few minutes, and longer if the API limits how many requests you may send per minute. Ctrl+C stops it.
- However it ends, it saves a report and all the summaries in `evals/results/`, which git ignores.
- It never runs in CI.

## Privacy

- Liber binds to `127.0.0.1` by default and sends nothing anywhere except the upstream API the
  client already uses (with `LIBER_WORKER_API_KEY` set, the background worker and consults call the
  same upstream).
- Credential headers are forwarded but never written to the database or logs (tested).
- Request and response bodies (your conversations, which may include code and secrets) are
  stored locally in `~/.liber/liber.db` unless `LIBER_RECORD_BODIES=false`. The same goes for the
  API's error messages, which can quote them; the log names an error only by its type. Liber creates
  `~/.liber` readable by you only (mode 700).
- `liber purge` deletes what Liber stored ([ADR 0023](docs/decisions/0023-liber-purge.md)): all
  of it, or one session with `--session ID` (the id from `liber plan show` or the dashboard, or 8+
  characters of it). It says what it will delete and asks "Delete it? [y/N]" first; `--yes` skips
  the question for one run, and `LIBER_PURGE_CONFIRM=false` stops it being asked. Without a
  terminal to answer in (a script), it deletes nothing unless given `--yes`. Stop `liber serve` first.
  It refuses while something answers on Liber's port, since a running proxy would record a chat
  again.
  - One session's purge deletes its requests, items, plan versions, summaries and token counts,
    and its originals, except those another session also has (that session's recall needs
    them). It then vacuums the database so the deleted text doesn't stay in free pages.
  - Requests Liber never tied to a session (it couldn't read or identify them) aren't part of
    any session: purge counts them before asking, and only a full `liber purge` removes them.
  - If a file can't be deleted (on Windows, one another program has open), purge says what's
    left and exits with 1. `liber purge --vacuum` finishes a vacuum that was held back.
  - Like any deleted file, the bytes may stay on the disk itself until the filesystem reuses the
    space. A chat that is still in use is recorded again, as a new session, on its next request.
- Content you choose to edit is kept locally even with body recording off: the originals of
  offloaded items and summarized ranges in `~/.liber/blobs/` (files mode 600, for undo and
  recall) and summary text in the plan versions. Recall only reads them, and gives them only to the
  client that started `liber mcp`.
- With `LIBER_WORKER_API_KEY` set, each completed exchange is sent to the summary model on the
  same upstream, and its summary is kept in `liber.db` (also with body recording off). That
  includes code blocks from the assistant's replies that the summarizer chose to keep word for
  word ([ADR 0017](docs/decisions/0017-keep-code-in-summaries.md)).
- A chat you've named can be asked by your other chats. Each consult sends that chat's
  conversation, as Liber would send it, to the upstream with `LIBER_WORKER_API_KEY`, and
  gives the answer to the chat that asked ([ADR 0024](docs/decisions/0024-cross-chat-consults.md)).

## License

[Apache License 2.0](LICENSE); see also [NOTICE](NOTICE). The dashboard ships HTMX 2.0.4
(`liber/dashboard/static/htmx.min.js`), which keeps its own Zero-Clause BSD license
(`liber/dashboard/static/htmx.LICENSE`).

