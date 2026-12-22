"""A ``date_added`` release search and its release lookups, for ``releases_added_since()``."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import respx

from discogs_sdk import RequestEvent
from tests.conftest import (
    BASE_URL,
    make_paginated_response,
    make_release,
    make_search_result,
)

CUTOFF = datetime(2026, 10, 1, tzinfo=UTC)


def added(days: float) -> str:
    """``date_added`` as Discogs sends it, *days* after the cutoff."""
    return (CUTOFF + timedelta(days=days)).isoformat()


# Two pages, newest first; release 6 is the first one added before the cutoff.
TWO_PAGES = [
    [(1, added(5)), (2, added(4)), (3, added(3))],
    [(4, added(2)), (5, added(0)), (6, added(-1)), (7, added(-2))],
]


class ReleaseSearchServer:
    """A mocked /database/search and /releases/{id}, answering by page and id."""

    def __init__(
        self,
        router: respx.MockRouter,
        pages: Sequence[Sequence[tuple[int, str | None]]],
        *,
        failures: dict[int, int] | None = None,
    ) -> None:
        self.pages = pages
        self.dates = {rid: date for page in pages for rid, date in page}
        # Release id -> how many 503s to answer before the 200.
        self.failures = dict(failures or {})
        self.search = router.get("/database/search").mock(side_effect=self._search)
        # The strict router fails a route that is never called, and an empty
        # search needs no lookup.
        if self.dates:
            self.lookup = router.get(path__regex=r"^/releases/(?P<rid>\d+)$").mock(
                side_effect=self._lookup
            )

    def _search(self, request):
        page = int(request.url.params["page"])
        items = self.pages[page - 1] if page <= len(self.pages) else []
        body = make_paginated_response(
            "results",
            [make_search_result(id=rid) for rid, _ in items],
            page=page,
            pages=len(self.pages),
            next_url=(
                f"{BASE_URL}/database/search?page={page + 1}"
                if page < len(self.pages)
                else None
            ),
        )
        return respx.MockResponse(200, json=body)

    def _lookup(self, request, rid):
        rid = int(rid)
        if self.failures.get(rid):
            self.failures[rid] -= 1
            return respx.MockResponse(503)
        body = make_release(id=rid)
        if self.dates[rid] is not None:
            body["date_added"] = self.dates[rid]
        return respx.MockResponse(200, json=body)

    def looked_up(self) -> list[int]:
        return [
            int(call.request.url.path.rsplit("/", 1)[1]) for call in self.lookup.calls
        ]


def network_sends(events: list[RequestEvent]) -> int:
    """How many requests *events* sent over the network, retries included."""
    return sum(e.attempts for e in events if e.source == "network")
