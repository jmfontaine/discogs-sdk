"""Tests for async Releases resource."""

from __future__ import annotations

import json

import pytest
import respx

from discogs_sdk import Price, Track
from discogs_sdk.models.release import (
    CommunityRating,
    MarketplaceReleaseStats,
    PriceSuggestions,
    Release,
    ReleaseStats,
    UserReleaseRating,
)
from tests.conftest import (
    make_community_rating,
    make_release,
    make_release_stats,
    make_tracklist_with_kinds,
    make_user_release_rating,
)
from tests.documented_payloads import RELEASE


class TestReleasesGet:
    def test_get_returns_lazy_no_http(self, client, respx_mock):
        _lazy = client.releases.get(400027)
        assert respx_mock.calls.call_count == 0

    async def test_get_resolves_to_release(self, client, respx_mock):
        respx_mock.get("/releases/400027").mock(
            return_value=respx.MockResponse(200, json=make_release())
        )
        result = await client.releases.get(400027)
        assert isinstance(result, Release)
        assert result.id == 400027
        assert result.title == "The Downward Spiral"


class TestReleaseSubResources:
    def test_rating_accessible_without_http(self, client, respx_mock):
        lazy = client.releases.get(400027)
        _ = lazy.rating
        assert respx_mock.calls.call_count == 0

    def test_stats_accessible_without_http(self, client, respx_mock):
        lazy = client.releases.get(400027)
        _ = lazy.stats
        assert respx_mock.calls.call_count == 0

    def test_price_suggestions_accessible_without_http(self, client, respx_mock):
        lazy = client.releases.get(400027)
        _ = lazy.price_suggestions
        assert respx_mock.calls.call_count == 0

    def test_marketplace_stats_accessible_without_http(self, client, respx_mock):
        lazy = client.releases.get(400027)
        _ = lazy.marketplace_stats
        assert respx_mock.calls.call_count == 0


class TestReleaseRating:
    async def test_community_rating(self, client, respx_mock):
        respx_mock.get("/releases/400027/rating").mock(
            return_value=respx.MockResponse(200, json=make_community_rating())
        )
        lazy = client.releases.get(400027)
        result = await lazy.rating.get()
        assert isinstance(result, CommunityRating)
        assert result.release_id == 400027

    async def test_none_username_selects_community_rating(self, client, respx_mock):
        respx_mock.get("/releases/400027/rating").mock(
            return_value=respx.MockResponse(200, json=make_community_rating())
        )
        result = await client.releases.get(400027).rating.get(None)
        assert isinstance(result, CommunityRating)

    async def test_user_rating(self, client, respx_mock):
        respx_mock.get("/releases/400027/rating/trent_reznor").mock(
            return_value=respx.MockResponse(200, json=make_user_release_rating())
        )
        lazy = client.releases.get(400027)
        result = await lazy.rating.get("trent_reznor")
        assert isinstance(result, UserReleaseRating)
        assert result.username == "trent_reznor"
        assert result.rating == 5

    async def test_update_rating(self, client, respx_mock):
        route = respx_mock.put("/releases/400027/rating/trent_reznor").mock(
            return_value=respx.MockResponse(
                200, json=make_user_release_rating(rating=4)
            )
        )
        lazy = client.releases.get(400027)
        result = await lazy.rating.update("trent_reznor", 4)
        assert isinstance(result, UserReleaseRating)
        assert result.rating == 4
        assert json.loads(route.calls.last.request.content) == {"rating": 4}
        assert not route.calls.last.request.url.params

    async def test_delete_rating(self, client, respx_mock):
        respx_mock.delete("/releases/400027/rating/trent_reznor").mock(
            return_value=respx.MockResponse(204)
        )
        lazy = client.releases.get(400027)
        await lazy.rating.delete("trent_reznor")  # should not raise

    async def test_delete_rating_error(self, client, respx_mock):
        respx_mock.delete("/releases/400027/rating/trent_reznor").mock(
            return_value=respx.MockResponse(404, json={"message": "Not Found"})
        )
        lazy = client.releases.get(400027)
        from discogs_sdk._exceptions import NotFoundError

        with pytest.raises(NotFoundError):
            await lazy.rating.delete("trent_reznor")


class TestReleaseStats:
    async def test_stats_get(self, client, respx_mock):
        respx_mock.get("/releases/400027/stats").mock(
            return_value=respx.MockResponse(200, json=make_release_stats())
        )
        lazy = client.releases.get(400027)
        result = await lazy.stats.get()
        assert isinstance(result, ReleaseStats)
        assert result.num_have == 1000


class TestReleasePriceSuggestions:
    async def test_price_suggestions_get(self, client, respx_mock):
        respx_mock.get("/marketplace/price_suggestions/400027").mock(
            return_value=respx.MockResponse(200, json={})
        )
        lazy = client.releases.get(400027)
        result = await lazy.price_suggestions.get()
        assert isinstance(result, PriceSuggestions)

    async def test_price_suggestions_subscript_after_await(self, client, respx_mock):
        body = {"Mint (M)": {"currency": "USD", "value": 25.00}}
        respx_mock.get("/marketplace/price_suggestions/400027").mock(
            return_value=respx.MockResponse(200, json=body)
        )
        proxy = client.releases.get(400027).price_suggestions.get()
        await proxy
        assert proxy["Mint (M)"].value == 25.00

    async def test_price_suggestions_conditions(self, client, respx_mock):
        body = {
            "Mint (M)": {"currency": "USD", "value": 25.00},
            "Very Good Plus (VG+)": {"currency": "USD", "value": 15.00},
        }
        respx_mock.get("/marketplace/price_suggestions/400027").mock(
            return_value=respx.MockResponse(200, json=body)
        )
        result = await client.releases.get(400027).price_suggestions.get()
        conditions = result.conditions
        assert len(conditions) == 2
        assert conditions["Mint (M)"].value == 25.00
        assert conditions["Mint (M)"].currency == "USD"

    async def test_price_suggestions_getitem(self, client, respx_mock):
        body = {"Mint (M)": {"currency": "USD", "value": 25.00}}
        respx_mock.get("/marketplace/price_suggestions/400027").mock(
            return_value=respx.MockResponse(200, json=body)
        )
        result = await client.releases.get(400027).price_suggestions.get()
        assert result["Mint (M)"].value == 25.00
        with pytest.raises(KeyError):
            result["No Such Condition"]

    async def test_price_suggestions_keep_the_mapping_sent(self, client, respx_mock):
        body = {"Mint (M)": {"currency": "USD", "value": 25.00}}
        respx_mock.get("/marketplace/price_suggestions/400027").mock(
            return_value=respx.MockResponse(200, json=body)
        )
        result = await client.releases.get(400027).price_suggestions.get()
        assert result.raw == body
        assert result.model_extra == body
        assert isinstance(result.conditions["Mint (M)"], Price)


class TestReleaseMarketplaceStats:
    async def test_marketplace_stats_get(self, client, respx_mock):
        respx_mock.get("/marketplace/stats/400027").mock(
            return_value=respx.MockResponse(200, json={"num_for_sale": 10})
        )
        lazy = client.releases.get(400027)
        result = await lazy.marketplace_stats.get()
        assert isinstance(result, MarketplaceReleaseStats)
        assert result.num_for_sale == 10


class TestReleaseModel:
    async def test_required_fields(self, client, respx_mock):
        respx_mock.get("/releases/1").mock(
            return_value=respx.MockResponse(200, json={"id": 1, "title": "T"})
        )
        result = await client.releases.get(1)
        assert result.id == 1
        assert result.year is None

    async def test_extra_allow(self, client, respx_mock):
        respx_mock.get("/releases/1").mock(
            return_value=respx.MockResponse(
                200, json={"id": 1, "title": "T", "unknown_field": "val"}
            )
        )
        result = await client.releases.get(1)
        assert result.model_extra["unknown_field"] == "val"


def _flatten(tracks: list[Track]) -> list[Track]:
    """Every track in ``tracks``, each index track followed by its sub-tracks."""
    flat: list[Track] = []
    for track in tracks:
        flat.append(track)
        flat.extend(_flatten(track.sub_tracks or []))
    return flat


class TestTrackType:
    """Tracklist entries name their kind ``type``, read from the API's ``type_``."""

    async def _tracks(self, client, respx_mock) -> list[Track]:
        payload = RELEASE | {
            "tracklist": make_tracklist_with_kinds(RELEASE["tracklist"])
        }
        respx_mock.get("/releases/352665").mock(
            return_value=respx.MockResponse(200, json=payload)
        )
        release = await client.releases.get(352665)
        return _flatten(release.tracklist or [])

    async def test_type_reads_api_key(self, client, respx_mock):
        tracks = await self._tracks(client, respx_mock)
        assert [(track.position, track.type) for track in tracks] == [
            ("", "heading"),
            ("A1", "track"),
            ("A2", "index"),
            ("A2a", "track"),
            ("A2b", "track"),
        ]

    async def test_dump_names_field_type(self, client, respx_mock):
        tracks = await self._tracks(client, respx_mock)
        for track in tracks:
            dumped = track.model_dump()
            assert dumped["type"] == track.type
            assert "type_" not in dumped
            assert json.loads(track.model_dump_json()) == dumped

    async def test_dump_round_trips(self, client, respx_mock):
        tracks = await self._tracks(client, respx_mock)
        for track in tracks:
            assert Track.model_validate(track.model_dump()) == track
            assert Track.model_validate_json(track.model_dump_json()) == track

    async def test_raw_keeps_api_key(self, client, respx_mock):
        tracks = await self._tracks(client, respx_mock)
        assert [track.raw["type_"] for track in tracks] == [
            "heading",
            "track",
            "index",
            "track",
            "track",
        ]
        assert all("type" not in track.raw for track in tracks)

    async def test_api_name_resolves_at_runtime(self, client, respx_mock):
        tracks = await self._tracks(client, respx_mock)
        for track in tracks:
            # The API name is hidden from type checkers; only runtime resolves it.
            assert track.type_ == track.type  # ty: ignore[missing-attribute]


class TestCurrencySelection:
    def test_currency_does_not_fetch_eagerly(self, client, respx_mock):
        proxy = client.releases.get(352665, curr_abbr="EUR")
        _ = proxy.marketplace_stats.get(curr_abbr="EUR")
        assert respx_mock.calls.call_count == 0

    async def test_release_sends_requested_currency(self, client, respx_mock):
        route = respx_mock.get("/releases/352665").mock(
            return_value=respx.MockResponse(200, json=make_release())
        )
        await client.releases.get(352665, curr_abbr="EUR")
        assert route.calls[0].request.url.params["curr_abbr"] == "EUR"

    async def test_release_without_currency_sends_no_parameter(
        self, client, respx_mock
    ):
        route = respx_mock.get("/releases/352665").mock(
            return_value=respx.MockResponse(200, json=make_release())
        )
        await client.releases.get(352665)
        assert "curr_abbr" not in route.calls[0].request.url.params

    async def test_marketplace_stats_sends_requested_currency(self, client, respx_mock):
        route = respx_mock.get("/marketplace/stats/352665").mock(
            return_value=respx.MockResponse(
                200, json={"num_for_sale": 3, "blocked_from_sale": False}
            )
        )
        await client.releases.get(352665).marketplace_stats.get(curr_abbr="GBP")
        assert route.calls[0].request.url.params["curr_abbr"] == "GBP"


class TestRatingUsernamePathEncoding:
    """The rating's username is one path segment, never URL syntax."""

    async def test_get_encodes_username(self, client, respx_mock):
        route = respx_mock.route().respond(200, json=make_user_release_rating())
        await client.releases.get(1).rating.get("../../x?")
        path = route.calls.last.request.url.raw_path
        assert path == b"/releases/1/rating/..%2F..%2Fx%3F"

    async def test_update_encodes_username(self, client, respx_mock):
        route = respx_mock.route().respond(200, json=make_user_release_rating())
        await client.releases.get(1).rating.update("../../x?", 4)
        path = route.calls.last.request.url.raw_path
        assert path == b"/releases/1/rating/..%2F..%2Fx%3F"

    @pytest.mark.parametrize(
        ("username", "expected"),
        [
            ("../../x?", b"/releases/1/rating/..%2F..%2Fx%3F"),
            ("a/b", b"/releases/1/rating/a%2Fb"),
        ],
    )
    async def test_delete_encodes_username(
        self, client, respx_mock, username, expected
    ):
        route = respx_mock.route().respond(204)
        await client.releases.get(1).rating.delete(username)
        assert route.calls.last.request.url.raw_path == expected

    @pytest.mark.parametrize("username", ["", ".", ".."])
    async def test_empty_or_dot_segment_username_is_rejected(
        self, client, respx_mock, username
    ):
        rating = client.releases.get(1).rating
        with pytest.raises(ValueError, match="path segment"):
            rating.get(username)
        with pytest.raises(ValueError, match="path segment"):
            await rating.update(username, 4)
        with pytest.raises(ValueError, match="path segment"):
            await rating.delete(username)
        assert respx_mock.calls.call_count == 0
