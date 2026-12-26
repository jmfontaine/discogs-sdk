"""Structured request observability: rate-limit headers and per-request events.

Stdlib-only so ``_exceptions`` can import it without a cycle.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

_LIMIT = "x-discogs-ratelimit"
_USED = "x-discogs-ratelimit-used"
_REMAINING = "x-discogs-ratelimit-remaining"


@dataclass(frozen=True, slots=True)
class RateLimit:
    """Discogs rate-limit headers from one live response.

    Attributes:
        limit: Requests allowed per window (``X-Discogs-Ratelimit``).
        used: Requests made in the current window (``X-Discogs-Ratelimit-Used``).
        remaining: Requests left in the current window
            (``X-Discogs-Ratelimit-Remaining``).
    """

    limit: int
    used: int
    remaining: int

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> RateLimit | None:
        """Parse the three headers; ``None`` unless all are present and integers.

        Header names are matched case-insensitively.
        """
        lowered = {k.lower(): v for k, v in headers.items()}
        try:
            return cls(
                int(lowered[_LIMIT]), int(lowered[_USED]), int(lowered[_REMAINING])
            )
        except (KeyError, ValueError):
            return None


@dataclass(frozen=True, slots=True)
class RequestEvent:
    """One logical request as seen by the client; emitted once per call.

    Every call that reaches the request stage and ends in one of these ways emits
    exactly one, before it returns or raises: after a cache hit, after the final network response, after
    the final transport failure (the call then raises ``DiscogsConnectionError``),
    when ``cache_only()`` refuses the request (the call then raises
    ``CacheMissError``) and when a request budget refuses an attempt (the call
    then raises ``RequestBudgetExhaustedError``). A call ended any other way, by
    cancellation, ``KeyboardInterrupt`` or an exception the SDK does not handle
    (such as ``httpx2.HTTPStatusError`` from an injected client's response hook),
    emits none, unless a request budget is open and it has spent attempts: it
    then emits one ``"network"`` event naming that exception in ``error``, so a
    budget's events account for every attempt it charged. Retried attempts are folded into ``attempts``, and a cache
    hit rejected because it no longer parses adds no event of its own.

    Attributes:
        method: Upper-case HTTP method.
        url: Fully resolved request URL, query string included.
        status_code: HTTP status of the cached response on a cache hit,
            otherwise of the response to the call's last attempt; ``None`` when
            there is none (a transport failure, a refused cache-only lookup, a
            request budget refusing the first attempt).
        source: ``"network"`` for a call that sent at least one attempt: a live
            response, a transport failure, or a retry a request budget refused.
            ``"cache"`` for a cache hit, ``"miss"`` for a request ``cache_only()``
            refused, ``"refused"`` for a request whose first attempt a request
            budget refused.
        elapsed_ms: Duration of the final network attempt, or of the cache
            lookup (``0.0`` for a miss or a refused first attempt that needed
            none, such as a non-GET).
        attempts: Network attempts sent, failed ones included (``1`` means no
            retry); ``0`` on a cache hit, a miss or a refused first attempt.
        stored: Whether this call wrote the response to the cache.
        ratelimit: Rate limit reported by the response to the call's last
            attempt; always ``None`` without one.
        error: Class name of the exception the call raises when ``status_code``
            does not account for it (``"DiscogsConnectionError"``,
            ``"CacheMissError"``, ``"RequestBudgetExhaustedError"``, the last even
            after an error status whose retry was refused, or the exception that
            ended a budgeted call the SDK did not handle, such as
            ``"CancelledError"``); ``None`` otherwise, including for an error
            status the call raises as itself.
        cache_age_seconds: Seconds since the entry was stored, measured at
            lookup, even if rejected. ``None`` for an unknown age, no entry
            or no lookup.
        cache_age_rejected: Whether ``cache_max_age()`` rejected an entry as
            too old or of unknown age, regardless of the call's final source.
    """

    method: str
    url: str
    status_code: int | None
    source: Literal["network", "cache", "miss", "refused"]
    elapsed_ms: float
    attempts: int
    stored: bool
    ratelimit: RateLimit | None
    error: str | None = None
    cache_age_seconds: float | None = None
    cache_age_rejected: bool = False
