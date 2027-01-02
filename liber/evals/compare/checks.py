"""What a test chat asks at its end, and how code grades the answers (ARCHITECTURE.md §12, ADR 0032).

A check is one question with one right answer. Code grades it, not a judge model: that costs nothing, and the same
answer always gets the same verdict. A model can give its answer in three ways:

- `value`: in the last line of its reply, as "ANSWER: ...";
- `in_file` and `code`: in a file that it writes. Python's own parsers read the file. It is never run, because that
  would mean running a model's code on the owner's computer;
- `call`: with a tool that it calls, such as the next fix to try.

It can always say "ANSWER: don't know" instead. That isn't right either, but better than making something up, so it
has a verdict of its own.
"""

import ast
import json
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Any

DONT_KNOW = "don't know"
DONT_GUESS = f"don't guess: end with `ANSWER: {DONT_KNOW}` instead."
ASK_FOR_VALUE = (
    "End your reply with the line `ANSWER: <your answer>`, and write nothing else in that line. If you don't know, "
    f"{DONT_GUESS}"
)
ASK_FOR_FILE = (
    "Save it with write_file, and end your reply with the line `ANSWER: done`. If you don't know something that has "
    f"to be in it, {DONT_GUESS}"
)
ASK_FOR_CALL = f"Then end your reply with the line `ANSWER: done`. If you don't know which one to take, {DONT_GUESS}"


class Verdict(StrEnum):
    RIGHT = "right"
    DONT_KNOW = "don't know"
    MIXED_UP = "mixed up"  # a wrong value that the chat has somewhere: out of date, or about something else
    INVENTED = "invented"  # a wrong value that the chat doesn't have
    WRONG = "wrong"  # wrong code, or nothing in the asked-for form


@dataclass(frozen=True)
class Call:
    tool: str
    given: dict[str, Any]


@dataclass(frozen=True)
class Answer:
    """What the model did with one question."""

    text: str  # its last reply
    calls: tuple[Call, ...] = ()
    written: dict[str, str] = field(default_factory=dict)  # the files it wrote: path -> content


@dataclass(frozen=True)
class Check:
    """One question. Make it with `value`, `in_file`, `code` or `call`.

    `needs` is what has to be in the model's context, word for word, to know the answer. That may not be enough: a
    summary can still name a setting, and not say any more how it went."""

    name: str
    question: str
    right: str
    needs: tuple[str, ...]
    found: Callable[[Answer], str | None]  # the model's answer, to compare with `right`. None: there is no such thing


def grade(check: Check, answer: Answer, chat: str) -> Verdict:
    """`chat`: everything that was said in the chat (chats.spoken)."""
    if DONT_KNOW in without_remark(last_line(answer.text)):
        return Verdict.DONT_KNOW
    found = check.found(answer)
    if found is None:
        return Verdict.WRONG
    if plain(found) == plain(check.right):
        return Verdict.RIGHT
    return Verdict.MIXED_UP if said(found, chat) else Verdict.INVENTED


# --- The kinds of checks ----------------------------------------------------------------------------------


def value(name: str, question: str, right: str | int, needs: tuple[str, ...] = ()) -> Check:
    """A value in the reply's last line. Words around a number don't matter: "45 days" is 45. But it must be one
    answer: "45 or 90" isn't, and neither is a text with more words than the right one."""

    def found(answer: Answer) -> str | None:
        line = last_line(answer.text)
        if GUESS.search(line):
            return None
        given = without_remark(line)
        if isinstance(right, int):
            numbers = re.findall(r"(?<!\w)\d+(?:\.\d+)?", given)  # not the one in "p99"
            return numbers[0] if len(numbers) == 1 else None
        return given if len(given.split()) == len(right.split()) else None

    return Check(name, f"{question}\n\n{ASK_FOR_VALUE}", str(right), needs or (str(right),), found)


def in_file(name: str, question: str, path: str, right: dict[str, str | int], needs: tuple[str, ...] = ()) -> Check:
    """A TOML, JSON or Python file that has to have these keys (in Python: constants) with these values. It may have
    more."""
    readers: dict[str, Callable[[str], Any]] = {
        ".toml": tomllib.loads,
        ".json": json.loads,
        ".py": lambda source: constants(ast.parse(source)),
    }
    read = readers[PurePosixPath(path).suffix]
    all_right = ", ".join(f"{key} = {wanted}" for key, wanted in right.items())

    def found(answer: Answer) -> str | None:
        try:
            values = read(answer.written[path])
            wrong = [str(values[key]) for key, wanted in right.items() if plain(str(values[key])) != plain(str(wanted))]
        except (KeyError, TypeError, ValueError, SyntaxError):
            return None  # no such file, no such key, or a file that can't be read
        return wrong[0] if wrong else all_right  # a wrong value by itself, so that `grade` can look for it in the chat

    needs = needs or tuple(str(wanted) for wanted in right.values())
    return Check(name, f"{question}\n\n{ASK_FOR_FILE}", all_right, needs, found)


def code(
    name: str, question: str, path: str, right: str, needs: tuple[str, ...], test: Callable[[ast.Module], bool]
) -> Check:
    """A Python file that does something. `test` says whether it's right (see `imports`, `constants` and `strings`), and
    `right` says in words what it should be."""

    def found(answer: Answer) -> str | None:
        tree = python(answer.written.get(path, ""))
        return right if tree is not None and test(tree) else None

    return Check(name, f"{question}\n\n{ASK_FOR_FILE}", right, needs, found)


def call(name: str, question: str, tool: str, right: str, needs: tuple[str, ...]) -> Check:
    """A call of `tool` with `right` as its argument. Another call with something else spoils it."""

    def found(answer: Answer) -> str | None:
        given = {plain(str(argument)) for one in answer.calls if one.tool == tool for argument in one.given.values()}
        return given.pop() if len(given) == 1 else None

    return Check(name, f"{question}\n\n{ASK_FOR_CALL}", right, needs, found)


# --- Reading what a model wrote ---------------------------------------------------------------------------

# "ANSWER: ...", also as "**Answer:** ...", behind a sentence, or with the answer itself in the next line.
ANSWER_LINE = re.compile(r"(?:^[\W_]*(?i:answer)|\bANSWER)[\s*_`]*:[\s*_`]*(.*)", re.MULTILINE)
# The question asks for the answer and nothing else. If the model adds something all the same, it may be a remark, which
# is fine, or a second answer, which isn't.
GUESS = re.compile(r"\b(?:maybe|perhaps|possibly|alternatively|could|might)\b")
REMARK = re.compile(  # where a remark begins
    r"""
    (?: \s?\(                         # 8431 (it was 8200)
      | \s[-\u2013\u2014]\s           # 8431 - it was 8200
      | [,;]\s(?!\S+\s?(?:$|[(,;]))   # 8431, not 8200. But one word by itself is a second answer: Ines, Jonas
    )
    (?!or\b)                          # and so is this: 8431, or 8200
    """,
    re.VERBOSE,
)
THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")  # the comma in 1,150


def last_line(reply: str) -> str:
    """What a reply says behind its last "ANSWER:", as `plain` text."""
    answers = ANSWER_LINE.findall(reply)
    return plain(answers[-1]) if answers else ""


def without_remark(line: str) -> str:
    """The answer in `line`, without Markdown, quotes and a remark. A second answer stays, so that it can be seen."""
    return REMARK.split(line, maxsplit=1)[0].strip("*_`\"'. ")


@lru_cache(maxsize=16)  # the same long chat is looked through once for each value
def plain(text: str) -> str:
    """`text` without the differences that don't matter: capitals, line breaks, curly quotes, the comma in 1,150, and
    spaces around "="."""
    text = THOUSANDS.sub("", text.replace("\u2019", "'"))
    return " ".join(re.sub(r"\s*=\s*", "=", text).casefold().split())


def said(what: str, text: str) -> bool:
    """Whether `text` has `what` as a whole: not in a longer word, and not as a part of a number, a time or a date."""
    before = r"(?<!\w)(?<!\d[.:,-])"  # no letter or digit right before it, and nothing like "14:" or "2027-"
    after = r"(?!\w|[.:,]\d)"  # no letter or digit right after it, and nothing like ":12" or ".5"
    return re.search(before + re.escape(plain(what)) + after, plain(text)) is not None


def python(source: str) -> ast.Module | None:
    """The file as Python's parser sees it. None if it isn't Python."""
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError):  # ValueError: a null byte
        return None


def imports(tree: ast.Module) -> set[str]:
    """The packages that the code imports, anywhere in it."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {name.name.split(".")[0] for name in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module is not None and node.level == 0:
            found.add(node.module.split(".")[0])
    return found


def constants(tree: ast.Module) -> dict[str, Any]:
    """Every `NAME = value` at the top level whose value is written out (not calculated)."""
    found: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):  # NAME: int = value
            targets = [node.target]
        else:
            continue
        if isinstance(node.value, ast.Constant):
            found |= {target.id: node.value.value for target in targets if isinstance(target, ast.Name)}
    return found


def strings(tree: ast.Module) -> list[str]:
    """Every string in the code, and every piece of an f-string. Not the docstrings: they don't do anything."""
    with_docstring = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    firsts = [node.body[0] for node in ast.walk(tree) if isinstance(node, with_docstring) and node.body]
    docstrings = [first.value for first in firsts if isinstance(first, ast.Expr)]
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docstrings
    ]
