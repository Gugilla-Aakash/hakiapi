"""Typed endpoint discovery, provider schemas, validation, and local dispatch."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import threading
from collections.abc import AsyncIterator, Collection, Iterator
from dataclasses import dataclass
from typing import Any, get_type_hints

try:
    from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, create_model
except ImportError as exc:
    raise ImportError(
        "AI tool exports require the 'ai' extra: pip install hakiapi[ai]"
    ) from exc

_INFRASTRUCTURE = {
    "hakiapi.core.tool_exports",
    "hakiapi.core.base_client",
    "hakiapi.core.async_base_client",
}
_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_JSON = TypeAdapter(Any)


def _selection(values: Collection[str] | None) -> set[str] | None:
    if values is None:
        return None
    if isinstance(values, str) or any(not isinstance(v, str) for v in values):
        raise TypeError("Tool selection must be a collection of method names")
    return set(values)


def _discover(client: Any) -> dict[str, Any]:
    """Inspect class-defined endpoints and client-owned resource objects only.

    Never walk sessions, auth objects, properties, or arbitrary callable attributes.
    Nested resources use the same _client/client convention as bundled clients.
    """
    result: dict[str, Any] = {}

    def visit(obj: Any, prefix: str, ancestors: set[int]) -> None:
        if id(obj) in ancestors:
            return
        ancestors = ancestors | {id(obj)}
        seen: set[str] = set()
        for cls in type(obj).__mro__:
            for name, value in vars(cls).items():
                if name in seen:
                    continue
                seen.add(name)
                if name.startswith("_") or cls.__module__ in _INFRASTRUCTURE:
                    continue
                if isinstance(value, (staticmethod, classmethod)):
                    value = value.__func__
                if inspect.isfunction(value):
                    result[prefix + name] = getattr(obj, name)
        for name, resource in vars(obj).items():
            if name.startswith("_") or not hasattr(type(resource), "__dict__"):
                continue
            state = getattr(resource, "__dict__", {})
            if isinstance(state, dict) and (
                state.get("_client") is client or state.get("client") is client
            ):
                visit(resource, prefix + name + ".", ancestors)

    visit(client, "", set())
    return result


@dataclass
class Endpoint:
    path: str
    name: str
    method: Any
    model: type[BaseModel]
    fields: list[tuple[str, inspect.Parameter]]
    schema: dict[str, Any]
    description: str

    @classmethod
    def build(cls, path: str, method: Any) -> Endpoint:
        name = path.replace(".", "__")
        if not _NAME.fullmatch(name):
            raise ValueError(
                f"Tool name must use 1-64 ASCII letters/digits/_/-: {name}"
            )
        signature = inspect.signature(method)
        try:
            hints = get_type_hints(method, include_extras=True)
        except (NameError, TypeError) as exc:
            raise ValueError(
                f"Cannot resolve type annotations for tool {path}"
            ) from exc
        definitions: dict[str, Any] = {}
        fields: list[tuple[str, inspect.Parameter]] = []
        for parameter in signature.parameters.values():
            if parameter.kind == inspect.Parameter.VAR_KEYWORD:
                # kwargs are HTTP transport controls, not model-selected arguments.
                continue
            if parameter.kind == inspect.Parameter.VAR_POSITIONAL:
                raise ValueError(f"Tool {path} uses unsupported positional *args")
            field = f"argument_{len(fields)}"
            default = parameter.default
            if default is inspect.Parameter.empty:
                default = ...
            definitions[field] = (
                hints.get(parameter.name, Any),
                Field(default=default, alias=parameter.name),
            )
            fields.append((field, parameter))
        try:
            model = create_model(
                name + "Arguments",
                __config__=ConfigDict(extra="forbid"),
                **definitions,
            )
            schema = model.model_json_schema(by_alias=True)
            json.dumps(schema, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Cannot generate JSON schema for tool {path}") from exc
        return cls(
            path,
            name,
            method,
            model,
            fields,
            schema,
            inspect.getdoc(method) or f"Call {path} on the API client.",
        )

    @property
    def asynchronous(self) -> bool:
        return inspect.iscoroutinefunction(self.method) or inspect.isasyncgenfunction(
            self.method
        )

    def arguments(self, arguments: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
        if not isinstance(arguments, dict):
            raise TypeError("Tool arguments must be a JSON object")
        # JSON validation accepts JSON enum/date representations while preventing
        # coercion of strings to numbers or booleans before an API request.
        validated = self.model.model_validate_json(
            json.dumps(arguments, allow_nan=False), strict=True
        )
        positional, keywords = [], {}
        for field, parameter in self.fields:
            value = getattr(validated, field)
            if parameter.kind == inspect.Parameter.POSITIONAL_ONLY:
                positional.append(value)
            else:
                keywords[parameter.name] = value
        return positional, keywords


def _materialize(value: Any, max_items: int) -> Any:
    if isinstance(value, Iterator):
        items: list[Any] = []
        try:
            for item in value:
                if len(items) == max_items:
                    return {"items": items, "truncated": True}
                items.append(_JSON.dump_python(item, mode="json"))
            return {"items": items, "truncated": False}
        finally:
            close = getattr(value, "close", None)
            if close is not None:
                close()
    return _JSON.dump_python(value, mode="json")


async def _amaterialize(value: AsyncIterator[Any], max_items: int) -> Any:
    items: list[Any] = []
    try:
        async for item in value:
            if len(items) == max_items:
                return {"items": items, "truncated": True}
            items.append(_JSON.dump_python(item, mode="json"))
        return {"items": items, "truncated": False}
    finally:
        close = getattr(value, "aclose", None)
        if close is not None:
            await close()


class ToolRegistry:
    """A selected, validated set of bound endpoints; no network I/O on creation."""

    def __init__(
        self,
        client: Any,
        *,
        include: Collection[str] | None = None,
        exclude: Collection[str] = (),
        max_items: int = 1000,
    ) -> None:
        if (
            isinstance(max_items, bool)
            or not isinstance(max_items, int)
            or max_items < 1
        ):
            raise ValueError("max_items must be a positive integer")
        wanted, omitted = _selection(include), _selection(exclude) or set()
        methods = _discover(client)
        known = set(methods) | {path.replace(".", "__") for path in methods}
        unknown = ((wanted or set()) | omitted) - known
        if unknown:
            raise ValueError(
                f"Unknown endpoint selection: {', '.join(sorted(unknown))}"
            )
        self.endpoints: dict[str, Endpoint] = {}
        self.max_items = max_items
        self._sync_lock = threading.RLock()
        for path, method in sorted(methods.items()):
            aliases = {path, path.replace(".", "__")}
            if (wanted is not None and not aliases & wanted) or aliases & omitted:
                continue
            endpoint = Endpoint.build(path, method)
            if endpoint.name in self.endpoints:
                raise ValueError(f"Duplicate exported tool name: {endpoint.name}")
            self.endpoints[endpoint.name] = endpoint

    def openai(self, api: str = "responses") -> list[dict[str, Any]]:
        if api not in {"responses", "chat_completions"}:
            raise ValueError("api must be 'responses' or 'chat_completions'")
        tools = []
        for endpoint in self.endpoints.values():
            function = {
                "name": endpoint.name,
                "description": endpoint.description,
                "parameters": endpoint.schema,
                "strict": False,
            }
            tools.append(
                {"type": "function", **function}
                if api == "responses"
                else {"type": "function", "function": function}
            )
        return tools

    def anthropic(self) -> list[dict[str, Any]]:
        return [
            {"name": e.name, "description": e.description, "input_schema": e.schema}
            for e in self.endpoints.values()
        ]

    def _endpoint(self, name: str) -> Endpoint:
        if name not in self.endpoints:
            raise ValueError(f"Unknown tool: {name}")
        return self.endpoints[name]

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        endpoint = self._endpoint(name)
        if endpoint.asynchronous:
            raise TypeError("Async endpoint requires await client.acall_tool(...)")
        positional, keywords = endpoint.arguments(arguments)
        with self._sync_lock:
            return _materialize(
                endpoint.method(*positional, **keywords), self.max_items
            )

    async def acall(self, name: str, arguments: dict[str, Any]) -> Any:
        endpoint = self._endpoint(name)
        if not endpoint.asynchronous:
            return await asyncio.to_thread(self.call, name, arguments)
        positional, keywords = endpoint.arguments(arguments)
        value = endpoint.method(*positional, **keywords)
        if inspect.isawaitable(value):
            value = await value
        if isinstance(value, AsyncIterator):
            return await _amaterialize(value, self.max_items)
        return _materialize(value, self.max_items)
