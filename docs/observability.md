# Observability

Every live response carries Discogs' `X-Discogs-Ratelimit`, `X-Discogs-Ratelimit-Used` and
`X-Discogs-Ratelimit-Remaining` headers. `client.ratelimit` holds them as a `RateLimit(limit, used, remaining)`
parsed from the most recent **network** response, recorded as it arrives, so a response the SDK then retries, such as
a 429, updates it too: a cache hit never touches it, and a response without the headers leaves the last known value
in place. It is `None` until the first live response.

`on_request` receives exactly one `RequestEvent` per logical request, invoked synchronously before the call returns or
raises, so the event exists even when the call raises. That holds for every ending listed below. A call ended any other
way emits none: a `CacheError` from a cache that cannot be opened (see [Caching](caching.md)) ends it before any event,
and so does a cancellation, a `KeyboardInterrupt` or an exception the SDK does not handle (such as an `HTTPStatusError`
from an injected client's response hook), unless it is the last ending below. The endings are:

- a cache hit: `source="cache"`, `attempts=0`;
- a final network response, success or error status: `source="network"`, with its `status_code`;
- a transport failure (the call raises `DiscogsConnectionError`): `source="network"`, `status_code=None`,
  `error="DiscogsConnectionError"`, and `attempts` counting every attempt sent, the failed ones included;
- a request `cache_only()` refuses (the call raises `CacheMissError`): `source="miss"`, `status_code=None`,
  `attempts=0`, `error="CacheMissError"`;
- a request whose first attempt a [request budget](errors-and-retries.md#request-budgets) refuses (the call raises
  `RequestBudgetExhaustedError`): `source="refused"`, `status_code=None`, `attempts=0`,
  `error="RequestBudgetExhaustedError"`;
- a retry a request budget refuses (the call raises `RequestBudgetExhaustedError`): `source="network"`, with the
  `status_code` and `ratelimit` of the last attempt (`None` when it ended in a transport failure), `attempts` counting
  the attempts sent, and `error="RequestBudgetExhaustedError"`;
- a call inside a [request budget](errors-and-retries.md#request-budgets) ended after its first attempt by a
  cancellation, a `KeyboardInterrupt` or another exception the SDK does not handle: `source="network"`, with the
  `status_code` and `ratelimit` of its last attempt if it got a response, `attempts` counting the attempts sent, and
  `error` naming that exception (`"CancelledError"`, `"KeyboardInterrupt"`, ...). The exception then propagates
  unchanged. Without a budget such a call emits no event.

Intermediate retried attempts do not emit; the one event carries `attempts`. A cache hit rejected because the entry no
longer parses (see [Caching](caching.md)) adds no event: the call's event describes how it ended, the network fetch
that replaced the entry or, inside `cache_only()`, the miss. Exceptions raised by the callback propagate unchanged,
except while it reports a budgeted call ended by a cancellation, a `KeyboardInterrupt` or another exception the SDK does
not handle, which then propagates instead; keep it cheap and never block in it, because the async client calls it from
the event loop.

| Field | Meaning |
|---|---|
| `method` | Upper-case HTTP method |
| `url` | Fully resolved URL, query string included |
| `status_code` | Status of the cached response on a hit, otherwise of the response to the call's last attempt; `None` without one (a transport failure, a miss, a refused first attempt) |
| `source` | `"network"`, `"cache"`, `"miss"` or `"refused"` |
| `elapsed_ms` | Final network attempt, or the cache lookup (`0.0` for a miss or a refused first attempt that needed no lookup) |
| `attempts` | Network attempts sent for this call, failed ones included, at most `max_retries + 1` (`1` = no retry, `4` = the default limit reached); `0` on a cache hit, a miss or a refused first attempt |
| `stored` | Whether this call wrote the response to the cache; a body the SDK parses is written only once it has parsed, a read still in flight when the cache was cleared writes nothing, and a store the cache raised on (logged as a warning) counts as nothing written |
| `cache_age_seconds` | Seconds since storage at lookup, even for a rejected entry. `None` when the age is unknown, no entry was found or the lookup was skipped |
| `cache_age_rejected` | `True` only when [`cache_max_age()`](caching.md#limit-response-age-for-one-operation) rejected an entry as too old or of unknown age. The same event reports the final outcome (`"network"`, `"miss"` or `"refused"`) |
| `ratelimit` | `RateLimit` from the final response; always `None` without a live response |
| `error` | Class name of the exception the call raises when `status_code` does not account for it (`"DiscogsConnectionError"`, `"CacheMissError"`, `"RequestBudgetExhaustedError"`, or the exception that ended a call inside a request budget the SDK does not handle, such as `"CancelledError"`); `None` otherwise, an error status included |

A minimal pacing loop, for a client created without `pace_requests=True`, which paces itself (see
[Pacing](errors-and-retries.md#pacing)):

```python
import time

from discogs_sdk import Discogs

client = Discogs(
    token="...", on_request=lambda e: print(e.source, e.status_code, e.elapsed_ms)
)
title = client.releases.get(352665).title  # lazy — the GET fires here
if client.ratelimit and client.ratelimit.remaining < 10:
    time.sleep(60)
```

## Cancelling before a send

If a caller can lose interest while a lookup is reading the cache or waiting to retry, pass `before_send` to
`Discogs` or `AsyncDiscogs`. Both call it synchronously with no arguments after any wait and just before each
attempt, including retries. Keep it nonblocking. Return normally to continue, or raise to stop the call:

```python
from threading import Event

from discogs_sdk import Discogs


class LookupCancelled(Exception):
    pass


cancelled = Event()  # Another thread can call cancelled.set().


def check_cancelled() -> None:
    if cancelled.is_set():
        raise LookupCancelled


with Discogs(token="...", before_send=check_cancelled) as client:
    title = client.releases.get(352665).title
```

A cache hit or a cache-only miss skips the check. The check runs **before** the request budget decides whether
to allow the attempt. If it raises, the exception propagates without a retry or a charge. No `on_request` event
is emitted for a cancelled first attempt. If a budget covered earlier attempts of this call, their one event
still reports them. Without a budget, a cancelled retry emits no event. The check cannot interrupt a send
already in progress or undo an earlier attempt.
