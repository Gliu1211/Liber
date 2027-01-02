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
ASK_FOR_VALUE = f"End your reply with the line `ANSWER: <your answer>`. If you don't know, {DONT_GUESS}"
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
    """One question. Make it with `value`, `in_file`, `code` or `call`."""

    name: str
    question: str
    right: str
    needs: tuple[str, ...]  # what has to be in the model's context, word for word, to know the answer
    found: Callable[[Answer], str | None]  # the model's answer, to compare with `right`. None: there is no such thing


def grade(check: Check, answer: Answer, chat: str) -> Verdict:
    """`chat`: everything that was said in the chat (chats.spoken)."""
    line = last_line(answer.text)
    if line is not None and DONT_KNOW in plain(line):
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
        if line is None:
            return None
        if isinstance(right, int):
            numbers = re.findall(r"(?<!\w)\d+(?:\.\d+)?", plain(line))  # not the one in "p99"
            return numbers[0] if len(numbers) == 1 else None
        return line if len(line.split()) == len(right.split()) else None

    return Check(name, f"{question}\n\n{ASK_FOR_VALUE}", str(right), needs or (str(right),), found)


def in_file(name: str, question: str, path: str, right: dict[str, str | int], needs: tuple[str, ...] = ()) -> Check:
    """A TOML or JSON file that has to have these keys with these values. It may have more."""
    read: Callable[[str], Any] = {".toml": tomllib.loads, ".json": json.loads}[PurePosixPath(path).suffix]
    all_right = ", ".join(f"{key} = {wanted}" for key, wanted in right.items())

    def found(answer: Answer) -> str | None:
        try:
            values = read(answer.written[path])
            wrong = [str(values[key]) for key, wanted in right.items() if plain(str(values[key])) != plain(str(wanted))]
        except (KeyError, TypeError, ValueError):
            return None  # no such file, no such key, or neither TOML nor JSON
        return wrong[0] if wrong else all_right

    needs = needs or tuple(str(wanted) for wanted in right.values())
    return Check(name, f"{question}\n\n{ASK_FOR_FILE}", all_right, needs, found)


def code(
    name: str, question: str, path: str, right: str, needs: tuple[str, ...], test: Callable[[ast.Module], bool]
) -> Check:
    """A Python file. `test` says whether it's right (see `imports`, `constants`, `strings`), and `right` in words."""

    def found(answer: Answer) -> str | None:
        tree = python(answer.written.get(path, ""))
        return right if tree is not None and test(tree) else None

    return Check(name, f"{question}\n\n{ASK_FOR_FILE}", right, needs, found)


def call(name: str, question: str, tool: str, right: str, needs: tuple[str, ...]) -> Check:
    """A call of `tool` with `right` as its argument. Another call with something else spoils it."""

    def found(answer: Answer) -> str | None:
        given = {str(argument) for one in answer.calls if one.tool == tool for argument in one.given.values()}
        return given.pop() if len(given) == 1 else None

    return Check(name, f"{question}\n\n{ASK_FOR_CALL}", right, needs, found)


# --- Reading what a model wrote ---------------------------------------------------------------------------

# "ANSWER: ..." at the start of a line, also if the model puts Markdown around it ("**ANSWER:** ...").
ANSWER_LINE = re.compile(r"^[\s*_`>#-]*answer[\s*_`]*:(.*)$", re.IGNORECASE | re.MULTILINE)
REMARK = re.compile(r"\s*[(;]|,\s|\s[-\u2013\u2014]\s")  # where a remark begins: "8431 (it was 8200)"
THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")  # the comma in 1,150


def last_line(reply: str) -> str | None:
    """What a reply says behind its last "ANSWER:", without Markdown, quotes and remarks. None if it says nothing."""
    answers = ANSWER_LINE.findall(reply)
    if not answers:
        return None
    return REMARK.split(answers[-1])[0].strip(" \t\r*_`\"'.") or None


@lru_cache(maxsize=16)  # the same long chat is looked through once for each value
def plain(text: str) -> str:
    """`text` without the differences that don't matter: capitals, line breaks, curly quotes, commas in numbers."""
    return " ".join(THOUSANDS.sub("", text.replace("\u2019", "'")).casefold().split())


def said(what: str, text: str) -> bool:
    """Whether `text` has `what` as a whole: not in a longer word, and not as a part of a number, a time or a date."""
    whole = rf"(?<!\w)(?<!\d[.:,-]){re.escape(plain(what))}(?!\w|[.:,]\d)"
    return re.search(whole, plain(text)) is not None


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
