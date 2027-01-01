"""Optional official MCP SDK adapter with stdio and Streamable HTTP transports."""

from __future__ import annotations

import json
from collections.abc import Collection
from functools import partial
from typing import Any

try:
    import anyio
    from mcp import types
    from mcp.server.fastmcp import FastMCP
except ImportError as exc:
    raise ImportError(
        "MCP server export requires the 'mcp' extra: pip install hakiapi[mcp]"
    ) from exc

from ..core.exceptions import HakiAPIError
from .tools import ToolRegistry


class ClientMCPServer(FastMCP):
    """FastMCP transport/lifecycle with HakiAPI's schemas and bound dispatch.

    The caller retains ownership of its client. Upstream API authentication is
    separate from MCP server authentication (native FastMCP options).
    """

    def __init__(
        self,
        client: Any,
        name: str | None = None,
        *,
        include: Collection[str] | None = None,
        exclude: Collection[str] = (),
        max_items: int = 1000,
        **server_options: Any,
    ) -> None:
        self._haki_registry = ToolRegistry(
            client, include=include, exclude=exclude, max_items=max_items
        )
        super().__init__(name or type(client).__name__, **server_options)

    async def list_tools(self) -> list[types.Tool]:
        native = await super().list_tools()
        endpoints = self._haki_registry.endpoints
        if any(tool.name in endpoints for tool in native):
            raise ValueError("Native MCP tool duplicates a HakiAPI endpoint name")
        return [
            types.Tool(name=e.name, description=e.description, inputSchema=e.schema)
            for e in endpoints.values()
        ] + native

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name not in self._haki_registry.endpoints:
            return await super().call_tool(name, arguments)
        try:
            if self._haki_registry.endpoints[name].asynchronous:
                result = await self._haki_registry.acall(name, arguments)
            else:
                result = await anyio.to_thread.run_sync(
                    partial(self._haki_registry.call, name, arguments)
                )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(result))],
                structuredContent={"result": result},
            )
        except Exception as exc:
            # Never put upstream response bodies, URLs, credentials, or input
            # validation values into a remote model's error message.
            message = "API tool execution failed."
            if isinstance(exc, HakiAPIError) and exc.status_code is not None:
                message = f"API tool execution failed (HTTP {exc.status_code})."
            elif isinstance(exc, (ValueError, TypeError)):
                message = "Invalid tool arguments or unsupported result."
            return types.CallToolResult(
                isError=True, content=[types.TextContent(type="text", text=message)]
            )
