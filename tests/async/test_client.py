"""Tests for AsyncDiscogs client constructor branches and lifecycle."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from unittest.mock import patch

import httpx2
import pytest
import respx

from discogs_sdk import (
    AsyncDiscogs,
    AuthMode,
    CacheEntry,
    CacheError,
    CacheMissError,
    Discogs,
    MemoryCache,
    RequestEvent,
    ResponseCache,
    SQLiteCache,
)
from discogs_sdk._exceptions import AuthenticationError, DiscogsAPIError, NotFoundError
from tests.conftest import (
    BASE_URL,
    SpyCache,
    exclusive_lock,
    make_collection_folder,
    make_identity,
    make_release,
    mock_router,
)


class DictCache(ResponseCache):
    """A custom backend built only from names the public package exports."""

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


class TestCustomHttpClient:
    async def test_injected_client_transmits_sdk_headers(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            custom = httpx2.AsyncClient(headers={"X-Trace": "keep-me"})
            client = AsyncDiscogs(
                token="secret-token", http_client=custom, media_type="html"
            )
            await client.releases.get(352665)
            request = route.calls[0].request
            assert request.headers["Authorization"] == "Discogs token=secret-token"
            assert request.headers["Accept"] == "application/vnd.discogs.v2.html+json"
            assert request.headers["User-Agent"].startswith("discogs-sdk/")
            assert request.headers["X-Trace"] == "keep-me"
            await client.close()
            assert custom.is_closed is False
            assert custom.headers["X-Trace"] == "keep-me"
            await custom.aclose()

    async def test_custom_client_auth_cannot_replace_sdk_credentials(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            custom = httpx2.AsyncClient(
                auth=httpx2.BasicAuth("user", "pass"),
                headers={"Authorization": "Custom default"},
            )
            client = AsyncDiscogs(token="secret-token", http_client=custom)
            await client.releases.get(352665)
            assert (
                route.calls[0].request.headers["Authorization"]
                == "Discogs token=secret-token"
            )
            await custom.aclose()

    async def test_unauthenticated_client_keeps_custom_auth(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            custom = httpx2.AsyncClient(auth=httpx2.BasicAuth("user", "pass"))
            client = AsyncDiscogs(http_client=custom)
            await client.releases.get(352665)
            assert route.calls[0].request.headers["Authorization"].startswith("Basic ")
            await custom.aclose()


class TestCacheIsolation:
    """Cached entries must never cross account or representation boundaries."""

    async def test_two_tokens_sharing_a_cache_get_their_own_identity(self):
        with mock_router() as router:
            route = router.get("/oauth/identity").mock(
                side_effect=[
                    respx.MockResponse(
                        200, json=make_identity(id=1, username="trent_reznor")
                    ),
                    respx.MockResponse(
                        200, json=make_identity(id=2, username="atticus_ross")
                    ),
                ]
            )
            cache = MemoryCache(ttl=600)
            client_a = AsyncDiscogs(token="token-a", cache=cache)
            client_b = AsyncDiscogs(token="token-b", cache=cache)
            assert (await client_a.user.identity()).username == "trent_reznor"
            assert (await client_b.user.identity()).username == "atticus_ross"
            assert route.call_count == 2
            await client_a.close()
            await client_b.close()

    async def test_unauthenticated_client_cannot_read_an_authenticated_entry(
        self, tmp_path
    ):
        with mock_router() as router:
            route = router.get("/oauth/identity").mock(
                side_effect=[
                    respx.MockResponse(200, json=make_identity()),
                    respx.MockResponse(
                        401,
                        json={
                            "message": "You must authenticate to access this resource."
                        },
                    ),
                ]
            )
            authenticated = AsyncDiscogs(
                token="token-a", cache=True, cache_dir=tmp_path
            )
            assert (await authenticated.user.identity()).username == "trent_reznor"
            await authenticated.close()

            anonymous = AsyncDiscogs(cache=True, cache_dir=tmp_path)
            with pytest.raises(AuthenticationError):
                await anonymous.user.identity()
            assert route.call_count == 2
            await anonymous.close()

    async def test_same_credentials_reuse_entry_after_reopening_sqlite(self, tmp_path):
        with mock_router() as router:
            route = router.get("/oauth/identity").respond(200, json=make_identity())
            first = AsyncDiscogs(token="token-a", cache=True, cache_dir=tmp_path)
            await first.user.identity()
            await first.close()

            second = AsyncDiscogs(token="token-a", cache=True, cache_dir=tmp_path)
            assert (await second.user.identity()).username == "trent_reznor"
            assert route.call_count == 1
            await second.close()

    async def test_media_type_representations_do_not_collide(self):
        with mock_router() as router:
            route = router.get("/releases/352665").mock(
                side_effect=[
                    respx.MockResponse(200, json=make_release(title="Discogs markup")),
                    respx.MockResponse(200, json=make_release(title="<b>HTML</b>")),
                    respx.MockResponse(200, json=make_release(title="plain text")),
                ]
            )
            cache = MemoryCache(ttl=600)
            clients = {
                "discogs": AsyncDiscogs(token="t", cache=cache),
                "html": AsyncDiscogs(token="t", cache=cache, media_type="html"),
                "plaintext": AsyncDiscogs(
                    token="t", cache=cache, media_type="plaintext"
                ),
            }
            titles = [
                (await client.releases.get(352665)).title for client in clients.values()
            ]

            assert titles == ["Discogs markup", "<b>HTML</b>", "plain text"]
            assert route.call_count == 3
            for client in clients.values():
                await client.close()

    async def test_unidentifiable_transport_is_never_cached(self):
        """An injected client's own auth is opaque, so its responses must not be shared."""
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            custom = httpx2.AsyncClient(auth=httpx2.BasicAuth("user", "pass"))
            client = AsyncDiscogs(http_client=custom, cache=True)

            await client.releases.get(352665)
            await client.releases.get(352665)

            assert route.call_count == 2
            await client.close()
            await custom.aclose()

    async def test_oauth_requests_hit_cache_despite_fresh_signing_values(self):
        with mock_router() as router:
            route = router.get("/oauth/identity").respond(200, json=make_identity())
            client = AsyncDiscogs(
                consumer_key="ck",
                consumer_secret="cs",
                access_token="at",
                access_token_secret="ats",
                cache=True,
            )
            await client.user.identity()
            await client.user.identity()
            assert route.call_count == 1
            # Signing material is fresh per request, yet the key stayed stable.
            assert (
                client._build_oauth_header_for_request()
                != client._build_oauth_header_for_request()
            )
            await client.close()

    async def test_oauth_cache_hit_builds_no_header(self):
        with mock_router() as router:
            router.get("/oauth/identity").respond(200, json=make_identity())
            client = AsyncDiscogs(
                consumer_key="ck",
                consumer_secret="cs",
                access_token="at",
                access_token_secret="ats",
                cache=True,
            )
            await client.user.identity()
            with patch.object(
                client,
                "_build_oauth_header_for_request",
                wraps=client._build_oauth_header_for_request,
            ) as build:
                await client.user.identity()
            build.assert_not_called()
            await client.close()

    async def test_cache_keys_never_contain_credentials(self):
        with mock_router() as router:
            router.get("/oauth/identity").respond(200, json=make_identity())
            cache = SpyCache()
            client = AsyncDiscogs(token="super-secret-token", cache=cache)
            await client.user.identity()
            assert len(cache.stored_keys) == 1
            keys = cache.looked_up_keys + cache.stored_keys
            assert all("super-secret-token" not in key for key in keys)
            await client.close()


class TestCacheBranch:
    async def test_caching_disabled_by_default(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(token="t")
            await client.releases.get(352665)
            await client.releases.get(352665)
            assert route.call_count == 2
            await client.close()

    async def test_expired_entry_is_refetched(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(token="t", cache=True, cache_ttl=0)
            await client.releases.get(352665)
            await client.releases.get(352665)
            assert route.call_count == 2  # ttl=0 expires immediately
            await client.close()

    async def test_sqlite_cache_survives_a_new_client(self, tmp_path):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            first = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
            await first.releases.get(352665)
            await first.close()

            second = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
            assert (await second.releases.get(352665)).title == "The Downward Spiral"
            assert route.call_count == 1
            await second.close()

    async def test_custom_cache_instance_receives_the_response(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            cache = SpyCache()
            client = AsyncDiscogs(token="t", cache=cache)
            await client.releases.get(352665)
            await client.releases.get(352665)
            assert route.call_count == 1
            # One store on the miss; the repeat looked up that same key.
            [key] = cache.stored_keys
            assert cache.looked_up_keys == [key, key]
            await client.close()

    async def test_custom_subclass_of_public_response_cache_serves_repeats(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            cache = DictCache()
            client = AsyncDiscogs(token="t", cache=cache)
            assert (await client.releases.get(352665)).title == "The Downward Spiral"
            assert (await client.releases.get(352665)).title == "The Downward Spiral"
            assert route.call_count == 1
            assert len(cache.store) == 1
            await client.close()

    async def test_cached_get_served_without_http(self):
        """Second GET for the same URL returns cached response, no network call."""
        with mock_router() as router:
            route = router.get("/releases/1").mock(
                return_value=respx.MockResponse(200, json={"id": 1})
            )
            client = AsyncDiscogs(token="t", cache=True)
            # First call: hits the network
            r1 = await client._send("GET", f"{BASE_URL}/releases/1")
            assert r1.status_code == 200
            assert route.call_count == 1
            # Second call: served from cache
            r2 = await client._send("GET", f"{BASE_URL}/releases/1")
            assert r2.status_code == 200
            assert route.call_count == 1  # no additional HTTP call
            await client.close()

    async def test_cached_response_strips_content_encoding(self):
        """Cache hit with original content-encoding: gzip must not corrupt the body.

        Regression: the cache stored decompressed bodies with the original
        content-encoding header, causing httpx2 to double-decompress on cache hit.
        """
        import gzip

        compressed = gzip.compress(b'{"id": 1}')
        with mock_router() as router:
            router.get("/releases/1").mock(
                return_value=respx.MockResponse(
                    200,
                    content=compressed,
                    headers={
                        "content-encoding": "gzip",
                        "content-type": "application/json",
                    },
                )
            )
            client = AsyncDiscogs(token="t", cache=True)
            r1 = await client._send("GET", f"{BASE_URL}/releases/1")
            assert r1.json() == {"id": 1}
            # Cache hit: must not fail with zlib/decompression error
            r2 = await client._send("GET", f"{BASE_URL}/releases/1")
            assert r2.json() == {"id": 1}
            assert "content-encoding" not in r2.headers
            await client.close()

    async def test_only_allow_listed_headers_are_stored(self, tmp_path):
        with mock_router() as router:
            router.get("/releases/352665").respond(
                200,
                json=make_release(),
                headers={
                    "ETag": '"abc"',
                    "Last-Modified": "Sat, 10 Oct 2026 00:00:00 GMT",
                    "Set-Cookie": "session=secret",
                    "X-Discogs-Ratelimit": "60",
                    "X-Discogs-Ratelimit-Remaining": "59",
                },
            )
            client = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
            await client.releases.get(352665)
            await client.close()
        db = sqlite3.connect(tmp_path / "cache.db")
        (headers,) = db.execute("SELECT headers FROM cache_entries").fetchone()
        db.close()
        assert json.loads(headers) == {
            "content-type": "application/json",
            "etag": '"abc"',
            "last-modified": "Sat, 10 Oct 2026 00:00:00 GMT",
        }

    async def test_post_not_cached(self):
        with mock_router() as router:
            route = router.post("/some/endpoint").mock(
                return_value=respx.MockResponse(200, json={})
            )
            # A successful write clears the cache, so a stored POST response would
            # never be served back; only the cache's own traffic shows the bypass.
            cache = SpyCache()
            client = AsyncDiscogs(token="t", cache=cache)
            await client._send("POST", f"{BASE_URL}/some/endpoint")
            await client._send("POST", f"{BASE_URL}/some/endpoint")
            assert route.call_count == 2
            assert cache.looked_up_keys == []
            assert cache.stored_keys == []
            await client.close()

    async def test_non_2xx_not_cached(self):
        with mock_router() as router:
            route = router.get("/releases/404").mock(
                return_value=respx.MockResponse(404, json={"message": "not found"})
            )
            client = AsyncDiscogs(token="t", cache=True, max_retries=0)
            for _ in range(2):
                with pytest.raises(NotFoundError):
                    await client._send("GET", f"{BASE_URL}/releases/404")
            assert route.call_count == 2
            await client.close()

    async def test_no_cache_context_manager(self):
        with mock_router() as router:
            route = router.get("/releases/1").mock(
                return_value=respx.MockResponse(200, json={"id": 1})
            )
            client = AsyncDiscogs(token="t", cache=True)
            # Populate cache
            await client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 1
            # Inside no_cache: bypasses cache
            async with client.no_cache():
                await client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 2
            # Outside no_cache: cache is re-enabled
            await client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 2  # served from cache
            await client.close()

    async def test_nested_no_cache_scopes_stay_bypassed(self):
        with mock_router() as router:
            route = router.get("/releases/1").mock(
                return_value=respx.MockResponse(200, json={"id": 1})
            )
            client = AsyncDiscogs(token="t", cache=True)
            await client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 1

            async with client.no_cache():
                async with client.no_cache():
                    await client._send("GET", f"{BASE_URL}/releases/1")
                assert route.call_count == 2
                # Still inside the outer scope: must not fall back to the cache.
                await client._send("GET", f"{BASE_URL}/releases/1")
                assert route.call_count == 3

            await client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 3
            await client.close()

    async def test_exception_restores_previous_bypass_state(self):
        with mock_router() as router:
            route = router.get("/releases/1").mock(
                return_value=respx.MockResponse(200, json={"id": 1})
            )
            client = AsyncDiscogs(token="t", cache=True)
            await client._send("GET", f"{BASE_URL}/releases/1")

            async with client.no_cache():
                with pytest.raises(RuntimeError):
                    async with client.no_cache():
                        raise RuntimeError("boom")
                await client._send("GET", f"{BASE_URL}/releases/1")
                assert route.call_count == 2

            await client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 2
            await client.close()

    async def test_concurrent_tasks_keep_independent_bypass_state(self):
        import asyncio

        with mock_router() as router:
            route = router.get("/releases/1").mock(
                return_value=respx.MockResponse(200, json={"id": 1})
            )
            client = AsyncDiscogs(token="t", cache=True)
            await client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 1

            left_entered = asyncio.Event()
            right_exited = asyncio.Event()

            async def bypassing():
                async with client.no_cache():
                    left_entered.set()
                    await right_exited.wait()
                    await client._send("GET", f"{BASE_URL}/releases/1")

            async def caching():
                await left_entered.wait()
                async with client.no_cache():
                    await client._send("GET", f"{BASE_URL}/releases/1")
                right_exited.set()
                await client._send("GET", f"{BASE_URL}/releases/1")

            await asyncio.gather(bypassing(), caching())

            # Two bypassed fetches; the sibling's cached read after its own scope
            # exited must not have been forced onto the network.
            assert route.call_count == 3
            await client.close()

    @pytest.mark.parametrize("sqlite", [False, True], ids=["memory", "sqlite"])
    async def test_clear_cache_forces_a_refetch(self, tmp_path, sqlite):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(
                token="t", cache=True, cache_dir=tmp_path if sqlite else None
            )
            await client.releases.get(352665)
            assert client.clear_cache() is None
            await client.releases.get(352665)
            assert route.call_count == 2
            await client.close()

    def test_clear_cache_without_cache(self):
        client = AsyncDiscogs(token="t", cache=False)
        client.clear_cache()  # should not raise

    async def test_clear_cache_on_a_corrupt_database_raises(self, tmp_path):
        garbage = b"this is not a database" * 64
        (tmp_path / "cache.db").write_bytes(garbage)
        client = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
        with pytest.raises(CacheError) as exc_info:
            client.clear_cache()
        await client.close()
        assert exc_info.value.path == tmp_path / "cache.db"
        assert isinstance(exc_info.value.__cause__, sqlite3.DatabaseError)
        assert (tmp_path / "cache.db").read_bytes() == garbage

    async def test_clear_cache_on_a_locked_database_raises(
        self, tmp_path, fast_sqlite_busy_timeout
    ):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
            await client.releases.get(352665)
            with exclusive_lock(tmp_path), pytest.raises(CacheError) as exc_info:
                client.clear_cache()
            assert exc_info.value.path == tmp_path / "cache.db"
            assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
            # Nothing was purged: the entry still serves the next read.
            await client.releases.get(352665)
            assert route.call_count == 1
            await client.close()

    async def test_clear_cache_wraps_a_backend_failure(self):
        client = AsyncDiscogs(token="t", cache=_ClearFails())
        with pytest.raises(CacheError, match="cache backend is down") as exc_info:
            client.clear_cache()
        await client.close()
        assert exc_info.value.path is None
        assert isinstance(exc_info.value.__cause__, RuntimeError)


def _entry_count(cache: MemoryCache | SQLiteCache) -> int:
    if isinstance(cache, MemoryCache):
        return len(cache._store)
    cache.open()
    assert cache._db is not None
    return cache._db.execute("SELECT count(*) FROM cache_entries").fetchone()[0]


@pytest.fixture(params=["memory", "sqlite"])
def backend(request, tmp_path):
    cache = (
        MemoryCache(ttl=600)
        if request.param == "memory"
        else SQLiteCache(ttl=600, cache_dir=tmp_path)
    )
    yield cache
    cache.close()


# A gateway error page served with a 200, as some proxies do.
_HTML = b"<html>oops</html>"


_FOLDER = "/users/trent_reznor/collection/folders/1"


def _folder(name: str) -> respx.MockResponse:
    return respx.MockResponse(200, json=make_collection_folder(id=1, name=name))


class _ClearFails(MemoryCache):
    def __init__(self) -> None:
        super().__init__(ttl=600)

    def clear(self) -> None:
        raise RuntimeError("cache backend is down")


class TestWritesEvictTheCache:
    """A successful write clears the cache, so no cached read returns pre-write data.

    Each test first proves the read is served from the cache, so an eviction
    cannot pass just because nothing was cached."""

    @pytest.mark.parametrize("sqlite", [False, True], ids=["memory", "sqlite"])
    async def test_updated_folder_is_read_back(self, tmp_path, sqlite):
        with mock_router() as router:
            router.get(_FOLDER).mock(
                side_effect=[_folder("Before update"), _folder("After update")]
            )
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            client = AsyncDiscogs(
                token="t", cache=True, cache_dir=tmp_path if sqlite else None
            )
            folders = client.users.get("trent_reznor").collection.folders
            assert (await folders.get(1)).name == "Before update"
            assert (await folders.get(1)).name == "Before update"
            assert router.calls.call_count == 1
            await folders.update(1, name="After update")
            assert (await folders.get(1)).name == "After update"
            assert router.calls.call_count == 3
            await client.close()

    async def test_unrelated_reads_are_evicted_too(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            client = AsyncDiscogs(token="t", cache=True)
            await client.releases.get(352665)
            await client.releases.get(352665)
            assert route.call_count == 1
            await client.users.get("trent_reznor").collection.folders.update(
                1, name="After update"
            )
            await client.releases.get(352665)
            assert route.call_count == 2
            await client.close()

    @pytest.mark.parametrize("status", [404, 500])
    async def test_failed_write_keeps_the_cache(self, status):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            router.post(_FOLDER).respond(status, json={"message": "nope"})
            client = AsyncDiscogs(token="t", cache=True)
            await client.releases.get(352665)
            with pytest.raises(DiscogsAPIError):
                await client.users.get("trent_reznor").collection.folders.update(
                    1, name="After update"
                )
            await client.releases.get(352665)
            assert route.call_count == 1
            await client.close()

    async def test_write_inside_no_cache_still_evicts(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            client = AsyncDiscogs(token="t", cache=True)
            await client.releases.get(352665)
            await client.releases.get(352665)
            assert route.call_count == 1
            async with client.no_cache():
                await client.users.get("trent_reznor").collection.folders.update(
                    1, name="After update"
                )
            await client.releases.get(352665)
            assert route.call_count == 2
            await client.close()

    async def test_write_through_one_client_evicts_a_shared_cache(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            cache = MemoryCache(ttl=600)
            reader = AsyncDiscogs(token="t", cache=cache)
            writer = AsyncDiscogs(token="t", cache=cache)
            await reader.releases.get(352665)
            await writer.releases.get(352665)
            assert route.call_count == 1
            await writer.users.get("trent_reznor").collection.folders.update(
                1, name="After update"
            )
            await reader.releases.get(352665)
            assert route.call_count == 2
            await reader.close()
            await writer.close()

    async def test_failing_clear_never_fails_the_write(self, caplog):
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router() as router:
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            client = AsyncDiscogs(token="t", cache=_ClearFails())
            folder = await client.users.get("trent_reznor").collection.folders.update(
                1, name="After update"
            )
            assert folder.name == "After update"
            await client.close()
        assert "cache backend is down" in caplog.text

    async def test_locked_sqlite_clear_never_fails_the_write(
        self, tmp_path, caplog, fast_sqlite_busy_timeout
    ):
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router() as router:
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            client = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
            with exclusive_lock(tmp_path):
                folder = await client.users.get(
                    "trent_reznor"
                ).collection.folders.update(1, name="After update")
            assert folder.name == "After update"
            await client.close()
        assert any(
            r.levelno == logging.WARNING and "database is locked" in r.getMessage()
            for r in caplog.records
        )


class _BareCache(ResponseCache):
    """A custom backend that never calls ``ResponseCache.__init__``."""

    def __init__(self) -> None:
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


@pytest.fixture(params=["memory", "sqlite", "custom"])
def shared_cache(request, tmp_path):
    if request.param == "memory":
        cache: ResponseCache = MemoryCache(ttl=600)
    elif request.param == "sqlite":
        cache = SQLiteCache(ttl=600, cache_dir=tmp_path)
    else:
        cache = _BareCache()
    yield cache
    cache.close()


class TestReadsOverlappingAClear:
    """A read sent before a clear and answered after it returns its response but
    stores nothing, so no data fetched before the clear is served after it.

    Each mocked read clears the cache on its first call, between the moment the
    request is sent and the moment its response arrives."""

    @staticmethod
    def _assert_first_read_not_stored(route, events) -> None:
        # The overlapping read stored nothing, so the next read went to the
        # network; overlapping no clear, that one was stored and then served.
        assert route.call_count == 2
        assert [(e.method, e.source, e.stored) for e in events] == [
            ("GET", "network", False),
            ("GET", "network", True),
            ("GET", "cache", False),
        ]

    async def test_read_overlapping_clear_cache_is_not_stored(self, shared_cache):
        events: list[RequestEvent] = []
        client = AsyncDiscogs(token="t", cache=shared_cache, on_request=events.append)
        calls = 0

        def answer(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                client.clear_cache()
            return respx.MockResponse(200, json=make_release())

        with mock_router() as router:
            route = router.get("/releases/352665").mock(side_effect=answer)
            for _ in range(3):
                release = await client.releases.get(352665)
                assert release.title == "The Downward Spiral"
        await client.close()
        self._assert_first_read_not_stored(route, events)

    async def test_read_overlapping_a_write_by_another_client_is_not_stored(
        self, shared_cache
    ):
        events: list[RequestEvent] = []
        reader = AsyncDiscogs(token="t", cache=shared_cache, on_request=events.append)
        writer = AsyncDiscogs(token="t", cache=shared_cache)
        calls = 0

        async def answer(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                await writer.users.get("trent_reznor").collection.folders.update(
                    1, name="After update"
                )
            return respx.MockResponse(200, json=make_release())

        with mock_router() as router:
            route = router.get("/releases/352665").mock(side_effect=answer)
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            for _ in range(3):
                release = await reader.releases.get(352665)
                assert release.title == "The Downward Spiral"
        await reader.close()
        await writer.close()
        self._assert_first_read_not_stored(route, events)

    async def test_read_overlapping_a_write_by_the_other_client_type_is_not_stored(
        self, shared_cache
    ):
        events: list[RequestEvent] = []
        reader = AsyncDiscogs(token="t", cache=shared_cache, on_request=events.append)
        calls = 0

        def answer(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                with Discogs(token="t", cache=shared_cache) as writer:
                    writer.users.get("trent_reznor").collection.folders.update(
                        1, name="After update"
                    )
            return respx.MockResponse(200, json=make_release())

        with mock_router() as router:
            route = router.get("/releases/352665").mock(side_effect=answer)
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            for _ in range(3):
                release = await reader.releases.get(352665)
                assert release.title == "The Downward Spiral"
        await reader.close()
        self._assert_first_read_not_stored(route, events)


class TestReadsOverlappingAClearOfTheSameFile:
    """Clients that each build their own SQLite cache on one directory keep each
    other's overlapping reads from storing, as clients sharing one cache do."""

    @pytest.mark.parametrize("clear", ["write", "clear_cache"])
    async def test_read_overlapping_the_other_clients_clear_is_not_stored(
        self, tmp_path, clear
    ):
        events: list[RequestEvent] = []
        reader = AsyncDiscogs(
            token="t", cache=True, cache_dir=tmp_path, on_request=events.append
        )
        writer = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
        calls = 0

        async def answer(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                if clear == "write":
                    await writer.users.get("trent_reznor").collection.folders.update(
                        1, name="After update"
                    )
                else:
                    writer.clear_cache()
            return respx.MockResponse(200, json=make_release())

        with mock_router() as router:
            route = router.get("/releases/352665").mock(side_effect=answer)
            if clear == "write":
                router.post(_FOLDER).mock(return_value=_folder("After update"))
            await reader.releases.get(352665)
            # The overlapping read left no entry, for either client.
            for client in (reader, writer):
                async with client.cache_only():
                    with pytest.raises(CacheMissError):
                        await client.releases.get(352665)
            for _ in range(2):
                release = await reader.releases.get(352665)
                assert release.title == "The Downward Spiral"
        await reader.close()
        await writer.close()
        assert route.call_count == 2
        assert [(e.source, e.stored) for e in events if e.source != "miss"] == [
            ("network", False),
            ("network", True),
            ("cache", False),
        ]

    async def test_clients_on_other_directories_do_not_hold_each_other_back(
        self, tmp_path
    ):
        events: list[RequestEvent] = []
        reader = AsyncDiscogs(
            token="t", cache=True, cache_dir=tmp_path / "a", on_request=events.append
        )
        other = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path / "b")

        def answer(request):
            other.clear_cache()
            return respx.MockResponse(200, json=make_release())

        with mock_router() as router:
            router.get("/releases/352665").mock(side_effect=answer)
            await reader.releases.get(352665)
        await reader.close()
        await other.close()
        assert [(e.source, e.stored) for e in events] == [("network", True)]


class TestNonJsonBodiesAreNotCached:
    """A 2xx GET body that is not JSON would fail to parse on every cache hit."""

    @pytest.mark.parametrize(
        ("body", "content_type"),
        [(_HTML, "text/html"), (b"", "application/json")],
        ids=["html", "empty"],
    )
    async def test_bad_body_is_not_stored_and_the_next_read_refetches(
        self, backend, body, content_type
    ):
        events = []
        with mock_router() as router:
            route = router.get("/releases/352665").mock(
                side_effect=[
                    respx.MockResponse(
                        200, content=body, headers={"Content-Type": content_type}
                    ),
                    respx.MockResponse(200, json=make_release()),
                ]
            )
            client = AsyncDiscogs(token="t", cache=backend, on_request=events.append)
            with pytest.raises(json.JSONDecodeError):
                await client.releases.get(352665)
            assert events[0].stored is False
            assert _entry_count(backend) == 0

            release = await client.releases.get(352665)
            assert release.title == "The Downward Spiral"
            assert route.call_count == 2
            await client.close()

    async def test_valid_json_is_stored_and_served_from_the_cache(self, backend):
        events = []
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(token="t", cache=backend, on_request=events.append)
            await client.releases.get(352665)
            release = await client.releases.get(352665)
            assert release.title == "The Downward Spiral"
            assert route.call_count == 1
            await client.close()
        assert [(e.stored, e.attempts) for e in events] == [(True, 1), (False, 0)]

    async def test_export_download_is_cached_byte_for_byte(self, backend):
        csv = b"listing_id,artist,title\n1,Nine Inch Nails,The Downward Spiral\n"
        with mock_router() as router:
            route = router.get("/inventory/export/1/download").respond(
                200, content=csv, headers={"Content-Type": "text/csv"}
            )
            client = AsyncDiscogs(token="t", cache=backend)
            assert await client.exports.download(1) == csv
            assert await client.exports.download(1) == csv
            assert route.call_count == 1
            await client.close()

    async def test_new_client_on_the_same_directory_refetches(self, tmp_path):
        with mock_router() as router:
            route = router.get("/releases/352665").mock(
                side_effect=[
                    respx.MockResponse(
                        200, content=_HTML, headers={"Content-Type": "text/html"}
                    ),
                    respx.MockResponse(200, json=make_release()),
                ]
            )
            first = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
            with pytest.raises(json.JSONDecodeError):
                await first.releases.get(352665)
            await first.close()

            second = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
            release = await second.releases.get(352665)
            assert release.title == "The Downward Spiral"
            assert route.call_count == 2
            await second.close()


_RELEASE_URL = f"{BASE_URL}/releases/352665"


def _store_warnings(caplog) -> list[str]:
    """The warnings the client logged for responses it could not store."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and r.getMessage().startswith("Could not store")
    ]


class TestFailingSQLiteCache:
    """A broken cache database never turns a successful request into an error."""

    async def test_locked_database_still_returns_the_response(
        self, tmp_path, caplog, fast_sqlite_busy_timeout
    ):
        events = []
        with mock_router() as router:
            router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(
                token="t", cache=True, cache_dir=tmp_path, on_request=events.append
            )
            caplog.set_level(logging.WARNING, logger="discogs_sdk")
            with exclusive_lock(tmp_path):
                release = await client.releases.get(352665)
                assert release.title == "The Downward Spiral"
            await client.close()
        assert [(e.source, e.stored) for e in events] == [("network", False)]
        [warning] = _store_warnings(caplog)
        assert f"GET {_RELEASE_URL}" in warning
        assert "database is locked" in warning

    async def test_garbage_database_file_degrades_to_misses(self, tmp_path, caplog):
        (tmp_path / "cache.db").write_bytes(b"this is not a database" * 64)
        events = []
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(
                token="t", cache=True, cache_dir=tmp_path, on_request=events.append
            )
            for _ in range(2):
                release = await client.releases.get(352665)
                assert release.title == "The Downward Spiral"
            await client.close()
        assert route.call_count == 2
        assert [(e.source, e.stored) for e in events] == [("network", False)] * 2
        warnings = _store_warnings(caplog)
        assert len(warnings) == 2
        assert all("file is not a database" in w for w in warnings)


class _SetFails(MemoryCache):
    def __init__(self) -> None:
        super().__init__(ttl=600)

    def set(
        self, key: str, status_code: int, headers: dict[str, str], body: bytes
    ) -> None:
        raise RuntimeError("cache backend is full")


class TestFailingCustomCacheStore:
    """A custom cache reports a failed store by raising; the request still succeeds."""

    async def test_store_that_raises_still_returns_the_response(self, caplog):
        events = []
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(
                token="t", cache=_SetFails(), on_request=events.append
            )
            for _ in range(2):
                release = await client.releases.get(352665)
                assert release.title == "The Downward Spiral"
            await client.close()
        # Nothing was stored, so the second read went to the network again.
        assert route.call_count == 2
        assert [(e.source, e.stored) for e in events] == [("network", False)] * 2
        warnings = _store_warnings(caplog)
        assert len(warnings) == 2
        assert all(
            f"GET {_RELEASE_URL}" in w and "cache backend is full" in w
            for w in warnings
        )

    async def test_store_that_raises_still_returns_a_raw_response(self):
        events = []
        csv = b"listing_id,artist,title\n1,Nine Inch Nails,The Downward Spiral\n"
        with mock_router() as router:
            router.get("/inventory/export/1/download").respond(
                200, content=csv, headers={"Content-Type": "text/csv"}
            )
            client = AsyncDiscogs(
                token="t", cache=_SetFails(), on_request=events.append
            )
            assert await client.exports.download(1) == csv
            await client.close()
        assert [e.stored for e in events] == [False]


def _blocked_cache_dir(tmp_path):
    """A cache directory that cannot be created: its parent is a regular file."""
    blocker = tmp_path / "file"
    blocker.write_bytes(b"")
    return blocker / "cache"


def _seed_database(cache_dir) -> None:
    cache = SQLiteCache(ttl=600, cache_dir=cache_dir)
    cache.open()
    cache.close()


class TestLazyCacheOpen:
    """The SQLite cache is opened by the first request that needs it, not before."""

    async def test_uncreatable_cache_dir_still_builds_a_client(self, tmp_path):
        cache_dir = _blocked_cache_dir(tmp_path)
        client = AsyncDiscogs(token="t", cache=True, cache_dir=cache_dir)
        await client.close()

    async def test_first_cached_request_raises_naming_the_path(self, tmp_path):
        cache_dir = _blocked_cache_dir(tmp_path)
        with mock_router(assert_all_called=False) as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(token="t", cache=True, cache_dir=cache_dir)
            with pytest.raises(CacheError) as exc_info:
                await client.releases.get(352665)
            await client.close()
        assert exc_info.value.path == cache_dir / "cache.db"
        assert exc_info.value.operation == "create the cache directory"
        assert isinstance(exc_info.value.__cause__, OSError)
        assert route.call_count == 0

    async def test_no_cache_request_succeeds_with_an_unusable_cache(self, tmp_path):
        cache_dir = _blocked_cache_dir(tmp_path)
        with mock_router() as router:
            router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(token="t", cache=True, cache_dir=cache_dir)
            async with client.no_cache():
                release = await client.releases.get(352665)
            assert release.title == "The Downward Spiral"
            await client.close()

    async def test_no_cache_request_never_touches_the_path(self, tmp_path):
        cache_dir = tmp_path / "cache"
        with mock_router() as router:
            router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(token="t", cache=True, cache_dir=cache_dir)
            async with client.no_cache():
                await client.releases.get(352665)
            await client.close()
        assert not cache_dir.exists()

    @pytest.mark.skipif(os.name != "posix", reason="POSIX symlinks and ownership")
    async def test_symlinked_database_raises(self, tmp_path):
        target = tmp_path / "elsewhere.db"
        target.write_bytes(b"not yours")
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        (cache_dir / "cache.db").symlink_to(target)
        with mock_router(assert_all_called=False) as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(token="t", cache=True, cache_dir=cache_dir)
            with pytest.raises(CacheError) as exc_info:
                await client.releases.get(352665)
            await client.close()
        assert exc_info.value.path == cache_dir / "cache.db"
        assert isinstance(exc_info.value.__cause__, PermissionError)
        assert route.call_count == 0
        assert target.read_bytes() == b"not yours"

    @pytest.mark.skipif(os.name != "posix", reason="POSIX symlinks and ownership")
    async def test_foreign_owned_database_raises(self, tmp_path, monkeypatch):
        _seed_database(tmp_path)
        monkeypatch.setattr(os, "geteuid", lambda: os.stat(tmp_path).st_uid + 1)
        with mock_router(assert_all_called=False) as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
            with pytest.raises(CacheError) as exc_info:
                await client.releases.get(352665)
            await client.close()
        assert exc_info.value.path == tmp_path / "cache.db"
        assert isinstance(exc_info.value.__cause__, PermissionError)
        assert route.call_count == 0

    async def test_concurrent_first_requests_open_the_cache_once(
        self, tmp_path, monkeypatch
    ):
        connects = []
        real_connect = sqlite3.connect

        def slow_connect(*args, **kwargs):
            connects.append(args)
            time.sleep(0.05)  # widen the window in which a second open could start
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", slow_connect)
        with mock_router() as router:
            router.get(path__regex=r"^/releases/\d+$").respond(200, json=make_release())
            client = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
            await asyncio.gather(*(client.releases.get(i) for i in range(1, 9)))
            await client.close()
        assert len(connects) == 1

    async def test_write_under_no_cache_with_an_unusable_cache_still_returns(
        self, tmp_path, caplog
    ):
        cache_dir = _blocked_cache_dir(tmp_path)
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router() as router:
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            client = AsyncDiscogs(token="t", cache=True, cache_dir=cache_dir)
            async with client.no_cache():
                folder = await client.users.get(
                    "trent_reznor"
                ).collection.folders.update(1, name="After update")
            assert folder.name == "After update"
            await client.close()
        assert any(
            r.levelno == logging.WARNING
            and "create the cache directory" in r.getMessage()
            for r in caplog.records
        )


class TestOAuthInSend:
    async def test_oauth_headers_injected(self):
        with mock_router() as router:
            router.get("/releases/1").mock(
                return_value=respx.MockResponse(200, json={"id": 1})
            )
            client = AsyncDiscogs(
                consumer_key="ck",
                consumer_secret="cs",
                access_token="at",
                access_token_secret="ats",
            )
            await client._send("GET", f"{BASE_URL}/releases/1")
            request = router.calls[0].request
            assert "OAuth" in request.headers["Authorization"]
            await client.close()


class TestLifecycle:
    async def test_close_when_owns_client(self):
        client = AsyncDiscogs(token="t")
        assert client._owns_client is True
        await client.close()

    async def test_close_when_not_owns_client(self):
        custom = httpx2.AsyncClient()
        client = AsyncDiscogs(token="t", http_client=custom)
        # close should not close the custom client
        await client.close()
        # custom client should still be usable (not closed)
        assert not custom.is_closed
        await custom.aclose()

    async def test_context_manager(self):
        async with AsyncDiscogs(token="t") as client:
            assert isinstance(client, AsyncDiscogs)


class RecordingCache(MemoryCache):
    def __init__(self) -> None:
        super().__init__(ttl=600)
        self.closed = False

    def close(self) -> None:
        self.closed = True


async def _cancelled() -> None:
    raise asyncio.CancelledError


class TestCacheOwnership:
    """The client closes only a cache it built; an injected one stays the caller's."""

    async def test_closing_one_client_leaves_a_shared_cache_usable(self, tmp_path):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            cache = SQLiteCache(ttl=600, cache_dir=tmp_path)
            a = AsyncDiscogs(token="t", cache=cache)
            b = AsyncDiscogs(token="t", cache=cache)
            await a.releases.get(352665)
            await a.close()

            assert (await b.releases.get(352665)).title == "The Downward Spiral"
            assert route.call_count == 1
            assert cache._db is not None
            await b.close()
            cache.close()

    async def test_owned_sqlite_cache_is_closed(self, tmp_path):
        client = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
        cache = client._cache
        assert isinstance(cache, SQLiteCache)
        cache.open()
        await client.close()
        assert cache._db is None
        with pytest.raises(RuntimeError, match="closed"):
            cache.get("k")

    async def test_injected_cache_is_never_closed(self):
        cache = RecordingCache()
        client = AsyncDiscogs(token="t", cache=cache)
        await client.close()
        assert cache.closed is False

    async def test_cancelled_http_close_still_closes_owned_cache(
        self, tmp_path, monkeypatch
    ):
        client = AsyncDiscogs(token="t", cache=True, cache_dir=tmp_path)
        cache = client._cache
        assert isinstance(cache, SQLiteCache)
        cache.open()
        monkeypatch.setattr(client._http_client, "aclose", _cancelled)
        with pytest.raises(asyncio.CancelledError):
            await client.close()
        assert cache._db is None
        with pytest.raises(RuntimeError, match="closed"):
            cache.get("k")
        monkeypatch.undo()
        await client._http_client.aclose()

    async def test_cancelled_http_close_leaves_injected_cache_open(self, monkeypatch):
        cache = RecordingCache()
        client = AsyncDiscogs(token="t", cache=cache)
        monkeypatch.setattr(client._http_client, "aclose", _cancelled)
        with pytest.raises(asyncio.CancelledError):
            await client.close()
        assert cache.closed is False
        monkeypatch.undo()
        await client._http_client.aclose()


class TestCredentialPrecedence:
    """Precedence is proven by what reaches the wire and whose identity comes back."""

    async def test_explicit_token_beats_environment_oauth(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_CONSUMER_KEY", "env-key")
        monkeypatch.setenv("DISCOGS_CONSUMER_SECRET", "env-secret")
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN", "env-at")
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN_SECRET", "env-ats")

        with mock_router() as router:
            route = router.get("/oauth/identity").respond(
                200, json=make_identity(username="trent_reznor")
            )
            client = AsyncDiscogs(token="explicit-token")

            assert (await client.user.identity()).username == "trent_reznor"

            assert (
                route.calls[0].request.headers["Authorization"]
                == "Discogs token=explicit-token"
            )
            await client.close()

    async def test_explicit_oauth_beats_environment_token(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_TOKEN", "env-token")

        with mock_router() as router:
            route = router.get("/oauth/identity").respond(
                200, json=make_identity(username="atticus_ross")
            )
            client = AsyncDiscogs(
                consumer_key="ck",
                consumer_secret="cs",
                access_token="at",
                access_token_secret="ats",
            )

            assert (await client.user.identity()).username == "atticus_ross"

            authorization = route.calls[0].request.headers["Authorization"]
            assert authorization.startswith("OAuth ")
            assert 'oauth_token="at"' in authorization
            assert "env-token" not in authorization
            await client.close()

    async def test_explicit_consumer_does_not_borrow_environment_oauth(
        self, monkeypatch
    ):
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN", "env-at")
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN_SECRET", "env-ats")

        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = AsyncDiscogs(consumer_key="ck", consumer_secret="cs")

            await client.releases.get(352665)

            assert (
                route.calls[0].request.headers["Authorization"]
                == "Discogs key=ck, secret=cs"
            )
            await client.close()


_TOKEN_ENV = {"DISCOGS_TOKEN": "env-token"}
_CONSUMER_ENV = {
    "DISCOGS_CONSUMER_KEY": "env-key",
    "DISCOGS_CONSUMER_SECRET": "env-secret",
}
_OAUTH_ENV = {
    **_CONSUMER_ENV,
    "DISCOGS_ACCESS_TOKEN": "env-at",
    "DISCOGS_ACCESS_TOKEN_SECRET": "env-ats",
}
_EXPLICIT_CONSUMER = {"consumer_key": "ck", "consumer_secret": "cs"}
_EXPLICIT_OAUTH = {
    **_EXPLICIT_CONSUMER,
    "access_token": "at",
    "access_token_secret": "ats",
}


class TestAuthMode:
    @pytest.mark.parametrize(
        ("env", "kwargs", "expected"),
        [
            ({}, {"token": "t"}, "token"),
            (_TOKEN_ENV, {}, "token"),
            (_CONSUMER_ENV, {}, "consumer"),
            (_OAUTH_ENV, {}, "oauth"),
            ({}, {}, "none"),
            ({**_TOKEN_ENV, **_OAUTH_ENV}, {}, "token"),
            (_OAUTH_ENV, {"token": "t"}, "token"),
            (_TOKEN_ENV, _EXPLICIT_OAUTH, "oauth"),
            ({**_TOKEN_ENV, **_OAUTH_ENV}, _EXPLICIT_CONSUMER, "consumer"),
        ],
        ids=[
            "explicit-token",
            "env-token",
            "env-consumer",
            "env-oauth",
            "nothing",
            "env-token-beats-env-oauth",
            "explicit-token-beats-env-oauth",
            "explicit-oauth-beats-env-token",
            "explicit-consumer-beats-env-token-and-oauth",
        ],
    )
    async def test_reports_the_selected_mode_without_a_request(
        self, monkeypatch, env, kwargs, expected: AuthMode
    ):
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        with mock_router() as router:
            async with AsyncDiscogs(**kwargs) as client:
                assert client.auth_mode == expected
            assert not router.calls

    async def test_is_read_only(self):
        async with AsyncDiscogs(token="t") as client:
            with pytest.raises(AttributeError):
                client.auth_mode = "none"  # ty: ignore[invalid-assignment]
            assert client.auth_mode == "token"


class TestMaxRetriesValidation:
    @pytest.mark.parametrize("value", [-1, -100])
    def test_negative_max_retries_rejected(self, value):
        with pytest.raises(ValueError, match="max_retries"):
            AsyncDiscogs(token="t", max_retries=value)

    async def test_zero_sends_a_failing_get_once(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(503)
            client = AsyncDiscogs(token="t", max_retries=0)

            with pytest.raises(DiscogsAPIError):
                await client._send("GET", f"{BASE_URL}/releases/352665")

            assert route.call_count == 1
            await client.close()
