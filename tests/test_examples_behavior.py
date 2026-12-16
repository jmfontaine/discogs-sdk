"""Behavioural regressions for the examples.

The four examples that can write to the API run here end to end under a strict
respx router: every request they make must be routed, every route must be used,
and the test pins the exact sequence of method, path and body. Each runs once
as a user who sets only a token, where it must send nothing but reads, and once
with ``DISCOGS_EXAMPLE_WRITES=1``. Editing a write in an example (its
arguments, its order, its cleanup, its opt-in) therefore fails a test here
instead of in a user's terminal. The other classes cover SDK behaviour an
example relies on.
"""

from __future__ import annotations

import email
import email.policy
import json
import runpy
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
import respx
from respx.router import MockRouter

from discogs_sdk import AsyncDiscogs, Discogs, DiscogsAPIError, NotFoundError
from tests.conftest import (
    EXAMPLES_DIR,
    make_artist,
    make_artist_release,
    make_collection_field,
    make_collection_folder,
    make_collection_instance_created,
    make_collection_value,
    make_community_rating,
    make_export,
    make_fee,
    make_label,
    make_label_release,
    make_list,
    make_list_summary,
    make_listing,
    make_listing_created,
    make_master,
    make_master_version,
    make_order,
    make_order_message,
    make_paginated_response,
    make_release,
    make_release_stats,
    make_search_result,
    make_upload,
    make_user,
    make_user_release_rating,
    make_want,
    mock_router,
    recording_init,
)


class TestAsyncProxyVersusModel:
    """examples/async_usage.py: sub-resources live on the proxy, not the model."""

    async def test_proxy_survives_resolution_and_still_lists_releases(self, respx_mock):
        respx_mock.get("/artists/3857").respond(200, json=make_artist(id=3857))
        respx_mock.get("/artists/3857/releases").respond(
            200,
            json=make_paginated_response(
                "releases", [make_artist_release(title="The Downward Spiral")]
            ),
        )

        async with AsyncDiscogs(token="t") as client:
            artist_proxy = client.artists.get(3857)
            artist = await artist_proxy
            assert artist.name == "Nine Inch Nails"

            titles = [
                release.title
                async for release in artist_proxy.releases.list(sort="year")
            ]

        assert titles == ["The Downward Spiral"]

    async def test_resolved_model_has_no_sub_resources(self, respx_mock):
        respx_mock.get("/artists/3857").respond(200, json=make_artist(id=3857))

        async with AsyncDiscogs(token="t") as client:
            artist = await client.artists.get(3857)
            with pytest.raises(AttributeError):
                getattr(artist, "releases")  # noqa: B009


class TestCustomTransportLifecycle:
    """examples/advanced.py: the injected client outlives every SDK request."""

    def test_injected_client_stays_open_and_carries_sdk_headers(self, respx_mock):
        route = respx_mock.get("/releases/352665").respond(200, json=make_release())

        with httpx2.Client(headers={"X-App-Trace": "example"}) as custom_http:
            custom_client = Discogs(token="secret-token", http_client=custom_http)
            assert custom_client.releases.get(352665).title == "The Downward Spiral"
            custom_client.close()
            assert custom_http.is_closed is False

        request = route.calls[0].request
        assert request.headers["Authorization"] == "Discogs token=secret-token"
        assert request.headers["X-App-Trace"] == "example"
        assert custom_http.is_closed is True


Sent = tuple[str, str, Any]


def _body(request: httpx2.Request) -> Any:
    """The request body: JSON decoded, a multipart upload as its parts, else None.

    An upload part becomes ``name: (filename, content type)``, which leaves out
    the random boundary and the file's bytes.
    """
    if not request.content:
        return None
    content_type = request.headers["Content-Type"]
    if not content_type.startswith("multipart/form-data"):
        return json.loads(request.content)
    message = email.message_from_bytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + request.content,
        policy=email.policy.HTTP,
    )
    return {
        part.get_param("name", header="content-disposition"): (
            part.get_filename(),
            part.get_content_type(),
        )
        for part in message.iter_parts()
    }


def _sent(router: MockRouter) -> list[Sent]:
    """Every request *router* received, in order, as (method, path, body)."""
    return [
        (call.request.method, call.request.url.path, _body(call.request))
        for call in router.calls
    ]


@pytest.fixture
def run_example(monkeypatch) -> Callable[..., None]:
    """Run ``examples/<name>`` as a script with a fake token.

    The writes stay off unless ``writes=True`` sets ``DISCOGS_EXAMPLE_WRITES=1``.
    Every ``Discogs`` the script builds must be closed by the time it returns
    or exits with ``SystemExit``.
    """
    monkeypatch.setenv("DISCOGS_TOKEN", "example-token")
    built: list[Discogs] = []
    monkeypatch.setattr(Discogs, "__init__", recording_init(Discogs.__init__, built))

    def run(name: str, *, writes: bool = False) -> None:
        if writes:
            monkeypatch.setenv(WRITES_ENV, "1")
        else:
            monkeypatch.delenv(WRITES_ENV, raising=False)
        try:
            runpy.run_path(str(EXAMPLES_DIR / name))
        except SystemExit:
            _assert_closed(name)
            raise
        _assert_closed(name)

    def _assert_closed(name: str) -> None:
        assert built, f"{name} built no Discogs client"
        left_open = [
            index
            for index, client in enumerate(built)
            if not client._http_client.is_closed
        ]
        assert left_open == [], f"{name} left clients open (0-based build order)"

    return run


WRITES_ENV = "DISCOGS_EXAMPLE_WRITES"

COLLECTION_USER = "/users/your_username"
FOLDERS = f"{COLLECTION_USER}/collection/folders"
NEW_FOLDER = f"{FOLDERS}/2"
FIELDS = f"{COLLECTION_USER}/collection/fields"
FOLDER_RELEASE = f"{FOLDERS}/1/releases/352665"
INSTANCE = f"{FOLDER_RELEASE}/instances/20"
WANT = f"{COLLECTION_USER}/wants/352665"


def _collection_item() -> dict[str, Any]:
    return {
        "id": 352665,
        "instance_id": 20,
        "folder_id": 1,
        "rating": 5,
        "basic_information": {
            "id": 352665,
            "title": "The Downward Spiral",
            "artists": [make_artist(id=3857)],
        },
    }


def _route_collection_folders(router: MockRouter) -> None:
    """Route the folder reads examples/collection.py starts with."""
    router.get(FOLDERS).respond(
        200,
        json={
            "folders": [
                make_collection_folder(id=0, name="All"),
                make_collection_folder(id=1, name="Uncategorized"),
            ]
        },
    )
    router.get(f"{FOLDERS}/1").respond(
        200, json=make_collection_folder(id=1, name="Uncategorized")
    )


def _route_collection_folder_contents(router: MockRouter) -> None:
    """Route the folder 0 listing and the custom fields read."""
    router.get(f"{FOLDERS}/0/releases").respond(
        200, json=make_paginated_response("releases", [_collection_item()])
    )
    router.get(FIELDS).respond(
        200, json={"fields": [make_collection_field(id=1, name="Notes")]}
    )


def _route_collection_tail(
    router: MockRouter, wants: list[dict[str, Any]] | dict[str, Any]
) -> None:
    """Route the reads after the instance section.

    The wantlist yields *wants*, or answers with *wants* as its whole body.
    """
    listing = (
        wants if isinstance(wants, dict) else make_paginated_response("wants", wants)
    )
    router.get(f"{COLLECTION_USER}/collection/value").respond(
        200, json=make_collection_value()
    )
    router.get(f"{COLLECTION_USER}/collection/releases/352665").respond(
        200, json=make_paginated_response("releases", [_collection_item()])
    )
    router.get(f"{COLLECTION_USER}/wants").respond(200, json=listing)


def _route_collection_until_instance_edit(router: MockRouter) -> None:
    """Route examples/collection.py, writes on, up to the release it adds."""
    _route_collection_folders(router)
    router.post(FOLDERS).respond(
        201, json=make_collection_folder(id=2, name="Industrial", count=0)
    )
    router.post(NEW_FOLDER).respond(
        200, json=make_collection_folder(id=2, name="Industrial / EBM", count=0)
    )
    router.delete(NEW_FOLDER).respond(204)
    _route_collection_folder_contents(router)
    router.post(FOLDER_RELEASE).respond(
        201,
        json=make_collection_instance_created(instance_id=20, username="your_username"),
    )


COLLECTION_FOLDER_READS: list[Sent] = [
    ("GET", FOLDERS, None),
    ("GET", f"{FOLDERS}/1", None),
]

COLLECTION_FOLDER_WRITES: list[Sent] = [
    ("POST", FOLDERS, {"name": "Industrial"}),
    ("POST", NEW_FOLDER, {"name": "Industrial / EBM"}),
    ("DELETE", NEW_FOLDER, None),
]

COLLECTION_CONTENT_READS: list[Sent] = [
    ("GET", f"{FOLDERS}/0/releases", None),
    ("GET", FIELDS, None),
]

COLLECTION_TAIL_READS: list[Sent] = [
    ("GET", f"{COLLECTION_USER}/collection/value", None),
    ("GET", f"{COLLECTION_USER}/collection/releases/352665", None),
    ("GET", f"{COLLECTION_USER}/wants", None),
]

COLLECTION_UNTIL_INSTANCE_EDIT: list[Sent] = [
    *COLLECTION_FOLDER_READS,
    *COLLECTION_FOLDER_WRITES,
    *COLLECTION_CONTENT_READS,
    ("POST", FOLDER_RELEASE, None),
]


def _route_collection_until_wantlist(
    router: MockRouter, wants: list[dict[str, Any]] | dict[str, Any]
) -> None:
    """Route examples/collection.py, writes on, up to its wantlist listing."""
    _route_collection_until_instance_edit(router)
    router.post(INSTANCE).respond(204)
    router.post(f"{INSTANCE}/fields/1").respond(204)
    router.delete(INSTANCE).respond(204)
    _route_collection_tail(router, wants)


COLLECTION_UNTIL_WANTLIST: list[Sent] = [
    *COLLECTION_UNTIL_INSTANCE_EDIT,
    ("POST", INSTANCE, {"rating": 5}),
    ("POST", f"{INSTANCE}/fields/1", {"value": "Signed copy"}),
    ("DELETE", INSTANCE, None),
    *COLLECTION_TAIL_READS,
]

WANT_NOTES = {"notes": "Looking for original US pressing", "rating": 4}


def _one_want_page(
    ids: list[int], *, page: int, pages: int, total: int
) -> dict[str, Any]:
    """A wantlist page of ``ids``, sized one want per page, linking onward while ``page < pages``."""
    next_url = None
    if page < pages:
        next_url = f"https://api.discogs.com{COLLECTION_USER}/wants?page={page + 1}"
    return make_paginated_response(
        "wants",
        [make_want(id=want_id) for want_id in ids],
        page=page,
        pages=pages,
        per_page=1,
        total_items=total,
        next_url=next_url,
    )


class TestCollectionExample:
    """examples/collection.py: reads only by default; opted in, it removes what it adds."""

    def test_default_run_only_reads(self, respx_mock, run_example):
        _route_collection_folders(respx_mock)
        _route_collection_folder_contents(respx_mock)
        _route_collection_tail(respx_mock, [])

        run_example("collection.py")

        assert _sent(respx_mock) == [
            *COLLECTION_FOLDER_READS,
            *COLLECTION_CONTENT_READS,
            *COLLECTION_TAIL_READS,
        ]

    def test_requests(self, respx_mock, run_example):
        # The account wants another release, so the example adds its own want.
        _route_collection_until_wantlist(respx_mock, [make_want(id=400027)])
        respx_mock.put(WANT).respond(201, json=make_want(id=352665))
        respx_mock.post(WANT).respond(
            200,
            json=make_want(
                id=352665, notes="Looking for original US pressing", rating=4
            ),
        )
        respx_mock.delete(WANT).respond(204)

        run_example("collection.py", writes=True)

        assert _sent(respx_mock) == [
            *COLLECTION_UNTIL_WANTLIST,
            ("PUT", WANT, None),
            ("POST", WANT, WANT_NOTES),
            ("DELETE", WANT, None),
        ]

    @pytest.mark.parametrize(
        "existing",
        [
            make_want(id=352665, notes="Mine", rating=5),
            # basic_information is optional: the check must not depend on it.
            {"id": 352665},
        ],
        ids=["full", "id_only"],
    )
    def test_an_existing_want_is_left_untouched(
        self, respx_mock, run_example, existing
    ):
        _route_collection_until_wantlist(respx_mock, [make_want(id=400027), existing])

        run_example("collection.py", writes=True)

        # No PUT, POST or DELETE reaches the want the account already had.
        assert _sent(respx_mock) == COLLECTION_UNTIL_WANTLIST

    @pytest.mark.parametrize(
        "listing",
        [
            # Counted but not listed yet, as while Discogs catches up after a write.
            make_paginated_response("wants", [make_want(id=400027)], total_items=2),
            {
                "pagination": {"page": 1, "pages": 1, "per_page": 50},
                "wants": [make_want(id=400027)],
            },
            # Two pages announced, but no link to the second.
            make_paginated_response("wants", [make_want(id=400027)], pages=2),
        ],
        ids=["count_ahead", "no_count", "page_unseen"],
    )
    def test_an_incomplete_wantlist_scan_writes_nothing(
        self, respx_mock, run_example, listing
    ):
        _route_collection_until_wantlist(respx_mock, listing)

        run_example("collection.py", writes=True)

        # The want it did not list may be the one the example would replace.
        assert _sent(respx_mock) == COLLECTION_UNTIL_WANTLIST

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            # A want removed mid-scan: page 2 counts what was listed, but page 1
            # counted one more, which may have been the one this example wants.
            (
                _one_want_page([400027], page=1, pages=3, total=3),
                _one_want_page([400028], page=2, pages=2, total=2),
            ),
            # An empty page and then a page counting just what it lists.
            (
                _one_want_page([], page=1, pages=2, total=2),
                _one_want_page([400028], page=2, pages=2, total=1),
            ),
            # Asked for page 2, Discogs answers with page 1 and another count.
            (
                _one_want_page([400028], page=1, pages=2, total=2),
                _one_want_page([400028], page=1, pages=1, total=1),
            ),
            # Both at once: iteration would never show page 1's count.
            (
                _one_want_page([], page=1, pages=2, total=2),
                _one_want_page([400028], page=1, pages=1, total=1),
            ),
            # A page of one want listing two after an empty page 1.
            (
                _one_want_page([], page=1, pages=2, total=2),
                _one_want_page([400027, 400028], page=2, pages=2, total=2),
            ),
        ],
        ids=[
            "count_changed",
            "empty_page",
            "page_repeated",
            "empty_then_repeated",
            "over_capacity",
        ],
    )
    def test_a_scan_whose_pages_disagree_writes_nothing(
        self, respx_mock, run_example, first, second
    ):
        _route_collection_until_wantlist(respx_mock, [])
        respx_mock.get(f"{COLLECTION_USER}/wants").mock(
            side_effect=[
                respx.MockResponse(200, json=first),
                respx.MockResponse(200, json=second),
            ]
        )

        run_example("collection.py", writes=True)

        assert _sent(respx_mock) == [
            *COLLECTION_UNTIL_WANTLIST,
            ("GET", f"{COLLECTION_USER}/wants", None),
        ]

    def test_a_complete_scan_over_two_pages_adds_the_want(
        self, respx_mock, run_example
    ):
        _route_collection_until_wantlist(respx_mock, [])
        listing = respx_mock.get(f"{COLLECTION_USER}/wants").mock(
            side_effect=[
                respx.MockResponse(
                    200, json=_one_want_page([400027], page=1, pages=2, total=2)
                ),
                respx.MockResponse(
                    200, json=_one_want_page([400028], page=2, pages=2, total=2)
                ),
            ]
        )
        respx_mock.put(WANT).respond(201, json=make_want(id=352665))
        respx_mock.post(WANT).respond(200, json=make_want(id=352665))
        respx_mock.delete(WANT).respond(204)

        run_example("collection.py", writes=True)

        assert _sent(respx_mock) == [
            *COLLECTION_UNTIL_WANTLIST,
            ("GET", f"{COLLECTION_USER}/wants", None),
            ("PUT", WANT, None),
            ("POST", WANT, WANT_NOTES),
            ("DELETE", WANT, None),
        ]
        # Each page is requested by number, never by following a link.
        assert [
            (call.request.url.params["page"], call.request.url.params["per_page"])
            for call in listing.calls
        ] == [("1", "100"), ("2", "100")]

    def test_a_failed_want_update_still_removes_the_created_want(
        self, respx_mock, run_example
    ):
        _route_collection_until_wantlist(respx_mock, [])
        respx_mock.put(WANT).respond(201, json=make_want(id=352665))
        respx_mock.post(WANT).respond(422, json={"message": "Invalid rating"})
        respx_mock.delete(WANT).respond(204)

        with pytest.raises(DiscogsAPIError):
            run_example("collection.py", writes=True)

        assert _sent(respx_mock) == [
            *COLLECTION_UNTIL_WANTLIST,
            ("PUT", WANT, None),
            ("POST", WANT, WANT_NOTES),
            ("DELETE", WANT, None),
        ]

    def test_a_failed_edit_still_removes_the_created_instance(
        self, respx_mock, run_example
    ):
        _route_collection_until_instance_edit(respx_mock)
        respx_mock.post(INSTANCE).respond(422, json={"message": "Invalid rating"})
        respx_mock.delete(INSTANCE).respond(204)

        with pytest.raises(DiscogsAPIError):
            run_example("collection.py", writes=True)

        assert _sent(respx_mock) == [
            *COLLECTION_UNTIL_INSTANCE_EDIT,
            ("POST", INSTANCE, {"rating": 5}),
            ("DELETE", INSTANCE, None),
        ]

    def test_a_failed_rename_still_removes_the_created_folder(
        self, respx_mock, run_example
    ):
        _route_collection_folders(respx_mock)
        respx_mock.post(FOLDERS).respond(
            201, json=make_collection_folder(id=2, name="Industrial", count=0)
        )
        respx_mock.post(NEW_FOLDER).respond(422, json={"message": "Invalid name"})
        respx_mock.delete(NEW_FOLDER).respond(204)

        with pytest.raises(DiscogsAPIError):
            run_example("collection.py", writes=True)

        assert _sent(respx_mock) == [
            *COLLECTION_FOLDER_READS,
            *COLLECTION_FOLDER_WRITES,
        ]


LISTING = "/marketplace/listings/41578241"
DRAFT_CREATE: Sent = (
    "POST",
    "/marketplace/listings",
    {
        "release_id": 352665,
        "condition": "Very Good Plus (VG+)",
        "price": 25.0,
        "status": "Draft",
    },
)
DRAFT_EDIT: Sent = (
    "POST",
    LISTING,
    {
        "release_id": 352665,
        "condition": "Near Mint (NM or M-)",
        "price": 22.5,
        "status": "Draft",
    },
)


def _route_listing_until_edit(router: MockRouter) -> None:
    """Route examples/marketplace.py's listing read and its draft's creation."""
    router.get("/marketplace/listings/123456789").respond(
        200, json=make_listing(id=123456789)
    )
    router.post("/marketplace/listings").respond(
        201, json=make_listing_created(listing_id=41578241)
    )


def _route_marketplace_reads(router: MockRouter) -> None:
    """Route the reads of examples/marketplace.py after the listing section."""
    router.get("/marketplace/orders/12345-1").respond(
        200, json=make_order(id="12345-1", status="Payment Received")
    )
    router.get("/marketplace/orders").respond(
        200,
        json=make_paginated_response(
            "orders", [make_order(id="12345-1", status="Payment Received")]
        ),
    )
    router.get("/marketplace/orders/12345-1/messages").respond(
        200, json=make_paginated_response("messages", [make_order_message()])
    )
    router.get("/marketplace/fee/25.0").respond(200, json=make_fee())
    router.get("/marketplace/fee/25.0/EUR").respond(200, json=make_fee(currency="EUR"))
    router.get("/users/seller_username/inventory").respond(
        200, json=make_paginated_response("listings", [make_listing()])
    )


FEE_AND_INVENTORY_READS: list[Sent] = [
    ("GET", "/marketplace/fee/25.0", None),
    ("GET", "/marketplace/fee/25.0/EUR", None),
    ("GET", "/users/seller_username/inventory", None),
    ("GET", "/users/seller_username/inventory", None),
]


class TestMarketplaceExample:
    """examples/marketplace.py: reads only by default; opted in, a draft and orders."""

    def test_default_run_only_reads(self, respx_mock, run_example):
        respx_mock.get("/marketplace/listings/123456789").respond(
            200, json=make_listing(id=123456789)
        )
        _route_marketplace_reads(respx_mock)

        run_example("marketplace.py")

        assert _sent(respx_mock) == [
            ("GET", "/marketplace/listings/123456789", None),
            ("GET", "/marketplace/orders/12345-1", None),
            ("GET", "/marketplace/orders", None),
            ("GET", "/marketplace/orders/12345-1/messages", None),
            *FEE_AND_INVENTORY_READS,
        ]

    def test_requests(self, respx_mock, run_example):
        _route_listing_until_edit(respx_mock)
        respx_mock.post(LISTING).respond(204)
        respx_mock.delete(LISTING).respond(204)
        _route_marketplace_reads(respx_mock)
        respx_mock.post("/marketplace/orders/12345-1").respond(
            200, json=make_order(id="12345-1", status="Shipped")
        )
        respx_mock.post("/marketplace/orders/12345-2").respond(
            200, json=make_order(id="12345-2", status="Invoice Sent")
        )
        respx_mock.post("/marketplace/orders/12345-1/messages").respond(
            201, json=make_order_message(message="Your order has shipped!")
        )

        run_example("marketplace.py", writes=True)

        assert _sent(respx_mock) == [
            ("GET", "/marketplace/listings/123456789", None),
            DRAFT_CREATE,
            DRAFT_EDIT,
            ("DELETE", LISTING, None),
            ("GET", "/marketplace/orders/12345-1", None),
            ("GET", "/marketplace/orders", None),
            ("POST", "/marketplace/orders/12345-1", {"status": "Shipped"}),
            ("POST", "/marketplace/orders/12345-2", {"shipping": 5.0}),
            ("GET", "/marketplace/orders/12345-1/messages", None),
            (
                "POST",
                "/marketplace/orders/12345-1/messages",
                {
                    "message": "Your order has shipped! Tracking: 1Z999AA10123456784",
                    "status": "Shipped",
                },
            ),
            *FEE_AND_INVENTORY_READS,
        ]

    def test_a_failed_edit_still_deletes_the_draft(self, respx_mock, run_example):
        _route_listing_until_edit(respx_mock)
        respx_mock.post(LISTING).respond(422, json={"message": "Invalid price"})
        respx_mock.delete(LISTING).respond(204)

        with pytest.raises(DiscogsAPIError):
            run_example("marketplace.py", writes=True)

        assert _sent(respx_mock) == [
            ("GET", "/marketplace/listings/123456789", None),
            DRAFT_CREATE,
            DRAFT_EDIT,
            ("DELETE", LISTING, None),
        ]


USER_RATING = "/releases/352665/rating/your_username"


def _route_database(
    router: MockRouter,
    *,
    my_rating: int,
    stats: dict[str, Any] | None = None,
    prices: respx.MockResponse | None = None,
) -> None:
    """Route every read of examples/database.py; the user's rating is *my_rating*."""
    router.get("/releases/352665").respond(
        200,
        json={
            **make_release(id=352665),
            "artists": [make_artist(id=3857)],
        },
    )
    router.get("/releases/352665/rating").respond(
        200, json=make_community_rating(release_id=352665)
    )
    router.get(USER_RATING).respond(
        200,
        json=make_user_release_rating(
            release_id=352665, username="your_username", rating=my_rating
        ),
    )
    router.get("/releases/352665/stats").respond(
        200, json=make_release_stats() if stats is None else stats
    )
    if prices is None:
        prices = respx.MockResponse(
            200, json={"Mint (M)": {"currency": "USD", "value": 30.0}}
        )
    router.get("/marketplace/price_suggestions/352665").mock(return_value=prices)
    router.get("/marketplace/stats/352665").respond(
        200,
        json={
            "lowest_price": {"currency": "USD", "value": 20.0},
            "num_for_sale": 12,
            "blocked_from_sale": False,
        },
    )
    router.get("/artists/3857").respond(200, json=make_artist(id=3857))
    router.get("/artists/3857/releases").respond(
        200, json=make_paginated_response("releases", [make_artist_release()])
    )
    router.get("/masters/3719").respond(200, json=make_master(id=3719))
    router.get("/masters/3719/versions").respond(
        200, json=make_paginated_response("versions", [make_master_version()])
    )
    router.get("/labels/647").respond(200, json=make_label(id=647))
    router.get("/labels/647/releases").respond(
        200, json=make_paginated_response("releases", [make_label_release()])
    )
    router.get("/database/search").respond(
        200, json=make_paginated_response("results", [make_search_result()])
    )


DATABASE_RATING_READS: list[Sent] = [
    ("GET", "/releases/352665", None),
    ("GET", "/releases/352665/rating", None),
    ("GET", USER_RATING, None),
]

DATABASE_OTHER_READS: list[Sent] = [
    ("GET", "/releases/352665/stats", None),
    ("GET", "/marketplace/price_suggestions/352665", None),
    ("GET", "/marketplace/stats/352665", None),
    ("GET", "/artists/3857", None),
    ("GET", "/artists/3857/releases", None),
    ("GET", "/masters/3719", None),
    ("GET", "/masters/3719/versions", None),
    ("GET", "/labels/647", None),
    ("GET", "/labels/647/releases", None),
    ("GET", "/database/search", None),
    ("GET", "/database/search", None),
]


class TestDatabaseExample:
    """examples/database.py: reads only by default; opted in, a rating set and removed."""

    def test_default_run_only_reads(self, respx_mock, run_example):
        # Not rated yet: only the missing opt-in keeps the rating writes away.
        _route_database(respx_mock, my_rating=0)

        run_example("database.py")

        assert _sent(respx_mock) == [*DATABASE_RATING_READS, *DATABASE_OTHER_READS]

    @pytest.mark.parametrize(
        ("stats", "prices", "counts", "suggestion"),
        [
            (
                {"is_offensive": False},
                respx.MockResponse(200, json={}),
                "Have: unavailable, Want: unavailable",
                "No price suggestions",
            ),
            (
                {"num_have": 0},
                respx.MockResponse(
                    200, json={"Very Good (VG)": {"currency": "USD", "value": 6.5}}
                ),
                "Have: 0, Want: unavailable",
                "Very Good (VG): USD 6.5",
            ),
            (
                {"num_want": 0},
                respx.MockResponse(
                    404,
                    json={"message": "You must fill out your seller settings first."},
                ),
                "Have: unavailable, Want: 0",
                "fill out your seller settings",
            ),
        ],
        ids=["no_counts_or_prices", "no_mint_price", "no_seller_settings"],
    )
    def test_missing_data_does_not_stop_later_reads(
        self, respx_mock, run_example, capsys, stats, prices, counts, suggestion
    ):
        _route_database(respx_mock, my_rating=0, stats=stats, prices=prices)

        run_example("database.py")

        output = capsys.readouterr().out
        assert counts in output
        assert suggestion in output
        assert _sent(respx_mock) == [*DATABASE_RATING_READS, *DATABASE_OTHER_READS]

    def test_unrelated_price_error_propagates(self, run_example):
        with mock_router(assert_all_called=False) as router:
            _route_database(
                router,
                my_rating=0,
                prices=respx.MockResponse(404, json={"message": "Release not found"}),
            )

            with pytest.raises(NotFoundError, match="Release not found"):
                run_example("database.py")

            assert _sent(router) == [*DATABASE_RATING_READS, *DATABASE_OTHER_READS[:2]]

    def test_requests(self, respx_mock, run_example):
        _route_database(respx_mock, my_rating=0)
        respx_mock.put(USER_RATING).respond(
            201,
            json=make_user_release_rating(
                release_id=352665, username="your_username", rating=5
            ),
        )
        respx_mock.delete(USER_RATING).respond(204)

        run_example("database.py", writes=True)

        assert _sent(respx_mock) == [
            *DATABASE_RATING_READS,
            ("PUT", USER_RATING, {"rating": 5}),
            ("DELETE", USER_RATING, None),
            *DATABASE_OTHER_READS,
        ]

    def test_an_existing_rating_is_left_untouched(self, respx_mock, run_example):
        _route_database(respx_mock, my_rating=3)

        run_example("database.py", writes=True)

        # No PUT or DELETE reaches the rating the user already gave.
        assert _sent(respx_mock) == [*DATABASE_RATING_READS, *DATABASE_OTHER_READS]


UPLOADS = [
    ("add", "add_items.csv"),
    ("change", "update_items.csv"),
    ("delete", "delete_items.csv"),
]


def _route_advanced_reads_until_export(router: MockRouter) -> None:
    """Route the reads of examples/advanced.py up to its exports listing."""
    router.get("/releases/999999999").respond(
        404, json={"message": "Release not found."}
    )
    router.get("/releases/352665").respond(200, json=make_release(id=352665))
    router.get("/artists/3857").respond(200, json=make_artist(id=3857))
    # An earlier job, with an id of its own: the opted-in run must poll the
    # job it just started, never one the list returned.
    router.get("/inventory/export").respond(
        200, json=make_paginated_response("items", [make_export(id=8)])
    )


def _route_export(router: MockRouter, statuses: list[str], *, download: bool) -> None:
    """Route the export request; export 9's status reads answer *statuses* in turn.

    Its download is routed only when *download* is true.
    """
    router.post("/inventory/export").respond(
        200, headers={"Location": "https://api.discogs.com/inventory/export/9"}
    )
    router.get("/inventory/export/9").mock(
        side_effect=[
            respx.MockResponse(200, json=make_export(id=9, status=status))
            for status in statuses
        ]
    )
    if download:
        router.get("/inventory/export/9/download").respond(200, content=EXPORT_CSV)


def _route_advanced_reads(router: MockRouter) -> None:
    """Route every read of examples/advanced.py that runs whatever the opt-in."""
    _route_advanced_reads_until_export(router)
    router.get("/inventory/upload").respond(
        200, json=make_paginated_response("items", [make_upload(id=10)])
    )
    router.get("/lists/12345").respond(200, json=make_list(id=12345))
    router.get("/users/jmfontaine/lists").respond(
        200, json=make_paginated_response("lists", [make_list_summary()])
    )
    router.get("/users/jmfontaine").respond(200, json=make_user(username="jmfontaine"))
    router.get("/users/jmfontaine/contributions").respond(
        200,
        json=make_paginated_response("contributions", [make_release(id=352665)]),
    )
    router.get("/users/jmfontaine/submissions").respond(
        200,
        json={
            **make_paginated_response("submissions", []),
            "submissions": {
                "artists": [make_artist(id=3857)],
                "labels": [make_label(id=647)],
                "releases": [make_release(id=352665)],
            },
        },
    )


ADVANCED_HEAD_READS: list[Sent] = [
    ("GET", "/releases/999999999", None),
    ("GET", "/releases/352665", None),
    ("GET", "/releases/352665", None),
    ("GET", "/artists/3857", None),
    ("GET", "/releases/352665", None),
]

ADVANCED_LIST_READS: list[Sent] = [
    ("GET", "/lists/12345", None),
    ("GET", "/users/jmfontaine/lists", None),
    ("GET", "/users/jmfontaine", None),
]

ADVANCED_TAIL_READS: list[Sent] = [
    ("GET", "/users/jmfontaine/contributions", None),
    ("GET", "/users/jmfontaine/submissions", None),
    ("GET", "/users/jmfontaine/submissions", None),
    ("GET", "/users/jmfontaine/submissions", None),
]


def _advanced_sandbox(monkeypatch, tmp_path: Path) -> None:
    """Home and the working directory of examples/advanced.py, with its upload files."""
    # The example's SQLite cache lives under Path.home(), and its export
    # download and uploads use the working directory. Patching Path.home
    # rather than HOME also holds on Windows, which reads USERPROFILE.
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.chdir(tmp_path)
    for _, filename in UPLOADS:
        (tmp_path / filename).write_text("release_id,price\n352665,25.00\n")


class TestAdvancedExample:
    """examples/advanced.py: reads only by default; opted in, exports, uploads, profile."""

    def test_default_run_only_reads(
        self, respx_mock, run_example, monkeypatch, tmp_path: Path
    ):
        _advanced_sandbox(monkeypatch, tmp_path)
        _route_advanced_reads(respx_mock)

        run_example("advanced.py")

        assert _sent(respx_mock) == [
            *ADVANCED_HEAD_READS,
            ("GET", "/inventory/export", None),
            ("GET", "/inventory/upload", None),
            *ADVANCED_LIST_READS,
            *ADVANCED_TAIL_READS,
        ]

    @pytest.mark.parametrize(
        "statuses",
        [["success"], ["processing", "pending", "success"]],
        ids=["finished", "finishes_later"],
    )
    def test_requests(
        self, respx_mock, run_example, monkeypatch, tmp_path: Path, statuses
    ):
        _advanced_sandbox(monkeypatch, tmp_path)
        sleeps = _no_sleep(monkeypatch)
        # A file from another run, under the name the example once wrote to.
        (tmp_path / "inventory.csv").write_bytes(b"mine")
        _route_advanced_writes(respx_mock, statuses, download=True)

        run_example("advanced.py", writes=True)

        assert _sent(respx_mock) == _advanced_write_run(
            [EXPORT_STATUS] * len(statuses) + [EXPORT_DOWNLOAD]
        )
        assert sleeps == [EXPORT_POLL_SECONDS] * (len(statuses) - 1)
        assert (tmp_path / "inventory-export-9.csv").read_bytes() == EXPORT_CSV
        assert (tmp_path / "inventory.csv").read_bytes() == b"mine"

    def test_an_unfinished_export_is_not_downloaded(
        self, respx_mock, run_example, monkeypatch, tmp_path: Path, capsys
    ):
        _advanced_sandbox(monkeypatch, tmp_path)
        sleeps = _no_sleep(monkeypatch)
        _route_advanced_reads_until_export(respx_mock)
        _route_export(respx_mock, ["processing"] * EXPORT_POLLS, download=False)

        with pytest.raises(SystemExit) as stopped:
            run_example("advanced.py", writes=True)

        assert stopped.value.code == 0
        assert capsys.readouterr().err.startswith("Export #9 has not finished")

        # A bounded number of fresh status reads, then the example stops:
        # no download and none of the writes after it.
        assert _sent(respx_mock) == [
            *ADVANCED_HEAD_READS,
            ("GET", "/inventory/export", None),
            ("POST", "/inventory/export", None),
            *[EXPORT_STATUS] * EXPORT_POLLS,
        ]
        assert sleeps == [EXPORT_POLL_SECONDS] * (EXPORT_POLLS - 1)
        assert not (tmp_path / "inventory-export-9.csv").exists()

    def test_an_existing_download_is_never_replaced(
        self, respx_mock, run_example, monkeypatch, tmp_path: Path
    ):
        _advanced_sandbox(monkeypatch, tmp_path)
        _no_sleep(monkeypatch)
        (tmp_path / "inventory-export-9.csv").write_bytes(b"mine")
        _route_advanced_writes(respx_mock, ["success"], download=False)

        run_example("advanced.py", writes=True)

        assert _sent(respx_mock) == _advanced_write_run([EXPORT_STATUS])
        assert (tmp_path / "inventory-export-9.csv").read_bytes() == b"mine"


EXPORT_POLLS = 12
EXPORT_POLL_SECONDS = 10
EXPORT_CSV = b"listing_id,release_id\n41578241,352665\n"
EXPORT_STATUS: Sent = ("GET", "/inventory/export/9", None)
EXPORT_DOWNLOAD: Sent = ("GET", "/inventory/export/9/download", None)


def _no_sleep(monkeypatch) -> list[float]:
    """Make ``time.sleep`` return at once; return the delays it was asked for."""
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    return sleeps


def _route_advanced_writes(
    router: MockRouter, statuses: list[str], *, download: bool
) -> None:
    """Route every read and write of examples/advanced.py, writes on.

    *statuses* and *download* go to :func:`_route_export`.
    """
    _route_advanced_reads(router)
    _route_export(router, statuses, download=download)
    for kind, job_id in (("add", 11), ("change", 12), ("delete", 13)):
        router.post(f"/inventory/upload/{kind}").respond(
            200,
            headers={"Location": f"https://api.discogs.com/inventory/upload/{job_id}"},
        )
    router.get("/inventory/upload/11").respond(200, json=make_upload(id=11))
    router.post("/users/your_username").respond(
        200, json=make_user(username="your_username")
    )


def _advanced_write_run(export_reads: list[Sent]) -> list[Sent]:
    """What examples/advanced.py sends, writes on, with *export_reads* after the export request."""
    return [
        *ADVANCED_HEAD_READS,
        ("GET", "/inventory/export", None),
        ("POST", "/inventory/export", None),
        *export_reads,
        ("GET", "/inventory/upload", None),
        *[
            ("POST", f"/inventory/upload/{kind}", {"upload": (filename, "text/csv")})
            for kind, filename in UPLOADS
        ],
        ("GET", "/inventory/upload/11", None),
        *ADVANCED_LIST_READS,
        (
            "POST",
            "/users/your_username",
            {
                "name": "New Display Name",
                "location": "Brooklyn, NY",
                "curr_abbr": "USD",
            },
        ),
        *ADVANCED_TAIL_READS,
    ]
