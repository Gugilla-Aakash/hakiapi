"""Behavioral regressions for retry safety and concurrent circuit recovery."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx
import pytest
import responses
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.exceptions import NewConnectionError, ProtocolError, ReadTimeoutError

from hakiapi import AsyncBaseAPIClient, BaseAPIClient
from hakiapi.core.circuit_breaker import CircuitBreaker, CircuitOpenError, CircuitState
from hakiapi.core.exceptions import HakiAPIError, ServerError
from hakiapi.core.retry import DEFAULT_RETRY_METHODS, create_retry_adapter


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "PUT", "DELETE"])
@responses.activate
def test_sync_idempotent_methods_retry_and_count_one_failure(method):
    responses.add(method, "https://example.test/items", status=503)
    breaker = CircuitBreaker(failure_threshold=1)
    with BaseAPIClient(
        "https://example.test", circuit_breaker=breaker, backoff_factor=0
    ) as client:
        with pytest.raises(ServerError):
            client._request(method, "items")
        assert len(responses.calls) == 4
        assert breaker.state == CircuitState.OPEN
        with pytest.raises(CircuitOpenError):
            client.get("items")
        assert len(responses.calls) == 4


@pytest.mark.parametrize("method", ["POST", "PATCH"])
@pytest.mark.parametrize("status", [429, 500, 503])
@responses.activate
def test_sync_non_idempotent_requests_are_not_replayed(method, status):
    responses.add(method, "https://example.test/items", status=status)
    with (
        BaseAPIClient(
            "https://example.test",
            backoff_factor=0,
            allowed_methods=DEFAULT_RETRY_METHODS,
        ) as client,
        pytest.raises(HakiAPIError),
    ):
        client._request(method, "items", json={"operation": "charge"})
    assert len(responses.calls) == 1


@pytest.mark.parametrize("methods", [{"post"}, None])
@responses.activate
def test_sync_explicit_write_retry_opt_in(methods):
    responses.add("POST", "https://example.test/items", status=503)
    responses.add("POST", "https://example.test/items", json={"created": True})
    with BaseAPIClient(
        "https://example.test", allowed_methods=methods, backoff_factor=0
    ) as client:
        assert client.post("items", json={"id": "stable"}) == {"created": True}
    assert len(responses.calls) == 2


@pytest.mark.parametrize("method, expected", [("GET", 4), ("POST", 1), ("PATCH", 1)])
@pytest.mark.parametrize("error_type", ["connect", "read", "protocol"])
def test_sync_transport_errors_respect_method_policy(
    monkeypatch, method, expected, error_type
):
    calls = []

    def fail(pool, conn, *args, **kwargs):
        calls.append(method)
        if error_type == "connect":
            raise NewConnectionError(conn, "connection refused")
        if error_type == "read":
            raise ReadTimeoutError(pool, "/items", "read timed out")
        raise ProtocolError("connection closed")

    monkeypatch.setattr(HTTPConnectionPool, "_make_request", fail)
    with BaseAPIClient(
        "http://example.test", backoff_factor=0, allowed_methods=DEFAULT_RETRY_METHODS
    ) as client:
        client.session.trust_env = False
        with pytest.raises(HakiAPIError):
            client._request(method, "items")
        assert client.circuit_breaker._failure_count == 1
    assert len(calls) == expected


@responses.activate
def test_empty_method_policy_disables_sync_retries():
    responses.add("GET", "https://example.test/items", status=503)
    with (
        BaseAPIClient("https://example.test", allowed_methods=[]) as client,
        pytest.raises(ServerError),
    ):
        client.get("items")
    assert len(responses.calls) == 1


def test_method_policy_rejects_single_string():
    with pytest.raises(TypeError):
        create_retry_adapter(allowed_methods="POST")


async def async_client(handler, **kwargs):
    client = AsyncBaseAPIClient("https://example.test", backoff_factor=0, **kwargs)
    await client.client.aclose()
    client.client = httpx.AsyncClient(
        base_url=client.base_url, transport=httpx.MockTransport(handler)
    )
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, expected",
    [("GET", 4), ("PUT", 4), ("DELETE", 4), ("POST", 1), ("PATCH", 1)],
)
@pytest.mark.parametrize("failure", ["status", "timeout", "connection", "rate_limit"])
async def test_async_retries_count_one_logical_failure(method, expected, failure):
    calls = []

    def handler(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("read timed out", request=request)
        if failure == "connection":
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(429 if failure == "rate_limit" else 503)

    breaker = CircuitBreaker(failure_threshold=1)
    async with await async_client(
        handler, circuit_breaker=breaker, allowed_methods=DEFAULT_RETRY_METHODS
    ) as client:
        with pytest.raises(HakiAPIError):
            await client._request(method, "items")
        assert len(calls) == expected
        assert breaker.state == (
            CircuitState.CLOSED if failure == "rate_limit" else CircuitState.OPEN
        )
        assert breaker._failure_count == (0 if failure == "rate_limit" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "policy, method, expected",
    [({"post"}, "POST", 2), (None, "PATCH", 2), ([], "GET", 1)],
)
async def test_async_explicit_retry_policy(policy, method, expected):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503 if len(calls) == 1 else 200, json={"ok": True})

    async with await async_client(handler, allowed_methods=policy) as client:
        if expected == 1:
            with pytest.raises(ServerError):
                await client._request(method, "items")
        else:
            assert await client._request(method, "items") == {"ok": True}
            assert client.circuit_breaker._failure_count == 0
        assert len(calls) == expected


def recovering_breaker():
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=1)
    with patch("hakiapi.core.circuit_breaker.time.monotonic", return_value=0):
        permit = breaker.acquire()
        breaker.release(permit, success=False)
    return breaker


def test_only_one_thread_is_admitted_for_recovery():
    breaker = recovering_breaker()
    start = threading.Barrier(8)
    finish = threading.Barrier(8)
    entered = []

    def worker():
        start.wait(timeout=5)
        try:
            permit = breaker.acquire()
        except CircuitOpenError:
            finish.wait(timeout=5)
            return False
        entered.append(True)
        finish.wait(timeout=5)
        breaker.release(permit, success=True)
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: worker(), range(8)))
    assert sum(results) == len(entered) == 1
    assert breaker.state == CircuitState.CLOSED


def test_stale_success_or_failure_cannot_change_recovery():
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=1)
    stale_success = breaker.acquire()
    stale_failure = breaker.acquire()
    with patch("hakiapi.core.circuit_breaker.time.monotonic", return_value=0):
        breaker.release(breaker.acquire(), success=False)
    probe = breaker.acquire()
    breaker.release(stale_success, success=True)
    breaker.release(stale_failure, success=False)
    assert breaker.state == CircuitState.HALF_OPEN
    with pytest.raises(CircuitOpenError):
        breaker.acquire()
    breaker.release(probe, success=True)
    assert breaker.state == CircuitState.CLOSED


def test_unexpected_exception_releases_decorated_probe():
    breaker = recovering_breaker()

    @breaker
    def invalid():
        raise ValueError("local failure")

    with pytest.raises(ValueError):
        invalid()
    assert breaker.state == CircuitState.HALF_OPEN
    assert breaker(lambda: "recovered")() == "recovered"


def test_sync_local_failure_does_not_strand_probe():
    breaker = recovering_breaker()
    with BaseAPIClient("https://example.test", circuit_breaker=breaker) as client:
        with (
            patch.object(
                client.session, "request", side_effect=ValueError("bad input")
            ),
            pytest.raises(ValueError),
        ):
            client.get("items")
        permit = breaker.acquire()
        breaker.release(permit, success=True)
        assert breaker.state == CircuitState.CLOSED


@pytest.mark.asyncio
async def test_async_probe_blocks_peers_and_cancellation_releases_it():
    breaker = recovering_breaker()
    entered = asyncio.Event()
    blocked = asyncio.Event()

    async def handler(request):
        entered.set()
        await blocked.wait()
        return httpx.Response(200, json={"ok": True})

    async with await async_client(handler, circuit_breaker=breaker) as client:
        task = asyncio.create_task(client.get("items"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        try:
            with pytest.raises(CircuitOpenError):
                await client.get("items")
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert breaker.state == CircuitState.HALF_OPEN
        blocked.set()
        assert await client.get("items") == {"ok": True}
        assert breaker.state == CircuitState.CLOSED
