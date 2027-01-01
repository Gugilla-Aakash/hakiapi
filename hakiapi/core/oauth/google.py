from __future__ import annotations

import math
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from ..exceptions import HakiAPIError
from .token_store import OAuthToken, TokenStore

GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"  # nosec B105


class OAuthFlowError(HakiAPIError):
    """
    Raised when the interactive browser flow can't complete — the user
    denies consent, the redirect never arrives, or Google's token
    endpoint rejects the exchange.
    """

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        response: Any | None = None,
        *,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code, response=response)
        self.error_code = error_code


class _CallbackHandler(BaseHTTPRequestHandler):
    """
    One-shot handler for Google's redirect back to localhost.

    A fresh instance of this class is created per request by
    http.server, so results are stashed on `self.server` (the single
    HTTPServer instance) rather than on `self` — that's how the code
    makes it back out to `GoogleOAuthFlow`.
    """

    def do_GET(self) -> None:
        params = parse_qs(urlparse(self.path).query)

        self.server.oauth_result = {  # type: ignore[attr-defined]
            "code": params.get("code", [None])[0],
            "state": params.get("state", [None])[0],
            "error": params.get("error", [None])[0],
        }

        if self.server.oauth_result["error"]:  # type: ignore[attr-defined]
            body = (
                "<html><body><h1>Authorization failed</h1>"
                "<p>You can close this tab and return to your app.</p></body></html>"
            )
        else:
            body = (
                "<html><body><h1>Authorization complete</h1>"
                "<p>You can close this tab and return to your app.</p></body></html>"
            )

        encoded = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: Any) -> None:
        # Silence http.server's default per-request logging to stderr.
        pass


class GoogleOAuthFlow:
    """
    Drives Google's OAuth 2.0 Authorization Code flow end-to-end.

    Given a client_id/client_secret from Google Cloud, the scopes an
    app needs, and a TokenStore to persist the result, this builds the
    consent URL, opens it in the developer's browser, catches the
    redirect on localhost, exchanges the code for real tokens, and
    saves them.

    The `redirect_port` must match a "http://localhost:<port>/" entry
    registered as an authorized redirect URI for this client_id in the
    Google Cloud Console, or Google will refuse the redirect.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        scopes: list[str],
        store: TokenStore,
        redirect_port: int = 8765,
        auth_uri: str = GOOGLE_AUTH_URI,
        token_uri: str = GOOGLE_TOKEN_URI,
        allow_interactive: bool = True,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.scopes = scopes
        self.store = store
        self.redirect_port = redirect_port
        self.redirect_uri = f"http://localhost:{redirect_port}/"
        self.auth_uri = auth_uri
        self.token_uri = token_uri
        self.allow_interactive = allow_interactive
        self._token_lock = threading.Lock()

    def build_auth_url(self, state: str) -> str:
        """Construct the Google consent-screen URL for this flow."""
        # offline => refresh_token; consent => re-issue refresh_token
        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.scopes),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
        return f"{self.auth_uri}?{urlencode(params)}"

    def authorize(self, timeout: float = 120.0) -> OAuthToken:
        """
        Run the full interactive flow: open the browser, wait for the
        user to grant (or deny) consent, exchange the resulting code
        for tokens, persist them, and return the token.

        Raises OAuthFlowError if the user denies consent, nothing
        arrives within `timeout` seconds, the redirect's `state`
        doesn't match what was sent (a CSRF signal), or the token
        exchange itself fails.
        """
        state = secrets.token_urlsafe(24)
        auth_url = self.build_auth_url(state=state)

        webbrowser.open(auth_url)

        result = self._capture_redirect(timeout=timeout)

        if result["error"]:
            raise OAuthFlowError(f"Google denied authorization: {result['error']}")

        if not result["code"]:
            raise OAuthFlowError(
                "Google's redirect didn't include an authorization code."
            )

        if result["state"] != state:
            raise OAuthFlowError(
                "The 'state' on Google's redirect didn't match what was sent — "
                "aborting in case this is a forged redirect."
            )

        token = self.exchange_code_for_token(result["code"])
        self.store.save_token(token)
        return token

    def exchange_code_for_token(self, code: str) -> OAuthToken:
        """
        Trade a one-time authorization code for a real token set by
        calling Google's token endpoint directly. No browser involved —
        this is a plain server-to-server POST.
        """
        try:
            response = requests.post(
                self.token_uri,
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": self.redirect_uri,
                },
                timeout=30,
            )
        except requests.RequestException as e:
            raise OAuthFlowError(f"Could not reach Google's token endpoint: {e}") from e

        if not response.ok:
            raise OAuthFlowError(
                f"Token exchange failed ({response.status_code}): {response.text}"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise OAuthFlowError("Token exchange returned an invalid payload.") from exc
        return self._token_from_payload(payload)

    def _token_from_payload(self, payload: dict[str, Any]) -> OAuthToken:
        """Map a raw Google token-endpoint JSON payload onto our OAuthToken."""
        try:
            if (
                not isinstance(payload, dict)
                or not isinstance(payload.get("access_token"), str)
                or not payload["access_token"].strip()
            ):
                raise ValueError("Missing access token")
            expires_in = payload.get("expires_in")
            if expires_in is not None:
                if isinstance(expires_in, bool):
                    raise ValueError("Invalid token lifetime")
                expires_in = float(expires_in)
                if not math.isfinite(expires_in) or expires_in <= 0:
                    raise ValueError("Invalid token lifetime")
            if payload.get("refresh_token") is not None and (
                not isinstance(payload["refresh_token"], str)
                or not payload["refresh_token"].strip()
            ):
                raise ValueError("Invalid refresh token")
            if payload.get("scope") is not None and not isinstance(
                payload["scope"], str
            ):
                raise ValueError("Invalid scope")
        except (ValueError, TypeError, OverflowError) as exc:
            raise OAuthFlowError("Token exchange returned an invalid payload.") from exc
        expires_at = time.time() + expires_in if expires_in is not None else None

        granted_scope = payload.get("scope")
        scopes = granted_scope.split() if granted_scope else list(self.scopes)

        return OAuthToken(
            access_token=payload["access_token"],
            refresh_token=payload.get("refresh_token"),
            expires_at=expires_at,
            scopes=scopes,
        )

    def _capture_redirect(self, timeout: float) -> dict[str, str | None]:
        """
        Boot a local HTTP server for exactly one request, block until
        Google's redirect (or `timeout`) arrives, then shut down.
        """
        try:
            server = HTTPServer(("localhost", self.redirect_port), _CallbackHandler)
        except OSError as e:
            raise OAuthFlowError(
                f"Couldn't start the local server on port {self.redirect_port} "
                f"(is something else already using it?): {e}"
            ) from e

        server.timeout = timeout
        server.oauth_result = None  # type: ignore[attr-defined]

        try:
            # Block for one request, or up to `timeout` seconds.
            server.handle_request()
        finally:
            server.server_close()

        result = server.oauth_result  # type: ignore[attr-defined]
        if result is None:
            raise OAuthFlowError(
                f"Timed out after {timeout:.0f}s waiting for Google's redirect. "
                "Did the consent screen get completed in the browser?"
            )

        return result

    def get_token(self, force: bool = False) -> OAuthToken:
        """Return a cached token, silently refresh, or request interactive consent.

        Calls through this flow instance are serialized to prevent duplicate
        refreshes. Transient refresh failures propagate without discarding tokens.
        An invalid grant clears storage and falls back to consent only when
        allow_interactive=True. force=True skips both cache and refresh.
        """
        # Local import avoids the refresh module's OAuthFlowError dependency cycle.
        from .refresh import refresh_access_token

        with self._token_lock:
            if not force:
                existing = self.store.get_token()
                if existing is not None:
                    if not existing.is_expired:
                        return existing
                    if existing.refresh_token:
                        try:
                            return refresh_access_token(
                                existing,
                                self.client_id,
                                self.client_secret,
                                self.store,
                                token_uri=self.token_uri,
                            )
                        except OAuthFlowError as exc:
                            if (
                                exc.error_code != "invalid_grant"
                                or not self.allow_interactive
                            ):
                                raise
            if not self.allow_interactive:
                raise OAuthFlowError(
                    "Interactive authorization is disabled; authorize this account "
                    "interactively before using it in a background process."
                )
            return self.authorize()
