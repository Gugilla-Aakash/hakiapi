"""Pagination across real httpx/requests response objects, without network I/O."""

import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import responses

from hakiapi import AsyncBaseAPIClient, BaseAPIClient
from hakiapi.core.paginator import async_paginate, paginate


async def client_for(handler):
    client = AsyncBaseAPIClient("https://example.test/v1", max_retries=0)
    await client.client.aclose()
    client.client = httpx.AsyncClient(
        base_url=client.base_url, transport=httpx.MockTransport(handler)
    )
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["link", "twitter", "gmail", "calendar"])
async def test_all_styles_preserve_params_and_are_lazy(kind):
    calls = []
    original = [("filter", "one"), ("filter", "two")]

    def handler(request):
        calls.append(request)
        assert request.url.path == "/v1/items"
        assert request.url.params.get_list("filter") == ["one", "two"]
        page = len(calls)
        items = [{"id": page}]
        if kind == "link":
            headers = (
                {"Link": '</v1/items?page=2&filter=one&filter=two&blank=>; rel="next"'}
                if page == 1
                else {}
            )
            if page == 2:
                assert request.url.params["blank"] == ""
            return httpx.Response(200, json=items, headers=headers)
        if kind == "twitter":
            if page == 2:
                assert request.url.params["pagination_token"] == "next"
            return httpx.Response(
                200,
                json={
                    "data": items,
                    "meta": {"next_token": "next"} if page == 1 else {},
                },
            )
        key = "messages" if kind == "gmail" else "items"
        data = {key: items}
        if page == 1:
            data["nextPageToken"] = "next"
        else:
            assert request.url.params["pageToken"] == "next"
        return httpx.Response(200, json=data)

    async with await client_for(handler) as client:
        iterator = async_paginate(client, "items", params=original)
        assert calls == []
        assert [item async for item in iterator] == [{"id": 1}, {"id": 2}]
        assert len(calls) == 2
        assert original == [("filter", "one"), ("filter", "two")]
        assert not client.client.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("limit, expected", [(0, 0), (1, 1), (3, 3)])
async def test_max_pages_bounds_requests(limit, expected):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            200, json={"items": [len(calls)], "nextPageToken": str(len(calls))}
        )

    async with await client_for(handler) as client:
        assert [
            item async for item in async_paginate(client, "items", max_pages=limit)
        ] == list(range(1, expected + 1))
    assert len(calls) == expected


@pytest.mark.asyncio
async def test_early_stop_closes_response_without_fetching_next_page():
    response = httpx.Response(200, json={"items": [1, 2], "nextPageToken": "next"})
    response.aclose = AsyncMock()
    client = Mock(base_url="https://example.test")
    client._request = AsyncMock(return_value=response)
    iterator = async_paginate(client, "items")
    assert await anext(iterator) == 1
    response.aclose.assert_awaited_once()
    await iterator.aclose()
    client._request.assert_awaited_once()


@pytest.mark.asyncio
async def test_empty_page_can_have_continuation():
    payloads = iter([{"items": [], "nextPageToken": "next"}, {"items": [1]}])
    async with await client_for(
        lambda request: httpx.Response(200, json=next(payloads))
    ) as client:
        assert [item async for item in async_paginate(client, "items")] == [1]


@pytest.mark.asyncio
async def test_empty_gmail_response():
    async with await client_for(
        lambda request: httpx.Response(200, json={"resultSizeEstimate": 0})
    ) as client:
        assert [item async for item in async_paginate(client, "items")] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ['{"private": "secret"}', '"not a list"', "not json"])
async def test_invalid_payload_closes_response_and_does_not_print(body, capsys):
    response = httpx.Response(200, content=body)
    response.aclose = AsyncMock()
    client = Mock(base_url="https://example.test")
    client._request = AsyncMock(return_value=response)
    with pytest.raises(ValueError) as exc:
        _ = [item async for item in async_paginate(client, "items")]
    assert "secret" not in str(exc.value)
    assert capsys.readouterr().out == ""
    response.aclose.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "link",
    [
        "https://other.test/v1/items?page=2",
        "/other/items?page=2",
        "https://user:password@example.test/v1/items?page=2",
    ],
)
async def test_unsafe_links_are_rejected_without_second_request(link):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=[1], headers={"Link": f'<{link}>; rel="next"'})

    async with await client_for(handler) as client:
        with pytest.raises(ValueError, match="Pagination"):
            _ = [item async for item in async_paginate(client, "items")]
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "link",
    [
        "?page=2",
        "items?page=2",
        "/v1/items?page=2",
        "https://example.test/v1/items?page=2",
    ],
)
@responses.activate
async def test_sync_and_async_resolve_links_with_base_path_identically(link):
    pages = [([1], {"Link": f'<{link}>; rel="next"'}), ([2], {})]
    calls = []

    def handler(request):
        calls.append(str(request.url))
        payload, headers = pages[len(calls) - 1]
        return httpx.Response(200, json=payload, headers=headers)

    for payload, headers in pages:
        responses.get(
            "https://example.test/v1/items", body=json.dumps(payload), headers=headers
        )
    with BaseAPIClient("https://example.test/v1") as sync:
        sync_items = list(paginate(sync, "items"))
    async with await client_for(handler) as client:
        async_items = [item async for item in async_paginate(client, "items")]
    assert sync_items == async_items == [1, 2]
    assert [call.request.url for call in responses.calls] == calls


@pytest.mark.asyncio
async def test_cancellation_during_fetch_propagates():
    import asyncio

    client = Mock(base_url="https://example.test")
    client._request = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        _ = [item async for item in async_paginate(client, "items")]
    client._request.assert_awaited_once()
