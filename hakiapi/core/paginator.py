"""Lazy synchronous and asynchronous pagination with shared response parsing."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

if TYPE_CHECKING:
    from .async_base_client import AsyncBaseAPIClient
    from .base_client import BaseAPIClient


def _items(data: Any) -> list[Any]:
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        raise ValueError("Unexpected response format.")
    for key in ("data", "messages", "items"):
        if isinstance(data.get(key), list):
            return data[key]
    if data.get("resultSizeEstimate") == 0:
        return []
    # Do not print potentially private response bodies or put them in exceptions.
    raise ValueError("Unexpected pagination response: no supported item list.")


def _params(raw: Any) -> list[tuple[str, Any]]:
    if raw is None:
        return []
    return list(raw.items()) if isinstance(raw, dict) else list(raw)


def _next_page(
    base_url: str,
    endpoint: str,
    params: list[tuple[str, Any]],
    data: Any,
    links: Any,
) -> tuple[str, list[tuple[str, Any]]] | None:
    if "next" in links:
        current = f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"
        target = urlsplit(urljoin(current, links["next"]["url"]))
        base = urlsplit(base_url)
        if (target.scheme, target.hostname, target.port) != (
            base.scheme,
            base.hostname,
            base.port,
        ):
            raise ValueError("Pagination link must stay on the client's origin.")
        if target.username is not None or target.password is not None:
            raise ValueError("Pagination links must not contain credentials.")
        decoded_path = target.path
        while True:
            decoded = unquote(decoded_path)
            if decoded == decoded_path:
                break
            decoded_path = decoded
        if ".." in decoded_path.replace("\\", "/").split("/"):
            raise ValueError("Pagination link contains an unsafe traversal path.")
        prefix = base.path.rstrip("/") + "/"
        if not target.path.startswith(prefix):
            raise ValueError("Pagination link is outside the client's base path.")
        return target.path[len(prefix) :], parse_qsl(
            target.query, keep_blank_values=True
        )
    if isinstance(data, dict):
        meta = data.get("meta")
        twitter_token = meta.get("next_token") if isinstance(meta, dict) else None
        for name, token in (
            ("pagination_token", twitter_token),
            ("pageToken", data.get("nextPageToken")),
        ):
            if token:
                return endpoint, [(k, v) for k, v in params if k != name] + [
                    (name, token)
                ]
    return None


def paginate(
    client: BaseAPIClient, endpoint: str, max_pages: int | None = None, **kwargs: Any
) -> Iterator[Any]:
    """Yield items from Link, data/meta, or Google page-token responses.

    Fetches only as iteration advances. max_pages limits requests, not items.
    Link targets must stay within the client's origin and base path.
    """
    params = _params(kwargs.pop("params", None))
    pages = 0
    while endpoint and (max_pages is None or pages < max_pages):
        response = client._request(
            "GET",
            endpoint,
            raw_response=True,
            params=params or None,
            **kwargs,
        )
        pages += 1
        data = response.json()
        yield from _items(data)
        if max_pages is not None and pages >= max_pages:
            break
        following = _next_page(client.base_url, endpoint, params, data, response.links)
        if following is None:
            break
        endpoint, params = following


async def async_paginate(
    client: AsyncBaseAPIClient,
    endpoint: str,
    max_pages: int | None = None,
    **kwargs: Any,
) -> AsyncIterator[Any]:
    """Async counterpart to paginate; use with ``async for``.

    Each buffered response is closed before yielding its items. Stopping early
    never prefetches another page and does not close the caller-owned client.
    """
    params = _params(kwargs.pop("params", None))
    pages = 0
    while endpoint and (max_pages is None or pages < max_pages):
        response = await client._request(
            "GET",
            endpoint,
            raw_response=True,
            params=params or None,
            **kwargs,
        )
        pages += 1
        try:
            data = response.json()
            links = response.links
            items = _items(data)
        finally:
            await response.aclose()
        for item in items:
            yield item
        if max_pages is not None and pages >= max_pages:
            break
        following = _next_page(client.base_url, endpoint, params, data, links)
        if following is None:
            break
        endpoint, params = following
