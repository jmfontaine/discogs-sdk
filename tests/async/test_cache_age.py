"""A reader's age limit never shortens the lifetime of a shared entry."""

from __future__ import annotations

import asyncio
import json

import httpx2
import pytest
import respx

from discogs_sdk import (
    AsyncDiscogs,
    CacheMissError,
    DiscogsConnectionError,
    MemoryCache,
    RequestBudgetExhaustedError,
    RequestEvent,
)
from tests.conftest import (
    BASE_URL,
    cache_key,
    exclusive_lock,
    make_artist_release,
    make_paginated_response,
    make_release,
    seed_cache,
)
from tests.doubles.caches import NoDeleteCache, seed_legacy_row

PATH = "/releases/352665"


async def _title(client: AsyncDiscogs) -> str:
    return (await client.releases.get(352665)).title


def _outcome(event: RequestEvent):
    return (
        event.source,
        event.cache_age_seconds,
        event.cache_age_rejected,
        event.attempts,
        event.stored,
    )


@pytest.mark.parametrize("sqlite", [False, True])
async def test_age_is_inclusive_but_expiry_is_not(
    sqlite, tmp_path, cache_clock, respx_mock
):
    events = []
    route = respx_mock.get(PATH).respond(200, json=make_release(title="original"))
    async with AsyncDiscogs(
        token="t",
        cache=True,
        cache_dir=tmp_path if sqlite else None,
        cache_ttl=900,
        on_request=events.append,
    ) as client:
        start = cache_clock.now
        async with client.cache_max_age(600):
            assert await _title(client) == "original"
            async with client.cache_only():
                for age in (599.75, 600):
                    cache_clock.now = start + age
                    assert await _title(client) == "original"
                cache_clock.now = start + 600.25
                with pytest.raises(CacheMissError):
                    await _title(client)
        cache_clock.now = start + 900
        async with client.cache_max_age(1800), client.cache_only():
            with pytest.raises(CacheMissError):
                await _title(client)
    assert route.call_count == 1
    assert list(map(_outcome, events)) == [
        ("network", None, False, 1, True),
        ("cache", 599.75, False, 0, False),
        ("cache", 600, False, 0, False),
        ("miss", 600.25, True, 0, False),
        ("miss", None, False, 0, False),
    ]


async def test_reopen_refresh_and_reuse(tmp_path, cache_clock, respx_mock):
    route = respx_mock.get(PATH).mock(
        side_effect=[
            respx.MockResponse(200, json=make_release(title="original")),
            httpx2.ConnectError("offline"),
            respx.MockResponse(200, json=make_release(title="replacement")),
        ]
    )
    async with AsyncDiscogs(
        token="t", cache=True, cache_dir=tmp_path, cache_ttl=900
    ) as writer:
        assert await _title(writer) == "original"
    cache_clock.now += 601
    events = []
    async with (
        AsyncDiscogs(
            token="t",
            cache=True,
            cache_dir=tmp_path,
            cache_ttl=30,
            max_retries=0,
            on_request=events.append,
        ) as client,
        AsyncDiscogs(
            token="t", cache=True, cache_dir=tmp_path, on_request=events.append
        ) as other,
        client.cache_max_age(600),
        other.cache_only(),
    ):
        async with client.cache_only():
            with pytest.raises(CacheMissError):
                await _title(client)
        assert await _title(other) == "original"
        async with client.request_budget(0):
            with pytest.raises(RequestBudgetExhaustedError):
                await _title(client)
        assert await _title(other) == "original"
        with pytest.raises(DiscogsConnectionError):
            await _title(client)
        assert await _title(other) == "original"
        assert await _title(client) == "replacement"
        cache_clock.now += 1
        async with other.cache_max_age(1):
            assert await _title(other) == "replacement"
    assert route.call_count == 3
    assert list(map(_outcome, events)) == [
        ("miss", 601, True, 0, False),
        ("cache", 601, False, 0, False),
        ("refused", 601, True, 0, False),
        ("cache", 601, False, 0, False),
        ("network", 601, True, 1, False),
        ("cache", 601, False, 0, False),
        ("network", 601, True, 1, True),
        ("cache", 1, False, 0, False),
    ]


@pytest.mark.parametrize("legacy", [False, True], ids=["custom", "legacy-sqlite"])
async def test_unknown_age_requires_refresh_only_with_limit(
    legacy, tmp_path, cache_clock, respx_mock
):
    events = []
    route = respx_mock.get(PATH).respond(200, json=make_release(title="new"))
    custom = NoDeleteCache()
    async with AsyncDiscogs(
        token="t",
        cache=True if legacy else custom,
        cache_dir=tmp_path,
        on_request=events.append,
    ) as client:
        old = make_release(title="old")
        if legacy:
            seed_legacy_row(
                tmp_path,
                cache_key(client, PATH),
                json.dumps(old).encode(),
                cache_clock.now + 60,
            )
        else:
            seed_cache(client, custom, PATH, old)
        async with client.cache_only():
            async with client.cache_max_age(600):
                with pytest.raises(CacheMissError):
                    await _title(client)
            assert await _title(client) == "old"
        async with client.cache_max_age(600):
            assert await _title(client) == "new"
        assert await _title(client) == "new"
    assert route.call_count == 1
    assert list(map(_outcome, events)) == [
        ("miss", None, True, 0, False),
        ("cache", None, False, 0, False),
        ("network", None, True, 1, True),
        ("cache", 0 if legacy else None, False, 0, False),
    ]


@pytest.mark.usefixtures("fast_sqlite_busy_timeout")
async def test_bypass_and_failed_store_keep_original(tmp_path, cache_clock, respx_mock):
    events = []
    route = respx_mock.get(PATH).mock(
        side_effect=[
            respx.MockResponse(200, json=make_release(title=title))
            for title in ("old", "bypass", "unstored")
        ]
    )
    async with AsyncDiscogs(
        token="t", cache=True, cache_dir=tmp_path, on_request=events.append
    ) as client:
        assert await _title(client) == "old"
        cache_clock.now += 1
        async with client.cache_max_age(0):
            async with client.no_cache():
                assert await _title(client) == "bypass"
            with exclusive_lock(tmp_path):
                assert await _title(client) == "unstored"
        assert await _title(client) == "old"
    assert route.call_count == 3
    assert list(map(_outcome, events)) == [
        ("network", None, False, 1, True),
        ("network", None, False, 1, False),
        ("network", 1, True, 1, False),
        ("cache", 1, False, 0, False),
    ]


async def test_each_page_checks_its_own_age(cache_clock, respx_mock):
    path = "/artists/3857/releases"
    cache = MemoryCache(ttl=900)
    events = []
    async with AsyncDiscogs(token="t", cache=cache, on_request=events.append) as client:
        seed_cache(
            client,
            cache,
            path,
            make_paginated_response(
                "releases", [make_artist_release(title="old")], page=2, pages=2
            ),
            params={"page": 2},
        )
        cache_clock.now += 601
        seed_cache(
            client,
            cache,
            path,
            make_paginated_response(
                "releases",
                [make_artist_release(title="one")],
                pages=2,
                next_url=f"{BASE_URL}{path}?page=2",
            ),
            params={"page": 1},
        )
        route = respx_mock.get(path, params={"page": 2}).respond(
            200,
            json=make_paginated_response(
                "releases", [make_artist_release(title="two")], page=2, pages=2
            ),
        )
        pages = client.artists.get(3857).releases.list()
        async with client.cache_max_age(600):
            assert [r.title async for r in pages] == ["one", "two"]
    assert route.call_count == 1
    assert list(map(_outcome, events)) == [
        ("cache", 0, False, 0, False),
        ("network", 601, True, 1, True),
    ]


async def test_concurrent_limits_and_nested_restoration(cache_clock, respx_mock):
    cache = MemoryCache(ttl=900)
    async with AsyncDiscogs(token="t", cache=cache) as client:
        seed_cache(client, cache, PATH, make_release(title="original"))
        cache_clock.now += 601
        barrier = asyncio.Barrier(2)

        async def read(limit):
            async with client.cache_only(), client.cache_max_age(limit):
                await barrier.wait()
                try:
                    return await _title(client)
                except CacheMissError:
                    return None
                finally:
                    await barrier.wait()

        assert await asyncio.gather(read(600), read(601)) == [None, "original"]
        async with client.cache_only(), client.cache_max_age(601):
            with pytest.raises(CacheMissError):
                async with client.cache_max_age(600), client.cache_max_age(900):
                    await _title(client)
            assert await _title(client) == "original"
    assert not respx_mock.calls


@pytest.mark.parametrize(
    ("seconds", "error"),
    [
        (True, TypeError),
        ("60", TypeError),
        (-1, ValueError),
        (float("inf"), ValueError),
        (float("nan"), ValueError),
    ],
)
async def test_invalid_limit(seconds, error):
    async with AsyncDiscogs(token="t") as client:
        with pytest.raises(error, match="seconds"):
            async with client.cache_max_age(seconds):
                pytest.fail("accepted invalid age")
