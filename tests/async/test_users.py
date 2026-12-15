"""Tests for async Users resource."""

from __future__ import annotations

import json

import pytest
import respx

from discogs_sdk import AsyncDiscogs
from discogs_sdk.models.artist import Artist
from discogs_sdk.models.label import Label
from discogs_sdk.models.marketplace import Listing
from discogs_sdk.models.release import Release
from discogs_sdk.models.user import Identity, User
from tests.conftest import (
    SpyCache,
    make_artist,
    make_identity,
    make_inventory_listing,
    make_label,
    make_listing,
    make_paginated_response,
    make_release,
    make_user,
)


class TestUsersGet:
    def test_get_returns_lazy_no_http(self, client, respx_mock):
        _lazy = client.users.get("trent_reznor")
        assert respx_mock.calls.call_count == 0

    async def test_get_resolves_to_user(self, client, respx_mock):
        respx_mock.get("/users/trent_reznor").mock(
            return_value=respx.MockResponse(200, json=make_user())
        )
        result = await client.users.get("trent_reznor")
        assert isinstance(result, User)
        assert result.username == "trent_reznor"


class TestUserSubResources:
    def test_all_sub_resources_no_http(self, client, respx_mock):
        lazy = client.users.get("trent_reznor")
        _ = lazy.update
        _ = lazy.submissions
        _ = lazy.contributions
        _ = lazy.inventory
        _ = lazy.wantlist
        _ = lazy.lists
        _ = lazy.collection
        assert respx_mock.calls.call_count == 0


class TestUserUpdate:
    async def test_update_with_fields(self, client, respx_mock):
        respx_mock.post("/users/trent_reznor").mock(
            return_value=respx.MockResponse(
                200, json=make_user(username="trent_reznor")
            )
        )
        lazy = client.users.get("trent_reznor")
        result = await lazy.update(name="New Name", location="NYC")
        assert isinstance(result, User)

    async def test_omitted_fields_are_not_sent(self, client, respx_mock):
        respx_mock.post("/users/trent_reznor").mock(
            return_value=respx.MockResponse(200, json=make_user())
        )
        await client.users.get("trent_reznor").update(name="X")
        payload = json.loads(respx_mock.calls[0].request.content)
        assert payload == {"name": "X"}

    async def test_every_documented_field_is_sent(self, client, respx_mock):
        respx_mock.post("/users/trent_reznor").mock(
            return_value=respx.MockResponse(200, json=make_user())
        )
        await client.users.get("trent_reznor").update(
            name="Trent Reznor",
            home_page="https://www.nin.com",
            location="Cleveland",
            profile="Founder of Nine Inch Nails.",
            curr_abbr="USD",
        )
        payload = json.loads(respx_mock.calls[0].request.content)
        assert payload == {
            "name": "Trent Reznor",
            "home_page": "https://www.nin.com",
            "location": "Cleveland",
            "profile": "Founder of Nine Inch Nails.",
            "curr_abbr": "USD",
        }

    async def test_empty_profile_clears_the_biography(self, client, respx_mock):
        respx_mock.post("/users/trent_reznor").mock(
            return_value=respx.MockResponse(200, json=make_user())
        )
        await client.users.get("trent_reznor").update(profile="")
        payload = json.loads(respx_mock.calls[0].request.content)
        assert payload == {"profile": ""}


def _all_submissions() -> dict:
    """A submissions page carrying every category, so each list must pick its own."""
    return {
        "pagination": {"page": 1, "pages": 1, "urls": {}},
        "submissions": {
            "artists": [make_artist(id=10), make_artist(id=11)],
            "labels": [make_label(id=20), make_label(id=21)],
            "releases": [make_release(id=1), make_release(id=2)],
        },
    }


class TestUserSubmissions:
    async def test_submissions_releases(self, client, respx_mock):
        route = respx_mock.get("/users/trent_reznor/submissions").mock(
            return_value=respx.MockResponse(200, json=_all_submissions())
        )
        lazy = client.users.get("trent_reznor")
        results = [item async for item in lazy.submissions.list(page=2, per_page=50)]
        assert all(isinstance(s, Release) for s in results)
        assert [s.id for s in results] == [1, 2]
        assert results[0].year == 1994
        params = route.calls.last.request.url.params
        assert params["page"] == "2"
        assert params["per_page"] == "50"

    async def test_submissions_artists(self, client, respx_mock):
        route = respx_mock.get("/users/trent_reznor/submissions").mock(
            return_value=respx.MockResponse(200, json=_all_submissions())
        )
        lazy = client.users.get("trent_reznor")
        results = [
            item async for item in lazy.submissions.artists.list(page=2, per_page=50)
        ]
        assert all(isinstance(a, Artist) for a in results)
        assert [a.id for a in results] == [10, 11]
        params = route.calls.last.request.url.params
        assert params["page"] == "2"
        assert params["per_page"] == "50"

    async def test_submissions_labels(self, client, respx_mock):
        route = respx_mock.get("/users/trent_reznor/submissions").mock(
            return_value=respx.MockResponse(200, json=_all_submissions())
        )
        lazy = client.users.get("trent_reznor")
        results = [
            item async for item in lazy.submissions.labels.list(page=2, per_page=50)
        ]
        assert all(isinstance(item, Label) for item in results)
        assert [item.id for item in results] == [20, 21]
        params = route.calls.last.request.url.params
        assert params["page"] == "2"
        assert params["per_page"] == "50"


class TestUserContributions:
    async def test_contributions_list(self, client, respx_mock):
        route = respx_mock.get("/users/trent_reznor/contributions").mock(
            return_value=respx.MockResponse(
                200, json=make_paginated_response("contributions", [make_release()])
            )
        )
        lazy = client.users.get("trent_reznor")
        results = [
            item
            async for item in lazy.contributions.list(sort="label", sort_order="asc")
        ]
        assert len(results) == 1
        assert isinstance(results[0], Release)
        assert results[0].year == 1994
        params = route.calls.last.request.url.params
        assert params["sort"] == "label"
        assert params["sort_order"] == "asc"


class TestUserInventory:
    async def test_inventory_list(self, client, respx_mock):
        route = respx_mock.get("/users/trent_reznor/inventory").mock(
            return_value=respx.MockResponse(
                200, json=make_paginated_response("listings", [make_listing()])
            )
        )
        lazy = client.users.get("trent_reznor")
        results = [
            item
            async for item in lazy.inventory.list(
                sort="price", sort_order="desc", status="For Sale"
            )
        ]
        assert len(results) == 1
        assert isinstance(results[0], Listing)
        params = route.calls.last.request.url.params
        assert params["sort"] == "price"
        assert params["sort_order"] == "desc"
        assert params["status"] == "For Sale"

    async def test_inventory_list_with_empty_shipping_prices(self, client, respx_mock):
        respx_mock.get("/users/redscroll/inventory").mock(
            return_value=respx.MockResponse(
                200,
                json=make_paginated_response("listings", [make_inventory_listing()]),
            )
        )
        lazy = client.users.get("redscroll")
        results = [item async for item in lazy.inventory.list()]
        assert len(results) == 1
        assert results[0].id == 3254229818
        assert results[0].shipping_price is None
        assert results[0].original_shipping_price is None


class TestUserNamespace:
    async def test_identity(self, client, respx_mock):
        respx_mock.get("/oauth/identity").mock(
            return_value=respx.MockResponse(200, json=make_identity())
        )
        result = await client.user.identity()
        assert isinstance(result, Identity)
        assert result.username == "trent_reznor"
        assert result.consumer_name == "NINApp"


class TestUserModel:
    async def test_required_fields(self, client, respx_mock):
        respx_mock.get("/users/x").mock(
            return_value=respx.MockResponse(200, json={"id": 1, "username": "x"})
        )
        result = await client.users.get("x")
        assert result.name is None

    async def test_extra_allow(self, client, respx_mock):
        respx_mock.get("/users/x").mock(
            return_value=respx.MockResponse(
                200, json={"id": 1, "username": "x", "_unknown_extra_field": "test"}
            )
        )
        result = await client.users.get("x")
        assert result.model_extra["_unknown_extra_field"] == "test"


HOSTILE = "a/b?c#d"
ENCODED = b"a%2Fb%3Fc%23d"
EMPTY_PAGE = {"pagination": {"page": 1, "pages": 1, "urls": {}}}


class TestUsernamePathEncoding:
    """A username is one path segment: its characters never act as URL syntax."""

    async def test_get_encodes_username(self, client, respx_mock):
        route = respx_mock.route().respond(200, json=make_user())
        await client.users.get(HOSTILE)
        assert route.calls.last.request.url.raw_path == b"/users/a%2Fb%3Fc%23d"

    async def test_update_encodes_username(self, client, respx_mock):
        route = respx_mock.route().respond(200, json=make_user())
        await client.users.get(HOSTILE).update(name="X")
        request = route.calls.last.request
        assert request.method == "POST"
        assert request.url.raw_path == b"/users/a%2Fb%3Fc%23d"

    @pytest.mark.parametrize(
        ("pages", "suffix"),
        [
            (lambda user: user.submissions.list(), b"/submissions"),
            (lambda user: user.submissions.artists.list(), b"/submissions"),
            (lambda user: user.submissions.labels.list(), b"/submissions"),
            (lambda user: user.contributions.list(), b"/contributions"),
            (lambda user: user.inventory.list(), b"/inventory"),
        ],
        ids=["submissions", "artists", "labels", "contributions", "inventory"],
    )
    async def test_sub_resources_encode_username_once(
        self, client, respx_mock, pages, suffix
    ):
        route = respx_mock.route().respond(200, json=EMPTY_PAGE)
        _ = [item async for item in pages(client.users.get(HOSTILE))]
        path = route.calls.last.request.url.raw_path.partition(b"?")[0]
        assert path == b"/users/" + ENCODED + suffix
        assert b"%25" not in path

    @pytest.mark.parametrize("username", ["", ".", ".."])
    def test_empty_or_dot_segment_username_is_rejected(
        self, client, respx_mock, username
    ):
        with pytest.raises(ValueError, match="path segment"):
            client.users.get(username)
        assert respx_mock.calls.call_count == 0

    async def test_cache_key_holds_the_encoded_url(self, respx_mock):
        respx_mock.route().respond(200, json=make_user())
        cache = SpyCache()
        client = AsyncDiscogs(token="test-token", cache=cache)
        await client.users.get("a/b")
        await client.close()
        [key] = cache.stored_keys
        assert "/users/a%2Fb" in key
        assert "/users/a/b" not in key
