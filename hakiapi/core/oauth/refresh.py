"""
Handles the OAuth 2.0 token refresh lifecycle.
"""

import math
import time
from typing import Any

import requests

from .google import GOOGLE_TOKEN_URI, OAuthFlowError
from .token_store import OAuthToken, TokenStore


def refresh_access_token(
    token: OAuthToken,
    client_id: str,
    client_secret: str,
    store: TokenStore,
    token_uri: str = GOOGLE_TOKEN_URI,
) -> OAuthToken:
    """
    Uses an existing refresh token to securely obtain a fresh access token
    from Google without requiring user interaction.

    If the refresh request fails due to an invalid or revoked grant, the
    underlying TokenStore is automatically wiped so the system can cleanly
    fall back to a full interactive authorization flow on the next attempt.
    """
    if not token.refresh_token:
        raise ValueError("Cannot refresh an OAuthToken that has no refresh_token.")

    try:
        response = requests.post(
            token_uri,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": token.refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=30,
        )
    except requests.RequestException as e:
        raise OAuthFlowError(
            f"Could not reach Google's token endpoint for refresh: {e}"
        ) from e

    if not response.ok:
        try:
            error_payload = response.json()
        except ValueError:
            error_payload = {}
        error_code = (
            error_payload.get("error") if isinstance(error_payload, dict) else None
        )
        # Only a definitive invalid_grant invalidates credentials. Outages,
        # throttling, malformed responses and client configuration errors do not.
        revoked = response.status_code in (400, 401) and error_code == "invalid_grant"
        if revoked:
            store.delete_token()
        raise OAuthFlowError(
            f"Token refresh failed ({response.status_code})."
            + (
                " Refresh grant was revoked or expired."
                if revoked
                else " Saved token retained."
            ),
            status_code=response.status_code,
            error_code="invalid_grant" if revoked else None,
        )

    try:
        payload: dict[str, Any] = response.json()
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("access_token"), str)
            or not payload["access_token"]
        ):
            raise ValueError("Missing access token")
        expires_in = payload.get("expires_in")
        if expires_in is not None:
            expires_in = float(expires_in)
            if not math.isfinite(expires_in) or expires_in <= 0:
                raise ValueError("Invalid token lifetime")
        if "refresh_token" in payload and (
            not isinstance(payload["refresh_token"], str)
            or not payload["refresh_token"]
        ):
            raise ValueError("Invalid refresh token")
        if "scope" in payload and not isinstance(payload["scope"], str):
            raise ValueError("Invalid scope")
    except (ValueError, TypeError, OverflowError) as exc:
        raise OAuthFlowError(
            "Token refresh returned an invalid payload. Saved token retained."
        ) from exc

    new_refresh_token = payload.get("refresh_token", token.refresh_token)

    # Calculate the exact timestamp when this new access token will die
    expires_at = time.time() + expires_in if expires_in is not None else None

    granted_scope = payload.get("scope")
    scopes = granted_scope.split() if granted_scope else list(token.scopes)

    # Reconstruct the validated token state
    new_token = OAuthToken(
        access_token=payload["access_token"],
        refresh_token=new_refresh_token,
        expires_at=expires_at,
        scopes=scopes,
    )

    # Persist the new state immediately so subsequent runs use the fresh token
    store.save_token(new_token)

    return new_token
