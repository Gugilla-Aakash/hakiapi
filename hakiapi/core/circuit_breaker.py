from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from functools import wraps
from typing import Any, TypeVar

from .exceptions import HakiAPIError

T = TypeVar("T")


class CircuitState(Enum):
    CLOSED = "CLOSED"  # Normal operation: requests flow through
    OPEN = "OPEN"  # Failing fast: requests are blocked instantly
    HALF_OPEN = "HALF_OPEN"  # Testing recovery: a single trial request is allowed


class CircuitOpenError(HakiAPIError):
    """Raised when an API call is blocked because the circuit breaker is OPEN."""

    def __init__(
        self,
        message: str = "Circuit breaker is OPEN. Request blocked.",
        retry_after: float | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(message=message, **kwargs)
        self.retry_after = retry_after


@dataclass
class _Permit:
    generation: int
    probe: bool
    completed: bool = False


class CircuitBreaker:
    """
    Thread-safe implementation of the Circuit Breaker pattern.

    Protects downstream services from cascading failures.
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout: float = 30.0,
        expected_exceptions: tuple[type[Exception], ...] = (HakiAPIError,),
    ) -> None:
        self.failure_threshold = max(1, failure_threshold)
        self.recovery_timeout = max(0.1, recovery_timeout)
        self.expected_exceptions = expected_exceptions

        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._last_failure_time = 0.0
        self._lock = threading.Lock()
        self._generation = 0
        self._probe_in_flight = False

    @property
    def state(self) -> CircuitState:
        with self._lock:
            if (
                self._state == CircuitState.OPEN
                # Check if recovery timeout has elapsed to transition to HALF_OPEN
                and time.monotonic() - self._last_failure_time >= self.recovery_timeout
            ):
                self._state = CircuitState.HALF_OPEN
            return self._state

    def acquire(self) -> _Permit:
        """Atomically admit a call, reserving the sole HALF_OPEN probe."""
        with self._lock:
            now = time.monotonic()
            if self._state == CircuitState.OPEN:
                remaining = self.recovery_timeout - (now - self._last_failure_time)
                if remaining > 0:
                    raise CircuitOpenError(retry_after=remaining)
                self._state = CircuitState.HALF_OPEN
            probe = self._state == CircuitState.HALF_OPEN
            if probe and self._probe_in_flight:
                raise CircuitOpenError("Circuit recovery probe is already in progress.")
            if probe:
                self._probe_in_flight = True
            return _Permit(self._generation, probe)

    def release(self, permit: _Permit, success: bool | None = None) -> None:
        """Record a call's final outcome once; None abandons it without a verdict.

        Results from calls admitted before an OPEN transition cannot close or
        otherwise change a newer circuit generation.
        """
        with self._lock:
            if permit.completed:
                return
            permit.completed = True
            if permit.generation != self._generation:
                return
            if permit.probe:
                self._probe_in_flight = False
            if success is None:
                return
            if success:
                self._failure_count = 0
                if permit.probe:
                    self._state = CircuitState.CLOSED
                    self._generation += 1
            else:
                self._failure_count += 1
                if permit.probe or self._failure_count >= self.failure_threshold:
                    self._state = CircuitState.OPEN
                    self._last_failure_time = time.monotonic()
                    self._generation += 1
                    self._probe_in_flight = False

    def __call__(self, func: Callable[..., T]) -> Callable[..., T]:
        """Wrap a synchronous function; always release an abandoned probe."""

        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> T:
            permit = self.acquire()
            try:
                result = func(*args, **kwargs)
            except self.expected_exceptions:
                self.release(permit, success=False)
                raise
            else:
                self.release(permit, success=True)
                return result
            finally:
                self.release(permit)

        return wrapper
