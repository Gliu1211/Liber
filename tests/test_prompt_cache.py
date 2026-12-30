"""The caching rules in liber/evals/prompt_cache.py: one test per rule, with an example worked out by hand.

The rules are the API's (https://platform.claude.com/docs/en/build-with-claude/prompt-caching, read on
2026-12-29). Where a test rests on something the docs don't say, it says so.

The blocks here state their own size, so the numbers in a test are the numbers in its example.
"""

from itertools import cycle
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from liber.evals.prompt_cache import CacheUse, PromptCache, about_tokens

FIVE_MINUTES = {"type": "ephemeral"}
ONE_HOUR = {"type": "ephemeral", "ttl": "1h"}
MINUTE = 60.0

Block = dict[str, Any]


def block(name: str, tokens: int, marker: dict[str, str] | None = None, kind: str = "text") -> Block:
    made: Block = {"type": kind, "text": name, "tokens": tokens}
    return {**made, "cache_control": marker} if marker else made


def request(*messages: list[Block], system: list[Block] | None = None, **fields: Any) -> dict[str, Any]:
    """A request whose messages are the user's and the assistant's in turn."""
    turns = [{"role": role, "content": content} for role, content in zip(cycle(["user", "assistant"]), messages)]
    return {"model": "claude-opus-5-6", "system": system or [], "messages": turns, **fields}


def a_cache() -> PromptCache:
    return PromptCache(count_tokens=lambda block: int(block["tokens"]))


# --- What is saved, and what is read ------------------------------------------------------------


def test_a_first_request_writes_up_to_its_marker_and_the_rest_is_plain_input() -> None:
    tools = [block("a tool", 1000)]
    first = request([block("question", 500)], system=[block("system", 2000, FIVE_MINUTES)], tools=tools)
    # The tools come before the system prompt, so its marker covers them too: 1000 + 2000.
    assert a_cache().send(first, at=0) == CacheUse(written_5m=3000, uncached=500)


def test_the_next_request_reads_what_the_last_one_wrote_and_writes_only_what_is_new() -> None:
    cache = a_cache()
    system = [block("system", 3000, FIVE_MINUTES)]
    cache.send(request([block("question 1", 500, FIVE_MINUTES)], system=system), at=0)
    # The marker has moved to the newest message. Where markers were doesn't matter: the text is the same.
    second = request(
        [block("question 1", 500)], [block("answer 1", 200)], [block("question 2", 300, FIVE_MINUTES)], system=system
    )
    assert cache.send(second, at=10) == CacheUse(read=3500, written_5m=500)


def test_only_what_ends_at_a_marker_is_saved() -> None:
    """The docs' "common mistake": the marker is on the one block that changes every time."""
    cache = a_cache()
    cache.send(request([block("rules", 4000), block("the time is 10:00", 10, FIVE_MINUTES)]), at=0)
    # The rules are the same, but nothing was saved that ends with them.
    second = request([block("rules", 4000), block("the time is 10:01", 10, FIVE_MINUTES)])
    assert cache.send(second, at=60) == CacheUse(written_5m=4010)


def test_after_a_change_in_the_history_only_what_comes_before_it_is_read() -> None:
    """What a plan does: the system prompt is read, and the changed chat is written again."""
    cache = a_cache()
    system = [block("system", 3000, FIVE_MINUTES)]
    cache.send(request([block("long history", 9000), block("question", 100, FIVE_MINUTES)], system=system), at=0)
    changed = request([block("summary", 400), block("question", 100, FIVE_MINUTES)], system=system)
    assert cache.send(changed, at=10) == CacheUse(read=3000, written_5m=500)


def test_the_longest_saved_start_is_read() -> None:
    cache = a_cache()
    both = [block("system", 3000, FIVE_MINUTES)]
    cache.send(request([block("question", 500, FIVE_MINUTES)], system=both), at=0)
    # Both the system prompt (3000) and the whole request (3500) are saved now.
    assert cache.send(request([block("question", 500, FIVE_MINUTES)], system=both), at=1) == CacheUse(read=3500)


def test_text_given_as_a_string_is_the_same_as_a_text_block() -> None:
    cache = PromptCache()
    long = "x" * 4000
    marked = {"role": "user", "content": [{"type": "text", "text": "next", "cache_control": FIVE_MINUTES}]}
    as_block = {"model": "claude-opus-5-6", "system": [{"type": "text", "text": long}], "messages": [marked]}
    written = cache.send(as_block, at=0)
    assert cache.send({**as_block, "system": long}, at=1) == CacheUse(read=written.written_5m)


def test_the_same_text_in_another_place_is_not_the_same() -> None:
    cache = a_cache()
    cache.send(request([block("question", 100)], system=[block("rules", 3000, FIVE_MINUTES)]), at=0)
    as_a_message = request([block("rules", 3000, FIVE_MINUTES), block("question", 100)])
    assert cache.send(as_a_message, at=1) == CacheUse(written_5m=3000, uncached=100)


def test_each_model_has_its_own_cache() -> None:
    cache = a_cache()
    cache.send(request([block("question", 5000, FIVE_MINUTES)]), at=0)
    other = request([block("question", 5000, FIVE_MINUTES)], model="claude-sonnet-5-6")
    assert cache.send(other, at=1) == CacheUse(written_5m=5000)


# --- How far back a marker looks ------------------------------------------------------------------


def blocks(count: int, marked: tuple[int, ...]) -> list[Block]:
    """`count` blocks of 100 tokens; the ones in `marked` (counted from 1) have a marker."""
    return [block(f"block {n}", 100, FIVE_MINUTES if n in marked else None) for n in range(1, count + 1)]


def test_a_marker_looks_back_over_20_blocks_with_its_own() -> None:
    """Saved: the first 10 blocks. From block 29, block 10 is the 20th. From block 30, it's the 21st."""
    cache = a_cache()
    cache.send(request(blocks(10, marked=(10,))), at=0)
    assert cache.send(request(blocks(30, marked=(30,))), at=1) == CacheUse(written_5m=3000)
    cache = a_cache()
    cache.send(request(blocks(10, marked=(10,))), at=0)
    assert cache.send(request(blocks(29, marked=(29,))), at=1) == CacheUse(read=1000, written_5m=1900)


def test_a_growing_chat_as_in_the_docs() -> None:
    """The docs' example: 10 blocks, then 15, then 35. The third misses, unless block 15 is marked too."""
    for marked_in_third, expected in (
        ((35,), CacheUse(written_5m=3500)),
        ((15, 35), CacheUse(read=1500, written_5m=2000)),
    ):
        cache = a_cache()
        assert cache.send(request(blocks(10, marked=(10,))), at=0) == CacheUse(written_5m=1000)
        assert cache.send(request(blocks(15, marked=(15,))), at=1) == CacheUse(read=1000, written_5m=500)
        assert cache.send(request(blocks(35, marked=marked_in_third)), at=2) == expected


def test_a_run_of_tool_calls_counts_as_one_block_and_so_does_a_run_of_results() -> None:
    cache = a_cache()
    question = [block("question", 1000, FIVE_MINUTES)]
    cache.send(request(question), at=0)
    calls = [block(f"call {n}", 10, kind="tool_use") for n in range(30)]
    results = [block(f"result {n}", 100, kind="tool_result") for n in range(29)]
    results.append(block("result 29", 100, FIVE_MINUTES, kind="tool_result"))
    # 61 blocks, but 3 steps back: the results, the calls, the question.
    after_the_calls = request([block("question", 1000)], calls, results)
    assert cache.send(after_the_calls, at=1) == CacheUse(read=1000, written_5m=30 * 10 + 30 * 100)
    # The same blocks as text are 61 steps.
    cache = a_cache()
    cache.send(request(question), at=0)
    as_text = [
        [{**step, "type": "text"} for step in calls],
        [{**step, "type": "text"} for step in results],
    ]
    assert cache.send(request([block("question", 1000)], *as_text), at=1) == CacheUse(written_5m=4300)


def test_calls_made_one_at_a_time_count_one_by_one() -> None:
    """After nine calls and their results the question is the 19th block back, after ten the 21st."""
    for steps, expected in ((9, CacheUse(read=1000, written_5m=9 * 110)), (10, CacheUse(written_5m=1000 + 10 * 110))):
        cache = a_cache()
        cache.send(request([block("question", 1000, FIVE_MINUTES)]), at=0)
        loop: list[list[Block]] = []
        for n in range(1, steps + 1):
            loop.append([block(f"call {n}", 10, kind="tool_use")])
            loop.append([block(f"result {n}", 100, FIVE_MINUTES if n == steps else None, kind="tool_result")])
        assert cache.send(request([block("question", 1000)], *loop), at=1) == expected


# --- How long it's kept -------------------------------------------------------------------------------


def test_five_minutes_count_from_the_last_request_that_used_it() -> None:
    cache = a_cache()
    same = request([block("question", 1000, FIVE_MINUTES)])
    read, written = CacheUse(read=1000), CacheUse(written_5m=1000)
    assert cache.send(same, at=0) == written
    assert cache.send(same, at=4.9 * MINUTE) == read
    assert cache.send(same, at=9.8 * MINUTE) == read  # 4.9 minutes after the last use, 9.8 after it was written
    assert cache.send(same, at=14.9 * MINUTE) == written  # 5.1 minutes after the last use


def test_a_marker_can_ask_for_an_hour() -> None:
    cache = a_cache()
    same = request([block("question", 1000, ONE_HOUR)])
    assert cache.send(same, at=0) == CacheUse(written_1h=1000)
    assert cache.send(same, at=59 * MINUTE) == CacheUse(read=1000)
    assert cache.send(same, at=59 * MINUTE + 61 * MINUTE) == CacheUse(written_1h=1000)


def test_a_request_can_write_for_both_lifetimes() -> None:
    """The docs' A, B and C: read up to the last hit, for an hour up to the last one-hour marker, then for
    five minutes up to the last marker."""
    cache = a_cache()
    system = [block("system", 3000, ONE_HOUR)]
    first = request([block("question 1", 500, FIVE_MINUTES)], system=system)
    assert cache.send(first, at=0) == CacheUse(written_1h=3000, written_5m=500)
    # Ten minutes later only the system prompt is still there.
    second = request(
        [block("question 1", 500)], [block("answer 1", 200)], [block("question 2", 300, FIVE_MINUTES)], system=system
    )
    assert cache.send(second, at=10 * MINUTE) == CacheUse(read=3000, written_5m=1000)


def test_a_five_minute_entry_does_not_count_before_a_one_hour_marker_that_misses() -> None:
    """A chat that changes from five minutes to an hour is written again as a whole."""
    cache = a_cache()
    cache.send(request([block("question 1", 500, FIVE_MINUTES)], system=[block("system", 3000, FIVE_MINUTES)]), at=0)
    for_an_hour = request(
        [block("question 1", 500)],
        [block("answer 1", 200)],
        [block("question 2", 300, ONE_HOUR)],
        system=[block("system", 3000, ONE_HOUR)],
    )
    assert cache.send(for_an_hour, at=10) == CacheUse(written_1h=4000)
    # From now on the system prompt is kept for an hour, and so is the chat.
    other_chat = request([block("other question", 100)], system=[block("system", 3000, ONE_HOUR)])
    assert cache.send(other_chat, at=50 * MINUTE) == CacheUse(read=3000, uncached=100)
    assert cache.send(for_an_hour, at=55 * MINUTE) == CacheUse(read=4000)


def test_an_older_one_hour_entry_still_counts_then() -> None:
    cache = a_cache()
    system = [block("system", 3000, ONE_HOUR)]
    cache.send(request([block("question 1", 500, FIVE_MINUTES)], system=system), at=0)
    second = request(
        [block("question 1", 500)], [block("answer 1", 200)], [block("question 2", 300, ONE_HOUR)], system=system
    )
    # The 3500 saved up to question 1 don't count, but the 3000 of the system prompt do.
    assert cache.send(second, at=10) == CacheUse(read=3000, written_1h=1000)


def test_a_five_minute_entry_that_is_read_keeps_its_five_minutes() -> None:
    """Nothing comes after the hit here, so it counts. Asking for an hour doesn't make it last longer."""
    cache = a_cache()
    cache.send(request([block("question", 1000, FIVE_MINUTES)]), at=0)
    for_an_hour = request([block("question", 1000, ONE_HOUR)])
    assert cache.send(for_an_hour, at=2 * MINUTE) == CacheUse(read=1000)
    assert cache.send(for_an_hour, at=8 * MINUTE) == CacheUse(written_1h=1000)


def test_a_one_hour_entry_that_is_read_keeps_its_hour() -> None:
    """Not in the docs, which describe only the case above. Claude Code's compaction does this in a chat
    kept for an hour: its markers ask for five minutes."""
    cache = a_cache()
    cache.send(request([block("question", 1000, ONE_HOUR)]), at=0)
    compaction = request([block("question", 1000), block("summarize this", 50, FIVE_MINUTES)])
    assert cache.send(compaction, at=50 * MINUTE) == CacheUse(read=1000, written_5m=50)
    assert cache.send(request([block("question", 1000, ONE_HOUR)]), at=100 * MINUTE) == CacheUse(read=1000)


def test_a_request_also_renews_what_ends_at_its_other_markers() -> None:
    """So the system prompt stays saved for as long as the chat goes on, although each request reads
    a longer start. (The docs: "refreshed each time the cached content is used".)"""
    cache = a_cache()
    system = [block("system", 3000, FIVE_MINUTES)]
    question = block("question 1", 500)
    cache.send(request([{**question, "cache_control": FIVE_MINUTES}], system=system), at=0)
    second = request([question], [block("answer 1", 200)], [block("question 2", 300, FIVE_MINUTES)], system=system)
    assert cache.send(second, at=4 * MINUTE) == CacheUse(read=3500, written_5m=500)
    # Eight minutes after the system prompt was saved, but four after a request that had it.
    after_a_plan = request([block("summary", 50, FIVE_MINUTES)], system=system)
    assert cache.send(after_a_plan, at=8 * MINUTE) == CacheUse(read=3000, written_5m=50)


# --- What isn't cached ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "minimum"),
    [
        ("claude-opus-5-6", 512),
        ("claude-opus-5-5", 512),
        ("claude-haiku-5-5", 512),
        ("claude-sonnet-5-6", 512),
        ("claude-sonnet-5", 1024),
        ("claude-opus-4-7", 2048),
        ("claude-haiku-4-5-20251001", 4096),
    ],
)
def test_a_start_shorter_than_the_model_s_minimum_is_not_saved(model: str, minimum: int) -> None:
    short = request([block("question", minimum - 1, FIVE_MINUTES)], model=model)
    assert a_cache().send(short, at=0) == CacheUse(uncached=minimum - 1)
    enough = request([block("question", minimum, FIVE_MINUTES)], model=model)
    assert a_cache().send(enough, at=0) == CacheUse(written_5m=minimum)


def test_the_minimum_counts_from_the_start_of_the_request() -> None:
    """The system prompt alone is too short. Together with the question it's enough."""
    both = request([block("question", 300, FIVE_MINUTES)], system=[block("system", 300, FIVE_MINUTES)])
    cache = a_cache()
    assert cache.send(both, at=0) == CacheUse(written_5m=600)
    other = request([block("other question", 300, FIVE_MINUTES)], system=[block("system", 300, FIVE_MINUTES)])
    assert cache.send(other, at=1) == CacheUse(written_5m=600)  # nothing ends with the system prompt


def test_a_request_without_a_marker_neither_reads_nor_writes() -> None:
    cache = a_cache()
    cache.send(request([block("question", 1000, FIVE_MINUTES)]), at=0)
    assert cache.send(request([block("question", 1000)]), at=1) == CacheUse(uncached=1000)


def test_a_model_it_does_not_know_is_an_error_not_a_guess() -> None:
    with pytest.raises(ValueError, match="claude-next-9"):
        a_cache().send(request([block("question", 1000, FIVE_MINUTES)], model="claude-next-9"), at=0)


# --- Requests the API refuses, and what this doesn't cover ----------------------------------------------


@pytest.mark.parametrize(
    ("content", "says"),
    [
        ([block(f"block {n}", 1000, FIVE_MINUTES) for n in range(5)], "5 markers"),
        ([block("first", 1000, FIVE_MINUTES), block("second", 1000, ONE_HOUR)], "one-hour marker after"),
        ([block("reasoning", 1000, FIVE_MINUTES, kind="thinking")], "can't be marked"),
        ([block("", 0, FIVE_MINUTES)], "can't be marked"),
    ],
)
def test_a_request_the_api_refuses_is_an_error(content: list[Block], says: str) -> None:
    with pytest.raises(ValueError, match=says):
        a_cache().send(request(content), at=0)


def test_four_markers_are_fine() -> None:
    four = request([block(f"block {n}", 1000, FIVE_MINUTES) for n in range(4)])
    assert a_cache().send(four, at=0) == CacheUse(written_5m=4000)


def test_automatic_caching_is_an_error_not_a_wrong_number() -> None:
    with pytest.raises(ValueError, match="automatic"):
        a_cache().send(request([block("question", 1000)], cache_control=FIVE_MINUTES), at=0)


# --- Sizes ---------------------------------------------------------------------------------------------------


def test_without_a_counter_four_characters_are_a_token() -> None:
    # {"type":"text","text":"abc"} has 28 characters.
    assert about_tokens({"type": "text", "text": "abc"}) == 7
    assert about_tokens({"type": "text", "text": "abcd"}) == 8  # 29 characters: rounded up
    # A marker isn't text the model sees.
    assert about_tokens({"type": "text", "text": "abc", "cache_control": ONE_HOUR}) == 7


def test_the_total_is_everything_the_request_holds() -> None:
    assert CacheUse(read=1, written_5m=20, written_1h=300, uncached=4000).total == 4321


@given(
    sizes=st.lists(st.integers(min_value=0, max_value=3000), min_size=1, max_size=60),
    data=st.data(),
)
def test_no_token_is_lost_and_a_repeat_reads_everything_up_to_the_last_marker(
    sizes: list[int], data: st.DataObject
) -> None:
    marked = data.draw(st.sets(st.integers(min_value=0, max_value=len(sizes) - 1), max_size=4))
    content = [block(f"block {n}", size, FIVE_MINUTES if n in marked else None) for n, size in enumerate(sizes)]
    cache = a_cache()
    first, again = cache.send(request(content), at=0), cache.send(request(content), at=1)
    assert first.total == again.total == sum(sizes)
    assert first.read == 0
    assert (again.read, again.uncached) == (first.written_5m, first.uncached)


# --- Sizes that the API has counted --------------------------------------------------------------------------
# It counts whole requests, not single blocks. So the paid check (cost_check.py) knows only how long a request
# is up to each marker, and in all.


def test_sizes_counted_up_to_the_markers_are_enough() -> None:
    cache = PromptCache(count_tokens=lambda block: 0)  # the blocks' own sizes play no part here
    system = [block("system", 0, ONE_HOUR)]
    first = request([block("question 1", 0, FIVE_MINUTES)], system=system)
    assert cache.send(first, at=0, counted=[3000, 3500, 3500]) == CacheUse(written_1h=3000, written_5m=500)
    # This one has no marker where the last one ended. What was saved there is as long as it was then.
    second = request(
        [block("question 1", 0)],
        [block("answer 1", 0)],
        [block("question 2", 0, FIVE_MINUTES), block("not marked", 0)],
        system=system,
    )
    assert cache.send(second, at=1, counted=[3000, 4000, 4010]) == CacheUse(read=3500, written_5m=500, uncached=10)


def test_a_count_for_each_marker_and_one_for_all_of_it_or_none() -> None:
    marked = request([block("question", 1000, FIVE_MINUTES)])
    with pytest.raises(ValueError):
        a_cache().send(marked, at=0, counted=[1000])


@given(sizes=st.lists(st.integers(min_value=0, max_value=3000), min_size=3, max_size=30), data=st.data())
def test_counted_sizes_give_the_same_as_the_sizes_of_the_blocks(sizes: list[int], data: st.DataObject) -> None:
    by_block, by_count = a_cache(), PromptCache(count_tokens=lambda block: 0)
    at = 0.0
    for _ in range(data.draw(st.integers(min_value=2, max_value=6))):
        # Each request holds the first `length` blocks, so they often start alike.
        length = data.draw(st.integers(min_value=1, max_value=len(sizes)))
        marked = sorted(data.draw(st.sets(st.integers(min_value=0, max_value=length - 1), max_size=4)))
        for_an_hour = marked[: data.draw(st.integers(min_value=0, max_value=len(marked)))]
        lifetimes = {n: ONE_HOUR if n in for_an_hour else FIVE_MINUTES for n in marked}
        content = [block(f"block {n}", size, lifetimes.get(n)) for n, size in enumerate(sizes[:length])]
        counted = [sum(sizes[: n + 1]) for n in marked] + [sum(sizes[:length])]
        at += data.draw(st.sampled_from([1.0, 4 * MINUTE, 6 * MINUTE, 61 * MINUTE]))
        assert by_count.send(request(content), at, counted) == by_block.send(request(content), at)
