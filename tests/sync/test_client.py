"""Tests for Discogs client constructor branches and lifecycle."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx2
import pytest
import respx

import discogs_sdk._sync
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
from discogs_sdk._sync._paginator import SyncPage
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


class TestGeneratedSurface:
    @pytest.mark.parametrize(
        "obj", [Discogs, Discogs.__init__, SyncPage], ids=lambda obj: obj.__qualname__
    )
    def test_docstring_describes_sync_usage(self, obj):
        doc = obj.__doc__.lower()
        assert "async" not in doc
        assert "await" not in doc

    def test_package_exports_the_sync_client(self):
        assert discogs_sdk._sync.__all__ == ["Discogs"]


class TestCustomHttpClient:
    def test_injected_client_transmits_sdk_headers(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            custom = httpx2.Client(headers={"X-Trace": "keep-me"})
            client = Discogs(
                token="secret-token", http_client=custom, media_type="html"
            )
            assert client.releases.get(352665).title
            request = route.calls[0].request
            assert request.headers["Authorization"] == "Discogs token=secret-token"
            assert request.headers["Accept"] == "application/vnd.discogs.v2.html+json"
            assert request.headers["User-Agent"].startswith("discogs-sdk/")
            assert request.headers["X-Trace"] == "keep-me"
            client.close()
            assert custom.is_closed is False
            assert custom.headers["X-Trace"] == "keep-me"
            custom.close()

    def test_custom_client_auth_cannot_replace_sdk_credentials(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            custom = httpx2.Client(
                auth=httpx2.BasicAuth("user", "pass"),
                headers={"Authorization": "Custom default"},
            )
            client = Discogs(token="secret-token", http_client=custom)
            assert client.releases.get(352665).title
            assert (
                route.calls[0].request.headers["Authorization"]
                == "Discogs token=secret-token"
            )
            custom.close()

    def test_unauthenticated_client_keeps_custom_auth(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            custom = httpx2.Client(auth=httpx2.BasicAuth("user", "pass"))
            client = Discogs(http_client=custom)
            assert client.releases.get(352665).title
            assert route.calls[0].request.headers["Authorization"].startswith("Basic ")
            custom.close()


class TestCacheIsolation:
    """Cached entries must never cross account or representation boundaries."""

    def test_two_tokens_sharing_a_cache_get_their_own_identity(self):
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
            client_a = Discogs(token="token-a", cache=cache)
            client_b = Discogs(token="token-b", cache=cache)
            assert client_a.user.identity().username == "trent_reznor"
            assert client_b.user.identity().username == "atticus_ross"
            assert route.call_count == 2
            client_a.close()
            client_b.close()

    def test_unauthenticated_client_cannot_read_an_authenticated_entry(self, tmp_path):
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
            authenticated = Discogs(token="token-a", cache=True, cache_dir=tmp_path)
            assert authenticated.user.identity().username == "trent_reznor"
            authenticated.close()

            anonymous = Discogs(cache=True, cache_dir=tmp_path)
            with pytest.raises(AuthenticationError):
                anonymous.user.identity()
            assert route.call_count == 2
            anonymous.close()

    def test_same_credentials_reuse_entry_after_reopening_sqlite(self, tmp_path):
        with mock_router() as router:
            route = router.get("/oauth/identity").respond(200, json=make_identity())
            first = Discogs(token="token-a", cache=True, cache_dir=tmp_path)
            first.user.identity()
            first.close()

            second = Discogs(token="token-a", cache=True, cache_dir=tmp_path)
            assert second.user.identity().username == "trent_reznor"
            assert route.call_count == 1
            second.close()

    def test_media_type_representations_do_not_collide(self):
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
                "discogs": Discogs(token="t", cache=cache),
                "html": Discogs(token="t", cache=cache, media_type="html"),
                "plaintext": Discogs(token="t", cache=cache, media_type="plaintext"),
            }
            titles = [client.releases.get(352665).title for client in clients.values()]

            assert titles == ["Discogs markup", "<b>HTML</b>", "plain text"]
            assert route.call_count == 3
            for client in clients.values():
                client.close()

    def test_unidentifiable_transport_is_never_cached(self):
        """An injected client's own auth is opaque, so its responses must not be shared."""
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            custom = httpx2.Client(auth=httpx2.BasicAuth("user", "pass"))
            client = Discogs(http_client=custom, cache=True)

            _ = client.releases.get(352665).title
            _ = client.releases.get(352665).title

            assert route.call_count == 2
            client.close()
            custom.close()

    def test_oauth_requests_hit_cache_despite_fresh_signing_values(self):
        with mock_router() as router:
            route = router.get("/oauth/identity").respond(200, json=make_identity())
            client = Discogs(
                consumer_key="ck",
                consumer_secret="cs",
                access_token="at",
                access_token_secret="ats",
                cache=True,
            )
            client.user.identity()
            client.user.identity()
            assert route.call_count == 1
            # Signing material is fresh per request, yet the key stayed stable.
            assert (
                client._build_oauth_header_for_request()
                != client._build_oauth_header_for_request()
            )
            client.close()

    def test_oauth_cache_hit_builds_no_header(self):
        with mock_router() as router:
            router.get("/oauth/identity").respond(200, json=make_identity())
            client = Discogs(
                consumer_key="ck",
                consumer_secret="cs",
                access_token="at",
                access_token_secret="ats",
                cache=True,
            )
            client.user.identity()
            with patch.object(
                client,
                "_build_oauth_header_for_request",
                wraps=client._build_oauth_header_for_request,
            ) as build:
                client.user.identity()
            build.assert_not_called()
            client.close()

    def test_cache_keys_never_contain_credentials(self):
        with mock_router() as router:
            router.get("/oauth/identity").respond(200, json=make_identity())
            cache = SpyCache()
            client = Discogs(token="super-secret-token", cache=cache)
            client.user.identity()
            assert len(cache.stored_keys) == 1
            keys = cache.looked_up_keys + cache.stored_keys
            assert all("super-secret-token" not in key for key in keys)
            client.close()


class TestCacheBranch:
    def test_caching_disabled_by_default(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(token="t")
            _ = client.releases.get(352665).title
            _ = client.releases.get(352665).title
            assert route.call_count == 2
            client.close()

    def test_expired_entry_is_refetched(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(token="t", cache=True, cache_ttl=0)
            _ = client.releases.get(352665).title
            _ = client.releases.get(352665).title
            assert route.call_count == 2  # ttl=0 expires immediately
            client.close()

    def test_sqlite_cache_survives_a_new_client(self, tmp_path):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            first = Discogs(token="t", cache=True, cache_dir=tmp_path)
            _ = first.releases.get(352665).title
            first.close()

            second = Discogs(token="t", cache=True, cache_dir=tmp_path)
            assert second.releases.get(352665).title == "The Downward Spiral"
            assert route.call_count == 1
            second.close()

    def test_custom_cache_instance_receives_the_response(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            cache = SpyCache()
            client = Discogs(token="t", cache=cache)
            _ = client.releases.get(352665).title
            _ = client.releases.get(352665).title
            assert route.call_count == 1
            # One store on the miss; the repeat looked up that same key.
            [key] = cache.stored_keys
            assert cache.looked_up_keys == [key, key]
            client.close()

    def test_custom_subclass_of_public_response_cache_serves_repeats(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            cache = DictCache()
            client = Discogs(token="t", cache=cache)
            assert client.releases.get(352665).title == "The Downward Spiral"
            assert client.releases.get(352665).title == "The Downward Spiral"
            assert route.call_count == 1
            assert len(cache.store) == 1
            client.close()

    def test_cached_get_served_without_http(self):
        with mock_router() as router:
            route = router.get("/releases/1").mock(
                return_value=respx.MockResponse(200, json={"id": 1})
            )
            client = Discogs(token="t", cache=True)
            r1 = client._send("GET", f"{BASE_URL}/releases/1")
            assert r1.status_code == 200
            assert route.call_count == 1
            r2 = client._send("GET", f"{BASE_URL}/releases/1")
            assert r2.status_code == 200
            assert route.call_count == 1
            client.close()

    def test_cached_response_strips_content_encoding(self):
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
            client = Discogs(token="t", cache=True)
            r1 = client._send("GET", f"{BASE_URL}/releases/1")
            assert r1.json() == {"id": 1}
            # Cache hit: must not fail with zlib/decompression error
            r2 = client._send("GET", f"{BASE_URL}/releases/1")
            assert r2.json() == {"id": 1}
            assert "content-encoding" not in r2.headers
            client.close()

    def test_only_allow_listed_headers_are_stored(self, tmp_path):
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
            client = Discogs(token="t", cache=True, cache_dir=tmp_path)
            client.releases.get(352665).title  # noqa: B018 — triggers resolve
            client.close()
        db = sqlite3.connect(tmp_path / "cache.db")
        (headers,) = db.execute("SELECT headers FROM cache_entries").fetchone()
        db.close()
        assert json.loads(headers) == {
            "content-type": "application/json",
            "etag": '"abc"',
            "last-modified": "Sat, 10 Oct 2026 00:00:00 GMT",
        }

    def test_post_not_cached(self):
        with mock_router() as router:
            route = router.post("/some/endpoint").mock(
                return_value=respx.MockResponse(200, json={})
            )
            # A successful write clears the cache, so a stored POST response would
            # never be served back; only the cache's own traffic shows the bypass.
            cache = SpyCache()
            client = Discogs(token="t", cache=cache)
            client._send("POST", f"{BASE_URL}/some/endpoint")
            client._send("POST", f"{BASE_URL}/some/endpoint")
            assert route.call_count == 2
            assert cache.looked_up_keys == []
            assert cache.stored_keys == []
            client.close()

    def test_non_2xx_not_cached(self):
        with mock_router() as router:
            route = router.get("/releases/404").mock(
                return_value=respx.MockResponse(404, json={"message": "not found"})
            )
            client = Discogs(token="t", cache=True, max_retries=0)
            for _ in range(2):
                with pytest.raises(NotFoundError):
                    client._send("GET", f"{BASE_URL}/releases/404")
            assert route.call_count == 2
            client.close()

    def test_no_cache_context_manager(self):
        with mock_router() as router:
            route = router.get("/releases/1").mock(
                return_value=respx.MockResponse(200, json={"id": 1})
            )
            client = Discogs(token="t", cache=True)
            client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 1
            with client.no_cache():
                client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 2
            client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 2
            client.close()

    def test_nested_no_cache_scopes_stay_bypassed(self):
        with mock_router() as router:
            route = router.get("/releases/1").mock(
                return_value=respx.MockResponse(200, json={"id": 1})
            )
            client = Discogs(token="t", cache=True)
            client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 1

            with client.no_cache():
                with client.no_cache():
                    client._send("GET", f"{BASE_URL}/releases/1")
                assert route.call_count == 2
                # Still inside the outer scope: must not fall back to the cache.
                client._send("GET", f"{BASE_URL}/releases/1")
                assert route.call_count == 3

            client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 3
            client.close()

    def test_exception_restores_previous_bypass_state(self):
        with mock_router() as router:
            route = router.get("/releases/1").mock(
                return_value=respx.MockResponse(200, json={"id": 1})
            )
            client = Discogs(token="t", cache=True)
            client._send("GET", f"{BASE_URL}/releases/1")

            with client.no_cache():
                with pytest.raises(RuntimeError), client.no_cache():
                    raise RuntimeError("boom")
                client._send("GET", f"{BASE_URL}/releases/1")
                assert route.call_count == 2

            client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 2
            client.close()

    def test_threads_keep_independent_bypass_state(self):
        import threading

        with mock_router() as router:
            route = router.get("/releases/1").mock(
                return_value=respx.MockResponse(200, json={"id": 1})
            )
            client = Discogs(token="t", cache=True)
            client._send("GET", f"{BASE_URL}/releases/1")
            assert route.call_count == 1

            left_entered = threading.Event()
            right_exited = threading.Event()

            def bypassing():
                with client.no_cache():
                    left_entered.set()
                    right_exited.wait(timeout=5)
                    client._send("GET", f"{BASE_URL}/releases/1")

            def caching():
                left_entered.wait(timeout=5)
                with client.no_cache():
                    client._send("GET", f"{BASE_URL}/releases/1")
                right_exited.set()
                client._send("GET", f"{BASE_URL}/releases/1")

            threads = [
                threading.Thread(target=bypassing),
                threading.Thread(target=caching),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)

            # Two bypassed fetches; the sibling's cached read after its own scope
            # exited must not have been forced onto the network.
            assert route.call_count == 3
            client.close()

    @pytest.mark.parametrize("sqlite", [False, True], ids=["memory", "sqlite"])
    def test_clear_cache_forces_a_refetch(self, tmp_path, sqlite):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(
                token="t", cache=True, cache_dir=tmp_path if sqlite else None
            )
            _ = client.releases.get(352665).title
            assert client.clear_cache() is None
            _ = client.releases.get(352665).title
            assert route.call_count == 2
            client.close()

    def test_clear_cache_without_cache(self):
        client = Discogs(token="t", cache=False)
        client.clear_cache()  # should not raise

    def test_clear_cache_on_a_corrupt_database_raises(self, tmp_path):
        garbage = b"this is not a database" * 64
        (tmp_path / "cache.db").write_bytes(garbage)
        client = Discogs(token="t", cache=True, cache_dir=tmp_path)
        with pytest.raises(CacheError) as exc_info:
            client.clear_cache()
        client.close()
        assert exc_info.value.path == tmp_path / "cache.db"
        assert isinstance(exc_info.value.__cause__, sqlite3.DatabaseError)
        assert (tmp_path / "cache.db").read_bytes() == garbage

    def test_clear_cache_on_a_locked_database_raises(
        self, tmp_path, fast_sqlite_busy_timeout
    ):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(token="t", cache=True, cache_dir=tmp_path)
            _ = client.releases.get(352665).title
            with exclusive_lock(tmp_path), pytest.raises(CacheError) as exc_info:
                client.clear_cache()
            assert exc_info.value.path == tmp_path / "cache.db"
            assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
            # Nothing was purged: the entry still serves the next read.
            _ = client.releases.get(352665).title
            assert route.call_count == 1
            client.close()

    def test_clear_cache_wraps_a_backend_failure(self):
        client = Discogs(token="t", cache=_ClearFails())
        with pytest.raises(CacheError, match="cache backend is down") as exc_info:
            client.clear_cache()
        client.close()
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
    def test_updated_folder_is_read_back(self, tmp_path, sqlite):
        with mock_router() as router:
            router.get(_FOLDER).mock(
                side_effect=[_folder("Before update"), _folder("After update")]
            )
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            client = Discogs(
                token="t", cache=True, cache_dir=tmp_path if sqlite else None
            )
            folders = client.users.get("trent_reznor").collection.folders
            assert folders.get(1).name == "Before update"
            assert folders.get(1).name == "Before update"
            assert router.calls.call_count == 1
            folders.update(1, name="After update")
            assert folders.get(1).name == "After update"
            assert router.calls.call_count == 3
            client.close()

    def test_unrelated_reads_are_evicted_too(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            client = Discogs(token="t", cache=True)
            client.releases.get(352665).title  # noqa: B018 — triggers resolve
            client.releases.get(352665).title  # noqa: B018 — triggers resolve
            assert route.call_count == 1
            client.users.get("trent_reznor").collection.folders.update(
                1, name="After update"
            )
            client.releases.get(352665).title  # noqa: B018 — triggers resolve
            assert route.call_count == 2
            client.close()

    @pytest.mark.parametrize("status", [404, 500])
    def test_failed_write_keeps_the_cache(self, status):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            router.post(_FOLDER).respond(status, json={"message": "nope"})
            client = Discogs(token="t", cache=True)
            client.releases.get(352665).title  # noqa: B018 — triggers resolve
            with pytest.raises(DiscogsAPIError):
                client.users.get("trent_reznor").collection.folders.update(
                    1, name="After update"
                )
            client.releases.get(352665).title  # noqa: B018 — triggers resolve
            assert route.call_count == 1
            client.close()

    def test_write_inside_no_cache_still_evicts(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            client = Discogs(token="t", cache=True)
            client.releases.get(352665).title  # noqa: B018 — triggers resolve
            client.releases.get(352665).title  # noqa: B018 — triggers resolve
            assert route.call_count == 1
            with client.no_cache():
                client.users.get("trent_reznor").collection.folders.update(
                    1, name="After update"
                )
            client.releases.get(352665).title  # noqa: B018 — triggers resolve
            assert route.call_count == 2
            client.close()

    def test_write_through_one_client_evicts_a_shared_cache(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            cache = MemoryCache(ttl=600)
            reader = Discogs(token="t", cache=cache)
            writer = Discogs(token="t", cache=cache)
            reader.releases.get(352665).title  # noqa: B018 — triggers resolve
            writer.releases.get(352665).title  # noqa: B018 — triggers resolve
            assert route.call_count == 1
            writer.users.get("trent_reznor").collection.folders.update(
                1, name="After update"
            )
            reader.releases.get(352665).title  # noqa: B018 — triggers resolve
            assert route.call_count == 2
            reader.close()
            writer.close()

    def test_failing_clear_never_fails_the_write(self, caplog):
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router() as router:
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            client = Discogs(token="t", cache=_ClearFails())
            folder = client.users.get("trent_reznor").collection.folders.update(
                1, name="After update"
            )
            assert folder.name == "After update"
            client.close()
        assert "cache backend is down" in caplog.text

    def test_locked_sqlite_clear_never_fails_the_write(
        self, tmp_path, caplog, fast_sqlite_busy_timeout
    ):
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router() as router:
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            client = Discogs(token="t", cache=True, cache_dir=tmp_path)
            with exclusive_lock(tmp_path):
                folder = client.users.get("trent_reznor").collection.folders.update(
                    1, name="After update"
                )
            assert folder.name == "After update"
            client.close()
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

    def test_read_overlapping_clear_cache_is_not_stored(self, shared_cache):
        events: list[RequestEvent] = []
        client = Discogs(token="t", cache=shared_cache, on_request=events.append)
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
                release = client.releases.get(352665)
                assert release.title == "The Downward Spiral"
        client.close()
        self._assert_first_read_not_stored(route, events)

    def test_read_overlapping_a_write_by_another_client_is_not_stored(
        self, shared_cache
    ):
        events: list[RequestEvent] = []
        reader = Discogs(token="t", cache=shared_cache, on_request=events.append)
        writer = Discogs(token="t", cache=shared_cache)
        calls = 0

        def answer(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                writer.users.get("trent_reznor").collection.folders.update(
                    1, name="After update"
                )
            return respx.MockResponse(200, json=make_release())

        with mock_router() as router:
            route = router.get("/releases/352665").mock(side_effect=answer)
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            for _ in range(3):
                release = reader.releases.get(352665)
                assert release.title == "The Downward Spiral"
        reader.close()
        writer.close()
        self._assert_first_read_not_stored(route, events)

    def test_read_overlapping_a_write_by_the_other_client_type_is_not_stored(
        self, shared_cache
    ):
        events: list[RequestEvent] = []
        reader = Discogs(token="t", cache=shared_cache, on_request=events.append)
        calls = 0

        async def write() -> None:
            async with AsyncDiscogs(token="t", cache=shared_cache) as writer:
                await writer.users.get("trent_reznor").collection.folders.update(
                    1, name="After update"
                )

        def answer(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                asyncio.run(write())
            return respx.MockResponse(200, json=make_release())

        with mock_router() as router:
            route = router.get("/releases/352665").mock(side_effect=answer)
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            for _ in range(3):
                release = reader.releases.get(352665)
                assert release.title == "The Downward Spiral"
        reader.close()
        self._assert_first_read_not_stored(route, events)


class TestReadsOverlappingAClearOfTheSameFile:
    """Clients that each build their own SQLite cache on one directory keep each
    other's overlapping reads from storing, as clients sharing one cache do."""

    @pytest.mark.parametrize("clear", ["write", "clear_cache"])
    def test_read_overlapping_the_other_clients_clear_is_not_stored(
        self, tmp_path, clear
    ):
        events: list[RequestEvent] = []
        reader = Discogs(
            token="t", cache=True, cache_dir=tmp_path, on_request=events.append
        )
        writer = Discogs(token="t", cache=True, cache_dir=tmp_path)
        calls = 0

        def answer(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                if clear == "write":
                    writer.users.get("trent_reznor").collection.folders.update(
                        1, name="After update"
                    )
                else:
                    writer.clear_cache()
            return respx.MockResponse(200, json=make_release())

        with mock_router() as router:
            route = router.get("/releases/352665").mock(side_effect=answer)
            if clear == "write":
                router.post(_FOLDER).mock(return_value=_folder("After update"))
            assert reader.releases.get(352665).title == "The Downward Spiral"
            # The overlapping read left no entry, for either client.
            for client in (reader, writer):
                with client.cache_only(), pytest.raises(CacheMissError):
                    client.releases.get(352665).title  # noqa: B018
            for _ in range(2):
                release = reader.releases.get(352665)
                assert release.title == "The Downward Spiral"
        reader.close()
        writer.close()
        assert route.call_count == 2
        assert [(e.source, e.stored) for e in events if e.source != "miss"] == [
            ("network", False),
            ("network", True),
            ("cache", False),
        ]

    def test_clients_on_other_directories_do_not_hold_each_other_back(self, tmp_path):
        events: list[RequestEvent] = []
        reader = Discogs(
            token="t", cache=True, cache_dir=tmp_path / "a", on_request=events.append
        )
        other = Discogs(token="t", cache=True, cache_dir=tmp_path / "b")

        def answer(request):
            other.clear_cache()
            return respx.MockResponse(200, json=make_release())

        with mock_router() as router:
            router.get("/releases/352665").mock(side_effect=answer)
            assert reader.releases.get(352665).title == "The Downward Spiral"
        reader.close()
        other.close()
        assert [(e.source, e.stored) for e in events] == [("network", True)]


class TestNonJsonBodiesAreNotCached:
    """A 2xx GET body that is not JSON would fail to parse on every cache hit."""

    @pytest.mark.parametrize(
        ("body", "content_type"),
        [(_HTML, "text/html"), (b"", "application/json")],
        ids=["html", "empty"],
    )
    def test_bad_body_is_not_stored_and_the_next_read_refetches(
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
            client = Discogs(token="t", cache=backend, on_request=events.append)
            with pytest.raises(json.JSONDecodeError):
                client.releases.get(352665).title  # noqa: B018 — triggers resolve
            assert events[0].stored is False
            assert _entry_count(backend) == 0

            assert client.releases.get(352665).title == "The Downward Spiral"
            assert route.call_count == 2
            client.close()

    def test_valid_json_is_stored_and_served_from_the_cache(self, backend):
        events = []
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(token="t", cache=backend, on_request=events.append)
            client.releases.get(352665).title  # noqa: B018 — triggers resolve
            assert client.releases.get(352665).title == "The Downward Spiral"
            assert route.call_count == 1
            client.close()
        assert [(e.stored, e.attempts) for e in events] == [(True, 1), (False, 0)]

    def test_export_download_is_cached_byte_for_byte(self, backend):
        csv = b"listing_id,artist,title\n1,Nine Inch Nails,The Downward Spiral\n"
        with mock_router() as router:
            route = router.get("/inventory/export/1/download").respond(
                200, content=csv, headers={"Content-Type": "text/csv"}
            )
            client = Discogs(token="t", cache=backend)
            assert client.exports.download(1) == csv
            assert client.exports.download(1) == csv
            assert route.call_count == 1
            client.close()

    def test_new_client_on_the_same_directory_refetches(self, tmp_path):
        with mock_router() as router:
            route = router.get("/releases/352665").mock(
                side_effect=[
                    respx.MockResponse(
                        200, content=_HTML, headers={"Content-Type": "text/html"}
                    ),
                    respx.MockResponse(200, json=make_release()),
                ]
            )
            first = Discogs(token="t", cache=True, cache_dir=tmp_path)
            with pytest.raises(json.JSONDecodeError):
                first.releases.get(352665).title  # noqa: B018 — triggers resolve
            first.close()

            second = Discogs(token="t", cache=True, cache_dir=tmp_path)
            assert second.releases.get(352665).title == "The Downward Spiral"
            assert route.call_count == 2
            second.close()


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

    def test_locked_database_still_returns_the_response(
        self, tmp_path, caplog, fast_sqlite_busy_timeout
    ):
        events = []
        with mock_router() as router:
            router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(
                token="t", cache=True, cache_dir=tmp_path, on_request=events.append
            )
            caplog.set_level(logging.WARNING, logger="discogs_sdk")
            with exclusive_lock(tmp_path):
                assert client.releases.get(352665).title == "The Downward Spiral"
            client.close()
        assert [(e.source, e.stored) for e in events] == [("network", False)]
        [warning] = _store_warnings(caplog)
        assert f"GET {_RELEASE_URL}" in warning
        assert "database is locked" in warning

    def test_garbage_database_file_degrades_to_misses(self, tmp_path, caplog):
        (tmp_path / "cache.db").write_bytes(b"this is not a database" * 64)
        events = []
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(
                token="t", cache=True, cache_dir=tmp_path, on_request=events.append
            )
            for _ in range(2):
                assert client.releases.get(352665).title == "The Downward Spiral"
            client.close()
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

    def test_store_that_raises_still_returns_the_response(self, caplog):
        events = []
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(token="t", cache=_SetFails(), on_request=events.append)
            for _ in range(2):
                assert client.releases.get(352665).title == "The Downward Spiral"
            client.close()
        # Nothing was stored, so the second read went to the network again.
        assert route.call_count == 2
        assert [(e.source, e.stored) for e in events] == [("network", False)] * 2
        warnings = _store_warnings(caplog)
        assert len(warnings) == 2
        assert all(
            f"GET {_RELEASE_URL}" in w and "cache backend is full" in w
            for w in warnings
        )

    def test_store_that_raises_still_returns_a_raw_response(self):
        events = []
        csv = b"listing_id,artist,title\n1,Nine Inch Nails,The Downward Spiral\n"
        with mock_router() as router:
            router.get("/inventory/export/1/download").respond(
                200, content=csv, headers={"Content-Type": "text/csv"}
            )
            client = Discogs(token="t", cache=_SetFails(), on_request=events.append)
            assert client.exports.download(1) == csv
            client.close()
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

    def test_uncreatable_cache_dir_still_builds_a_client(self, tmp_path):
        cache_dir = _blocked_cache_dir(tmp_path)
        client = Discogs(token="t", cache=True, cache_dir=cache_dir)
        client.close()

    def test_first_cached_request_raises_naming_the_path(self, tmp_path):
        cache_dir = _blocked_cache_dir(tmp_path)
        with mock_router(assert_all_called=False) as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(token="t", cache=True, cache_dir=cache_dir)
            with pytest.raises(CacheError) as exc_info:
                _ = client.releases.get(352665).title
            client.close()
        assert exc_info.value.path == cache_dir / "cache.db"
        assert exc_info.value.operation == "create the cache directory"
        assert isinstance(exc_info.value.__cause__, OSError)
        assert route.call_count == 0

    def test_no_cache_request_succeeds_with_an_unusable_cache(self, tmp_path):
        cache_dir = _blocked_cache_dir(tmp_path)
        with mock_router() as router:
            router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(token="t", cache=True, cache_dir=cache_dir)
            with client.no_cache():
                title = client.releases.get(352665).title
            assert title == "The Downward Spiral"
            client.close()

    def test_no_cache_request_never_touches_the_path(self, tmp_path):
        cache_dir = tmp_path / "cache"
        with mock_router() as router:
            router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(token="t", cache=True, cache_dir=cache_dir)
            with client.no_cache():
                _ = client.releases.get(352665).title
            client.close()
        assert not cache_dir.exists()

    @pytest.mark.skipif(os.name != "posix", reason="POSIX symlinks and ownership")
    def test_symlinked_database_raises(self, tmp_path):
        target = tmp_path / "elsewhere.db"
        target.write_bytes(b"not yours")
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        (cache_dir / "cache.db").symlink_to(target)
        with mock_router(assert_all_called=False) as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(token="t", cache=True, cache_dir=cache_dir)
            with pytest.raises(CacheError) as exc_info:
                _ = client.releases.get(352665).title
            client.close()
        assert exc_info.value.path == cache_dir / "cache.db"
        assert isinstance(exc_info.value.__cause__, PermissionError)
        assert route.call_count == 0
        assert target.read_bytes() == b"not yours"

    @pytest.mark.skipif(os.name != "posix", reason="POSIX symlinks and ownership")
    def test_foreign_owned_database_raises(self, tmp_path, monkeypatch):
        _seed_database(tmp_path)
        monkeypatch.setattr(os, "geteuid", lambda: os.stat(tmp_path).st_uid + 1)
        with mock_router(assert_all_called=False) as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(token="t", cache=True, cache_dir=tmp_path)
            with pytest.raises(CacheError) as exc_info:
                _ = client.releases.get(352665).title
            client.close()
        assert exc_info.value.path == tmp_path / "cache.db"
        assert isinstance(exc_info.value.__cause__, PermissionError)
        assert route.call_count == 0

    def test_concurrent_first_requests_open_the_cache_once(self, tmp_path, monkeypatch):
        connects = []
        real_connect = sqlite3.connect

        def slow_connect(*args, **kwargs):
            connects.append(args)
            time.sleep(0.05)  # widen the window in which a second open could start
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", slow_connect)
        with mock_router() as router:
            router.get(path__regex=r"^/releases/\d+$").respond(200, json=make_release())
            client = Discogs(token="t", cache=True, cache_dir=tmp_path)
            barrier = threading.Barrier(8)

            def fetch(release_id: int) -> str:
                barrier.wait()
                return client.releases.get(release_id).title

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(fetch, range(1, 9)))
            client.close()
        assert len(connects) == 1

    def test_write_under_no_cache_with_an_unusable_cache_still_returns(
        self, tmp_path, caplog
    ):
        cache_dir = _blocked_cache_dir(tmp_path)
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with mock_router() as router:
            router.post(_FOLDER).mock(return_value=_folder("After update"))
            client = Discogs(token="t", cache=True, cache_dir=cache_dir)
            with client.no_cache():
                folder = client.users.get("trent_reznor").collection.folders.update(
                    1, name="After update"
                )
            assert folder.name == "After update"
            client.close()
        assert any(
            r.levelno == logging.WARNING
            and "create the cache directory" in r.getMessage()
            for r in caplog.records
        )


class TestOAuthInSend:
    def test_oauth_headers_injected(self):
        with mock_router() as router:
            router.get("/releases/1").mock(
                return_value=respx.MockResponse(200, json={"id": 1})
            )
            client = Discogs(
                consumer_key="ck",
                consumer_secret="cs",
                access_token="at",
                access_token_secret="ats",
            )
            client._send("GET", f"{BASE_URL}/releases/1")
            request = router.calls[0].request
            assert "OAuth" in request.headers["Authorization"]
            client.close()


class TestLifecycle:
    def test_close_when_owns_client(self):
        client = Discogs(token="t")
        assert client._owns_client is True
        client.close()

    def test_close_when_not_owns_client(self):
        custom = httpx2.Client()
        client = Discogs(token="t", http_client=custom)
        client.close()
        assert not custom.is_closed
        custom.close()

    def test_context_manager(self):
        with Discogs(token="t") as client:
            assert isinstance(client, Discogs)


class RecordingCache(MemoryCache):
    def __init__(self) -> None:
        super().__init__(ttl=600)
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _interrupted() -> None:
    raise KeyboardInterrupt


class TestCacheOwnership:
    """The client closes only a cache it built; an injected one stays the caller's."""

    def test_closing_one_client_leaves_a_shared_cache_usable(self, tmp_path):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            cache = SQLiteCache(ttl=600, cache_dir=tmp_path)
            a = Discogs(token="t", cache=cache)
            b = Discogs(token="t", cache=cache)
            _ = a.releases.get(352665).title
            a.close()

            assert b.releases.get(352665).title == "The Downward Spiral"
            assert route.call_count == 1
            assert cache._db is not None
            b.close()
            cache.close()

    def test_owned_sqlite_cache_is_closed(self, tmp_path):
        client = Discogs(token="t", cache=True, cache_dir=tmp_path)
        cache = client._cache
        assert isinstance(cache, SQLiteCache)
        cache.open()
        client.close()
        assert cache._db is None
        with pytest.raises(RuntimeError, match="closed"):
            cache.get("k")

    def test_injected_cache_is_never_closed(self):
        cache = RecordingCache()
        client = Discogs(token="t", cache=cache)
        client.close()
        assert cache.closed is False

    def test_interrupted_http_close_still_closes_owned_cache(
        self, tmp_path, monkeypatch
    ):
        client = Discogs(token="t", cache=True, cache_dir=tmp_path)
        cache = client._cache
        assert isinstance(cache, SQLiteCache)
        cache.open()
        monkeypatch.setattr(client._http_client, "close", _interrupted)
        with pytest.raises(KeyboardInterrupt):
            client.close()
        assert cache._db is None
        with pytest.raises(RuntimeError, match="closed"):
            cache.get("k")
        monkeypatch.undo()
        client._http_client.close()

    def test_interrupted_http_close_leaves_injected_cache_open(self, monkeypatch):
        cache = RecordingCache()
        client = Discogs(token="t", cache=cache)
        monkeypatch.setattr(client._http_client, "close", _interrupted)
        with pytest.raises(KeyboardInterrupt):
            client.close()
        assert cache.closed is False
        monkeypatch.undo()
        client._http_client.close()


class TestCredentialPrecedence:
    """Precedence is proven by what reaches the wire and whose identity comes back."""

    def test_explicit_token_beats_environment_oauth(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_CONSUMER_KEY", "env-key")
        monkeypatch.setenv("DISCOGS_CONSUMER_SECRET", "env-secret")
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN", "env-at")
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN_SECRET", "env-ats")

        with mock_router() as router:
            route = router.get("/oauth/identity").respond(
                200, json=make_identity(username="trent_reznor")
            )
            client = Discogs(token="explicit-token")

            assert client.user.identity().username == "trent_reznor"

            assert (
                route.calls[0].request.headers["Authorization"]
                == "Discogs token=explicit-token"
            )
            client.close()

    def test_explicit_oauth_beats_environment_token(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_TOKEN", "env-token")

        with mock_router() as router:
            route = router.get("/oauth/identity").respond(
                200, json=make_identity(username="atticus_ross")
            )
            client = Discogs(
                consumer_key="ck",
                consumer_secret="cs",
                access_token="at",
                access_token_secret="ats",
            )

            assert client.user.identity().username == "atticus_ross"

            authorization = route.calls[0].request.headers["Authorization"]
            assert authorization.startswith("OAuth ")
            assert 'oauth_token="at"' in authorization
            assert "env-token" not in authorization
            client.close()

    def test_explicit_consumer_does_not_borrow_environment_oauth(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN", "env-at")
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN_SECRET", "env-ats")

        with mock_router() as router:
            route = router.get("/releases/352665").respond(200, json=make_release())
            client = Discogs(consumer_key="ck", consumer_secret="cs")

            _ = client.releases.get(352665).title

            assert (
                route.calls[0].request.headers["Authorization"]
                == "Discogs key=ck, secret=cs"
            )
            client.close()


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
    def test_reports_the_selected_mode_without_a_request(
        self, monkeypatch, env, kwargs, expected: AuthMode
    ):
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        with mock_router() as router:
            with Discogs(**kwargs) as client:
                assert client.auth_mode == expected
            assert not router.calls

    def test_is_read_only(self):
        with Discogs(token="t") as client:
            with pytest.raises(AttributeError):
                client.auth_mode = "none"  # ty: ignore[invalid-assignment]
            assert client.auth_mode == "token"


class TestMaxRetriesValidation:
    @pytest.mark.parametrize("value", [-1, -100])
    def test_negative_max_retries_rejected(self, value):
        with pytest.raises(ValueError, match="max_retries"):
            Discogs(token="t", max_retries=value)

    def test_zero_sends_a_failing_get_once(self):
        with mock_router() as router:
            route = router.get("/releases/352665").respond(503)
            client = Discogs(token="t", max_retries=0)

            with pytest.raises(DiscogsAPIError):
                client._send("GET", f"{BASE_URL}/releases/352665")

            assert route.call_count == 1
            client.close()
