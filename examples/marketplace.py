"""Marketplace — listings, orders, fees, and inventory.

Covers:
  - Listings: get, create, update, delete
  - Orders: get, list with filters, update status
  - Order messages: list, create
  - Fee lookup
  - User inventory browsing

Writes and orders need a personal token or OAuth.

By default this example only reads. Set DISCOGS_EXAMPLE_WRITES=1 to also run
the writes, which change the account the token belongs to: each one says what
it changes before it runs. The listing is created as a draft, not put up for
sale, and is deleted afterwards; order updates and messages reach the buyer and
cannot be undone.
"""

import os

from discogs_sdk import Discogs

# The writes below run only when DISCOGS_EXAMPLE_WRITES is "1".
WRITES = os.environ.get("DISCOGS_EXAMPLE_WRITES") == "1"
WRITES_OFF = "Skipping {}: set DISCOGS_EXAMPLE_WRITES=1 to enable the writes."

# Reads DISCOGS_TOKEN, or DISCOGS_CONSUMER_KEY, DISCOGS_CONSUMER_SECRET,
# DISCOGS_ACCESS_TOKEN and DISCOGS_ACCESS_TOKEN_SECRET, from the environment.
# You can also pass them explicitly as constructor arguments.
client = Discogs()

# ━━ Listings ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Get an existing listing.
listing = client.marketplace.listings.get(123456789)
if listing.release and listing.price:
    print(
        f"{listing.release.description} — "
        f"${listing.price.value} {listing.price.currency}"
    )

if WRITES:
    print(
        "Writing: creating a draft listing of The Downward Spiral, editing it, "
        "then deleting it."
    )
    # Create a new listing as a draft, so it is not put up for sale.  The
    # response identifies the new listing only; it is not a full Listing.
    new_listing = client.marketplace.listings.create(
        release_id=352665,
        condition="Very Good Plus (VG+)",
        price=25.00,
        status="Draft",
    )
    try:
        print(f"Created draft listing #{new_listing.listing_id}")
        # Update a listing.  The API reference requires release_id, condition,
        # price and status on an edit, and status defaults to "For Sale": pass
        # all four, with status="Draft" to keep the listing a draft.
        client.marketplace.listings.update(
            new_listing.listing_id,
            release_id=352665,
            condition="Near Mint (NM or M-)",
            price=22.50,
            status="Draft",
        )
    finally:
        # Delete a listing.  Runs even if the edit failed; if the delete itself
        # fails, find the draft in your inventory by the listing id above.
        client.marketplace.listings.delete(new_listing.listing_id)
else:
    print(WRITES_OFF.format("creating, editing and deleting a draft listing"))


# ━━ Orders ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Get a specific order.
order = client.marketplace.orders.get("12345-1")
print(f"Order {order.id}: {order.status}")

# List orders with filters.
# Statuses: "New Order", "Buyer Contacted", "Invoice Sent", "Payment Pending",
#           "Payment Received", "Shipped", "Cancelled"
# Sorts: "id", "buyer", "created", "status", "last_activity"
for order in client.marketplace.orders.list(
    status="Payment Received",
    sort="created",
    sort_order="desc",
):
    print(f"  Order {order.id}: {order.status}")

if WRITES:
    print(
        "Writing: marking order 12345-1 Shipped and invoicing 5.00 shipping on "
        "order 12345-2.  Both reach the buyer and cannot be undone."
    )
    # Update order status.  The new status must appear in the order's
    # next_status list.
    updated = client.marketplace.orders.update("12345-1", status="Shipped")
    print(f"Order now: {updated.status}")

    # Changing the shipping amount is a separate request: it invoices the buyer
    # and moves the order to "Invoice Sent" by itself, which is why Discogs
    # rejects setting shipping and status together.  It is only allowed while
    # the order is not cancelled, Payment Received or Shipped.
    invoiced = client.marketplace.orders.update("12345-2", shipping=5.00)
    print(f"Order now: {invoiced.status}")  # Invoice Sent
else:
    print(WRITES_OFF.format("the order updates"))


# ━━ Order messages ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# List messages on an order.
# .get() returns a LazyResource; .messages is a sub-resource accessor
# (no HTTP).  .list() returns a paginated iterator.
for msg in client.marketplace.orders.get("12345-1").messages.list():
    print(f"  [{msg.timestamp}] {msg.message}")

if WRITES:
    print(
        "Writing: messaging the buyer of order 12345-1 and marking it Shipped.  "
        "The message cannot be taken back."
    )
    # Send a message (optionally with a status change).
    client.marketplace.orders.get("12345-1").messages.create(
        message="Your order has shipped! Tracking: 1Z999AA10123456784",
        status="Shipped",
    )
else:
    print(WRITES_OFF.format("messaging the buyer"))


# ━━ Fees ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Look up the Discogs fee for a given price.
fee = client.marketplace.fee.get(price=25.00)
print(f"Fee: {fee.value} {fee.currency}")

# With a specific currency.
fee = client.marketplace.fee.get(price=25.00, currency="EUR")
print(f"Fee: {fee.value} {fee.currency}")


# ━━ User inventory ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Browse another user's inventory (marketplace listings).
# This is a sub-resource of users, not marketplace.
user = client.users.get("seller_username")
for listing in user.inventory.list(sort="price", sort_order="asc"):
    if listing.price:
        print(f"  {listing.id}: ${listing.price.value}")

# Filter by status.
for listing in user.inventory.list(status="For Sale"):
    print(f"  {listing.id}")

# Release the client's connections.
client.close()
