"""request_budget() caps the network attempts a scope sends, retries included (#388)."""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
import respx

from discogs_sdk import (
    AsyncDiscogs,
    CacheMissError,
    DiscogsAPIError,
    DiscogsConnectionError,
    NotFoundError,
    RateLimit,
    RequestBudgetExhaustedError,
    RequestEvent,
)
from discogs_sdk._cache import store_unless_cleared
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
    return AsyncDiscogs(token="test-token", max_retries=3, on_request=events.append)


@pytest.fixture
def sleep():
    with patch("asyncio.sleep", new_callable=AsyncMock) as mock:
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
    async def test_each_network_attempt_costs_one(
        self, client, respx_mock, events, sleep, answers, used
    ):
        route = respx_mock.get("/releases/352665").mock(side_effect=_answers(*answers))

        async with client.request_budget(5) as budget:
            await client.releases.get(352665)

        assert (budget.used, budget.remaining) == (used, 5 - used)
        assert route.call_count == used == _sends(events)
        assert repr(budget) == f"RequestBudget(limit=5, used={used})"

    @pytest.mark.parametrize(
        ("failure", "error"),
        [(503, DiscogsAPIError), (httpx2.ConnectError, DiscogsConnectionError)],
    )
    async def test_retry_limit_changes_apply_to_the_next_call(
        self, respx_mock, sleep, failure, error
    ):
        def allow_retry():
            client.max_retries = 1

        route = respx_mock.get("/releases/352665").mock(
            side_effect=_answers(failure, failure, 200)
        )
        async with AsyncDiscogs(
            token="t", max_retries=0, before_send=allow_retry
        ) as client:
            with pytest.raises(error):
                await client._send("GET", URL)
            assert route.call_count == 1
            assert (await client._send("GET", URL)).status_code == 200
        assert route.call_count == 3
        sleep.assert_awaited_once()

    async def test_negative_retry_limit_after_construction_sends_nothing(
        self, client, respx_mock
    ):
        client.max_retries = -1
        with pytest.raises(ValueError, match="max_retries"):
            await client._send("GET", URL)
        assert not respx_mock.calls

    async def test_a_request_that_cannot_be_built_costs_nothing(
        self, client, respx_mock
    ):
        async with client.request_budget(1) as budget:
            # json.dumps(allow_nan=False) refuses the body before any send.
            with pytest.raises(ValueError, match="JSON"):
                await client._send("POST", URL, json={"price": float("nan")})

        assert budget.used == 0

    async def test_outside_the_scope_nothing_is_limited(
        self, client, respx_mock, sleep
    ):
        route = respx_mock.get("/releases/352665").respond(200, json=make_release())
        async with client.request_budget(0):
            pass

        for _ in range(3):
            await client.releases.get(352665)

        assert route.call_count == 3


class TestBeforeSend:
    async def test_cancel_during_cache_lookup(self, respx_mock, events):
        cache = SpyCache()
        stopped = InterruptedError("cancelled")

        def check() -> None:
            if cache.looked_up_keys:
                raise stopped

        async with (
            AsyncDiscogs(
                token="t", cache=cache, before_send=check, on_request=events.append
            ) as client,
            client.request_budget(1) as budget,
        ):
            with pytest.raises(InterruptedError) as caught:
                await client.releases.get(352665)
        assert caught.value is stopped
        assert budget.used == respx_mock.calls.call_count == 0
        assert events == []

    async def test_cache_hits_and_cache_only_misses_skip_the_check(
        self, respx_mock, events
    ):
        route = respx_mock.get("/releases/352665").respond(200, json=make_release())

        def check() -> None:
            if route.called:
                raise InterruptedError

        async with AsyncDiscogs(
            token="t", cache=True, before_send=check, on_request=events.append
        ) as client:
            first = await client.releases.get(352665)
            assert (await client.releases.get(352665)).title == first.title
            async with client.cache_only():
                with pytest.raises(CacheMissError):
                    await client.releases.get(1)
        assert [e.source for e in events] == ["network", "cache", "miss"]
        assert route.call_count == 1

    async def test_cancel_after_retry_wait(self, respx_mock, events, sleep):
        route = respx_mock.get("/releases/352665").mock(side_effect=_answers(503, 200))

        def check() -> None:
            if sleep.called:
                raise InterruptedError

        async with (
            AsyncDiscogs(
                token="t", before_send=check, on_request=events.append
            ) as client,
            client.request_budget(2) as budget,
        ):
            with pytest.raises(InterruptedError):
                await client.releases.get(352665)
        (event,) = events
        assert route.call_count == budget.used == event.attempts == 1
        assert (event.status_code, event.error) == (503, "InterruptedError")


class TestRefusal:
    async def test_a_retry_across_the_limit_is_refused_with_its_cause(
        self, client, respx_mock, events, sleep
    ):
        route = respx_mock.get("/releases/352665").mock(
            side_effect=[
                respx.MockResponse(503),
                respx.MockResponse(503, headers=RATE_HEADERS),
                respx.MockResponse(200, json=make_release()),
            ]
        )

        async with client.request_budget(2) as budget:
            with pytest.raises(RequestBudgetExhaustedError) as exc_info:
                await client.releases.get(352665)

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
    async def test_a_refused_retry_never_reports_an_earlier_attempts_quota(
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

        async with client.request_budget(2):
            with pytest.raises(RequestBudgetExhaustedError):
                await client.releases.get(352665)

        [event] = events
        assert (event.attempts, event.status_code) == (2, last_status)
        assert client.ratelimit == RateLimit(60, 1, 59)
        assert event.ratelimit is None

    async def test_a_refused_retry_after_a_failed_connection_keeps_its_cause(
        self, client, respx_mock, events, sleep
    ):
        respx_mock.get("/releases/352665").mock(
            side_effect=_answers(httpx2.ConnectError)
        )

        async with client.request_budget(1) as budget:
            with pytest.raises(RequestBudgetExhaustedError) as exc_info:
                await client.releases.get(352665)

        cause = exc_info.value.__cause__
        assert isinstance(cause, DiscogsConnectionError)
        assert isinstance(cause.__cause__, httpx2.ConnectError)
        assert exc_info.value.attempts == 1 == budget.used
        sleep.assert_not_called()
        [event] = events
        assert (event.source, event.status_code, event.attempts) == ("network", None, 1)

    async def test_a_successful_last_attempt_succeeds(
        self, client, respx_mock, events, sleep
    ):
        respx_mock.get("/releases/352665").mock(side_effect=_answers(503, 200))

        async with client.request_budget(2) as budget:
            title = (await client.releases.get(352665)).title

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
    async def test_a_final_failure_is_not_a_budget_stop(
        self, respx_mock, events, sleep, method, answers, error
    ):
        client = AsyncDiscogs(
            token="test-token", max_retries=1, on_request=events.append
        )
        respx_mock.route(method=method, path="/releases/352665").mock(
            side_effect=_answers(*answers)
        )

        async with client.request_budget(len(answers)):
            with pytest.raises(error) as exc_info:
                await client._send(method, URL)

        assert not isinstance(exc_info.value, RequestBudgetExhaustedError)
        assert _sends(events) == len(answers)

    async def test_a_refused_first_attempt_costs_nothing(
        self, client, respx_mock, events
    ):
        # No route: the strict router fails any request that is sent.
        async with client.request_budget(0) as budget:
            with pytest.raises(RequestBudgetExhaustedError) as exc_info:
                await client.releases.get(352665)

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

    async def test_a_new_operation_after_a_refusal(self, client, respx_mock, sleep):
        respx_mock.get("/releases/352665").mock(side_effect=_answers(503, 200))

        async with client.request_budget(1):
            with pytest.raises(RequestBudgetExhaustedError):
                await client.releases.get(352665)
        async with client.request_budget(1) as budget:
            title = (await client.releases.get(352665)).title

        assert title == make_release()["title"]
        assert budget.used == 1


class TestCache:
    async def test_cache_reads_cost_nothing_once_the_budget_is_spent(
        self, respx_mock, events
    ):
        client = AsyncDiscogs(
            token="test-token", max_retries=0, cache=True, on_request=events.append
        )
        respx_mock.get("/releases/352665").respond(200, json=make_release())

        async with client.request_budget(1) as budget:
            await client.releases.get(352665)
            await client.releases.get(352665)  # a hit
            async with client.cache_only():
                with pytest.raises(CacheMissError):
                    await client.releases.get(1)
            with pytest.raises(RequestBudgetExhaustedError):
                await client.releases.get(1)

        assert budget.used == 1
        assert [(e.source, e.attempts, e.error) for e in events] == [
            ("network", 1, None),
            ("cache", 0, None),
            ("miss", 0, "CacheMissError"),
            ("refused", 0, "RequestBudgetExhaustedError"),
        ]
        await client.close()


class TestScopes:
    async def test_an_inner_budget_cannot_lift_an_outer_limit(self, client, respx_mock):
        respx_mock.get("/releases/352665").respond(200, json=make_release())

        async with client.request_budget(1) as outer, client.request_budget(5) as inner:
            await client.releases.get(352665)
            with pytest.raises(RequestBudgetExhaustedError) as exc_info:
                await client.releases.get(352665)

        assert exc_info.value.limit == 1
        assert (outer.used, inner.used) == (1, 1)

    async def test_an_inner_budget_limits_only_its_block(self, client, respx_mock):
        route = respx_mock.get("/releases/352665").respond(200, json=make_release())

        async with client.request_budget(5) as outer:
            async with client.request_budget(1) as inner:
                await client.releases.get(352665)
                with pytest.raises(RequestBudgetExhaustedError) as exc_info:
                    await client.releases.get(352665)
            await client.releases.get(352665)

        assert exc_info.value.limit == 1
        assert (outer.used, inner.used) == (2, 1)
        assert route.call_count == 2

    async def test_the_outermost_spent_budget_refuses_the_attempt(
        self, client, respx_mock
    ):
        route = respx_mock.get("/releases/352665").respond(200, json=make_release())
        async with client.request_budget(2) as outer:
            await client.releases.get(352665)
            async with client.request_budget(1) as inner:
                await client.releases.get(352665)
                with pytest.raises(RequestBudgetExhaustedError) as caught:
                    await client.releases.get(352665)

        assert caught.value.budget is outer
        assert (caught.value.limit, caught.value.attempts) == (2, 0)
        assert (outer.used, inner.used, route.call_count) == (2, 1, 2)

    async def test_a_budget_limits_only_its_own_client(self, client, respx_mock):
        route = respx_mock.get("/releases/352665").respond(200, json=make_release())
        other = AsyncDiscogs(token="test-token")

        async with client.request_budget(0):
            await other.releases.get(352665)

        assert route.call_count == 1

    async def test_concurrent_work_sharing_a_budget_cannot_overspend_it(
        self, client, respx_mock, events
    ):
        async def slow(request):
            await asyncio.sleep(0.01)
            return respx.MockResponse(200, json=make_release())

        route = respx_mock.get("/releases/352665").mock(side_effect=slow)

        async with client.request_budget(3) as budget:
            results = await asyncio.gather(
                *(client.releases.get(352665) for _ in range(6)),
                return_exceptions=True,
            )

        refused = [r for r in results if isinstance(r, RequestBudgetExhaustedError)]
        assert len(refused) == 3
        assert route.call_count == 3 == budget.used == _sends(events)

    async def test_a_shared_lookup_is_paid_by_the_first_awaiter(
        self, client, respx_mock
    ):
        async def slow(request):
            await asyncio.sleep(0.01)
            return respx.MockResponse(200, json=make_release())

        route = respx_mock.get("/releases/352665").mock(side_effect=slow)
        proxy = client.releases.get(352665)

        async def await_within(limit: int):
            async with client.request_budget(limit) as budget:
                await proxy
            return budget

        first = asyncio.create_task(await_within(1))
        await asyncio.sleep(0)  # the first task starts the request
        second = await await_within(0)

        assert (await first).used == 1
        assert second.used == 0
        assert route.call_count == 1


class TestInterruption:
    async def test_an_interrupted_send_emits_one_event_matching_used(
        self, client, events
    ):
        started = asyncio.Event()

        async def send(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()  # until cancelled

        with patch.object(client._http_client, "send", side_effect=send):
            async with client.request_budget(5) as budget:
                task = asyncio.create_task(client._send("GET", URL))
                await asyncio.wait_for(started.wait(), timeout=5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        assert budget.used == 1
        assert [
            (e.source, e.url, e.status_code, e.attempts, e.error) for e in events
        ] == [("network", URL, None, 1, "CancelledError")]

    async def test_an_interrupted_retry_wait_emits_one_event_matching_used(
        self, client, respx_mock, events
    ):
        respx_mock.get("/releases/352665").mock(side_effect=_answers(503))

        with patch("asyncio.sleep", new=AsyncMock(side_effect=asyncio.CancelledError)):
            async with client.request_budget(5) as budget:
                with pytest.raises(asyncio.CancelledError):
                    await client._send("GET", URL)

        assert budget.used == 1
        assert [(e.status_code, e.attempts, e.error) for e in events] == [
            (503, 1, "CancelledError")
        ]

    async def test_interrupted_work_after_the_response_emits_one_event(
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
            raise asyncio.CancelledError

        async with client.request_budget(5) as budget:
            with pytest.raises(asyncio.CancelledError):
                await client._send("GET", URL, parse=parse)

        assert budget.used == 1
        [event] = events
        assert (event.status_code, event.attempts, event.error) == (
            200,
            1,
            "CancelledError",
        )
        assert event.ratelimit is not None

    async def test_a_failure_the_sdk_does_not_handle_emits_one_event(self, respx_mock):
        events: list[RequestEvent] = []

        async def refuse(response: httpx2.Response) -> None:
            response.raise_for_status()

        client = AsyncDiscogs(
            token="test-token",
            on_request=events.append,
            http_client=httpx2.AsyncClient(event_hooks={"response": [refuse]}),
        )
        respx_mock.get("/releases/352665").respond(404, json={}, headers=RATE_HEADERS)

        async with client.request_budget(5) as budget:
            with pytest.raises(httpx2.HTTPStatusError):
                await client._send("GET", URL)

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

    async def test_the_interruption_wins_over_a_failing_callback(self, respx_mock):
        def on_request(event: RequestEvent) -> None:
            raise RuntimeError("callback")

        client = AsyncDiscogs(token="test-token", on_request=on_request)

        with (
            patch.object(
                client._http_client, "send", side_effect=asyncio.CancelledError
            ),
            pytest.raises(asyncio.CancelledError) as raised,
        ):
            async with client.request_budget(5):
                await client._send("GET", URL)

        assert isinstance(raised.value.__context__, RuntimeError)

    @pytest.mark.parametrize("cancellations", [1, 2])
    async def test_a_store_under_way_is_reported_when_cancelled(
        self, respx_mock, cancellations
    ):
        events: list[RequestEvent] = []
        client = AsyncDiscogs(token="test-token", cache=True, on_request=events.append)
        respx_mock.get("/releases/352665").mock(side_effect=_answers(200))
        entered = threading.Event()
        release = threading.Event()

        def store(*args):
            entered.set()
            release.wait(5)
            return store_unless_cleared(*args)

        with patch("discogs_sdk._async._client.store_unless_cleared", store):
            async with client.request_budget(5) as budget:
                task = asyncio.create_task(client._send("GET", URL))
                try:
                    assert await asyncio.to_thread(entered.wait, 5)
                    for _ in range(cancellations):
                        task.cancel()
                        # Deliver each cancellation while the store is blocked.
                        await asyncio.sleep(0)
                        assert not task.done()
                        assert not events
                finally:
                    release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task

        assert budget.used == 1
        assert [(e.stored, e.error) for e in events] == [(True, "CancelledError")]
        await client.close()

    async def test_a_store_failing_while_cancelled_is_logged(self, respx_mock, caplog):
        events: list[RequestEvent] = []
        client = AsyncDiscogs(token="test-token", cache=True, on_request=events.append)
        respx_mock.get("/releases/352665").mock(side_effect=_answers(200))
        entered = threading.Event()
        release = threading.Event()

        def store(*args):
            entered.set()
            release.wait(5)
            raise RuntimeError("disk full")

        with patch("discogs_sdk._async._client.store_unless_cleared", store):
            async with client.request_budget(5):
                task = asyncio.create_task(client._send("GET", URL))
                assert await asyncio.to_thread(entered.wait, 5)
                task.cancel()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task

        assert [(e.stored, e.error) for e in events] == [(False, "CancelledError")]
        assert "disk full" in caplog.text
        await client.close()

    async def test_without_a_budget_an_interrupted_call_emits_nothing(
        self, client, events
    ):
        with (
            patch.object(
                client._http_client, "send", side_effect=asyncio.CancelledError
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await client._send("GET", URL)

        assert events == []

    async def test_an_interrupt_from_the_callback_is_not_reported_twice(
        self, respx_mock
    ):
        calls: list[RequestEvent] = []

        def on_request(event: RequestEvent) -> None:
            calls.append(event)
            raise asyncio.CancelledError

        client = AsyncDiscogs(token="test-token", on_request=on_request)
        respx_mock.get("/releases/352665").mock(side_effect=_answers(200))

        async with client.request_budget(5):
            with pytest.raises(asyncio.CancelledError):
                await client._send("GET", URL)

        assert [e.error for e in calls] == [None]


class TestArguments:
    @pytest.mark.parametrize(
        ("limit", "error", "detail"),
        [(-1, ValueError, "-1"), (1.5, TypeError, "float"), (True, TypeError, "bool")],
    )
    async def test_an_invalid_limit_raises(self, client, limit, error, detail):
        with pytest.raises(error, match=rf"limit.*{detail}"):
            async with client.request_budget(limit):
                pass
