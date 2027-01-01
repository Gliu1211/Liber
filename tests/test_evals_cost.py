"""The cost comparison in liber/evals/cost.py: scripted chats, played with and without Liber, and their bills.

Everything runs in this process: the API and the summary model are stand-ins, Liber is the real app.
The blocks of a scripted chat have exactly the size the script gives them, so a bill can be worked out by hand.
"""

from dataclasses import replace

import pytest

from liber.config import DEFAULT_PRICING, PRICING_DATE
from liber.evals import cost
from liber.evals.cost import (
    AFTER_BREAKS,
    CALL,
    CHATS,
    CLAUDE_MD,
    CLIENTS_OWN,
    COMPACT_INSTRUCTION,
    COMPACT_SUMMARY,
    ENVIRONMENT,
    NO_COMPACTION,
    PAST_THRESHOLD,
    WAYS,
    Charge,
    Chat,
    Played,
    Result,
    play,
)
from liber.evals.prompt_cache import CacheUse
from liber.model.cache_lifetime import FIVE_MINUTES, ONE_HOUR

MINUTE = 60
OPUS = "claude-opus-5-6"
PRICE = DEFAULT_PRICING[OPUS]  # per million tokens: $4 in, $5 and $8 to save, $0.20 to read, $20 out

# 1,000 tokens of system prompt and tools; two turns with one tool call each.
SMALL = Chat("small", turns=2, calls=1, question=100, result=400, reply=200, thinking=50, fixed=1000)
START = 1000 + CLAUDE_MD + 100 + ENVIRONMENT  # its first request


def chat_uses(played: Played) -> list[CacheUse]:
    return [charge.use for charge in played.bill if charge.what == "chat"]


# --- Prices ------------------------------------------------------------------------------------------------


def test_the_price_of_one_request() -> None:
    use = CacheUse(read=100_000, written_5m=10_000, written_1h=20_000, uncached=1_000)
    # 100,000 x 0.20 + 10,000 x 5 + 20,000 x 8 + 1,000 x 4 + 500 x 20, per million
    assert cost.dollars(PRICE, use, output=500) == pytest.approx(0.02 + 0.05 + 0.16 + 0.004 + 0.01)


def test_a_long_prompt_has_its_own_price() -> None:
    haiku = DEFAULT_PRICING["claude-haiku-5-5"]
    assert cost.dollars(haiku, CacheUse(uncached=100_000), output=100) == pytest.approx(0.01 + 0.00005)
    assert cost.dollars(haiku, CacheUse(uncached=100_001), output=100) == pytest.approx(0.0500005 + 0.00025)


# --- The client, without Liber -----------------------------------------------------------------------------


async def test_a_small_chat_worked_out_by_hand() -> None:
    played = await play(SMALL, FIVE_MINUTES, NO_COMPACTION, OPUS)
    call = 50 + CALL  # what the model writes: its reasoning and a tool call
    end = 50 + 200  # its reasoning and the answer
    second, third = START + call + 400, START + call + 400 + end + 100
    assert chat_uses(played) == [
        CacheUse(written_5m=START),
        CacheUse(read=START, written_5m=call + 400),
        CacheUse(read=second, written_5m=end + 100),
        CacheUse(read=third, written_5m=call + 400),
    ]
    assert [charge.output for charge in played.bill] == [call, end, call, end]
    written = START + 2 * (call + 400) + end + 100
    read = START + second + third
    output = 2 * (call + end)
    assert played.dollars == pytest.approx((written * 5 + read * 0.20 + output * 20) / 1_000_000)
    assert played.largest_request == third + call + 400


async def test_with_a_one_hour_cache_saving_costs_more_and_reading_the_same() -> None:
    five_minutes = await play(SMALL, FIVE_MINUTES, NO_COMPACTION, OPUS)
    one_hour = await play(SMALL, ONE_HOUR, NO_COMPACTION, OPUS)
    assert chat_uses(one_hour) == [
        replace(use, written_5m=0, written_1h=use.written_5m) for use in chat_uses(five_minutes)
    ]


@pytest.mark.parametrize(
    ("lifetime", "minutes", "expired"),
    [(FIVE_MINUTES, 4, False), (FIVE_MINUTES, 10, True), (ONE_HOUR, 10, False), (ONE_HOUR, 70, True)],
)
async def test_after_a_break_longer_than_the_cache_everything_is_saved_again(
    lifetime: int, minutes: int, expired: bool
) -> None:
    played = await play(replace(SMALL, breaks={2: minutes * MINUTE}), lifetime, NO_COMPACTION, OPUS)
    _, second, first_after_the_break, _ = chat_uses(played)
    assert first_after_the_break.read == (0 if expired else second.total)
    assert first_after_the_break.total == second.total + 50 + 200 + 100


# Five tool results of 100,000 tokens: past 367,000 in the middle of the first turn.
HUGE = replace(SMALL, calls=5, result=100_000)


@pytest.mark.parametrize("lifetime", [FIVE_MINUTES, ONE_HOUR])
async def test_the_client_compacts_when_its_latest_request_was_too_long(lifetime: int) -> None:
    played = await play(replace(HUGE, turns=1), lifetime, CLIENTS_OWN, OPUS)
    assert [charge.what for charge in played.bill] == ["chat"] * 5 + ["compaction", "chat"]
    before, compaction, after = (played.bill[n].use for n in (4, 5, 6))
    assert before.total == START + 4 * (50 + CALL + 100_000)
    # It reads the chat from the cache and saves the latest reply, always for five minutes. The tool
    # result that is still to be sent and the instruction come after the last marker.
    assert compaction == CacheUse(read=before.total, written_5m=50 + CALL, uncached=100_000 + COMPACT_INSTRUCTION)
    assert played.bill[5].output == 50 + COMPACT_SUMMARY
    # The turn goes on: CLAUDE.md and the summary, the tool call (without its reasoning) with its result,
    # and the environment. The system prompt and the tools are still in the cache.
    assert after.read == 1000
    assert after.total == 1000 + CLAUDE_MD + COMPACT_SUMMARY + CALL + 100_000 + ENVIRONMENT
    assert played.compactions == 1


async def test_without_compaction_the_chat_just_grows() -> None:
    played = await play(replace(HUGE, breaks={2: 70 * MINUTE}), ONE_HOUR, NO_COMPACTION, OPUS)
    assert played.compactions == 0
    assert played.largest_request > 1_000_000


# 3 x 70,000 tokens in the first turn, then a break.
LONG_BREAK = replace(SMALL, calls=3, result=70_000, breaks={2: 70 * MINUTE})


@pytest.mark.parametrize(
    ("chat", "lifetime"),
    [
        (LONG_BREAK, FIVE_MINUTES),  # it does so only with the one-hour cache
        (replace(LONG_BREAK, breaks={2: 50 * MINUTE}), ONE_HOUR),  # the user is back before the cache expires
        (replace(LONG_BREAK, left_open=False), ONE_HOUR),  # it was closed
        (replace(LONG_BREAK, result=60_000), ONE_HOUR),  # less than 200,000 tokens
    ],
)
async def test_a_break_alone_does_not_make_the_client_compact(chat: Chat, lifetime: int) -> None:
    assert (await play(chat, lifetime, CLIENTS_OWN, OPUS)).compactions == 0


@pytest.mark.parametrize(
    ("minutes", "result", "still_there"),
    [
        (70, 70_000, 1000),
        (180, 70_000, 0),
        (70, 120_000, 1000),  # with the summary it's past 367,000 tokens, but one compaction is enough
    ],
)
async def test_the_client_compacts_a_long_chat_before_its_one_hour_cache_expires(
    minutes: int, result: int, still_there: int
) -> None:
    chat = replace(LONG_BREAK, result=result, breaks={2: minutes * MINUTE})
    played = await play(chat, ONE_HOUR, CLIENTS_OWN, OPUS)
    assert [charge.what for charge in played.bill] == ["chat"] * 4 + ["compaction"] + ["chat"] * 4
    compaction, after = played.bill[4].use, played.bill[5].use
    assert compaction.read == played.bill[3].use.total  # 55 minutes later: still in the cache
    assert after.total == 1000 + CLAUDE_MD + COMPACT_SUMMARY + 200 + 100 + ENVIRONMENT
    # The compaction used the system prompt and the tools, so they are kept for one more hour.
    assert after.read == still_there


# --- With Liber in between ---------------------------------------------------------------------------------


@pytest.mark.parametrize("way", [AFTER_BREAKS, PAST_THRESHOLD])
@pytest.mark.parametrize("lifetime", [FIVE_MINUTES, ONE_HOUR])
async def test_without_a_plan_liber_adds_only_the_summary_model_s_calls(way: cost.Way, lifetime: int) -> None:
    direct = await play(SMALL, lifetime, CLIENTS_OWN, OPUS)
    through_liber = await play(SMALL, lifetime, way, OPUS)
    assert [charge for charge in through_liber.bill if charge.what != "summary"] == direct.bill
    summaries = [charge for charge in through_liber.bill if charge.what == "summary"]
    assert len(summaries) == 1  # the first turn: the second is still going on
    # What the turn holds, CLAUDE.md and the environment included, but not its reasoning; and the
    # instructions. Priced as Haiku 5.5: $0.10 in, $0.50 out.
    turn = CLAUDE_MD + 100 + ENVIRONMENT + CALL + 400 + 200
    assert turn < summaries[0].use.uncached < turn + 1000
    assert summaries[0].dollars == pytest.approx(
        (summaries[0].use.uncached * 0.10 + summaries[0].output * 0.50) / 1_000_000
    )
    assert (through_liber.plans, through_liber.largest_request) == (0, direct.largest_request)


# Turns of about 8,400 tokens. After the fifth, two are old enough to be summarized.
WITH_A_BREAK = replace(SMALL, turns=8, result=8000, breaks={7: 6 * MINUTE})


async def test_a_suggestion_takes_effect_after_the_next_break() -> None:
    before_that = 2 * 6  # requests in the first six turns
    without = await play(WITH_A_BREAK, FIVE_MINUTES, CLIENTS_OWN, OPUS)
    played = await play(WITH_A_BREAK, FIVE_MINUTES, AFTER_BREAKS, OPUS)
    uses, uses_without = chat_uses(played), chat_uses(without)
    assert uses[:before_that] == uses_without[:before_that]
    first_with_plan, next_one = uses[before_that : before_that + 2]
    # Two turns are gone (each 100 + 50 + CALL + 8,000 + 50 + 200), and the reasoning of the other four
    # (100 each). In their place there are two summaries of about 150 tokens, with a few words around them.
    gone = uses_without[before_that].total - first_with_plan.total
    turns_and_reasoning = 2 * (8400 + CALL) + 4 * 100
    assert turns_and_reasoning - 800 < gone < turns_and_reasoning - 300
    assert first_with_plan.read == 0  # the cache had expired anyway
    assert next_one.read == first_with_plan.total
    assert played.plans == 1
    assert [charge.edited for charge in played.bill if charge.what == "chat"] == [False] * before_that + [True] * 4


@pytest.mark.parametrize(("lifetime", "minutes"), [(FIVE_MINUTES, 4), (ONE_HOUR, 50)])
async def test_a_break_shorter_than_the_cache_s_lifetime_changes_nothing(lifetime: int, minutes: int) -> None:
    chat = replace(WITH_A_BREAK, breaks={7: minutes * MINUTE})
    played = await play(chat, lifetime, AFTER_BREAKS, OPUS)
    without = await play(chat, lifetime, CLIENTS_OWN, OPUS)
    assert played.plans == 0
    assert chat_uses(played) == chat_uses(without)


async def test_past_the_threshold_the_plan_takes_effect_at_the_next_turn() -> None:
    chat = replace(SMALL, turns=6, calls=2, result=24_000)  # about 48,600 tokens a turn
    played = await play(chat, FIVE_MINUTES, PAST_THRESHOLD, OPUS)
    sizes = [use.total for use in chat_uses(played)]
    crossing = next(n for n, size in enumerate(sizes) if size >= 200_000)
    next_turn = (crossing // 3 + 1) * 3
    assert sizes[:next_turn] == sorted(sizes[:next_turn])  # it only grows until then
    assert sizes[next_turn] < 100_000
    # No break, so the system prompt and the tools are read, and the rest is saved again.
    assert chat_uses(played)[next_turn].read == 1000
    assert played.plans == 1
    waiting = await play(chat, FIVE_MINUTES, AFTER_BREAKS, OPUS)
    assert waiting.plans == 0  # the usual button waits for a break, and there is none


async def test_leaving_out_the_worker_s_search_below_the_threshold_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = replace(SMALL, turns=6, calls=2, result=24_000)
    expected = await play(chat, FIVE_MINUTES, PAST_THRESHOLD, OPUS)
    monkeypatch.setattr(cost, "threshold_for", lambda policy, model: 0.0)  # now it searches after every request
    assert await play(chat, FIVE_MINUTES, PAST_THRESHOLD, OPUS) == expected


async def test_with_liber_the_client_still_compacts_if_the_chat_gets_that_far() -> None:
    played = await play(replace(HUGE, turns=1), FIVE_MINUTES, AFTER_BREAKS, OPUS)
    direct = await play(replace(HUGE, turns=1), FIVE_MINUTES, CLIENTS_OWN, OPUS)
    assert played.compactions == direct.compactions == 1
    assert [charge for charge in played.bill if charge.what != "summary"] == direct.bill


def kinds_of_requests(played: Played) -> list[str]:
    return [
        charge.what + (" with a plan" if charge.edited else "") for charge in played.bill if charge.what != "summary"
    ]


async def test_the_client_s_compaction_ends_a_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    """The chat that goes on after it has another beginning, so for Liber it's a new one."""
    monkeypatch.setattr(cost, "COMPACTS_AT", 60_000)
    played = await play(replace(WITH_A_BREAK, turns=11), FIVE_MINUTES, AFTER_BREAKS, OPUS)
    assert kinds_of_requests(played) == (
        ["chat"] * 12 + ["chat with a plan"] * 6 + ["compaction with a plan"] + ["chat"] * 4
    )
    assert (played.plans, played.compactions) == (1, 1)


async def test_a_waiting_plan_can_take_effect_on_the_compaction_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a break, the client compacts before it sends the user's question. For Liber that request is a
    new turn like any other."""
    monkeypatch.setattr(cost, "COMPACTS_AT", 55_000)
    played = await play(WITH_A_BREAK, FIVE_MINUTES, AFTER_BREAKS, OPUS)
    direct = await play(WITH_A_BREAK, FIVE_MINUTES, CLIENTS_OWN, OPUS)
    assert kinds_of_requests(played) == ["chat"] * 12 + ["compaction with a plan"] + ["chat"] * 4
    smaller, whole = (each.bill[[c.what for c in each.bill].index("compaction")].use for each in (played, direct))
    assert smaller.total < whole.total - 15_000  # two turns of about 8,400 tokens are gone
    assert (played.plans, played.compactions) == (1, 1)


async def test_the_developer_s_own_settings_change_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = await play(WITH_A_BREAK, FIVE_MINUTES, AFTER_BREAKS, OPUS)
    monkeypatch.setenv("LIBER_WORKER_API_KEY", "a-real-key")
    monkeypatch.setenv("LIBER_SUGGEST_KEEP_TOKENS", "0")
    monkeypatch.setenv("LIBER_IDLE_APPLY_SECONDS", "1")
    monkeypatch.setenv("LIBER_THRESHOLD_AUTO_APPLY", "true")
    assert await play(WITH_A_BREAK, FIVE_MINUTES, AFTER_BREAKS, OPUS) == expected


async def test_if_liber_falls_back_there_is_no_number(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object) -> None:
        raise ValueError("a bug")

    monkeypatch.setattr("liber.pipeline.parse", broken)
    with pytest.raises(RuntimeError, match="fallback"):
        await play(SMALL, FIVE_MINUTES, AFTER_BREAKS, OPUS)


async def test_if_a_summary_fails_there_is_no_number(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*args: object) -> None:
        raise ValueError("a bug")

    monkeypatch.setattr(cost.StandInSummaryModel, "structured", broken)
    with pytest.raises(RuntimeError, match="summary"):
        await play(SMALL, FIVE_MINUTES, AFTER_BREAKS, OPUS)


# --- What would use up a saving ----------------------------------------------------------------------------


def charge(read: int, written: int, edited: bool = True, what: str = "chat", lifetime: int = FIVE_MINUTES) -> Charge:
    use = CacheUse(read=read, written_5m=written) if lifetime == FIVE_MINUTES else CacheUse(read, written_1h=written)
    return Charge(what, use, output=100, dollars=0.0, edited=edited)


def test_extra_reasoning_is_paid_for_once_saved_once_and_then_read_with_every_request() -> None:
    bill = [charge(9000, 500, edited=False), charge(1000, 4000), charge(5000, 500), charge(5500, 500)]
    # One more token in each of the three requests after the plan. Per million: 3 x 20 for writing them; the
    # second request saves the first one's (5), the third saves the second one's (5) and reads the first (0.20).
    assert cost.extra_reasoning(0.000702, bill, PRICE) == pytest.approx(702 / (60 + 5 + 5 + 0.20))


def test_after_a_break_the_extra_reasoning_is_saved_again() -> None:
    bill = [charge(1000, 4000), charge(5000, 500), charge(0, 6000)]
    assert cost.extra_reasoning(0.001, bill, PRICE) == pytest.approx(1000 / (60 + 5 + 2 * 5))


def test_a_plan_or_a_compaction_takes_the_extra_reasoning_out() -> None:
    bill = [charge(1000, 4000), charge(5000, 500), charge(1000, 2000)]  # the third is shorter than the second
    assert cost.extra_reasoning(0.001, bill, PRICE) == pytest.approx(1000 / (60 + 5))


def test_the_client_s_compaction_reads_the_extra_reasoning_and_the_summary_model_never_sees_it() -> None:
    bill = [
        charge(1000, 4000),
        charge(0, 900, edited=False, what="summary"),
        charge(5000, 500),
        charge(5500, 500, what="compaction"),
        charge(1000, 2000, edited=False),
    ]
    # Three requests of the chat write one. The compaction saves the second one's and reads the first one's.
    assert cost.extra_reasoning(0.001, bill, PRICE) == pytest.approx(1000 / (60 + 5 + 5 + 0.20))


def test_with_a_one_hour_cache_saving_the_extra_reasoning_costs_more() -> None:
    bill = [charge(1000, 4000, lifetime=ONE_HOUR), charge(5000, 500, lifetime=ONE_HOUR)]
    assert cost.extra_reasoning(0.001, bill, PRICE) == pytest.approx(1000 / (40 + 8))


async def test_with_that_much_more_reasoning_the_saving_is_really_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    own = (await play(WITH_A_BREAK, FIVE_MINUTES, CLIENTS_OWN, OPUS)).dollars
    played = await play(WITH_A_BREAK, FIVE_MINUTES, AFTER_BREAKS, OPUS)
    more = cost.extra_reasoning(own - played.dollars, played.bill, PRICE)
    assert more is not None and more > 500
    ordinary = cost.reasoning

    def longer_after_the_plan(tokens: int, words: str) -> cost.Block:
        reply = int(words.removeprefix("thought "))
        return ordinary(tokens + (round(more) if reply > 2 * 6 else 0), words)  # the plan comes with turn 7

    monkeypatch.setattr(cost, "reasoning", longer_after_the_plan)
    wordy = await play(WITH_A_BREAK, FIVE_MINUTES, AFTER_BREAKS, OPUS)
    assert wordy.dollars == pytest.approx(own, abs=0.0001)


def test_without_a_plan_or_a_saving_there_is_nothing_to_use_up() -> None:
    assert cost.extra_reasoning(0.001, [charge(1000, 4000, edited=False)], PRICE) is None
    assert cost.extra_reasoning(-0.001, [charge(1000, 4000)], PRICE) is None


# --- The chats and the report ------------------------------------------------------------------------------


def test_the_chats_of_adr_0030() -> None:
    assert [chat.name for chat in CHATS] == [
        "short",
        "long, no breaks",
        "a working day",
        "several long days",
        "several short days",
        "few tool calls",
    ]


def test_why_several_days_are_there_twice() -> None:
    """With a one-hour cache, Claude Code compacts a chat of 200,000 tokens before Liber gets to it."""

    def size_at_the_first_break(chat: Chat) -> int:
        a_turn = chat.question + chat.calls * (CALL + chat.result) + chat.reply + (chat.calls + 1) * chat.thinking
        return chat.fixed + CLAUDE_MD + ENVIRONMENT + (min(chat.breaks) - 1) * a_turn

    long_days, short_days = (
        next(chat for chat in CHATS if chat.name == f"several {n} days") for n in ("long", "short")
    )
    assert size_at_the_first_break(short_days) < cost.IDLE_COMPACTS_FROM < size_at_the_first_break(long_days)


def test_the_breaks_in_words() -> None:
    chat = replace(SMALL, breaks={2: 10 * MINUTE, 3: 70 * MINUTE, 4: 10 * MINUTE, 5: 14 * 60 * MINUTE})
    assert cost.breaks_in_words(SMALL) == "none"
    assert cost.breaks_in_words(chat) == "2 x 10 minutes, 1 x 70 minutes, 1 x 14 hours (client left open)"
    assert cost.breaks_in_words(replace(SMALL, breaks={2: 600}, left_open=False)) == "1 x 10 minutes (client closed)"


def played_for(dollars: float, plans: int = 0) -> Played:
    use = CacheUse(read=1000, written_5m=200_000)
    return Played([Charge("chat", use, output=100, dollars=dollars, edited=plans > 0)], plans)


def a_result(chat: Chat, lifetime: int, *dollars: float, plans: int = 1) -> Result:
    none, own, breaks, threshold = dollars
    played = [played_for(none), played_for(own), played_for(breaks, plans), played_for(threshold, plans)]
    return Result(chat, lifetime, dict(zip([way.name for way in WAYS], played, strict=True)))


def test_the_report_compares_with_both() -> None:
    cheaper, dearer = Chat("cheaper", turns=3, calls=1), Chat("dearer", turns=4, calls=0)
    results = [a_result(cheaper, FIVE_MINUTES, 10.0, 8.0, 6.0, 9.04), a_result(dearer, ONE_HOUR, 2.0, 2.0, 2.3, 1.9)]
    text = cost.report(results, OPUS)
    assert "| $10.00 | $8.00 | $6.00 (-40% / -25%) | $9.04 (-10% / +13%) |" in text
    assert "| $2.00 | $2.00 | $2.30 (+15% / +15%) | $1.90 (-5% / -5%) |" in text
    assert PRICING_DATE in text and OPUS in text


def test_the_report_says_what_the_chats_assume() -> None:
    with_calls = replace(SMALL, name="with calls", breaks={2: 600})
    without_calls = replace(SMALL, name="without calls", calls=0, fixed=40_000, reply=1250)
    results = [a_result(chat, life, 2, 2, 1, 1) for chat in (with_calls, without_calls) for life in cost.LIFETIMES]
    text = cost.report(results, OPUS)
    # Turns, calls, breaks; system prompt and tools, question, tool result, answer, reasoning.
    assert text.count("| with calls | 2 | 1 | 1 x 10 minutes (client left open) | 1,000 | 100 | 400 | 200 | 50 |") == 1
    assert text.count("| without calls | 2 | 0 | none | 40,000 | 100 | - | 1,250 | 50 |") == 1
    for size in (CLAUDE_MD, ENVIRONMENT, COMPACT_SUMMARY, cost.LIBER_SUMMARY):
        assert f"{size:,} tokens" in text


def test_the_numbers_behind_a_result() -> None:
    bill = [
        replace(charge(90_000, 500, edited=False), dollars=0.5),
        replace(charge(0, 900, edited=False, what="summary"), dollars=0.02),
        replace(charge(40_000, 9000), dollars=0.48),
    ]
    played = [played_for(2.0), played_for(1.5), Played(bill, plans=1), played_for(1.5)]
    result = Result(SMALL, FIVE_MINUTES, dict(zip([way.name for way in WAYS], played, strict=True)))
    # $1.00 less than without compaction, $0.50 less than the client's own. The one request with a plan could
    # write that much more at $20 per million.
    assert cost.detail_rows(result, PRICE) == [
        ["small, five-minute cache: Liber, after breaks", "1", "0", "90,500", "$0.02", "50,000 / 25,000"]
    ]
    assert len(cost.DETAIL_COLUMNS) == 6


def test_the_report_says_how_to_quote_it_and_what_is_checked() -> None:
    """ADR 0030's rules for a claim, and how little the paid check covered. The report is for another model than
    the check, so it has to name that one too."""
    text = cost.report([a_result(SMALL, ONE_HOUR, 2.0, 2.0, 2.3, 1.9)], "claude-sonnet-5-6")
    advice = next(line for line in text.splitlines() if line.startswith("**If you quote a number,**"))
    for rule in ("scripted chat", "which chat", "which model", "which cache", "both comparisons"):
        assert rule in advice
    for rule in ("date of the prices", "where Liber costs more", "never give one number alone"):
        assert rule in advice
    checked = next(line for line in text.splitlines() if cost.RULES_CHECKED in line)
    for limit in ("one chat on Opus 5.6", "one-hour cache", "without breaks", "without the client's own compaction"):
        assert limit in checked
    assert "come from the API's docs" in checked and "It covers nothing else." in checked
    threshold = next(line for line in text.splitlines() if line.startswith("- Liber, past the threshold"))
    assert "off by default" in threshold


def test_the_report_says_where_liber_costs_more() -> None:
    chats = [Chat(name, turns=3, calls=1) for name in ("cheaper", "dearer", "no plan")]
    results = [
        a_result(chats[0], FIVE_MINUTES, 10.0, 8.0, 6.0, 9.04),
        a_result(chats[1], ONE_HOUR, 2.0, 2.0, 2.3, 1.9),
        a_result(chats[2], ONE_HOUR, 1.0, 1.1, 1.106, 0.99, plans=0),
    ]
    lines = cost.where_liber_costs_more(results)
    # The largest difference first. The savings aren't in the list.
    assert lines == [
        "- dearer, one-hour cache: Liber, after breaks: +15% compared with no compaction, "
        "+15% compared with the client's own",
        "- cheaper, five-minute cache: Liber, past the threshold: +13% compared with the client's own",
        "- no plan, one-hour cache: Liber, after breaks: +11% compared with no compaction, "
        "+0.5% compared with the client's own (no plan took effect: this is what the summaries cost)",
    ]
    assert "\n".join(lines) in cost.report(results, OPUS)
    assert "In none of these chats." in cost.report([a_result(chats[0], ONE_HOUR, 2.0, 2.0, 1.0, 1.0)], OPUS)


def test_the_chats_run_side_by_side_and_come_back_in_order() -> None:
    chats = [replace(SMALL, turns=turns) for turns in (1, 2, 3)]
    played = cost.in_parallel([(chat, FIVE_MINUTES, NO_COMPACTION, OPUS) for chat in chats])
    assert [len(one.bill) for one in played] == [2, 4, 6]


def test_the_command_prints_the_report(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cost, "CHATS", (LONG_BREAK,))
    monkeypatch.setattr(cost, "in_parallel", lambda jobs: [cost.play_job(job) for job in jobs])
    cost.main(["--model", "claude-sonnet-5-6"])
    text = capsys.readouterr().out
    assert "claude-sonnet-5-6" in text
    assert text.count("| small | $") == 2  # once for each lifetime
    assert "| small, one-hour cache: The client's own | 0 | 1 |" in text  # it compacts in the break
    cost.main(["--closed-in-breaks"])
    assert "| small, one-hour cache: The client's own | 0 | 1 |" not in capsys.readouterr().out


def test_the_command_refuses_a_model_it_has_no_numbers_for(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cost.main(["--model", "claude-unknown-9"])
    assert "claude-unknown-9: only models with a known price" in capsys.readouterr().err
