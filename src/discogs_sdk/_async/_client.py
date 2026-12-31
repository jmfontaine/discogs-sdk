from __future__ import annotations

import logging
import math
import time

if True:  # ASYNC
    import asyncio
    import contextvars
    import functools

    from discogs_sdk._base_client import begin_pacing_wait, end_pacing_wait
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self, TypeVar, overload

import httpx2

from discogs_sdk._async.resources.artists import Artists
from discogs_sdk._async.resources.exports import Exports
from discogs_sdk._async.resources.labels import Labels
from discogs_sdk._async.resources.lists import Lists
from discogs_sdk._async.resources.marketplace import Marketplace
from discogs_sdk._async.resources.masters import Masters
from discogs_sdk._async.resources.releases import Releases
from discogs_sdk._async.resources.search import SearchResource
from discogs_sdk._async.resources.uploads import Uploads
from discogs_sdk._async.resources.users import UserNamespace, Users
from discogs_sdk._base_client import (
    DEFAULT_BASE_URL,
    DEFAULT_CACHE_TTL,
    DEFAULT_TIMEOUT,
    MAX_RETRY_AFTER,
    BaseClient,
    MediaType,
    connection_error,
    failed_request_url,
    may_retry_status,
    may_retry_transport_error,
    parse_retry_after,
    raise_for_response,
    retried_failure,
)
from discogs_sdk._budget import (
    RequestBudget,
    budget_scope,
    charge_attempt,
    exhausted_budget,
    open_budgets,
)
from discogs_sdk._cache import (
    MemoryCache,
    ResponseCache,
    SQLiteCache,
    bind_fence,
    clear_fenced,
    clear_generation,
    fence_bound,
    store_unless_cleared,
)
from discogs_sdk._events import RateLimit, RequestEvent
from discogs_sdk._exceptions import CacheError, CacheMissError, DiscogsError

if TYPE_CHECKING:
    from discogs_sdk._async._paginator import AsyncPage
    from discogs_sdk.models.search import SearchResult

logger = logging.getLogger("discogs_sdk")

# Clients whose cache is bypassed in the current execution context. Held as a
# ContextVar so concurrent tasks and threads cannot clobber each other's state.
_CACHE_BYPASS: ContextVar[frozenset[int]] = ContextVar(
    "discogs_sdk_cache_bypass", default=frozenset()
)
# Clients restricted to the cache in the current execution context; same shape.
_CACHE_ONLY: ContextVar[frozenset[int]] = ContextVar(
    "discogs_sdk_cache_only", default=frozenset()
)
_CACHEABLE_METHODS = frozenset({"GET", "HEAD"})
# Methods whose success may change what any cached read would return.
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# The only response headers a cache entry keeps. Others (Set-Cookie, rate-limit
# counters) are private or stale on a hit, and the wire-encoding ones would be
# wrong, because httpx2 has already decompressed response.content.
_CACHED_HEADERS = frozenset({"content-type", "etag", "last-modified"})

_T = TypeVar("_T")


class AsyncDiscogs(BaseClient):
    """Async client for the Discogs API.

    Use as a context manager to ensure the HTTP client is properly closed::

        async with AsyncDiscogs(token="...") as client:
            release = await client.releases.get(352665)
            print(release.title)  # The Downward Spiral
    """

    def __init__(
        self,
        *,
        token: str | None = None,
        consumer_key: str | None = None,
        consumer_secret: str | None = None,
        access_token: str | None = None,
        access_token_secret: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = 3,
        cache: bool | ResponseCache = False,
        cache_ttl: float = DEFAULT_CACHE_TTL,
        cache_dir: str | Path | None = None,
        http_client: httpx2.AsyncClient | None = None,
        user_agent: str | None = None,
        media_type: MediaType = "discogs",
        before_send: Callable[[], None] | None = None,
        on_request: Callable[[RequestEvent], None] | None = None,
        pace_requests: bool = False,
    ) -> None:
        """Create an async Discogs client.

        Exactly one authentication mode is selected here and used for every
        request: an explicit *token* wins, then explicit OAuth access-token
        credentials, then explicit consumer credentials, then the ``DISCOGS_*``
        environment variables. An explicitly selected but incomplete credential
        set, or an empty string passed for any credential, raises ``ValueError``
        rather than falling back to another identity.

        Args:
            token: Personal access token from https://www.discogs.com/settings/developers.
            consumer_key: OAuth consumer key for app-level auth.
            consumer_secret: OAuth consumer secret for app-level auth.
            access_token: OAuth access token for user-level auth.
            access_token_secret: OAuth access token secret for user-level auth.
            base_url: API base URL.
            timeout: Request timeout in seconds.
            max_retries: Max retry attempts, ``>= 0`` (``0`` disables retries;
                a negative value raises ``ValueError``). Reads retry on 429/5xx and on
                network errors and timeouts. Mutations retry only failures that
                prove the request never reached the server, never after an HTTP
                status, so a possibly committed change is never sent twice. A
                ``Retry-After`` is honoured up to 60 seconds; a longer one raises
                the error at once instead of waiting or retrying early.
            cache: Enable response caching. Pass ``True`` for the built-in
                backend, or a ``ResponseCache`` instance for a custom one.
                Entries are partitioned by credential identity and response
                representation, so clients sharing a cache stay isolated.
                A successful write (``POST``, ``PUT``, ``DELETE``) clears the
                whole cache, shared ones included, and a read in flight across
                that clear or ``clear_cache()`` does not store its response;
                proxies and pages already resolved keep their data, so fetch a
                new proxy or iterate again to see the change.
                The client closes a cache it built from ``True``; an injected
                instance stays yours: ``close()`` never closes it, so close it
                yourself once every client using it is done.
            cache_ttl: Cache time-to-live in seconds (default 1 hour).
                Ignored when *cache* is a ``ResponseCache`` instance or ``False``.
            cache_dir: Directory for the cache database. When provided, uses
                SQLite for persistence; otherwise caches in memory only. The
                directory and database are created and opened by the first
                request that needs the cache, not here; a failure then raises
                ``CacheError``.
                Ignored when *cache* is a ``ResponseCache`` instance or ``False``.
            http_client: Custom ``httpx2.AsyncClient`` to use instead of creating
                one. It keeps its transport configuration and its lifecycle:
                ``close()`` never closes it. SDK credentials, User-Agent and
                media type are applied per request without mutating its defaults,
                and its own auth cannot replace them. No request follows a
                redirect, whatever its ``follow_redirects``. With no SDK
                credentials its authentication is preserved and its responses are
                not cached, because the SDK cannot tell whose account they belong
                to.
            user_agent: Custom User-Agent string. Replaces the default entirely.
                Should follow RFC 1945 product token format for best
                compatibility with Discogs.
            media_type: Response text format. ``"discogs"`` returns Discogs markup,
                ``"html"`` returns HTML, ``"plaintext"`` returns plain text.
            before_send: Synchronous cancellation check after cache lookup and
                any wait, just before the budget accepts or refuses each
                attempt, retries included. Raise to stop the call without sending or
                charging that attempt. Cache hits and cache-only misses skip
                the check. Keep it nonblocking.
            on_request: Called once per request with a ``RequestEvent``: after a
                cache hit, after the final network response, after the final
                transport failure, when ``cache_only()`` refuses the request, or
                when a request budget refuses an attempt, always before any
                error is raised. Invoked synchronously in the thread or task that
                made the request, so keep it cheap and never block in it.
                Concurrent requests report in completion order, and from several
                threads the callback can run in several of them at once.
                Exceptions it raises propagate unchanged, except while it reports
                a call inside a request budget ended by a cancellation, an
                interrupt or another exception the SDK does not handle: that one
                propagates instead.
            pace_requests: Wait before the next network attempt while the rate
                limit is spent. A response reporting no remaining allowance
                opens a 60-second window, and a 429 one for its usable
                ``Retry-After`` (capped at 60 seconds) or 60 seconds without one;
                the next attempt waits until the window ends. Cache hits never
                wait, and pacing adds no attempt or retry. Off by default.
        """
        super().__init__(
            token=token,
            consumer_key=consumer_key,
            consumer_secret=consumer_secret,
            access_token=access_token,
            access_token_secret=access_token_secret,
            base_url=base_url,
            timeout=timeout,
            max_retries=max_retries,
            user_agent=user_agent,
            media_type=media_type,
            on_request=on_request,
            pace_requests=pace_requests,
        )
        self._before_send = before_send
        if http_client is not None:
            # An injected client owns its transport and lifecycle. SDK headers are
            # applied per request instead, so its defaults are never mutated.
            self._http_client = http_client
            self._owns_client = False
        else:
            self._http_client = httpx2.AsyncClient(timeout=self.timeout)
            self._owns_client = True

        self._cache: ResponseCache | None = None
        self._cache_max_age: ContextVar[float | None] = ContextVar(
            "discogs_sdk_cache_max_age", default=None
        )
        # Like an injected http_client, an injected cache belongs to the caller and
        # may be shared by other clients, so only a cache built here is closed here.
        self._owns_cache = False
        if isinstance(cache, ResponseCache):
            self._cache = cache
        elif cache:
            self._cache = (
                SQLiteCache(ttl=cache_ttl, cache_dir=Path(cache_dir))
                if cache_dir
                else MemoryCache(ttl=cache_ttl)
            )
            self._owns_cache = True

    @overload
    async def _send(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        cacheable: bool = True,
        parse: None = None,
        shared_fetch: bool = False,
    ) -> httpx2.Response: ...

    @overload
    async def _send(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        cacheable: bool = True,
        parse: Callable[[Any], _T],
        shared_fetch: bool = False,
    ) -> _T: ...

    async def _send(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        cacheable: bool = True,
        parse: Callable[[Any], Any] | None = None,
        shared_fetch: bool = False,
    ) -> Any:
        """Send a request through the cache and the retry policy.

        *parse* turns the decoded JSON of a 2xx body into the value the caller
        wants (a model, a list, a page), and is what every cacheable ``GET`` the
        SDK parses passes. ``_send`` then returns that value instead of the
        response. It runs before a fresh body is stored, so a body that fails it
        raises the parse error unchanged and is never cached, and on every cache
        hit, so an entry that no longer parses (written by an older SDK, or by
        another process sharing the SQLite file) is never served: the cache is
        asked to delete it and the request goes to the network once more, or,
        inside ``cache_only()``, raises ``CacheMissError``.

        Without *parse*, a 2xx ``GET`` body is returned as a response and cached
        as it is, for an endpoint whose body is not JSON (a CSV download).

        *cacheable* ``False`` neither reads nor writes the cache for this request,
        for a resource that changes while a cached copy would still be fresh (a
        job status). Inside ``cache_only()`` such a request raises
        ``CacheMissError``, since there is nothing it may be served from.

        *shared_fetch* marks the request a lazy proxy sends for everyone awaiting
        it, which stops at a pacing wait once every one of them has been
        cancelled. Only that request, not one sent from inside it (by a response
        hook of an injected client, say), is stopped. Unused by the sync client,
        whose proxies are not awaited.
        """
        build_kwargs: dict[str, Any] = {}
        if json is not None:
            build_kwargs["json"] = json
        if params is not None:
            build_kwargs["params"] = params
        if files is not None:
            build_kwargs["files"] = files

        # Per-request headers win over an injected client's defaults, so SDK
        # credentials and media type always describe the request we asked for.
        headers = self._build_headers()
        build_kwargs["headers"] = headers

        # What send() takes beside the request.
        send_kwargs: dict[str, Any] = {}
        if self._auth_mode != "none":
            # Explicit auth=None disables the client's own handler for this
            # request, so it cannot overwrite the Authorization header we set.
            # Omitted entirely when unauthenticated, preserving custom-client auth.
            send_kwargs["auth"] = None
        # No request follows a redirect, whatever an injected client says. A
        # write's next hop would be sent after the first may have committed, and a
        # transport failure there would be retried as if nothing was sent. A
        # read's next hop is a send no attempt counts, so it would slip past a
        # request budget and the request event. The redirect itself then raises
        # below, like any non-2xx answer.
        send_kwargs["follow_redirects"] = False

        use_cache = (
            cacheable
            and self._cache is not None
            and id(self) not in _CACHE_BYPASS.get()
            and method.upper() in _CACHEABLE_METHODS
            # An injected client may carry its own authentication that the SDK
            # cannot identify, so its responses must not be shared across clients.
            and (self._owns_client or self._auth_mode != "none")
        )
        cache_only = id(self) in _CACHE_ONLY.get()
        cache_key = ""
        generation = 0
        parsed: Any = None
        lookup_ms = 0.0
        cache_age: float | None = None
        age_rejected = False
        if use_cache or cache_only:
            # httpx2 merges params into the URL, so build the request first to key
            # on the fully resolved URL.
            req = self._http_client.build_request(method, url, **build_kwargs)
        if use_cache:
            cache_key = self._build_cache_key(method, str(req.url), headers["Accept"])

            assert self._cache is not None  # narrowed by use_cache
            t0 = time.monotonic()
            if not fence_bound(self._cache):
                # Opens a SQLiteCache, which then takes the clear fence its
                # database file shares with every other cache on it in this
                # process, so the generation below is noted on that fence.
                if True:  # ASYNC
                    await asyncio.to_thread(bind_fence, self._cache)
                else:
                    bind_fence(self._cache)
            # Noted before the lookup and the send: a response that arrives after
            # a clear may hold data from before it, so it is then not stored.
            generation = clear_generation(self._cache)
            if True:  # ASYNC
                # A cache may touch the disk (SQLiteCache reads, deletes an expired
                # row and commits), so it runs on a worker thread. to_thread copies
                # the context, so the cache sees the calling task's.
                cached, cache_age = await asyncio.to_thread(
                    self._cache.get_with_age, cache_key
                )
            else:
                cached, cache_age = self._cache.get_with_age(cache_key)
            lookup_ms = (time.monotonic() - t0) * 1000
            limit = self._cache_max_age.get()
            age_rejected = (
                cached is not None
                and limit is not None
                and (cache_age is None or not 0 <= cache_age <= limit)
            )
            # Reject only for this read. Leave the entry for other callers
            # unless a successful fetch replaces it.
            if cached is not None and not age_rejected:
                status, cached_headers, body = cached
                served = True
                if not 200 <= status < 300:
                    # The SDK stores only a 2xx, so another writer made this
                    # entry, and serving it would turn an error into a success.
                    served = False
                    logger.warning(
                        "Rejected the cached response for %s %s, whose status "
                        "%d is not a success; dropping it",
                        method.upper(),
                        req.url,
                        status,
                    )
                    await self._discard(self._cache, cache_key)
                else:
                    response = httpx2.Response(
                        status_code=status, headers=cached_headers, content=body
                    )
                if served and parse is not None:
                    try:
                        parsed = parse(response.json())
                    except Exception as exc:  # noqa: BLE001 - any parse failure
                        # The SDK never stores a body that fails to parse, so this
                        # entry predates the current models. It is never served.
                        served = False
                        logger.warning(
                            "Rejected the cached response for %s %s, which no "
                            "longer parses (%s); dropping it",
                            method.upper(),
                            req.url,
                            type(exc).__name__,
                        )
                        await self._discard(self._cache, cache_key)
                if served:
                    logger.debug("Cache hit: %s %s", method, url)
                    self._observe(
                        RequestEvent(
                            method=method.upper(),
                            url=str(req.url),
                            status_code=status,
                            source="cache",
                            cache_age_seconds=cache_age,
                            elapsed_ms=lookup_ms,
                            attempts=0,
                            stored=False,
                            ratelimit=None,
                        )
                    )
                    return response if parse is None else parsed
        if cache_only:
            # Nothing below this line may run: the scope forbids network I/O.
            miss = CacheMissError(method.upper(), str(req.url))
            self._observe(
                RequestEvent(
                    method=method.upper(),
                    url=str(req.url),
                    status_code=None,
                    source="miss",
                    cache_age_seconds=cache_age,
                    cache_age_rejected=age_rejected,
                    elapsed_ms=lookup_ms,
                    attempts=0,
                    stored=False,
                    ratelimit=None,
                    error=type(miss).__name__,
                )
            )
            raise miss

        # The wait before the next attempt (None for none at all), and what a
        # request budget refusing that attempt reports: the failed attempt it would
        # have retried, whose error is chained as the cause, and its URL, status,
        # duration and rate limit for the event.
        delay: float | None = None
        failed: DiscogsError | httpx2.Response | None = None
        last_url = ""
        last_status: int | None = None
        last_elapsed_ms = lookup_ms
        last_ratelimit: RateLimit | None = None
        # Attempts charged so far, whether this call's event has been emitted, and
        # whether an attempt is in flight: what an interrupted call reports.
        attempts = 0
        stored = False
        observed = False
        in_flight = False
        t0 = 0.0
        try:
            # A callback may change the limit for later calls. The loop and
            # both retry decisions must agree on this call's last attempt.
            max_retries = self.max_retries
            for attempt in range(max_retries + 1):
                # One wait covers both the retry delay and the pacing window. The
                # window is checked again after each wait, since a response to
                # another call may have extended it meanwhile; the retry delay is
                # waited once.
                while (paced := self._pacing_wait()) or delay is not None:
                    if exhausted_budget(self._budget_key) is not None:
                        break  # Refused below: no wait for an attempt never sent.
                    wait = max(delay or 0.0, paced)
                    if paced > (delay or 0.0):
                        logger.info(
                            "Pacing %s %s: the rate limit is spent, waiting %.1fs",
                            method,
                            url,
                            wait,
                        )
                    if True:  # ASYNC
                        # A lazy proxy's fetch nobody awaits any more stops at a
                        # pacing wait rather than send when it ends.
                        pacing = begin_pacing_wait() if paced and shared_fetch else None
                        try:
                            await asyncio.sleep(wait)
                        finally:
                            end_pacing_wait(pacing)
                    else:
                        time.sleep(wait)
                    delay = None
                if self._uses_oauth:
                    # A nonce is single-use and the timestamp ages with every retry
                    # delay, so each attempt is signed afresh just before it is sent.
                    # build_kwargs["headers"] is this same dict.
                    headers["Authorization"] = self._build_oauth_header_for_request()
                request = self._http_client.build_request(method, url, **build_kwargs)
                logger.debug("HTTP request: %s %s", method, url)
                # Cancellation during a cache read or wait must cost nothing.
                if self._before_send is not None:
                    self._before_send()
                # Charge only once the request is ready to send.
                refusing = charge_attempt(self._budget_key)
                if refusing is not None:
                    if attempt == 0:
                        last_url = str(request.url)
                    logger.info(
                        "Request budget of %d attempts refused %s %s after %d attempt(s)",
                        refusing.limit,
                        method,
                        url,
                        attempt,
                    )
                    observed = True  # _refuse() emits the call's event
                    raise self._refuse(
                        refusing,
                        method=method,
                        url=last_url,
                        attempts=attempt,
                        status_code=last_status,
                        elapsed_ms=last_elapsed_ms,
                        ratelimit=last_ratelimit,
                        cache_age_seconds=cache_age,
                        cache_age_rejected=age_rejected,
                    ) from retried_failure(failed)
                # Nothing that can fail runs between the charge and the send.
                attempts = attempt + 1
                failed = None
                # The attempt in flight, until it ends.
                last_url = str(request.url)
                last_status = None
                last_ratelimit = None
                # Unaffected by system clock adjustments (NTP, DST).
                t0 = time.monotonic()
                in_flight = True
                try:
                    response = await self._http_client.send(request, **send_kwargs)
                except httpx2.HTTPStatusError as exc:
                    # A response hook rejected a live response. Its quota still
                    # applies to the next send, even outside a request budget.
                    in_flight = False
                    last_elapsed_ms = (time.monotonic() - t0) * 1000
                    last_url = str(exc.request.url)
                    last_status = exc.response.status_code
                    last_ratelimit = self._record_ratelimit(exc.response)
                    raise
                except httpx2.RequestError as exc:
                    in_flight = False
                    elapsed_ms = (time.monotonic() - t0) * 1000
                    failure = connection_error(exc)
                    if attempt == max_retries or not may_retry_transport_error(
                        method, exc
                    ):
                        logger.debug(
                            "HTTP connection error after %.0fms: %s", elapsed_ms, exc
                        )
                        # No response, but the call still gets its one event, with
                        # every attempt counted, before the error leaves.
                        observed = True
                        self._observe(
                            RequestEvent(
                                method=method.upper(),
                                url=failed_request_url(exc, url),
                                status_code=None,
                                source="network",
                                elapsed_ms=elapsed_ms,
                                attempts=attempt + 1,
                                stored=False,
                                ratelimit=None,
                                error=type(failure).__name__,
                                cache_age_seconds=cache_age,
                                cache_age_rejected=age_rejected,
                            )
                        )
                        raise failure from exc
                    failure.__cause__ = exc
                    failed = failure
                    last_url = failed_request_url(exc, url)
                    last_elapsed_ms = elapsed_ms
                    if exhausted_budget(self._budget_key) is not None:
                        # Refused at the top of the loop, without waiting first.
                        delay = None
                        continue
                    delay = self._retry_delay(attempt)
                    logger.info(
                        "Retrying %s %s (attempt %d/%d) after connection error "
                        "(%.0fms), waiting %.1fs",
                        method,
                        url,
                        attempt + 2,
                        max_retries + 1,
                        elapsed_ms,
                        delay,
                    )
                    continue

                in_flight = False
                elapsed_ms = (time.monotonic() - t0) * 1000
                ratelimit = self._record_ratelimit(response)
                last_url = str(response.request.url)
                last_status = response.status_code
                last_elapsed_ms = elapsed_ms
                last_ratelimit = ratelimit
                logger.debug(
                    "HTTP response: %s %s -> %d (%.0fms)",
                    method,
                    url,
                    response.status_code,
                    elapsed_ms,
                )

                retry_after = response.headers.get("Retry-After")
                retryable = (
                    may_retry_status(method, response.status_code)
                    and attempt < max_retries
                )
                if retryable:
                    server_wait = parse_retry_after(retry_after)
                    if server_wait is not None and server_wait > MAX_RETRY_AFTER:
                        logger.info(
                            "Not retrying %s %s after status %d: Retry-After %.1fs "
                            "exceeds the %.0fs cap, surfacing the response",
                            method,
                            url,
                            response.status_code,
                            server_wait,
                            MAX_RETRY_AFTER,
                        )
                        retryable = False
                if retryable:
                    failed = response
                    if exhausted_budget(self._budget_key) is not None:
                        # Refused at the top of the loop, without waiting first.
                        delay = None
                        continue
                    delay = self._retry_delay(attempt, retry_after=retry_after)
                    logger.info(
                        "Retrying %s %s (attempt %d/%d) after status %d, waiting %.1fs",
                        method,
                        url,
                        attempt + 2,
                        max_retries + 1,
                        response.status_code,
                        delay,
                    )
                    continue

                # The final response: no retry follows it.
                success = 200 <= response.status_code < 300
                parse_error: Exception | None = None
                # Only a 2xx is returned to the caller, so only a 2xx is parsed:
                # any other status raises below instead.
                if parse is not None and success:
                    try:
                        parsed = parse(response.json())
                    except Exception as exc:  # noqa: BLE001 - raised after the event
                        parse_error = exc
                stored = False
                # A body that failed to parse would fail on every hit too, so only
                # one a later hit can use is stored.
                cache_headers: dict[str, str] | None = None
                if use_cache and success and parse_error is None:
                    cache_headers = {
                        k: v
                        for k, v in response.headers.items()
                        if k.lower() in _CACHED_HEADERS
                    }
                    if not all(
                        k.isascii() and v.isascii() for k, v in cache_headers.items()
                    ):
                        # The cache keeps headers as decoded strings, and a hit is
                        # rebuilt as a response from them, which encodes header
                        # strings as ASCII, so this entry could never be served.
                        # Not stored at all, rather than stored without the header.
                        cache_headers = None
                        logger.debug(
                            "Not caching %s %s: a response header it keeps is not "
                            "ASCII",
                            method.upper(),
                            response.request.url,
                        )
                if cache_headers is not None:
                    assert self._cache is not None  # narrowed by use_cache
                    try:
                        if True:  # ASYNC
                            store = functools.partial(
                                store_unless_cleared,
                                self._cache,
                                generation,
                                cache_key,
                                response.status_code,
                                cache_headers,
                                response.content,
                            )
                            if not open_budgets(self._budget_key):
                                # Awaited before the event and the return, like
                                # the lookup.
                                stored = await asyncio.to_thread(store)
                            else:
                                # A budgeted call's event reports what it stored,
                                # even when the task is cancelled meanwhile, so
                                # the store runs on a worker it then waits for.
                                # The copied context is what to_thread passes.
                                pending = asyncio.get_running_loop().run_in_executor(
                                    None,
                                    functools.partial(
                                        contextvars.copy_context().run, store
                                    ),
                                )
                                try:
                                    await asyncio.wait((pending,))
                                except asyncio.CancelledError:
                                    while not pending.done():
                                        try:
                                            await asyncio.wait((pending,))
                                        except asyncio.CancelledError:
                                            pass  # Raised once, below.
                                    failure = pending.exception()
                                    if failure is None:
                                        stored = pending.result()
                                    else:
                                        logger.warning(
                                            "Could not store the response to %s "
                                            "%s in the cache: %s",
                                            method.upper(),
                                            response.request.url,
                                            failure,
                                        )
                                    raise
                                stored = pending.result()
                        else:
                            stored = store_unless_cleared(
                                self._cache,
                                generation,
                                cache_key,
                                response.status_code,
                                cache_headers,
                                response.content,
                            )
                    except Exception as exc:  # noqa: BLE001 - any ResponseCache
                        # The response is good, so a store the cache could not make
                        # is logged, never raised, and the event reports nothing
                        # stored.
                        logger.warning(
                            "Could not store the response to %s %s in the cache: %s",
                            method.upper(),
                            response.request.url,
                            exc,
                        )
                    else:
                        if not stored:
                            logger.debug(
                                "Not caching %s %s: the cache was cleared while the "
                                "request was in flight",
                                method.upper(),
                                response.request.url,
                            )
                if (
                    self._cache is not None
                    and method.upper() in _WRITE_METHODS
                    and 200 <= response.status_code < 300
                ):
                    # Any cached read may now be stale: the written URL, list pages,
                    # query variants, other representations. So the whole cache
                    # goes, also under no_cache(), which skips reads and stores but
                    # must not leave stale entries behind. The write has already
                    # happened, so a failing clear is logged, never raised.
                    if True:  # ASYNC
                        cancelled: asyncio.CancelledError | None = None
                    try:
                        if True:  # ASYNC
                            # The write is done, so its clear finishes before this
                            # call ends, even when the task is cancelled while the
                            # clear waits for a worker: left running, it could reach
                            # a cache close() has closed. The cancellation is raised
                            # once the clear is over. A future, not a task, so that
                            # cancelling every task at loop shutdown skips no clear;
                            # the copied context is what to_thread would pass.
                            clear = asyncio.get_running_loop().run_in_executor(
                                None,
                                functools.partial(
                                    contextvars.copy_context().run,
                                    clear_fenced,
                                    self._cache,
                                ),
                            )
                            while not clear.done():
                                try:
                                    await asyncio.wait((clear,))
                                except asyncio.CancelledError as exc:
                                    cancelled = exc
                            try:
                                clear.result()
                            except asyncio.CancelledError as exc:
                                # Raised by the backend, not delivered to this task:
                                # a failed clear like any other.
                                raise RuntimeError("the clear was cancelled") from exc
                        else:
                            clear_fenced(self._cache)
                    except Exception as exc:  # noqa: BLE001 - any ResponseCache
                        logger.warning(
                            "Could not clear the response cache after %s %s: %s",
                            method.upper(),
                            url,
                            exc,
                        )
                    if True:  # ASYNC
                        if cancelled is not None:
                            raise cancelled
                # Emitted before the error boundary so the event exists even when
                # the call raises.
                observed = True
                self._observe(
                    RequestEvent(
                        method=method.upper(),
                        url=str(response.request.url),
                        status_code=response.status_code,
                        source="network",
                        elapsed_ms=elapsed_ms,
                        attempts=attempt + 1,
                        stored=stored,
                        ratelimit=ratelimit,
                        cache_age_seconds=cache_age,
                        cache_age_rejected=age_rejected,
                    )
                )
                if parse_error is not None:
                    raise parse_error
                # The retry policy is done deciding: this is the final response,
                # so map failures here, before any endpoint parses the body.
                raise_for_response(response)
                return response if parse is None else parsed

            # Only an empty range gets here: the caller assigned a negative
            # limit after construction. No attempt was sent.
            raise ValueError("max_retries must be >= 0")
        except BaseException as exc:
            # A call ended any other way (cancelled, interrupted, or by an
            # exception the SDK does not handle) after spending attempts from a
            # request budget still gets its one event, so the attempts of a
            # budget's events add up to what it charged. Without a budget, or
            # before the first attempt, it emits none, as before.
            if attempts and not observed and open_budgets(self._budget_key):
                if in_flight:
                    last_elapsed_ms = (time.monotonic() - t0) * 1000
                try:
                    self._observe(
                        RequestEvent(
                            method=method.upper(),
                            url=last_url,
                            status_code=last_status,
                            source="network",
                            elapsed_ms=last_elapsed_ms,
                            attempts=attempts,
                            stored=stored,
                            ratelimit=last_ratelimit,
                            error=type(exc).__name__,
                            cache_age_seconds=cache_age,
                            cache_age_rejected=age_rejected,
                        )
                    )
                except BaseException:  # noqa: BLE001 - whatever the callback raises
                    # The call's own ending wins over a callback failing to
                    # report it; the failure stays on it as __context__.
                    raise exc
            raise

    # --- Cache ---

    async def _discard(self, cache: ResponseCache, key: str) -> None:
        """Ask *cache* to drop *key*. Best effort: a failure is logged, not raised."""
        try:
            if True:  # ASYNC
                await asyncio.to_thread(cache.delete, key)
            else:
                cache.delete(key)
        except Exception as exc:  # noqa: BLE001 - any ResponseCache
            logger.warning("Could not drop a rejected cache entry: %s", exc)

    @asynccontextmanager
    async def no_cache(self) -> AsyncGenerator[Self]:
        """Bypass the response cache for the current execution context.

        Scopes nest, and the exact previous state is restored on exit, including
        when the block raises. Each task carries its own state, so one task
        leaving a scope never re-enables another's cache. A task copies the
        context when it is created, so a task created before the block does
        not see the scope even if it runs inside it.
        """
        if True:  # ASYNC
            pass
        else:
            """Bypass the response cache for the current execution context.

            Scopes nest, and the exact previous state is restored on exit, including
            when the block raises. Each thread carries its own state, so one thread
            leaving a scope never re-enables another's cache. Work submitted to a
            thread pool runs in the worker's own context, not the one holding the
            scope: enter it inside the worker, or submit
            ``contextvars.copy_context().run`` with the copy taken inside the block.
            """
        token = _CACHE_BYPASS.set(_CACHE_BYPASS.get() | {id(self)})
        try:
            yield self
        finally:
            _CACHE_BYPASS.reset(token)

    @asynccontextmanager
    async def cache_max_age(self, seconds: float) -> AsyncGenerator[Self]:
        """Reuse only unexpired entries stored at most ``seconds`` ago.

        The limit must be finite and nonnegative. Each lookup checks its own
        entry. Older entries and entries of unknown age count as misses without
        being deleted. A miss fetches and caches as usual, or raises
        ``CacheMissError`` inside ``cache_only()``. ``no_cache()`` still bypasses
        both lookup and storage.

        The scope follows the same context rules as ``no_cache()``. The
        strictest enclosing limit applies until its scope exits.
        """
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise TypeError("seconds must be a number")
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("seconds must be finite and nonnegative")
        outer = self._cache_max_age.get()
        token = self._cache_max_age.set(
            seconds if outer is None else min(outer, seconds)
        )
        try:
            yield self
        finally:
            self._cache_max_age.reset(token)

    @asynccontextmanager
    async def cache_only(self) -> AsyncGenerator[Self]:
        """Serve only from the response cache for the current execution context.

        A request the cache cannot serve - a miss, an expired entry, a non-GET,
        a job status read (``exports.get()``, ``uploads.get()``), a disabled
        cache or an enclosing ``no_cache()`` - raises ``CacheMissError`` before
        any network I/O.

        Scopes nest, and the exact previous state is restored on exit, including
        when the block raises. A scope covers the same execution context as a
        ``no_cache()`` scope would, and the ``no_cache()`` docstring explains
        what that means for concurrent work.
        """
        token = _CACHE_ONLY.set(_CACHE_ONLY.get() | {id(self)})
        try:
            yield self
        finally:
            _CACHE_ONLY.reset(token)

    @asynccontextmanager
    async def request_budget(self, limit: int) -> AsyncGenerator[RequestBudget]:
        """Allow this client at most *limit* network attempts inside the block.

        Every network attempt costs one, retries and failed connections included,
        so the block never sends more than *limit*. A cache hit and a request
        ``cache_only()`` refuses cost nothing, even once the budget is spent. An
        attempt the budget cannot afford is not sent: the call raises
        ``RequestBudgetExhaustedError`` instead, without waiting for a retry the
        budget is already spent for. A call whose last affordable attempt
        succeeds returns normally, and one whose last attempt fails without a
        retry due raises that failure as usual.

        The budget counts this client's requests only, and only those made in
        the current execution context, tasks created inside the block included:
        they share it, and together never spend more than *limit*. A task created
        inside the block keeps drawing from it after the block exits. Scopes
        nest: an attempt is charged to every enclosing budget of this client and
        refused when any of them is spent, so an inner budget never lifts an
        outer limit. An unresolved proxy awaited from several tasks sends its one
        request in the context of the first, so that task's budget pays for it,
        and a refusal reaches every task waiting on it.

        Args:
            limit: Network attempts allowed, ``>= 0``.

        Yields:
            The ``RequestBudget``, whose ``used`` and ``remaining`` follow the
            attempts as they are charged.

        Raises:
            ValueError: *limit* is negative.
            TypeError: *limit* is not an ``int``.
        """
        if True:  # ASYNC
            pass
        else:
            """Allow this client at most *limit* network attempts inside the block.

            Every network attempt costs one, retries and failed connections
            included, so the block never sends more than *limit*. A cache hit and
            a request ``cache_only()`` refuses cost nothing, even once the budget is
            spent. An attempt the budget cannot afford is not sent: the call
            raises ``RequestBudgetExhaustedError`` instead, without waiting for a
            retry the budget is already spent for. A call whose last affordable
            attempt succeeds returns normally, and one whose last attempt fails
            without a retry due raises that failure as usual.

            The budget counts this client's requests only, and only those made in
            the current execution context: another thread is not limited unless it
            runs in a copy of that context, and work submitted to a thread pool
            runs in the worker's own context. To share
            the budget with workers, submit ``contextvars.copy_context().run`` with
            a copy taken inside the block, one copy per call; they then draw from
            it together and never spend more than *limit*. Scopes nest: an attempt
            is charged to every enclosing budget of this client and refused when
            any of them is spent, so an inner budget never lifts an outer limit.

            Args:
                limit: Network attempts allowed, ``>= 0``.

            Yields:
                The ``RequestBudget``, whose ``used`` and ``remaining`` follow the
                attempts as they are charged.

            Raises:
                ValueError: *limit* is negative.
                TypeError: *limit* is not an ``int``.
            """
        with budget_scope(self._budget_key, limit) as budget:
            yield budget

    def clear_cache(self) -> None:
        """Purge all cached responses. No-op when caching is disabled.

        A read already in flight, through this client or any other sharing the
        cache, returns its response but does not store it, so nothing fetched
        before the purge is cached after it. That holds even when the purge
        fails.

        Raises:
            CacheError: The backend could not purge its entries, chained to its
                own error, which is wrapped when it is not a ``CacheError``
                already: a closed cache's ``RuntimeError`` arrives this way, with
                ``path`` ``None``. Nothing is retried or deleted in its place.
        """
        if self._cache is None:
            return
        try:
            clear_fenced(self._cache)
        except CacheError:
            raise
        except Exception as exc:  # any ResponseCache may signal failure by raising
            raise CacheError(
                f"Could not clear the response cache: {exc}",
                operation="clear the cache",
            ) from exc

    # --- Database ---

    @cached_property
    def artists(self) -> Artists:
        return Artists(self)

    @cached_property
    def labels(self) -> Labels:
        return Labels(self)

    @cached_property
    def masters(self) -> Masters:
        return Masters(self)

    @cached_property
    def releases(self) -> Releases:
        return Releases(self)

    def search(self, **params: Any) -> AsyncPage[SearchResult]:
        """Search the Discogs database.

        Accepts any Discogs search parameter as a keyword argument
        (e.g. ``query``, ``type``, ``title``, ``artist``, ``label``, ``genre``).

        Returns an auto-paging iterator of search results.
        """
        return SearchResource(self)(**params)

    # --- Marketplace ---

    @cached_property
    def marketplace(self) -> Marketplace:
        return Marketplace(self)

    # --- Inventory ---

    @cached_property
    def exports(self) -> Exports:
        return Exports(self)

    @cached_property
    def uploads(self) -> Uploads:
        return Uploads(self)

    # --- Users ---

    @cached_property
    def user(self) -> UserNamespace:
        return UserNamespace(self)

    @cached_property
    def users(self) -> Users:
        return Users(self)

    # --- Lists ---

    @cached_property
    def lists(self) -> Lists:
        return Lists(self)

    # --- Lifecycle ---

    async def close(self) -> None:
        """Close the HTTP client and response cache this instance created.

        A custom ``http_client`` or ``ResponseCache`` passed to the constructor
        is left open. The owned cache is closed even when closing the HTTP
        client raises or is interrupted.
        """
        try:
            if self._owns_client:
                await self._http_client.aclose()
        finally:
            if self._owns_cache and self._cache is not None:
                self._cache.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()
