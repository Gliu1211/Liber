"""How long the provider keeps a chat in its prompt cache (ARCHITECTURE.md §6, docs/decisions/0031).

Why it exists: two things depend on it.
- A waiting plan version takes effect on its own once the chat's cache has expired, because applying it
  costs nothing extra then (plan/policy.py).
- Writing to the one-hour cache costs more than to the five-minute one (plan/cost.py).

The client asks for one or the other in its cache markers: `{"type": "ephemeral"}` is five minutes, with
`"ttl": "1h"` it's one hour. Claude Code asks for one hour with a Claude subscription, and for five minutes
with an API key.

The latest request alone doesn't say how long the chat is kept. In a chat kept for an hour, Claude Code
writes a recap three minutes after the user leaves, and that request asks for five minutes. So Liber stores the
lifetime with each request (session/chain.py), and changes it as the provider does (`lifetime_after`).
"""

from typing import Any

from liber.model.validate import blocks_of

FIVE_MINUTES = 300
ONE_HOUR = 3600


def lifetime_asked(request: dict[str, Any]) -> int | None:
    """For how many seconds this request asks the provider to keep the conversation; None if it doesn't ask.

    Only markers that cover messages count: those in the messages, and the request's own (automatic
    caching). A plan changes nothing before the messages, so the system prompt and the tools stay cached
    whatever their markers say. If a request asks for both, the longer one counts: the API takes it only
    before the shorter one, so it covers the older part of the chat, the part that a plan changes.
    """
    places: list[Any] = [request]
    for message in request["messages"]:
        for block in blocks_of(message):
            places.append(block)
            if block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                places += block["content"]  # a tool result's own blocks can have markers too
    markers = [place.get("cache_control") for place in places if isinstance(place, dict)]
    lifetimes = [
        ONE_HOUR if marker.get("ttl") == "1h" else FIVE_MINUTES for marker in markers if isinstance(marker, dict)
    ]
    return max(lifetimes, default=None)


def lifetime_after(before: int | None, asked: int | None, idle_seconds: float | None) -> int | None:
    """How long the chat is kept from now on, after a request that asks for `asked` seconds.

    `before`: how long it was kept until now. `idle_seconds`: the time since its previous request; None for
    a new chat.

    While the chat is still cached, the longer lifetime counts. Reading an entry renews it for as long as it
    was written for, also when the request itself asks for less. And when a request adds a message and asks for
    an hour, a five-minute entry isn't used: the whole chat is written again, for an hour. Once the chat has
    expired, it's written again anyway, for as long as this request asks.
    """
    if asked is None:
        return before  # without a marker, a request neither reads nor writes the cache
    if idle_seconds is None:
        return asked
    if before is None:
        # A chat from before Liber kept this. Five minutes says nothing yet: in a one-hour chat, side requests
        # ask for that too.
        return ONE_HOUR if asked == ONE_HOUR else None
    return asked if idle_seconds > before else max(before, asked)
