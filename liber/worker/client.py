"""The worker's connection to a model: token counts and structured replies (ARCHITECTURE.md §9, D9, D10),
and the consults `liber mcp` sends (`MessageSender`, docs/decisions/0024).

The worker only needs two calls, so it talks to this small interface (`ModelClient`) instead of
the SDK directly; tests pass a fake that never touches the network (hard rule 7).

`AnthropicModelClient` is the real one, on the official SDK:
- `count_tokens` is POST /v1/messages/count_tokens (checked against the docs on 2026-11-06:
  model-specific, stateless, returns `input_tokens`).
- `structured` asks for a JSON reply with structured outputs (`output_config.format`), so the
  reply has the shape Liber asks for, whatever the conversation text says. Thinking is turned off
  on the models that allow it and left out of the request on the others (docs/decisions/0026).

It uses its own key (LIBER_WORKER_API_KEY), never a client's: Liber passes client credentials
through and never keeps them (hard rule 2), and the worker runs when no request is in flight.
The SDK's own retries are off; `with_retries` does it, so the policy is in one visible place.
"""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypeVar

import structlog
from anthropic import APIConnectionError, APIStatusError, AsyncAnthropic, DefaultAsyncHttpxClient, omit

log = structlog.get_logger(__name__)

T = TypeVar("T")

# Models that accept `thinking: {"type": "disabled"}` at low effort (API docs, "Thinking types by
# model", checked 2026-12-22). Whole ids, not prefixes: "claude-opus-5" accepts it and
# "claude-opus-5-5" answers 400. A model missing here still works: it just may think a little.
THINKING_CAN_BE_OFF = frozenset(
    {
        "claude-haiku-5-5",
        "claude-opus-5",
        "claude-sonnet-5",
        "claude-opus-4-8",
        "claude-opus-4-7",
        "claude-opus-4-6",
        "claude-sonnet-4-6",
        "claude-opus-4-5",
        "claude-haiku-4-5",
    }
)
SNAPSHOT_DATE = re.compile(r"-\d{8}$")  # "claude-haiku-5-5-20261001" is "claude-haiku-5-5"
# Added to `max_tokens` when the model may think: thinking counts toward that limit, so without it
# a reply could be cut off before its JSON is complete. Small, so a call can still end within
# `timeout_seconds`.
THINKING_HEADROOM_TOKENS = 4000

# Replies that ended without usable JSON. "schema_enforcement_failed" (models after 5.5): the output
# never matched the schema, and the docs say to discard it even if it parses. A refusal is apart
# (ModelRefused).
UNUSABLE_STOP_REASONS: tuple[str, ...] = ("max_tokens", "schema_enforcement_failed")


class ModelUnavailable(Exception):
    """A failure worth retrying later: rate limited, overloaded, a server error, the network."""


class ModelReplyRejected(Exception):
    """The model answered, but not with something Liber can use (cut off, not JSON, the wrong shape).

    The message says why, in Liber's own words, so it can go in the log.
    """


class ModelRefused(ModelReplyRejected):
    """The model declined to answer. Asking the same again wouldn't change that."""


class WorkerMisconfigured(Exception):
    """No call can succeed: the key is wrong or lacks permission, or the model doesn't exist."""


class ModelClient(Protocol):
    async def count_tokens(self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
        """Input tokens of a request with these messages and tool definitions, for `model`'s tokenizer."""
        ...

    async def structured(
        self, model: str, system: str, prompt: str, schema: dict[str, Any], max_tokens: int
    ) -> dict[str, Any]:
        """The model's reply to `prompt`, as a JSON object following `schema`."""
        ...


class MessageSender(Protocol):
    async def send(self, body: bytes, betas: tuple[str, ...]) -> dict[str, Any]:
        """POST /v1/messages with exactly these bytes (and these betas); the reply as JSON.

        For consults (liber/consult.py, docs/decisions/0024): the request is the target chat's own
        render, so it goes as Liber encoded it, never re-serialized by the SDK.
        """
        ...


class AnthropicModelClient:
    def __init__(
        self,
        api_key: str,
        base_url: str,
        timeout_seconds: float = 60.0,
        http_client: DefaultAsyncHttpxClient | None = None,
    ) -> None:
        """`http_client`: tests pass one on a fake transport, so the real request shape is checked offline."""
        self.sdk = AsyncAnthropic(
            api_key=api_key, base_url=base_url, max_retries=0, timeout=timeout_seconds, http_client=http_client
        )

    async def count_tokens(self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
        try:
            if tools:
                result = await self.sdk.messages.count_tokens(model=model, messages=messages, tools=tools)  # type: ignore[arg-type]
            else:
                result = await self.sdk.messages.count_tokens(model=model, messages=messages)  # type: ignore[arg-type]
        except Exception as exc:
            raise_if_unavailable(exc)
            raise
        return result.input_tokens

    async def aclose(self) -> None:
        await self.sdk.close()

    async def send(self, body: bytes, betas: tuple[str, ...]) -> dict[str, Any]:
        """See MessageSender. With the worker's key (the SDK's own header), never a client's."""
        headers = {"content-type": "application/json"}
        if betas:
            headers["anthropic-beta"] = ",".join(betas)
        try:
            reply = await self.sdk.post("/v1/messages", cast_to=object, content=body, options={"headers": headers})
        except Exception as exc:
            raise_if_unavailable(exc)
            raise
        if not isinstance(reply, dict):
            raise ModelReplyRejected("the reply isn't a JSON object")
        return reply

    async def structured(
        self, model: str, system: str, prompt: str, schema: dict[str, Any], max_tokens: int
    ) -> dict[str, Any]:
        """See ModelClient. `max_tokens` is for the reply; a model that thinks gets more on top."""
        thinking_off = can_turn_thinking_off(model)
        try:
            response = await self.sdk.messages.create(
                model=model,
                max_tokens=max_tokens if thinking_off else max_tokens + THINKING_HEADROOM_TOKENS,
                system=system,
                messages=[{"role": "user", "content": prompt}],
                # A summary needs no deliberation: no thinking where the model allows that, and low
                # effort (cheapest), which also keeps any thinking short.
                thinking={"type": "disabled"} if thinking_off else omit,
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
            )
        except Exception as exc:
            raise_if_unavailable(exc)
            raise
        if response.stop_reason == "refusal":
            raise ModelRefused("stop_reason refusal")
        if response.stop_reason in UNUSABLE_STOP_REASONS:
            raise ModelReplyRejected(f"stop_reason {response.stop_reason}")
        text = next((block.text for block in response.content if block.type == "text"), None)
        if text is None:
            raise ModelReplyRejected("no text in the reply")
        try:
            reply = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ModelReplyRejected("the reply isn't JSON") from exc
        if not isinstance(reply, dict):
            raise ModelReplyRejected("the reply isn't a JSON object")
        return reply


def can_turn_thinking_off(model: str) -> bool:
    return SNAPSHOT_DATE.sub("", model) in THINKING_CAN_BE_OFF


def raise_if_unavailable(exc: Exception) -> None:
    """Sort an SDK error: worth retrying (what the SDK itself would retry: connection errors, 408,
    409, 429, 5xx), or a sign that no call will work (401, 403, 404). Anything else is raised as is.

    Only the status code goes into the new error: the SDK's own message quotes the response.
    """
    if isinstance(exc, APIConnectionError):  # includes timeouts
        raise ModelUnavailable(type(exc).__name__) from exc
    if isinstance(exc, APIStatusError):
        if exc.status_code in (408, 409, 429) or exc.status_code >= 500:
            raise ModelUnavailable(f"HTTP {exc.status_code}") from exc
        if exc.status_code in (401, 403, 404):
            raise WorkerMisconfigured(f"HTTP {exc.status_code}") from exc


async def with_retries(
    call: Callable[[], Awaitable[T]],
    attempts: int,
    first_delay_seconds: float,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    """`call()`, tried again where that can help (docs/decisions/0013, 0028):

    - the model is unavailable: after 1x, 2x, 4x... `first_delay_seconds`, `attempts` calls at most;
    - Liber can't use the reply: once more, right away. Such replies are rare, so the next one is
      most likely fine, and there's no overload to wait out.

    The two are counted apart. Anything else (a refusal, a bad request) is raised at once: trying
    again wouldn't help.
    """
    unavailable = 0  # calls that found the model unavailable
    asked_again = False
    while True:
        try:
            return await call()
        except ModelUnavailable as exc:
            unavailable += 1
            if unavailable >= attempts:
                raise
            delay = first_delay_seconds * 2 ** (unavailable - 1)
            log.info("worker_retry", attempt=unavailable, delay_seconds=delay, reason=str(exc))
            await sleep(delay)
        except ModelReplyRejected as exc:
            if asked_again or isinstance(exc, ModelRefused):
                raise
            asked_again = True
            log.info("worker_retry", delay_seconds=0, reason=str(exc))
