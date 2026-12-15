# This file is auto-generated from the async version.
# Do not edit directly — edit the corresponding file in _async/ instead.

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING

from discogs_sdk._base_client import path_segment
from discogs_sdk._sync._lazy import LazyResource
from discogs_sdk._sync._paginator import SyncPage
from discogs_sdk._sync._resource import SyncAPIResource
from discogs_sdk.models._common import Condition, CurrencyCode, SleeveCondition
from discogs_sdk.models._lazy_fields import FeeFields, ListingFields, OrderFields
from discogs_sdk.models.marketplace import (
    Fee,
    Listing,
    ListingCreated,
    Order,
    OrderMessage,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from discogs_sdk._sync._client import Discogs


class OrderMessages(SyncAPIResource):
    def __init__(self, client, order_id: str) -> None:
        super().__init__(client)
        self._order_id = order_id

    def list(
        self, *, page: int | None = None, per_page: int | None = None
    ) -> SyncPage[OrderMessage]:
        params = {k: v for k, v in {"page": page, "per_page": per_page}.items() if v}
        return SyncPage(
            client=self._client,
            items_key="messages",
            model_cls=OrderMessage,
            params=params,
            path=f"/marketplace/orders/{path_segment(self._order_id)}/messages",
        )

    def create(
        self, *, message: str | None = None, status: str | None = None
    ) -> OrderMessage:
        body = {
            k: v
            for k, v in {"message": message, "status": status}.items()
            if v is not None
        }
        response = self._post(
            f"/marketplace/orders/{path_segment(self._order_id)}/messages", json=body
        )
        return self._parse_response(response, OrderMessage)


class OrderProxy(LazyResource[Order], OrderFields):
    """Lazy ``Order`` with its typed sub-resources."""

    _order_id: str

    def __init__(self, client: Discogs, order_id: str) -> None:
        super().__init__(client, f"/marketplace/orders/{path_segment(order_id)}", Order)
        self._order_id = order_id

    @cached_property
    def messages(self) -> OrderMessages:
        return OrderMessages(self._client, self._order_id)


class MarketplaceOrders(SyncAPIResource):
    def get(self, order_id: str) -> OrderProxy:
        return OrderProxy(self._client, order_id)

    def list(
        self,
        *,
        status: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        archived: bool | None = None,
        sort: str | None = None,
        sort_order: str | None = None,
        page: int | None = None,
        per_page: int | None = None,
    ) -> SyncPage[Order]:
        """List the authenticated user's orders.

        *created_after* and *created_before* are ISO 8601 timestamps, forwarded
        as supplied. *archived* selects one archived state; omitting it returns
        both, so ``archived=False`` is kept rather than filtered out as falsy.
        """
        params = {
            k: v
            for k, v in {
                "status": status,
                "created_after": created_after,
                "created_before": created_before,
                "archived": archived,
                "sort": sort,
                "sort_order": sort_order,
                "page": page,
                "per_page": per_page,
            }.items()
            if v is not None
        }
        return SyncPage(
            client=self._client,
            items_key="orders",
            model_cls=Order,
            params=params,
            path="/marketplace/orders",
        )

    def update(
        self,
        order_id: str,
        *,
        status: str | None = None,
        shipping: float | None = None,
        tracking: Mapping[str, str] | None = None,
    ) -> Order:
        """Change the order's *status*, *shipping* amount or *tracking*.

        *tracking* holds the carrier's ``number`` and, optionally, a ``carrier``.
        Only the fields you pass are sent, so omitting one leaves it untouched.
        Setting *shipping* invoices the buyer and moves the order to
        ``Invoice Sent``, which is why Discogs rejects it together with *status*.
        """
        body = {
            k: v
            for k, v in {
                "status": status,
                "shipping": shipping,
                "tracking": None if tracking is None else dict(tracking),
            }.items()
            if v is not None
        }
        response = self._post(
            f"/marketplace/orders/{path_segment(order_id)}", json=body
        )
        return self._parse_response(response, Order)


class ListingProxy(LazyResource[Listing], ListingFields):
    """Lazy marketplace listing."""


class MarketplaceListings(SyncAPIResource):
    def get(
        self, listing_id: int, *, curr_abbr: CurrencyCode | None = None
    ) -> ListingProxy:
        """The listing, priced in *curr_abbr* when given."""
        return ListingProxy(
            self._client,
            f"/marketplace/listings/{path_segment(listing_id)}",
            Listing,
            params={"curr_abbr": curr_abbr} if curr_abbr else None,
        )

    def create(
        self,
        *,
        release_id: int,
        condition: Condition,
        price: float,
        status: str = "For Sale",
        sleeve_condition: SleeveCondition | None = None,
        comments: str | None = None,
        allow_offers: bool | None = None,
        external_id: str | None = None,
        location: str | None = None,
        weight: float | str | None = None,
        format_quantity: int | str | None = None,
    ) -> ListingCreated:
        """List *release_id* for sale and return the new listing's identity.

        *status* is ``For Sale`` or ``Draft``. The optional fields are
        *sleeve_condition*, *comments*, *allow_offers*, *external_id*,
        *location*, *weight* (grams) and *format_quantity*; only those you pass
        are sent. *weight* and *format_quantity* also accept ``"auto"``, which
        has Discogs estimate them.
        """
        body = {
            "release_id": release_id,
            "condition": condition,
            "price": price,
            "status": status,
            **{
                k: v
                for k, v in {
                    "sleeve_condition": sleeve_condition,
                    "comments": comments,
                    "allow_offers": allow_offers,
                    "external_id": external_id,
                    "location": location,
                    "weight": weight,
                    "format_quantity": format_quantity,
                }.items()
                if v is not None
            },
        }
        response = self._post("/marketplace/listings", json=body)
        return self._parse_response(response, ListingCreated)

    def update(
        self,
        listing_id: int,
        *,
        release_id: int | None = None,
        condition: Condition | None = None,
        price: float | None = None,
        status: str | None = None,
        sleeve_condition: SleeveCondition | None = None,
        comments: str | None = None,
        allow_offers: bool | None = None,
        external_id: str | None = None,
        location: str | None = None,
        weight: float | str | None = None,
        format_quantity: int | str | None = None,
    ) -> None:
        """Edit the listing.

        The fields are those of :meth:`create`, all optional. Only the fields
        you pass are sent, so omitting one leaves it untouched. The API reference
        marks *release_id*, *condition*, *price* and *status* as required on this
        endpoint too; the SDK does not enforce that.
        """
        body = {
            k: v
            for k, v in {
                "release_id": release_id,
                "condition": condition,
                "price": price,
                "status": status,
                "sleeve_condition": sleeve_condition,
                "comments": comments,
                "allow_offers": allow_offers,
                "external_id": external_id,
                "location": location,
                "weight": weight,
                "format_quantity": format_quantity,
            }.items()
            if v is not None
        }
        self._post(f"/marketplace/listings/{path_segment(listing_id)}", json=body)

    def delete(self, listing_id: int) -> None:
        self._delete(f"/marketplace/listings/{path_segment(listing_id)}")


class FeeProxy(LazyResource[Fee], FeeFields):
    """Lazy marketplace fee quote."""


class MarketplaceFee(SyncAPIResource):
    def get(self, *, price: float, currency: CurrencyCode | None = None) -> FeeProxy:
        path = f"/marketplace/fee/{path_segment(price)}"
        if currency is not None:
            path = f"{path}/{path_segment(currency)}"
        return FeeProxy(self._client, path, Fee)


class Marketplace:
    def __init__(self, client: Discogs) -> None:
        self._client = client

    @cached_property
    def fee(self) -> MarketplaceFee:
        return MarketplaceFee(self._client)

    @cached_property
    def listings(self) -> MarketplaceListings:
        return MarketplaceListings(self._client)

    @cached_property
    def orders(self) -> MarketplaceOrders:
        return MarketplaceOrders(self._client)
