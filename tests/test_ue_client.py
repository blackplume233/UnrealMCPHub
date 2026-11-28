import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from unrealhub.ue_client import UEMCPClient, _serialize_content_item


class TestSerializeContentItem:
    def test_text_content(self):
        item = MagicMock()
        type(item).__name__ = "TextContent"
        item.text = "hello"
        result = _serialize_content_item(item)
        assert result == {"type": "text", "text": "hello"}

    def test_text_content_fallback(self):
        item = MagicMock()
        type(item).__name__ = "TextContent"
        del item.text
        result = _serialize_content_item(item)
        assert result["type"] == "text"

    def test_image_content_bytes(self):
        item = MagicMock()
        type(item).__name__ = "ImageContent"
        item.data = b"\x89PNG"
        item.mimeType = "image/png"
        result = _serialize_content_item(item)
        assert result["type"] == "image"
        assert result["mimeType"] == "image/png"
        assert isinstance(result["data"], str)

    def test_image_content_str(self):
        item = MagicMock()
        type(item).__name__ = "ImageContent"
        item.data = "already_base64"
        item.mimeType = "image/jpeg"
        result = _serialize_content_item(item)
        assert result["data"] == "already_base64"

    def test_unknown_content_type(self):
        item = MagicMock()
        type(item).__name__ = "EmbeddedResource"
        result = _serialize_content_item(item)
        assert result["type"] == "EmbeddedResource"
        assert "repr" in result


class TestUEMCPClient:
    def test_init(self):
        client = UEMCPClient("http://localhost:8422/mcp")
        assert client.url == "http://localhost:8422/mcp"
        assert client.timeout_connect == 5.0
        assert client.timeout_read == 300.0
        assert not client.connected

    def test_connected_property(self):
        client = UEMCPClient("http://localhost:8422/mcp")
        assert not client.connected
        client._reachable = True
        assert client.connected
        client._reachable = False
        assert not client.connected
        client._reachable = None
        assert not client.connected

    @pytest.mark.asyncio
    async def test_call_tool_connection_failure(self):
        client = UEMCPClient("http://localhost:99999/mcp", timeout_connect=0.1)

        async def _broken_session():
            raise ConnectionError("refused")

        with patch.object(client, "_open_session", side_effect=_broken_session):
            result = await client.call_tool("test_tool", {})
        assert not result["success"]
        assert result["content"] == []
        assert result["error"]
        assert not client.connected

    @pytest.mark.asyncio
    async def test_list_tools_connection_failure(self):
        client = UEMCPClient("http://localhost:99999/mcp", timeout_connect=0.1)

        async def _broken_session():
            raise ConnectionError("refused")

        with patch.object(client, "_open_session", side_effect=_broken_session):
            tools = await client.list_tools()
        assert tools == []
        assert not client.connected

    @pytest.mark.asyncio
    async def test_health_check_failure(self):
        client = UEMCPClient("http://localhost:99999/mcp", timeout_connect=0.1)

        async def _broken_session():
            raise ConnectionError("refused")

        with patch.object(client, "_open_session", side_effect=_broken_session):
            result = await client.health_check()
        assert result is False
        assert not client.connected

    @pytest.mark.asyncio
    async def test_probe_endpoint_no_server(self):
        result = await UEMCPClient.probe_endpoint(
            "http://localhost:99999/mcp", timeout=0.5
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_probe_endpoint_success(self):
        import httpx

        async def mock_post(*args, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            return resp

        with patch("httpx.AsyncClient") as MockClient:
            ctx = AsyncMock()
            ctx.__aenter__ = AsyncMock(return_value=ctx)
            ctx.__aexit__ = AsyncMock(return_value=False)
            ctx.post = mock_post
            MockClient.return_value = ctx

            result = await UEMCPClient.probe_endpoint("http://localhost:8422/mcp")
            assert result is True

    @pytest.mark.asyncio
    async def test_probe_endpoint_non_200(self):
        async def mock_post(*args, **kwargs):
            resp = MagicMock()
            resp.status_code = 404
            return resp

        with patch("httpx.AsyncClient") as MockClient:
            ctx = AsyncMock()
            ctx.__aenter__ = AsyncMock(return_value=ctx)
            ctx.__aexit__ = AsyncMock(return_value=False)
            ctx.post = mock_post
            MockClient.return_value = ctx

            result = await UEMCPClient.probe_endpoint("http://localhost:8422/mcp")
            assert result is False

@pytest.mark.asyncio
async def test_catalog_reads_all_pages_and_processes_list_changed():
    from contextlib import asynccontextmanager
    from mcp import types

    client = UEMCPClient("http://127.0.0.1:8000/mcp")
    session = AsyncMock()
    session.list_tools.side_effect = [
        types.ListToolsResult(tools=[types.Tool(name="one", inputSchema={})], nextCursor="page2"),
        types.ListToolsResult(tools=[types.Tool(name="two", inputSchema={"type": "object"})]),
        types.ListToolsResult(tools=[types.Tool(name="three", inputSchema={})]),
    ]

    @asynccontextmanager
    async def open_session():
        yield session

    with patch.object(client, "_open_session", side_effect=open_session):
        first = await client.catalog.current()
        assert set(first.tools) == {"one", "two"}
        assert session.list_tools.await_args.kwargs["params"].cursor == "page2"
        assert await client.catalog.current() is first
        await client._handle_notification(types.ServerNotification(types.ToolListChangedNotification()))
        assert set((await client.catalog.current()).tools) == {"three"}


@pytest.mark.asyncio
async def test_catalog_and_call_over_streamable_http():
    from typing_extensions import TypedDict

    import httpx
    from mcp.server.fastmcp import FastMCP

    from unrealhub.tool_catalog import dispatch_arguments

    class DispatchResult(TypedDict):
        toolset: str
        tool: str
        args: dict

    server = FastMCP("Unreal Protocol Fixture", stateless_http=True, json_response=True)

    @server.tool()
    def list_toolsets() -> str:
        return "- scene.Tools: scene operations"

    @server.tool()
    def describe_toolset(toolset_name: str) -> dict:
        return {"name": toolset_name, "tools": [{
            "name": "scene.Tools.list_actors", "inputSchema": {"type": "object"},
        }]}

    @server.tool()
    def call_tool(toolset_name: str, tool_name: str, arguments: dict) -> DispatchResult:
        return {"toolset": toolset_name, "tool": tool_name, "args": arguments}

    app = server.streamable_http_app()
    client = UEMCPClient("http://127.0.0.1:8000/mcp")
    transport = httpx.ASGITransport(app=app)
    with patch("unrealhub.ue_client.create_editor_http_client", return_value=None) as http_factory:
        http_factory.side_effect = lambda url, timeout: httpx.AsyncClient(transport=transport, timeout=timeout)
        async with server.session_manager.run():
            catalog = await client.catalog.current()
            name, tool = await client.catalog.resolve(catalog, "scene.Tools.list_actors", "")
            result = await client.call_tool(name, dispatch_arguments(tool, {"limit": 2}))
    assert result["success"]
    assert result["structuredContent"] == {"toolset": "scene.Tools", "tool": "list_actors", "args": {"limit": 2}}


def test_loopback_editor_ignores_invalid_environment_proxy(monkeypatch):
    import httpx

    from unrealhub.ue_client import create_editor_http_client

    monkeypatch.setenv("NO_PROXY", "[::1]")
    client = create_editor_http_client("http://127.0.0.1:8000/mcp", httpx.Timeout(1))
    assert not client.trust_env
