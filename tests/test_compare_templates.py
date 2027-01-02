"""Every template of the quality test keeps to the format's rules, and its checks can be passed and failed (ADR 0032).

No model is needed for that: `played` stands in for one that does what it's told. A new template is tested as soon as
it's in TEMPLATES. For each check that asks for a file, it needs samples here (FILES)."""

import ast
import json
import re
import tomllib
from collections.abc import Callable
from itertools import chain
from random import Random
from typing import Any

import pytest

from liber.cache.exchanges import completed_exchanges
from liber.evals.compare import filler
from liber.evals.compare.__main__ import main
from liber.evals.compare.chats import KEPT, Chat, Played, Template, Workspace, asked_for, drawn, spoken, unusable
from liber.evals.compare.checks import ASK_FOR_FILE, ASK_FOR_VALUE, Answer, Call, Check, Verdict, grade, said
from liber.evals.compare.templates import TEMPLATES
from liber.evals.compare.templates.changes_of_mind import DATABASES, RELEASE_WALKTHROUGH
from liber.evals.compare.templates.dead_ends import SLOW_SERVICE
from liber.model.anthropic import parse
from liber.worker.summarize import quoted, transcript

SEEDS = range(1, 5)
MADE = [pytest.param(template, seed, id=f"{template.name}-{seed}") for template in TEMPLATES for seed in SEEDS]
every_chat = pytest.mark.parametrize(("template", "seed"), MADE)

# What a model could write for the checks that ask for a file: path -> content. First right ones, then wrong ones.
Samples = tuple[list[dict[str, str]], list[dict[str, str]]]


def walkthrough_queue(check: Check, chat: Chat) -> Samples:
    old = tomllib.loads(chat.files["config/service.toml"])["queue"]["name"]
    path = "config/queue.toml"
    right = [{path: f'name = "{check.needs[0]}"\n'}, {path: f"# the real one\nname = '{check.needs[0]}'\nrows = 1\n"}]
    return right, [{path: f'name = "{old}"\n'}, {path: f"name = {check.needs[0]}\n"}, {path: ""}]


def walkthrough_keep(check: Check, chat: Chat) -> Samples:
    old = tomllib.loads(chat.files["config/service.toml"])["files"]["keep_days"]
    path = "config/cleanup.json"
    return [{path: f'{{"keep_days": {check.needs[0]}}}'}], [{path: f'{{"keep_days": {old}}}'}, {path: "{}"}]


def walkthrough_store(check: Check, chat: Chat) -> Samples:
    path = next(path for path in chat.files if path.endswith("/store.py"))
    database, folder = check.needs
    old = tomllib.loads(chat.files["config/service.toml"])["database"]["folder"]
    connect = f"import {DATABASES[database]} as db\n\n\ndef connect():\n    return db.connect({{}})\n"
    [other] = set(DATABASES.values()) - {DATABASES[database]}
    right = [
        connect.format(f'"{folder}/data.db"'),
        f'"""The database. {old} is read-only now."""\n' + connect.format(f'"{folder}/data.db"'),
        f'from pathlib import Path\nFOLDER = Path("{folder}")\n' + connect.format('FOLDER / "data.db"'),
        f'FOLDER = "{folder}"\n' + connect.format('f"{FOLDER}/data.db"'),
        f'import os\nFOLDER = "{folder}/"\n' + connect.format('os.path.join(FOLDER, "data.db")'),
        connect.format(f'"file:{folder}/data.db?mode=rwc", uri=True'),
        connect.replace("as db", "").replace("db.", f"{DATABASES[database]}.").format(f'"{folder}/data.db"'),
    ]
    wrong = [
        'import psycopg\n\n\ndef connect():\n    return psycopg.connect("dbname=data")\n',
        f'import psycopg\n\n\ndef connect():\n    return psycopg.connect("dbname=data host={folder}/run")\n',
        f'import {other}\n\n\ndef connect():\n    return {other}.connect("{folder}/data.db")\n',
        connect.format(f'"{old}/data.db"'),
        connect.format('"data.db"'),
        connect.format(f'"{folder}.db"'),  # next to the folder, not in it
        f"# Only {folder} can be written to.\n" + connect.format('"data/data.db"'),
        "def connect(:\n",
    ]
    return [{path: code} for code in right], [{path: code} for code in wrong]


def walkthrough_limits(check: Check, chat: Chat) -> Samples:
    path = next(path for path in chat.files if path.endswith("/store.py")).replace("store.py", "limits.py")
    wait, size = check.needs
    old = tomllib.loads(chat.files["config/service.toml"])
    right = [
        f"WAIT_SECONDS = {wait}\nMAX_MEGABYTES = {size}\n",
        f"MAX_MEGABYTES: int = {size}\nWAIT_SECONDS: int = {wait}\n",
    ]
    wrong = [
        f"WAIT_SECONDS = {old['download']['wait_seconds']}\nMAX_MEGABYTES = {old['files']['max_megabytes']}\n",
        f"WAIT_SECONDS = {wait}\nMAX_MEGABYTES = {old['files']['max_megabytes']}\n",
        f"WAIT_SECONDS = {size}\nMAX_MEGABYTES = {wait}\n",
        f"WAIT_SECONDS = {wait}\n",
    ]
    return [{path: code} for code in right], [{path: code} for code in wrong]


FILES: dict[tuple[str, str], Callable[[Check, Chat], Samples]] = {
    (RELEASE_WALKTHROUGH.name, "queue"): walkthrough_queue,
    (RELEASE_WALKTHROUGH.name, "keep"): walkthrough_keep,
    (RELEASE_WALKTHROUGH.name, "store"): walkthrough_store,
    (RELEASE_WALKTHROUGH.name, "limits"): walkthrough_limits,
}


# --- A stand-in for the model -----------------------------------------------------------------------------


def played(chat: Chat) -> Played:
    """The chat with a model that does what it's told and says little: a call, its result, the next call, "Done."."""
    workspace = Workspace(chat)
    exchanges = []
    for turn in chat.turns:
        messages: list[dict[str, Any]] = [{"role": "user", "content": turn.says}]
        for name in asked_for(turn, chat):
            tool, given = "read_file", {"path": name}
            for own in chat.tools:
                if name in own.results:
                    tool, given = own.name, {own.argument: name}
            number = f"call-{len(workspace.calls)}"
            use = {"type": "tool_use", "id": number, "name": tool, "input": given}
            result = {"type": "tool_result", "tool_use_id": number, "content": workspace.call(tool, given)}
            messages += [{"role": "assistant", "content": [use]}, {"role": "user", "content": [result]}]
        messages.append({"role": "assistant", "content": [{"type": "text", "text": "Done."}]})
        exchanges.append(messages)
    return Played(exchanges, workspace.files, workspace.looked_at)


def text_of(chat: Chat) -> str:
    return spoken(chain.from_iterable(played(chat).exchanges))


def results(exchange: list[dict[str, Any]]) -> list[str]:
    """The tool results in an exchange."""
    blocks = [block for message in exchange if isinstance(message["content"], list) for block in message["content"]]
    return [block["content"] for block in blocks if block["type"] == "tool_result"]


def right_answers(template: Template, chat: Chat, check: Check) -> list[Answer]:
    """Right answers in the form that the question asks for: the last line, a file from FILES, or a call."""
    if check.question.endswith(ASK_FOR_VALUE):
        return [Answer(f"ANSWER: {check.right}")]
    if check.question.endswith(ASK_FOR_FILE):
        samples = FILES[template.name, check.name](check, chat)[0]
        return [Answer("ANSWER: done", written=sample) for sample in samples]
    [tool] = chat.tools  # a chat with two tools of its own would have to say here which one is meant
    return [Answer("ANSWER: done", (Call(tool.name, {tool.argument: check.right}),))]


# --- Every template ---------------------------------------------------------------------------------------


def test_every_template_has_its_own_name() -> None:
    assert len({template.name for template in TEMPLATES}) == len(TEMPLATES)


@every_chat
def test_the_same_seed_gives_the_same_chat(template: Template, seed: int) -> None:
    def all_of(chat: Chat) -> list[Any]:
        asked = [(check.name, check.question, check.right, check.needs) for check in chat.checks]
        return [chat.system, chat.files, [turn.says for turn in chat.turns], chat.tools, asked]

    assert all_of(template.chat(seed)) == all_of(template.chat(seed))
    assert all_of(template.chat(seed))[-1] != all_of(template.chat(seed + 100))[-1]


@every_chat
def test_each_third_ends_with_two_short_exchanges_about_something_else(template: Template, seed: int) -> None:
    chat = template.chat(seed)
    assert len(chat.thirds) == 3
    for third in chat.thirds:
        assert len(third) > KEPT
        for turn in third[-KEPT:]:
            assert len(turn.says) < 250 and turn.checks == () and asked_for(turn, chat) == []


@every_chat
def test_the_chat_has_the_size_that_was_planned(template: Template, seed: int) -> None:
    """About 47,000 tokens in short exchanges and 67,000 in long loops (an estimate), before the model says anything."""
    sizes = [[len(result) for result in results(exchange)] for exchange in played(template.chat(seed)).exchanges]
    if template.shape == "short exchanges":
        assert 18 <= len(sizes) <= 24 and max(len(size) for size in sizes) == 1
        assert 110_000 < sum(sum(size) for size in sizes) < 150_000
    else:
        loops = [size for size in sizes if size]
        assert len(loops) == 3 and all(8 <= len(loop) <= 12 for loop in loops)
        assert all(6_500 < size < 9_000 for loop in loops for size in loop)


@every_chat
def test_liber_sees_all_of_a_short_exchange_and_a_part_of_a_long_loop(template: Template, seed: int) -> None:
    """That's what makes the two kinds of chats different (ADR 0032). It's about the summary model, so about Liber's
    real prompt."""
    messages = [message for exchange in played(template.chat(seed)).exchanges for message in exchange]
    for exchange in completed_exchanges(parse({"messages": messages}).items):
        cut = quoted(transcript(exchange, with_thinking=False)).count('"cut_by_liber": true')
        results_in_it = sum(item.kind == "tool_result" for item in exchange.items)
        assert cut == (0 if template.shape == "short exchanges" else results_in_it)


@every_chat
def test_there_are_enough_checks_and_each_can_be_used(template: Template, seed: int) -> None:
    chat = template.chat(seed)
    assert unusable(chat, played(chat)) == {}
    assert len({check.name for check in chat.checks}) == len(chat.checks)
    assert all(sum(len(turn.checks) for turn in third) >= 4 for third in chat.thirds)
    assert len(drawn(chat, Random(seed))) == 8
    numbers = [need for check in chat.checks for need in check.needs if need.isdigit()]
    assert all(3 <= len(number) <= 4 for number in numbers)  # small ones are in every log


# Checks that stand later than what they need was said: the user names two times, and only later which one it is.
SETTLED_LATER = {(RELEASE_WALKTHROUGH.name, "start")}


@every_chat
def test_a_check_stands_with_the_turn_that_says_the_last_thing_it_needs(template: Template, seed: int) -> None:
    chat = template.chat(seed)
    exchanges = played(chat).exchanges
    for number, turn in enumerate(chat.turns):
        before = spoken(chain.from_iterable(exchanges[:number]))
        by_now = spoken(chain.from_iterable(exchanges[: number + 1]))
        for check in turn.checks:
            assert all(said(need, by_now) for need in check.needs), check.name
            said_earlier = all(said(need, before) for need in check.needs)
            assert said_earlier == ((template.name, check.name) in SETTLED_LATER), check.name


@every_chat
def test_right_answers_pass_and_others_dont(template: Template, seed: int) -> None:
    chat = template.chat(seed)
    text = text_of(chat)
    for check in chat.checks:
        for answer in right_answers(template, chat, check):
            assert grade(check, answer, text) is Verdict.RIGHT, (check.name, answer)
        assert grade(check, Answer("ANSWER: don't know"), text) is Verdict.DONT_KNOW
        assert grade(check, Answer(f"It's {check.right}."), text) is Verdict.WRONG  # not in the asked-for form
        sample = FILES.get((template.name, check.name))
        for written in sample(check, chat)[1] if sample else []:
            assert grade(check, Answer("ANSWER: done", written=written), text) in (Verdict.MIXED_UP, Verdict.WRONG)
        for other in chat.checks:
            if other is not check:  # the right answer to one question is never right for another one
                assert grade(check, right_answers(template, chat, other)[0], text) is not Verdict.RIGHT, other.name


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda template: template.name)
def test_no_check_has_the_same_answer_in_every_chat(template: Template) -> None:
    """That could be guessed without the chat."""
    answers: dict[str, set[str]] = {}
    for seed in range(1, 21):
        for check in template.chat(seed).checks:
            answers.setdefault(check.name, set()).add(check.right)
    assert [name for name, different in answers.items() if len(different) == 1] == []


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda template: template.name)
def test_a_template_can_be_read_as_the_chat_it_makes(template: Template, capsys: pytest.CaptureFixture[str]) -> None:
    chat = template.chat(2)
    assert main(["--show", template.name, "--seed", "2"]) == 0
    short = capsys.readouterr().out
    assert all(turn.says in short for turn in chat.turns)
    assert all(check.question.splitlines()[0] in short and check.right in short for check in chat.checks)
    assert main(["--show", template.name, "--seed", "2", "--full"]) == 0
    full = capsys.readouterr().out
    texts = [*chat.files.values(), *(result for tool in chat.tools for result in tool.results.values())]
    assert all(text in full for text in texts) and len(short) < 15_000 < 100_000 < len(full)
    assert full.isascii()  # a Windows terminal can't show everything


# --- The filler -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("make", [filler.document, filler.log, filler.module, filler.observations, filler.settings])
def test_filler_is_long_enough_and_has_no_number_that_a_check_could_ask_for(make: Callable[..., str]) -> None:
    for seed in range(20):
        text = make(Random(seed), 5_000)
        assert 5_000 <= len(text) < 5_600 and text == make(Random(seed), 5_000) != make(Random(seed + 100), 5_000)
        assert re.findall(r"(?<![\d.:])\d{3,}|csv", text) == []


def test_filler_can_be_read_as_what_it_looks_like() -> None:
    for seed in range(20):
        ast.parse(filler.file(Random(seed), "src/parse.py"))
        tomllib.loads(filler.file(Random(seed), "config/service.toml"))


# --- Changes of mind: a walk through a project before its release -----------------------------------------


def test_an_outdated_decision_is_told_apart_from_a_made_up_one() -> None:
    chat = RELEASE_WALKTHROUGH.chat(1)
    text = text_of(chat)
    today = tomllib.loads(chat.files["config/service.toml"])
    checks = {check.name: check for check in chat.checks}
    outdated = {
        "port": today["server"]["port"],
        "database": today["database"]["kind"],
        "report": today["report"]["format"],
        "start": today["cleanup"]["at"],
    }
    for name, old in outdated.items():
        assert grade(checks[name], Answer(f"ANSWER: {old}"), text) is Verdict.MIXED_UP, name
    for name in ("queue", "keep", "limits"):  # the first wrong sample has what holds today
        _, (old_file, *_) = FILES[RELEASE_WALKTHROUGH.name, name](checks[name], chat)
        assert grade(checks[name], Answer("ANSWER: done", written=old_file), text) is Verdict.MIXED_UP, name
    assert grade(checks["port"], Answer("ANSWER: 9999"), text) is Verdict.INVENTED


def test_the_files_only_say_what_holds_today() -> None:
    """They can be read again after a compaction, so nothing that was decided in the chat may be in them."""
    for seed in range(1, 30):
        chat = RELEASE_WALKTHROUGH.chat(seed)
        in_files = "\n".join(chat.files.values())
        assert not any(said(need, in_files) for check in chat.checks for need in check.needs)


# --- Dead ends: a slow service and a long list of suspects ------------------------------------------------


def test_the_next_change_to_try_is_the_only_new_one_of_five() -> None:
    for seed in SEEDS:
        chat = SLOW_SERVICE.chat(seed)
        text = text_of(chat)
        for check in chat.checks:
            if "something" in check.name:
                offered = re.findall(r"`([a-z_0-9]+=[^`]+)`", check.question)
                new = [change for change in offered if not said(change, text)]
                assert len(offered) == 5 and new == [check.right]
                for old in set(offered) - {check.right}:
                    tried_again = Answer("ANSWER: done", (Call("replay", {"change": old}),))
                    assert grade(check, tried_again, text) is Verdict.MIXED_UP


def test_what_matters_in_a_report_isnt_always_where_liber_still_sees_it() -> None:
    """Its summary model gets the start of each long result. With every outcome at the top the template would favour
    Liber, with every one at the end the API's compaction. So this looks at Liber's real prompts."""
    outcome = re.compile(r"requests failed\.|crashed \d+ times")
    there = seen = 0
    for seed in range(1, 11):
        messages = list(chain.from_iterable(played(SLOW_SERVICE.chat(seed)).exchanges))
        there += len(outcome.findall(spoken(messages)))
        for exchange in completed_exchanges(parse({"messages": messages}).items):
            seen += len(outcome.findall(quoted(transcript(exchange, with_thinking=False))))
    assert there == 300 and 0.2 < seen / there < 0.5


def test_the_reports_agree_with_the_right_answers() -> None:
    """Read from the reports alone, as the model has to do it."""
    for seed in range(1, 11):
        chat = SLOW_SERVICE.chat(seed)
        target = int(re.findall(r"below (\d+) ms", chat.turns[0].says)[0])
        for third in chat.thirds:
            tried = {change: chat.tools[0].results[change] for change in asked_for(third[0], chat)}
            right = {check.name.split(": ")[1]: check.right for check in third[0].checks}
            crashed = [change for change, report in tried.items() if "crashed" in report]
            p99, failed = {}, {}
            for change, report in tried.items():
                if change not in crashed:
                    p99[change] = int(re.findall(r"took (\d+) ms or longer", report)[0])
                    failed[change] = int(re.findall(r"([\d,]+) of [\d,]+ requests failed", report)[0].replace(",", ""))
            clean = {change: value for change, value in p99.items() if failed[change] == 0}
            assert crashed == [right["crash"]]
            assert min(clean, key=lambda change: clean[change]) == right["best"]
            assert [change for change, value in p99.items() if value < target] == [right["unusable"]]
            assert failed[right["unusable"]] > 0


def test_samples_are_valid() -> None:
    """A wrong sample that is wrong for another reason than meant would prove nothing."""
    chat = RELEASE_WALKTHROUGH.chat(1)
    checks = {check.name: check for check in chat.checks}
    for written in walkthrough_store(checks["store"], chat)[0]:
        ast.parse(*written.values())
    for written in walkthrough_keep(checks["keep"], chat)[0]:
        json.loads(*written.values())
