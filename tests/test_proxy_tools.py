"""Test the helper functions in proxy_tools (format and offline logic)."""
from unittest.mock import MagicMock, AsyncMock, patch

import pytest

from unrealhub.state import InstanceState, StateStore
from unrealhub.ue_client import UEMCPClient


def _make_proxy_module():
    """Import register_proxy_tools and construct its internal helpers for testing."""
    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("test")

    store = MagicMock(spec=StateStore)
    store.list_instances_summary.return_value = "  A:8422: online *"
    store.get_active_instance.return_value = None

    get_client = MagicMock(return_value=(None, None))

    from unrealhub.tools.proxy_tools import register_proxy_tools
    register_proxy_tools(mcp, lambda: store, get_client)

    return mcp, store, get_client


def _make_online_proxy():
    """Create proxy tools with a mocked online UE instance."""
    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("test")

    active = InstanceState(key="A:8422", port=8422, status="online",
                           url="http://localhost:8422/mcp", pid=1234, project_path="/test")

    store = MagicMock(spec=StateStore)
    store.get_active_instance.return_value = active

    mock_client = UEMCPClient(active.url, editor_pid=active.pid)
    mock_client.call_tool = AsyncMock()
    mock_client.list_tools = AsyncMock(return_value=[
        {"name": name, "inputSchema": {}}
        for name in ("test_tool", "some_tool", "bad_tool", "img_tool", "slow_tool", "any_tool",
                     "ok_tool", "get_dispatch", "call_dispatch_tool")
    ] + [{"name": "run_python_script", "inputSchema": {
        "properties": {"script": {"type": "string"}}, "required": ["script"],
    }}])
    get_client = MagicMock(return_value=(active, mock_client))

    from unrealhub.tools.proxy_tools import register_proxy_tools
    register_proxy_tools(mcp, lambda: store, get_client)

    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
    return tools, mock_client, store


class TestRegisteredTools:
    def test_expected_tools_registered(self, tmp_home):
        mcp, store, get_client = _make_proxy_module()
        tool_names = {t.name for t in mcp._tool_manager.list_tools()}
        assert tool_names == {"ue_status", "ue_list_domains", "ue_list_tools", "ue_call", "ue_run_python", "ue_capabilities"}

    def test_removed_tools_not_present(self, tmp_home):
        mcp, store, get_client = _make_proxy_module()
        tool_names = {t.name for t in mcp._tool_manager.list_tools()}
        for removed in ["ue_test_state", "ue_get_project_dir", "ue_get_dispatch", "ue_call_dispatch"]:
            assert removed not in tool_names


class TestUeCall:
    @pytest.mark.asyncio
    async def test_none_arguments(self, tmp_home):
        """arguments=None should be treated as empty dict."""
        tools, mock_client, store = _make_online_proxy()
        mock_client.call_tool = AsyncMock(return_value={
            "success": True,
            "content": [{"type": "text", "text": "ok"}],
            "error": None,
        })
        result = await tools["ue_call"]("test_tool", None)
        assert "ok" in result
        mock_client.call_tool.assert_called_once_with("test_tool", {})

    @pytest.mark.asyncio
    async def test_direct_call(self, tmp_home):
        """ue_call without domain calls tool directly."""
        tools, mock_client, store = _make_online_proxy()
        mock_client.call_tool = AsyncMock(return_value={
            "success": True,
            "content": [{"type": "text", "text": "direct result"}],
            "error": None,
        })
        result = await tools["ue_call"]("some_tool", {"key": "val"})
        assert "direct result" in result
        mock_client.call_tool.assert_called_once_with("some_tool", {"key": "val"})

    @pytest.mark.asyncio
    async def test_dispatch_call(self, tmp_home):
        """ue_call with domain routes through call_dispatch_tool."""
        tools, mock_client, store = _make_online_proxy()
        mock_client.call_tool = AsyncMock(return_value={
            "success": True,
            "content": [{"type": "text", "text": "dispatch result"}],
            "error": None,
        })
        result = await tools["ue_call"]("get_actors", {"class": "Static"}, "level")
        assert "dispatch result" in result
        mock_client.call_tool.assert_called_once_with(
            "call_dispatch_tool",
            {
                "domain": "level",
                "tool_name": "get_actors",
                "arguments": '{"class": "Static"}',
            },
        )

    @pytest.mark.asyncio
    async def test_dispatch_records_domain_tool_name(self, tmp_home):
        """Tool call history should record domain/tool_name for dispatch calls."""
        tools, mock_client, store = _make_online_proxy()
        mock_client.call_tool = AsyncMock(return_value={
            "success": True,
            "content": [{"type": "text", "text": "ok"}],
            "error": None,
        })
        await tools["ue_call"]("spawn", None, "level")
        store.record_tool_call.assert_called_once()
        call_args = store.record_tool_call.call_args
        assert call_args[0][1] == "level/spawn"


class TestUeListTools:
    @pytest.mark.asyncio
    @patch("unrealhub.utils.process.is_process_alive", return_value=True)
    async def test_native_server_without_dispatch_shows_direct_tools(self, _mock_alive, tmp_home):
        tools, mock_client, store = _make_online_proxy()
        mock_client.call_tool = AsyncMock(return_value={
            "success": False,
            "content": [],
            "error": "Unknown tool: get_dispatch",
        })
        mock_client.list_tools = AsyncMock(return_value=[
            {"name": "get_actors", "description": "List actors", "inputSchema": {}},
        ])

        result = await tools["ue_list_domains"]()

        assert "Direct MCP tools" in result
        mock_client.call_tool.assert_not_awaited()
        assert "get_actors" in result
        mock_client.list_tools.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_list_mcp_tools(self, tmp_home):
        """ue_list_tools() without domain lists MCP-level tools."""
        tools, mock_client, store = _make_online_proxy()
        mock_client.list_tools = AsyncMock(return_value=[
            {"name": "run_python_script", "description": "Run Python", "inputSchema": {"properties": {}}},
        ])
        result = await tools["ue_list_tools"]()
        assert "run_python_script" in result

    @pytest.mark.asyncio
    async def test_list_domain_tools(self, tmp_home):
        """ue_list_tools(domain='level') queries dispatch system."""
        tools, mock_client, store = _make_online_proxy()
        mock_client.call_tool = AsyncMock(return_value={
            "success": True,
            "content": [{"type": "text", "text": "level domain: get_actors, spawn_actor"}],
            "error": None,
        })
        result = await tools["ue_list_tools"]("level")
        assert "level domain" in result
        mock_client.call_tool.assert_called_once_with("get_dispatch", {"domain": "level"})


class TestProxyFormatting:
    @pytest.mark.asyncio
    async def test_format_success_text(self, tmp_home):
        tools, mock_client, store = _make_online_proxy()
        mock_client.call_tool = AsyncMock(return_value={
            "success": True,
            "content": [{"type": "text", "text": "hello world"}],
            "error": None,
        })
        result = await tools["ue_call"]("some_tool", {})
        assert "hello world" in result

    @pytest.mark.asyncio
    @patch("unrealhub.utils.process.is_process_alive", return_value=True)
    async def test_format_error(self, _mock_alive, tmp_home):
        tools, mock_client, store = _make_online_proxy()
        mock_client.call_tool = AsyncMock(return_value={
            "success": False,
            "content": [],
            "error": "Something broke",
        })
        result = await tools["ue_call"]("bad_tool", {})
        assert "Something broke" in result

    @pytest.mark.asyncio
    async def test_format_image(self, tmp_home):
        tools, mock_client, store = _make_online_proxy()
        mock_client.call_tool = AsyncMock(return_value={
            "success": True,
            "content": [{"type": "image", "mimeType": "image/png", "data": "abc123"}],
            "error": None,
        })
        result = await tools["ue_call"]("img_tool", {})
        assert "Image" in result
        assert "image/png" in result

    @pytest.mark.asyncio
    async def test_offline_message(self, tmp_home):
        mcp, store, get_client = _make_proxy_module()
        tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
        result = await tools["ue_call"]("any", {})
        assert "no active" in result.lower() or "online" in result.lower()


class TestCrashGuard:
    @pytest.mark.asyncio
    @patch("unrealhub.utils.process.is_process_alive", return_value=False)
    async def test_ue_call_detects_crash(self, _mock_alive, tmp_home):
        """When PID dies during ue_call, crash message is returned immediately."""
        tools, mock_client, store = _make_online_proxy()

        async def _slow_call(*a, **kw):
            import asyncio
            await asyncio.sleep(10)
            return {"success": True, "content": [], "error": None}

        mock_client.call_tool = _slow_call
        result = await tools["ue_call"]("slow_tool", {})
        assert "CRASHED" in result
        assert "PID 1234" in result
        store.update_status.assert_called_once_with("A:8422", "offline")
        store.increment_crash_count.assert_called_once_with("A:8422")

    @pytest.mark.asyncio
    @patch("unrealhub.utils.process.is_process_alive", return_value=False)
    async def test_ue_run_python_detects_crash(self, _mock_alive, tmp_home):
        """When PID dies during ue_run_python, crash message is returned."""
        tools, mock_client, store = _make_online_proxy()

        async def _slow_call(*a, **kw):
            import asyncio
            await asyncio.sleep(10)
            return {"success": True, "content": [], "error": None}

        mock_client.call_tool = _slow_call
        result = await tools["ue_run_python"]("print(1)")
        assert "CRASHED" in result

    @pytest.mark.asyncio
    @patch("unrealhub.utils.process.is_process_alive", return_value=False)
    async def test_ue_list_tools_detects_crash(self, _mock_alive, tmp_home):
        """When PID dies during ue_list_tools, crash message is returned."""
        tools, mock_client, store = _make_online_proxy()

        async def _slow_list(*a, **kw):
            import asyncio
            await asyncio.sleep(10)
            return []

        mock_client.list_tools = _slow_list
        result = await tools["ue_list_tools"]()
        assert "CRASHED" in result

    @pytest.mark.asyncio
    @patch("unrealhub.utils.process.is_process_alive", return_value=False)
    async def test_fallback_upgrades_error_to_crash(self, _mock_alive, tmp_home):
        """A fast connection error + dead PID is upgraded to crash notification."""
        tools, mock_client, store = _make_online_proxy()
        mock_client.call_tool = AsyncMock(return_value={
            "success": False,
            "content": [],
            "error": "Connection refused",
        })
        result = await tools["ue_call"]("any_tool", {})
        assert "CRASHED" in result

    @pytest.mark.asyncio
    @patch("unrealhub.utils.process.is_process_alive", return_value=True)
    async def test_no_false_crash_when_pid_alive(self, _mock_alive, tmp_home):
        """Successful calls with alive PID should not trigger crash guard."""
        tools, mock_client, store = _make_online_proxy()
        mock_client.call_tool = AsyncMock(return_value={
            "success": True,
            "content": [{"type": "text", "text": "all good"}],
            "error": None,
        })
        result = await tools["ue_call"]("ok_tool", {})
        assert "all good" in result
        assert "CRASHED" not in result

PYTHON_SCOPE = "editor_toolset.python_scripting.PythonScriptingTools"
SCENE_SCOPE = "editor_toolset.toolsets.scene.SceneTools"


class NativeEditor:
    def __init__(self, client, *, plural=False):
        self.plural = plural
        self.scopes = {SCENE_SCOPE: "find_actors", PYTHON_SCOPE: "execute_python"}
        self.calls = []
        self.fail = False
        client.list_tools = self.list_tools
        client.call_tool = self.call_tool

    async def list_tools(self, *, strict=False):
        if self.fail:
            raise ConnectionError("editor not reachable")
        tools = [{"name": "list_toolsets"}, {"name": "call_tool"}]
        if self.plural:
            return tools + [{"name": "describe_toolsets", "inputSchema": {"properties": {
                "toolset_names": {"type": "array"}, "include_schemas": {"type": "boolean"},
            }}}]
        return tools + [{"name": "describe_toolset"}]

    async def call_tool(self, name, args):
        import json

        self.calls.append((name, args))
        if name == "list_toolsets":
            if self.plural:
                return {"success": True, "structuredContent": {"toolsets": list(self.scopes)}}
            text = "\n".join(f"- {scope}: editor tools" for scope in self.scopes)
        elif name in {"describe_toolset", "describe_toolsets"}:
            if self.plural:
                assert args["include_schemas"] is True
                scope, = args["toolset_names"]
            else:
                scope = args["toolset_name"]
            tool = self.scopes[scope]
            schema = {"type": "object", "properties": {}, "additionalProperties": False}
            if tool == "execute_python":
                script = {"type": "string"}
                if self.plural:
                    script = {"title": "CodeBlock", "type": "object", "properties": {
                        "content": {"type": "string"},
                        "language": {"type": "string", "enum": ["Unspecified", "Python"]},
                    }}
                schema.update(properties={"script": script}, required=["script"])
            description = {"name": scope, "tools": [{"name": f"{scope}.{tool}", "inputSchema": schema}]}
            text = json.dumps({"toolsets": {scope: description}} if self.plural else description)
        else:
            assert name == "call_tool"
            assert self.scopes[args["toolset_name"]] == args["tool_name"]
            text = json.dumps({"returnValue": 42}) if args["tool_name"] == "execute_python" else "actors"
        return {"success": True, "content": [{"type": "text", "text": text}], "error": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("plural", [False, True])
@patch("unrealhub.utils.process.is_process_alive", return_value=True)
async def test_dynamic_native_discovery(_alive, plural, tmp_home):
    import json

    tools, client, _ = _make_online_proxy()
    editor = NativeEditor(client, plural=plural)
    listing = json.loads(await tools["ue_list_tools"]())
    assert listing["toolsets"] == [SCENE_SCOPE, PYTHON_SCOPE]
    assert not any(name.startswith("describe") for name, _ in editor.calls)

    listing = json.loads(await tools["ue_list_tools"](toolset=SCENE_SCOPE))
    assert listing["tools"][0]["inputSchema"]["additionalProperties"] is False
    qualified_name = f"{SCENE_SCOPE}.find_actors"
    assert await tools["ue_call"](qualified_name) == "actors"
    assert editor.calls[-1] == ("call_tool", {
        "toolset_name": SCENE_SCOPE, "tool_name": "find_actors", "arguments": {},
    })
    capability, = (await tools["ue_capabilities"]())["capabilities"]
    assert capability["status"] == "available"
    assert await tools["ue_run_python"]("result = 42") == "42"
    script = "result = 42\n\nlocals().get('result')"
    expected_script = {"content": script, "language": "Python"} if plural else script
    assert editor.calls[-1] == ("call_tool", {
        "toolset_name": PYTHON_SCOPE, "tool_name": "execute_python",
        "arguments": {"script": expected_script},
    })

    del editor.scopes[SCENE_SCOPE]
    del editor.scopes[PYTHON_SCOPE]
    new_scope = "project.tools.Assets"
    editor.scopes[new_scope] = "list_assets"
    assert await tools["ue_call"](f"{new_scope}.list_assets") == "actors"
    assert "tool_unavailable" in await tools["ue_call"](qualified_name)
    assert "capability_unavailable" in await tools["ue_run_python"]("result = 42")
    editor.scopes[PYTHON_SCOPE] = "execute_python"
    assert (await tools["ue_capabilities"](refresh=True))["capabilities"][0]["status"] == "available"

    editor.fail = True
    report = await tools["ue_capabilities"](refresh=True)
    assert report["capabilities"][0]["status"] == "unknown"
    assert report["last_catalog_at"]
    assert "capability_unknown" in await tools["ue_run_python"]("result = 42")


@pytest.mark.asyncio
@patch("unrealhub.utils.process.is_process_alive", return_value=True)
async def test_flat_native_python_and_timeout_without_replay(_alive, tmp_home):
    tools, client, _ = _make_online_proxy()
    name = f"{PYTHON_SCOPE}.execute_python"
    client.list_tools.return_value = [{"name": name, "inputSchema": {
        "type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"],
    }}]
    client.call_tool.return_value = {
        "success": False, "content": [], "error": "timed out", "code": "execution_unknown",
    }
    assert "execution_unknown" in await tools["ue_run_python"]("result = 42")
    client.call_tool.assert_awaited_once_with(name, {"code": "result = 42\n\nlocals().get('result')"})


@pytest.mark.asyncio
@patch("unrealhub.utils.process.is_process_alive", return_value=True)
async def test_remote_python_preserves_script(_alive, tmp_home):
    tools, client, _ = _make_online_proxy()
    client.call_tool.return_value = {"success": True, "content": [{"type": "text", "text": "42"}]}
    assert await tools["ue_run_python"]("result = 42") == "42"
    client.call_tool.assert_awaited_once_with("run_python_script", {"script": "result = 42"})


@pytest.mark.asyncio
@patch("unrealhub.utils.process.is_process_alive", return_value=True)
async def test_project_python_binding_obeys_schema_after_ttl(_alive, tmp_home):
    tools, client, _ = _make_online_proxy()
    name = "project.Scripts.run_editor_python"
    client.python_tool = (name, "source")
    schema = {"type": "object", "properties": {"source": {"type": "string"}}, "required": ["source"]}
    client.list_tools.return_value = [{"name": name, "inputSchema": schema}]
    client.call_tool.return_value = {"success": True, "content": [{"type": "text", "text": "42"}]}
    capability, = (await tools["ue_capabilities"]())["capabilities"]
    assert capability["provider"] == "project"
    assert await tools["ue_run_python"]("result = 42") == "42"
    client.call_tool.assert_awaited_once_with(name, {"source": "result = 42"})

    client.catalog.ttl = 0
    client.list_tools.return_value = [{"name": name, "inputSchema": {**schema, "required": ["source", "other"]}}]
    assert "capability_unavailable" in await tools["ue_run_python"]("result = 42")
    assert client.call_tool.await_count == 1


@pytest.mark.asyncio
@patch("unrealhub.utils.process.is_process_alive", return_value=True)
async def test_remote_tools_registered_on_native_mcp(_alive, tmp_home):
    tools, client, _ = _make_online_proxy()
    prefix = "remotemcp."
    client.list_tools.return_value = [
        {"name": prefix + "get_dispatch"},
        {"name": prefix + "call_dispatch_tool", "inputSchema": {"properties": {
            "arguments": {"anyOf": [{"type": "object"}, {"type": "null"}]},
        }}},
        {"name": prefix + "run_python_script", "inputSchema": {"properties": {
            "script": {"type": "string"},
        }}},
    ]
    client.call_tool.return_value = {"success": True, "content": [{"type": "text", "text": "ok"}]}
    assert await tools["ue_list_domains"]() == "ok"
    client.call_tool.assert_awaited_with(prefix + "get_dispatch", {"domain": ""})
    assert await tools["ue_list_tools"](domain="level") == "ok"
    client.call_tool.assert_awaited_with(prefix + "get_dispatch", {"domain": "level"})
    assert await tools["ue_call"]("find_actors", {"limit": 2}, "level") == "ok"
    client.call_tool.assert_awaited_with(prefix + "call_dispatch_tool", {
        "domain": "level", "tool_name": "find_actors", "arguments": {"limit": 2},
    })
    capability, = (await tools["ue_capabilities"]())["capabilities"]
    assert capability["tool"] == prefix + "run_python_script"
    assert await tools["ue_run_python"]("result = 42") == "ok"
    client.call_tool.assert_awaited_with(prefix + "run_python_script", {"script": "result = 42"})
