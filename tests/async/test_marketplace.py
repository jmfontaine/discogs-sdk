"""Tests for async Marketplace resource."""

from __future__ import annotations

import json

import pytest
import respx

from discogs_sdk._exceptions import NotFoundError
from discogs_sdk.models.marketplace import (
    Fee,
    Listing,
    ListingCreated,
    Order,
    OrderMessage,
)
from tests.conftest import (
    BASE_URL,
    make_fee,
    make_listing,
    make_listing_created,
    make_order,
    make_order_message,
    make_paginated_response,
)

# The body create() always sends for these tests' required arguments.
LISTING_REQUIRED_BODY = {
    "release_id": 352665,
    "condition": "Mint (M)",
    "price": 39.99,
    "status": "For Sale",
}
# Every optional listing field, set to a value other than its omission.
LISTING_OPTIONAL_FIELDS = {
    "status": "Draft",
    "sleeve_condition": "Near Mint (NM or M-)",
    "comments": "Halo 8, first pressing",
    "allow_offers": True,
    "external_id": "NIN-HALO-8",
    "location": "Shelf A",
    "weight": 230.0,
    "format_quantity": 2,
}


class TestMarketplaceListings:
    def test_get_returns_lazy_no_http(self, client, respx_mock):
        _lazy = client.marketplace.listings.get(123)
        assert respx_mock.calls.call_count == 0

    async def test_get_resolves(self, client, respx_mock):
        respx_mock.get("/marketplace/listings/123").mock(
            return_value=respx.MockResponse(200, json=make_listing())
        )
        result = await client.marketplace.listings.get(123)
        assert isinstance(result, Listing)
        assert result.id == 123

    async def test_create_returns_the_acknowledged_identifier(self, client, respx_mock):
        route = respx_mock.post("/marketplace/listings").mock(
            return_value=respx.MockResponse(201, json=make_listing_created())
        )
        result = await client.marketplace.listings.create(
            release_id=400027, condition="Mint (M)", price=9.99
        )

        assert isinstance(result, ListingCreated)
        assert result.listing_id == 41578241
        assert result.resource_url == f"{BASE_URL}/marketplace/listings/41578241"
        assert route.call_count == 1
        assert json.loads(route.calls.last.request.content) == {
            "release_id": 400027,
            "condition": "Mint (M)",
            "price": 9.99,
            "status": "For Sale",
        }
        assert not route.calls.last.request.url.params
        # No hidden follow-up fetch to flesh out the listing.
        assert [call.request.method for call in respx_mock.calls] == ["POST"]
        # An acknowledgement, not a listing: no always-None listing fields.
        assert not hasattr(result, "price")

    async def test_update(self, client, respx_mock):
        route = respx_mock.post("/marketplace/listings/123").mock(
            return_value=respx.MockResponse(204)
        )
        await client.marketplace.listings.update(123, price=12.99)
        assert json.loads(route.calls.last.request.content) == {"price": 12.99}
        assert not route.calls.last.request.url.params

    async def test_update_error(self, client, respx_mock):
        respx_mock.post("/marketplace/listings/123").mock(
            return_value=respx.MockResponse(404, json={"message": "Not Found"})
        )
        with pytest.raises(NotFoundError):
            await client.marketplace.listings.update(123, price=12.99)

    @pytest.mark.parametrize(
        ("fields", "body"),
        [
            (
                {"release_id": 352665, "condition": "Mint (M)", "price": 39.99}
                | LISTING_OPTIONAL_FIELDS,
                {"release_id": 352665, "condition": "Mint (M)", "price": 39.99}
                | LISTING_OPTIONAL_FIELDS,
            ),
            ({"price": 12.99}, {"price": 12.99}),
            # A falsy value is still a value: only None is left out.
            ({"allow_offers": False}, {"allow_offers": False}),
        ],
    )
    async def test_update_sends_only_given_fields(
        self, client, respx_mock, fields, body
    ):
        route = respx_mock.post("/marketplace/listings/123").mock(
            return_value=respx.MockResponse(204)
        )
        await client.marketplace.listings.update(123, **fields)
        assert json.loads(route.calls[0].request.content) == body

    async def test_update_rejects_a_misspelled_field(self, client, respx_mock):
        listings = client.marketplace.listings
        with pytest.raises(TypeError):
            await listings.update(123, prise=12.99)  # ty: ignore[unknown-argument]
        assert respx_mock.calls.call_count == 0

    @pytest.mark.parametrize(
        ("fields", "body"),
        [
            (LISTING_OPTIONAL_FIELDS, LISTING_REQUIRED_BODY | LISTING_OPTIONAL_FIELDS),
            ({"comments": "Halo 8"}, LISTING_REQUIRED_BODY | {"comments": "Halo 8"}),
            (
                {"allow_offers": False, "comments": ""},
                LISTING_REQUIRED_BODY | {"allow_offers": False, "comments": ""},
            ),
            (
                {"weight": "auto", "format_quantity": "auto"},
                LISTING_REQUIRED_BODY | {"weight": "auto", "format_quantity": "auto"},
            ),
        ],
    )
    async def test_create_sends_only_given_fields(
        self, client, respx_mock, fields, body
    ):
        route = respx_mock.post("/marketplace/listings").mock(
            return_value=respx.MockResponse(201, json=make_listing_created())
        )
        await client.marketplace.listings.create(
            release_id=352665, condition="Mint (M)", price=39.99, **fields
        )
        assert json.loads(route.calls[0].request.content) == body

    async def test_create_rejects_a_misspelled_field(self, client, respx_mock):
        listings = client.marketplace.listings
        with pytest.raises(TypeError):
            await listings.create(
                release_id=352665,
                condition="Mint (M)",
                price=39.99,
                coments="Halo 8",  # ty: ignore[unknown-argument]
            )
        assert respx_mock.calls.call_count == 0

    async def test_delete(self, client, respx_mock):
        respx_mock.delete("/marketplace/listings/123").mock(
            return_value=respx.MockResponse(204)
        )
        await client.marketplace.listings.delete(123)

    async def test_delete_error(self, client, respx_mock):
        respx_mock.delete("/marketplace/listings/999").mock(
            return_value=respx.MockResponse(404, json={"message": "Not Found"})
        )
        with pytest.raises(NotFoundError):
            await client.marketplace.listings.delete(999)


class TestMarketplaceOrders:
    def test_get_returns_lazy_no_http(self, client, respx_mock):
        _lazy = client.marketplace.orders.get("1-1")
        assert respx_mock.calls.call_count == 0

    async def test_get_resolves(self, client, respx_mock):
        respx_mock.get("/marketplace/orders/1-1").mock(
            return_value=respx.MockResponse(200, json=make_order())
        )
        result = await client.marketplace.orders.get("1-1")
        assert isinstance(result, Order)
        assert result.id == "1-1"

    async def test_list_orders(self, client, respx_mock):
        respx_mock.get("/marketplace/orders").mock(
            return_value=respx.MockResponse(
                200, json=make_paginated_response("orders", [make_order()])
            )
        )
        results = [item async for item in client.marketplace.orders.list()]
        assert len(results) == 1
        assert isinstance(results[0], Order)

    async def test_list_with_params(self, client, respx_mock):
        route = respx_mock.get("/marketplace/orders").mock(
            return_value=respx.MockResponse(
                200, json=make_paginated_response("orders", [make_order()])
            )
        )
        results = [
            item
            async for item in client.marketplace.orders.list(
                status="New Order", sort="id", sort_order="desc"
            )
        ]
        assert len(results) == 1
        params = route.calls.last.request.url.params
        assert params["status"] == "New Order"
        assert params["sort"] == "id"
        assert params["sort_order"] == "desc"

    async def test_update_order(self, client, respx_mock):
        route = respx_mock.post("/marketplace/orders/1-1").mock(
            return_value=respx.MockResponse(200, json=make_order(status="Shipped"))
        )
        result = await client.marketplace.orders.update("1-1", status="Shipped")
        assert isinstance(result, Order)
        assert result.status == "Shipped"
        assert json.loads(route.calls.last.request.content) == {"status": "Shipped"}
        assert not route.calls.last.request.url.params

    @pytest.mark.parametrize(
        ("fields", "body"),
        [
            (
                {
                    "status": "Shipped",
                    "shipping": 5.0,
                    "tracking": {"number": "1Z999", "carrier": "UPS"},
                },
                {
                    "status": "Shipped",
                    "shipping": 5.0,
                    "tracking": {"number": "1Z999", "carrier": "UPS"},
                },
            ),
            ({"shipping": 5.0}, {"shipping": 5.0}),
            # A falsy value is still a value: only None is left out.
            ({"shipping": 0.0}, {"shipping": 0.0}),
        ],
    )
    async def test_update_sends_only_given_fields(
        self, client, respx_mock, fields, body
    ):
        route = respx_mock.post("/marketplace/orders/1-1").mock(
            return_value=respx.MockResponse(200, json=make_order())
        )
        await client.marketplace.orders.update("1-1", **fields)
        assert json.loads(route.calls[0].request.content) == body

    async def test_update_rejects_a_misspelled_field(self, client, respx_mock):
        orders = client.marketplace.orders
        with pytest.raises(TypeError):
            await orders.update("1-1", statuz="Shipped")  # ty: ignore[unknown-argument]
        assert respx_mock.calls.call_count == 0


class TestOrderMessages:
    def test_messages_accessible_without_http(self, client, respx_mock):
        lazy = client.marketplace.orders.get("1-1")
        _ = lazy.messages
        assert respx_mock.calls.call_count == 0

    async def test_list_messages(self, client, respx_mock):
        respx_mock.get("/marketplace/orders/1-1/messages").mock(
            return_value=respx.MockResponse(
                200, json=make_paginated_response("messages", [make_order_message()])
            )
        )
        lazy = client.marketplace.orders.get("1-1")
        results = [item async for item in lazy.messages.list()]
        assert len(results) == 1
        assert isinstance(results[0], OrderMessage)

    async def test_create_message(self, client, respx_mock):
        route = respx_mock.post("/marketplace/orders/1-1/messages").mock(
            return_value=respx.MockResponse(
                200, json=make_order_message(message="Shipped!")
            )
        )
        lazy = client.marketplace.orders.get("1-1")
        result = await lazy.messages.create(message="Shipped!")
        assert result.message == "Shipped!"
        # `status` is dropped, not sent as null.
        assert json.loads(route.calls.last.request.content) == {"message": "Shipped!"}
        assert not route.calls.last.request.url.params

    async def test_create_message_with_status(self, client, respx_mock):
        route = respx_mock.post("/marketplace/orders/1-1/messages").mock(
            return_value=respx.MockResponse(
                200, json=make_order_message(message="Shipped!")
            )
        )
        lazy = client.marketplace.orders.get("1-1")
        result = await lazy.messages.create(message="Shipped!", status="Shipped")
        assert isinstance(result, OrderMessage)
        assert result.message == "Shipped!"
        assert json.loads(route.calls.last.request.content) == {
            "message": "Shipped!",
            "status": "Shipped",
        }
        assert not route.calls.last.request.url.params


class TestMarketplaceFee:
    async def test_fee_without_currency(self, client, respx_mock):
        respx_mock.get("/marketplace/fee/10.0").mock(
            return_value=respx.MockResponse(200, json=make_fee())
        )
        result = await client.marketplace.fee.get(price=10.0)
        assert isinstance(result, Fee)
        assert result.value == 0.99

    async def test_fee_with_currency(self, client, respx_mock):
        respx_mock.get("/marketplace/fee/10.0/EUR").mock(
            return_value=respx.MockResponse(200, json=make_fee(currency="EUR"))
        )
        result = await client.marketplace.fee.get(price=10.0, currency="EUR")
        assert isinstance(result, Fee)
        assert result.currency == "EUR"

    def test_fee_with_empty_currency_is_rejected(self, client, respx_mock):
        with pytest.raises(ValueError, match="path segment"):
            client.marketplace.fee.get(price=10.0, currency="")  # ty: ignore[invalid-argument-type]
        assert respx_mock.calls.call_count == 0


class TestListingModel:
    async def test_required_fields(self, client, respx_mock):
        respx_mock.get("/marketplace/listings/1").mock(
            return_value=respx.MockResponse(200, json={"id": 1})
        )
        result = await client.marketplace.listings.get(1)
        assert result.status is None

    async def test_extra_allow(self, client, respx_mock):
        respx_mock.get("/marketplace/listings/1").mock(
            return_value=respx.MockResponse(
                200, json={"id": 1, "_unknown_extra_field": "test"}
            )
        )
        result = await client.marketplace.listings.get(1)
        assert result.model_extra["_unknown_extra_field"] == "test"


class TestListingCurrencySelection:
    def test_currency_does_not_fetch_eagerly(self, client, respx_mock):
        _proxy = client.marketplace.listings.get(123, curr_abbr="EUR")
        assert respx_mock.calls.call_count == 0

    async def test_listing_sends_requested_currency(self, client, respx_mock):
        route = respx_mock.get("/marketplace/listings/123").mock(
            return_value=respx.MockResponse(200, json=make_listing())
        )
        await client.marketplace.listings.get(123, curr_abbr="EUR")
        assert route.calls[0].request.url.params["curr_abbr"] == "EUR"

    async def test_listing_without_currency_sends_no_parameter(
        self, client, respx_mock
    ):
        route = respx_mock.get("/marketplace/listings/123").mock(
            return_value=respx.MockResponse(200, json=make_listing())
        )
        await client.marketplace.listings.get(123)
        assert "curr_abbr" not in route.calls[0].request.url.params


class TestOrderFilters:
    async def test_date_range_is_sent_as_supplied(self, client, respx_mock):
        route = respx_mock.get("/marketplace/orders").mock(
            return_value=respx.MockResponse(
                200, json=make_paginated_response("orders", [make_order()])
            )
        )

        page = client.marketplace.orders.list(
            created_after="2019-06-24T20:58:58Z",
            created_before="2020-06-24T20:58:58Z",
        )
        _ = [order async for order in page]

        params = route.calls[0].request.url.params
        assert params["created_after"] == "2019-06-24T20:58:58Z"
        assert params["created_before"] == "2020-06-24T20:58:58Z"

    @pytest.mark.parametrize(
        ("archived", "expected"), [(True, "true"), (False, "false")]
    )
    async def test_both_archive_states_reach_the_api(
        self, client, respx_mock, archived, expected
    ):
        route = respx_mock.get("/marketplace/orders").mock(
            return_value=respx.MockResponse(
                200, json=make_paginated_response("orders", [make_order()])
            )
        )

        _ = [order async for order in client.marketplace.orders.list(archived=archived)]

        assert route.calls[0].request.url.params["archived"] == expected

    async def test_omitting_archived_sends_no_parameter(self, client, respx_mock):
        route = respx_mock.get("/marketplace/orders").mock(
            return_value=respx.MockResponse(
                200, json=make_paginated_response("orders", [make_order()])
            )
        )

        _ = [order async for order in client.marketplace.orders.list()]

        assert "archived" not in route.calls[0].request.url.params


class TestOrderIdPathEncoding:
    """An order id is one path segment: its characters never act as URL syntax."""

    async def test_get_encodes_order_id(self, client, respx_mock):
        route = respx_mock.route().respond(200, json=make_order())
        await client.marketplace.orders.get("1/messages?x#")
        path = route.calls.last.request.url.raw_path
        assert path == b"/marketplace/orders/1%2Fmessages%3Fx%23"

    async def test_update_encodes_order_id(self, client, respx_mock):
        route = respx_mock.route().respond(200, json=make_order())
        await client.marketplace.orders.update("1/messages?x#", status="Shipped")
        path = route.calls.last.request.url.raw_path
        assert path == b"/marketplace/orders/1%2Fmessages%3Fx%23"

    async def test_messages_encode_order_id_once(self, client, respx_mock):
        route = respx_mock.route().respond(
            200, json=make_paginated_response("messages", [])
        )
        messages = client.marketplace.orders.get("1/messages?x#").messages
        _ = [item async for item in messages.list()]
        path = route.calls.last.request.url.raw_path.partition(b"?")[0]
        assert path == b"/marketplace/orders/1%2Fmessages%3Fx%23/messages"

    @pytest.mark.parametrize("order_id", ["", ".", ".."])
    async def test_empty_or_dot_segment_order_id_is_rejected(
        self, client, respx_mock, order_id
    ):
        with pytest.raises(ValueError, match="path segment"):
            client.marketplace.orders.get(order_id)
        with pytest.raises(ValueError, match="path segment"):
            await client.marketplace.orders.update(order_id, status="Shipped")
        assert respx_mock.calls.call_count == 0
