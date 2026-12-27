"""Prices for plan cost estimates (liber/config.py, liber/plan/cost.py, ARCHITECTURE.md §6)."""

import json
from dataclasses import dataclass

import pytest

from liber.config import DEFAULT_PRICING, Settings
from liber.model.items import Operation, OperationKind, Plan
from liber.plan import cost


@dataclass(frozen=True)
class FakeItem:
    id: str
    kind: str
    msg_index: int
    tokens: int


@pytest.mark.parametrize(
    ("model", "rates"),
    [
        # Input, 5-minute cache write, cache read: https://platform.claude.com/docs/en/about-claude/pricing
        # (read 2026-12-22). Point releases have their own prices, so each one is checked by its full id.
        ("claude-fable-5-2", (8.0, 10.0, 0.20)),
        ("claude-fable-5-1", (10.0, 12.5, 0.25)),
        ("claude-fable-5", (10.0, 12.5, 1.0)),
        ("claude-opus-5-6", (4.0, 5.0, 0.20)),
        ("claude-opus-5-5", (4.0, 5.0, 0.20)),
        ("claude-opus-5", (5.0, 6.25, 0.50)),
        ("claude-opus-4-8", (5.0, 6.25, 0.50)),
        ("claude-opus-4-7", (5.0, 6.25, 0.50)),
        ("claude-opus-4-6", (5.0, 6.25, 0.50)),
        ("claude-opus-4-5-20251101", (5.0, 6.25, 0.50)),
        ("claude-sonnet-5-6", (2.0, 2.5, 0.10)),
        ("claude-sonnet-5-5", (2.0, 2.5, 0.10)),
        ("claude-sonnet-5", (2.0, 2.5, 0.20)),
        ("claude-sonnet-4-6", (3.0, 3.75, 0.30)),
    ],
)
def test_default_prices_match_the_published_ones(model: str, rates: tuple[float, float, float]) -> None:
    price = cost.price_for(model, DEFAULT_PRICING)

    assert price is not None and (price.input, price.cache_write, price.cache_read) == rates


@pytest.mark.parametrize(
    ("model", "output"),
    [
        # Same page, read 2026-12-26. Tier 2 prices what a reply cost with these (docs/decisions/0029).
        ("claude-fable-5-2", 40.0),
        ("claude-fable-5-1", 50.0),
        ("claude-fable-5", 50.0),
        ("claude-opus-5-6", 20.0),
        ("claude-opus-5-5", 20.0),
        ("claude-opus-5", 25.0),
        ("claude-opus-4-8", 25.0),
        ("claude-sonnet-5-6", 10.0),
        ("claude-sonnet-5-5", 10.0),
        ("claude-sonnet-5", 10.0),
        ("claude-sonnet-4-6", 15.0),
        ("claude-haiku-5-5", 0.50),
    ],
)
def test_default_output_prices_match_the_published_ones(model: str, output: float) -> None:
    price = cost.price_for(model, DEFAULT_PRICING)

    assert price is not None and price.output == output


def test_haiku_5_5_charges_more_above_100k_tokens() -> None:
    haiku = DEFAULT_PRICING["claude-haiku-5-5"]

    short, long = haiku.rates_for(100_000), haiku.rates_for(100_001)

    assert (short.input, short.cache_write, short.cache_read) == (0.10, 0.125, 0.01)
    assert (long.input, long.cache_write, long.cache_read) == (0.50, 0.625, 0.05)
    assert (short.output, long.output) == (0.50, 2.50)
    assert DEFAULT_PRICING["claude-opus-5-5"].rates_for(900_000) is DEFAULT_PRICING["claude-opus-5-5"]  # no tier


def test_cost_prices_each_request_at_its_own_tier() -> None:
    # Deleting a 100k-token item takes the request from the long-prompt tier to the base one.
    items = [FakeItem("big", "text", 0, 100_000), FakeItem("rest", "text", 1, 50_000)]
    pending = Plan(operations=(Operation(kind=OperationKind.DELETE, item_ids=("big",)),))

    estimate = cost.estimate(items, Plan(), pending, DEFAULT_PRICING["claude-haiku-5-5"])

    assert (estimate.tokens_now, estimate.tokens_after) == (150_000, 50_000)
    assert estimate.saving_per_turn == pytest.approx((150_000 * 0.05 - 50_000 * 0.01) / 1_000_000)
    assert estimate.one_time_cost == pytest.approx(50_000 * (0.125 - 0.01) / 1_000_000)  # base rates after


def test_a_long_prompt_tier_can_be_set_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    table = {
        "my-model": {
            "input": 1.0,
            "cache_write": 1.25,
            "cache_read": 0.1,
            "long_prompt": {"above_tokens": 1000, "input": 2.0, "cache_write": 2.5, "cache_read": 0.2},
        }
    }
    monkeypatch.setenv("LIBER_PRICING", json.dumps(table))

    price = Settings().pricing["my-model"]

    assert price.rates_for(1000).cache_read == 0.1 and price.rates_for(1001).cache_read == 0.2


def test_dropped_thinking_is_not_counted_as_a_smaller_request() -> None:
    """2026-11-08 Tier 2: leaving earlier thinking out saved ~nothing at the API, while its estimate
    (signature included) made plans look smaller. Sizes now leave thinking out on both sides."""
    from liber.model.items import Operation, OperationKind, Plan
    from liber.plan.cost import CountedItem, estimate

    items = [
        CountedItem("q", "text", 0, 100),
        CountedItem("t", "thinking", 1, 1000),  # mostly signature
        CountedItem("a", "text", 1, 20),
        CountedItem("next", "text", 2, 10),
        CountedItem("later", "thinking", 3, 500),  # after the summary: left out once the version applies
    ]
    summary = Operation(kind=OperationKind.SUMMARIZE, item_ids=("q", "t", "a"), summary="s" * 600)  # 150 tokens

    result = estimate(items, Plan(), Plan(operations=(summary,)), None)

    assert (result.tokens_now, result.tokens_after) == (130, 160)  # bigger: the summary outweighs 120 tokens of text
    assert result.dropped_thinking_blocks == 1 and result.dropped_thinking_tokens == 500  # still shown, apart
