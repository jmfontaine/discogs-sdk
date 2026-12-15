"""Integration tests for wantlist CRUD.

Uses a single release and cleans up after itself. The want is tagged with
``WANT_MARKER`` so a run killed before its cleanup does not block the next one:
an entry carrying the tag is this suite's own debris and is reused, while an
untagged entry belongs to the account owner and is left alone. The one gap is a
run that dies between the create and the tagging update; that entry stays
untagged, and the next run skips this test rather than touch it.

Not finding the release in the scan before the create proves it absent only
when that scan saw every want: a listing still catching up after a write can
count a want it does not show. So the test writes only when the distinct wants
listed match the count every page reported; a missing or differing count skips
it, or fails it on GitHub Actions, before any write. Finding its own tagged want
needs no such check, so that scan stops there.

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


class TestWantlistCRUD:
    """Create/list/delete cycle for a want this test owns."""

    def test_add_list_delete(self, client, username):
        wantlist = client.users.get(username).wantlist
        reads = 0  # wantlist GETs, counted from the pages each listing fetched

        scan = wantlist.list(per_page=FULL_PAGE)
        existing: Want | None = None
        others: set[int] = set()  # distinct wants listed before ours, if any
        # Each (page number, want count) a page reported. Iteration skips an
        # empty page without yielding, so a number missing here went unseen.
        reported: list[tuple[int | None, int | None]] = []
        for want in scan:
            if (scan.page, scan.total_items) not in reported:
                reported.append((scan.page, scan.total_items))
            if want.id == CRUD_RELEASE_ID:
                existing = want
                break
            others.add(want.id)
        if (scan.page, scan.total_items) not in reported:
            reported.append((scan.page, scan.total_items))
        reads += scan.page or 1
        before = scan.total_items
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
        # show, and that want may be the owner's. So the scan must have seen
        # every page up to the last one, fetched or announced, each counting
        # exactly the wants listed.
        last_page = max(scan.page or 0, scan.total_pages or 0)
        if existing is None and (
            {page for page, _ in reported} != set(range(1, last_page + 1))
            or {count for _, count in reported} != {len(others)}
        ):
            shown = ", ".join(f"page {page}: {count}" for page, count in reported)
            unavailable(
                f"The wantlist scan listed {len(others)} distinct wants, but its "
                f"pages reported counts of {shown}, of {scan.total_pages} pages, "
                f"so release {CRUD_RELEASE_ID} may be wanted already; refusing to "
                "write"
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
