"""Retry configuration shared by the synchronous and asynchronous clients."""

from collections.abc import Collection
from typing import Any

from requests.adapters import HTTPAdapter
from typing_extensions import Self
from urllib3.exceptions import MaxRetryError
from urllib3.util import Retry

DEFAULT_RETRY_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE", "TRACE"})


def normalize_retry_methods(methods: Collection[str] | None) -> frozenset[str] | None:
    """None explicitly allows all methods; an empty collection allows none."""
    if isinstance(methods, str):
        raise TypeError("allowed_methods must be a collection of method names")
    return None if methods is None else frozenset(method.upper() for method in methods)


class _MethodRetry(Retry):
    """Apply method filtering to connection errors too, and respect empty sets."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        methods = kwargs.get("allowed_methods", DEFAULT_RETRY_METHODS)
        # urllib3 2.x warns about empty sets because its own interpretation is
        # "all methods". Our override consistently interprets them as "none".
        if methods is not None and not methods:
            kwargs["allowed_methods"] = None
        super().__init__(*args, **kwargs)
        self.allowed_methods = methods

    def _is_method_retryable(self, method: str) -> bool:
        return self.allowed_methods is None or method.upper() in self.allowed_methods

    def increment(
        self,
        method: str | None = None,
        url: str | None = None,
        response: Any = None,
        error: Exception | None = None,
        _pool: Any = None,
        _stacktrace: Any = None,
    ) -> Self:
        if (
            error is not None
            and method is not None
            and not self._is_method_retryable(method)
        ):
            raise MaxRetryError(_pool, url, error) from error
        return super().increment(method, url, response, error, _pool, _stacktrace)


def create_retry_adapter(
    total_retries: int = 3,
    backoff_factor: float = 1.0,
    status_forcelist: Collection[int] | None = None,
    allowed_methods: Collection[str] | None = None,
) -> HTTPAdapter:
    """Preserve legacy retries for all methods when allowed_methods is None.

    Pass DEFAULT_RETRY_METHODS to restrict retries to idempotent methods, or an
    empty collection to disable retries. Retried writes require a replayable
    body and an endpoint that makes repeated writes safe (for example, using a
    server-supported idempotency key).
    """
    if status_forcelist is None:
        status_forcelist = [429, 500, 502, 503, 504]
    retry_strategy = _MethodRetry(
        total=max(0, total_retries),
        backoff_factor=max(0.0, backoff_factor),
        status_forcelist=status_forcelist,
        allowed_methods=normalize_retry_methods(allowed_methods),
        other=0,
        raise_on_status=False,
    )
    return HTTPAdapter(max_retries=retry_strategy)
