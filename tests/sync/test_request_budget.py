"""request_budget() caps the network attempts a scope sends, retries included (#388)."""

from __future__ import annotations

import contextvars
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx2
import pytest
import respx

from discogs_sdk import (
    CacheMissError,
    Discogs,
    DiscogsAPIError,
    DiscogsConnectionError,
    NotFoundError,
    RateLimit,
    RequestBudgetExhaustedError,
    RequestEvent,
)
from tests.conftest import SpyCache, make_release

URL = "https://api.discogs.com/releases/352665"
RATE_HEADERS = {
    "X-Discogs-Ratelimit": "60",
    "X-Discogs-Ratelimit-Used": "1",
    "X-Discogs-Ratelimit-Remaining": "59",
}


def _sends(events: list[RequestEvent]) -> int:
    return sum(e.attempts for e in events)


def _answers(*answers: int | type[httpx2.RequestError]):
    """A side effect answering each request with the next status or exception."""
    pending = iter(answers)

    def answer(request):
        nxt = next(pending)
        if isinstance(nxt, int):
            body = make_release() if nxt == 200 else {"message": "nope"}
            return respx.MockResponse(nxt, json=body)
        raise nxt("boom", request=request)

    return answer


@pytest.fixture
def events() -> list[RequestEvent]:
    return []


@pytest.fixture
def client(respx_mock, events):
    return Discogs(token="test-token", max_retries=3, on_request=events.append)


@pytest.fixture
def sleep():
    with patch("time.sleep") as mock:
        yield mock


class TestAttempts:
    @pytest.mark.parametrize(
        ("answers", "used"),
        [
            ((200,), 1),
            ((503, 200), 2),
            ((httpx2.ConnectError, 200), 2),
        ],
        ids=["success", "retried-status", "failed-connection"],
    )
    def test_each_network_attempt_costs_one(
        self, client, respx_mock, events, sleep, answers, used
    ):
        route = respx_mock.get("/releases/352665").mock(side_effect=_answers(*answers))

        with client.request_budget(5) as budget:
            _ = client.releases.get(352665).title

        assert (budget.used, budget.remaining) == (used, 5 - used)
        assert route.call_count == used == _sends(events)
        assert repr(budget) == f"RequestBudget(limit=5, used={used})"

    @pytest.mark.parametrize(
        ("failure", "error"),
        [(503, DiscogsAPIError), (httpx2.ConnectError, DiscogsConnectionError)],
    )
    def test_retry_limit_changes_apply_to_the_next_call(
        self, respx_mock, sleep, failure, error
    ):
        def allow_retry():
            client.max_retries = 1

        route = respx_mock.get("/releases/352665").mock(
            side_effect=_answers(failure, failure, 200)
        )
        with Discogs(token="t", max_retries=0, before_send=allow_retry) as client:
            with pytest.raises(error):
                client._send("GET", URL)
            assert route.call_count == 1
            assert client._send("GET", URL).status_code == 200
        assert route.call_count == 3
        sleep.assert_called_once()

    def test_negative_retry_limit_after_construction_sends_nothing(
        self, client, respx_mock
    ):
        client.max_retries = -1
        with pytest.raises(ValueError, match="max_retries"):
            client._send("GET", URL)
        assert not respx_mock.calls

    def test_a_request_that_cannot_be_built_costs_nothing(self, client, respx_mock):
        # json.dumps(allow_nan=False) refuses the body before any send.
        with (
            client.request_budget(1) as budget,
            pytest.raises(ValueError, match="JSON"),
        ):
            client._send("POST", URL, json={"price": float("nan")})

        assert budget.used == 0

    def test_outside_the_scope_nothing_is_limited(self, client, respx_mock, sleep):
        route = respx_mock.get("/releases/352665").respond(200, json=make_release())
        with client.request_budget(0):
            pass

        for _ in range(3):
            _ = client.releases.get(352665).title

        assert route.call_count == 3


class TestBeforeSend:
    def test_cancel_during_cache_lookup(self, respx_mock, events):
        cache = SpyCache()
        stopped = InterruptedError("cancelled")

        def check() -> None:
            if cache.looked_up_keys:
                raise stopped

        with (
            Discogs(
                token="t", cache=cache, before_send=check, on_request=events.append
            ) as client,
            client.request_budget(1) as budget,
            pytest.raises(InterruptedError) as caught,
        ):
            _ = client.releases.get(352665).title
        assert caught.value is stopped
        assert budget.used == respx_mock.calls.call_count == 0
        assert events == []

    def test_cache_hits_and_cache_only_misses_skip_the_check(self, respx_mock, events):
        route = respx_mock.get("/releases/352665").respond(200, json=make_release())

        def check() -> None:
            if route.called:
                raise InterruptedError

        with Discogs(
            token="t", cache=True, before_send=check, on_request=events.append
        ) as client:
            title = client.releases.get(352665).title
            assert client.releases.get(352665).title == title
            with client.cache_only(), pytest.raises(CacheMissError):
                _ = client.releases.get(1).title
        assert [e.source for e in events] == ["network", "cache", "miss"]
        assert route.call_count == 1

    def test_cancel_after_retry_wait(self, respx_mock, events, sleep):
        route = respx_mock.get("/releases/352665").mock(side_effect=_answers(503, 200))

        def check() -> None:
            if sleep.called:
                raise InterruptedError

        with (
            Discogs(token="t", before_send=check, on_request=events.append) as client,
            client.request_budget(2) as budget,
            pytest.raises(InterruptedError),
        ):
            _ = client.releases.get(352665).title
        (event,) = events
        assert route.call_count == budget.used == event.attempts == 1
        assert (event.status_code, event.error) == (503, "InterruptedError")


class TestRefusal:
    def test_a_retry_across_the_limit_is_refused_with_its_cause(
        self, client, respx_mock, events, sleep
    ):
        route = respx_mock.get("/releases/352665").mock(
            side_effect=[
                respx.MockResponse(503),
                respx.MockResponse(503, headers=RATE_HEADERS),
                respx.MockResponse(200, json=make_release()),
            ]
        )

        with (
            client.request_budget(2) as budget,
            pytest.raises(RequestBudgetExhaustedError) as exc_info,
        ):
            _ = client.releases.get(352665).title

        exc = exc_info.value
        assert (exc.method, exc.url, exc.attempts, exc.limit) == ("GET", URL, 2, 2)
        assert isinstance(exc.__cause__, DiscogsAPIError)
        assert exc.__cause__.status_code == 503
        assert route.call_count == 2 == budget.used
        # The wait before the second attempt only: the refused third gets none.
        assert sleep.call_count == 1
        [event] = events
        assert event.ratelimit == exc.__cause__.ratelimit == RateLimit(60, 1, 59)
        assert (event.source, event.status_code, event.attempts, event.error) == (
            "network",
            503,
            2,
            "RequestBudgetExhaustedError",
        )

    @pytest.mark.parametrize("last_status", [503, None], ids=["no-headers", "offline"])
    def test_a_refused_retry_never_reports_an_earlier_attempts_quota(
        self, client, respx_mock, events, sleep, last_status
    ):
        last = (
            respx.MockResponse(last_status)
            if last_status is not None
            else httpx2.ConnectError("offline")
        )
        respx_mock.get("/releases/352665").mock(
            side_effect=[respx.MockResponse(503, headers=RATE_HEADERS), last]
        )

        with client.request_budget(2), pytest.raises(RequestBudgetExhaustedError):
            _ = client.releases.get(352665).title

        [event] = events
        assert (event.attempts, event.status_code) == (2, last_status)
        assert client.ratelimit == RateLimit(60, 1, 59)
        assert event.ratelimit is None

    def test_a_refused_retry_after_a_failed_connection_keeps_its_cause(
        self, client, respx_mock, events, sleep
    ):
        respx_mock.get("/releases/352665").mock(
            side_effect=_answers(httpx2.ConnectError)
        )

        with (
            client.request_budget(1) as budget,
            pytest.raises(RequestBudgetExhaustedError) as exc_info,
        ):
            _ = client.releases.get(352665).title

        cause = exc_info.value.__cause__
        assert isinstance(cause, DiscogsConnectionError)
        assert isinstance(cause.__cause__, httpx2.ConnectError)
        assert exc_info.value.attempts == 1 == budget.used
        sleep.assert_not_called()
        [event] = events
        assert (event.source, event.status_code, event.attempts) == ("network", None, 1)

    def test_a_successful_last_attempt_succeeds(
        self, client, respx_mock, events, sleep
    ):
        respx_mock.get("/releases/352665").mock(side_effect=_answers(503, 200))

        with client.request_budget(2) as budget:
            title = client.releases.get(352665).title

        assert title == make_release()["title"]
        assert (budget.used, budget.remaining) == (2, 0)
        assert [(e.status_code, e.attempts, e.error) for e in events] == [
            (200, 2, None)
        ]

    @pytest.mark.parametrize(
        ("method", "answers", "error"),
        [
            ("GET", (404,), NotFoundError),
            ("GET", (503, 503), DiscogsAPIError),  # retries exhausted
            ("POST", (503,), DiscogsAPIError),  # a write is never replayed
            ("POST", (httpx2.ReadTimeout,), DiscogsConnectionError),
        ],
    )
    def test_a_final_failure_is_not_a_budget_stop(
        self, respx_mock, events, sleep, method, answers, error
    ):
        client = Discogs(token="test-token", max_retries=1, on_request=events.append)
        respx_mock.route(method=method, path="/releases/352665").mock(
            side_effect=_answers(*answers)
        )

        with client.request_budget(len(answers)), pytest.raises(error) as exc_info:
            client._send(method, URL)

        assert not isinstance(exc_info.value, RequestBudgetExhaustedError)
        assert _sends(events) == len(answers)

    def test_a_refused_first_attempt_costs_nothing(self, client, respx_mock, events):
        # No route: the strict router fails any request that is sent.
        with (
            client.request_budget(0) as budget,
            pytest.raises(RequestBudgetExhaustedError) as exc_info,
        ):
            _ = client.releases.get(352665).title

        assert exc_info.value.attempts == 0
        assert exc_info.value.__cause__ is None
        assert budget.used == 0
        assert events == [
            RequestEvent(
                method="GET",
                url=URL,
                status_code=None,
                source="refused",
                elapsed_ms=0.0,
                attempts=0,
                stored=False,
                ratelimit=None,
                error="RequestBudgetExhaustedError",
            )
        ]

    def test_a_new_operation_after_a_refusal(self, client, respx_mock, sleep):
        respx_mock.get("/releases/352665").mock(side_effect=_answers(503, 200))

        with client.request_budget(1), pytest.raises(RequestBudgetExhaustedError):
            _ = client.releases.get(352665).title
        with client.request_budget(1) as budget:
            title = client.releases.get(352665).title

        assert title == make_release()["title"]
        assert budget.used == 1


class TestCache:
    def test_cache_reads_cost_nothing_once_the_budget_is_spent(
        self, respx_mock, events
    ):
        client = Discogs(
            token="test-token", max_retries=0, cache=True, on_request=events.append
        )
        respx_mock.get("/releases/352665").respond(200, json=make_release())

        with client.request_budget(1) as budget:
            _ = client.releases.get(352665).title
            _ = client.releases.get(352665).title  # a hit
            with client.cache_only(), pytest.raises(CacheMissError):
                _ = client.releases.get(1).title
            with pytest.raises(RequestBudgetExhaustedError):
                _ = client.releases.get(1).title

        assert budget.used == 1
        assert [(e.source, e.attempts, e.error) for e in events] == [
            ("network", 1, None),
            ("cache", 0, None),
            ("miss", 0, "CacheMissError"),
            ("refused", 0, "RequestBudgetExhaustedError"),
        ]
        client.close()


class TestScopes:
    def test_an_inner_budget_cannot_lift_an_outer_limit(self, client, respx_mock):
        respx_mock.get("/releases/352665").respond(200, json=make_release())

        with client.request_budget(1) as outer, client.request_budget(5) as inner:
            _ = client.releases.get(352665).title
            with pytest.raises(RequestBudgetExhaustedError) as exc_info:
                _ = client.releases.get(352665).title

        assert exc_info.value.limit == 1
        assert (outer.used, inner.used) == (1, 1)

    def test_an_inner_budget_limits_only_its_block(self, client, respx_mock):
        route = respx_mock.get("/releases/352665").respond(200, json=make_release())

        with client.request_budget(5) as outer:
            with client.request_budget(1) as inner:
                _ = client.releases.get(352665).title
                with pytest.raises(RequestBudgetExhaustedError) as exc_info:
                    _ = client.releases.get(352665).title
            _ = client.releases.get(352665).title

        assert exc_info.value.limit == 1
        assert (outer.used, inner.used) == (2, 1)
        assert route.call_count == 2

    def test_the_outermost_spent_budget_refuses_the_attempt(self, client, respx_mock):
        route = respx_mock.get("/releases/352665").respond(200, json=make_release())
        with client.request_budget(2) as outer:
            _ = client.releases.get(352665).title
            with client.request_budget(1) as inner:
                _ = client.releases.get(352665).title
                with pytest.raises(RequestBudgetExhaustedError) as caught:
                    _ = client.releases.get(352665).title

        assert caught.value.budget is outer
        assert (caught.value.limit, caught.value.attempts) == (2, 0)
        assert (outer.used, inner.used, route.call_count) == (2, 1, 2)

    def test_a_budget_limits_only_its_own_client(self, client, respx_mock):
        route = respx_mock.get("/releases/352665").respond(200, json=make_release())
        other = Discogs(token="test-token")

        with client.request_budget(0):
            _ = other.releases.get(352665).title

        assert route.call_count == 1

    def test_concurrent_work_sharing_a_budget_cannot_overspend_it(
        self, client, respx_mock, events
    ):
        def slow(request):
            time.sleep(0.01)
            return respx.MockResponse(200, json=make_release())

        route = respx_mock.get("/releases/352665").mock(side_effect=slow)

        def title():
            return client.releases.get(352665).title

        with client.request_budget(3) as budget, ThreadPoolExecutor(6) as pool:
            # One copy of the context per call, each taken inside the scope.
            futures = [
                pool.submit(contextvars.copy_context().run, title) for _ in range(6)
            ]
        errors = [f.exception() for f in futures]

        refused = [e for e in errors if isinstance(e, RequestBudgetExhaustedError)]
        assert len(refused) == 3
        assert route.call_count == 3 == budget.used == _sends(events)


class TestInterruption:
    def test_an_interrupted_send_emits_one_event_matching_used(self, client, events):
        with (
            patch.object(client._http_client, "send", side_effect=KeyboardInterrupt),
            client.request_budget(5) as budget,
            pytest.raises(KeyboardInterrupt),
        ):
            client._send("GET", URL)

        assert budget.used == 1
        assert [
            (e.source, e.url, e.status_code, e.attempts, e.error) for e in events
        ] == [("network", URL, None, 1, "KeyboardInterrupt")]

    def test_an_interrupted_retry_wait_emits_one_event_matching_used(
        self, client, respx_mock, events
    ):
        respx_mock.get("/releases/352665").mock(side_effect=_answers(503))

        with (
            patch("time.sleep", side_effect=KeyboardInterrupt),
            client.request_budget(5) as budget,
            pytest.raises(KeyboardInterrupt),
        ):
            client._send("GET", URL)

        assert budget.used == 1
        assert [(e.status_code, e.attempts, e.error) for e in events] == [
            (503, 1, "KeyboardInterrupt")
        ]

    def test_interrupted_work_after_the_response_emits_one_event(
        self, client, respx_mock, events
    ):
        respx_mock.get("/releases/352665").respond(
            200,
            json=make_release(),
            headers={
                "X-Discogs-Ratelimit": "60",
                "X-Discogs-Ratelimit-Used": "1",
                "X-Discogs-Ratelimit-Remaining": "59",
            },
        )

        def parse(body):
            raise KeyboardInterrupt

        with client.request_budget(5) as budget, pytest.raises(KeyboardInterrupt):
            client._send("GET", URL, parse=parse)

        assert budget.used == 1
        [event] = events
        assert (event.status_code, event.attempts, event.error) == (
            200,
            1,
            "KeyboardInterrupt",
        )
        assert event.ratelimit is not None

    def test_a_failure_the_sdk_does_not_handle_emits_one_event(self, respx_mock):
        events: list[RequestEvent] = []

        def refuse(response: httpx2.Response) -> None:
            response.raise_for_status()

        client = Discogs(
            token="test-token",
            on_request=events.append,
            http_client=httpx2.Client(event_hooks={"response": [refuse]}),
        )
        respx_mock.get("/releases/352665").respond(404, json={}, headers=RATE_HEADERS)

        with (
            client.request_budget(5) as budget,
            pytest.raises(httpx2.HTTPStatusError),
        ):
            client._send("GET", URL)

        assert budget.used == 1
        [event] = events
        assert (event.url, event.status_code, event.attempts, event.error) == (
            URL,
            404,
            1,
            "HTTPStatusError",
        )
        assert event.ratelimit is not None
        assert client.ratelimit == event.ratelimit

    def test_the_interruption_wins_over_a_failing_callback(self, respx_mock):
        def on_request(event: RequestEvent) -> None:
            raise RuntimeError("callback")

        client = Discogs(token="test-token", on_request=on_request)

        with (
            patch.object(client._http_client, "send", side_effect=KeyboardInterrupt),
            pytest.raises(KeyboardInterrupt) as raised,
            client.request_budget(5),
        ):
            client._send("GET", URL)

        assert isinstance(raised.value.__context__, RuntimeError)

    def test_without_a_budget_an_interrupted_call_emits_nothing(self, client, events):
        with (
            patch.object(client._http_client, "send", side_effect=KeyboardInterrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            client._send("GET", URL)

        assert events == []

    def test_an_interrupt_from_the_callback_is_not_reported_twice(self, respx_mock):
        calls: list[RequestEvent] = []

        def on_request(event: RequestEvent) -> None:
            calls.append(event)
            raise KeyboardInterrupt

        client = Discogs(token="test-token", on_request=on_request)
        respx_mock.get("/releases/352665").mock(side_effect=_answers(200))

        with client.request_budget(5), pytest.raises(KeyboardInterrupt):
            client._send("GET", URL)

        assert [e.error for e in calls] == [None]


class TestArguments:
    @pytest.mark.parametrize(
        ("limit", "error", "detail"),
        [(-1, ValueError, "-1"), (1.5, TypeError, "float"), (True, TypeError, "bool")],
    )
    def test_an_invalid_limit_raises(self, client, limit, error, detail):
        with (
            pytest.raises(error, match=rf"limit.*{detail}"),
            client.request_budget(limit),
        ):
            pass
