"""Integration tests for wantlist CRUD.

Uses a single release and cleans up after itself. The want is tagged with
``WANT_MARKER`` so a run killed before its cleanup does not block the next one:
an entry carrying the tag is this suite's own debris and is reused, while an
untagged entry belongs to the account owner and is left alone. The one gap is a
run that dies between the create and the tagging update; that entry stays
untagged, and the next run skips this test rather than touch it.

Not finding the release in the scan before the create proves it absent only
when that scan saw every want: a listing still catching up after a write can
count a want it does not show. So that scan fetches one page at a time, checks
each against the first, and the test writes only when the distinct wants listed
match the count; anything else skips it, or fails it on GitHub Actions, before
any write. Finding its own tagged want needs no such check, so that scan stops
there.

The wantlist has no read for a single want, so finding one means scanning the
listing. The test scans once before the create, then polls with one request per
attempt until the count rises, and scans again to confirm. The count can rise
before the listing shows the want, so a scan that misses it is repeated on the
next attempt, as long as the rescan, sized by the count the last scan reported,
fits the budget: with ``n`` wants after the create, at most
``2 * ceil(n / 100) + 6`` reads (48 for 2,001 wants), plus the create, the
tagging update and the delete. A wantlist that fits in one page can rescan on
every attempt, a larger one fewer times, and one of 2,001 wants not at all.
"""

import math

import pytest

from discogs_sdk.models.wantlist import Want
from tests.integration.conftest import (
    CRUD_RELEASE_ID,
    WANT_MARKER,
    eventually,
    unavailable,
)

pytestmark = pytest.mark.integration

# The largest page Discogs serves.
FULL_PAGE = 100
# Attempts eventually() makes before giving up.
ATTEMPTS = 6


def find_want(wantlist) -> tuple[Want | None, int | None, int, str | None]:
    """Look for ``CRUD_RELEASE_ID`` in the wantlist, one page at a time.

    Returns the want if listed, the count (page 1's, or that of the page
    listing the want when it reports one), the pages fetched,
    and, when the want is not listed, why the scan cannot prove it absent
    (``None`` when it can). Each page is fetched on its own, so an empty one
    shows its count too, where iteration would skip it. A page's wants are
    searched first: finding the want needs no proof. Then the page must carry
    its own number and page 1's size, count and page total, list no more wants
    than its size, and link onward only if pages follow; the scan stops at the
    first that does not.
    """
    first = wantlist.list(page=1, per_page=FULL_PAGE).fetch()
    count, size = first.total_items, first.per_page
    expected = (size, count, first.total_pages)
    others: set[int] = set()  # distinct wants listed, ours excluded
    number, page = 1, first
    while True:
        for want in page.items:
            if want.id == CRUD_RELEASE_ID:
                # The count on the page that lists it is the latest one.
                latest = count if page.total_items is None else page.total_items
                return want, latest, number, None
            others.add(want.id)
        if count is None or size is None or size <= 0:
            reason = f"page 1 reported {count} wants, {size} per page"
            return None, count, number, reason
        pages = math.ceil(count / size)
        # An empty wantlist may report one page or none.
        if first.total_pages not in (pages, max(pages, 1)):
            reason = (
                f"page 1 reported {first.total_pages} pages for {count} wants, "
                f"{size} per page"
            )
            return None, count, number, reason
        links_on = bool(page.urls.get("next"))
        if (
            (page.page, page.per_page, page.total_items, page.total_pages)
            != (number, *expected)
            or len(page.items) > size
            or links_on != (number < pages)
        ):
            reason = (
                f"page {number} reported page {page.page}, {page.per_page} per "
                f"page, {page.total_items} wants and {page.total_pages} pages "
                f"{'with' if links_on else 'without'} a next link and listed "
                f"{len(page.items)} wants, where page 1 reported {size} per "
                f"page, {count} wants and {first.total_pages} pages"
            )
            return None, count, number, reason
        if number >= pages:
            break
        number += 1
        page = wantlist.list(page=number, per_page=FULL_PAGE).fetch()
    if len(others) != count:
        reason = f"it listed {len(others)} distinct wants against a count of {count}"
        return None, count, number, reason
    return None, count, number, None


class TestWantlistCRUD:
    """Create/list/delete cycle for a want this test owns."""

    def test_add_list_delete(self, client, username):
        wantlist = client.users.get(username).wantlist
        # wantlist GETs, counted from the pages each listing fetched
        existing, before, reads, incomplete = find_want(wantlist)
        # A want the owner added carries their own notes and rating. Adding it
        # again would overwrite them, so leave it untouched. A tagged one is
        # debris from a killed run, and the create below simply overwrites it.
        if existing is not None and existing.notes != WANT_MARKER:
            unavailable(
                f"Release {CRUD_RELEASE_ID} is in the wantlist without this suite's "
                "tag, so it belongs to the account owner; refusing to modify it"
            )
        if before is None:
            unavailable(
                "The wantlist listing carried no item count, so neither the scan "
                "nor the reads can be checked; refusing to write"
            )
        # Not finding the want proves it absent only if the scan saw every want:
        # a listing still catching up after a write can count a want it does not
        # show, and that want may be the owner's.
        if incomplete is not None:
            unavailable(
                f"The wantlist scan cannot show release {CRUD_RELEASE_ID} absent: "
                f"{incomplete}; refusing to write"
            )
        # Overwriting the debris leaves the count where it was.
        expected = before if existing is not None else before + 1
        scan_cost = math.ceil(expected / FULL_PAGE)
        budget = 2 * scan_cost + ATTEMPTS
        attempts = 0
        counted = False  # the count has reached `expected`
        listed: list[int] = []  # what the last scan showed, ours excluded
        listed_total: int | None = None

        def last_listing() -> str:
            if not counted:
                return f"the count never reached {expected}"
            shown = ", ".join(str(want_id) for want_id in listed[:10])
            if len(listed) > 10:
                shown += f" and {len(listed) - 10} more"
            return (
                f"the count reached {expected}, but the last listing counted "
                f"{listed_total} wants and showed {shown or 'none'}"
            )

        def visible() -> bool:
            nonlocal reads, attempts, counted, listed_total
            attempts += 1
            if not counted:
                # Page 1 of size 1 carries the total: while the write lags, an
                # attempt costs one request instead of a scan.
                probe = wantlist.list(per_page=1)
                next(probe, None)
                reads += 1
                if probe.total_items is None or probe.total_items < expected:
                    return False
                counted = True
            scan = wantlist.list(per_page=FULL_PAGE)
            listed.clear()
            found = False
            for want in scan:
                if want.id == CRUD_RELEASE_ID:
                    found = True
                    break
                listed.append(want.id)
            reads += scan.page or 1
            listed_total = scan.total_items
            # Size the next scan by what this one reported: a want added by
            # someone else adds a page the pre-create count did not foresee.
            next_scan = max(scan_cost, math.ceil((listed_total or 0) / FULL_PAGE))
            if not found and attempts < ATTEMPTS and reads + next_scan > budget:
                # The delete in `finally` still runs.
                pytest.fail(
                    f"Release {CRUD_RELEASE_ID} is not listed yet and another "
                    f"scan would exceed the budget of {budget} reads; "
                    f"{last_listing()}"
                )
            return found

        want = wantlist.create(release_id=CRUD_RELEASE_ID)

        try:
            # `notes` on the create (PUT) is accepted and dropped by Discogs;
            # only the update (POST) stores it, so the tag needs its own call.
            tagged = wantlist.update(CRUD_RELEASE_ID, notes=WANT_MARKER)
            assert isinstance(want, Want)
            assert want.id == CRUD_RELEASE_ID
            assert tagged.notes == WANT_MARKER
            # The write has been observed to lag behind the next read, and the
            # listing to lag behind the count.
            assert eventually(visible, attempts=ATTEMPTS), (
                f"Release {CRUD_RELEASE_ID} never showed up in the wantlist "
                f"after being added; {last_listing()}"
            )
            assert reads <= budget, (
                f"{reads} wantlist reads for {expected} wants, over the budget of "
                f"{budget}; did something else write to the wantlist mid-run?"
            )
        finally:
            # Remove only the entry this test added.
            wantlist.delete(CRUD_RELEASE_ID)
