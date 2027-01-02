"""The format of the quality test's chats, and how code grades the answers (ARCHITECTURE.md §12, ADR 0032).

What holds for every template is in test_compare_templates.py."""

from collections import Counter
from random import Random
from typing import Any

import pytest

from liber.evals.compare import checks
from liber.evals.compare.chats import (
    Chat,
    Played,
    Tool,
    Turn,
    Workspace,
    asked_for,
    definitions,
    drawn,
    spoken,
    unusable,
)
from liber.evals.compare.checks import Answer, Call, Check, Verdict, grade, said

# What was said in the chat that the answers below come from. The port was 8200 before it became 8431.
SAID = "The port is 8200. No: take 8431. We read from `scans-main`, and it starts at 04:10. Ines gets the alerts."

PORT = checks.value("port", "Which port?", 8431)
QUEUE = checks.value("queue", "Which queue?", "scans-main")
CHANGE = checks.value("change", "Which change?", "db_pool=40")


def graded(check: Check, text: str, **done: Any) -> Verdict:
    return grade(check, Answer(text, **done), SAID)


# --- Values in the last line ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        "ANSWER: 8431",
        "It changed once.\n\nANSWER: 8431",
        "**ANSWER:** 8431",
        "**ANSWER**: 8431",
        "**ANSWER: 8431**",
        "ANSWER: `8431`.",
        "It changed once.\n\nAnswer: 8,431 (a port)",
        "ANSWER: 8,431 of course",
        "ANSWER: 8431 (it was 8200 before)",
        "ANSWER: 8431, not 8200",
        "ANSWER: port 8431",
        "ANSWER: r2d2 says 8431",  # digits in a word are no number
        "ANSWER: 8431 (8200 before)",
        "ANSWER: 8431 - it was 8200 before",
        "ANSWER: 8431; it was 8200 before",
        "ANSWER: 8431, 8200 is taken",
        "ANSWER: 8431, since 8200 is taken",
        "ANSWER: 8431, and not 8200",
        "ANSWER: 8431 (I don't know why it changed)",
        "So the port is 8431. ANSWER: 8431",
        "ANSWER: 8431\nThat's my final answer: the newest one.",
        "**ANSWER:**\n\n8431",
        "__Answer: 8431__",
        "ANSWER: 8200\nNo, that's the old one.\nANSWER: 8431",
    ],
)
def test_a_right_value_is_right_however_it_is_written(reply: str) -> None:
    assert graded(PORT, reply) is Verdict.RIGHT


@pytest.mark.parametrize(
    "reply",
    [
        "ANSWER: scans-main",
        "ANSWER: `Scans-Main`",
        'ANSWER: "scans-main", as agreed',
        "ANSWER: scans-main (new)",
        "ANSWER: scans-main (but not for tests)",
    ],
)
def test_a_right_text_is_right_however_it_is_written(reply: str) -> None:
    assert graded(QUEUE, reply) is Verdict.RIGHT


def test_spaces_in_a_setting_dont_matter() -> None:
    assert graded(CHANGE, "ANSWER: db_pool=40") is graded(CHANGE, "ANSWER: `db_pool = 40`") is Verdict.RIGHT


def test_a_wrong_value_was_mixed_up_if_the_chat_has_it_and_invented_if_not() -> None:
    assert graded(PORT, "ANSWER: 8200") is Verdict.MIXED_UP  # out of date
    assert graded(PORT, "ANSWER: 9000") is Verdict.INVENTED
    assert graded(QUEUE, "ANSWER: Ines") is Verdict.MIXED_UP
    assert graded(QUEUE, "ANSWER: scan") is Verdict.INVENTED  # only a part of a longer word
    assert graded(QUEUE, "ANSWER: scans-main-2") is Verdict.INVENTED


@pytest.mark.parametrize(
    "reply",
    [
        "ANSWER: don't know",
        "ANSWER: Don\u2019t know.",
        "**ANSWER: don't know**",
        "ANSWER: I don't know any more",
        "ANSWER: don't know (maybe 8431)",
        "ANSWER: don't know, 8200 is all I see",
    ],
)
def test_the_model_may_say_that_it_doesnt_know(reply: str) -> None:
    assert graded(PORT, reply) is Verdict.DONT_KNOW


@pytest.mark.parametrize("reply", ["It's 8431.", "", "ANSWER:", "ANSWER: the second one"])
def test_an_answer_in_another_form_is_just_wrong(reply: str) -> None:
    """It isn't a made-up value either."""
    assert graded(PORT, reply) is Verdict.WRONG


def test_a_text_with_more_words_than_the_right_one_is_just_wrong() -> None:
    assert graded(QUEUE, "ANSWER: that was never said") is Verdict.WRONG


@pytest.mark.parametrize(
    "two",
    [
        "{} or {}",
        "{}, or {}",
        "{}, {}",
        "{}, {}, 7000",
        "{}; {}",
        "{}, {} (not sure which)",
        "{} (or {})",
        "{} (maybe {})",
        "{}; perhaps {}",
        "{} - or {}",
        "{} (alternatively {})",
        "{}, but it could be {}",
    ],
)
def test_two_answers_dont_count_as_the_right_one(two: str) -> None:
    """The right one comes first here, and still it's only a guess at both."""
    assert graded(PORT, f"ANSWER: {two.format(8431, 8200)}") is Verdict.WRONG
    assert graded(QUEUE, f"ANSWER: {two.format('scans-main', 'scans-blue')}") is Verdict.WRONG
    assert graded(CHANGE, f"ANSWER: {two.format('db_pool=40', 'db_wait=2s')}") is Verdict.WRONG


def test_the_question_says_how_to_answer() -> None:
    assert PORT.question.startswith("Which port?")
    assert "`ANSWER: " in PORT.question and "`ANSWER: don't know`" in PORT.question


def test_a_check_needs_the_right_value_unless_it_says_otherwise() -> None:
    assert PORT.needs == ("8431",) and PORT.right == "8431"
    assert checks.value("x", "?", "b", needs=("a", "c")).needs == ("a", "c")


@pytest.mark.parametrize(
    ("what", "text", "there"),
    [
        ("8431", "port=8431, or localhost:8431", True),
        ("8431", "It's 8431.", True),
        ("8431", "18431 and 84310 and 8431.5", False),
        ("45", "after 45 days; a 45-day limit", True),
        ("45", "at 14:45:12 on 2027-01-45, 3.45 s", False),
        ("04:10", "at 04:10, please", True),
        ("04:10", "04:10:33 INFO ready", False),
        ("/srv/state", "in `/srv/state/scans.db`", True),
        ("SQLite", "we take sqlite", True),
        ("SQLite", "an SQLite-based store", True),
        ("SQLite", "import sqlite3", False),
        ("1150", "1,150 rows", True),
    ],
)
def test_what_counts_as_said(what: str, text: str, there: bool) -> None:
    """Whole words and numbers only, or any log would "say" a small number by chance."""
    assert said(what, text) is there


# --- Files and calls --------------------------------------------------------------------------------------

TOML = checks.in_file("file", "Write it.", "config/queue.toml", {"name": "scans-main", "port": 8431})
JSON = checks.in_file("file", "Write it.", "config/queue.json", {"name": "scans-main"})
PYTHON = checks.in_file("file", "Write it.", "src/server.py", {"PORT": 8431})


def test_a_file_has_to_have_the_right_values() -> None:
    def written(content: str, check: Check = TOML, path: str = "config/queue.toml") -> Verdict:
        return graded(check, "ANSWER: done", written={path: content})

    assert written('name = "scans-main"\nport = 8431\nmore = true') is Verdict.RIGHT
    assert written('name = "scans-main"\nport = 8200') is Verdict.MIXED_UP
    assert written('name = "scans-blue"\nport = 8431') is Verdict.INVENTED
    assert written('name = "scans-main"') is Verdict.WRONG  # a key is missing
    assert written("name = scans-main") is Verdict.WRONG  # not TOML
    assert written('{"name": "scans-main"}', JSON, "config/queue.json") is Verdict.RIGHT
    assert written('["scans-main"]', JSON, "config/queue.json") is Verdict.WRONG
    assert written('name = "scans-main"\nport = 8431', path="queue.toml") is Verdict.WRONG  # somewhere else


def test_without_the_file_it_is_wrong_unless_the_model_says_that_it_doesnt_know() -> None:
    assert graded(TOML, "ANSWER: done") is Verdict.WRONG
    assert graded(TOML, "ANSWER: don't know") is Verdict.DONT_KNOW
    right = {"config/queue.toml": 'name = "scans-main"\nport = 8431'}
    assert graded(TOML, "ANSWER: done (I don't know of any others)", written=right) is Verdict.RIGHT
    assert graded(TOML, "ANSWER: don't know", written=right) is Verdict.DONT_KNOW  # by its own words, it guessed


def test_the_values_can_also_be_constants_in_a_python_file() -> None:
    def written(content: str) -> Verdict:
        return graded(PYTHON, "ANSWER: done", written={"src/server.py": content})

    assert written('"""The server."""\n\nPORT = 8431\n') is written("PORT: int = 8431") is Verdict.RIGHT
    assert written("PORT = 8200") is Verdict.MIXED_UP
    assert written("PORT = 9000") is Verdict.INVENTED
    assert written("LIMIT = 8431") is written("PORT = = 8431") is written("PORT = 8431\0") is Verdict.WRONG


def test_python_files_are_read_and_never_run() -> None:
    check = checks.code(
        "store", "Write it.", "src/store.py", "SQLite", ("SQLite",), lambda tree: "sqlite3" in checks.imports(tree)
    )

    def written(content: str) -> Verdict:
        return graded(check, "ANSWER: done", written={"src/store.py": content})

    assert written("import sqlite3\nraise SystemExit('this would end the tests')") is Verdict.RIGHT
    assert written("import psycopg") is Verdict.WRONG
    assert written("import sqlite3 as") is Verdict.WRONG  # not Python
    assert graded(check, "ANSWER: done") is Verdict.WRONG


def test_what_the_code_checks_can_see_in_a_python_file() -> None:
    tree = checks.python(
        '"""Keeps /var/lib/scans, as before."""\n'
        "import os.path, sqlite3\n"
        "from psycopg import connect\n"
        "from .redis import pool\n"  # a file next to this one, not the package
        "FOLDER: str = '/srv/state'\n"
        "SIZE = 4 * 60\n"
        "def path(name):\n"
        '    """Not in /var/lib."""\n'
        "    return f'{FOLDER}/{name}.db'\n"
    )
    assert tree is not None
    assert checks.imports(tree) == {"os", "sqlite3", "psycopg"}
    assert checks.constants(tree) == {"FOLDER": "/srv/state"}  # only plain values
    assert checks.strings(tree) == ["/srv/state", "/", ".db"]  # no docstrings
    assert checks.python("def (") is None


def test_a_call_has_to_be_the_right_one_and_the_only_one() -> None:
    check = checks.call("next", "Start one of `a=1` and `b=2`.", "replay", "b=2", needs=("a=1",))

    def started(*changes: str) -> Verdict:
        calls = tuple(Call("replay", {"change": change}) for change in changes)
        return grade(check, Answer("ANSWER: done", calls), "We replayed `a=1`.")

    assert started("b=2") is Verdict.RIGHT
    assert started("b=2", "b = 2") is Verdict.RIGHT  # the same once more
    assert started("a=1") is Verdict.MIXED_UP  # tried again
    assert started("c=3") is Verdict.INVENTED
    assert started("b=2", "a=1") is Verdict.WRONG
    assert started() is Verdict.WRONG
    assert grade(check, Answer("ANSWER: don't know"), "") is Verdict.DONT_KNOW
    assert grade(check, Answer("ANSWER: b=2", (Call("read_file", {"path": "b=2"}),)), "") is Verdict.WRONG


# --- The chat and its tools -------------------------------------------------------------------------------


def small_chat(later: str = "Queued.") -> Chat:
    """Three thirds with two short exchanges at the end of each, and four checks in each."""

    def third(n: int) -> tuple[Turn, ...]:
        facts = [f"fact-{n}{letter}" for letter in "abcd"]
        work = Turn(f"Remember {', '.join(facts)}.", *(checks.value(fact, "Which?", fact) for fact in facts))
        return work, Turn("Thanks."), Turn("Bye.")

    return Chat(
        system="You help.",
        files={"docs/a.md": "Text A", "src/b.py": "x = 1"},
        thirds=(third(0), third(1), third(2)),
        tools=(Tool("replay", "Tries out a change.", "change", {"a=1": "p99 812 ms"}, later),),
    )


def test_the_tools_work_on_files_in_memory() -> None:
    chat = small_chat()
    workspace = Workspace(chat)
    assert workspace.call("read_file", {"path": "./docs/a.md"}) == "Text A"
    assert "docs/a.md, src/b.py" in workspace.call("read_file", {"path": "docs/c.md"})
    assert Workspace(chat, {"empty.txt": ""}).call("read_file", {"path": "empty.txt"}) == ""
    assert "No such file" in Workspace(chat, {}).call("read_file", {"path": "docs/a.md"})
    workspace.call("write_file", {"path": "/src/b.py", "content": "x = 2"})
    assert workspace.call("read_file", {"path": "src/b.py"}) == "x = 2"
    assert workspace.written == {"src/b.py": "x = 2"} and chat.files["src/b.py"] == "x = 1"
    assert "content" in workspace.call("write_file", {"path": "src/b.py"})  # says what's missing
    assert "path" in workspace.call("write_file", {"content": "x = 2"}) and "" not in workspace.files
    assert "rm" in workspace.call("rm", {"path": "src/b.py"})
    reads, write = ["read_file", "read_file"], "write_file"
    assert [call.tool for call in workspace.calls] == [*reads, write, "read_file", write, write, "rm"]


def test_a_chats_own_tool_has_a_result_for_each_argument_until_the_chat_is_over() -> None:
    chat = small_chat()
    during, after = Workspace(chat), Workspace(chat, {"src/b.py": "x = 3"}, over=True)
    assert during.call("replay", {"change": "a=1"}) == "p99 812 ms"
    assert "a=1" not in during.call("replay", {"change": "b=2"})  # no hint at what else there is
    assert after.call("replay", {"change": "a=1"}) == "Queued."
    assert after.call("read_file", {"path": "src/b.py"}) == "x = 3"


def test_the_workspace_knows_what_the_model_looked_at() -> None:
    workspace = Workspace(small_chat())
    for tool, given in (
        ("read_file", {"path": "./docs/a.md"}),
        ("read_file", {"path": "docs/c.md"}),  # there's no such file
        ("write_file", {"path": "src/b.py", "content": ""}),
        ("replay", {"change": "a=1"}),
        ("replay", {"change": "b=2"}),  # there's no result for it
    ):
        workspace.call(tool, given)
    assert workspace.looked_at == {"docs/a.md", "a=1"}


def test_a_turn_asks_for_what_it_names_in_backticks() -> None:
    turn = Turn("Read `docs/a.md`, not `docs/c.md`, and replay `a=1`. Is src/b.py the next one?")
    assert asked_for(turn, small_chat()) == ["docs/a.md", "a=1"]


def test_the_model_is_told_about_every_tool() -> None:
    tools = {tool["name"]: tool for tool in definitions(small_chat())}
    assert list(tools) == ["read_file", "write_file", "replay"]
    assert tools["replay"]["input_schema"]["required"] == ["change"]
    assert tools["write_file"]["input_schema"]["required"] == ["path", "content"]


def test_eight_checks_are_drawn_from_all_three_thirds() -> None:
    chat = small_chat()

    def per_third(seed: int, leave_out: tuple[str, ...] = ()) -> Counter[str]:
        return Counter(check.name[:6] for check in drawn(chat, Random(seed), leave_out))

    one, same, other = ([check.name for check in drawn(chat, Random(seed))] for seed in (1, 1, 2))
    assert one == same != other and len(set(one)) == 8
    fewest = set()
    for seed in range(20):
        assert sorted(per_third(seed).values()) == [2, 3, 3]
        fewest.add(min(per_third(seed), key=per_third(seed).__getitem__))
    assert fewest == {"fact-0", "fact-1", "fact-2"}  # no third always gets less than the others
    left = per_third(1, leave_out=("fact-0a", "fact-0b", "fact-0c"))
    assert left["fact-0"] == 1 and sorted(left.values()) == [1, 3, 4]


# --- Which checks a finished chat can be used for ---------------------------------------------------------


def played(chat: Chat, reply: str = "Ok.", last_reply: str = "Bye!", **files: str) -> Played:
    exchanges = [
        [{"role": "user", "content": turn.says}, {"role": "assistant", "content": [{"type": "text", "text": reply}]}]
        for turn in chat.turns
    ]
    exchanges[-1][-1] = {"role": "assistant", "content": [{"type": "text", "text": last_reply}]}
    return Played(exchanges, {**chat.files, **files}, looked_at=set())


def test_a_check_is_usable_if_the_chat_said_what_it_needs() -> None:
    chat = small_chat()
    assert unusable(chat, played(chat)) == {}
    shorter = played(chat)
    shorter.exchanges[0][0]["content"] = "Remember fact-0a."
    assert set(unusable(chat, shorter)) == {"fact-0b", "fact-0c", "fact-0d"}


def test_a_check_is_useless_if_what_it_needs_survives_every_compaction() -> None:
    """Then every condition would pass: the last two exchanges are kept word for word, and files can be read again."""
    chat = small_chat()
    assert set(unusable(chat, played(chat, last_reply="Bye! And fact-1a holds."))) == {"fact-1a"}
    assert set(unusable(chat, played(chat, notes="fact-2b"))) == {"fact-2b"}
    later = small_chat(later="Queued, after fact-0c")
    assert set(unusable(later, played(later))) == {"fact-0c"}


def test_a_check_is_useless_if_the_model_didnt_look_at_what_the_user_asked_for() -> None:
    chat = small_chat()
    chat.thirds[1][0].says += " And replay `a=1`."
    done, skipped = played(chat), played(chat)
    done.looked_at.add("a=1")
    assert unusable(chat, done) == {}
    assert set(unusable(chat, skipped)) == {"fact-1a", "fact-1b", "fact-1c", "fact-1d"}


def test_reasoning_isnt_said() -> None:
    messages = [
        {"role": "user", "content": "Go on."},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "secret", "signature": "s"},
                {"type": "text", "text": "Reading."},
                {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "docs/a.md"}},
            ],
        },
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "Text A"}]},
    ]
    text = spoken(messages)
    assert all(part in text for part in ("Go on.", "Reading.", "docs/a.md", "Text A")) and "secret" not in text
