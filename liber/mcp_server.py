"""`liber mcp`: an MCP server over stdio offering `liber_recall` (docs/decisions/0021) and the
cross-chat consults `liber_list_chats` and `liber_ask_chat` (docs/decisions/0024).

Why it exists: recall (D3) needs a tool the client knows, so the client runs the tool loop itself
and nothing changes on the proxy's request path. Claude Code starts this as a subprocess:

    claude mcp add liber -- liber mcp

and talks JSON-RPC to it on stdin/stdout. It reads the same data directory as the proxy (the
database for summarized ranges, the blob store for originals), so the proxy needn't be running,
and Liber gets no new network endpoint (§11). Everything on stdout is protocol: logs go to stderr.

Built on the official MCP Python SDK's low-level server: the SDK handles the protocol (version
negotiation, JSON-RPC errors); its handlers are plain functions passed to `Server`. The tool's
name, description and input schema are written out by hand (cache/recall.py keeps them, for
Tier 2 too). The arguments are checked by hand as well (recall.argument_problem), so a bad call is
a tool error the model can read and correct. The work itself is cache/recall.py.
"""

import asyncio
from importlib.metadata import version
from typing import Any

import mcp_types as types
import structlog
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from liber import consult
from liber.cache.blobs import BlobStore
from liber.cache.recall import TOOL_DESCRIPTION, TOOL_INPUT_SCHEMA, Limits, Recalled, argument_problem, recall
from liber.config import Settings
from liber.log import configure_logging
from liber.plan.apply import RECALL_TOOL as TOOL_NAME
from liber.session.store import Store
from liber.worker.client import AnthropicModelClient, MessageSender

log = structlog.get_logger(__name__)

TOOL = types.Tool(
    name=TOOL_NAME,
    title="Recall from Liber",
    description=TOOL_DESCRIPTION,
    input_schema=TOOL_INPUT_SCHEMA,
    annotations=types.ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
LIST_CHATS = types.Tool(
    name=consult.LIST_TOOL,
    title="List the chats Liber can ask",
    description=consult.LIST_DESCRIPTION,
    input_schema=consult.LIST_INPUT_SCHEMA,
    annotations=types.ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
# Not read-only toward the world: it makes a paid model call. It changes nothing in Liber.
ASK_CHAT = types.Tool(
    name=consult.ASK_TOOL,
    title="Ask another chat",
    description=consult.ASK_DESCRIPTION,
    input_schema=consult.ASK_INPUT_SCHEMA,
    annotations=types.ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True),
)
TOOLS = [TOOL, LIST_CHATS, ASK_CHAT]


def build_server(settings: Settings, sender: MessageSender | None = None) -> Server[Any]:
    """The MCP server for `settings`' data directory (tests connect to it in-process).

    `sender`: how consults reach the model. None: a client on the worker's key
    (LIBER_WORKER_API_KEY), made per consult; without the key, `liber_ask_chat` says so.
    """
    blobs = BlobStore(settings.blobs_dir)
    limits = Limits(settings.recall_page_tokens, settings.recall_context_lines, settings.recall_max_matches)

    async def list_tools(
        context: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=TOOLS)

    async def call_tool(
        context: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        if params.name in (consult.LIST_TOOL, consult.ASK_TOOL):
            return answer(await consulting(params.name, params.arguments or {}))
        if params.name != TOOL_NAME:
            known = ", ".join(tool.name for tool in TOOLS)
            return result(Recalled(f"Liber has no tool {params.name!r}; its tools are {known}.", True))
        arguments = params.arguments or {}
        problem = argument_problem(arguments)
        if problem is not None:
            return result(Recalled(problem, is_error=True))
        store: Store | None = None
        try:
            # The database is opened per call, and only if the proxy has made one: recall never
            # creates it, and a database the proxy creates after this server started is still found.
            if settings.db_path.exists():
                store = Store(settings.db_path)
            recalled = await recall(
                store, blobs, arguments["handle"], arguments.get("search"), arguments.get("page", 1), limits
            )
        except Exception as exc:  # e.g. a database from an older Liber: say so, don't crash the server
            # To stderr, which the client may show. The arguments stay out of it (a search can quote
            # the conversation), and so do SQL parameters (the Store hides them).
            log.exception("recall_failed")
            recalled = Recalled(f"Recall failed ({type(exc).__name__}); Liber's log has the details.", True)
        finally:
            if store is not None:
                await store.close()
        return result(recalled)

    async def consulting(name: str, arguments: dict[str, Any]) -> consult.Answer:
        """liber_list_chats or liber_ask_chat. The database is opened per call, only if it exists."""
        if name == consult.ASK_TOOL:
            problem = consult.argument_problem(arguments)
            if problem is not None:
                return consult.Answer(problem, is_error=True)
        elif arguments:
            return consult.Answer(f"{consult.LIST_TOOL} takes no arguments.", is_error=True)
        store = Store(settings.db_path) if settings.db_path.exists() else None
        client = None
        try:
            if store is not None:
                # A database from before chat names lacks the column: add it, as `liber serve` does.
                await store.create_tables()
            if name == consult.LIST_TOOL:
                return await consult.list_chats(store, settings.summary_model)
            chosen = sender
            if chosen is None and settings.worker_api_key is not None:
                # The worker's key, never a client's (hard rule 2): this process has no client.
                client = AnthropicModelClient(
                    settings.worker_api_key.get_secret_value(), settings.upstream_base_url, timeout_seconds=600.0
                )
                chosen = client
            limits = consult.ConsultLimits(settings.consult_max_tokens, settings.consult_model)
            return await consult.ask_chat(
                store,
                chosen,
                arguments["chat"],
                arguments["question"],
                arguments.get("from"),
                limits,
                settings.pricing,
            )
        except Exception as exc:
            # Only the type: the question can quote a chat, and an SDK error can quote the request.
            log.warning("consult_failed", tool=name, error=type(exc).__name__)
            return consult.Answer(f"{name} failed ({type(exc).__name__}); Liber's log has the details.", True)
        finally:
            if client is not None:
                await client.aclose()
            if store is not None:
                await store.close()

    return Server("liber", version=version("liber"), on_list_tools=list_tools, on_call_tool=call_tool)


def result(recalled: Recalled) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(text=recalled.text)], is_error=recalled.is_error)


def answer(given: consult.Answer) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(text=given.text)], is_error=given.is_error)


def run(settings: Settings) -> None:
    """Serve over stdin/stdout until the client closes the connection."""
    configure_logging(settings.log_level)  # to stderr: stdout is the protocol's

    async def serve() -> None:
        server = build_server(settings)
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())

    asyncio.run(serve())
