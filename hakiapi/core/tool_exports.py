"""Dependency-free entry points for optional tool integrations."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from ..integrations.mcp import ClientMCPServer


class ToolExportMixin:
    """Export public endpoint methods without changing HTTP client behavior."""

    def as_openai_tools(
        self,
        *,
        include: Collection[str] | None = None,
        exclude: Collection[str] = (),
        api: Literal["responses", "chat_completions"] = "responses",
    ) -> list[dict[str, Any]]:
        """Generate OpenAI tool definitions. Requires ``hakiapi[ai]``."""
        from ..integrations.tools import ToolRegistry

        return ToolRegistry(self, include=include, exclude=exclude).openai(api)

    def as_anthropic_tools(
        self,
        *,
        include: Collection[str] | None = None,
        exclude: Collection[str] = (),
    ) -> list[dict[str, Any]]:
        """Generate Anthropic tool definitions. Requires ``hakiapi[ai]``."""
        from ..integrations.tools import ToolRegistry

        return ToolRegistry(self, include=include, exclude=exclude).anthropic()

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        include: Collection[str] | None = None,
        exclude: Collection[str] = (),
        max_items: int = 1000,
    ) -> Any:
        """Validate and execute a synchronous tool. Requires ``hakiapi[ai]``."""
        from ..integrations.tools import ToolRegistry

        return ToolRegistry(
            self, include=include, exclude=exclude, max_items=max_items
        ).call(name, arguments)

    async def acall_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        include: Collection[str] | None = None,
        exclude: Collection[str] = (),
        max_items: int = 1000,
    ) -> Any:
        """Execute async or sync tools without blocking the event loop."""
        from ..integrations.tools import ToolRegistry

        return await ToolRegistry(
            self, include=include, exclude=exclude, max_items=max_items
        ).acall(name, arguments)

    def to_mcp_server(
        self,
        name: str | None = None,
        *,
        include: Collection[str] | None = None,
        exclude: Collection[str] = (),
        max_items: int = 1000,
        **server_options: Any,
    ) -> ClientMCPServer:
        """Create a FastMCP server; does not start it. Requires ``hakiapi[mcp]``.

        Use ``server.run()`` for stdio or ``server.run(transport='streamable-http')``
        for HTTP. The caller owns the client and must keep it open while serving.
        """
        from ..integrations.mcp import ClientMCPServer

        return ClientMCPServer(
            self,
            name=name,
            include=include,
            exclude=exclude,
            max_items=max_items,
            **server_options,
        )
