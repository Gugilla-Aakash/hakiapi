"""Provider schemas and bound dispatch preserve the underlying HTTP behavior."""

from __future__ import annotations

import asyncio
import datetime
import json
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from enum import Enum
from typing import Annotated, Any, Literal

import httpx
import pytest
import responses
from jsonschema import Draft202012Validator
from pydantic import BaseModel, Field, ValidationError
from typing_extensions import TypedDict

from hakiapi import AsyncBaseAPIClient, BaseAPIClient, GitHubClient, GmailClient
from hakiapi.core.auth import BearerTokenAuth
from hakiapi.core.circuit_breaker import CircuitBreaker, CircuitState
from hakiapi.core.exceptions import ServerError
from hakiapi.core.paginator import async_paginate, paginate
from hakiapi.integrations.tools import ToolRegistry


class Status(str, Enum):
    OPEN = "open"
    CLOSED = "closed"


class Filters(TypedDict):
    active: bool
    labels: list[str]


@dataclass
class Address:
    city: str


class Payload(BaseModel):
    address: Address


class ExampleClient(BaseAPIClient):
    def lookup(self, user: str, limit: int = 5, **kwargs: Any) -> dict[str, Any]:
        """Look up a user with a bounded number of results."""
        return self.get(f"users/{user}", params={"limit": limit}, **kwargs)

    def values(self, count: int = 3) -> Iterator[int]:
        """Yield values lazily."""
        yield from range(count)

    def repos(self) -> Iterator[dict[str, Any]]:
        return paginate(self, "repos")

    def typed(
        self,
        status: Status,
        filters: Filters,
        payload: Payload,
        day: datetime.date,
        choice: Literal["a", "b"],
        count: Annotated[int, Field(ge=1, description="Number of records")],
        note: str | None = None,
    ) -> dict[str, Any]:
        assert isinstance(status, Status)
        assert isinstance(payload, Payload)
        assert isinstance(payload.address, Address)
        assert isinstance(day, datetime.date)
        return {
            "status": status,
            "filters": filters,
            "payload": payload,
            "day": day,
            "choice": choice,
            "count": count,
            "note": note,
        }

    def positional(self, value: str, /, *, suffix: str = "!") -> str:
        return value + suffix

    @property
    def dangerous_property(self):
        raise AssertionError("Discovery must not execute properties")

    def _private(self) -> str:
        raise AssertionError("Private helpers must never be tools")


class AsyncExampleClient(AsyncBaseAPIClient):
    async def lookup(self, user: str) -> dict[str, Any]:
        return await self.get(f"users/{user}")

    async def values(self, count: int = 3) -> AsyncIterator[int]:
        for value in range(count):
            yield value

    async def repos(self) -> AsyncIterator[dict[str, Any]]:
        async for item in async_paginate(self, "repos"):
            yield item


def test_provider_formats_share_valid_schema_and_preserve_defaults():
    with ExampleClient("https://example.test") as client:
        tool = client.as_openai_tools(include=["lookup"])[0]
        chat = client.as_openai_tools(include=["lookup"], api="chat_completions")[0]
        anthropic = client.as_anthropic_tools(include=["lookup"])[0]
    assert tool["type"] == "function"
    assert tool["strict"] is False
    assert chat == {
        "type": "function",
        "function": {k: v for k, v in tool.items() if k != "type"},
    }
    assert anthropic["input_schema"] == tool["parameters"]
    schema = tool["parameters"]
    Draft202012Validator.check_schema(schema)
    assert schema["required"] == ["user"]
    assert schema["properties"]["limit"]["default"] == 5
    assert schema["additionalProperties"] is False
    assert "kwargs" not in schema["properties"]
    assert "Look up a user" in tool["description"]


def test_typed_nested_schemas_validate_and_dispatch_native_types():
    arguments = {
        "status": "open",
        "filters": {"active": True, "labels": ["a"]},
        "payload": {"address": {"city": "Hyderabad"}},
        "day": "2027-01-01",
        "choice": "b",
        "count": 2,
    }
    with ExampleClient("https://example.test") as client:
        schema = client.as_anthropic_tools(include=["typed"])[0]["input_schema"]
        Draft202012Validator(schema).validate(arguments)
        result = client.call_tool("typed", arguments, include=["typed"])
    assert result == {**arguments, "note": None}
    assert schema["properties"]["count"]["description"] == "Number of records"
    assert schema["properties"]["count"]["minimum"] == 1


def test_nested_resources_selection_and_no_credentials_in_schemas():
    with GmailClient("secret-user-token") as client:
        names = {t["name"] for t in client.as_openai_tools()}
        assert "messages__send" in names
        assert "messages__list" in names
        assert "get" not in names
        assert "close" not in names
        assert names.isdisjoint({"call_tool", "to_mcp_server", "as_openai_tools"})
        assert "secret-user-token" not in json.dumps(client.as_openai_tools())
        assert [
            t["name"]
            for t in client.as_openai_tools(
                include=["messages.list", "messages.send"], exclude=["messages__send"]
            )
        ] == ["messages__list"]
        assert client.as_openai_tools(include=[]) == []


@pytest.mark.parametrize(
    "options",
    [
        {"include": "lookup"},
        {"include": [1]},
        {"exclude": "lookup"},
        {"include": ["close"]},
        {"exclude": ["typo"]},
        {"include": ["_private"]},
    ],
)
def test_invalid_selection_fails_clearly(options):
    with (
        ExampleClient("https://example.test") as client,
        pytest.raises((TypeError, ValueError)),
    ):
        client.as_openai_tools(**options)


def test_invalid_openai_api():
    with (
        ExampleClient("https://example.test") as client,
        pytest.raises(ValueError, match="api must"),
    ):
        client.as_openai_tools(api="invalid")


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"user": "a", "limit": "2"},
        {"user": "a", "limit": True},
        {"user": "a", "headers": {"Authorization": "injected"}},
        {"user": "a", "raw_response": True},
    ],
)
@responses.activate
def test_validation_rejects_invalid_or_transport_arguments_before_network(arguments):
    with (
        ExampleClient("https://example.test") as client,
        pytest.raises(ValidationError),
    ):
        client.call_tool("lookup", arguments, include=["lookup"])
    assert len(responses.calls) == 0


def test_arguments_must_be_json_object_and_unknown_tools_are_rejected():
    with (
        ExampleClient("https://example.test") as client,
        pytest.raises(TypeError, match="JSON object"),
    ):
        client.call_tool("lookup", [])
        with pytest.raises(ValueError, match="Unknown tool"):
            client.call_tool("get", {"endpoint": "secret"})
        assert client.call_tool("positional", {"value": "hi"}) == "hi!"


@responses.activate
def test_sync_dispatch_retains_auth_retries_and_governor():
    responses.get("https://example.test/users/a", status=503)
    responses.get(
        "https://example.test/users/a",
        json={"id": 1},
        headers={"X-RateLimit-Remaining": "10", "X-RateLimit-Reset": "9999999999"},
    )
    with ExampleClient(
        "https://example.test", auth=BearerTokenAuth("test-token"), backoff_factor=0
    ) as client:
        assert client.call_tool("lookup", {"user": "a"}) == {"id": 1}
        assert client.governor._registry[client.base_url].remaining == 10
    assert len(responses.calls) == 2
    assert all(
        call.request.headers["Authorization"] == "Bearer test-token"
        for call in responses.calls
    )


@responses.activate
def test_tool_failures_still_trip_client_circuit():
    responses.get("https://example.test/users/a", status=503)
    breaker = CircuitBreaker(failure_threshold=1)
    with ExampleClient(
        "https://example.test", circuit_breaker=breaker, max_retries=0
    ) as client:
        with pytest.raises(ServerError):
            client.call_tool("lookup", {"user": "a"})
        assert breaker.state == CircuitState.OPEN


@responses.activate
def test_sync_tool_paginates_through_existing_transport():
    responses.get(
        "https://example.test/repos",
        json=[{"id": 1}],
        headers={"Link": '<https://example.test/repos?page=2>; rel="next"'},
    )
    responses.get("https://example.test/repos?page=2", json=[{"id": 2}])
    with ExampleClient("https://example.test") as client:
        assert client.call_tool("repos", {}) == {
            "items": [{"id": 1}, {"id": 2}],
            "truncated": False,
        }
    assert len(responses.calls) == 2


@pytest.mark.parametrize(
    "count,expected,truncated", [(0, [], False), (2, [0, 1], False), (3, [0, 1], True)]
)
def test_pagination_cap_is_explicit(count, expected, truncated):
    with ExampleClient("https://example.test") as client:
        assert client.call_tool("values", {"count": count}, max_items=2) == {
            "items": expected,
            "truncated": truncated,
        }


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_invalid_pagination_cap(limit):
    with (
        ExampleClient("https://example.test") as client,
        pytest.raises(ValueError, match="positive integer"),
    ):
        client.call_tool("values", {}, max_items=limit)


@pytest.mark.asyncio
async def test_async_dispatch_retains_transport_and_pagination():
    calls = []

    def handler(request):
        calls.append(request)
        assert request.headers["Authorization"] == "Bearer test"
        if request.url.path.endswith("users/a"):
            return httpx.Response(200, json={"id": 1})
        token = request.url.params.get("pageToken")
        return httpx.Response(
            200,
            json={"items": [2]}
            if token
            else {
                "items": [1],
                "nextPageToken": "next",
            },
        )

    async with AsyncExampleClient("https://example.test") as client:
        await client.client.aclose()
        client.client = httpx.AsyncClient(
            base_url=client.base_url,
            headers={"Authorization": "Bearer test"},
            transport=httpx.MockTransport(handler),
        )
        assert await client.acall_tool("lookup", {"user": "a"}) == {"id": 1}
        assert await client.acall_tool("repos", {}) == {
            "items": [1, 2],
            "truncated": False,
        }
        assert await client.acall_tool("values", {"count": 3}, max_items=2) == {
            "items": [0, 1],
            "truncated": True,
        }
        with pytest.raises(TypeError, match="acall_tool"):
            client.call_tool("lookup", {"user": "a"})
        assert not client.client.is_closed
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_sync_tool_runs_outside_event_loop():
    class ThreadClient(BaseAPIClient):
        def check(self) -> str:
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()
            return "worker"

    with ThreadClient("https://example.test") as client:
        assert await client.acall_tool("check", {}) == "worker"


def test_schema_discovery_never_makes_network_requests():
    with GitHubClient() as client:
        for tool in client.as_openai_tools():
            Draft202012Validator.check_schema(tool["parameters"])
        assert client.as_openai_tools(include=["get_user"])[0]["name"] == "get_user"


def test_unsupported_annotations_and_name_collisions_are_clear():
    class Unsupported(BaseAPIClient):
        def variadic(self, *args: str) -> None:
            pass

    with (
        Unsupported("https://example.test") as client,
        pytest.raises(ValueError, match="positional"),
    ):
        client.as_openai_tools()

    class Unresolved(BaseAPIClient):
        def unresolved(self, value: MissingType) -> None:  # noqa: F821
            pass

    with (
        Unresolved("https://example.test") as client,
        pytest.raises(ValueError, match="resolve type"),
    ):
        client.as_openai_tools()

    class Collision(BaseAPIClient):
        def messages__list(self) -> None:
            pass

    with Collision("https://example.test") as client:
        from hakiapi.clients.gmail import GmailMessagesResource

        client.messages = GmailMessagesResource(client)
        with pytest.raises(ValueError, match="Duplicate"):
            client.as_openai_tools()


@pytest.mark.parametrize(
    "module,expression,hint",
    [
        ("pydantic", "client.as_openai_tools()", "hakiapi[ai]"),
        ("mcp", "client.to_mcp_server()", "hakiapi[mcp]"),
    ],
)
def test_optional_dependency_missing_does_not_break_core(module, expression, hint):
    code = f"""
import importlib.abc
import sys
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == {module!r} or fullname.startswith({module!r} + "."):
            raise ImportError("blocked optional dependency")
sys.meta_path.insert(0, Block())
from hakiapi import BaseAPIClient
with BaseAPIClient("https://example.test") as client:
    try:
        {expression}
    except ImportError as exc:
        assert {hint!r} in str(exc), str(exc)
    else:
        raise AssertionError("missing-extra error expected")
"""
    subprocess.run([sys.executable, "-c", code], check=True)


def test_registry_can_export_no_custom_endpoints():
    with BaseAPIClient("https://example.test") as client:
        assert ToolRegistry(client).anthropic() == []


def test_generator_is_closed_on_truncation_and_error():
    closed = []

    class GeneratorClient(BaseAPIClient):
        def values(self, fail: bool = False) -> Iterator[int]:
            try:
                yield 1
                if fail:
                    raise RuntimeError("upstream error")
                yield 2
            finally:
                closed.append(True)

    with GeneratorClient("https://example.test") as client:
        assert client.call_tool("values", {}, max_items=1)["truncated"]
        with pytest.raises(RuntimeError, match="upstream"):
            client.call_tool("values", {"fail": True})
    assert closed == [True, True]


@pytest.mark.asyncio
async def test_async_generator_is_closed_on_cancellation():
    closed = asyncio.Event()
    started = asyncio.Event()

    class GeneratorClient(AsyncBaseAPIClient):
        async def values(self) -> AsyncIterator[int]:
            try:
                yield 1
                started.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

    async with GeneratorClient("https://example.test") as client:
        task = asyncio.create_task(client.acall_tool("values", {}))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
        assert not client.client.is_closed
