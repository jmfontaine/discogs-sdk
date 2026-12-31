"""Shared payload factory helpers for building Discogs API response bodies."""

from __future__ import annotations

import functools
import json
import re
import sqlite3
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import respx
from respx.mocks import Mocker
from respx.router import MockRouter

from discogs_sdk import CacheEntry, MemoryCache, ResponseCache
from tests.doubles.caches import CacheClock

BASE_URL = "https://api.discogs.com"
REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = REPO_ROOT / "examples"

# KLUDGE: mocked responses across this suite are built with `respx.MockResponse`
# rather than the `httpx2.Response` the SDK actually returns, and every respx
# router has to pass `using="httpcore2"`, which `mock_router` below does for the
# `respx_mock` fixture and every inline router alike. respx is written against
# httpx: its `return_value`/`side_effect` guards assert
# `isinstance(..., httpx.Response)` and reject an `httpx2.Response` outright
# (https://github.com/lundberg/respx/issues/324), and its built-in mockers patch
# httpx/httpcore, so the default `using` would silently intercept nothing. The
# `httpcore2` mocker comes from the `pytest-httpx2` plugin, so a script outside
# pytest must `import pytest_httpx2` first; `require_httpcore2_mocker` below
# stops the run if pytest did not load it. Note the asymmetry:
# `side_effect` exceptions must stay `httpx2.*`, because a legacy
# `httpx.ConnectError` surfaces unchanged and escapes the SDK's retry handlers.
# Once #324 lands, drop `respx.MockResponse` for `httpx2.Response`; `using=` and
# the plugin stay, since they are respx's supported httpx2 path.

_DISCOGS_ENV_VARS = (
    "DISCOGS_ACCESS_TOKEN",
    "DISCOGS_ACCESS_TOKEN_SECRET",
    "DISCOGS_CONSUMER_KEY",
    "DISCOGS_CONSUMER_SECRET",
    "DISCOGS_TOKEN",
)


def require_httpcore2_mocker() -> None:
    """Raise ``RuntimeError`` unless respx's ``httpcore2`` mocker is registered.

    respx resolves ``using=`` against ``Mocker.registry`` and silently patches
    nothing for an unknown name, so a mocked test would reach the real Discogs API.
    """
    if "httpcore2" not in Mocker.registry:
        raise RuntimeError(
            'respx\'s "httpcore2" mocker is not registered, so '
            'respx.mock(using="httpcore2") would intercept nothing and send '
            "requests to the real Discogs API. The pytest-httpx2 plugin registers "
            "it: install the test dependencies (`uv sync`) and do not disable the "
            "plugin with `-p no:pytest_httpx2`."
        )


@pytest.fixture(scope="session", autouse=True)
def _require_httpcore2_mocker():
    """Abort the run before the first test body if respx cannot patch httpx2."""
    try:
        require_httpcore2_mocker()
    except RuntimeError as exc:
        pytest.exit(str(exc), returncode=pytest.ExitCode.USAGE_ERROR)


def mock_router(
    *, base_url: str | None = BASE_URL, assert_all_called: bool = True
) -> MockRouter:
    """Return a respx router that patches httpx2, to enter with ``with``.

    Routes resolve against ``base_url``; pass ``None`` to match absolute URLs.
    """
    return respx.mock(
        base_url=base_url, assert_all_called=assert_all_called, using="httpcore2"
    )


@pytest.fixture
def respx_mock() -> Iterator[MockRouter]:
    """Patch httpx2 for one test, with routes relative to the Discogs API.

    Overrides the fixture respx's own pytest plugin provides, which patches only
    httpx/httpcore and has no ``base_url``, so it would intercept nothing here.
    """
    with mock_router() as router:
        yield router


@pytest.fixture(autouse=True)
def _clean_discogs_env(monkeypatch):
    """Prevent real credentials in the environment from leaking into unit tests."""
    for var in _DISCOGS_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(params=["token", "oauth"])
def identity_pair(request):
    """Two users of the same app, distinguished only by their token."""
    if request.param == "token":
        return {"token": "token-a"}, {"token": "token-b"}
    app = {"consumer_key": "ck", "consumer_secret": "cs", "access_token_secret": "ats"}
    return {**app, "access_token": "token-a"}, {**app, "access_token": "token-b"}


@pytest.fixture
def cache_clock(monkeypatch):
    clock = CacheClock()
    monkeypatch.setattr("discogs_sdk._cache.time", clock)
    return clock


@pytest.fixture
def fast_sqlite_busy_timeout(monkeypatch):
    """Make every SQLite connection give up on a held lock after 50ms, not 5s."""
    monkeypatch.setattr(
        sqlite3, "connect", functools.partial(sqlite3.connect, timeout=0.05)
    )


@contextmanager
def exclusive_lock(cache_dir: Path) -> Generator[None]:
    """Hold the write lock on ``cache_dir/cache.db`` from a second connection."""
    holder = sqlite3.connect(cache_dir / "cache.db", isolation_level=None)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        yield
        holder.execute("ROLLBACK")
    finally:
        holder.close()


def recording_init(original: Callable[..., None], store: list) -> Callable[..., None]:
    """Wrap the ``__init__`` *original* to add every instance built to *store*."""

    def init(self, *args, **kwargs) -> None:
        store.append(self)
        original(self, *args, **kwargs)

    return init


class SpyCache(MemoryCache):
    """A ``MemoryCache`` that records the key of every lookup and every store."""

    def __init__(self) -> None:
        super().__init__(ttl=600)
        self.looked_up_keys: list[str] = []
        self.stored_keys: list[str] = []

    def get(self, key: str) -> CacheEntry | None:
        self.looked_up_keys.append(key)
        return super().get(key)

    def set(
        self, key: str, status_code: int, headers: dict[str, str], body: bytes
    ) -> None:
        self.stored_keys.append(key)
        super().set(key, status_code, headers, body)


def cache_key(client: Any, path: str, *, params: dict[str, Any] | None = None) -> str:
    """The key *client* stores ``GET path`` under; either client, no I/O."""
    request = client._http_client.build_request(
        "GET", client._build_url(path), params=params
    )
    return client._build_cache_key(
        "GET", str(request.url), client._build_headers()["Accept"]
    )


def seed_cache(
    client: Any,
    cache: ResponseCache,
    path: str,
    body: Any,
    *,
    params: dict[str, Any] | None = None,
) -> str:
    """Store *body* as JSON under *client*'s key for ``GET path``; return the key."""
    key = cache_key(client, path, params=params)
    cache.set(key, 200, {"content-type": "application/json"}, json.dumps(body).encode())
    return key


def oauth_header_params(request) -> dict[str, str]:
    """The ``OAuth`` parameters of ``request``'s ``Authorization``, still encoded."""
    scheme, _, params = request.headers["Authorization"].partition(" ")
    assert scheme == "OAuth"
    return dict(re.findall(r'(\w+)="([^"]*)"', params))


def make_artist(id: int = 40, name: str = "Nine Inch Nails") -> dict[str, Any]:
    return {"id": id, "name": name}


def make_artist_release(
    id: int = 1,
    title: str = "Pretty Hate Machine",
    type: str = "master",
) -> dict[str, Any]:
    return {"id": id, "title": title, "type": type}


def make_collection_field(
    id: int = 1, name: str = "Media Condition", type: str = "dropdown"
) -> dict[str, Any]:
    return {"id": id, "name": name, "type": type}


def make_collection_folder(
    id: int = 0, name: str = "All", count: int = 10
) -> dict[str, Any]:
    return {"id": id, "name": name, "count": count}


def make_collection_item(
    id: int = 400027,
    instance_id: int = 1,
    folder_id: int = 0,
) -> dict[str, Any]:
    return {"id": id, "instance_id": instance_id, "folder_id": folder_id}


def make_collection_instance_created(
    instance_id: int = 3,
    username: str = "trent_reznor",
    folder_id: int = 1,
    release_id: int = 352665,
) -> dict[str, Any]:
    """HTTP 201 body from adding a release to a folder (identity only)."""
    return {
        "instance_id": instance_id,
        "resource_url": (
            f"{BASE_URL}/users/{username}/collection/folders/{folder_id}/releases/{release_id}/instances/{instance_id}"
        ),
    }


def make_collection_value() -> dict[str, Any]:
    return {"median": "$10.00", "minimum": "$1.00", "maximum": "$100.00"}


def make_community_rating(release_id: int = 400027) -> dict[str, Any]:
    return {"release_id": release_id, "rating": {"average": 4.5, "count": 100}}


def make_export(id: int = 1, status: str = "pending") -> dict[str, Any]:
    return {"id": id, "status": status}


def make_fee(value: float = 0.99, currency: str = "USD") -> dict[str, Any]:
    return {"value": value, "currency": currency}


def make_identity(id: int = 1, username: str = "trent_reznor") -> dict[str, Any]:
    return {"id": id, "username": username, "consumer_name": "NINApp"}


def make_paginated_response(
    items_key: str,
    items: list[dict[str, Any]],
    *,
    page: int = 1,
    pages: int = 1,
    per_page: int = 50,
    total_items: int | None = None,
    next_url: str | None = None,
) -> dict[str, Any]:
    urls: dict[str, str] = {}
    if next_url:
        urls["next"] = next_url
    return {
        "pagination": {
            "page": page,
            "pages": pages,
            "per_page": per_page,
            "items": total_items if total_items is not None else len(items),
            "urls": urls,
        },
        items_key: items,
    }


def make_label(id: int = 26011, name: str = "Nothing Records") -> dict[str, Any]:
    return {"id": id, "name": name}


def make_label_release(id: int = 1, title: str = "Head Like a Hole") -> dict[str, Any]:
    return {"id": id, "title": title}


def make_list(id: int = 1, name: str = "Industrial Essentials") -> dict[str, Any]:
    """GET /lists/{id} detail body, which identifies the list as "list_id"."""
    return {
        "list_id": id,
        "name": name,
        "items": [
            {
                "id": 352665,
                "display_title": "Nine Inch Nails - The Downward Spiral",
                "type": "release",
                "resource_url": f"{BASE_URL}/releases/352665",
            }
        ],
        "resource_url": f"{BASE_URL}/lists/{id}",
        "public": True,
    }


def make_list_summary(
    id: int = 1, name: str = "Industrial Essentials"
) -> dict[str, Any]:
    """An entry in GET /users/{username}/lists, which identifies the list as "id"."""
    return {"id": id, "name": name}


def make_listing(
    id: int = 123,
    status: str = "For Sale",
) -> dict[str, Any]:
    return {"id": id, "status": status, "price": {"value": 9.99, "currency": "USD"}}


def make_inventory_listing(id: int = 3254229818) -> dict[str, Any]:
    """A listing as GET /users/{username}/inventory returns it for a seller with no
    shipping price: both shipping fields are empty objects (observed 2026-10-14).
    """
    return {
        "id": id,
        "status": "For Sale",
        "posted": "2024-09-18T07:13:38-07:00",
        "price": {"value": 28.69, "currency": "USD"},
        "original_price": {
            "curr_abbr": "USD",
            "curr_id": 1,
            "formatted": "$28.69",
            "value": 28.69,
            "converted": {
                "curr_abbr": "EUR",
                "curr_id": 3,
                "formatted": "\u20ac25.53",
                "value": 25.53,
            },
        },
        "shipping_price": {},
        "original_shipping_price": {},
    }


def make_listing_created(listing_id: int = 41578241) -> dict[str, Any]:
    """HTTP 201 body from POST /marketplace/listings (identifier only)."""
    return {
        "listing_id": listing_id,
        "resource_url": f"{BASE_URL}/marketplace/listings/{listing_id}",
    }


def make_master(id: int = 5765, title: str = "The Downward Spiral") -> dict[str, Any]:
    return {"id": id, "title": title}


def make_master_version(
    id: int = 1, title: str = "The Downward Spiral (Definitive Edition)"
) -> dict[str, Any]:
    return {"id": id, "title": title}


def make_order(id: str = "1-1", status: str = "New Order") -> dict[str, Any]:
    return {"id": id, "status": status}


def make_order_message(message: str = "Hello") -> dict[str, Any]:
    return {"message": message, "timestamp": "2024-01-01T00:00:00-00:00"}


def make_release(
    id: int = 400027,
    title: str = "The Downward Spiral",
    year: int | None = 1994,
) -> dict[str, Any]:
    d: dict[str, Any] = {"id": id, "title": title}
    if year is not None:
        d["year"] = year
    return d


def make_release_stats() -> dict[str, Any]:
    return {"num_have": 1000, "num_want": 500}


def make_tracklist_with_kinds(tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``tracks`` under a heading, then an index track with two sub-tracks.

    The reference's examples list plain tracks only. Real tracklists also carry
    headings and index tracks, and every entry, nested ones included, names its
    kind in the API's ``type_`` key.
    """
    return [
        {"duration": "", "position": "", "title": "Side A", "type_": "heading"},
        *tracks,
        {
            "duration": "",
            "position": "A2",
            "sub_tracks": [
                {
                    "duration": "3:15",
                    "position": "A2a",
                    "title": "Piggy",
                    "type_": "track",
                },
                {
                    "duration": "4:05",
                    "position": "A2b",
                    "title": "Heresy",
                    "type_": "track",
                },
            ],
            "title": "Piggy / Heresy",
            "type_": "index",
        },
    ]


def make_search_result(
    id: int = 400027,
    title: str = "Nine Inch Nails - The Downward Spiral",
    type: str = "release",
) -> dict[str, Any]:
    return {"id": id, "title": title, "type": type}


def make_upload(id: int = 1, status: str = "pending") -> dict[str, Any]:
    """A queued upload: the API omits results until processing finishes."""
    return {"id": id, "status": status, "filename": "inventory.csv"}


def make_upload_completed(
    id: int = 1,
    results: str = "CSV file contains 1 records.<p>Processed 1 records.",
) -> dict[str, Any]:
    """A finished upload: results is a summary string that may contain markup."""
    return {
        "id": id,
        "status": "success",
        "filename": "inventory.csv",
        "results": results,
        "finished_ts": "2024-01-01T00:00:00-08:00",
    }


def make_user(id: int = 1, username: str = "trent_reznor") -> dict[str, Any]:
    return {"id": id, "username": username}


def make_user_release_rating(
    release_id: int = 400027,
    username: str = "trent_reznor",
    rating: int = 5,
) -> dict[str, Any]:
    return {"release_id": release_id, "username": username, "rating": rating}


def make_want(
    id: int = 400027,
    notes: str | None = None,
    rating: int | None = None,
) -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": id,
        "basic_information": {"id": id, "title": "The Downward Spiral"},
    }
    if notes is not None:
        d["notes"] = notes
    if rating is not None:
        d["rating"] = rating
    return d
