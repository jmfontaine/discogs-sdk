# This file is auto-generated from the async version.
# Do not edit directly — edit the corresponding file in _async/ instead.

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING, overload

from discogs_sdk._base_client import path_segment
from discogs_sdk._sync._lazy import LazyResource
from discogs_sdk._sync._resource import SyncAPIResource
from discogs_sdk.models._common import CurrencyCode
from discogs_sdk.models._lazy_fields import (
    CommunityRatingFields,
    MarketplaceReleaseStatsFields,
    PriceSuggestionsFields,
    ReleaseFields,
    ReleaseStatsFields,
    UserReleaseRatingFields,
)
from discogs_sdk.models.release import (
    CommunityRating,
    MarketplaceReleaseStats,
    PriceSuggestions,
    Release,
    ReleaseStats,
    UserReleaseRating,
)

if TYPE_CHECKING:
    from discogs_sdk._sync._client import Discogs


class CommunityRatingProxy(LazyResource[CommunityRating], CommunityRatingFields):
    """Lazy community rating for a release."""


class UserReleaseRatingProxy(LazyResource[UserReleaseRating], UserReleaseRatingFields):
    """Lazy rating a single user gave a release."""


class ReleaseStatsProxy(LazyResource[ReleaseStats], ReleaseStatsFields):
    """Lazy have/want counts for a release."""


class PriceSuggestionsProxy(LazyResource[PriceSuggestions], PriceSuggestionsFields):
    """Lazy suggested prices per condition for a release."""


class MarketplaceReleaseStatsProxy(
    LazyResource[MarketplaceReleaseStats], MarketplaceReleaseStatsFields
):
    """Lazy marketplace statistics for a release."""


class ReleaseRating(SyncAPIResource):
    def __init__(self, client, release_id: int) -> None:
        super().__init__(client)
        self._release_id = release_id

    @overload
    def get(self) -> CommunityRatingProxy: ...

    @overload
    def get(self, username: str) -> UserReleaseRatingProxy: ...

    @overload
    def get(
        self, username: str | None
    ) -> CommunityRatingProxy | UserReleaseRatingProxy: ...

    def get(
        self, username: str | None = None
    ) -> CommunityRatingProxy | UserReleaseRatingProxy:
        if username is not None:
            return UserReleaseRatingProxy(
                self._client, self._user_path(username), UserReleaseRating
            )
        return CommunityRatingProxy(
            self._client,
            f"/releases/{path_segment(self._release_id)}/rating",
            CommunityRating,
        )

    def update(self, username: str, rating: int) -> UserReleaseRating:
        response = self._put(self._user_path(username), json={"rating": rating})
        return self._parse_response(response, UserReleaseRating)

    def delete(self, username: str) -> None:
        self._delete(self._user_path(username))

    def _user_path(self, username: str) -> str:
        return f"/releases/{path_segment(self._release_id)}/rating/{path_segment(username)}"


class ReleaseStatsResource(SyncAPIResource):
    def __init__(self, client, release_id: int) -> None:
        super().__init__(client)
        self._release_id = release_id

    def get(self) -> ReleaseStatsProxy:
        return ReleaseStatsProxy(
            self._client,
            f"/releases/{path_segment(self._release_id)}/stats",
            ReleaseStats,
        )


class ReleasePriceSuggestions(SyncAPIResource):
    def __init__(self, client, release_id: int) -> None:
        super().__init__(client)
        self._release_id = release_id

    def get(self) -> PriceSuggestionsProxy:
        return PriceSuggestionsProxy(
            self._client,
            f"/marketplace/price_suggestions/{path_segment(self._release_id)}",
            PriceSuggestions,
        )


class ReleaseMarketplaceStats(SyncAPIResource):
    def __init__(self, client, release_id: int) -> None:
        super().__init__(client)
        self._release_id = release_id

    def get(
        self, *, curr_abbr: CurrencyCode | None = None
    ) -> MarketplaceReleaseStatsProxy:
        """Marketplace stats for the release, priced in *curr_abbr* when given."""
        return MarketplaceReleaseStatsProxy(
            self._client,
            f"/marketplace/stats/{path_segment(self._release_id)}",
            MarketplaceReleaseStats,
            params={"curr_abbr": curr_abbr} if curr_abbr else None,
        )


class ReleaseProxy(LazyResource[Release], ReleaseFields):
    """Lazy ``Release`` with its typed sub-resources."""

    _release_id: int

    def __init__(
        self, client: Discogs, release_id: int, *, curr_abbr: CurrencyCode | None = None
    ) -> None:
        super().__init__(
            client,
            f"/releases/{path_segment(release_id)}",
            Release,
            params={"curr_abbr": curr_abbr} if curr_abbr else None,
        )
        self._release_id = release_id

    @cached_property
    def marketplace_stats(self) -> ReleaseMarketplaceStats:
        return ReleaseMarketplaceStats(self._client, self._release_id)

    @cached_property
    def price_suggestions(self) -> ReleasePriceSuggestions:
        return ReleasePriceSuggestions(self._client, self._release_id)

    @cached_property
    def rating(self) -> ReleaseRating:
        return ReleaseRating(self._client, self._release_id)

    @cached_property
    def stats(self) -> ReleaseStatsResource:
        return ReleaseStatsResource(self._client, self._release_id)


class Releases(SyncAPIResource):
    def get(
        self, release_id: int, *, curr_abbr: CurrencyCode | None = None
    ) -> ReleaseProxy:
        """The release, with marketplace prices in *curr_abbr* when given."""
        return ReleaseProxy(self._client, release_id, curr_abbr=curr_abbr)
