"""Exercise the actual official MCP protocol client and transports."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from unittest.mock import patch

import httpx
import pytest
import responses
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.memory import create_connected_server_and_client_session

from hakiapi import AsyncBaseAPIClient, GitHubClient
from hakiapi.core.auth import BearerTokenAuth
from hakiapi.core.base_client import BaseAPIClient
from hakiapi.core.exceptions import AuthenticationError


class DemoClient(BaseAPIClient):
    def greet(self, name: str = "world") -> dict[str, str]:
        """Greet someone by name."""
        return {"hello": name}

    def fail(self) -> None:
        raise AuthenticationError("secret-token response-body", status_code=401)

    def crash(self) -> None:
        raise RuntimeError("internal-secret")


class AsyncDemoClient(AsyncBaseAPIClient):
    async def echo(self, text: str) -> str:
        await asyncio.sleep(0)
        return text

    async def values(self) -> AsyncIterator[int]:
        for value in range(3):
            yield value


@pytest.mark.asyncio
async def test_async_client_mcp_dispatch_and_pagination():
    async with AsyncDemoClient("https://example.test") as client:
        async with create_connected_server_and_client_session(
            client.to_mcp_server(max_items=2)
        ) as session:
            result = await session.call_tool("echo", {"text": "async"})
            assert not result.isError
            assert result.structuredContent == {"result": "async"}
            result = await session.call_tool("values", {})
            assert result.structuredContent == {
                "result": {"items": [0, 1], "truncated": True}
            }
        assert not client.client.is_closed


@pytest.mark.asyncio
async def test_real_mcp_session_discovers_and_calls_selected_endpoint():
    with DemoClient("https://example.test") as client:
        server = client.to_mcp_server("Demo", include=["greet"])
        async with create_connected_server_and_client_session(server) as session:
            tools = await session.list_tools()
            assert [t.name for t in tools.tools] == ["greet"]
            assert (
                tools.tools[0].inputSchema
                == client.as_anthropic_tools(include=["greet"])[0]["input_schema"]
            )
            result = await session.call_tool("greet", {"name": "Aakash"})
            assert not result.isError
            assert json.loads(result.content[0].text) == {"hello": "Aakash"}
            assert result.structuredContent == {"result": {"hello": "Aakash"}}
            result = await session.call_tool("greet", {})
            assert json.loads(result.content[0].text) == {"hello": "world"}
        assert client.session is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("greet", {"name": 123}),
        ("greet", {"headers": {"secret": "a"}}),
        ("fail", {}),
        ("crash", {}),
    ],
)
async def test_mcp_error_results_do_not_disclose_credentials(tool, arguments):
    with DemoClient("https://example.test") as client:
        async with create_connected_server_and_client_session(
            client.to_mcp_server()
        ) as session:
            result = await session.call_tool(tool, arguments)
            assert result.isError
            text = result.content[0].text
            assert "secret" not in text
            assert "response-body" not in text
            if tool == "fail":
                assert "401" in text


@pytest.mark.asyncio
@responses.activate
async def test_mcp_execution_uses_existing_authenticated_client():
    responses.get("https://api.github.com/users/a", json={"login": "a"})
    with GitHubClient("test-token") as client:
        async with create_connected_server_and_client_session(
            client.to_mcp_server(include=["get_user"])
        ) as session:
            result = await session.call_tool("get_user", {"username": "a"})
            assert not result.isError
    assert responses.calls[0].request.headers["Authorization"] == "Bearer test-token"


@pytest.mark.asyncio
async def test_native_fastmcp_tools_can_be_added():
    with DemoClient("https://example.test") as client:
        server = client.to_mcp_server(include=["greet"])

        @server.tool()
        def extra() -> str:
            return "extra"

        assert {t.name for t in await server.list_tools()} == {"greet", "extra"}
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool("extra", {})
            assert not result.isError
            assert result.content[0].text == "extra"


@pytest.mark.asyncio
async def test_duplicate_native_names_are_rejected():
    with DemoClient("https://example.test") as client:
        server = client.to_mcp_server(include=["greet"])
        server.add_tool(lambda: "duplicate", name="greet")
        with pytest.raises(ValueError, match="duplicates"):
            await server.list_tools()


def test_server_creation_does_not_run_or_close_client():
    with (
        DemoClient("https://example.test", auth=BearerTokenAuth("token")) as client,
        patch.object(client.session, "close") as close,
    ):
        server = client.to_mcp_server(host="127.0.0.1", port=8766)
        assert server.settings.port == 8766
        app = server.streamable_http_app()
        assert app is not None
        close.assert_not_called()


@pytest.mark.asyncio
async def test_real_stdio_transport():
    source = """
from hakiapi import BaseAPIClient
class Client(BaseAPIClient):
    def echo(self, text: str) -> str:
        return text
with Client("https://example.test") as client:
    client.to_mcp_server().run()
"""
    params = StdioServerParameters(command=sys.executable, args=["-u", "-c", source])
    async with (
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        result = await session.call_tool("echo", {"text": "stdio works"})
        assert not result.isError
        assert json.loads(result.content[0].text) == "stdio works"


@pytest.mark.asyncio
async def test_streamable_http_protocol_over_asgi():
    with DemoClient("https://example.test") as client:
        server = client.to_mcp_server(
            include=["greet"], json_response=True, stateless_http=True
        )
        app = server.streamable_http_app()

        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http_client,
            streamable_http_client(
                "http://127.0.0.1:8000/mcp", http_client=http_client
            ) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = await session.list_tools()
            assert tools.tools[0].name == "greet"
            result = await session.call_tool("greet", {"name": "HTTP"})
            assert not result.isError
            assert json.loads(result.content[0].text) == {"hello": "HTTP"}
