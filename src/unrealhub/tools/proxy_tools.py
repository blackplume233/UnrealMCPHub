import asyncio
import json
import logging
import time
from typing import Any

from mcp.server.fastmcp import FastMCP
from unrealhub.tool_catalog import CatalogError, dispatch_arguments
from unrealhub.utils.process import find_unreal_editor_processes, is_process_alive

logger = logging.getLogger(__name__)


def register_proxy_tools(mcp: FastMCP, get_state, get_connection) -> None:

    def _offline_message(active) -> str:
        state = get_state()
        summary = state.list_instances_summary()
        if active and active.status == "offline" and active.crash_count > 0:
            return (
                f"UE instance '{active.key}' is OFFLINE (crashed x{active.crash_count}).\n"
                f"Use get_log(source='crash') for details, or launch_editor(action='restart') to restart.\n"
                f"\n{summary}"
            )
        return (
            f"No active UE instance online.\n"
            f"Use launch_editor() to start the editor, or discover_instances() to find running ones.\n"
            f"\n{summary}"
        )

    def _format_tool_result(result: dict[str, Any]) -> str:
        if not result.get("success", False):
            code = result.get("code", "tool_rejected")
            return f"[UE Tool Error] {code}: {result.get('error', 'Unknown error')}"

        content = result.get("content")
        if not isinstance(content, list):
            return str(content) if content is not None else "(empty result)"

        if not content and result.get("structuredContent") is not None:
            return json.dumps(result["structuredContent"], ensure_ascii=False)

        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                parts.append(str(item))
                continue
            ctype = item.get("type", "")
            if ctype == "text":
                parts.append(item.get("text", ""))
            elif ctype == "image":
                mime = item.get("mimeType") or item.get("mime_type", "unknown")
                data = item.get("data")
                if isinstance(data, str):
                    size = len(data)
                    parts.append(f"[Image: {mime}, {size} chars base64]")
                else:
                    parts.append(f"[Image: {mime}]")
            else:
                if "repr" in item:
                    parts.append(item["repr"])
                elif "text" in item:
                    parts.append(item["text"])
                else:
                    parts.append(str(item))

        return "\n".join(parts) if parts else "(empty result)"

    class _UECrashed(Exception):
        """Raised by *_with_crash_guard* when the UE process dies mid-call."""

    def _refresh_pid_if_stale(state, active) -> int | None:
        """Refresh a stale tracked PID from currently running editor processes.

        Hub state can retain an old PID after restart while the MCP endpoint is
        already serving from a new editor process. If we trust the stale PID,
        crash-guard logic will immediately produce a false crash.
        """
        if not active or not active.project_path:
            return active.pid if active else None
        if active.pid and is_process_alive(active.pid):
            return active.pid

        project_norm = active.project_path.replace("\\", "/").lower()
        for proc in find_unreal_editor_processes():
            proc_path = (proc.get("project_path") or "").replace("\\", "/").lower()
            if proc_path != project_norm:
                continue
            new_pid = proc["pid"]
            state.update_status(active.key, active.status, pid=new_pid)
            active.pid = new_pid
            logger.info(
                "Refreshed stale PID for %s: %s -> %s",
                active.key, active.pid, new_pid,
            )
            return new_pid
        return active.pid

    async def _with_crash_guard(coro, pid: int | None):  # noqa: ANN001
        """Race *coro* against a PID-alive monitor.

        Returns the coroutine's result on success.
        Raises ``_UECrashed`` if the UE process (identified by *pid*)
        dies while the call is still in flight.
        """
        if pid is None:
            return await coro

        from unrealhub.utils.process import is_process_alive

        async def _watch_pid():
            while is_process_alive(pid):
                await asyncio.sleep(0.5)

        call_task = asyncio.create_task(coro)
        pid_task = asyncio.create_task(_watch_pid())

        done, pending = await asyncio.wait(
            {call_task, pid_task},
            return_when=asyncio.FIRST_COMPLETED,
        )

        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=2.0)

        if call_task in done:
            return call_task.result()

        raise _UECrashed()

    def _handle_crash(state, active, client) -> None:
        """Mark the instance as offline (crashed) and invalidate the client."""
        if active and active.status == "online":
            state.update_status(active.key, "offline")
            state.increment_crash_count(active.key)
            logger.warning(
                "UE instance '%s' (PID %s) crashed during tool call",
                active.key,
                active.pid,
            )
        if client:
            client._reachable = False
            client.catalog.invalidate()

    def _crash_message(active) -> str:
        pid_info = f" (PID {active.pid})" if active and active.pid else ""
        inst_key = active.key if active else "unknown"
        return (
            f"[UE CRASHED] Instance '{inst_key}'{pid_info} crashed during tool execution.\n"
            f"Use get_log(source='crash') for crash details, "
            f"or launch_editor(action='restart') to restart."
        )

    def _check_crash_fallback(failed: bool, state, active, client) -> str | None:
        """After a failed call, check whether UE actually crashed (PID dead)."""
        if not failed or not active or not active.pid:
            return None
        from unrealhub.utils.process import is_process_alive

        if not is_process_alive(active.pid):
            _handle_crash(state, active, client)
            return _crash_message(active)
        return None

    @mcp.tool()
    async def ue_status() -> str:
        """Get the status of the current active UE instance.
        Shows: online/offline/crashed, PID, port, project path."""
        state = get_state()
        active, _ = get_connection()
        if not active:
            return "No active instance.\n" + (
                state.list_instances_summary() or "No instances registered. Run discover_instances()."
            )

        lines = [
            f"Active instance: {active.key}",
            f"Status: {active.status}",
            f"URL: {active.url}",
            f"PID: {active.pid or 'unknown'}",
            f"Project: {active.project_path or 'unknown'}",
            f"Crashes: {active.crash_count}",
            f"Last seen: {active.last_seen}",
        ]
        return "\n".join(lines)

    async def _with_editor(operation, *, execution: bool = False):
        state = get_state()
        active, client = get_connection()
        if not client:
            return {"code": "editor_offline", "error": _offline_message(active)}

        pid = _refresh_pid_if_stale(state, active)
        if pid != client.editor_pid:
            client.catalog.invalidate()
        try:
            return await _with_crash_guard(operation(active, client), pid)
        except _UECrashed:
            _handle_crash(state, active, client)
            message = _crash_message(active)
            return {"code": "execution_unknown" if execution else "editor_crashed", "error": message}
        except CatalogError as exc:
            crash = _check_crash_fallback(True, state, active, client)
            snapshot = client.catalog.snapshot
            return {
                "code": "editor_crashed" if crash else "capability_unknown",
                "error": crash or str(exc),
                "last_catalog_at": snapshot.refreshed_at_iso if snapshot else None,
            }

    def _display(value) -> str:
        if isinstance(value, str):
            return value
        if "error" in value:
            return f"[{value['code']}] {value['error']}"
        return json.dumps(value, ensure_ascii=False, indent=2)

    async def _invoke(active, client, name, arguments, *, log_name=None, native_python=False):
        start = time.monotonic()
        result = await client.call_tool(name, arguments)
        state = get_state()
        state.record_tool_call(active.key, log_name or name, result["success"],
                               (time.monotonic() - start) * 1000)
        crash = _check_crash_fallback(not result["success"], state, active, client)
        if crash:
            return {"code": "execution_unknown", "error": crash}
        formatted = _format_tool_result(result)
        if native_python and result["success"]:
            payload = result.get("structuredContent")
            if payload is None:
                try:
                    payload = json.loads(formatted)
                except ValueError:
                    return formatted
            if isinstance(payload, dict) and set(payload) == {"returnValue"}:
                value = payload["returnValue"]
                return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return formatted

    @mcp.tool()
    async def ue_list_domains() -> str:
        """List RemoteMCP domains or the current native Unreal MCP toolsets."""
        async def list_domains(active, client):
            catalog = await client.catalog.current()
            discovery = catalog.remote_tool("get_dispatch")
            if discovery:
                result = await client.call_tool(discovery["name"], {"domain": ""})
                formatted = _format_tool_result(result)
                if catalog.toolsets and result["success"]:
                    formatted += "\n\nNative toolsets:\n" + "\n".join(catalog.toolsets)
                return formatted
            if catalog.toolsets:
                return {"toolsets": catalog.toolsets}
            return "Direct MCP tools:\n" + "\n".join(sorted(catalog.tools))

        return _display(await _with_editor(list_domains))

    @mcp.tool()
    async def ue_list_tools(domain: str = "", refresh: bool = False, toolset: str = "") -> str:
        """List live MCP tools with their schemas and any native toolsets.

        Specify toolset to expand a native group, or domain for a RemoteMCP group.
        Set refresh to re-read the editor's directory and discard cached descriptions.
        """
        async def list_tools(active, client):
            catalog = await client.catalog.current(refresh=refresh)
            discovery = catalog.remote_tool("get_dispatch")
            if domain and not toolset and domain not in catalog.toolsets and discovery:
                result = await client.call_tool(discovery["name"], {"domain": domain})
                return _format_tool_result(result)
            scope = toolset or domain
            if scope in catalog.toolsets:
                tools = await client.catalog.describe(catalog, scope)
            elif scope:
                tools = {name: tool for name, tool in catalog.tools.items()
                         if name.startswith(f"{scope}.")}
                if not tools:
                    return {"code": "toolset_unavailable", "error": f"Unknown toolset: {scope}"}
            else:
                tools = catalog.tools
            return {"instance": active.key, "tools": list(tools.values()), "toolsets": catalog.toolsets}

        return _display(await _with_editor(list_tools))

    @mcp.tool()
    async def ue_call(
        tool_name: str, arguments: dict[str, Any] | None = None, domain: str = ""
    ) -> str:
        """Call a discovered UE MCP tool by name, including qualified native tool names.

        The domain argument also supports the existing RemoteMCP domain dispatch.
        """
        args = arguments or {}

        async def call(active, client):
            previous = client.catalog.snapshot
            catalog = await client.catalog.current()
            binding = await client.catalog.resolve(catalog, tool_name, domain)
            dispatch = catalog.remote_tool("call_dispatch_tool") if domain else None
            if binding is None and not dispatch and catalog is previous:
                catalog = await client.catalog.current(refresh=True)
                binding = await client.catalog.resolve(catalog, tool_name, domain)
                dispatch = catalog.remote_tool("call_dispatch_tool") if domain else None
            if binding is None and dispatch and domain not in catalog.toolsets:
                schema = dispatch.get("inputSchema", {}).get("properties", {}).get("arguments", {})
                variants = [schema, *schema.get("anyOf", []), *schema.get("oneOf", [])]
                payload = args if any(value.get("type") == "object" for value in variants) else json.dumps(args)
                return await _invoke(active, client, dispatch["name"], {
                    "domain": domain, "tool_name": tool_name, "arguments": payload,
                }, log_name=f"{domain}/{tool_name}")
            if binding is None:
                return {"code": "tool_unavailable", "error": f"Tool '{tool_name}' is absent from the editor directory. Use ue_list_tools()."}
            name, scoped = binding
            if scoped:
                return await _invoke(active, client, name, dispatch_arguments(scoped, args),
                                     log_name=scoped["name"])
            return await _invoke(active, client, name, args)

        return _display(await _with_editor(call, execution=True))

    @mcp.tool()
    async def ue_capabilities(refresh: bool = False) -> dict[str, Any]:
        """Report Hub capabilities mapped to tools in the current editor."""
        async def capabilities(active, client):
            catalog = await client.catalog.current(refresh=refresh)
            binding = await client.catalog.python_binding(catalog)
            entry = {"id": "python.execute", "version": 1, "status": "unavailable"}
            if binding:
                tool, parameter, provider, script_format = binding
                entry.update(status="available", tool=tool["name"], script_parameter=parameter,
                             provider=provider, script_format=script_format)
                if provider == "native":
                    entry["limits"] = ["Uses native editor Python validation and access settings",
                                       "print output is written to LogPython"]
            return {"instance": active.key, "catalog_at": catalog.refreshed_at_iso, "capabilities": [entry]}

        result = await _with_editor(capabilities)
        if "error" in result:
            result["capabilities"] = [{"id": "python.execute", "version": 1, "status": "unknown"}]
        return result

    @mcp.tool()
    async def ue_run_python(script: str) -> str:
        """Execute Python in the active editor and return the script's result variable.

        Use ue_capabilities() to check the binding. Assign a serializable value to
        result to return it to the caller. Native Python sends print output to
        LogPython and requires top-level imports. After execution_unknown,
        inspect the editor before repeating a script that changes assets.
        """
        async def run_python(active, client):
            previous = client.catalog.snapshot
            catalog = await client.catalog.current()
            binding = await client.catalog.python_binding(catalog)
            if binding is None and catalog is previous:
                catalog = await client.catalog.current(refresh=True)
                binding = await client.catalog.python_binding(catalog)
            if binding is None:
                return {"code": "capability_unavailable",
                        "error": "The editor has no compatible Python tool. Use ue_list_tools() to find available operations."}

            tool, parameter, provider, script_format = binding
            name = tool["name"]
            code = f"{script}\n\nlocals().get('result')" if provider == "native" else script
            args = {parameter: {"content": code, "language": "Python"}
                    if script_format == "code_block" else code}
            if "toolset" in tool:
                return await _invoke(active, client, "call_tool", dispatch_arguments(tool, args),
                                     log_name=name, native_python=provider == "native")
            return await _invoke(active, client, name, args, native_python=provider == "native")

        return _display(await _with_editor(run_python, execution=True))
