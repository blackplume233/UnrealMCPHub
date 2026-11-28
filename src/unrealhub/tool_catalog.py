import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


class CatalogError(Exception):
    """The current editor tool catalog could not be verified."""


@dataclass
class ToolCatalogSnapshot:
    tools: dict[str, dict[str, Any]]
    toolsets: list[str]
    refreshed_at: float
    refreshed_at_iso: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    descriptions: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)

    def remote_tool(self, name: str) -> dict[str, Any] | None:
        return self.tools.get(f"remotemcp.{name}") or self.tools.get(name)


def _payload(result: dict[str, Any]) -> Any:
    if not result["success"]:
        raise CatalogError(result.get("error") or "Discovery tool failed")
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and set(structured) == {"result"}:
        return structured["result"]
    if structured is not None:
        return structured
    text = "\n".join(item["text"] for item in result["content"] if item.get("type") == "text")
    try:
        return json.loads(text)
    except ValueError:
        return text


def _toolset_names(payload: Any) -> list[str]:
    if isinstance(payload, str):
        # UE 5.8 emits a Markdown list with one qualified name per line.
        names = re.findall(r"^[ \t]*-[ \t]+([\w.]+)[ \t]*:", payload, re.MULTILINE)
        if names or not payload.strip() or re.fullmatch(
            r"no toolsets(?: (?:are )?(?:available|registered|found))?\.?", payload.strip(), re.I
        ):
            return list(dict.fromkeys(names))
    if isinstance(payload, dict):
        payload = payload.get("toolsets")
    if isinstance(payload, list):
        names = [item.get("name") if isinstance(item, dict) else item for item in payload]
        if all(isinstance(name, str) and name for name in names):
            return list(dict.fromkeys(names))
    raise CatalogError("Unrecognized list_toolsets response")


def _scoped_tools(payload: Any, scope: str) -> dict[str, dict[str, Any]]:
    if isinstance(payload, dict) and "toolsets" in payload:
        groups = payload["toolsets"]
        if isinstance(groups, list):
            payload = next((group for group in groups if isinstance(group, dict)
                            and group.get("name", group.get("toolset_name")) == scope), None)
        elif isinstance(groups, dict):
            payload = groups.get(scope)
    if isinstance(payload, dict):
        payload = payload.get("tools")
    if not isinstance(payload, list):
        raise CatalogError(f"Unrecognized tool description for {scope}")
    tools = {}
    for tool in payload:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            raise CatalogError(f"Invalid tool description for {scope}")
        prefix = f"{scope}."
        short_name = tool["name"].removeprefix(prefix)
        qualified_name = f"{prefix}{short_name}"
        tools[qualified_name] = {**tool, "name": qualified_name,
                                 "toolset": scope, "upstream_name": short_name}
    return tools


class ToolCatalog:
    """The discovered tools of one editor connection, with lazy toolset schemas."""

    def __init__(self, client: Any, ttl: float = 15.0):
        self.client = client
        self.ttl = ttl
        self.snapshot: ToolCatalogSnapshot | None = None
        self._revision = 0
        self._snapshot_revision = -1
        self._lock = asyncio.Lock()

    def invalidate(self) -> None:
        self._revision += 1

    async def current(self, *, refresh: bool = False) -> ToolCatalogSnapshot:
        async with self._lock:
            snapshot = self.snapshot
            if (not refresh and snapshot and self._revision == self._snapshot_revision
                    and time.monotonic() - snapshot.refreshed_at < self.ttl):
                return snapshot
            revision = self._revision
            try:
                tools = {tool["name"]: tool for tool in await self.client.list_tools(strict=True)}
                toolsets = []
                if "list_toolsets" in tools and "call_tool" in tools:
                    toolsets = _toolset_names(_payload(await self.client.call_tool("list_toolsets", {})))
            except Exception as exc:
                self.invalidate()
                raise CatalogError(str(exc) or type(exc).__name__) from exc
            self.snapshot = ToolCatalogSnapshot(tools, toolsets, time.monotonic())
            self._snapshot_revision = revision
            return self.snapshot

    async def describe(self, snapshot: ToolCatalogSnapshot, scope: str) -> dict[str, dict[str, Any]]:
        async with self._lock:
            if scope in snapshot.descriptions:
                return snapshot.descriptions[scope]
            if "describe_toolset" in snapshot.tools:
                name, arguments = "describe_toolset", {"toolset_name": scope}
            elif "describe_toolsets" in snapshot.tools:
                name = "describe_toolsets"
                properties = snapshot.tools[name].get("inputSchema", {}).get("properties", {})
                parameter = next((p for p in ("toolset_names", "toolsets", "names") if p in properties),
                                 None)
                if not parameter:
                    raise CatalogError("Unrecognized describe_toolsets input schema")
                arguments = {parameter: [scope], "include_schemas": True}
            else:
                raise CatalogError("The editor did not advertise a toolset description tool")
            if "include_schemas" in snapshot.tools[name].get("inputSchema", {}).get("properties", {}):
                arguments["include_schemas"] = True
            tools = _scoped_tools(_payload(await self.client.call_tool(name, arguments)), scope)
            snapshot.descriptions[scope] = tools
            return tools

    async def resolve(self, snapshot: ToolCatalogSnapshot, name: str, scope: str):
        direct_name = f"{scope}.{name}" if scope and not name.startswith(f"{scope}.") else name
        if direct_name in snapshot.tools:
            return direct_name, None
        toolset = scope or name.rpartition(".")[0]
        if toolset not in snapshot.toolsets:
            return None
        tool = (await self.describe(snapshot, toolset)).get(direct_name)
        return ("call_tool", tool) if tool else None

    async def python_binding(self, snapshot: ToolCatalogSnapshot):
        if self.client.python_tool:
            name, parameter = self.client.python_tool
            route = await self.resolve(snapshot, name, "")
            if route:
                tool = route[1] or snapshot.tools[route[0]]
                if _script_parameter(tool, (parameter,)):
                    return tool, parameter, "project", "string"
            return None
        tool = snapshot.remote_tool("run_python_script")
        if tool and _script_parameter(tool, ("script",)) == "script":
            return tool, "script", "remote", "string"
        candidates = list(snapshot.tools.values())
        for scope in snapshot.toolsets:
            if scope.rsplit(".", 1)[-1] in {"PythonScriptingTools", "EditorToolset"}:
                candidates.extend((await self.describe(snapshot, scope)).values())
        for tool in candidates:
            parts = tool["name"].split(".")
            if len(parts) < 2 or parts[-2:] != ["PythonScriptingTools", "execute_python"]:
                continue
            parameter = _script_parameter(tool, ("script", "code", "python_script"))
            if parameter:
                return tool, parameter, "native", "string"
            schema = tool["inputSchema"] if "inputSchema" in tool else {}
            script = schema.get("properties", {}).get("script", {})
            fields = script.get("properties", {})
            if (script.get("type") == "object"
                    and fields.get("content", {}).get("type") == "string"
                    and "Python" in fields.get("language", {}).get("enum", [])
                    and set(schema.get("required", [])) <= {"script"}
                    and set(script.get("required", [])) <= {"content", "language"}):
                return tool, "script", "native", "code_block"
        return None


def _script_parameter(tool: dict[str, Any], names: tuple[str, ...]) -> str | None:
    schema = tool.get("inputSchema") or {}
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    matches = [name for name in names if properties.get(name, {}).get("type") == "string"
               and required <= {name}]
    return matches[0] if len(matches) == 1 else None


def dispatch_arguments(tool: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    return {"toolset_name": tool["toolset"], "tool_name": tool["upstream_name"], "arguments": arguments}
