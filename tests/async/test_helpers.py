"""releases_added_since() scans the date_added search sort and verifies each date (#192)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
import respx

from discogs_sdk import (
    AsyncDiscogs,
    DiscogsAPIError,
    DiscogsError,
    RequestBudget,
    RequestBudgetExhaustedError,
    RequestEvent,
)
from discogs_sdk.helpers import ReleaseBoundary
from discogs_sdk.helpers import async_releases_added_since as releases_added_since
from tests.conftest import (
    BASE_URL,
    make_paginated_response,
    make_release,
    make_search_result,
    mock_router,
)

CUTOFF = datetime(2026, 10, 1, tzinfo=UTC)


def _added(days: float) -> str:
    """``date_added`` as Discogs sends it, *days* after the cutoff."""
    return (CUTOFF + timedelta(days=days)).isoformat()


# Two pages, newest first; release 6 is the first one added before the cutoff.
TWO_PAGES = [
    [(1, _added(5)), (2, _added(4)), (3, _added(3))],
    [(4, _added(2)), (5, _added(0)), (6, _added(-1)), (7, _added(-2))],
]


class _Discogs:
    """A mocked /database/search and /releases/{id}, answering by page and id."""

    def __init__(
        self,
        router: respx.MockRouter,
        pages: Sequence[Sequence[tuple[int, str | None]]],
        *,
        failures: dict[int, int] | None = None,
    ) -> None:
        self.pages = pages
        self.dates = {rid: added for page in pages for rid, added in page}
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


def _sends(events: list[RequestEvent]) -> int:
    return sum(e.attempts for e in events if e.source == "network")


@pytest.fixture
def events() -> list[RequestEvent]:
    return []


@pytest.fixture
def no_retry_client(respx_mock, events):
    return AsyncDiscogs(token="test-token", max_retries=0, on_request=events.append)


class TestScan:
    async def test_returns_the_window_newest_first_at_the_documented_cost(
        self, no_retry_client, respx_mock, events
    ):
        api = _Discogs(respx_mock, TWO_PAGES)

        result = await releases_added_since(
            no_retry_client, CUTOFF, artist="Nine Inch Nails"
        )

        assert [r.id for r in result.releases] == [1, 2, 3, 4, 5]
        assert [r.date_added for r in result.releases] == [
            datetime.fromisoformat(_added(d)) for d in (5, 4, 3, 2, 0)
        ]
        assert result.complete is True
        # Two pages, five releases in the window, plus the one that ends the scan.
        assert _sends(events) == 2 + 5 + 1
        assert api.looked_up() == [1, 2, 3, 4, 5, 6]
        params = api.search.calls.last.request.url.params
        assert params["type"] == "release"
        assert params["sort"] == "date_added"
        assert params["sort_order"] == "desc"
        assert params["artist"] == "Nine Inch Nails"

    async def test_a_date_means_the_start_of_that_day_in_utc(
        self, no_retry_client, respx_mock
    ):
        _Discogs(
            respx_mock,
            [[(1, "2026-10-01T00:00:00+00:00"), (2, "2026-09-30T23:59:59+00:00")]],
        )

        result = await releases_added_since(no_retry_client, date(2026, 10, 1))

        assert [r.id for r in result.releases] == [1]
        assert result.complete is True

    async def test_a_release_without_date_added_is_skipped(
        self, no_retry_client, respx_mock
    ):
        api = _Discogs(respx_mock, [[(1, _added(2)), (2, None), (3, _added(1))]])

        result = await releases_added_since(no_retry_client, CUTOFF)

        assert [r.id for r in result.releases] == [1, 3]
        assert result.complete is True
        assert api.looked_up() == [1, 2, 3]

    async def test_a_release_repeated_across_pages_is_returned_once(
        self, no_retry_client, respx_mock
    ):
        api = _Discogs(
            respx_mock,
            [[(1, _added(3)), (2, _added(2))], [(2, _added(2)), (3, _added(1))]],
        )

        result = await releases_added_since(no_retry_client, CUTOFF)

        assert [r.id for r in result.releases] == [1, 2, 3]
        assert api.looked_up() == [1, 2, 3]

    async def test_no_results_is_empty_and_complete_after_one_request(
        self, no_retry_client, respx_mock, events
    ):
        _Discogs(respx_mock, [[]])

        result = await releases_added_since(no_retry_client, CUTOFF)

        assert result.releases == []
        assert result.complete is True
        assert _sends(events) == 1

    async def test_an_empty_page_with_a_next_page_does_not_end_the_scan(
        self, no_retry_client, respx_mock, events
    ):
        api = _Discogs(respx_mock, [[], [(1, _added(1)), (2, _added(-1))]])

        result = await releases_added_since(no_retry_client, CUTOFF)

        assert [r.id for r in result.releases] == [1]
        assert result.complete is True
        assert api.search.call_count == 2
        assert _sends(events) == 2 + 2


class TestCap:
    # Mid-page (before the lookup of release 3) and at the page boundary.
    @pytest.mark.parametrize(("max_requests", "found"), [(3, [1, 2]), (4, [1, 2, 3])])
    async def test_a_cap_reached_mid_window_returns_what_was_found(
        self, no_retry_client, respx_mock, events, max_requests, found
    ):
        api = _Discogs(respx_mock, TWO_PAGES)

        result = await releases_added_since(
            no_retry_client, CUTOFF, max_requests=max_requests
        )

        assert [r.id for r in result.releases] == found
        assert result.complete is False
        assert _sends(events) == max_requests
        assert api.search.call_count == 1

    async def test_a_cap_reached_on_an_empty_page_skips_the_next_page(self, events):
        # The release on page 2 is never looked up, so its route goes uncalled.
        with mock_router(assert_all_called=False) as router:
            api = _Discogs(router, [[], [(1, _added(1))]])
            client = AsyncDiscogs(
                token="test-token", max_retries=0, on_request=events.append
            )

            result = await releases_added_since(client, CUTOFF, max_requests=1)

        assert result.releases == []
        assert result.complete is False
        assert _sends(events) == 1
        assert api.search.call_count == 1
        assert api.lookup.call_count == 0

    async def test_a_retry_the_cap_cannot_afford_stops_the_scan(
        self, respx_mock, events
    ):
        client = AsyncDiscogs(
            token="test-token", max_retries=3, on_request=events.append
        )
        api = _Discogs(respx_mock, TWO_PAGES, failures={2: 1})

        with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await releases_added_since(client, CUTOFF, max_requests=3)

        # The search, release 1, then release 2 answers 503 and its retry is refused.
        assert [r.id for r in result.releases] == [1]
        assert result.complete is False
        assert _sends(events) == 3
        assert api.looked_up() == [1, 2]
        sleep.assert_not_called()
        lookup_2 = next(e for e in events if e.url.endswith("/releases/2"))
        assert (lookup_2.attempts, lookup_2.error) == (1, "RequestBudgetExhaustedError")

    @pytest.mark.parametrize(
        ("failures", "max_requests"),
        [({}, 3), ({2: 1}, 4)],
        ids=["no-retry", "retried"],
    )
    async def test_a_scan_ending_on_its_last_allowed_send_is_complete(
        self, respx_mock, events, failures, max_requests
    ):
        client = AsyncDiscogs(
            token="test-token", max_retries=3, on_request=events.append
        )
        _Discogs(respx_mock, [[(1, _added(1)), (2, _added(-1))]], failures=failures)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            result = await releases_added_since(
                client, CUTOFF, max_requests=max_requests
            )

        assert [r.id for r in result.releases] == [1]
        assert result.complete is True
        assert _sends(events) == max_requests

    @pytest.mark.parametrize("max_requests", [None, 10])
    async def test_an_enclosing_budget_stops_the_scan(
        self, respx_mock, events, max_requests
    ):
        client = AsyncDiscogs(
            token="test-token", max_retries=3, on_request=events.append
        )
        _Discogs(respx_mock, TWO_PAGES, failures={2: 1})

        with patch("asyncio.sleep", new_callable=AsyncMock):
            async with client.request_budget(3) as budget:
                result = await releases_added_since(
                    client, CUTOFF, max_requests=max_requests
                )

        assert [r.id for r in result.releases] == [1]
        assert result.complete is False
        assert _sends(events) == budget.used == 3

    async def test_a_refusal_from_another_budget_propagates(self, respx_mock):
        # Raised by the callback after the search spends the last allowed send,
        # as a callback sending with another client would.
        foreign = RequestBudgetExhaustedError(
            "GET",
            f"{BASE_URL}/releases/1",
            attempts=0,
            limit=0,
            budget=RequestBudget(0),
        )

        def callback(event: RequestEvent) -> None:
            raise foreign

        client = AsyncDiscogs(token="test-token", max_retries=0, on_request=callback)
        _Discogs(respx_mock, [[]])

        with pytest.raises(RequestBudgetExhaustedError) as exc_info:
            await releases_added_since(client, CUTOFF, max_requests=1)

        assert exc_info.value is foreign

    async def test_a_redirected_search_raises_within_the_cap(self, events):
        with mock_router(assert_all_called=False) as router:
            search = router.get("/database/search").respond(
                302, headers={"Location": "/moved/search"}
            )
            target = router.get("/moved/search").respond(
                200, json=make_paginated_response("results", [])
            )
            # The injected client follows redirects; the SDK must not.
            async with httpx2.AsyncClient(follow_redirects=True) as custom:
                client = AsyncDiscogs(
                    token="test-token",
                    max_retries=0,
                    http_client=custom,
                    on_request=events.append,
                )
                with pytest.raises(DiscogsAPIError) as exc_info:
                    await releases_added_since(client, CUTOFF, max_requests=1)

        assert exc_info.value.status_code == 302
        assert search.call_count == 1
        assert target.call_count == 0
        assert [(e.status_code, e.attempts) for e in events] == [(302, 1)]

    async def test_cache_hits_cost_nothing(self, respx_mock):
        events: list[RequestEvent] = []
        client = AsyncDiscogs(
            token="test-token", max_retries=0, cache=True, on_request=events.append
        )
        _Discogs(respx_mock, TWO_PAGES)
        first = await releases_added_since(client, CUTOFF)
        events.clear()

        again = await releases_added_since(client, CUTOFF, max_requests=1)

        assert again == first
        assert again.complete is True
        assert _sends(events) == 0
        await client.close()


class TestBoundary:
    async def test_an_older_first_hit_is_the_boundary_and_ends_the_scan(
        self, no_retry_client, respx_mock, events
    ):
        api = _Discogs(respx_mock, [[(1, _added(-1)), (2, _added(-2))]])

        result = await releases_added_since(no_retry_client, CUTOFF)

        assert result.releases == []
        assert result.complete is True
        assert result.boundary == ReleaseBoundary(
            id=1, date_added=datetime.fromisoformat(_added(-1))
        )
        assert api.looked_up() == [1]
        assert _sends(events) == 2

    async def test_an_exact_cutoff_match_and_an_undated_release_do_not_set_it(
        self, no_retry_client, respx_mock
    ):
        api = _Discogs(
            respx_mock,
            [[(1, _added(0)), (2, None), (3, _added(-1)), (4, _added(-2))]],
        )

        result = await releases_added_since(no_retry_client, CUTOFF)

        assert [r.id for r in result.releases] == [1]
        assert result.boundary == ReleaseBoundary(
            id=3, date_added=datetime.fromisoformat(_added(-1))
        )
        assert result.complete is True
        assert api.looked_up() == [1, 2, 3]

    @pytest.mark.parametrize(
        "pages", [[[(1, _added(1))]], [[(1, _added(1))], []]], ids=["last", "empty"]
    )
    async def test_running_out_of_pages_leaves_it_absent(
        self, no_retry_client, respx_mock, pages
    ):
        _Discogs(respx_mock, pages)

        result = await releases_added_since(no_retry_client, CUTOFF)

        assert [r.id for r in result.releases] == [1]
        assert result.complete is True
        assert result.boundary is None

    async def test_a_budget_stop_before_it_leaves_it_absent(
        self, no_retry_client, respx_mock
    ):
        _Discogs(respx_mock, TWO_PAGES)

        result = await releases_added_since(no_retry_client, CUTOFF, max_requests=7)

        assert [r.id for r in result.releases] == [1, 2, 3, 4, 5]
        assert result.complete is False
        assert result.boundary is None

    async def test_a_cached_scan_reports_it_without_a_request(self, respx_mock):
        events: list[RequestEvent] = []
        client = AsyncDiscogs(
            token="test-token", max_retries=0, cache=True, on_request=events.append
        )
        api = _Discogs(respx_mock, TWO_PAGES)
        first = await releases_added_since(client, CUTOFF)
        events.clear()

        again = await releases_added_since(client, CUTOFF)

        assert again.boundary == first.boundary
        assert again.boundary is not None
        assert again.boundary.id == 6
        assert _sends(events) == 0
        assert [e.source for e in events] == ["cache"] * 8
        assert api.looked_up() == [1, 2, 3, 4, 5, 6]
        await client.close()


class TestSortCheck:
    async def test_relevance_order_raises(self, no_retry_client, respx_mock):
        _Discogs(respx_mock, [[(1, _added(2)), (2, _added(3)), (3, _added(1))]])

        with pytest.raises(DiscogsError, match="not sorted by date_added"):
            await releases_added_since(no_retry_client, CUTOFF)

    async def test_an_unsampled_inversion_goes_unnoticed(
        self, no_retry_client, respx_mock
    ):
        # Release 3 is newer than the cutoff but sorted after release 2, which is
        # older: the scan stops at release 2 and never sees it. This pins the
        # documented limitation, not a desired outcome.
        api = _Discogs(respx_mock, [[(1, _added(2)), (2, _added(-1)), (3, _added(1))]])

        result = await releases_added_since(no_retry_client, CUTOFF)

        assert [r.id for r in result.releases] == [1]
        assert result.complete is True
        assert api.looked_up() == [1, 2]


class TestArguments:
    @pytest.mark.parametrize(
        "params",
        [
            {"type": "artist"},
            {"sort": "year"},
            {"sort_order": "asc"},
            {"page": 2},
            # Rejected by presence: None is not "release", nor the helper's sort.
            {"type": None},
            {"sort": None},
            {"sort_order": None},
            {"page": None},
        ],
    )
    async def test_owned_search_params_raise_before_any_request(
        self, no_retry_client, respx_mock, params
    ):
        with pytest.raises(ValueError, match=next(iter(params))):
            await releases_added_since(no_retry_client, CUTOFF, **params)

        assert not respx_mock.calls

    async def test_type_release_is_accepted(self, no_retry_client, respx_mock):
        _Discogs(respx_mock, [[]])

        result = await releases_added_since(no_retry_client, CUTOFF, type="release")

        assert result.complete is True

    @pytest.mark.parametrize(
        ("since", "max_requests", "error"),
        [
            (datetime(2026, 10, 1), None, ValueError),  # noqa: DTZ001 - naive on purpose
            ("2026-10-01", None, TypeError),
            (CUTOFF, 0, ValueError),
        ],
    )
    async def test_invalid_arguments_raise_before_any_request(
        self, no_retry_client, respx_mock, since, max_requests, error
    ):
        with pytest.raises(error):
            await releases_added_since(
                no_retry_client, since, max_requests=max_requests
            )

        assert not respx_mock.calls
