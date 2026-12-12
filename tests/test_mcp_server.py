"""`liber mcp`: the stdio MCP server that offers `liber_recall` (docs/decisions/0021).

Driven through the MCP SDK's own client: in-process for most tests, and once as a real
subprocess over stdio, the way Claude Code starts it (`claude mcp add liber -- liber mcp`).
"""

import hashlib
import os
import sys
from importlib.metadata import version
from pathlib import Path

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from liber.cache.blobs import BlobStore
from liber.config import Settings
from liber.mcp_server import TOOL, build_server
from liber.session import chain
from liber.session.store import Store


def stored_text(settings: Settings, text: str) -> str:
    """Put a text block in the settings' blob store, as an offload would; returns its hash."""
    data = chain.canonical_block({"type": "text", "text": text}).encode()
    digest = hashlib.sha256(data).hexdigest()
    BlobStore(settings.blobs_dir).put(digest, data)
    return digest


async def test_the_one_tool_is_described_by_hand() -> None:
    assert TOOL.name == "liber_recall"
    schema = TOOL.input_schema
    assert schema["required"] == ["handle"]
    assert set(schema["properties"]) == {"handle", "search", "page"}
    assert schema["additionalProperties"] is False
    assert TOOL.annotations is not None and TOOL.annotations.read_only_hint is True


async def test_tools_list_and_call(settings: Settings) -> None:
    digest = stored_text(settings, "port = 8443\nworkers = 4")

    async with Client(build_server(settings)) as client:
        listed = await client.list_tools()
        result = await client.call_tool("liber_recall", {"handle": digest[:12], "search": "workers"})

    assert [tool.name for tool in listed.tools] == ["liber_recall", "liber_list_chats", "liber_ask_chat"]
    assert not result.is_error
    [content] = result.content
    assert content.type == "text" and "2: workers = 4" in content.text


async def test_a_bad_handle_is_a_tool_error_the_model_can_read(settings: Settings) -> None:
    async with Client(build_server(settings)) as client:
        result = await client.call_tool("liber_recall", {"handle": "nope"})

    assert result.is_error
    assert "handle" in result.content[0].text  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "arguments",
    [{}, {"handle": 12}, {"handle": "0123456789ab", "page": 0}, {"handle": "0123456789ab", "page": "2"}],
    ids=["no handle", "handle not a string", "page 0", "page not a number"],
)
async def test_wrong_arguments_are_tool_errors(settings: Settings, arguments: dict[str, object]) -> None:
    async with Client(build_server(settings)) as client:
        result = await client.call_tool("liber_recall", arguments)

    assert result.is_error


async def test_an_unknown_tool_is_an_error(settings: Settings) -> None:
    async with Client(build_server(settings)) as client:
        result = await client.call_tool("liber_status", {})

    assert result.is_error and "liber_recall" in result.content[0].text  # type: ignore[union-attr]


async def test_without_a_database_offloaded_items_still_come_back(settings: Settings) -> None:
    digest = stored_text(settings, "kept")

    async with Client(build_server(settings)) as client:
        result = await client.call_tool("liber_recall", {"handle": digest[:12]})

    assert not result.is_error
    assert not settings.db_path.exists()  # recall never creates the proxy's database


async def test_a_database_recall_cant_read_is_a_tool_error(settings: Settings) -> None:
    # A database file without Liber's tables (say, from a much older Liber): a summary's handle
    # needs it, so the call fails, as a readable tool error; the server keeps serving.
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    settings.db_path.write_bytes(b"")
    digest = stored_text(settings, "still here")

    async with Client(build_server(settings)) as client:
        failed = await client.call_tool("liber_recall", {"handle": "0123456789abcdef"})
        offloaded = await client.call_tool("liber_recall", {"handle": digest[:12]})

    assert failed.is_error
    assert "Recall failed (OperationalError)" in failed.content[0].text  # type: ignore[union-attr]
    assert not offloaded.is_error and "still here" in offloaded.content[0].text  # type: ignore[union-attr]


async def test_the_server_reports_the_installed_version(settings: Settings) -> None:
    async with Client(build_server(settings)) as client:
        assert client.server_info.name == "liber"  # type: ignore[union-attr]
        assert client.server_info.version == version("liber")  # type: ignore[union-attr]


async def test_settings_size_the_pages(settings: Settings) -> None:
    digest = stored_text(settings, "\n".join(f"line {n}" for n in range(500)))
    small = settings.model_copy(update={"recall_page_tokens": 200})

    async with Client(build_server(small)) as client:
        result = await client.call_tool("liber_recall", {"handle": digest[:12]})

    assert 'page="1/' in result.content[0].text and 'page="1/1"' not in result.content[0].text  # type: ignore[union-attr]


async def test_liber_mcp_serves_over_stdio(settings: Settings) -> None:
    # The real thing: a subprocess speaking JSON-RPC on stdin/stdout, as Claude Code runs it.
    digest = stored_text(settings, "served over stdio")
    store = Store(settings.db_path)
    await store.create_tables()  # an existing database, as the proxy leaves it
    await store.close()
    environment = {**os.environ, "LIBER_DATA_DIR": str(settings.data_dir)}
    command = StdioServerParameters(command=sys.executable, args=["-m", "liber.cli", "mcp"], env=environment)

    async with Client(command) as client:
        listed = await client.list_tools()
        result = await client.call_tool("liber_recall", {"handle": digest[:12]})

    assert [tool.name for tool in listed.tools] == ["liber_recall", "liber_list_chats", "liber_ask_chat"]
    assert "served over stdio" in result.content[0].text  # type: ignore[union-attr]


def test_the_settings_and_their_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    defaults = Settings(data_dir=tmp_path)
    monkeypatch.setenv("LIBER_RECALL_HINTS", "true")
    monkeypatch.setenv("LIBER_RECALL_MAX_MATCHES", "5")

    assert defaults.recall_hints is False
    assert (defaults.recall_page_tokens, defaults.recall_context_lines, defaults.recall_max_matches) == (4000, 3, 20)
    assert Settings(data_dir=tmp_path).recall_hints is True
    assert Settings(data_dir=tmp_path).recall_max_matches == 5
