"""A cached body is validated before it is stored and on every hit (#175)."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, patch

import pydantic
import pytest
import respx

from discogs_sdk import (
    AsyncDiscogs,
    CacheEntry,
    CacheMissError,
    DiscogsError,
    MemoryCache,
    ResponseCache,
    SQLiteCache,
)
from tests.conftest import (
    cache_key,
    exclusive_lock,
    make_artist_release,
    make_collection_folder,
    make_identity,
    make_paginated_response,
    make_release,
    mock_router,
    seed_cache,
)


async def _release(client: AsyncDiscogs) -> Any:
    return (await client.releases.get(352665)).title


async def _folders(client: AsyncDiscogs) -> Any:
    folders = await client.users.get("trent_reznor").collection.folders.list()
    return [f.name for f in folders]


async def _page(client: AsyncDiscogs) -> Any:
    return [r.title async for r in client.artists.get(3857).releases.list()]


async def _identity(client: AsyncDiscogs) -> Any:
    return (await client.user.identity()).username


@dataclass(frozen=True)
class Endpoint:
    path: str
    params: dict[str, Any] | None
    valid: dict[str, Any]
    invalid: dict[str, Any]
    call: Callable[[AsyncDiscogs], Awaitable[Any]]
    expected: Any


ENDPOINTS = {
    "lazy": Endpoint(
        "/releases/352665",
        None,
        make_release(),
        {"id": "not a number", "title": "The Downward Spiral"},
        _release,
        "The Downward Spiral",
    ),
    "list": Endpoint(
        "/users/trent_reznor/collection/folders",
        None,
        {"folders": [make_collection_folder()]},
        {"folders": [{"id": "not a number", "name": "All"}]},
        _folders,
        ["All"],
    ),
    "page": Endpoint(
        "/artists/3857/releases",
        {"page": 1},
        make_paginated_response("releases", [make_artist_release()]),
        make_paginated_response("releases", [{"id": "not a number"}]),
        _page,
        ["Pretty Hate Machine"],
    ),
    "identity": Endpoint(
        "/oauth/identity",
        None,
        make_identity(),
        {"id": "not a number", "username": "trent_reznor"},
        _identity,
        "trent_reznor",
    ),
}


@pytest.fixture(params=list(ENDPOINTS))
def endpoint(request) -> Endpoint:
    return ENDPOINTS[request.param]


@pytest.fixture(params=["memory", "sqlite"])
def backend(request, tmp_path):
    cache = (
        MemoryCache(ttl=600)
        if request.param == "memory"
        else SQLiteCache(ttl=600, cache_dir=tmp_path)
    )
    yield cache
    cache.close()


class NoDeleteCache(ResponseCache):
    """A third-party backend written before ``delete`` existed."""

    def __init__(self) -> None:
        super().__init__(ttl=0)
        self.store: dict[str, CacheEntry] = {}

    def get(self, key: str) -> CacheEntry | None:
        return self.store.get(key)

    def set(
        self, key: str, status_code: int, headers: dict[str, str], body: bytes
    ) -> None:
        self.store[key] = (status_code, headers, body)

    def clear(self) -> None:
        self.store.clear()

    def close(self) -> None:
        pass


class RaisingDeleteCache(NoDeleteCache):
    def delete(self, key: str) -> None:
        raise RuntimeError("backend is down")


def _body(cache: ResponseCache, key: str) -> Any:
    entry = cache.get(key)
    return None if entry is None else json.loads(entry[2])


class TestFreshBodies:
    async def test_invalid_body_raises_and_is_not_stored(self, endpoint, backend):
        events = []
        with mock_router() as router:
            router.get(endpoint.path).respond(200, json=endpoint.invalid)
            client = AsyncDiscogs(token="t", cache=backend, on_request=events.append)
            with pytest.raises(pydantic.ValidationError):
                await endpoint.call(client)
            key = cache_key(client, endpoint.path, params=endpoint.params)
            await client.close()
        assert backend.get(key) is None
        assert [(e.source, e.stored) for e in events] == [("network", False)]

    async def test_valid_body_is_stored_and_served(self, endpoint, backend):
        events = []
        with mock_router() as router:
            route = router.get(endpoint.path).respond(200, json=endpoint.valid)
            client = AsyncDiscogs(token="t", cache=backend, on_request=events.append)
            assert await endpoint.call(client) == endpoint.expected
            assert await endpoint.call(client) == endpoint.expected
            await client.close()
        assert route.call_count == 1
        assert [(e.source, e.stored) for e in events] == [
            ("network", True),
            ("cache", False),
        ]


class TestInvalidCacheHits:
    async def test_valid_refetch_replaces_the_entry(self, endpoint, backend):
        events = []
        with mock_router() as router:
            route = router.get(endpoint.path).respond(200, json=endpoint.valid)
            client = AsyncDiscogs(token="t", cache=backend, on_request=events.append)
            key = seed_cache(
                client, backend, endpoint.path, endpoint.invalid, params=endpoint.params
            )
            assert await endpoint.call(client) == endpoint.expected
            await client.close()
        assert route.call_count == 1
        assert [(e.source, e.attempts, e.stored) for e in events] == [
            ("network", 1, True)
        ]
        assert _body(backend, key) == endpoint.valid

    async def test_invalid_refetch_raises_and_drops_the_entry(self, endpoint, backend):
        events = []
        with mock_router() as router:
            route = router.get(endpoint.path).respond(200, json=endpoint.invalid)
            client = AsyncDiscogs(token="t", cache=backend, on_request=events.append)
            key = seed_cache(
                client, backend, endpoint.path, endpoint.invalid, params=endpoint.params
            )
            with pytest.raises(pydantic.ValidationError):
                await endpoint.call(client)
            await client.close()
        assert route.call_count == 1
        assert [(e.source, e.stored) for e in events] == [("network", False)]
        assert backend.get(key) is None

    async def test_cache_only_raises_a_miss_and_drops_the_entry(
        self, endpoint, backend, caplog
    ):
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        events = []
        with mock_router(assert_all_called=False) as router:
            route = router.get(endpoint.path).respond(200, json=endpoint.valid)
            client = AsyncDiscogs(token="t", cache=backend, on_request=events.append)
            key = seed_cache(
                client, backend, endpoint.path, endpoint.invalid, params=endpoint.params
            )
            async with client.cache_only():
                with pytest.raises(CacheMissError):
                    await endpoint.call(client)
            await client.close()
        assert route.call_count == 0
        assert [(e.source, e.status_code, e.attempts) for e in events] == [
            ("miss", None, 0)
        ]
        assert backend.get(key) is None
        assert any(r.levelno == logging.WARNING for r in caplog.records)

    async def test_rejected_hit_then_retried_fetch_emits_one_event(
        self, endpoint, backend
    ):
        events = []
        with mock_router() as router:
            router.get(endpoint.path).mock(
                side_effect=[
                    respx.MockResponse(503),
                    respx.MockResponse(200, json=endpoint.valid),
                ]
            )
            client = AsyncDiscogs(
                token="t", cache=backend, max_retries=1, on_request=events.append
            )
            seed_cache(
                client, backend, endpoint.path, endpoint.invalid, params=endpoint.params
            )
            with patch("asyncio.sleep", new_callable=AsyncMock):
                assert await endpoint.call(client) == endpoint.expected
            await client.close()
        assert [(e.source, e.status_code, e.attempts) for e in events] == [
            ("network", 200, 2)
        ]

    async def test_malformed_page_envelope_is_rejected(self, backend):
        endpoint = ENDPOINTS["page"]
        with mock_router() as router:
            route = router.get(endpoint.path).respond(200, json=endpoint.valid)
            client = AsyncDiscogs(token="t", cache=backend)
            key = seed_cache(
                client, backend, endpoint.path, {"releases": {}}, params=endpoint.params
            )
            assert await endpoint.call(client) == endpoint.expected
            await client.close()
        assert route.call_count == 1
        assert _body(backend, key) == endpoint.valid

    async def test_backend_without_delete_never_serves_the_entry(self, endpoint):
        cache = NoDeleteCache()
        with mock_router(assert_all_called=False) as router:
            route = router.get(endpoint.path).respond(200, json=endpoint.valid)
            client = AsyncDiscogs(token="t", cache=cache)
            key = seed_cache(
                client, cache, endpoint.path, endpoint.invalid, params=endpoint.params
            )
            for _ in range(3):
                async with client.cache_only():
                    with pytest.raises(CacheMissError):
                        await endpoint.call(client)
            assert route.call_count == 0
            assert _body(cache, key) == endpoint.invalid
            assert await endpoint.call(client) == endpoint.expected
            await client.close()
        assert route.call_count == 1
        assert _body(cache, key) == endpoint.valid


def _seed_status(client: AsyncDiscogs, cache: ResponseCache, status: int) -> str:
    """Store a valid release body under *status*, as no SDK store ever would."""
    endpoint = ENDPOINTS["lazy"]
    key = cache_key(client, endpoint.path)
    cache.set(
        key,
        status,
        {"content-type": "application/json"},
        json.dumps(endpoint.valid).encode(),
    )
    return key


@pytest.fixture(params=["memory", "sqlite", "custom"])
def any_backend(request, tmp_path):
    if request.param == "memory":
        cache: ResponseCache = MemoryCache(ttl=600)
    elif request.param == "sqlite":
        cache = SQLiteCache(ttl=600, cache_dir=tmp_path)
    else:
        cache = RaisingDeleteCache()
    yield cache
    cache.close()


class TestErrorStatusHits:
    """A cache hit whose status is not 2xx is never served as a success."""

    @pytest.mark.parametrize("status", [503, 404, 302])
    async def test_hit_is_logged_dropped_and_refetched(
        self, any_backend, caplog, status
    ):
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        endpoint = ENDPOINTS["lazy"]
        events = []
        with mock_router() as router:
            route = router.get(endpoint.path).respond(200, json=endpoint.valid)
            client = AsyncDiscogs(
                token="t", cache=any_backend, on_request=events.append
            )
            key = _seed_status(client, any_backend, status)
            assert await endpoint.call(client) == endpoint.expected
            await client.close()
        assert route.call_count == 1
        assert [(e.source, e.status_code, e.stored) for e in events] == [
            ("network", 200, True)
        ]
        assert any_backend.get(key)[0] == 200
        assert any(
            r.levelno == logging.WARNING and f"status {status}" in r.getMessage()
            for r in caplog.records
        )
        if isinstance(any_backend, RaisingDeleteCache):
            # The refetch replaced the entry, so only this shows the delete.
            assert "Could not drop a rejected cache entry" in caplog.text

    async def test_cache_only_raises_a_miss_and_drops_the_entry(self, backend):
        endpoint = ENDPOINTS["lazy"]
        with mock_router(assert_all_called=False) as router:
            route = router.get(endpoint.path).respond(200, json=endpoint.valid)
            client = AsyncDiscogs(token="t", cache=backend)
            key = _seed_status(client, backend, 503)
            async with client.cache_only():
                with pytest.raises(CacheMissError):
                    await endpoint.call(client)
            await client.close()
        assert route.call_count == 0
        assert backend.get(key) is None


class TestNonAsciiCachedHeaders:
    """A response whose kept headers could not be rebuilt on a hit is returned but
    never stored, so no later hit raises."""

    async def test_response_is_returned_and_not_stored(self, backend, caplog):
        caplog.set_level(logging.DEBUG, logger="discogs_sdk")
        endpoint = ENDPOINTS["lazy"]
        events = []
        with mock_router() as router:
            route = router.get(endpoint.path).respond(
                200, json=endpoint.valid, headers=[(b"ETag", b'"\xe9"')]
            )
            client = AsyncDiscogs(token="t", cache=backend, on_request=events.append)
            for _ in range(2):
                assert await endpoint.call(client) == endpoint.expected
            key = cache_key(client, endpoint.path)
            await client.close()
        assert route.call_count == 2
        assert [(e.source, e.stored) for e in events] == [
            ("network", False),
            ("network", False),
        ]
        assert backend.get(key) is None
        assert any(
            r.levelno == logging.DEBUG and "is not ASCII" in r.getMessage()
            for r in caplog.records
        )


class TestFailingDelete:
    async def test_failed_delete_is_logged_and_the_call_refetches(
        self, tmp_path, caplog, fast_sqlite_busy_timeout
    ):
        cache = SQLiteCache(ttl=600, cache_dir=tmp_path)
        endpoint = ENDPOINTS["lazy"]
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router() as router:
            route = router.get(endpoint.path).respond(200, json=endpoint.valid)
            client = AsyncDiscogs(token="t", cache=cache)
            seed_cache(client, cache, endpoint.path, endpoint.invalid)
            with exclusive_lock(tmp_path):
                assert await endpoint.call(client) == endpoint.expected
            await client.close()
        cache.close()
        assert route.call_count == 1
        assert any(
            r.levelno == logging.WARNING
            and "could not delete an entry: database is locked" in r.getMessage()
            for r in caplog.records
        )

    async def test_failed_delete_under_cache_only_raises_a_miss(
        self, tmp_path, caplog, fast_sqlite_busy_timeout
    ):
        cache = SQLiteCache(ttl=600, cache_dir=tmp_path)
        endpoint = ENDPOINTS["lazy"]
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router(assert_all_called=False) as router:
            route = router.get(endpoint.path).respond(200, json=endpoint.valid)
            client = AsyncDiscogs(token="t", cache=cache)
            seed_cache(client, cache, endpoint.path, endpoint.invalid)
            with exclusive_lock(tmp_path):
                async with client.cache_only():
                    with pytest.raises(CacheMissError):
                        await endpoint.call(client)
            await client.close()
        cache.close()
        assert route.call_count == 0
        assert any(
            r.levelno == logging.WARNING and "database is locked" in r.getMessage()
            for r in caplog.records
        )

    async def test_raising_delete_is_logged_and_ignored(self, caplog):
        cache = RaisingDeleteCache()
        endpoint = ENDPOINTS["lazy"]
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router() as router:
            route = router.get(endpoint.path).respond(200, json=endpoint.valid)
            client = AsyncDiscogs(token="t", cache=cache)
            seed_cache(client, cache, endpoint.path, endpoint.invalid)
            assert await endpoint.call(client) == endpoint.expected
            await client.close()
        assert route.call_count == 1
        assert any(
            r.levelno == logging.WARNING and "backend is down" in r.getMessage()
            for r in caplog.records
        )


class TestPageStaysPut:
    async def test_rejected_page_leaves_the_paginator_unchanged(self, backend):
        endpoint = ENDPOINTS["page"]
        with mock_router() as router:
            route = router.get(endpoint.path).mock(
                side_effect=[
                    respx.MockResponse(200, json=endpoint.invalid),
                    respx.MockResponse(200, json=endpoint.valid),
                ]
            )
            client = AsyncDiscogs(token="t", cache=backend)
            seed_cache(
                client, backend, endpoint.path, endpoint.invalid, params=endpoint.params
            )
            page = client.artists.get(3857).releases.list()
            with pytest.raises(pydantic.ValidationError):
                await anext(page)
            assert page.page is None
            assert page.total_items is None
            assert [r.title async for r in page] == ["Pretty Hate Machine"]
            await client.close()
        assert route.call_count == 2


async def _fields(client: AsyncDiscogs) -> Any:
    fields = await client.users.get("trent_reznor").collection.fields.list()
    return [f.name for f in fields]


async def _fetched_page(client: AsyncDiscogs) -> Any:
    result = await client.artists.get(3857).releases.list().fetch()
    return [r.title for r in result.items]


async def _price_suggestions(client: AsyncDiscogs) -> Any:
    return (await client.releases.get(352665).price_suggestions.get()).conditions


def _page_with(**pagination: Any) -> dict[str, Any]:
    body = make_paginated_response("releases", [make_artist_release()])
    body["pagination"].update(pagination)
    return body


FOLDERS = "/users/trent_reznor/collection/folders"
FIELDS = "/users/trent_reznor/collection/fields"
RELEASES = "/artists/3857/releases"


@dataclass(frozen=True)
class Malformed:
    path: str
    params: dict[str, Any] | None
    body: Any
    call: Callable[[AsyncDiscogs], Awaitable[Any]]
    error: type[Exception]
    message: str | None


MALFORMED = {
    "folders-object": Malformed(
        FOLDERS,
        None,
        {"folders": {}},
        _folders,
        DiscogsError,
        f'GET {FOLDERS}: "folders" is an object, expected an array',
    ),
    "folders-string": Malformed(
        FOLDERS,
        None,
        {"folders": ""},
        _folders,
        DiscogsError,
        f'GET {FOLDERS}: "folders" is a string, expected an array',
    ),
    "fields-null": Malformed(
        FIELDS,
        None,
        {"fields": None},
        _fields,
        DiscogsError,
        f'GET {FIELDS}: "fields" is null, expected an array',
    ),
    "fields-array-body": Malformed(
        FIELDS,
        None,
        [make_collection_folder()],
        _fields,
        DiscogsError,
        f"GET {FIELDS}: response body is an array, expected an object",
    ),
    "page-boolean-page-number": Malformed(
        RELEASES,
        {"page": 1},
        _page_with(page=True),
        _page,
        DiscogsError,
        f'GET {RELEASES}: "pagination.page" is a boolean, expected an integer or null',
    ),
    "page-number-next-link": Malformed(
        RELEASES,
        {"page": 1},
        _page_with(urls={"next": 2}),
        _page,
        DiscogsError,
        f'GET {RELEASES}: "pagination.urls.next" is a number, '
        "expected a string or null",
    ),
    "fetch-string-page-count": Malformed(
        RELEASES,
        {"page": 1},
        _page_with(pages="2"),
        _fetched_page,
        DiscogsError,
        f'GET {RELEASES}: "pagination.pages" is a string, expected an integer or null',
    ),
    "price-suggestions-bad-price": Malformed(
        "/marketplace/price_suggestions/352665",
        None,
        {
            "Mint (M)": {"currency": "USD", "value": 25.0},
            "Very Good Plus (VG+)": {"currency": "USD", "value": "a lot"},
        },
        _price_suggestions,
        pydantic.ValidationError,
        None,
    ),
}


class TestMalformedShapes:
    """A body of the wrong shape raises on every call and is never stored (#308)."""

    @pytest.mark.parametrize("name", list(MALFORMED))
    async def test_raises_and_is_not_stored(self, name, backend):
        shape = MALFORMED[name]
        events = []
        with mock_router() as router:
            route = router.get(shape.path).respond(200, json=shape.body)
            client = AsyncDiscogs(token="t", cache=backend, on_request=events.append)
            for _ in range(2):
                with pytest.raises(shape.error) as exc_info:
                    await shape.call(client)
                if shape.message is not None:
                    assert str(exc_info.value) == shape.message
            key = cache_key(client, shape.path, params=shape.params)
            await client.close()
        assert backend.get(key) is None
        assert route.call_count == 2
        assert [(e.source, e.stored) for e in events] == [("network", False)] * 2
