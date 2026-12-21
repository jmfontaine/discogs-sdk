"""Integration tests for sub-resources and pagination (read-only)."""

import pytest

from discogs_sdk import NotFoundError, Price
from discogs_sdk.models.artist import ArtistRelease
from discogs_sdk.models.label import LabelRelease
from discogs_sdk.models.master import MasterVersion
from tests.integration.conftest import (
    ARTIST_ID,
    LABEL_ID,
    MASTER_ID,
    RELEASE_ID,
)

pytestmark = pytest.mark.integration


class TestArtistReleases:
    def test_list_returns_artist_releases(self, client):
        page = client.artists.get(ARTIST_ID).releases.list()
        first = next(page)
        assert isinstance(first, ArtistRelease)
        assert isinstance(first.id, int)
        assert isinstance(first.title, str)


class TestMasterVersions:
    def test_list_returns_versions(self, client):
        page = client.masters.get(MASTER_ID).versions.list()
        first = next(page)
        assert isinstance(first, MasterVersion)
        assert isinstance(first.id, int)
        assert isinstance(first.title, str)


class TestLabelReleases:
    def test_list_returns_label_releases(self, client):
        page = client.labels.get(LABEL_ID).releases.list()
        first = next(page)
        assert isinstance(first, LabelRelease)
        assert isinstance(first.id, int)
        assert isinstance(first.title, str)


class TestReleaseCommunityRating:
    def test_get_community_rating(self, client):
        result = client.releases.get(RELEASE_ID).rating.get()
        assert result.release_id == RELEASE_ID
        assert isinstance(result.rating.average, float)
        assert isinstance(result.rating.count, int)


class TestReleaseStats:
    def test_get_release_stats(self, client):
        result = client.releases.get(RELEASE_ID).stats.get()
        # The reference documents {"num_have": ..., "num_want": ...}, but the
        # live endpoint sends neither key. Recorded on 2026-12-15 with a
        # personal token, the whole body was {"is_offensive": false}. Pin that
        # shape, so a change to what Discogs sends fails the scheduled run.
        assert set(result.raw) == {"is_offensive"}, result.raw
        assert isinstance(result.raw["is_offensive"], bool)


class TestReleaseMarketplaceStats:
    def test_get_marketplace_stats(self, client):
        result = client.releases.get(RELEASE_ID).marketplace_stats.get()
        assert isinstance(result.num_for_sale, int)


class TestReleasePriceSuggestions:
    def test_get_price_suggestions(self, client):
        result = client.releases.get(RELEASE_ID).price_suggestions.get()
        # The proxy is lazy: reading `conditions` sends the request. Discogs
        # serves suggestions only to an account that has filled out its seller
        # settings, and answers 404 with this message otherwise (recorded on
        # 2026-12-15). The test account has no seller settings, so the check
        # pins that exact refusal and skips, here and on GitHub Actions: the
        # skip reports that no price was checked live. Any other 404 fails.
        try:
            conditions = result.conditions
        except NotFoundError as exc:
            assert exc.response_body == {
                "message": "You must fill out your seller settings first."
            }, exc.response_body
            pytest.skip("the account has no seller settings, so no prices to check")
        # The reference allows an empty object when no suggestion exists.
        for condition, price in conditions.items():
            assert isinstance(condition, str)
            assert isinstance(price, Price)
            assert isinstance(price.value, float)
            assert isinstance(price.currency, str)
