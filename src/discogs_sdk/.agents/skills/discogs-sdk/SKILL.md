---
name: discogs-sdk
description: >-
  Use when Python code imports discogs_sdk (PyPI package discogs-sdk, github.com/jmfontaine/discogs-sdk), or when
  writing Python against the Discogs API with it. It is neither python3-discogs-client (import discogs_client) nor
  crate-ai/discogs-sdk; their APIs differ.
---

# discogs-sdk

Typed sync (`Discogs`) and async (`AsyncDiscogs`) clients for the Discogs API v2, built on httpx2 and Pydantic. This
skill ships inside the installed package, so it matches that version.

## Rules

1. **Identify the library first.** Look for `discogs-sdk` in `pyproject.toml` or the lockfile and for
   `import discogs_sdk`. Never mix in python3-discogs-client idioms (`discogs_client.Client`, `d.release(id)`,
   `.page(1)`, `.data`).
2. **One client per program, not per request.** `with Discogs() as client:` or `async with AsyncDiscogs() as client:`.
   Take the token from `DISCOGS_TOKEN`; never hard-code it. Discogs rejects every request without credentials (401,
   `AuthenticationError`).
3. **Lazy loading.** `.get()` sends no request. Catch `NotFoundError` around resolution (the first data access, or a
   subscription in the sync client where the model supports it), not around `.get()`. Sub-resource accessors such as
   `.rating` or `.releases` do not fetch the parent. See
   [references/getting-started.md](references/getting-started.md#lazy-loading).
4. **Async.** Use `AsyncDiscogs`, `await` a proxy for its data and `async for` over pages. `await` returns a model,
   which has no sub-resources: keep the proxy for chaining. See
   [references/getting-started.md](references/getting-started.md#async-proxies).
5. **Pagination.** Iterate `search()` and paginated `.list()` methods with a `per_page` that fits (up to 100); they
   have no `len()` or slicing. `break` early; never `list()` a large result set. For one page, pass `page`/`per_page`
   and call `.fetch()`. It makes one logical GET, returns a `PageResult` and leaves iteration untouched. What each
   page costs: [references/pagination.md](references/pagination.md#what-a-page-costs).
6. **Rate limits.** The SDK does not pace requests unless the client is created with `pace_requests=True`. Check `client.ratelimit is not None` before reading `.remaining`;
   the value is a pacing hint, not an atomic budget shared across concurrent work. Do not wrap reads in another retry
   layer: reads already retry. See
   [references/errors-and-retries.md](references/errors-and-retries.md#rate-limits-and-retries).
7. **Writes.** The account's collection and wantlist are under `client.users.get(username)`, with `username` from
   `client.user.identity()`. After an ambiguous failure (`DiscogsConnectionError` for a timeout or a dropped connection,
   or `DiscogsAPIError` with a 5xx `status_code`), poll for a bounded time with new proxies or iterators inside
   `client.no_cache()`: Discogs serves stale reads after a write, and a resolved proxy never refetches. One read missing
   the change does not prove failure. Do not blindly resubmit a create; report an outcome polling cannot establish as
   unknown. See
   [references/errors-and-retries.md](references/errors-and-retries.md#settling-an-ambiguous-write).
8. **Caching.** Off by default (`cache=True` turns it on). `client.no_cache()` bypasses it; `client.cache_only()`
   raises `CacheMissError` instead of sending a request. Use `client.cache_max_age(seconds)` to limit the age of
   responses for one operation. On `AsyncDiscogs` enter each scope with `async with`; a plain `with` fails. See
   [references/caching.md](references/caching.md).
9. **Field names.** Use the Python names (`catalog_number`, `extra_artists`, `name_variation`, …); `model.raw` holds
   what Discogs sent. See [references/getting-started.md](references/getting-started.md#field-names).
10. **HTTP clients.** A custom `http_client` must be an `httpx2` client, never `httpx`; the SDK does not close it.
11. **Public API only.** Import exceptions from `discogs_sdk` itself; never import `discogs_sdk._*`. Never call
    api.discogs.com directly when an SDK method exists.

## Examples

Async: keep the proxy to chain after awaiting it:

```python
import asyncio

from discogs_sdk import AsyncDiscogs


async def main():
    async with AsyncDiscogs() as client:
        artist_proxy = client.artists.get(3857)
        artist = await artist_proxy  # the Artist model: no .releases here
        print(artist.name)
        async for release in artist_proxy.releases.list(per_page=100):
            print(release.title)


asyncio.run(main())
```

Pagination, pacing and the field names:

```python
from discogs_sdk import Discogs

with Discogs() as client:
    for count, result in enumerate(client.search(query="Nine Inch Nails", per_page=50)):
        print(result.title, result.catalog_number)
        if count == 9:
            break  # no further page is requested
    if client.ratelimit is not None and client.ratelimit.remaining < 5:
        print("Near the rate limit; slow down")
```

The references have runnable examples of [catching `NotFoundError`](references/getting-started.md#lazy-loading), the
[cache scopes on both clients](references/caching.md) and
[settling an ambiguous write](references/errors-and-retries.md#settling-an-ambiguous-write).

## References

Open these copies of the documentation, generated for this version, when the rules above are not enough:

- [references/getting-started.md](references/getting-started.md): the full statement of the behaviors behind rules 3
  to 9, then installation, fetching, search and sub-resources.
- [references/migrating-from-python3-discogs-client.md](references/migrating-from-python3-discogs-client.md): the
  code imports `discogs_client`, or you are porting python3-discogs-client idioms.
- [references/endpoints.md](references/endpoints.md): you know a Discogs endpoint and need the SDK call that reaches
  it, or the reverse.
- [references/pagination.md](references/pagination.md): page cost, `per_page`, page attributes, a page that fails.
- [references/errors-and-retries.md](references/errors-and-retries.md): the exception hierarchy, what retries, and
  settling an ambiguous write.
- [references/caching.md](references/caching.md): what is cached, `no_cache()`, `cache_only()`, `cache_max_age()`, custom backends.
