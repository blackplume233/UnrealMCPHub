import asyncio
import base64
import logging
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx

from mcp import ClientSession, types
from mcp.shared.exceptions import McpError

from mcp.client.streamable_http import streamable_http_client

from unrealhub.tool_catalog import ToolCatalog

logger = logging.getLogger(__name__)


def create_editor_http_client(url: str, timeout: httpx.Timeout) -> httpx.AsyncClient:
    loopback = urlsplit(url).hostname in {"localhost", "127.0.0.1", "::1"}
    return httpx.AsyncClient(timeout=timeout, follow_redirects=True, trust_env=not loopback)


def _serialize_content_item(item: Any) -> dict[str, Any]:
    type_name = type(item).__name__
    if type_name == "TextContent":
        return {"type": "text", "text": getattr(item, "text", str(item))}
    if type_name == "ImageContent":
        data = getattr(item, "data", b"")
        if isinstance(data, bytes):
            data = base64.b64encode(data).decode("ascii")
        return {
            "type": "image",
            "data": data,
            "mimeType": getattr(item, "mimeType", "application/octet-stream"),
        }
    return {"type": type_name, "repr": repr(item)}


class UEMCPClient:
    """MCP client for a remote UE instance.

    Uses per-call connections to avoid cancel-scope conflicts when called
    from within FastMCP tool handlers (anyio task groups).
    """

    def __init__(
        self,
        url: str,
        timeout_connect: float = 5.0,
        timeout_read: float = 300.0,
        *,
        editor_pid: int | None = None,
        python_tool: tuple[str, str] | None = None,
    ):
        self.url = url
        self.editor_pid = editor_pid
        self.python_tool = python_tool
        self.timeout_connect = timeout_connect
        self.timeout_read = timeout_read
        self._reachable: bool | None = None
        self._call_lock = asyncio.Lock()
        self.catalog = ToolCatalog(self)

    async def _handle_notification(self, message: Any) -> None:
        if isinstance(message, types.ServerNotification) and isinstance(
            message.root, types.ToolListChangedNotification
        ):
            self.catalog.invalidate()

    @property
    def connected(self) -> bool:
        return self._reachable is True

    async def _open_session(self):
        """Context manager that yields a ready ClientSession."""

        @asynccontextmanager
        async def session_context():
            async with create_editor_http_client(
                self.url, httpx.Timeout(self.timeout_read, connect=self.timeout_connect)
            ) as http_client:
                async with streamable_http_client(
                    self.url, http_client=http_client, terminate_on_close=False
                ) as (reader, writer, _):
                    async with ClientSession(
                        reader, writer,
                        read_timeout_seconds=timedelta(seconds=self.timeout_read),
                        message_handler=self._handle_notification,
                    ) as session:
                        await session.initialize()
                        yield session

        return session_context()

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request_started = False
        try:
            async with self._call_lock:
                async with await self._open_session() as session:
                    request_started = True
                    try:
                        result = await session.call_tool(
                            name,
                            arguments or {},
                            read_timeout_seconds=timedelta(seconds=self.timeout_read),
                        )
                    except McpError as exc:
                        if exc.error.code not in (-32601, -32602):
                            raise
                        self._reachable = True
                        self.catalog.invalidate()
                        return {"success": False, "content": [], "error": str(exc), "code": "tool_rejected"}
                    self._reachable = True
                    content = [_serialize_content_item(item) for item in result.content]
                    if result.isError:
                        self.catalog.invalidate()
                        error_msg = ""
                        for item in result.content:
                            if hasattr(item, "text"):
                                error_msg += getattr(item, "text", "")
                        return {"success": False, "content": content, "error": error_msg or "Tool returned error"}
                    return {
                        "success": True, "content": content, "error": None,
                        "structuredContent": result.structuredContent,
                    }
        except Exception as exc:
            logger.warning("call_tool %s failed: %s", name, exc)
            self._reachable = False
            self.catalog.invalidate()
            code = "execution_unknown" if request_started else "connection_failed"
            return {"success": False, "content": [], "error": str(exc), "code": code}

    async def list_tools(self, *, strict: bool = False) -> list[dict[str, Any]]:
        try:
            async with await self._open_session() as session:
                page = await session.list_tools()
                tools = list(page.tools)
                seen_cursors: set[str] = set()
                while page.nextCursor:
                    if page.nextCursor in seen_cursors:
                        raise ValueError("tools/list returned a repeated cursor")
                    seen_cursors.add(page.nextCursor)
                    page = await session.list_tools(
                        params=types.PaginatedRequestParams(cursor=page.nextCursor)
                    )
                    tools.extend(page.tools)
                self._reachable = True
                return [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]
        except Exception as exc:
            logger.warning("list_tools failed: %s", exc)
            self._reachable = False
            if strict:
                raise
            return []

    async def health_check(self) -> bool:
        try:
            async with await self._open_session() as session:
                await asyncio.wait_for(session.list_tools(), timeout=5.0)
                self._reachable = True
                return True
        except Exception:
            self._reachable = False
            return False

    @staticmethod
    async def probe_endpoint(url: str, timeout: float = 3.0) -> bool:
        """Quick HTTP probe without establishing a full MCP session."""
        try:
            async with create_editor_http_client(url, httpx.Timeout(timeout)) as client:
                resp = await client.post(
                    url,
                    json={
                        "jsonrpc": "2.0",
                        "method": "initialize",
                        "id": 1,
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "unrealhub-probe", "version": "0.1.0"},
                        },
                    },
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                    },
                )
                return resp.status_code in (200, 201, 202)
        except Exception:
            return False
