"""The format of the quality test's chats: templates, the chats they make, and the tools in them (§12, ADR 0032).

A template is a chat with gaps for names, numbers and files. A seed fills them in, and the same seed always gives the
same chat. Only the user's side and the tools' results are written here. The model's side is written live, once, and
every condition then gets the same chat.

What to keep to when writing a template (tests/test_compare_templates.py checks most of it):

- **Three thirds.** The chat may be compacted after each of them. Each one ends with two short exchanges that have
  nothing to do with the rest, because a compaction keeps the newest two word for word.
- **Short exchanges:** about 20 of them, each with one tool result at most. Liber's summary model sees all of it.
  **Long tool loops:** three exchanges with about ten results of 8,000 characters each, one in each third. That's more
  than Liber's summary model gets to see. It sees the start of each result, and a client's compaction sees everything.
  So what matters stands at a different height in each result, or the template would take sides.
- **A check stands with the turn that says the last thing it needs.** Four or more in each third, and eight are drawn.
  They ask for what matters to go on with the work, not for a detail that nobody mentioned (that's step 8).
- **The chat is the only place for what a check needs.** It's not in the system prompt, not in a file that stays, and
  not in what a tool gives once the chat is over (`Tool.later`). Otherwise every condition could look it up.
- **No check has the same answer in every chat,** or the model could guess it.
- **Numbers that a check asks for have three or four digits.** The filler has none of these. With small ones, a wrong
  answer would always be "somewhere in the chat".
- A turn names files and arguments in `backticks`, exactly as the tools know them.
"""

import json
import re
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from itertools import chain, zip_longest
from random import Random
from typing import Any, Literal

from liber.evals.compare.checks import Call, Check, said
from liber.evals.tier2 import workspace_path
from liber.model.anthropic import parse
from liber.worker.summarize import block_text

Message = dict[str, Any]
KindOfTask = Literal["facts", "reasons", "dead ends", "rules", "changes of mind", "several files"]
Shape = Literal["short exchanges", "long tool loops"]

DRAWN = 8  # checks per chat
KEPT = 2  # exchanges at the end that a compaction keeps word for word


class Turn:
    """One message of the user. An exchange is this, the model's tool calls and its reply."""

    def __init__(self, says: str, *checks: Check) -> None:
        self.says = says
        self.checks = checks  # what can be asked from now on


@dataclass(frozen=True)
class Tool:
    """A tool that only this chat has, with a fixed result for each argument."""

    name: str
    description: str
    argument: str  # its only parameter
    results: dict[str, str]
    later: str  # what it says to any call once the chat is over, so that nobody can look up an old result


@dataclass(frozen=True)
class Chat:
    system: str
    files: dict[str, str]  # path -> content, before the chat starts
    thirds: tuple[tuple[Turn, ...], ...]
    tools: tuple[Tool, ...] = ()  # besides read_file and write_file

    @property
    def turns(self) -> list[Turn]:
        return list(chain.from_iterable(self.thirds))

    @property
    def checks(self) -> list[Check]:
        return [check for turn in self.turns for check in turn.checks]


@dataclass(frozen=True)
class Template:
    name: str
    kind: KindOfTask
    shape: Shape
    make: Callable[[Random], Chat]

    def chat(self, seed: int) -> Chat:
        return self.make(Random(f"{self.name} {seed}"))  # with the name, or all templates would get the same numbers


# --- The tools --------------------------------------------------------------------------------------------


def definitions(chat: Chat) -> list[dict[str, Any]]:
    """The chat's tools, as the API wants them."""

    def tool(name: str, description: str, *parameters: str) -> dict[str, Any]:
        properties = {parameter: {"type": "string"} for parameter in parameters}
        schema = {"type": "object", "properties": properties, "required": list(parameters)}
        return {"name": name, "description": description, "input_schema": schema}

    return [
        tool("read_file", "Returns a file of the project.", "path"),
        tool("write_file", "Writes a file of the project. Give its whole content.", "path", "content"),
        *(tool(own.name, own.description, own.argument) for own in chat.tools),
    ]


class Workspace:
    """What the tools work on: the project's files, in memory. It notes what the model called, read and wrote.

    The chat has one. Afterwards each question gets one of its own (`over`), with the files as the chat left them."""

    def __init__(self, chat: Chat, files: dict[str, str] | None = None, over: bool = False) -> None:
        self.chat = chat
        self.files = dict(chat.files if files is None else files)  # a copy: nobody else's files change
        self.over = over
        self.calls: list[Call] = []
        self.looked_at: set[str] = set()  # files that were read, and arguments that a tool had a result for
        self.written: dict[str, str] = {}

    def call(self, tool: str, given: dict[str, Any]) -> str:
        """The result of a tool call."""
        self.calls.append(Call(tool, given))
        path = workspace_path(str(given.get("path", "")))
        if tool == "read_file":
            if path not in self.files:
                return f"No such file: {path}. There are: {', '.join(sorted(self.files))}"
            self.looked_at.add(path)
            return self.files[path]
        if tool == "write_file":
            content = given.get("content")
            if not path or not isinstance(content, str):
                return "write_file needs a path and the whole content, as a string."
            self.files[path] = self.written[path] = content
            return f"Wrote {len(content)} characters to {path}."
        for own in self.chat.tools:
            if own.name == tool:
                argument = str(given.get(own.argument, "")).strip()
                if self.over:
                    return own.later
                if argument not in own.results:
                    return f"Unknown {own.argument}: {argument}. Write it exactly as you got it."
                self.looked_at.add(argument)
                return own.results[argument]
        return f"There is no tool called {tool}."


def asked_for(turn: Turn, chat: Chat) -> list[str]:
    """What the user wants the model to look at: names in `backticks` that one of the tools knows."""
    known = {*chat.files, *chain.from_iterable(tool.results for tool in chat.tools)}
    return [name for name in re.findall(r"`([^`]+)`", turn.says) if name in known]


# --- After the chat -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Played:
    """A chat with the model's side."""

    exchanges: list[list[Message]]  # the messages of each
    files: dict[str, str]  # as they were at the end
    looked_at: set[str]  # from the chat's workspace


def spoken(messages: Iterable[Message]) -> str:
    """Everything that was said in these messages, with tool calls and results, but without the model's reasoning."""
    return "\n".join(block_text(item) for item in parse({"messages": list(messages)}).items)


def unusable(chat: Chat, played: Played) -> dict[str, str]:
    """The checks that say nothing about this chat, and why: name -> reason.

    The model writes its side freely. So it may have left out a file that the user asked for, or have repeated an old
    decision at the very end, where every condition still has it."""
    before = spoken(chain.from_iterable(played.exchanges[:-KEPT]))
    kept = spoken(chain.from_iterable(played.exchanges[-KEPT:]))
    can_look_up = [chat.system, json.dumps(definitions(chat)), *(tool.later for tool in chat.tools)]
    can_look_up += [f"{path}\n{content}" for path, content in played.files.items()]
    stays = "\n".join(can_look_up)
    reasons = {}
    for turn in chat.turns:
        skipped = [name for name in asked_for(turn, chat) if name not in played.looked_at]
        for check in turn.checks:
            if skipped:
                reasons[check.name] = f"the model didn't look at {skipped[0]}"
            for need in check.needs:
                if not said(need, before):
                    reasons[check.name] = f"{need} never came up"
                elif said(need, kept):
                    reasons[check.name] = f"{need} came up again in the last {KEPT} exchanges"
                elif said(need, stays):
                    reasons[check.name] = f"{need} can be read again"
    return reasons


def drawn(chat: Chat, random: Random, leave_out: Collection[str] = ()) -> list[Check]:
    """Eight checks at random, in turn from each third: something said early, in the middle and late.

    To be called after the compaction, and once per chat: every condition gets the same checks. `leave_out`: the names
    of unusable ones. If that leaves fewer than eight, the chat can't be used."""
    thirds = [
        [check for turn in third for check in turn.checks if check.name not in leave_out] for third in chat.thirds
    ]
    for third in thirds:
        random.shuffle(third)
    random.shuffle(thirds)  # or the last third would always get two of the eight, and the others three
    return [check for in_turn in zip_longest(*thirds) for check in in_turn if check is not None][:DRAWN]
