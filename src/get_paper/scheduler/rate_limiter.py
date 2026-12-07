"""Token-bucket rate limiter and quota-aware 429 classification."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime


class QuotaExceededError(RuntimeError):
    """Raised when an upstream API reports exhausted quota rather than transient throttling."""

    def __init__(self, message: str, reset_epoch: int | None = None) -> None:
        super().__init__(message)
        self.reset_epoch = reset_epoch

    @property
    def reset_at_iso(self) -> str | None:
        if self.reset_epoch is None:
            return None
        return (
            datetime.fromtimestamp(self.reset_epoch, tz=UTC)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )


@dataclass
class RateLimitInfo:
    limit: int | None = None
    remaining: int | None = None
    reset_epoch: int | None = None
    retry_after: float | None = None
    quota_exceeded: bool = False


def _to_int(val: str | None) -> int | None:
    if val is None:
        return None
    try:
        return int(float(val.strip()))
    except (ValueError, TypeError):
        return None


def _to_float(val: str | None) -> float | None:
    if val is None:
        return None
    try:
        return float(val.strip())
    except (ValueError, TypeError):
        return None


def parse_rate_limit_headers(headers: Mapping[str, str]) -> RateLimitInfo:
    """Parse standard X-RateLimit-*, Retry-After, and Elsevier X-ELS-Status headers."""
    lower = {k.lower(): v for k, v in headers.items()}
    els_status = lower.get("x-els-status", "")
    quota_exceeded = "QUOTA_EXCEEDED" in els_status.upper()

    remaining = _to_int(lower.get("x-ratelimit-remaining"))
    if remaining is not None and remaining <= 0 and "x-ratelimit-reset" in lower:
        # Treat explicit zero remaining with reset header on 429 as quota exhaustion
        quota_exceeded = quota_exceeded or True

    return RateLimitInfo(
        limit=_to_int(lower.get("x-ratelimit-limit")),
        remaining=remaining,
        reset_epoch=_to_int(lower.get("x-ratelimit-reset")),
        retry_after=_to_float(lower.get("retry-after")),
        quota_exceeded=quota_exceeded,
    )


class TokenBucketRateLimiter:
    """Simple thread-safe monotonic rate limiter for polite API usage."""

    def __init__(
        self,
        requests_per_second: float = 5.0,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if requests_per_second <= 0:
            raise ValueError("requests_per_second must be positive")
        self.min_interval = 1.0 / requests_per_second
        self._clock = clock_fn
        self._sleep = sleep_fn
        self._lock = threading.Lock()
        self._last_request_at: float | None = None

    def acquire(self) -> float:
        """Wait if necessary to honor the configured RPS. Returns seconds slept."""
        with self._lock:
            now = self._clock()
            slept = 0.0
            if self._last_request_at is not None:
                elapsed = now - self._last_request_at
                if elapsed < self.min_interval:
                    slept = self.min_interval - elapsed
                    self._sleep(slept)
                    now = self._clock()
            self._last_request_at = now
            return slept

    def backoff_sleep(
        self, attempt: int, retry_after: float | None = None, cap: float = 30.0
    ) -> float:
        """Sleep using Retry-After when supplied, otherwise exponential backoff."""
        seconds = (
            retry_after if (retry_after is not None and retry_after > 0) else min(2**attempt, cap)
        )
        seconds = min(seconds, cap)
        self._sleep(seconds)
        return seconds
