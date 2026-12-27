"""pace_requests=True waits out a spent rate limit before the next attempt (#389)."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
import respx

from discogs_sdk import (
    AsyncDiscogs,
    CacheMissError,
    DiscogsAPIError,
    RateLimitError,
    RequestBudgetExhaustedError,
    RequestEvent,
)
from tests.conftest import make_identity, make_release

URL = "https://api.discogs.com/releases/352665"
SPENT = {
    "X-Discogs-Ratelimit": "60",
    "X-Discogs-Ratelimit-Used": "60",
    "X-Discogs-Ratelimit-Remaining": "0",
}
LEFT = {**SPENT, "X-Discogs-Ratelimit-Used": "59", "X-Discogs-Ratelimit-Remaining": "1"}


class _Clock:
    """A monotonic clock the patched sleep advances."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock():
    clock = _Clock()
    with (
        patch("discogs_sdk._base_client._clock", clock),
        patch("asyncio.sleep", new=AsyncMock(side_effect=clock.sleep)),
    ):
        yield clock


@pytest.fixture
def events() -> list[RequestEvent]:
    return []


@pytest.fixture
def client(respx_mock, events):
    return AsyncDiscogs(
        token="test-token", max_retries=0, pace_requests=True, on_request=events.append
    )


def _ok(headers: dict[str, str] | None = None) -> respx.MockResponse:
    return respx.MockResponse(200, json=make_release(), headers=headers)


class TestWindow:
    async def test_disabled_by_default(self, respx_mock, clock):
        client = AsyncDiscogs(token="test-token", max_retries=0)
        respx_mock.get("/releases/352665").mock(side_effect=[_ok(SPENT), _ok()])

        await client.releases.get(352665)
        await client.releases.get(352665)

        assert clock.sleeps == []

    @pytest.mark.parametrize(
        ("elapsed", "waited"), [(0, [60.0]), (45, [15.0]), (60, []), (61, [])]
    )
    async def test_a_spent_allowance_holds_the_next_attempt_for_its_window(
        self, client, respx_mock, clock, events, elapsed, waited
    ):
        route = respx_mock.get("/releases/352665").mock(side_effect=[_ok(SPENT), _ok()])

        await client.releases.get(352665)
        clock.now += elapsed
        await client.releases.get(352665)

        assert clock.sleeps == waited
        assert route.call_count == 2
        # Waiting adds no event and no network time.
        assert [e.attempts for e in events] == [1, 1]

    async def test_a_zero_remaining_without_the_other_headers_still_waits(
        self, client, respx_mock, clock
    ):
        only = {"X-Discogs-Ratelimit-Remaining": "0"}
        respx_mock.get("/releases/352665").mock(side_effect=[_ok(only), _ok()])

        await client.releases.get(352665)
        assert client.ratelimit is None
        await client.releases.get(352665)

        assert clock.sleeps == [60.0]

    async def test_a_window_extended_during_a_wait_is_waited_out(
        self, client, respx_mock, clock
    ):
        route = respx_mock.get("/releases/352665").mock(side_effect=[_ok(SPENT), _ok()])
        await client.releases.get(352665)
        clock_sleep = clock.sleep

        async def sleep(seconds: float) -> None:
            if not clock.sleeps:
                # Halfway through, a response to another call reports 0 left.
                clock.now += 30
                client._note_allowance(respx.MockResponse(200, headers=SPENT))
                clock.now -= 30
            await clock_sleep(seconds)

        with patch("asyncio.sleep", new=AsyncMock(side_effect=sleep)):
            await client.releases.get(352665)

        assert clock.sleeps == [60.0, 30.0]
        assert route.call_count == 2

    @pytest.mark.parametrize(
        "headers",
        [None, LEFT, {"X-Discogs-Ratelimit-Remaining": "soon"}],
        ids=["no-headers", "left", "garbage"],
    )
    async def test_a_response_with_allowance_left_or_no_headers_never_waits(
        self, client, respx_mock, clock, headers
    ):
        respx_mock.get("/releases/352665").mock(
            side_effect=[_ok(headers), _ok(), _ok()]
        )

        for _ in range(3):
            await client.releases.get(352665)

        assert clock.sleeps == []

    async def test_a_stale_spent_snapshot_does_not_wait_again(
        self, client, respx_mock, clock
    ):
        respx_mock.get("/releases/352665").mock(side_effect=[_ok(SPENT), _ok(), _ok()])

        for _ in range(3):
            await client.releases.get(352665)

        # client.ratelimit still says 0 left, but the window has expired.
        assert client.ratelimit is not None
        assert client.ratelimit.remaining == 0
        assert clock.sleeps == [60.0]

    @pytest.mark.parametrize(
        ("retry_after", "waited"),
        [(None, 60.0), ("30", 30.0), ("120", 60.0)],
        ids=["absent", "valid", "excessive"],
    )
    async def test_a_429_starts_a_window_without_quota_headers_or_retries(
        self, client, respx_mock, clock, retry_after, waited
    ):
        headers = {"Retry-After": retry_after} if retry_after else None
        route = respx_mock.get("/releases/352665").mock(
            side_effect=[respx.MockResponse(429, json={}, headers=headers), _ok()]
        )

        with pytest.raises(RateLimitError):
            await client.releases.get(352665)
        await client.releases.get(352665)

        assert clock.sleeps == [waited]
        assert route.call_count == 2

    @pytest.mark.parametrize("budgeted", [False, True])
    @pytest.mark.parametrize(
        ("status", "headers", "waits"),
        [
            (429, {}, [60.0]),
            (429, {"Retry-After": "7"}, [7.0]),
            (503, SPENT, [60.0]),
            (404, LEFT, []),
        ],
    )
    async def test_hook_error_still_updates_quota(
        self, respx_mock, clock, budgeted, status, headers, waits
    ):
        async def check(response: httpx2.Response) -> None:
            response.raise_for_status()

        route = respx_mock.get("/releases/352665").mock(
            side_effect=[respx.MockResponse(status, headers=headers), _ok()]
        )
        async with httpx2.AsyncClient(event_hooks={"response": [check]}) as http:
            client = AsyncDiscogs(token="test", http_client=http, pace_requests=True)
            async with client.request_budget(1) if budgeted else nullcontext():
                with pytest.raises(httpx2.HTTPStatusError) as error:
                    await client.releases.get(352665)
            assert error.value.response.status_code == status
            assert clock.sleeps == []
            if "X-Discogs-Ratelimit-Remaining" in headers:
                assert client.ratelimit is not None
                assert client.ratelimit.remaining == int(
                    headers["X-Discogs-Ratelimit-Remaining"]
                )
            await client.releases.get(352665)

        assert clock.sleeps == waits
        assert route.call_count == 2


class TestRetries:
    @pytest.mark.parametrize(
        ("first", "waited"),
        [
            # The window outlasts the backoff: one 60s wait, not 60 plus backoff.
            (respx.MockResponse(503, json={}, headers=SPENT), [60.0]),
            # A 429's own Retry-After is both the retry delay and the window.
            (respx.MockResponse(429, json={}, headers={"Retry-After": "5"}), [5.0]),
        ],
        ids=["503-spent", "429-retry-after"],
    )
    async def test_a_retry_waits_once_for_the_longer_of_delay_and_window(
        self, respx_mock, clock, events, first, waited
    ):
        client = AsyncDiscogs(
            token="test-token",
            max_retries=1,
            pace_requests=True,
            on_request=events.append,
        )
        route = respx_mock.get("/releases/352665").mock(side_effect=[first, _ok()])

        await client.releases.get(352665)

        assert clock.sleeps == waited
        assert route.call_count == 2
        assert [e.attempts for e in events] == [2]

    async def test_a_write_is_paced_but_never_replayed(self, respx_mock, clock, events):
        client = AsyncDiscogs(
            token="test-token",
            max_retries=3,
            pace_requests=True,
            on_request=events.append,
        )
        route = respx_mock.post("/users/u/wants/352665").mock(
            side_effect=[respx.MockResponse(503, json={}, headers=SPENT), _ok()]
        )
        url = "https://api.discogs.com/users/u/wants/352665"

        with pytest.raises(DiscogsAPIError):
            await client._send("POST", url)
        await client._send("POST", url)

        assert route.call_count == 2
        assert clock.sleeps == [60.0]
        assert [e.attempts for e in events] == [1, 1]

    async def test_oauth_signs_after_the_wait(self, respx_mock, clock):
        client = AsyncDiscogs(
            consumer_key="ck",
            consumer_secret="cs",
            access_token="at",
            access_token_secret="ats",
            max_retries=0,
            pace_requests=True,
        )
        order: list[str] = []
        clock_sleep = clock.sleep

        async def sleep(seconds: float) -> None:
            order.append("wait")
            await clock_sleep(seconds)

        def sign() -> str:
            order.append("sign")
            return "OAuth test"

        respx_mock.get("/releases/352665").mock(side_effect=[_ok(SPENT), _ok()])
        with (
            patch("asyncio.sleep", new=AsyncMock(side_effect=sleep)),
            patch.object(client, "_build_oauth_header_for_request", side_effect=sign),
        ):
            await client.releases.get(352665)
            await client.releases.get(352665)

        assert order == ["sign", "wait", "sign"]


class TestNoWait:
    async def test_cache_reads_never_wait(self, respx_mock, clock):
        client = AsyncDiscogs(
            token="test-token", max_retries=0, cache=True, pace_requests=True
        )
        respx_mock.get("/releases/352665").mock(side_effect=[_ok(SPENT)])

        await client.releases.get(352665)
        await client.releases.get(352665)  # a hit
        async with client.cache_only():
            with pytest.raises(CacheMissError):
                await client.releases.get(1)

        assert clock.sleeps == []
        await client.close()

    async def test_a_spent_budget_refuses_without_waiting(
        self, client, respx_mock, clock
    ):
        route = respx_mock.get("/releases/352665").mock(side_effect=[_ok(SPENT)])
        await client.releases.get(352665)

        async with client.request_budget(0):
            with pytest.raises(RequestBudgetExhaustedError):
                await client.releases.get(352665)

        assert clock.sleeps == []
        assert route.call_count == 1


class TestInterrupt:
    async def test_cancel_after_pacing_wait(self, respx_mock, clock):
        route = respx_mock.get("/releases/352665").mock(return_value=_ok(SPENT))

        def check() -> None:
            if clock.sleeps:
                raise InterruptedError

        async with AsyncDiscogs(
            token="t", pace_requests=True, before_send=check
        ) as client:
            await client.releases.get(352665)
            with pytest.raises(InterruptedError):
                await client.releases.get(352665)
        assert clock.sleeps == [60.0]
        assert route.call_count == 1

    async def test_an_interrupted_wait_sends_nothing(self, client, respx_mock, clock):
        route = respx_mock.get("/oauth/identity").respond(
            200, json=make_identity(), headers=SPENT
        )
        await client.user.identity()
        waiting = asyncio.Event()

        async def sleep(seconds: float) -> None:
            waiting.set()
            await asyncio.Event().wait()  # until cancelled

        with patch("asyncio.sleep", new=AsyncMock(side_effect=sleep)):
            task = asyncio.create_task(client.user.identity())
            # Bounded, so a regression that sends without waiting fails, not hangs.
            await asyncio.wait_for(waiting.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert route.call_count == 1

    async def test_an_interrupted_first_wait_under_a_budget_costs_nothing(
        self, client, respx_mock, clock, events
    ):
        route = respx_mock.get("/releases/352665").mock(side_effect=[_ok(SPENT)])
        await client.releases.get(352665)

        with patch("asyncio.sleep", new=AsyncMock(side_effect=asyncio.CancelledError)):
            async with client.request_budget(5) as budget:
                with pytest.raises(asyncio.CancelledError):
                    await client._send("GET", URL)

        assert budget.used == 0
        assert route.call_count == 1
        assert len(events) == 1


class _Gate:
    """A sleep that blocks until released, then advances the clock."""

    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.sleeping = asyncio.Event()
        self.release = asyncio.Event()
        self.task: asyncio.Task | None = None

    async def sleep(self, seconds: float) -> None:
        self.task = asyncio.current_task()
        self.sleeping.set()
        await self.release.wait()
        self.clock.now += seconds


async def _time_out(proxy) -> None:
    """Await *proxy* until the gate holds it, then give up like a timeout."""
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await proxy


class TestAbandonedLookups:
    async def test_a_timed_out_lookup_sends_nothing_after_its_budget_closes(
        self, client, respx_mock, clock, events
    ):
        route = respx_mock.get("/releases/352665").mock(side_effect=[_ok(SPENT)])
        await client.releases.get(352665)
        gate = _Gate(clock)

        with patch("asyncio.sleep", new=AsyncMock(side_effect=gate.sleep)):
            async with client.request_budget(5) as budget:
                await _time_out(client.releases.get(352665))
            gate.release.set()
            assert gate.task is not None
            await asyncio.wait((gate.task,))

        assert gate.task.cancelled()
        assert budget.used == 0
        assert route.call_count == 1
        assert len(events) == 1

    async def test_a_paced_retry_of_an_abandoned_lookup_is_not_sent(
        self, respx_mock, clock, events
    ):
        client = AsyncDiscogs(
            token="test-token",
            max_retries=1,
            pace_requests=True,
            on_request=events.append,
        )
        route = respx_mock.get("/releases/352665").mock(
            side_effect=[
                respx.MockResponse(429, json={}, headers={"Retry-After": "30"})
            ]
        )
        gate = _Gate(clock)

        with patch("asyncio.sleep", new=AsyncMock(side_effect=gate.sleep)):
            async with client.request_budget(5) as budget:
                await _time_out(client.releases.get(352665))
            gate.release.set()
            assert gate.task is not None
            await asyncio.wait((gate.task,))

        assert route.call_count == 1
        assert budget.used == 1
        assert [(e.status_code, e.attempts, e.error) for e in events] == [
            (429, 1, "CancelledError")
        ]

    async def test_another_waiter_keeps_a_paced_lookup_alive(
        self, client, respx_mock, clock
    ):
        route = respx_mock.get("/releases/352665").mock(side_effect=[_ok(SPENT), _ok()])
        await client.releases.get(352665)
        gate = _Gate(clock)
        proxy = client.releases.get(352665)

        async def resolve():
            return await proxy

        with patch("asyncio.sleep", new=AsyncMock(side_effect=gate.sleep)):
            leaving = asyncio.create_task(resolve())
            staying = asyncio.create_task(resolve())
            await asyncio.wait_for(gate.sleeping.wait(), timeout=5)
            leaving.cancel()
            with pytest.raises(asyncio.CancelledError):
                await leaving
            gate.release.set()
            release = await asyncio.wait_for(staying, timeout=5)

        assert release.title == make_release()["title"]
        assert route.call_count == 2

    async def test_an_abandoned_lookup_can_be_awaited_again(
        self, client, respx_mock, clock
    ):
        route = respx_mock.get("/releases/352665").mock(side_effect=[_ok(SPENT), _ok()])
        await client.releases.get(352665)
        gate = _Gate(clock)
        proxy = client.releases.get(352665)

        with patch("asyncio.sleep", new=AsyncMock(side_effect=gate.sleep)):
            await _time_out(proxy)
            stopped = gate.task
            assert stopped is not None
            gate.release.set()
            # At once, while the stopped fetch has not yet ended: a fresh one.
            release = await proxy
            await asyncio.wait((stopped,))

        assert stopped.cancelled()
        assert release.title == make_release()["title"]
        assert route.call_count == 2

    async def test_a_send_nested_in_a_lookup_does_not_make_it_stoppable(
        self, respx_mock, clock
    ):
        paced = AsyncDiscogs(token="test-token", max_retries=0, pace_requests=True)
        respx_mock.get("/oauth/identity").mock(
            side_effect=[
                respx.MockResponse(200, json=make_identity(), headers=SPENT),
                respx.MockResponse(200, json=make_identity()),
            ]
        )
        await paced.user.identity()  # opens the paced client's window
        gate = _Gate(clock)

        async def hook(response):
            await paced.user.identity()  # waits at the gate, in the lookup's task

        client = AsyncDiscogs(
            token="test-token",
            max_retries=0,
            http_client=httpx2.AsyncClient(event_hooks={"response": [hook]}),
        )
        route = respx_mock.get("/releases/352665").mock(side_effect=[_ok()])
        proxy = client.releases.get(352665)

        with patch("asyncio.sleep", new=AsyncMock(side_effect=gate.sleep)):
            await _time_out(proxy)
            lookup = gate.task
            assert lookup is not None
            gate.release.set()
            await asyncio.wait((lookup,))

        assert not lookup.cancelled()
        assert route.call_count == 1
        assert (await proxy).title == make_release()["title"]

    async def test_an_abandoned_lookup_still_sends_a_retry_without_pacing(
        self, respx_mock, clock
    ):
        client = AsyncDiscogs(token="test-token", max_retries=1, pace_requests=True)
        route = respx_mock.get("/releases/352665").mock(
            side_effect=[respx.MockResponse(503, json={}), _ok()]
        )
        gate = _Gate(clock)
        proxy = client.releases.get(352665)

        with patch("asyncio.sleep", new=AsyncMock(side_effect=gate.sleep)):
            await _time_out(proxy)
            gate.release.set()
            assert gate.task is not None
            await asyncio.wait((gate.task,))

        assert not gate.task.cancelled()
        assert route.call_count == 2
        # The fetch finished, so the proxy holds the model.
        assert (await proxy).title == make_release()["title"]
        assert route.call_count == 2

    async def test_a_lookup_abandoned_mid_send_skips_its_paced_retry(
        self, respx_mock, clock, events
    ):
        client = AsyncDiscogs(
            token="test-token",
            max_retries=1,
            pace_requests=True,
            on_request=events.append,
        )
        release = asyncio.Event()
        fetches: list[asyncio.Task] = []

        async def answer(request):
            fetch = asyncio.current_task()
            assert fetch is not None
            fetches.append(fetch)
            await release.wait()
            return respx.MockResponse(429, json={}, headers={"Retry-After": "30"})

        route = respx_mock.get("/releases/352665").mock(side_effect=answer)
        async with client.request_budget(5) as budget:
            await _time_out(client.releases.get(352665))
            release.set()
            await asyncio.wait(fetches)

        assert route.call_count == 1
        assert budget.used == 1
        assert [(e.status_code, e.attempts, e.error) for e in events] == [
            (429, 1, "CancelledError")
        ]

    async def test_a_waiter_of_an_earlier_fetch_keeps_no_later_one_alive(
        self, respx_mock, clock, events
    ):
        client = AsyncDiscogs(
            token="test-token",
            max_retries=0,
            pace_requests=True,
            on_request=events.append,
        )
        route = respx_mock.get("/releases/352665").mock(
            side_effect=[
                respx.MockResponse(429, json={}, headers={"Retry-After": "30"})
            ]
        )
        proxy = client.releases.get(352665)
        # An awaiter of the first fetch that has not resumed since it ended.
        stale = proxy.__await__()
        stale.send(None)
        first = object.__getattribute__(proxy, "_inflight")
        await asyncio.wait((first,))  # its 429 opens a 30-second window
        gate = _Gate(clock)

        with patch("asyncio.sleep", new=AsyncMock(side_effect=gate.sleep)):
            async with client.request_budget(5) as budget:
                await _time_out(proxy)  # a second fetch, waiting for the window
            gate.release.set()
            assert gate.task is not None
            await asyncio.wait((gate.task,))
        stale.close()

        assert gate.task.cancelled()
        assert budget.used == 0
        assert route.call_count == 1
