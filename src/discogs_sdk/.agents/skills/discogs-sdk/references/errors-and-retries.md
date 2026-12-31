<!-- Generated from docs/errors-and-retries.md by scripts/generate_skill_refs.py for main; do not edit. -->

# Errors and retries

## Rate limits and retries

> [!NOTE]
> Discogs allows 60 requests/minute, measured as a moving average over the last 60 seconds. By default the SDK does not
> pace your requests ([Pacing](#pacing) is opt-in): it retries a rate-limited **read** a bounded number of times (`max_retries`, default 3), honouring
> `Retry-After` (seconds or an HTTP-date) up to 60 seconds. A longer `Retry-After` is not slept through: the error is
> raised immediately and you decide whether to wait. `RateLimitError.retry_after` carries the raw header value and
> `retry_after_seconds` the delay it asks for, parsed the way the SDK parses it (decimal seconds or an HTTP-date,
> measured when the error is raised; `None` when the header is missing or unusable). Sustained traffic above the limit
> still needs pacing, yours or the SDK's, and you can still receive `RateLimitError` once the retries are exhausted.

> [!WARNING]
> Mutations are not replayed. A `POST`, `PUT` or `DELETE` is retried only when the failure proves the request never
> reached the server, such as a refused connection. After a read timeout, a dropped connection or a 5xx the change may
> already have been committed, so the SDK raises instead of sending it again — the remote outcome is genuinely unknown
> and only you can decide how to reconcile it.

Every transport failure surfaces as `DiscogsConnectionError`, chained to the underlying `httpx2` error
(`exc.__cause__`). Reads retry the transient ones: network errors, timeouts, and a keep-alive connection the server
closed (`RemoteProtocolError`). Failures that would repeat identically — `LocalProtocolError`, `UnsupportedProtocol`,
`ProxyError`, `DecodingError`, `TooManyRedirects` — are raised at once for every method. `exc.transient` records that
classification, so you can tell "try again later" from "fix your setup" without importing `httpx2`: it is `True`
exactly when a read failing the same way would be retried, even if the failed request was a mutation the SDK did not
replay.

`max_retries=N` allows up to N + 1 attempts for one call; [Configuration](https://github.com/jmfontaine/discogs-sdk/blob/main/docs/configuration.md) has its default and bounds.
The client reads the limit once before the first attempt. Changing `client.max_retries` in `before_send` affects
later calls, not the one in progress.
A read is retried on 429, 500, 502, 503 and 504 and on the transient transport failures above. Fewer attempts are sent
when:

- the failure is not retryable: any other status, or a transport failure that would repeat identically;
- the request is a mutation and the failure may have reached the server (see the warning above);
- a `Retry-After` exceeds 60 seconds, which raises at once.

Before each retry the SDK sleeps for the response's `Retry-After` when it carries a usable one: a finite,
non-negative number of seconds or an HTTP-date. Otherwise, after a transport failure or a response without a usable
`Retry-After`, it backs off exponentially: `min(2**attempt, 60) + random.random()` seconds, where `attempt` is the
zero-based index of the attempt that just failed. The default three retries therefore wait 1, 2 and 4 seconds, each
plus up to one second of random jitter.

The `attempts` field of [`RequestEvent`](https://github.com/jmfontaine/discogs-sdk/blob/main/docs/observability.md) reports how many were sent.

## Pacing

Create the client with `pace_requests=True` to have it wait out a spent rate limit instead of sending into it:

```python
from discogs_sdk import Discogs

client = Discogs(pace_requests=True)
print(
    client.releases.get(352665).title
)  # waits first if the last response said 0 remaining
```

- **The waiting rule.** A response whose `X-Discogs-Ratelimit-Remaining` is `0`, or any 429, opens a pacing window,
  and the client's next network attempt waits until the window ends. A 429 with a usable `Retry-After` opens a window
  of that length; any other opens one of 60 seconds, the span over which Discogs averages its limit. The latest such
  response sets the window, a 429 even with retries disabled or no rate-limit headers. A wait already under way checks
  the window again when it ends, and waits again if a later response extended it; a later, shorter window does not cut
  it short.
- **No indefinite waits.** A window always ends: a response other than a 429 without the rate-limit headers, or a
  stale `client.ratelimit` still reporting `0`, never opens or extends one, and no wait waits for a new response.
- **Bounded.** No window lasts more than 60 seconds, the same bound the SDK puts on a `Retry-After` it waits for. A
  429 whose `Retry-After` is above 60 seconds still raises `RateLimitError` at once, without a retry; the next call
  then waits 60 seconds and sends, and may receive another 429 if Discogs meant the longer wait.
- **Retries.** Pacing adds no attempt and changes no retry rule: `max_retries`, `Retry-After` handling and the
  rule never to replay a write stay as they are. A retry waits once, for the longer of its retry delay and the
  window. OAuth requests are signed after the wait.
- **What never waits.** A cache hit and a request `cache_only()` refuses never wait. An attempt a
  [request budget](#request-budgets) would refuse is refused at once, without waiting.
- **Observability.** The wait is not part of the request: it adds no [request event](https://github.com/jmfontaine/discogs-sdk/blob/main/docs/observability.md), and
  `elapsed_ms` measures the network attempt only. A wait is logged at INFO level on the `discogs_sdk` logger.
- **Interrupting a wait.** `Discogs` waits with `time.sleep()`, so Ctrl+C (`KeyboardInterrupt`) ends it; `AsyncDiscogs`
  waits with `asyncio.sleep()`, which never blocks the event loop and ends when the task is cancelled, for example by
  `asyncio.timeout()`. Either way the attempt it was waiting for is not sent. An async lazy proxy fetches in a task of
  its own, shared by everyone awaiting it ([Concurrency](https://github.com/jmfontaine/discogs-sdk/blob/main/docs/concurrency.md)): cancelling one awaiter leaves the fetch to
  the others, and once the last is cancelled the fetch stops at its pacing wait, the one under way or the next, a paced
  retry included, without sending. It is not charged to a request budget for the attempt it never sent, and the
  proxy can be awaited again, which starts a fresh fetch. Attempts already sent stand, and a wait with no pacing in it
  (an ordinary retry delay) still runs to its end, as below.
- **Sharing.** The window belongs to the client: every thread or task using it waits for the same window, so share one
  client to coordinate them. Separate clients, other processes and other programs using the same credentials do
  not see each other's windows, and their requests count against the same Discogs allowance, so they can still
  receive a 429.

## Request budgets

`max_retries` bounds the attempts of one call. To bound a whole operation, wrap it in `client.request_budget(n)`
(`async with` on `AsyncDiscogs`): inside the block the client sends at most `n` network attempts, across every call,
lazy lookup and page.

```python
from discogs_sdk import Discogs, RequestBudgetExhaustedError

client = Discogs()

with client.request_budget(20) as budget:
    try:
        print(client.releases.get(352665).title)
    except RequestBudgetExhaustedError as exc:
        print(f"Stopped after {exc.attempts} attempt(s); last failure: {exc.__cause__}")
print(f"{budget.used} sent, {budget.remaining} left")
```

- **What costs one.** Every network attempt: a first attempt, a retry and a failed connection alike. A cache hit and a
  request `cache_only()` refuses cost nothing, even once the budget is spent.
- **What a refusal does.** An attempt the budget cannot afford is not sent, and the call raises
  `RequestBudgetExhaustedError`. The error's `attempts` counts the attempts the call had already sent (`0` when the
  budget refused the first) and `limit` the refusing budget's limit. When the budget refused a retry, `__cause__` holds
  the error the call would have raised without retrying, such as a `RateLimitError` or a `DiscogsConnectionError`. A
  call whose last affordable attempt succeeds returns normally, and a call that ends without a retry due (a 404,
  exhausted retries, a write the SDK does not replay) raises its own error, not a budget error.
- **No wait for a refused retry.** A retry the budget can no longer afford is refused at once, without the wait before
  it. The budget is checked again after the wait, so a retry whose allowance concurrent work spent meanwhile is
  refused then.
- **Counting.** `budget.used` and `budget.remaining` change as attempts are charged, just before each is sent. Each
  call still emits one request event: once every call drawing from the budget has finished, including tasks that
  outlive the block, the `attempts` of their events add up to `used`. That holds even when a cancellation, an
  interruption or an exception the SDK does not handle ends a call early. If the call had already been charged for an
  attempt, its event counts every attempt charged; if it had not, the call spends nothing and emits no event.
  [Observability](https://github.com/jmfontaine/discogs-sdk/blob/main/docs/observability.md) describes the event's fields and how it reports an interrupted call.
  To cancel after a cache lookup or wait without spending another request, use
  [`before_send`](https://github.com/jmfontaine/discogs-sdk/blob/main/docs/observability.md#cancelling-before-a-send).
- **What a budget cannot see.** It counts the attempts the SDK makes. An injected `http_client` whose transport
  retries a connection or whose own authentication answers a challenge with a second request can send more within
  one attempt (see [Custom HTTP clients](https://github.com/jmfontaine/discogs-sdk/blob/main/docs/http-clients.md)).
- **Scope.** A budget limits the client it was opened on, and only requests made in the current execution context, like
  `no_cache()` ([Concurrency](https://github.com/jmfontaine/discogs-sdk/blob/main/docs/concurrency.md) explains how tasks and threads share one). Outside the block nothing
  changes.
- **Nesting.** An attempt is charged to every enclosing budget of the client, and refused when any of them is spent:
  an inner budget can lower an outer limit, never lift it.

`releases_added_since(max_requests=N)` runs inside a budget of `N`, nested in any budget around the call. When either
refuses a send, the helper returns the releases found so far with `complete=False` instead of raising.

## Settling an ambiguous write

When a `POST`, `PUT` or `DELETE` fails with `DiscogsConnectionError` (a timeout, a dropped connection) or a 5xx, the
change may or may not have been made, and the SDK will not send it again. Settle the outcome by reading, not by
resubmitting:

- Poll for a bounded time, each time with a new proxy or a new `.list()` iterator inside `client.no_cache()`. A
  proxy that already fetched never refetches, and outside `no_cache()` a read may be served from the cache.
- Discogs serves stale reads after a write: a change has taken from 17 to 37 seconds to appear. One read that does not
  show the change does not prove the write failed.
- If polling cannot establish the outcome, report it as unknown. Resubmitting a create blindly can make a duplicate.

The SDK has no automatic reconciliation. A sketch for a want:

```python
import time

from discogs_sdk import Discogs, DiscogsAPIError, DiscogsConnectionError

client = Discogs()
user = client.users.get(client.user.identity().username)


def want_listed(release_id: int) -> bool:
    with client.no_cache():  # a new iterator, every page from Discogs
        return any(want.id == release_id for want in user.wantlist.list())


ambiguous = False
try:
    user.wantlist.create(release_id=352665)
except DiscogsConnectionError:
    ambiguous = True  # timed out or dropped: the PUT may have landed
except DiscogsAPIError as exc:
    if exc.status_code < 500:
        raise  # a 4xx is a definite refusal
    ambiguous = True

if ambiguous:
    deadline = time.monotonic() + 120
    while not want_listed(352665):
        if time.monotonic() > deadline:
            print("Unknown whether the want was added; check again later")
            break
        time.sleep(10)
```

Each poll here pages through the whole wantlist, so keep the interval wide on a large one.

## Error handling

```python
from discogs_sdk import AuthenticationError, Discogs, NotFoundError, RateLimitError

client = Discogs()

try:
    release = client.releases.get(999999999)
    _ = release.title
except NotFoundError as exc:
    print(f"Not found: {exc.method} {exc.url}")
except RateLimitError as exc:
    if exc.retry_after_seconds is not None:  # parsed Retry-After; .retry_after is raw
        print(f"Rate limited, retry after {exc.retry_after_seconds:g}s")
    if exc.ratelimit:  # the 429's own X-Discogs-Ratelimit* headers, when present
        print(f"{exc.ratelimit.used}/{exc.ratelimit.limit} used this window")
except AuthenticationError:
    print("Bad credentials")
```

Every `DiscogsAPIError` names the request that failed: `exc.method` (upper-case) and
`exc.url` (fully resolved, query string included, as in `RequestEvent.url`), so an
error raised while iterating a listing points at the page that failed. `exc.ratelimit`
holds the `RateLimit` from the failing response's `X-Discogs-Ratelimit*` headers for
any status, or `None` when they are missing. All three are `None` on an exception you
construct yourself without them.

The full exception hierarchy:

```
DiscogsError
├── DiscogsConnectionError
├── CacheMissError
├── CacheError
├── RequestBudgetExhaustedError
└── DiscogsAPIError
    ├── AuthenticationError  (401)
    ├── ForbiddenError       (403)
    ├── NotFoundError        (404)
    ├── ValidationError      (422)
    └── RateLimitError       (429)
```

The OAuth helpers in `discogs_sdk.oauth` (`get_request_token`, `get_access_token`
and their `async_` variants) raise from the same hierarchy: an error status maps as
above (401 → `AuthenticationError`, 400 → `DiscogsAPIError`, …), a transport failure
raises `DiscogsConnectionError`, and a successful response missing either
`oauth_token` or `oauth_token_secret` raises `DiscogsAPIError` naming any
`oauth_problem`. They never retry: the access-token exchange is sent at most once.

`client.exports.request()` and `client.uploads.create()`, `change()` and `delete()`
return the new job's id, read from the `Location` header of the response, for
`exports.get()`, `exports.download()` and `uploads.get()`. A successful response
whose `Location` is missing or does not end in an integer raises `DiscogsAPIError`
with that 2xx status: Discogs accepted the request, so the job probably exists. Find
it with `exports.list()` or `uploads.list()` instead of submitting again.

Only a 2xx response is a success. Any other final status, a redirect or
`304 Not Modified` included, raises `DiscogsAPIError` with that status, and the SDK
never follows a redirect (see [Custom HTTP clients](https://github.com/jmfontaine/discogs-sdk/blob/main/docs/http-clients.md)).

`str(exc)` on a `DiscogsAPIError` is a short summary, `"<status>: <message>"`. The
message is the body's `message` when that is a non-empty string, otherwise the body
itself, cut to 500 characters so a gateway error page does not flood logs; the errors
above that the SDK raises on a 2xx, and those for a 1xx or 3xx status, describe the
problem instead. The full payload stays in `exc.response_body`.

Every SDK exception survives `pickle`, `copy.copy` and `copy.deepcopy` with its
attributes (`status_code`, `response_body`, `retry_after`, `retry_after_seconds`,
`ratelimit`, `method`, `url`, `transient`, `operation`, `path`, `attempts`, `limit`, `budget`) and any notes, so an error
raised in a `ProcessPoolExecutor` or `multiprocessing` worker reaches the parent as the
same class. As with any pickled exception, `__cause__`, `__context__` and the traceback
are not carried over. `retry_after_seconds` keeps the value computed when the error was
raised.

A paginated iterator that raises keeps its place, and a page with the wrong shape raises `DiscogsError`; see
[When a page fails](pagination.md#when-a-page-fails).

### Exceptions outside `DiscogsError`

Apart from the `ValueError`s that reject invalid arguments, such as incomplete
credentials, the SDK lets three exceptions through on purpose, and
`except DiscogsError` catches none of them:

- `json.JSONDecodeError` (a `ValueError`) when a 2xx response that the SDK reads as
  JSON has a body that is not JSON; a body that is not even UTF-8 raises
  `UnicodeDecodeError`, also a `ValueError`. Error statuses are mapped before the
  endpoint parses the body, and a success is not an API error, so the SDK raises the
  parse failure instead of a fallback value.
- `pydantic.ValidationError` (a `ValueError`) when a 2xx JSON body does not fit the
  model, such as a release whose `id` is not a number, or a price suggestion whose
  condition is not a price. The response was a success, so this is a parsing failure
  rather than an API error. Only the envelope around a list, a page or the plain list
  of collection folders or custom fields, is checked by the SDK itself (see
  [Pagination](pagination.md#when-a-page-fails)); its items go to Pydantic like any
  other model.
- `FileNotFoundError` (an `OSError`) from `client.uploads.create()`, `change()` or
  `delete()` when `file` names a path that does not exist. The file is read before
  any request is sent, so there is no response to map.

Transport failures are not among them: they surface as `DiscogsConnectionError`, as
described under [Rate limits and retries](#rate-limits-and-retries).

Two unrelated classes are named `ValidationError`. `discogs_sdk.ValidationError` is
the HTTP 422 `DiscogsAPIError` above and is not a `ValueError`;
`pydantic.ValidationError` is the model parsing failure. Imported under the same
name, one silently shadows the other, so alias them:

```python
from discogs_sdk import ValidationError as ApiValidationError
from pydantic import ValidationError as ModelValidationError
```
