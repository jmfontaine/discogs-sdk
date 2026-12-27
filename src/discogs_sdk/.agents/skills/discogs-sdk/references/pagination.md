<!-- Generated from docs/pagination.md by scripts/generate_skill_refs.py for v0.14.0; do not edit. -->

# Pagination

## What a page costs

Paginated methods (`search()` and the `.list()` methods returning `SyncPage`/`AsyncPage`) fetch pages on demand. Each
page starts a logical GET: a cache hit sends no network request, and retries can send several. Each network attempt
counts against the rate limit (60/min). These methods accept `per_page`, have no `len()` or slicing, and populate
`total_items`/`total_pages` from the first fetched response when it supplies them. `collection.folders.list()` and
`collection.fields.list()` each make one logical GET and return a plain list.

Retries follow the client's `max_retries`: a page that keeps failing with a retryable error sends up to
`max_retries + 1` attempts, four by default (see [Errors and retries](errors-and-retries.md#rate-limits-and-retries)).
Creating a paginated iterator sends nothing. Iteration requests the first page when it starts and follows the
`next` link when the current page runs out, even if that page had no matching items.

## Stopping early

Iterate only as far as you need and `break`: no later page is requested. A larger `per_page` (Discogs allows up to
100) means fewer requests for the same items. Never pass a large result set to `list()` or a comprehension, which
pages through all of it.

```python
from discogs_sdk import Discogs

client = Discogs()
results = client.search(query="Nine Inch Nails", type="release", per_page=25)
print(results.total_items)  # None: no page fetched yet

for count, result in enumerate(results, start=1):
    print(result.title)
    if count == 10:
        break  # no further page is requested

print(results.page, results.per_page, results.total_items, results.total_pages)
print(results.next_url)  # a non-empty link means there is another page
```

With `AsyncDiscogs`, iterate with `async for`; the attributes are the same. The two lists that are not paginated come
back whole from one request:

```python
user = client.users.get(client.user.identity().username)
folders = user.collection.folders.list()  # one GET, a plain list
print(len(folders), folders[0].name)
```

## Fetching one page

To page under your own control (a `--page` option, page links in a UI, a job resuming at a known page), call
`fetch()` on the paginated iterator. It makes one logical GET for the `page` and `per_page` you passed to
`.list()` or `search()` (`page` defaults to 1). The `PageResult` snapshot contains `items`, `page`, `per_page`,
`total_items`, `total_pages` and `urls`, the `first`/`prev`/`next`/`last` links the response supplied. Reading the
result sends nothing more.

```python
listing = client.artists.get(3857).releases.list(page=2, per_page=50)
result = listing.fetch()  # one GET: page 2 at 50 per page
for release in result.items:
    print(release.title)
print(result.page, result.total_pages, result.urls.get("next"))
```

With `AsyncDiscogs`, `await listing.fetch()`. Each call follows the usual [cache rules](caching.md), `on_request`
and retry policy. A second `fetch()` can reuse the cached page, but it checks the entry again. For example,
`cache_max_age(600)` rejects a page stored more than ten minutes ago even if it has not expired.
The body is checked as during iteration, so a malformed envelope raises the same `DiscogsError`
(see [When a page fails](#when-a-page-fails)).
`fetch()` never moves the object it is called on: its position, buffered items and attributes stay as they were, so
calling it before, during or after iteration changes nothing iteration yields. `PageResult` is exported from
`discogs_sdk`, cannot be reassigned, and pickles and copies like the SDK's other value types.

## Page attributes

Every attribute is `None` until the first page has been fetched, and is updated with each page after that.

| Attribute | Meaning |
|---|---|
| `page` | Number of the page fetched last |
| `per_page` | Items per page, as Discogs reports it |
| `total_items` | Items across all pages, when the response supplies it |
| `total_pages` | Number of pages, when the response supplies it |
| `first_url`, `prev_url`, `last_url` | Links from the response's `pagination.urls`; `None` when it omits them |
| `next_url` | The response's `next` link. A missing or null link gives `None`; an empty string stays `""`. Both end iteration after the buffered items. |

## When a page fails

A paginated iterator (`.list()`, `search()`) that raises keeps its place. Whether the
request for a page fails, the page's envelope has the wrong shape, or one of its items
fails validation (Pydantic's `ValidationError`), `page`, the totals and the URLs stay as
they were before that page, and the next `next()` or `anext()` requests the same page
again. Items already yielded are not repeated, and none are skipped.

A wrong shape raises `DiscogsError` naming the endpoint, the key and the JSON type
received, for example `GET /users/trent_reznor/submissions: "submissions" is null,
expected an object`. That covers a body that is not an object, a `pagination` or a
non-empty `pagination.urls` that is not an object, a `page`, `per_page`, `items` or
`pages` in `pagination` that is neither an integer nor null, a link in
`pagination.urls` that is neither a string nor null, and an items key that is not an
array (or, for nested items, not an object on the way). An absent items key is an
empty page, and an absent or null count or link is `None`.

The two plain lists, collection folders and custom fields, are checked the same way: a
body that is not an object, or whose `folders` or `fields` is not an array, raises
`DiscogsError`, and an absent one is an empty list.

A `next` link that leads back to a page the iterator already fetched, by its URL or by
its `page` number, would repeat items forever, so it raises `DiscogsError` naming the
endpoint before any request is sent, for example `GET /artists/3857/releases: the next
link leads back to a page this iterator already fetched (page 1), so pagination would
never end`. The iterator keeps its place, and every later call raises the same way. A
page that failed and is requested again, and `fetch()`, never count as repeats.

## One consumer, one pass

A page returned by `.list()` or `search()` is a single-pass iterator for one consumer. Several threads or tasks
iterating the same page race on its position and can fetch a page twice and yield its items twice, and a page that
is exhausted yields nothing on a second pass. Call `.list()` or `search()` again for each consumer and each pass.
