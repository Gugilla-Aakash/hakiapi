import contextlib
import time
from collections.abc import Collection
from types import TracebackType
from typing import Any, TypeVar

import requests
from requests.auth import AuthBase
from typing_extensions import Self

from .circuit_breaker import CircuitBreaker, _Permit
from .exceptions import (
    AuthenticationError,
    ClientError,
    HakiAPIError,
    RateLimitError,
    RequestTimeoutError,
    ServerError,
)
from .governor import PredictiveGovernor
from .retry import create_retry_adapter
from .tool_exports import ToolExportMixin

T = TypeVar("T", bound="BaseAPIClient")


class BaseAPIClient(ToolExportMixin):
    def __init__(
        self,
        base_url: str,
        auth: AuthBase | tuple[str, str] | None = None,
        timeout: float = 10.0,
        circuit_breaker: CircuitBreaker | None = None,
        enable_circuit_breaker: bool = True,
        governor: PredictiveGovernor | None = None,
        enable_governor: bool = True,
        max_retries: int = 3,
        backoff_factor: float = 1.0,
        allowed_methods: Collection[str] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

        # Wire Circuit Breaker
        self.enable_circuit_breaker = enable_circuit_breaker
        self.circuit_breaker = (
            circuit_breaker or CircuitBreaker() if enable_circuit_breaker else None
        )

        # Wire Predictive Governor
        self.enable_governor = enable_governor
        self.governor = governor or PredictiveGovernor() if enable_governor else None

        self.session = requests.Session()

        if auth is not None:
            self.session.auth = auth

        adapter = create_retry_adapter(
            total_retries=max_retries,
            backoff_factor=backoff_factor,
            allowed_methods=allowed_methods,
        )
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def _request(
        self, method: str, endpoint: str, raw_response: bool = False, **kwargs: Any
    ) -> Any:
        breaker = self.circuit_breaker
        permit = breaker.acquire() if breaker else None
        try:
            return self._request_with_permit(
                method, endpoint, raw_response, permit, **kwargs
            )
        finally:
            if breaker and permit:
                breaker.release(permit)

    def _request_with_permit(
        self,
        method: str,
        endpoint: str,
        raw_response: bool,
        permit: _Permit | None,
        **kwargs: Any,
    ) -> Any:
        # 2. Pre-Flight Rate-Limit Governor Check: Local sleep pacing to prevent 429
        if self.governor:
            wait_time = self.governor.get_wait_time(self.base_url)
            if wait_time > 0:
                time.sleep(wait_time)

        full_url = f"{self.base_url}/{endpoint.lstrip('/')}"
        request_timeout = kwargs.pop("timeout", self.timeout)

        # 3. Execute Request with Circuit State Tracking
        try:
            response = self.session.request(
                method=method,
                url=full_url,
                timeout=request_timeout,
                **kwargs,
            )
        except requests.exceptions.Timeout as e:
            if self.circuit_breaker and permit:
                self.circuit_breaker.release(permit, success=False)
            raise RequestTimeoutError(
                message="Request timed out.",
                timeout_duration=float(request_timeout) if request_timeout else None,
            ) from e
        except requests.exceptions.RequestException as e:
            if self.circuit_breaker and permit:
                self.circuit_breaker.release(permit, success=False)
            raise HakiAPIError(message=str(e)) from e

        # 4. Update Governor with Response Headers
        if self.governor:
            self.governor.update_from_headers(self.base_url, dict(response.headers))

        # 5. Handle Server Errors (Trips Circuit)
        if response.status_code >= 500:
            if self.circuit_breaker and permit:
                self.circuit_breaker.release(permit, success=False)
            raise ServerError(
                message=f"HTTP {response.status_code} Server Error",
                status_code=response.status_code,
                response=response,
            )

        # 6. Success / Client-side Response (Proves Server is Healthy -> Reset Circuit)
        if self.circuit_breaker and permit:
            self.circuit_breaker.release(permit, success=True)

        # Rate limiting
        if response.status_code == 429:
            retry_after_str = response.headers.get("Retry-After")
            retry_after = None
            if retry_after_str:
                with contextlib.suppress(ValueError):
                    retry_after = float(retry_after_str)

            raise RateLimitError(
                message="Rate limit exceeded.",
                status_code=response.status_code,
                retry_after=retry_after,
                response=response,
            )

        # Authentication
        if response.status_code in (401, 403):
            raise AuthenticationError(
                message="Authentication failed.",
                status_code=response.status_code,
                response=response,
            )

        # Client errors (4xx)
        if 400 <= response.status_code < 500:
            raise ClientError(
                message=f"HTTP {response.status_code} Client Error",
                status_code=response.status_code,
                response=response,
            )

        if raw_response:
            return response

        try:
            return response.json()
        except ValueError:
            return response.text

    def get(self, endpoint: str, **kwargs: Any) -> Any:
        return self._request("GET", endpoint, **kwargs)

    def post(self, endpoint: str, **kwargs: Any) -> Any:
        return self._request("POST", endpoint, **kwargs)

    def put(self, endpoint: str, **kwargs: Any) -> Any:
        return self._request("PUT", endpoint, **kwargs)

    def delete(self, endpoint: str, **kwargs: Any) -> Any:
        return self._request("DELETE", endpoint, **kwargs)

    def patch(self, endpoint: str, **kwargs: Any) -> Any:
        return self._request("PATCH", endpoint, **kwargs)
