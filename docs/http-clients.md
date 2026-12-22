# Custom HTTP clients

An injected `http_client` must be an `httpx2` client — the SDK is built on [httpx2](https://github.com/pydantic/httpx2),
Pydantic's maintained continuation of httpx. It owns its transport configuration and its lifecycle: `client.close()`
never closes it. SDK credentials, User-Agent and media type are still applied per request, so they describe the request
without mutating your client's defaults, and its own `httpx2.Auth` cannot replace credentials you gave the SDK.

An injected client's timeout is part of that transport configuration. The `timeout` argument only configures a client
the SDK creates, so `Discogs(http_client=httpx2.Client(timeout=99.0), timeout=1.0)` sends every request with the
injected client's 99-second timeout, even though `client.timeout` reports `1.0`. To control the timeout of an injected
client, set it on that client.

The SDK disables automatic redirects for every request it sends, reads and writes alike, overriding your client's
`follow_redirects` for those requests. A write's next hop would be sent after the first may already have made the
change, and a read's next hop would be an extra request that neither the request event nor a request budget, such as
`client.request_budget()` or the `max_requests` of `releases_added_since()`, counts. Any final response outside 2xx,
a redirect or `304 Not Modified` included, raises `DiscogsAPIError` with that status, so a redirected request raises
with the redirect status instead of requesting its target.

The SDK sees each attempt as one request. If your client's transport retries failed connections
(`httpx2.HTTPTransport(retries=...)`), or its own authentication answers a challenge with a second request, those
extra requests happen inside one attempt: request events, `max_retries` and request budgets count it once.

If a response hook calls `raise_for_status()`, the SDK propagates `httpx2.HTTPStatusError` without retrying.
The response still updates `client.ratelimit` when all three headers are present. With
[automatic pacing](errors-and-retries.md#pacing) enabled, a 429 or a response reporting zero remaining still makes
the next network attempt wait, with or without a request budget.

Your client's default query parameters (`params=`) are added to every request. A parameter of the same name that the
SDK sends, or that a pagination `next` link carries, wins over the default, so each later page keeps its own page
number and filters.

When the SDK has no credentials of its own, your client's authentication is preserved and its responses are never
cached, even with `cache=True`, because the SDK cannot tell whose account they belong to. Inside `cache_only()` every
request from such a client therefore raises `CacheMissError`.
