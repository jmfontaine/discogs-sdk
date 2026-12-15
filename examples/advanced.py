"""Advanced — errors, caching, observability, custom clients, exports, and lists.

Covers:
  - Exception hierarchy and catching patterns
  - Rate limit handling
  - Custom User-Agent
  - Response caching and cache-only mode
  - Request events and the rate-limit budget
  - Custom httpx2 client
  - Exports (inventory CSV download)
  - Uploads (inventory CSV import)
  - Lists
  - User profile and contributions
  - Submissions by type (artists, labels)

By default this example only reads. Set DISCOGS_EXAMPLE_WRITES=1 to also run
the writes, which change the account the token belongs to: requesting an
inventory export, uploading inventory changes (which put listings up for sale
at once) and editing the profile. Each one says what it changes before it runs;
none of them can be undone by the example.

The export is downloaded only once a status read reports it finished. The
example reads the status at most 12 times, 10 seconds apart. Once the export
has finished, it saves the CSV to a new file in the working directory,
inventory-export-<id>.csv; if that file already exists, it skips the download
rather than replace the file. If the export has not finished by the last read,
the example prints the export id to stderr and stops there, with exit status 0,
before the uploads and the profile edit.
"""

import os
import sys
import time
from pathlib import Path

import httpx2

from discogs_sdk import (
    AuthenticationError,
    CacheMissError,
    Discogs,
    DiscogsAPIError,
    DiscogsConnectionError,
    DiscogsError,
    ForbiddenError,
    NotFoundError,
    RateLimitError,
    RequestEvent,
    ValidationError,
)

# The writes below run only when DISCOGS_EXAMPLE_WRITES is "1".
WRITES = os.environ.get("DISCOGS_EXAMPLE_WRITES") == "1"
WRITES_OFF = "Skipping {}: set DISCOGS_EXAMPLE_WRITES=1 to enable the writes."

# Reads DISCOGS_TOKEN from the environment, or pass token="..." explicitly.
client = Discogs()

# ━━ Exception hierarchy ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#
#   DiscogsError (base)
#   +-- DiscogsConnectionError (network-level: timeout, DNS, etc.)
#   +-- CacheMissError (cache_only() could not serve the request)
#   +-- CacheError (the cache could not be opened or purged)
#   +-- DiscogsAPIError (HTTP error with status code + body)
#       +-- AuthenticationError (401)
#       +-- ForbiddenError (403)
#       +-- NotFoundError (404)
#       +-- ValidationError (422)
#       +-- RateLimitError (429)

# Catch specific errors first, broader ones last.
try:
    release = client.releases.get(999999999)
    _ = release.title  # triggers the GET
except NotFoundError:
    print("Release not found")
except AuthenticationError:
    print("Invalid or missing credentials")
except ForbiddenError:
    print("Authenticated, but not allowed to access this resource")
except RateLimitError as exc:
    # Reads (GET) are retried automatically, up to max_retries, and this is
    # raised once retries are exhausted, or at once when Retry-After asks
    # for more than 60 seconds. A mutation (POST, PUT, DELETE) is never
    # retried after a status code, so it raises on the first 429.
    # The 429's own X-Discogs-Ratelimit* headers ride along when Discogs
    # sends them. retry_after_seconds is Retry-After parsed (seconds or an
    # HTTP-date); retry_after keeps the raw header.
    if exc.retry_after_seconds is not None:
        print(f"Rate limited.  Retry after: {exc.retry_after_seconds:g}s")
    else:
        print("Rate limited.  No usable Retry-After")
    if exc.ratelimit:
        print(f"  {exc.ratelimit.used}/{exc.ratelimit.limit} used this window")
except ValidationError as exc:
    print(f"Invalid request: {exc.status_code}: {exc.response_body}")
except DiscogsAPIError as exc:
    # Any other HTTP error status (400, 500, 502, 503, etc.)
    print(f"API error {exc.status_code}: {exc.response_body}")
except DiscogsConnectionError as exc:
    # transient: a network error or timeout that may clear on its own, rather
    # than a failure that repeats on every attempt (proxy error, unsupported
    # URL scheme, undecodable body, redirect loop).
    if exc.transient:
        print("Network error — try again later")
    else:
        print(f"Retrying will not help: {exc}")
except DiscogsError:
    print("Unexpected SDK error")

# Close a client once you are done with it, to release its connections.
client.close()


# ━━ Retry behavior ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Reads (GET) are retried on 429, 500, 502, 503 and 504, and on network
# errors, timeouts and dropped connections.
# Mutations (POST, PUT, DELETE) are retried only when the failure proves
# the request never reached the server: a connect error, or a connect or
# pool timeout. They are never retried after a status code or a read
# timeout, since the change may already have been applied.
# Default: 3 retries with exponential backoff (2^attempt + jitter).
# The Retry-After header is respected when present.
client = Discogs(
    token="YOUR_TOKEN_HERE",
    max_retries=5,  # increase retries for flaky connections
    timeout=60.0,  # seconds per request
)
client.close()


# ━━ Response caching ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# In-memory cache with 1-hour TTL (default):
cached_client = Discogs(token="YOUR_TOKEN_HERE", cache=True)
cached_client.close()

# Custom TTL (5 minutes) and SQLite persistence. The database holds your private
# responses, so keep it in a directory only you can read, never under /tmp:
cached_client = Discogs(
    token="YOUR_TOKEN_HERE",
    cache=True,
    cache_ttl=300,
    cache_dir=Path.home() / ".cache" / "my-app",
)

# Repeated calls for the same resource hit the cache:
r1 = cached_client.releases.get(352665)
_ = r1.title  # HTTP GET — cached
r2 = cached_client.releases.get(352665)
_ = r2.title  # served from cache

# Bypass the cache for a specific block:
with cached_client.no_cache():
    fresh = cached_client.releases.get(352665)
    _ = fresh.title  # always hits the API

# Serve only from the cache: a request the cache cannot answer raises
# CacheMissError before any network I/O. Try everything for free first.
with cached_client.cache_only():
    try:
        print(cached_client.releases.get(352665).title)  # cached above
        print(cached_client.masters.get(3719).title)  # never fetched: raises
    except CacheMissError as exc:
        print(f"Not cached: {exc.method} {exc.url}")

# Purge all cached responses:
cached_client.clear_cache()

# Closing a client also closes the cache it built, SQLite database included.
cached_client.close()


# ━━ Request events and rate-limit budget ━━━━━━━━━━━━━━━━━━━━━━━━━━
# on_request receives one RequestEvent per logical request, before the call
# returns or raises: after a cache hit, the final network response, a final
# transport failure (status_code None) or a refused cache_only() lookup
# (source "miss"). It runs synchronously, so keep it cheap and never block.
def on_request(event: RequestEvent) -> None:
    print(
        f"{event.method} {event.url} -> {event.status_code} "
        f"[{event.source}, {event.attempts} attempt(s), {event.elapsed_ms:.0f}ms]"
    )


observed = Discogs(token="YOUR_TOKEN_HERE", cache=True, on_request=on_request)
_ = observed.artists.get(3857).name  # network event, stored=True
_ = observed.artists.get(3857).name  # cache event, attempts=0

# client.ratelimit is the X-Discogs-Ratelimit* budget from the most recent
# live response. Cache hits never touch it; it is None before the first one.
if observed.ratelimit and observed.ratelimit.remaining < 10:
    print(f"Only {observed.ratelimit.remaining} requests left this minute")

observed.close()


# ━━ Custom cache backend ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Subclass ResponseCache to plug in any storage backend.
# Implement get(), set(), clear(), and close(), thread-safely: AsyncDiscogs may
# call get(), set() and clear() from worker threads, so that disk I/O never
# blocks the event loop.
import threading

from discogs_sdk import CacheEntry, ResponseCache


class DictCache(ResponseCache):
    """Minimal custom cache — unbounded dict, no expiry."""

    def __init__(self) -> None:
        super().__init__(ttl=0)
        self._lock = threading.Lock()
        self._store: dict[str, CacheEntry] = {}

    def get(self, key: str) -> CacheEntry | None:
        with self._lock:
            return self._store.get(key)

    def set(
        self, key: str, status_code: int, headers: dict[str, str], body: bytes
    ) -> None:
        with self._lock:
            self._store[key] = (status_code, headers, body)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def close(self) -> None:
        pass


# Pass the custom cache instance directly:
client = Discogs(token="YOUR_TOKEN_HERE", cache=DictCache())
client.close()  # leaves the cache alone: a cache you pass in is yours to close


# ━━ Custom User-Agent ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Discogs requires a descriptive User-Agent.  The SDK sends a sensible
# default, but you can override it to identify your application.
client = Discogs(
    token="YOUR_TOKEN_HERE", user_agent="MyApp/1.0 +https://myapp.example.com"
)
client.close()


# ━━ Custom httpx2 client ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Pass your own httpx2.Client for full control over transport, proxies,
# certificates, etc.  The SDK sends its own credentials, User-Agent and
# media type per request, and it will NOT close a client you provide.
# Keep it open until its last SDK request — scope it explicitly.
with httpx2.Client(
    timeout=10.0,
    limits=httpx2.Limits(max_connections=20),
    headers={"X-App-Trace": "example"},  # preserved alongside the SDK headers
) as custom_http:
    custom_client = Discogs(token="YOUR_TOKEN_HERE", http_client=custom_http)
    print(custom_client.releases.get(352665).title)
    custom_client.close()  # closes nothing: custom_http is yours
# custom_http is closed here, after its final SDK request.


# The remaining sections use a client that owns its own transport.
client = Discogs(token="YOUR_TOKEN_HERE")


# ━━ Exports (inventory CSV) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# List available exports.
for export in client.exports.list():
    print(f"  Export #{export.id}: {export.status} ({export.created_at})")

if WRITES:
    print(
        "Writing: requesting a new export of your inventory, then saving it to a "
        "new file in the working directory once it finishes."
    )
    # Request a new inventory export. The call returns the new job's id.
    export_id = client.exports.request()

    # Wait for the export to finish: its status reads "success" once it has.
    # Status reads always reach the API, even with caching on, but a resolved
    # proxy keeps its data: poll with a new get() call each time.  Each poll
    # costs a request, so give up after 12 polls 10 seconds apart.
    finished = False
    for poll in range(12):
        if poll:
            time.sleep(10)
        export = client.exports.get(export_id)
        print(f"Export #{export_id}: {export.status}")
        if export.status == "success":
            finished = True
            break

    if not finished:
        print(
            f"Export #{export_id} has not finished; download it later with "
            f"client.exports.download({export_id}).",
            file=sys.stderr,
        )
        client.close()
        # Stop without an error status: no poll reported the export finished.
        sys.exit(0)

    # Download the CSV into a new file named for the export, never over an
    # existing file.
    csv_path = Path(f"inventory-export-{export_id}.csv")
    if csv_path.exists():
        print(f"{csv_path} already exists; leaving it as it is.")
    else:
        csv_bytes = client.exports.download(export_id)
        # Mode "x" refuses to replace a file created since the check above.
        with csv_path.open("xb") as f:
            f.write(csv_bytes)
        print(f"Saved export #{export_id} to {csv_path}")
else:
    print(WRITES_OFF.format("requesting an inventory export"))


# ━━ Uploads (inventory CSV import) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# List recent uploads.
for upload in client.uploads.list():
    print(f"  Upload #{upload.id}: {upload.status} ({upload.filename})")

if WRITES:
    print(
        "Writing: uploading add_items.csv, update_items.csv and delete_items.csv, "
        "which add, change and delete listings in your inventory.  Listings the "
        "uploads add or change are marked For Sale at once."
    )
    # Upload a CSV to add items to your inventory. Each upload returns its
    # job's id.
    upload_id = client.uploads.create(file="add_items.csv")

    # Upload a CSV to modify existing items.
    client.uploads.change(file="update_items.csv")

    # Upload a CSV to delete items.
    client.uploads.delete(file="delete_items.csv")

    # Get the details of the first upload. Like an export, poll with a new get()
    # call each time: the read bypasses the cache, the resolved proxy does not
    # refresh.
    upload = client.uploads.get(upload_id)
    print(f"Status: {upload.status}")
else:
    print(WRITES_OFF.format("the inventory uploads"))


# ━━ Lists ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Get a public list by ID.
disc_list = client.lists.get(12345)
print(f"List: {disc_list.name}")
for item in disc_list.items or []:
    print(f"  {item.display_title} ({item.type})")

# List a user's lists (paginated).
user = client.users.get("jmfontaine")
for summary in user.lists.list():
    print(f"  [{summary.id}] {summary.name}")


# ━━ User profile ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Get any user's public profile.
user = client.users.get("jmfontaine")
print(f"{user.username}: {user.name}")
print(f"Location: {user.location}")

if WRITES:
    print(
        "Writing: setting the real name, location and marketplace currency of "
        "the your_username profile to New Display Name, Brooklyn, NY and USD.  "
        "The example does not restore the old values."
    )
    # Update your own profile (needs a personal token or OAuth).
    client.users.get("your_username").update(
        name="New Display Name",
        location="Brooklyn, NY",
        curr_abbr="USD",
    )
else:
    print(WRITES_OFF.format("the profile update"))

# ━━ User contributions and submissions ━━━━━━━━━━━━━━━━━━━━━━━━━━━
user = client.users.get("jmfontaine")

for contrib in user.contributions.list(sort="added", sort_order="desc"):
    print(f"  {contrib.title}")

for sub in user.submissions.list():
    print(f"  {sub.title}")

# Submissions broken down by type.
for artist in user.submissions.artists.list():
    print(f"  {artist.name}")

for label in user.submissions.labels.list():
    print(f"  {label.name}")

client.close()
