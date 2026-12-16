"""Database — browsing releases, artists, masters, labels, and search.

Covers:
  - Release: get, community rating, user rating CRUD, stats,
    price suggestions, marketplace stats
  - Artist: get, list releases with sorting
  - Master: get, list versions with filters
  - Label: get, list releases
  - Search: query with filters, pagination

By default this example only reads. Set DISCOGS_EXAMPLE_WRITES=1 to also run
the rating writes, which rate The Downward Spiral as the user and then remove
that rating. They run only when the user has not rated it: an existing rating
is left as it is.
"""

import os

from discogs_sdk import Discogs, NotFoundError

# The writes below run only when DISCOGS_EXAMPLE_WRITES is "1".
WRITES = os.environ.get("DISCOGS_EXAMPLE_WRITES") == "1"

# Reads DISCOGS_TOKEN from the environment, or pass token="..." explicitly.
client = Discogs()

# ━━ Releases ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Fetch a release.  .get() returns a LazyResource — the HTTP call
# happens when you first access an attribute.
release = client.releases.get(352665)  # The Downward Spiral
print(f"{release.title} ({release.year})")
print(f"Artists: {[a.name for a in release.artists or []]}")

# Community rating.
community = client.releases.get(352665).rating.get()
print(f"Average: {community.rating.average}, Count: {community.rating.count}")

# Your personal rating (requires auth).
my_rating = client.releases.get(352665).rating.get(username="your_username")
print(f"My rating: {my_rating.rating}")

# Ratings run from 1 to 5, so a rating of 1 or more is one you gave: the writes
# below run only without one, so they never replace or remove your own.
if not WRITES:
    print("Skipping the rating writes: set DISCOGS_EXAMPLE_WRITES=1 to enable them.")
elif my_rating.rating:
    print(f"You rated this release {my_rating.rating}; leaving that rating as it is.")
else:
    print("Writing: rating The Downward Spiral 5, then removing that rating.")
    # Set your rating (1-5).
    client.releases.get(352665).rating.update(username="your_username", rating=5)

    # Remove your rating.
    client.releases.get(352665).rating.delete(username="your_username")

# Discogs can omit either count, even on an authenticated request.
stats = release.stats.get()
have = stats.num_have
want = stats.num_want
print(
    f"Have: {have if have is not None else 'unavailable'}, "
    f"Want: {want if want is not None else 'unavailable'}"
)

# Price suggestions require seller settings. Discogs may have prices for
# only some conditions, or none at all.
try:
    prices = release.price_suggestions.get().conditions
except NotFoundError as exc:
    if exc.response_body != {
        "message": "You must fill out your seller settings first."
    }:
        raise
    print("Skipping price suggestions: fill out your seller settings first.")
else:
    if not prices:
        print("No price suggestions for this release.")
    for condition, price in prices.items():
        print(f"  {condition}: {price.currency} {price.value}")

# Marketplace stats for a release.
market = client.releases.get(352665).marketplace_stats.get()
print(f"Lowest: {market.lowest_price}, For sale: {market.num_for_sale}")


# ━━ Artists ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

artist = client.artists.get(3857)  # Nine Inch Nails
print(f"{artist.name}: {(artist.profile or '')[:80]}...")

# List an artist's releases with sorting.
# Sorts: "year", "title", "format".  Orders: "asc", "desc".
for rel in artist.releases.list(sort="year", sort_order="desc"):
    print(f"  {rel.title} ({rel.year}) [{rel.type}]")


# ━━ Masters ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

master = client.masters.get(3719)  # The Downward Spiral (master)
print(f"{master.title} ({master.year})")

# List all versions of a master, with optional filters.
for version in master.versions.list(
    format="Vinyl",
    country="US",
    sort="released",
    sort_order="asc",
):
    print(f"  {version.title} [{version.format}] - {version.country}")


# ━━ Labels ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

label = client.labels.get(647)  # Nothing Records
print(f"{label.name}")

# List releases on a label (paginated).
for rel in label.releases.list():
    print(f"  {rel.title} by {rel.artist}")


# ━━ Search ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Basic text search.
for result in client.search(query="Pretty Hate Machine"):
    print(f"  [{result.type}] {result.title}")

# Filtered search — combine any Discogs search parameters.
for result in client.search(
    query="Nine Inch Nails",
    type="release",
    year="1994",
    format="CD",
    country="US",
):
    print(f"  {result.title} ({result.year})")

# Search returns a paginated iterator.  The SDK fetches the next page
# automatically when you exhaust the current one.

# Release the client's connections.
client.close()
