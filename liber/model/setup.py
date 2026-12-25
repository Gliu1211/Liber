"""Which blocks are the client's setup, to be kept through a summary (ARCHITECTURE.md §4, ADR 0025).

Why it exists: Claude Code puts CLAUDE.md, its environment, its skills and the names of its tools
inside `messages`, at the start of a chat, where the first summary would replace them. Two shapes
count as setup:

- **reminders**: text blocks that are entirely one `<system-reminder>…</system-reminder>`, in a
  user message that opens a turn (CLAUDE.md is one), unless it's a token count (the next one
  outdates it). Reminders next to tool results are about that step, so they are left to the summary.
- **system messages** inside `messages`: every block, unless the message holds only a token count, is
  cleared by the API after its turn (`clear_at`), or has a field Liber doesn't know, which copying
  its blocks into another message could lose or change.

Which of the two Claude Code uses depends on the model: on Haiku 4.5 and Opus 4.7 everything is a
reminder in the user message; on newer ones most of it is system messages (2.1.358, 2026-12-25).

The answer is stored per item when Liber records the message (session/chain.py): the database holds
no text, so nothing could work it out later. plan/apply.py places the kept blocks.

System message fields and the meaning of `clear_at` checked against the API docs on 2026-12-22.
"""

import re
from collections.abc import Iterable, Sequence
from typing import Any

from liber.model.items import Item, Setup
from liber.model.validate import tool_results_in

KNOWN_SYSTEM_FIELDS = {"role", "content", "output_config", "clear_at"}
REMINDER_TAG = re.compile(r"<(/?)system-reminder>")
# The tokens left, which Claude Code sends every turn: bare on some models, as a reminder on others.
COUNT = r"<total_tokens>[^<]*</total_tokens>"
TOKEN_COUNT = re.compile(rf"\s*(?:{COUNT}|<system-reminder>\s*{COUNT}\s*</system-reminder>)\s*")
KEPT = (Setup.REMINDER, Setup.SYSTEM)


def setup_of_blocks(message: dict[str, Any], blocks: Sequence[dict[str, Any]]) -> list[Setup]:
    """What each of the message's blocks is, in order. `blocks`: its content as a list (parse())."""
    role = message.get("role")
    if role == "system":
        if has_unknown_field(message):
            return [Setup.UNKNOWN_FIELD] * len(blocks)
        if is_cleared(message) or holds_only_counts(message, blocks):
            return [Setup.NO] * len(blocks)
        # An empty text block (an effort-only message written as "content": "") says nothing, and
        # the API rejects one inside a message with other content.
        return [Setup.NO if is_blank(block) else Setup.SYSTEM for block in blocks]
    if role == "user" and not tool_results_in(message):
        return [Setup.REMINDER if is_reminder(block) and not is_token_count(block) else Setup.NO for block in blocks]
    return [Setup.NO] * len(blocks)


def setup_by_item(items: Iterable[Item], messages: Sequence[dict[str, Any]]) -> dict[str, Setup]:
    """item id -> what it is, for whole messages' items in conversation order.

    `messages`: the request's messages, which the items' `msg_index` points into.
    """
    by_message: dict[int, list[Item]] = {}
    for item in items:
        by_message.setdefault(item.msg_index, []).append(item)
    found: dict[str, Setup] = {}
    for index, group in by_message.items():
        kinds = setup_of_blocks(messages[index], [item.block for item in group])
        found.update({item.id: kind for item, kind in zip(group, kinds, strict=True)})
    return found


def is_reminder(block: dict[str, Any]) -> bool:
    """Is the block's text one reminder from start to end (spaces around it aside)?

    A CLAUDE.md can itself quote the tags, in pairs or alone, and losing it is the worse mistake. So
    the block is refused only if it clearly holds several reminders: one closes, then another opens.
    """
    text = str(block.get("text") or "").strip() if block.get("type") == "text" else ""
    if not (text.startswith("<system-reminder>") and text.endswith("</system-reminder>")):
        return False
    depth = 0
    for tag in REMINDER_TAG.finditer(text):
        closing = bool(tag.group(1))
        if not closing and depth <= 0 and tag.start() > 0:
            return False
        depth += -1 if closing else 1
    return True


def holds_only_counts(message: dict[str, Any], blocks: Sequence[dict[str, Any]]) -> bool:
    """Is a token count all the message says? One that also changes a setting says more."""
    return bool(blocks) and message.get("output_config") is None and all(is_token_count(block) for block in blocks)


def is_token_count(block: dict[str, Any]) -> bool:
    return block.get("type") == "text" and TOKEN_COUNT.fullmatch(str(block.get("text") or "")) is not None


def is_blank(block: dict[str, Any]) -> bool:
    return block.get("type") == "text" and not str(block.get("text") or "").strip()


def is_cleared(message: dict[str, Any]) -> bool:
    """Marked to disappear later. "never" is the API's default: the same as leaving `clear_at` out."""
    return message.get("clear_at") not in (None, "never")


def has_unknown_field(message: dict[str, Any]) -> bool:
    return not message.keys() <= KNOWN_SYSTEM_FIELDS


def setting_of(message: dict[str, Any]) -> Any:
    """The `output_config` of a system message whose setup is kept, or None if it has none to keep."""
    if message.get("role") != "system" or is_cleared(message) or has_unknown_field(message):
        return None
    return message.get("output_config")
