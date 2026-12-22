"""releases_added_since() scans the date_added search sort and verifies each date (#192)."""

from __future__ import annotations

from datetime import date, datetime
from unittest.mock import patch

import httpx2
import pytest

from discogs_sdk import (
    Discogs,
    DiscogsAPIError,
    DiscogsError,
    RequestBudget,
    RequestBudgetExhaustedError,
    RequestEvent,
)
from discogs_sdk.helpers import ReleaseBoundary, releases_added_since
from tests.conftest import (
    BASE_URL,
    make_paginated_response,
    mock_router,
)
from tests.doubles.release_search import (
    CUTOFF,
    TWO_PAGES,
    ReleaseSearchServer,
    added,
    network_sends,
)


@pytest.fixture
def events() -> list[RequestEvent]:
    return []


@pytest.fixture
def no_retry_client(respx_mock, events):
    return Discogs(token="test-token", max_retries=0, on_request=events.append)


class TestScan:
    def test_returns_the_window_newest_first_at_the_documented_cost(
        self, no_retry_client, respx_mock, events
    ):
        api = ReleaseSearchServer(respx_mock, TWO_PAGES)

        result = releases_added_since(no_retry_client, CUTOFF, artist="Nine Inch Nails")

        assert [r.id for r in result.releases] == [1, 2, 3, 4, 5]
        assert [r.date_added for r in result.releases] == [
            datetime.fromisoformat(added(d)) for d in (5, 4, 3, 2, 0)
        ]
        assert result.complete is True
        # Two pages, five releases in the window, plus the one that ends the scan.
        assert network_sends(events) == 2 + 5 + 1
        assert api.looked_up() == [1, 2, 3, 4, 5, 6]
        params = api.search.calls.last.request.url.params
        assert params["type"] == "release"
        assert params["sort"] == "date_added"
        assert params["sort_order"] == "desc"
        assert params["artist"] == "Nine Inch Nails"

    def test_a_date_means_the_start_of_that_day_in_utc(
        self, no_retry_client, respx_mock
    ):
        ReleaseSearchServer(
            respx_mock,
            [[(1, "2026-10-01T00:00:00+00:00"), (2, "2026-09-30T23:59:59+00:00")]],
        )

        result = releases_added_since(no_retry_client, date(2026, 10, 1))

        assert [r.id for r in result.releases] == [1]
        assert result.complete is True

    def test_a_release_without_date_added_is_skipped(self, no_retry_client, respx_mock):
        api = ReleaseSearchServer(
            respx_mock, [[(1, added(2)), (2, None), (3, added(1))]]
        )

        result = releases_added_since(no_retry_client, CUTOFF)

        assert [r.id for r in result.releases] == [1, 3]
        assert result.complete is True
        assert api.looked_up() == [1, 2, 3]

    def test_a_release_repeated_across_pages_is_returned_once(
        self, no_retry_client, respx_mock
    ):
        api = ReleaseSearchServer(
            respx_mock,
            [[(1, added(3)), (2, added(2))], [(2, added(2)), (3, added(1))]],
        )

        result = releases_added_since(no_retry_client, CUTOFF)

        assert [r.id for r in result.releases] == [1, 2, 3]
        assert api.looked_up() == [1, 2, 3]

    def test_no_results_is_empty_and_complete_after_one_request(
        self, no_retry_client, respx_mock, events
    ):
        ReleaseSearchServer(respx_mock, [[]])

        result = releases_added_since(no_retry_client, CUTOFF)

        assert result.releases == []
        assert result.complete is True
        assert network_sends(events) == 1

    def test_an_empty_page_with_a_next_page_does_not_end_the_scan(
        self, no_retry_client, respx_mock, events
    ):
        api = ReleaseSearchServer(respx_mock, [[], [(1, added(1)), (2, added(-1))]])

        result = releases_added_since(no_retry_client, CUTOFF)

        assert [r.id for r in result.releases] == [1]
        assert result.complete is True
        assert api.search.call_count == 2
        assert network_sends(events) == 2 + 2


class TestCap:
    # Mid-page (before the lookup of release 3) and at the page boundary.
    @pytest.mark.parametrize(("max_requests", "found"), [(3, [1, 2]), (4, [1, 2, 3])])
    def test_a_cap_reached_mid_window_returns_what_was_found(
        self, no_retry_client, respx_mock, events, max_requests, found
    ):
        api = ReleaseSearchServer(respx_mock, TWO_PAGES)

        result = releases_added_since(
            no_retry_client, CUTOFF, max_requests=max_requests
        )

        assert [r.id for r in result.releases] == found
        assert result.complete is False
        assert network_sends(events) == max_requests
        assert api.search.call_count == 1

    def test_a_cap_reached_on_an_empty_page_skips_the_next_page(self, events):
        # The release on page 2 is never looked up, so its route goes uncalled.
        with mock_router(assert_all_called=False) as router:
            api = ReleaseSearchServer(router, [[], [(1, added(1))]])
            client = Discogs(
                token="test-token", max_retries=0, on_request=events.append
            )

            result = releases_added_since(client, CUTOFF, max_requests=1)

        assert result.releases == []
        assert result.complete is False
        assert network_sends(events) == 1
        assert api.search.call_count == 1
        assert api.lookup.call_count == 0

    def test_a_retry_the_cap_cannot_afford_stops_the_scan(self, respx_mock, events):
        client = Discogs(token="test-token", max_retries=3, on_request=events.append)
        api = ReleaseSearchServer(respx_mock, TWO_PAGES, failures={2: 1})

        with patch("time.sleep") as sleep:
            result = releases_added_since(client, CUTOFF, max_requests=3)

        # The search, release 1, then release 2 answers 503 and its retry is refused.
        assert [r.id for r in result.releases] == [1]
        assert result.complete is False
        assert network_sends(events) == 3
        assert api.looked_up() == [1, 2]
        sleep.assert_not_called()
        lookup_2 = next(e for e in events if e.url.endswith("/releases/2"))
        assert (lookup_2.attempts, lookup_2.error) == (1, "RequestBudgetExhaustedError")

    @pytest.mark.parametrize(
        ("failures", "max_requests"),
        [({}, 3), ({2: 1}, 4)],
        ids=["no-retry", "retried"],
    )
    def test_a_scan_ending_on_its_last_allowed_send_is_complete(
        self, respx_mock, events, failures, max_requests
    ):
        client = Discogs(token="test-token", max_retries=3, on_request=events.append)
        ReleaseSearchServer(
            respx_mock, [[(1, added(1)), (2, added(-1))]], failures=failures
        )

        with patch("time.sleep"):
            result = releases_added_since(client, CUTOFF, max_requests=max_requests)

        assert [r.id for r in result.releases] == [1]
        assert result.complete is True
        assert network_sends(events) == max_requests

    @pytest.mark.parametrize("max_requests", [None, 10])
    def test_an_enclosing_budget_stops_the_scan(self, respx_mock, events, max_requests):
        client = Discogs(token="test-token", max_retries=3, on_request=events.append)
        ReleaseSearchServer(respx_mock, TWO_PAGES, failures={2: 1})

        with patch("time.sleep"), client.request_budget(3) as budget:
            result = releases_added_since(client, CUTOFF, max_requests=max_requests)

        assert [r.id for r in result.releases] == [1]
        assert result.complete is False
        assert network_sends(events) == budget.used == 3

    def test_a_refusal_from_another_budget_propagates(self, respx_mock):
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

        client = Discogs(token="test-token", max_retries=0, on_request=callback)
        ReleaseSearchServer(respx_mock, [[]])

        with pytest.raises(RequestBudgetExhaustedError) as exc_info:
            releases_added_since(client, CUTOFF, max_requests=1)

        assert exc_info.value is foreign

    def test_a_redirected_search_raises_within_the_cap(self, events):
        with mock_router(assert_all_called=False) as router:
            search = router.get("/database/search").respond(
                302, headers={"Location": "/moved/search"}
            )
            target = router.get("/moved/search").respond(
                200, json=make_paginated_response("results", [])
            )
            # The injected client follows redirects; the SDK must not.
            with httpx2.Client(follow_redirects=True) as custom:
                client = Discogs(
                    token="test-token",
                    max_retries=0,
                    http_client=custom,
                    on_request=events.append,
                )
                with pytest.raises(DiscogsAPIError) as exc_info:
                    releases_added_since(client, CUTOFF, max_requests=1)

        assert exc_info.value.status_code == 302
        assert search.call_count == 1
        assert target.call_count == 0
        assert [(e.status_code, e.attempts) for e in events] == [(302, 1)]

    def test_cache_hits_cost_nothing(self, respx_mock):
        events: list[RequestEvent] = []
        client = Discogs(
            token="test-token", max_retries=0, cache=True, on_request=events.append
        )
        ReleaseSearchServer(respx_mock, TWO_PAGES)
        first = releases_added_since(client, CUTOFF)
        events.clear()

        again = releases_added_since(client, CUTOFF, max_requests=1)

        assert again == first
        assert again.complete is True
        assert network_sends(events) == 0
        client.close()


class TestBoundary:
    def test_an_older_first_hit_is_the_boundary_and_ends_the_scan(
        self, no_retry_client, respx_mock, events
    ):
        api = ReleaseSearchServer(respx_mock, [[(1, added(-1)), (2, added(-2))]])

        result = releases_added_since(no_retry_client, CUTOFF)

        assert result.releases == []
        assert result.complete is True
        assert result.boundary == ReleaseBoundary(
            id=1, date_added=datetime.fromisoformat(added(-1))
        )
        assert api.looked_up() == [1]
        assert network_sends(events) == 2

    def test_an_exact_cutoff_match_and_an_undated_release_do_not_set_it(
        self, no_retry_client, respx_mock
    ):
        api = ReleaseSearchServer(
            respx_mock,
            [[(1, added(0)), (2, None), (3, added(-1)), (4, added(-2))]],
        )

        result = releases_added_since(no_retry_client, CUTOFF)

        assert [r.id for r in result.releases] == [1]
        assert result.boundary == ReleaseBoundary(
            id=3, date_added=datetime.fromisoformat(added(-1))
        )
        assert result.complete is True
        assert api.looked_up() == [1, 2, 3]

    @pytest.mark.parametrize(
        "pages", [[[(1, added(1))]], [[(1, added(1))], []]], ids=["last", "empty"]
    )
    def test_running_out_of_pages_leaves_it_absent(
        self, no_retry_client, respx_mock, pages
    ):
        ReleaseSearchServer(respx_mock, pages)

        result = releases_added_since(no_retry_client, CUTOFF)

        assert [r.id for r in result.releases] == [1]
        assert result.complete is True
        assert result.boundary is None

    def test_a_budget_stop_before_it_leaves_it_absent(
        self, no_retry_client, respx_mock
    ):
        ReleaseSearchServer(respx_mock, TWO_PAGES)

        result = releases_added_since(no_retry_client, CUTOFF, max_requests=7)

        assert [r.id for r in result.releases] == [1, 2, 3, 4, 5]
        assert result.complete is False
        assert result.boundary is None

    def test_a_cached_scan_reports_it_without_a_request(self, respx_mock):
        events: list[RequestEvent] = []
        client = Discogs(
            token="test-token", max_retries=0, cache=True, on_request=events.append
        )
        api = ReleaseSearchServer(respx_mock, TWO_PAGES)
        first = releases_added_since(client, CUTOFF)
        events.clear()

        again = releases_added_since(client, CUTOFF)

        assert again.boundary == first.boundary
        assert again.boundary is not None
        assert again.boundary.id == 6
        assert network_sends(events) == 0
        assert [e.source for e in events] == ["cache"] * 8
        assert api.looked_up() == [1, 2, 3, 4, 5, 6]
        client.close()


class TestSortCheck:
    def test_relevance_order_raises(self, no_retry_client, respx_mock):
        ReleaseSearchServer(respx_mock, [[(1, added(2)), (2, added(3)), (3, added(1))]])

        with pytest.raises(DiscogsError, match="not sorted by date_added"):
            releases_added_since(no_retry_client, CUTOFF)

    def test_an_unsampled_inversion_goes_unnoticed(self, no_retry_client, respx_mock):
        # Release 3 is newer than the cutoff but sorted after release 2, which is
        # older: the scan stops at release 2 and never sees it. This pins the
        # documented limitation, not a desired outcome.
        api = ReleaseSearchServer(
            respx_mock, [[(1, added(2)), (2, added(-1)), (3, added(1))]]
        )

        result = releases_added_since(no_retry_client, CUTOFF)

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
    def test_owned_search_params_raise_before_any_request(
        self, no_retry_client, respx_mock, params
    ):
        with pytest.raises(ValueError, match=next(iter(params))):
            releases_added_since(no_retry_client, CUTOFF, **params)

        assert not respx_mock.calls

    def test_type_release_is_accepted(self, no_retry_client, respx_mock):
        ReleaseSearchServer(respx_mock, [[]])

        result = releases_added_since(no_retry_client, CUTOFF, type="release")

        assert result.complete is True

    @pytest.mark.parametrize(
        ("since", "max_requests", "error"),
        [
            (datetime(2026, 10, 1), None, ValueError),  # noqa: DTZ001 - naive on purpose
            ("2026-10-01", None, TypeError),
            (CUTOFF, 0, ValueError),
        ],
    )
    def test_invalid_arguments_raise_before_any_request(
        self, no_retry_client, respx_mock, since, max_requests, error
    ):
        with pytest.raises(error):
            releases_added_since(no_retry_client, since, max_requests=max_requests)

        assert not respx_mock.calls
