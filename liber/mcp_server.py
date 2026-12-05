"""`liber mcp`: an MCP server over stdio offering one read-only tool, `liber_recall` (docs/decisions/0021).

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

from liber.cache.blobs import BlobStore
from liber.cache.recall import TOOL_DESCRIPTION, TOOL_INPUT_SCHEMA, Limits, Recalled, argument_problem, recall
from liber.config import Settings
from liber.log import configure_logging
from liber.plan.apply import RECALL_TOOL as TOOL_NAME
from liber.session.store import Store

log = structlog.get_logger(__name__)

TOOL = types.Tool(
    name=TOOL_NAME,
    title="Recall from Liber",
    description=TOOL_DESCRIPTION,
    input_schema=TOOL_INPUT_SCHEMA,
    annotations=types.ToolAnnotations(read_only_hint=True, open_world_hint=False),
)


def build_server(settings: Settings) -> Server[Any]:
    """The MCP server for `settings`' data directory (tests connect to it in-process)."""
    blobs = BlobStore(settings.blobs_dir)
    limits = Limits(settings.recall_page_tokens, settings.recall_context_lines, settings.recall_max_matches)

    async def list_tools(
        context: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[TOOL])

    async def call_tool(
        context: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        if params.name != TOOL_NAME:
            return result(Recalled(f"Liber has no tool {params.name!r}; its one tool is {TOOL_NAME}.", True))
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

    return Server("liber", version=version("liber"), on_list_tools=list_tools, on_call_tool=call_tool)


def result(recalled: Recalled) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(text=recalled.text)], is_error=recalled.is_error)


def run(settings: Settings) -> None:
    """Serve over stdin/stdout until the client closes the connection."""
    configure_logging(settings.log_level)  # to stderr: stdout is the protocol's

    async def serve() -> None:
        server = build_server(settings)
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())

    asyncio.run(serve())
