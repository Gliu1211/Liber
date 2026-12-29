"""Runtime settings, read from `LIBER_*` environment variables (ARCHITECTURE.md §1, §8, §11).

Why a settings object: every tunable lives in one typed place instead of being scattered as
constants, and tests can build a `Settings(...)` pointing at a temporary directory and a fake
upstream. Later sessions add the context-window threshold and the pricing table here (§6).
"""

from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# Also used by the Tier 1 harness, which must not depend on the developer's LIBER_* variables.
DEFAULT_WAL_CHECKPOINT_SECONDS = 1.0
DEFAULT_SUMMARY_MODEL = "claude-haiku-5-5"


class Rates(BaseModel):
    """Prices in US dollars per million tokens."""

    input: float
    cache_write: float  # 5-minute prompt cache
    cache_read: float
    # What the model writes. Only Tier 2 uses it (evals/tier2.py): a plan changes what goes in, not
    # what comes out. Optional, so a price table set in LIBER_PRICING before it existed still loads.
    output: float | None = None

    @property
    def cache_write_1h(self) -> float:
        """Writing to the 1-hour prompt cache. Twice the input price, for every model on the price list, so
        it isn't a field of its own (docs/decisions/0031)."""
        return 2 * self.input


class LongPromptRates(Rates):
    above_tokens: int  # these rates apply to requests with more input tokens than this


class ModelPrice(Rates):
    """One model's prices (plan/cost.py). Some models charge more per token for long prompts."""

    long_prompt: LongPromptRates | None = None

    def rates_for(self, input_tokens: int) -> Rates:
        """The rates a request with `input_tokens` input tokens is charged at."""
        if self.long_prompt is not None and input_tokens > self.long_prompt.above_tokens:
            return self.long_prompt
        return self


# §6: "pricing ratios come from a user-editable config table, not hard-coded claims". Every rate is
# Anthropic's published one as of PRICING_DATE (https://platform.claude.com/docs/en/about-claude/pricing;
# cache_write is the 5-minute one). Check the current price list; LIBER_PRICING (JSON) replaces the
# whole table. Keys are model id prefixes; the longest matching one is used, so a point release priced
# differently from its base model needs its own entry (cache reads aren't always 0.1 x input).
# ("claude-fable-5-2" would also match a dated "claude-fable-5-2026..."; ids this new carry no date.)
# "claude-opus-4" is the price of Opus 4.5 to 4.8; Opus 4 and 4.1 cost more, but are retired from the API.
PRICING_DATE = "2026-12-28"
DEFAULT_PRICING = {
    "claude-fable-5-2": ModelPrice(input=8.0, cache_write=10.0, cache_read=0.20, output=40.0),
    "claude-fable-5-1": ModelPrice(input=10.0, cache_write=12.5, cache_read=0.25, output=50.0),
    "claude-fable-5": ModelPrice(input=10.0, cache_write=12.5, cache_read=1.0, output=50.0),
    "claude-opus-5-6": ModelPrice(input=4.0, cache_write=5.0, cache_read=0.20, output=20.0),
    "claude-opus-5-5": ModelPrice(input=4.0, cache_write=5.0, cache_read=0.20, output=20.0),
    "claude-opus-5": ModelPrice(input=5.0, cache_write=6.25, cache_read=0.50, output=25.0),
    "claude-opus-4": ModelPrice(input=5.0, cache_write=6.25, cache_read=0.50, output=25.0),
    "claude-sonnet-5-6": ModelPrice(input=2.0, cache_write=2.5, cache_read=0.10, output=10.0),
    "claude-sonnet-5-5": ModelPrice(input=2.0, cache_write=2.5, cache_read=0.10, output=10.0),
    "claude-sonnet-5": ModelPrice(input=2.0, cache_write=2.5, cache_read=0.20, output=10.0),
    "claude-sonnet-4-6": ModelPrice(input=3.0, cache_write=3.75, cache_read=0.30, output=15.0),
    "claude-haiku-5-5": ModelPrice(
        input=0.10,
        cache_write=0.125,
        cache_read=0.01,
        output=0.50,
        long_prompt=LongPromptRates(above_tokens=100_000, input=0.50, cache_write=0.625, cache_read=0.05, output=2.50),
    ),
}


# §6 threshold, per model (owner, 2026-12-01; docs/decisions/0020): the share of the model's
# context window past which a chat is marked urgent, and past which LIBER_THRESHOLD_AUTO_APPLY (if
# on) applies the suggested plan. 0.7 for 200k windows (140k tokens); 0.2 for 1M windows (200k
# tokens, about where a 200k model would stop). Starting points. Keys are model id prefixes, the
# longest matching one is used (the windows are in plan/policy.CONTEXT_WINDOWS); LIBER_CONTEXT_THRESHOLDS
# (JSON) replaces the table, and LIBER_CONTEXT_THRESHOLD covers a model with a window but no entry.
DEFAULT_CONTEXT_THRESHOLDS = {
    "claude-haiku-4-5": 0.7,
    "claude-fable-5": 0.2,
    "claude-mythos-5": 0.2,
    "claude-opus-5": 0.2,
    "claude-opus-4-8": 0.2,
    "claude-opus-4-7": 0.2,
    "claude-opus-4-6": 0.2,
    "claude-sonnet-5": 0.2,
    "claude-sonnet-4-6": 0.2,
    "claude-haiku-5-5": 0.2,
}


Share = Annotated[float, Field(gt=0, le=1)]  # a share of the context window


def _default_data_dir() -> Path:
    return Path.home() / ".liber"


class Settings(BaseSettings):
    """All of Liber's configuration. Example: `LIBER_PORT=9000 liber serve`."""

    model_config = SettingsConfigDict(env_prefix="LIBER_")

    # Hard rule 3: listen on loopback only, so nothing else on the network can use the proxy.
    host: str = "127.0.0.1"
    port: int = 8484

    # Where requests are forwarded. Point this at another Anthropic-compatible gateway if needed.
    upstream_base_url: str = "https://api.anthropic.com"

    # SQLite database and (later) content blobs live here (§8).
    data_dir: Path = Field(default_factory=_default_data_dir)

    # §11: request/response bodies are recorded by default (needed for undo and evals) but can
    # be switched off. Usage numbers and latency are always recorded; they contain no content.
    record_bodies: bool = True
    # `liber purge` asks "Delete it? [y/N]" before deleting anything (docs/decisions/0023). False:
    # it deletes without asking, as `--yes` does for one run.
    purge_confirm: bool = True

    # Long replies can stream for many minutes, so the read timeout (the longest silence we
    # tolerate between two chunks) is generous. Connecting should be quick.
    upstream_connect_timeout: float = 10.0
    upstream_read_timeout: float = 600.0

    # How often a background task copies SQLite's write-ahead log into the database file.
    # Requests never do it themselves (docs/decisions/0008). SQLite's own default waits for
    # 1000 pages (~4 MB); a second of Liber's writes is usually far less than that.
    # Must be > 0: zero would make the background task checkpoint in a tight loop.
    wal_checkpoint_seconds: float = Field(default=DEFAULT_WAL_CHECKPOINT_SECONDS, gt=0)

    # §6 break points (plan/policy.py). Idle: a pending plan version is applied on the next new
    # turn once the conversation was idle this long. None: longer than the provider keeps it in its
    # prompt cache, five minutes or one hour as the client asks (docs/decisions/0031).
    idle_apply_seconds: float | None = Field(default=None, gt=0)
    # Threshold: requests filling more than their model's share of the context window are flagged
    # (context_thresholds, per model; context_threshold for a model with a window but no entry).
    # With threshold_auto_apply (v1: off), the worker creates the suggested plan for a chat past it
    # and asks for it to be applied, and a pending version is applied there (docs/decisions/0020).
    context_threshold: float = Field(default=0.7, gt=0, le=1)
    context_thresholds: dict[str, Share] = Field(default_factory=lambda: dict(DEFAULT_CONTEXT_THRESHOLDS))
    threshold_auto_apply: bool = False

    # Suggested plans (docs/decisions/0020; starting points, to tune while dogfooding). Keep the
    # newest turns as they are until they hold this many tokens (estimated, thinking not counted).
    suggest_keep_tokens: int = Field(default=20_000, ge=0)
    # Suggest only a plan that saves at least this many tokens per request, and at least this
    # share of the latest request's size: a small saving isn't worth a cache restart.
    suggest_min_saving_tokens: int = Field(default=10_000, ge=0)
    suggest_min_saving_share: float = Field(default=0.10, ge=0, le=1)

    # Prices for plan cost estimates (plan/cost.py); see DEFAULT_PRICING.
    pricing: dict[str, ModelPrice] = Field(default_factory=lambda: dict(DEFAULT_PRICING))

    # §9 background worker: exact token counts, summaries and topics (liber/worker/). It runs only
    # with its own API key (LIBER_WORKER_API_KEY): client credentials are passed through and never
    # kept (hard rule 2). Without it, plans can't summarize (the CLI says why) and token counts
    # stay estimates. SecretStr: the key never shows in a repr or a log line.
    worker_api_key: SecretStr | None = None
    # The cheap model that writes summaries and topic labels (D10), on the same upstream.
    summary_model: str = DEFAULT_SUMMARY_MODEL
    # ADR 0004 A5 experiment: also read the summarized turns' thinking text and add a labelled
    # "earlier decisions and why" section to the frozen block. Off unless Tier 2 shows it helps.
    carry_forward_reasoning: bool = False

    # Recall (docs/decisions/0021): `liber mcp` serves the liber_recall tool. With recall_hints, new
    # plan versions' pointer notes and frozen blocks name it (fixed per operation, so applied
    # versions keep their bytes). Off by default: naming a tool the client doesn't have would only
    # confuse the model, so turn it on once `claude mcp add liber -- liber mcp` is set up.
    recall_hints: bool = False
    # What one recall returns: pages of about this many tokens; with a search, this many lines of
    # context around each matching line and at most this many matches. Starting points, to tune.
    recall_page_tokens: int = Field(default=4000, ge=100)
    recall_context_lines: int = Field(default=3, ge=0)
    recall_max_matches: int = Field(default=20, ge=1)

    # Cross-chat consults (`liber_ask_chat`, docs/decisions/0024): the most an answer may use
    # (thinking included), and a model for every consult instead of the target chat's own (None:
    # the target's; another model forgoes its prompt cache and its thinking blocks).
    consult_max_tokens: int = Field(default=16_000, gt=0)
    consult_model: str | None = None

    log_level: str = "INFO"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "liber.db"

    @property
    def blobs_dir(self) -> Path:
        """Offloaded and summarized originals, by hash (cache/blobs.py)."""
        return self.data_dir / "blobs"
