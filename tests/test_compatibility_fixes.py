"""Regression coverage for existing callers and malformed upstream responses."""

import gzip
from unittest.mock import Mock, patch

import httpx
import pytest
import responses

from hakiapi import AsyncBaseAPIClient, BaseAPIClient
from hakiapi.core.exceptions import HakiAPIError
from hakiapi.core.oauth import GoogleOAuthFlow, OAuthFlowError
from hakiapi.core.paginator import async_paginate, paginate


def test_oauth_error_preserves_inherited_constructor():
    response = Mock()
    positional = OAuthFlowError("failed", 400, response)
    keyword = OAuthFlowError("failed", status_code=400, response=response)
    for error in (positional, keyword):
        assert error.status_code == 400
        assert error.response is response
        assert error.error_code is None


@pytest.mark.parametrize("method", ["POST", "PATCH"])
@responses.activate
def test_sync_default_preserves_write_retries(method):
    responses.add(method, "https://example.test/items", status=503)
    responses.add(method, "https://example.test/items", json={"ok": True})
    with BaseAPIClient("https://example.test", backoff_factor=0) as client:
        assert client._request(method, "items") == {"ok": True}
    assert len(responses.calls) == 2


async def async_client(handler, **kwargs):
    client = AsyncBaseAPIClient("https://example.test/api", backoff_factor=0, **kwargs)
    await client.client.aclose()
    client.client = httpx.AsyncClient(
        base_url=client.base_url, transport=httpx.MockTransport(handler)
    )
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "PATCH"])
async def test_async_default_preserves_write_retries(method):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503 if len(calls) == 1 else 200, json={"ok": True})

    async with await async_client(handler) as client:
        assert await client._request(method, "items") == {"ok": True}
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("kind", ["gzip", "understated", "missing"])
async def test_response_limit_checks_decoded_body(raw, kind):
    def handler(request):
        body = b"x" * 100
        headers = {}
        if kind == "gzip":
            body = gzip.compress(body)
            headers = {"Content-Encoding": "gzip", "Content-Length": str(len(body))}
        elif kind == "understated":
            headers = {"Content-Length": "1"}
        return httpx.Response(200, content=body, headers=headers)

    async with await async_client(handler, max_response_bytes=50) as client:
        with pytest.raises(HakiAPIError, match="exceeds max_response_bytes"):
            await client.get("items", raw_response=raw)


@pytest.mark.asyncio
async def test_compressed_body_within_limit_still_works():
    def handler(request):
        body = gzip.compress(b'{"ok":true}')
        return httpx.Response(
            200,
            content=body,
            headers={"Content-Encoding": "gzip", "Content-Length": str(len(body))},
        )

    async with await async_client(handler, max_response_bytes=100) as client:
        assert await client.get("items") == {"ok": True}


UNSAFE_LINKS = [
    "/api/%2e%2e/private",
    "/api/%2E./private",
    "/api/%252e%252e/private",
    "/api/sub%2f..%2f..%2fprivate",
    "/api/sub%5c..%5c..%5cprivate",
]


@pytest.mark.parametrize("link", UNSAFE_LINKS)
@responses.activate
def test_sync_rejects_encoded_traversal_before_following_link(link):
    responses.get(
        "https://example.test/api/items",
        json=[1],
        headers={"Link": f'<{link}>; rel="next"'},
    )
    with (
        BaseAPIClient("https://example.test/api") as client,
        pytest.raises(ValueError, match="Pagination"),
    ):
        list(paginate(client, "items"))
    assert len(responses.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("link", UNSAFE_LINKS)
async def test_async_rejects_encoded_traversal_before_following_link(link):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=[1], headers={"Link": f'<{link}>; rel="next"'})

    async with await async_client(handler) as client:
        with pytest.raises(ValueError, match="Pagination"):
            _ = [item async for item in async_paginate(client, "items")]
    assert len(calls) == 1


@pytest.mark.asyncio
@responses.activate
async def test_encoded_resource_names_remain_supported():
    link = "/api/a%20b?page=2"
    responses.get(
        "https://example.test/api/items",
        json=[1],
        headers={"Link": f'<{link}>; rel="next"'},
    )
    responses.get("https://example.test/api/a%20b?page=2", json=[2])
    with BaseAPIClient("https://example.test/api") as client:
        assert list(paginate(client, "items")) == [1, 2]
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                200, json=[1], headers={"Link": f'<{link}>; rel="next"'}
            )
        assert request.url.path == "/api/a b"
        return httpx.Response(200, json=[2])

    async with await async_client(handler) as client:
        assert [item async for item in async_paginate(client, "items")] == [1, 2]


INVALID_TOKENS = [
    {},
    [],
    None,
    {"access_token": ""},
    {"access_token": "  "},
    {"access_token": 123},
    *(
        {"access_token": "token", "expires_in": value}
        for value in (0, -1, "bad", "nan", "inf", True, [])
    ),
    {"access_token": "token", "refresh_token": ""},
    {"access_token": "token", "refresh_token": 123},
    {"access_token": "token", "scope": []},
]


@pytest.mark.parametrize("payload", INVALID_TOKENS)
@responses.activate
def test_authorize_rejects_invalid_tokens_without_overwriting_store(payload):
    store = Mock()
    flow = GoogleOAuthFlow("test", "test", [], store)
    responses.post(flow.token_uri, json=payload)
    with (
        patch("hakiapi.core.oauth.google.webbrowser.open"),
        patch("hakiapi.core.oauth.google.secrets.token_urlsafe", return_value="state"),
        patch.object(
            flow,
            "_capture_redirect",
            return_value={
                "code": "code",
                "state": "state",
                "error": None,
            },
        ),
        pytest.raises(OAuthFlowError, match="invalid payload"),
    ):
        flow.authorize()
    store.save_token.assert_not_called()
    store.delete_token.assert_not_called()


@responses.activate
def test_exchange_non_json_success_raises_typed_error():
    flow = GoogleOAuthFlow("test", "test", [], Mock())
    responses.post(flow.token_uri, body="not json", status=200)
    with pytest.raises(OAuthFlowError, match="invalid payload"):
        flow.exchange_code_for_token("code")


@pytest.mark.parametrize("lifetime", [3600, "3600", None])
def test_initial_token_accepts_valid_optional_fields(lifetime):
    flow = GoogleOAuthFlow("test", "test", ["original"], Mock())
    token = flow._token_from_payload(
        {
            "access_token": "token",
            "expires_in": lifetime,
            "scope": None,
            "refresh_token": None,
        }
    )
    assert token.access_token == "token"
    assert token.scopes == ["original"]
    assert (token.expires_at is None) == (lifetime is None)
