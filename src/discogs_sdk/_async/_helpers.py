"""Helpers that combine endpoint calls for common use cases.

Re-exported by ``discogs_sdk.helpers``; see that module for the terms.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, date, datetime, time
from typing import TYPE_CHECKING, Any

from discogs_sdk._base_client import omit_none
from discogs_sdk._budget import RequestBudget, budget_scope, open_budgets
from discogs_sdk._exceptions import DiscogsError, RequestBudgetExhaustedError
from discogs_sdk._helpers_types import ReleaseBoundary, ReleasesAddedSince

if TYPE_CHECKING:
    from discogs_sdk._async._client import AsyncDiscogs
    from discogs_sdk.models.release import Release

# Search parameters releases_added_since() sets itself: another value would
# change the order the scan relies on, or skip the newest results.
_OWNED_PARAMS = ("sort", "sort_order", "page")


async def releases_added_since(
    client: AsyncDiscogs,
    since: date | datetime,
    *,
    max_requests: int | None = None,
    **search_params: Any,
) -> ReleasesAddedSince:
    """Find the releases matching *search_params* added to Discogs since *since*.

    It follows the rules for helpers in the SDK's design principles:
    https://github.com/jmfontaine/discogs-sdk/blob/main/README.md#design-principles

    Discogs has no date filter, and search results carry no ``date_added``. This
    searches with ``type="release"``, ``sort="date_added"`` and
    ``sort_order="desc"``, newest-added first, one page at a time through
    ``fetch()``. It looks up each result in order with ``client.releases.get()``
    to read its ``date_added``, keeps the releases added at or after *since*,
    and stops at the first one added before it, or when the search offers no
    next page. A page without results does not end the scan while the search
    offers a next page. Every returned release therefore has a verified
    ``date_added``, and nothing added before *since* is returned.

    Completeness rests on an assumption: the search sorts by the same
    ``date_added`` that a release lookup returns, and the order holds across
    pages. A newer release that Discogs sorts after the first older one would go
    unseen. A looked-up ``date_added`` newer than the one before it shows that
    the assumption does not hold, and raises ``DiscogsError``.

    A looked-up release without a ``date_added`` is skipped and does not end the
    scan. A release listed twice, because results shifted between pages, is
    looked up and returned once.

    Cost: one search request per page scanned, plus one lookup per release in
    the window, plus one for the first release before the cutoff, if any; a
    skipped release costs a lookup too. Cache hits cost nothing, so a repeat
    run within the cache TTL is free; retries cost one send each. ``per_page``
    (up to 100) lowers the number of pages.

    Two limits stop the scan early, returning what it found with
    ``complete=False``: *max_requests*, and any request budget of *client*
    enclosing the call (``client.request_budget()``) that refuses a send.

    Args:
        client: The client to send the requests with. Its cache, retry policy
            and ``on_request`` callback apply to every request.
        since: An aware ``datetime``. A ``date`` means the start of that day in
            UTC. A naive ``datetime`` raises ``ValueError``.
        max_requests: Cap on HTTP sends, the unit the rate limit counts, or
            ``None`` (the default) for no cap. Every attempt is a send, retries
            included, and a cache hit costs none. The call never sends more: it
            runs inside a request budget of *max_requests*, nested in any
            enclosing one. The cap is checked before each search page and each
            lookup, and once the sends so far reach it, the scan stops; a retry
            the cap cannot afford is not sent and stops the scan too. Either way
            it returns what it found with ``complete=False``, while a scan whose
            last allowed send ends it is complete. Must be at least 1.
        **search_params: Other search parameters, such as ``artist`` or
            ``format``, passed to ``client.search()``. ``type`` may only be
            ``"release"``; ``sort``, ``sort_order`` and ``page`` belong to the
            scan. These are checked by presence, so passing any of them as
            ``None`` (or ``type=None``) raises too. Other ``None`` values are
            dropped, as ``search()`` does.

    Returns:
        The releases added on or after *since*, newest first, whether the scan
        ran to its end, and, apart from those releases, the ID and
        ``date_added`` of the one that ended it, if any: the first dated one
        added before *since*, reported at no extra cost.

    Raises:
        ValueError: An argument is invalid, before any request is sent.
        TypeError: *since* is neither a ``date`` nor a ``datetime``, or
            *max_requests* is neither ``None`` nor an ``int`` (a ``bool`` such as
            ``True`` raises too), before any request is sent. A value below 1 is
            checked first and raises ``ValueError`` whatever its type, so
            ``False`` and ``0.5`` raise that instead.
        DiscogsError: The search results are not sorted by ``date_added``,
            newest first. Errors from the requests themselves propagate as
            they do from the methods sending them.
    """
    cutoff = _cutoff(since)
    if max_requests is not None and max_requests < 1:
        raise ValueError(f"max_requests must be at least 1, got {max_requests}")
    # Checked on the arguments as passed, before None values are dropped: the
    # helper owns these keys, so even an explicit None is a caller error.
    if "type" in search_params and search_params["type"] != "release":
        raise ValueError(
            "releases_added_since() searches releases only; "
            f"got type={search_params['type']!r}"
        )
    owned = [name for name in _OWNED_PARAMS if name in search_params]
    if owned:
        raise ValueError(
            f"releases_added_since() sets {', '.join(owned)} itself; "
            "remove it from the search parameters"
        )
    params = omit_none(**search_params)
    params.update(type="release", sort="date_added", sort_order="desc")

    found: list[Release] = []
    seen: set[int] = set()
    # The last release with a date_added: under the assumed sort, the oldest yet.
    previous: tuple[Release, datetime] | None = None
    page = 1
    scope: AbstractContextManager[RequestBudget | None] = (
        nullcontext()
        if max_requests is None
        else budget_scope(client._budget_key, max_requests)
    )
    with scope as budget:
        try:
            while True:
                if _spent(budget):
                    return ReleasesAddedSince(found, complete=False)
                result = await client.search(**params, page=page).fetch()
                for item in result.items:
                    if item.id in seen:
                        continue
                    if _spent(budget):
                        return ReleasesAddedSince(found, complete=False)
                    if True:  # ASYNC
                        release = await client.releases.get(item.id)
                    else:
                        # A sync proxy has no public way to return its model.
                        release = client.releases.get(item.id)._resolve()
                    seen.add(item.id)
                    added = release.date_added
                    if added is None:
                        continue
                    if previous is not None and added > previous[1]:
                        raise _unsorted(release, added, *previous)
                    previous = (release, added)
                    if added < cutoff:
                        return ReleasesAddedSince(
                            found,
                            complete=True,
                            boundary=ReleaseBoundary(release.id, added),
                        )
                    found.append(release)
                # An empty page does not end the scan while a next page is offered.
                if not result.urls.get("next"):
                    return ReleasesAddedSince(found, complete=True)
                page += 1
        except RequestBudgetExhaustedError as exc:
            # Only a refusal by one of the budgets over the scan's own requests
            # ends it; another (from an on_request callback using another client,
            # say) is not the scan's to absorb.
            if exc.budget not in open_budgets(client._budget_key):
                raise
            # Nothing past the refused send was seen, so what was found so far is
            # all the scan can vouch for.
            return ReleasesAddedSince(found, complete=False)


def _cutoff(since: date | datetime) -> datetime:
    """*since* as an aware ``datetime``; a ``date`` is midnight UTC."""
    if isinstance(since, datetime):
        if since.utcoffset() is None:
            raise ValueError(
                "since must be timezone-aware; pass a date for midnight UTC"
            )
        return since
    if isinstance(since, date):
        return datetime.combine(since, time.min, tzinfo=UTC)
    raise TypeError(f"since must be a date or datetime, got {type(since).__name__}")


def _spent(budget: RequestBudget | None) -> bool:
    """Whether *budget*, the call's own ``max_requests``, has no send left."""
    return budget is not None and budget.remaining <= 0


def _unsorted(
    release: Release, added: datetime, previous: Release, previous_added: datetime
) -> DiscogsError:
    return DiscogsError(
        f"Search results are not sorted by date_added, newest first: release "
        f"{release.id} (added {added.isoformat()}) comes after release "
        f"{previous.id} (added {previous_added.isoformat()}). "
        "releases_added_since() assumes /database/search sorts by the date_added "
        "a release lookup returns, so it cannot return a trustworthy result."
    )
