"""Exercise refresh through the public auth flow and persistent token store."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import pytest
import requests
import responses

from hakiapi import BaseAPIClient
from hakiapi.core.auth import OAuth2Auth
from hakiapi.core.oauth import (
    FileTokenStore,
    GoogleOAuthFlow,
    OAuthFlowError,
    OAuthToken,
)


@pytest.fixture
def flow(tmp_path):
    store = FileTokenStore(tmp_path / "token.json")
    store.save_token(
        OAuthToken("old-access", "old-refresh", time.time() - 100, ["read"])
    )
    return GoogleOAuthFlow(
        "client-id",
        "client-secret",
        ["read"],
        store,
        token_uri="https://oauth.example.test/token",
    )


@responses.activate
def test_oauth_auth_refreshes_and_injects_new_token(flow):
    responses.post(
        flow.token_uri, json={"access_token": "new-access", "expires_in": 3600}
    )
    responses.get("https://api.example.test/items", json={"ok": True})
    with patch.object(flow, "authorize") as authorize:
        with BaseAPIClient("https://api.example.test", auth=OAuth2Auth(flow)) as client:
            assert client.get("items") == {"ok": True}
        authorize.assert_not_called()
    assert responses.calls[1].request.headers["Authorization"] == "Bearer new-access"
    assert flow.store.get_token().refresh_token == "old-refresh"
    assert flow.get_token().access_token == "new-access"
    assert len(responses.calls) == 2


@pytest.mark.parametrize(
    "status, payload",
    [
        (429, {"error": "rate_limited"}),
        (500, {"error": "server_error"}),
        (503, {"error": "invalid_grant"}),
        (401, {"error": "invalid_client"}),
        (400, {"error": "invalid_request"}),
        (400, ["bad response"]),
    ],
)
@responses.activate
def test_refresh_failure_keeps_token_and_never_opens_browser(flow, status, payload):
    before = flow.store.path.read_bytes()
    responses.post(flow.token_uri, json=payload, status=status)
    with patch.object(flow, "authorize") as authorize:
        with pytest.raises(OAuthFlowError):
            flow.get_token()
        authorize.assert_not_called()
    assert flow.store.path.read_bytes() == before


@responses.activate
def test_non_json_refresh_error_preserves_token(flow):
    responses.post(flow.token_uri, body="upstream unavailable", status=502)
    with pytest.raises(OAuthFlowError):
        flow.get_token()
    assert flow.store.get_token().refresh_token == "old-refresh"


@responses.activate
def test_network_failure_preserves_token(flow):
    responses.post(flow.token_uri, body=requests.ConnectionError("offline"))
    with pytest.raises(OAuthFlowError):
        flow.get_token()
    assert flow.store.get_token().refresh_token == "old-refresh"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        [],
        {"access_token": ""},
        {"access_token": 42},
        {"access_token": "new", "expires_in": "bad"},
        {"access_token": "new", "expires_in": -1},
        {"access_token": "new", "expires_in": "nan"},
        {"access_token": "new", "expires_in": "inf"},
        {"access_token": "new", "refresh_token": None},
        {"access_token": "new", "scope": []},
    ],
)
@responses.activate
def test_invalid_refresh_payload_does_not_overwrite_token(flow, payload):
    before = flow.store.path.read_bytes()
    responses.post(flow.token_uri, json=payload)
    with pytest.raises(OAuthFlowError, match="invalid payload"):
        flow.get_token()
    assert flow.store.path.read_bytes() == before


@responses.activate
def test_non_json_success_does_not_overwrite_token(flow):
    responses.post(flow.token_uri, body="not json")
    with pytest.raises(OAuthFlowError, match="invalid payload"):
        flow.get_token()
    assert flow.store.get_token().access_token == "old-access"


@pytest.mark.parametrize("interactive", [True, False])
@responses.activate
def test_revoked_grant_clears_store_and_respects_interactive_policy(flow, interactive):
    flow.allow_interactive = interactive
    responses.post(flow.token_uri, json={"error": "invalid_grant"}, status=400)

    def consent():
        assert flow.store.get_token() is None
        token = OAuthToken("authorized")
        flow.store.save_token(token)
        return token

    with patch.object(flow, "authorize", side_effect=consent) as authorize:
        if interactive:
            assert flow.get_token().access_token == "authorized"
            authorize.assert_called_once()
        else:
            with pytest.raises(OAuthFlowError) as exc:
                flow.get_token()
            assert exc.value.error_code == "invalid_grant"
            authorize.assert_not_called()
            assert flow.store.get_token() is None


@pytest.mark.parametrize("force", [True, False])
def test_headless_missing_token_never_opens_browser(flow, force):
    flow.allow_interactive = False
    flow.store.delete_token()
    with patch.object(flow, "authorize") as authorize:
        with pytest.raises(OAuthFlowError, match="disabled"):
            flow.get_token(force=force)
        authorize.assert_not_called()


def test_force_bypasses_refresh(flow):
    with (
        patch.object(flow, "authorize", return_value=OAuthToken("forced")) as authorize,
        patch("hakiapi.core.oauth.refresh.requests.post") as post,
    ):
        assert flow.get_token(force=True).access_token == "forced"
        authorize.assert_called_once()
        post.assert_not_called()


def test_concurrent_callers_share_one_refresh(flow):
    start = threading.Barrier(8)
    response = Mock(ok=True)
    response.json.return_value = {"access_token": "fresh", "expires_in": 3600}

    def worker():
        start.wait(timeout=5)
        return flow.get_token().access_token

    with patch(
        "hakiapi.core.oauth.refresh.requests.post", return_value=response
    ) as post:
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert list(pool.map(lambda _: worker(), range(8))) == ["fresh"] * 8
        post.assert_called_once()


@responses.activate
def test_failed_refresh_can_be_retried_without_new_consent(flow):
    responses.post(flow.token_uri, status=503)
    responses.post(flow.token_uri, json={"access_token": "fresh", "expires_in": 3600})
    with pytest.raises(OAuthFlowError):
        flow.get_token()
    assert flow.get_token().access_token == "fresh"
