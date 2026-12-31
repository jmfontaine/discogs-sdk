"""Tests for AsyncPage."""

from __future__ import annotations

import re

import httpx2
import pydantic
import pytest
import respx

from discogs_sdk import AsyncDiscogs
from discogs_sdk._async._paginator import AsyncPage
from discogs_sdk._exceptions import DiscogsAPIError, DiscogsError
from discogs_sdk.models.release import Release
from tests.conftest import (
    BASE_URL,
    make_paginated_response,
    make_release,
    mock_router,
)

RELEASES = f"{BASE_URL}/releases"
ARTIST_RELEASES = f"{BASE_URL}/artists/3857/releases"
SUBMISSIONS = f"{BASE_URL}/users/trent_reznor/submissions"
# The query differs from page 1's in more than the page number, so neither a
# repeat of the first request nor a page + 1 rebuild can produce it.
RELEASES_PAGE_2 = f"{RELEASES}?page=2&per_page=1"


class TestSinglePage:
    async def test_iterates_all_items(self, client, respx_mock):
        items = [make_release(id=i, title=f"R{i}") for i in range(3)]
        respx_mock.get("/releases").respond(
            200, json=make_paginated_response("releases", items)
        )
        page = AsyncPage(
            client=client,
            path="/releases",
            params={},
            model_cls=Release,
            items_key="releases",
        )
        results = [item async for item in page]
        assert len(results) == 3
        assert all(isinstance(r, Release) for r in results)

    async def test_stops_after_single_page(self, client, respx_mock):
        respx_mock.get("/releases").respond(
            200, json=make_paginated_response("releases", [make_release()])
        )
        page = AsyncPage(
            client=client,
            path="/releases",
            params={},
            model_cls=Release,
            items_key="releases",
        )
        results = [item async for item in page]
        assert len(results) == 1
        assert respx_mock.calls.call_count == 1


class TestMultiPage:
    async def test_follows_next_url(self, client, respx_mock):
        page1 = make_paginated_response(
            "releases",
            [make_release(id=1, title="R1")],
            page=1,
            pages=2,
            next_url=RELEASES_PAGE_2,
        )
        page2 = make_paginated_response(
            "releases",
            [make_release(id=2, title="R2")],
            page=2,
            pages=2,
        )
        responses = iter(
            [
                respx.MockResponse(200, json=page1),
                respx.MockResponse(200, json=page2),
            ]
        )
        route = respx_mock.get("/releases").mock(
            side_effect=lambda req: next(responses)
        )
        page = AsyncPage(
            client=client,
            path="/releases",
            params={},
            model_cls=Release,
            items_key="releases",
        )
        results = [item async for item in page]
        assert len(results) == 2
        assert results[0].id == 1
        assert results[1].id == 2
        assert [str(call.request.url) for call in route.calls] == [
            f"{RELEASES}?page=1",
            RELEASES_PAGE_2,
        ]


class TestEmptyPage:
    async def test_empty_yields_nothing(self, client, respx_mock):
        respx_mock.get("/releases").respond(
            200, json=make_paginated_response("releases", [])
        )
        page = AsyncPage(
            client=client,
            path="/releases",
            params={},
            model_cls=Release,
            items_key="releases",
        )
        results = [item async for item in page]
        assert results == []


class TestEmptyNextPage:
    async def test_next_url_returns_empty_items(self, client, respx_mock):
        """When page 1 has a next_url but page 2 returns empty items, iteration stops."""
        page1 = make_paginated_response(
            "releases",
            [make_release(id=1, title="R1")],
            page=1,
            pages=2,
            next_url=RELEASES_PAGE_2,
        )
        page2 = make_paginated_response("releases", [], page=2, pages=2)
        responses = iter(
            [
                respx.MockResponse(200, json=page1),
                respx.MockResponse(200, json=page2),
            ]
        )
        route = respx_mock.get("/releases").mock(
            side_effect=lambda req: next(responses)
        )
        page = AsyncPage(
            client=client,
            path="/releases",
            params={},
            model_cls=Release,
            items_key="releases",
        )
        results = [item async for item in page]
        assert len(results) == 1
        assert results[0].id == 1
        assert [str(call.request.url) for call in route.calls] == [
            f"{RELEASES}?page=1",
            RELEASES_PAGE_2,
        ]


class TestItemsPath:
    async def test_nested_items_path(self, client, respx_mock):
        body = {
            "pagination": {"page": 1, "pages": 1, "urls": {}},
            "submissions": {"releases": [make_release(id=1), make_release(id=2)]},
        }
        respx_mock.get("/users/trent_reznor/submissions").respond(200, json=body)
        page = AsyncPage(
            client=client,
            path="/users/trent_reznor/submissions",
            params={},
            model_cls=Release,
            items_path=["submissions", "releases"],
        )
        results = [item async for item in page]
        assert len(results) == 2

    async def test_missing_items_path_key(self, client, respx_mock):
        body = {"pagination": {"page": 1, "pages": 1, "urls": {}}}
        respx_mock.get("/users/trent_reznor/submissions").respond(200, json=body)
        page = AsyncPage(
            client=client,
            path="/users/trent_reznor/submissions",
            params={},
            model_cls=Release,
            items_path=["submissions", "releases"],
        )
        results = [item async for item in page]
        assert results == []


class TestItemsArguments:
    @pytest.mark.parametrize(
        "items",
        [
            pytest.param(
                {"items_key": "releases", "items_path": ["submissions", "releases"]},
                id="both",
            ),
            pytest.param({}, id="neither"),
            pytest.param({"items_path": []}, id="empty-path"),
            pytest.param(
                {"items_key": "releases", "items_path": []}, id="key-and-empty"
            ),
        ],
    )
    def test_requires_exactly_one(self, client, items):
        with pytest.raises(ValueError, match="items_key.*items_path"):
            AsyncPage(client=client, path="/releases", model_cls=Release, **items)


class TestErrors:
    async def test_error_on_first_page(self, no_retry_client, respx_mock):
        respx_mock.get("/releases").respond(500, json={"message": "Server Error"})
        page = AsyncPage(
            client=no_retry_client,
            path="/releases",
            params={},
            model_cls=Release,
            items_key="releases",
        )
        with pytest.raises(DiscogsAPIError):
            async for _ in page:
                pass

    async def test_error_on_second_page(self, no_retry_client, respx_mock):
        page1 = make_paginated_response(
            "releases",
            [make_release(id=1, title="R1")],
            page=1,
            pages=2,
            next_url=RELEASES_PAGE_2,
        )
        error_response = respx.MockResponse(500, json={"message": "Server Error"})
        responses = iter([respx.MockResponse(200, json=page1), error_response])
        route = respx_mock.get("/releases").mock(
            side_effect=lambda req: next(responses)
        )
        page = AsyncPage(
            client=no_retry_client,
            path="/releases",
            params={},
            model_cls=Release,
            items_key="releases",
        )
        with pytest.raises(DiscogsAPIError):
            async for _ in page:
                pass
        assert [str(call.request.url) for call in route.calls] == [
            f"{RELEASES}?page=1",
            RELEASES_PAGE_2,
        ]


class TestPaginationMetadata:
    async def test_none_before_fetch(self, client):
        page = AsyncPage(
            client=client,
            path="/releases",
            params={},
            model_cls=Release,
            items_key="releases",
        )
        assert page.page is None
        assert page.total_pages is None
        assert page.total_items is None
        assert page.per_page is None

    async def test_populated_after_first_iteration(self, client, respx_mock):
        respx_mock.get("/releases").respond(
            200,
            json=make_paginated_response(
                "releases",
                [make_release()],
                page=1,
                pages=3,
                per_page=25,
                total_items=75,
            ),
        )
        page = AsyncPage(
            client=client,
            path="/releases",
            params={},
            model_cls=Release,
            items_key="releases",
        )
        async for _ in page:
            break
        assert page.page == 1
        assert page.total_pages == 3
        assert page.total_items == 75
        assert page.per_page == 25

    async def test_exposes_every_documented_url(self, client, respx_mock):
        body = make_paginated_response("releases", [make_release()])
        body["pagination"]["urls"] = {
            "first": f"{BASE_URL}/releases?page=1",
            "prev": f"{BASE_URL}/releases?page=1",
            "next": f"{BASE_URL}/releases?page=3",
            "last": f"{BASE_URL}/releases?page=30",
        }
        respx_mock.get("/releases").respond(200, json=body)
        page = AsyncPage(
            client=client,
            path="/releases",
            params={},
            model_cls=Release,
            items_key="releases",
        )
        await anext(aiter(page))
        assert page.first_url == f"{BASE_URL}/releases?page=1"
        assert page.prev_url == f"{BASE_URL}/releases?page=1"
        assert page.next_url == f"{BASE_URL}/releases?page=3"
        assert page.last_url == f"{BASE_URL}/releases?page=30"

    async def test_urls_are_none_on_a_single_page(self, client, respx_mock):
        respx_mock.get("/releases").respond(
            200, json=make_paginated_response("releases", [make_release()])
        )
        page = AsyncPage(
            client=client,
            path="/releases",
            params={},
            model_cls=Release,
            items_key="releases",
        )
        await anext(aiter(page))
        assert page.first_url is None
        assert page.prev_url is None
        assert page.next_url is None
        assert page.last_url is None

    async def test_updates_across_pages(self, client, respx_mock):
        page1 = make_paginated_response(
            "releases",
            [make_release(id=1)],
            page=1,
            pages=2,
            per_page=1,
            total_items=2,
            next_url=RELEASES_PAGE_2,
        )
        page2 = make_paginated_response(
            "releases",
            [make_release(id=2)],
            page=2,
            pages=2,
            per_page=1,
            total_items=2,
        )
        responses = iter(
            [respx.MockResponse(200, json=page1), respx.MockResponse(200, json=page2)]
        )
        route = respx_mock.get("/releases").mock(
            side_effect=lambda req: next(responses)
        )
        page = AsyncPage(
            client=client,
            path="/releases",
            params={},
            model_cls=Release,
            items_key="releases",
        )
        results = [item async for item in page]
        assert len(results) == 2
        assert page.page == 2
        assert page.total_pages == 2
        assert page.total_items == 2
        assert page.per_page == 1
        assert [str(call.request.url) for call in route.calls] == [
            f"{RELEASES}?page=1",
            RELEASES_PAGE_2,
        ]


class TestPageParam:
    async def test_page_overrides_default(self, client, respx_mock):
        """When page is passed in params, it overrides the default page=1."""
        respx_mock.get("/releases").respond(
            200,
            json=make_paginated_response("releases", [make_release()], page=3, pages=5),
        )
        page = AsyncPage(
            client=client,
            path="/releases",
            params={"page": 3},
            model_cls=Release,
            items_key="releases",
        )
        async for _ in page:
            break
        assert page.page == 3
        request = respx_mock.calls.last.request
        assert request.url.params["page"] == "3"

    async def test_per_page_passed_through(self, client, respx_mock):
        """per_page param is sent to the API."""
        respx_mock.get("/releases").respond(
            200,
            json=make_paginated_response("releases", [make_release()], per_page=10),
        )
        page = AsyncPage(
            client=client,
            path="/releases",
            params={"per_page": 10},
            model_cls=Release,
            items_key="releases",
        )
        async for _ in page:
            break
        assert page.per_page == 10
        request = respx_mock.calls.last.request
        assert request.url.params["per_page"] == "10"


class TestCustomItemsKey:
    async def test_custom_key(self, client, respx_mock):
        respx_mock.get("/wants").respond(
            200,
            json=make_paginated_response(
                "wants", [{"id": 1, "basic_information": {"id": 1}}]
            ),
        )
        from discogs_sdk.models.wantlist import Want

        page = AsyncPage(
            client=client, path="/wants", params={}, model_cls=Want, items_key="wants"
        )
        results = [item async for item in page]
        assert len(results) == 1


def _submissions_url(page: int) -> str:
    """URL of submissions page *page*.

    Page 1 as the SDK builds it; later pages as Discogs links them, with a
    per_page the first request never sends.
    """
    if page == 1:
        return f"{SUBMISSIONS}?page=1"
    return f"{SUBMISSIONS}?page={page}&per_page=1"


def _submissions_page(
    page: int, pages: int, *, releases: list[dict], artists: list[dict] | None = None
) -> dict:
    body: dict = {
        "pagination": {
            "page": page,
            "pages": pages,
            "per_page": 1,
            "items": 2,
            "urls": {},
        },
        "submissions": {"releases": releases, "artists": artists or []},
    }
    if page < pages:
        body["pagination"]["urls"]["next"] = _submissions_url(page + 1)
    return body


class TestEmptySelectedCategories:
    """An empty selected category must not truncate iteration."""

    async def test_continues_past_an_empty_middle_page(self, client, respx_mock):
        pages = [
            _submissions_page(
                1, 3, releases=[make_release(id=1, title="Pretty Hate Machine")]
            ),
            _submissions_page(
                2, 3, releases=[], artists=[{"id": 3857, "name": "Nine Inch Nails"}]
            ),
            _submissions_page(
                3, 3, releases=[make_release(id=2, title="The Downward Spiral")]
            ),
        ]
        responses = iter(pages)
        route = respx_mock.get("/users/trent_reznor/submissions").mock(
            side_effect=lambda req: respx.MockResponse(200, json=next(responses))
        )

        titles = [
            item.title
            async for item in client.users.get("trent_reznor").submissions.list()
        ]

        assert titles == ["Pretty Hate Machine", "The Downward Spiral"]
        assert [str(call.request.url) for call in route.calls] == [
            _submissions_url(n) for n in (1, 2, 3)
        ]

    async def test_continues_past_consecutive_empty_pages(self, client, respx_mock):
        pages = [
            _submissions_page(1, 4, releases=[]),
            _submissions_page(2, 4, releases=[]),
            _submissions_page(3, 4, releases=[]),
            _submissions_page(4, 4, releases=[make_release(id=2, title="The Fragile")]),
        ]
        responses = iter(pages)
        route = respx_mock.get("/users/trent_reznor/submissions").mock(
            side_effect=lambda req: respx.MockResponse(200, json=next(responses))
        )

        titles = [
            item.title
            async for item in client.users.get("trent_reznor").submissions.list()
        ]

        assert titles == ["The Fragile"]
        assert [str(call.request.url) for call in route.calls] == [
            _submissions_url(n) for n in (1, 2, 3, 4)
        ]

    async def test_empty_final_page_terminates_and_stays_exhausted(
        self, client, respx_mock
    ):
        pages = [
            _submissions_page(1, 2, releases=[make_release(id=1, title="Broken")]),
            _submissions_page(2, 2, releases=[]),
        ]
        responses = iter(pages)
        route = respx_mock.get("/users/trent_reznor/submissions").mock(
            side_effect=lambda req: respx.MockResponse(200, json=next(responses))
        )

        page = client.users.get("trent_reznor").submissions.list()
        assert [item.title async for item in page] == ["Broken"]
        assert [str(call.request.url) for call in route.calls] == [
            _submissions_url(n) for n in (1, 2)
        ]

        with pytest.raises(StopAsyncIteration):
            await page.__anext__()
        assert route.call_count == 2

    async def test_failure_on_a_later_page_propagates(
        self, no_retry_client, respx_mock
    ):
        responses = iter(
            [
                respx.MockResponse(200, json=_submissions_page(1, 3, releases=[])),
                respx.MockResponse(502, html="<html>Bad Gateway</html>"),
            ]
        )
        route = respx_mock.get("/users/trent_reznor/submissions").mock(
            side_effect=lambda req: next(responses)
        )

        with pytest.raises(DiscogsAPIError) as exc_info:
            _ = [
                item
                async for item in no_retry_client.users.get(
                    "trent_reznor"
                ).submissions.list()
            ]

        # Truncation would have looked like success.
        assert exc_info.value.status_code == 502
        assert [str(call.request.url) for call in route.calls] == [
            _submissions_url(n) for n in (1, 2)
        ]


def _artist_release(id: int | str, title: str) -> dict:
    return {"id": id, "title": title, "type": "release"}


def _serve(respx_mock, path: str, bodies: list[object]) -> respx.Route:
    responses = iter(bodies)
    return respx_mock.get(path).mock(
        side_effect=lambda req: respx.MockResponse(200, json=next(responses))
    )


class TestPageThatFailsValidation:
    """A page whose items fail validation leaves the paginator as it was."""

    async def test_failed_later_page_is_requested_again(self, client, respx_mock):
        route = _serve(
            respx_mock,
            "/artists/3857/releases",
            [
                make_paginated_response(
                    "releases",
                    [_artist_release(3719, "Broken")],
                    page=1,
                    pages=2,
                    next_url=f"{ARTIST_RELEASES}?page=2",
                ),
                make_paginated_response(
                    "releases", [_artist_release("bad", "The Fragile")], page=2, pages=2
                ),
                make_paginated_response(
                    "releases",
                    [_artist_release(352665, "The Downward Spiral")],
                    page=2,
                    pages=2,
                ),
            ],
        )
        page = client.artists.get(3857).releases.list()

        assert (await anext(page)).title == "Broken"
        with pytest.raises(pydantic.ValidationError):
            await anext(page)

        assert page.page == 1
        assert page.total_pages == 2
        assert page.next_url == f"{ARTIST_RELEASES}?page=2"

        assert (await anext(page)).id == 352665
        with pytest.raises(StopAsyncIteration):
            await anext(page)
        assert [str(call.request.url) for call in route.calls] == [
            f"{ARTIST_RELEASES}?page=1",
            f"{ARTIST_RELEASES}?page=2",
            f"{ARTIST_RELEASES}?page=2",
        ]

    async def test_failed_first_page_is_requested_again(self, client, respx_mock):
        route = _serve(
            respx_mock,
            "/artists/3857/releases",
            [
                make_paginated_response(
                    "releases",
                    [_artist_release("bad", "Pretty Hate Machine")],
                    page=1,
                    pages=2,
                    next_url=f"{ARTIST_RELEASES}?page=2",
                ),
                make_paginated_response(
                    "releases",
                    [_artist_release(352665, "The Downward Spiral")],
                    page=1,
                    pages=1,
                ),
            ],
        )
        page = client.artists.get(3857).releases.list()

        with pytest.raises(pydantic.ValidationError):
            await anext(page)

        assert page.page is None
        assert page.per_page is None
        assert page.total_items is None
        assert page.total_pages is None
        assert page.next_url is None

        assert [item.id async for item in page] == [352665]
        assert [str(call.request.url) for call in route.calls] == [
            f"{ARTIST_RELEASES}?page=1",
            f"{ARTIST_RELEASES}?page=1",
        ]

    async def test_failed_middle_page_of_submissions_is_not_skipped(
        self, client, respx_mock
    ):
        route = _serve(
            respx_mock,
            "/users/trent_reznor/submissions",
            [
                _submissions_page(
                    1, 3, releases=[make_release(id=1, title="Pretty Hate Machine")]
                ),
                _submissions_page(
                    2, 3, releases=[{**make_release(id=2, title="Broken"), "id": "bad"}]
                ),
                _submissions_page(2, 3, releases=[make_release(id=2, title="Broken")]),
                _submissions_page(
                    3, 3, releases=[make_release(id=3, title="The Downward Spiral")]
                ),
            ],
        )
        page = client.users.get("trent_reznor").submissions.list()

        assert (await anext(page)).title == "Pretty Hate Machine"
        with pytest.raises(pydantic.ValidationError):
            await anext(page)

        assert [item.title async for item in page] == [
            "Broken",
            "The Downward Spiral",
        ]
        assert [str(call.request.url) for call in route.calls] == [
            _submissions_url(n) for n in (1, 2, 2, 3)
        ]


PAGINATION = {"page": 1, "pages": 1, "per_page": 50, "items": 1, "urls": {}}


def _list(client: AsyncDiscogs, endpoint: str) -> AsyncPage:
    if endpoint == "submissions":
        return client.users.get("trent_reznor").submissions.list()
    return client.artists.get(3857).releases.list()


class TestMalformedEnvelope:
    """A body of the wrong shape raises DiscogsError naming the key and the type."""

    @pytest.mark.parametrize(
        ("endpoint", "body", "message"),
        [
            pytest.param(
                "submissions",
                {"pagination": PAGINATION, "submissions": None},
                '"submissions" is null, expected an object',
                id="null-path-step",
            ),
            pytest.param(
                "submissions",
                {"pagination": PAGINATION, "submissions": []},
                '"submissions" is an array, expected an object',
                id="array-path-step",
            ),
            pytest.param(
                "submissions",
                {"pagination": PAGINATION, "submissions": {"releases": {"id": 1}}},
                '"submissions.releases" is an object, expected an array',
                id="object-final-path-step",
            ),
            pytest.param(
                "releases",
                {"pagination": PAGINATION, "releases": None},
                '"releases" is null, expected an array',
                id="null-items-key",
            ),
            pytest.param(
                "releases",
                {"pagination": PAGINATION, "releases": "The Fragile"},
                '"releases" is a string, expected an array',
                id="string-items-key",
            ),
            pytest.param(
                "releases",
                {"pagination": None, "releases": []},
                '"pagination" is null, expected an object',
                id="null-pagination",
            ),
            pytest.param(
                "releases",
                {"pagination": {**PAGINATION, "urls": "next"}, "releases": []},
                '"pagination.urls" is a string, expected an object',
                id="string-pagination-urls",
            ),
            pytest.param(
                "releases",
                [{"id": 352665, "title": "The Downward Spiral", "type": "release"}],
                "response body is an array, expected an object",
                id="array-body",
            ),
            pytest.param(
                "releases",
                {"pagination": {**PAGINATION, "page": True}, "releases": []},
                '"pagination.page" is a boolean, expected an integer or null',
                id="boolean-page-number",
            ),
            pytest.param(
                "releases",
                {"pagination": {**PAGINATION, "per_page": "50"}, "releases": []},
                '"pagination.per_page" is a string, expected an integer or null',
                id="string-page-size",
            ),
            pytest.param(
                "releases",
                {"pagination": {**PAGINATION, "items": 1.5}, "releases": []},
                '"pagination.items" is a number, expected an integer or null',
                id="float-item-count",
            ),
            pytest.param(
                "releases",
                {"pagination": {**PAGINATION, "pages": {}}, "releases": []},
                '"pagination.pages" is an object, expected an integer or null',
                id="object-page-count",
            ),
            pytest.param(
                "releases",
                {"pagination": {**PAGINATION, "urls": {"next": 2}}, "releases": []},
                '"pagination.urls.next" is a number, expected a string or null',
                id="number-next-link",
            ),
            pytest.param(
                "releases",
                {"pagination": {**PAGINATION, "urls": {"last": []}}, "releases": []},
                '"pagination.urls.last" is an array, expected a string or null',
                id="array-last-link",
            ),
        ],
    )
    async def test_raises_discogs_error(
        self, client, respx_mock, endpoint, body, message
    ):
        page = _list(client, endpoint)
        _serve(respx_mock, page._path, [body])

        with pytest.raises(DiscogsError) as exc_info:
            await anext(page)

        assert str(exc_info.value) == f"GET {page._path}: {message}"
        assert page.page is None

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(
                {"pagination": PAGINATION, "submissions": {"artists": []}},
                id="absent-final-path-step",
            ),
            pytest.param({"submissions": {"releases": []}}, id="absent-pagination"),
            pytest.param(
                {
                    "pagination": {**PAGINATION, "urls": None},
                    "submissions": {"releases": []},
                },
                id="null-pagination-urls",
            ),
        ],
    )
    async def test_tolerated_gaps_yield_an_empty_page(self, client, respx_mock, body):
        route = _serve(respx_mock, "/users/trent_reznor/submissions", [body])

        page = client.users.get("trent_reznor").submissions.list()

        assert [item async for item in page] == []
        assert route.call_count == 1

    async def test_null_counts_and_links_are_none(self, client, respx_mock):
        links = {"first": None, "prev": None, "next": None, "last": None}
        pagination = {"page": None, "per_page": None, "items": None, "pages": None}
        route = _serve(
            respx_mock,
            "/artists/3857/releases",
            [
                {
                    "pagination": {**pagination, "urls": links},
                    "releases": [_artist_release(3719, "Broken")],
                }
            ],
        )
        page = client.artists.get(3857).releases.list()

        assert [item.title async for item in page] == ["Broken"]
        metadata = (page.page, page.per_page, page.total_items, page.total_pages)
        assert metadata == (None,) * 4
        assert (page.first_url, page.prev_url, page.next_url, page.last_url) == (
            (None,) * 4
        )
        assert route.call_count == 1

    async def test_malformed_later_page_leaves_the_paginator_unchanged(
        self, client, respx_mock
    ):
        next_url = f"{ARTIST_RELEASES}?page=2"
        first = make_paginated_response(
            "releases",
            [_artist_release(3719, "Broken")],
            pages=2,
            per_page=1,
            total_items=2,
            next_url=next_url,
        )
        second = make_paginated_response(
            "releases",
            [_artist_release(352665, "The Downward Spiral")],
            page=2,
            pages=2,
            per_page=1,
            total_items=2,
        )
        malformed = {**second, "pagination": {**second["pagination"], "page": False}}
        route = _serve(respx_mock, "/artists/3857/releases", [first, malformed, second])
        page = client.artists.get(3857).releases.list()

        assert (await anext(page)).title == "Broken"
        with pytest.raises(DiscogsError):
            await anext(page)

        metadata = (page.page, page.per_page, page.total_items, page.total_pages)
        assert metadata == (1, 1, 2, 2)
        assert page.next_url == next_url
        assert [item.title async for item in page] == ["The Downward Spiral"]
        assert page.page == 2
        assert route.call_count == 3


PROXY = "https://proxy.example"


@pytest.fixture
def upstream():
    """Catch-all mock on every origin, recording each request's URL and credentials.

    Append the bodies to serve, in order, to the returned list.
    """
    sent: list[tuple[str, str | None]] = []
    bodies: list[dict] = []

    def respond(request):
        sent.append((str(request.url), request.headers.get("Authorization")))
        return respx.MockResponse(200, json=bodies.pop(0))

    with mock_router(base_url=None) as router:
        router.route().mock(side_effect=respond)
        yield sent, bodies


def _two_pages(next_url: str) -> list[dict]:
    return [
        make_paginated_response(
            "releases",
            [make_release(id=1, title="Pretty Hate Machine")],
            page=1,
            pages=2,
            per_page=1,
            next_url=next_url,
        ),
        make_paginated_response(
            "releases",
            [make_release(id=2, title="Broken")],
            page=2,
            pages=2,
            per_page=1,
        ),
    ]


def _releases(client: AsyncDiscogs) -> AsyncPage[Release]:
    return AsyncPage(
        client=client,
        path="/releases",
        params={"per_page": 1},
        model_cls=Release,
        items_key="releases",
    )


class TestNextLinkOrigin:
    """``pagination.urls.next`` comes from the body, so it must not steer requests."""

    async def test_default_base_url_follows_discogs_link(self, upstream):
        sent, bodies = upstream
        next_url = f"{BASE_URL}/releases?page=2&per_page=1"
        bodies.extend(_two_pages(next_url))
        client = AsyncDiscogs(token="test-token")

        titles = [item.title async for item in _releases(client)]

        assert titles == ["Pretty Hate Machine", "Broken"]
        assert sent[1] == (next_url, "Discogs token=test-token")

    async def test_discogs_link_is_rebased_onto_proxy(self, upstream):
        sent, bodies = upstream
        bodies.extend(_two_pages(f"{BASE_URL}/releases?page=2&per_page=1"))
        client = AsyncDiscogs(token="test-token", base_url=PROXY)

        titles = [item.title async for item in _releases(client)]

        assert titles == ["Pretty Hate Machine", "Broken"]
        assert [url for url, _ in sent] == [
            f"{PROXY}/releases?page=1&per_page=1",
            f"{PROXY}/releases?page=2&per_page=1",
        ]

    @pytest.mark.parametrize(
        ("next_url", "expected"),
        [
            (f"{BASE_URL}/releases?page=2", "/releases?page=2"),
            (f"{PROXY}/discogs/releases?page=2", "/releases?page=2"),
            # Host case and an explicit default port do not change the origin.
            ("https://PROXY.Example:443/discogs/releases?page=2", "/releases?page=2"),
            ("https://API.discogs.com:443/releases?page=2", "/releases?page=2"),
            # Only the configured origin carries the base path, at a segment edge.
            (f"{BASE_URL}/discogs/releases?page=2", "/discogs/releases?page=2"),
            (f"{PROXY}/discogsx/releases?page=2", "/discogsx/releases?page=2"),
            # Dot segments resolve before the base path is added, never above it.
            (f"{BASE_URL}/../steal", "/steal"),
            (f"{PROXY}/discogs/../steal", "/steal"),
            (f"{BASE_URL}/./releases?page=2", "/releases?page=2"),
            (f"{PROXY}/./discogs/releases?page=2", "/releases?page=2"),
            # The query string is passed through untouched.
            (
                f"{BASE_URL}/releases?q=a%2Bb&empty=&page=2",
                "/releases?q=a%2Bb&empty=&page=2",
            ),
            (
                f"{BASE_URL}/releases?q=nine%20inch%20nails&q=a,b&page=2",
                "/releases?q=nine%20inch%20nails&q=a,b&page=2",
            ),
        ],
    )
    async def test_link_is_rebased_under_base_path(self, upstream, next_url, expected):
        sent, bodies = upstream
        bodies.extend(_two_pages(next_url))
        client = AsyncDiscogs(token="test-token", base_url=f"{PROXY}/discogs/")

        _ = [item async for item in _releases(client)]

        assert sent[1][0] == f"{PROXY}/discogs{expected}"

    @pytest.mark.parametrize(
        ("base_url", "next_url", "message_end"),
        [
            (BASE_URL, "https://evil.example/steal", "origin https://evil.example"),
            (BASE_URL, "https://user:pw@evil.example/s", "origin https://evil.example"),
            (BASE_URL, "http://api.discogs.com/s", "origin http://api.discogs.com"),
            (
                BASE_URL,
                "https://api.discogs.com:8443/s",
                "origin https://api.discogs.com:8443",
            ),
            (PROXY, "https://evil.example/steal", "origin https://evil.example"),
            (PROXY, "http://proxy.example/s", "origin http://proxy.example"),
            (
                PROXY,
                "https://proxy.example:8443/s",
                "origin https://proxy.example:8443",
            ),
            (BASE_URL, "/releases?page=2", "link without an origin"),
            (BASE_URL, "https://api.discogs.com:99999/s", "malformed pagination link"),
            (BASE_URL, "https://[::1/releases?page=2", "malformed pagination link"),
        ],
    )
    async def test_rejected_link_raises_after_current_page(
        self, upstream, base_url, next_url, message_end
    ):
        sent, bodies = upstream
        bodies.extend(_two_pages(next_url))
        client = AsyncDiscogs(token="test-token", base_url=base_url)
        page = _releases(client)
        titles = []

        with pytest.raises(DiscogsError, match=f"{re.escape(message_end)}$"):
            async for item in page:
                titles.append(item.title)

        assert titles == ["Pretty Hate Machine"]
        assert len(sent) == 1
        assert page.next_url == next_url

    async def test_cache_key_uses_configured_origin(self, upstream):
        sent, bodies = upstream
        bodies.extend(_two_pages(f"{BASE_URL}/releases?page=2&per_page=1"))
        client = AsyncDiscogs(token="test-token", base_url=PROXY, cache=True)
        _ = [item async for item in _releases(client)]

        # Served only if page 2 was stored under the proxy URL, not the link's.
        async with client.cache_only():
            response = await client._send("GET", f"{PROXY}/releases?page=2&per_page=1")
        await client.close()

        assert response.json()["releases"][0]["title"] == "Broken"
        assert len(sent) == 2


class TestInjectedClientDefaultParams:
    """httpx2 swaps a URL's query for an injected client's default parameters."""

    NEXT = f"{BASE_URL}/releases?page=2&per_page=1&q=a%2Bb&q=c&empty="

    async def test_next_page_keeps_its_query_and_the_defaults(self, upstream):
        sent, bodies = upstream
        bodies.extend(_two_pages(self.NEXT))
        defaults = {"client": "app", "page": "1"}
        async with httpx2.AsyncClient(params=defaults) as custom:
            client = AsyncDiscogs(token="test-token", http_client=custom)
            ids = [item.id async for item in _releases(client)]

        assert ids == [1, 2]
        second = httpx2.URL(sent[1][0])
        assert second.copy_with(query=None) == httpx2.URL(RELEASES)
        assert {key: second.params.get_list(key) for key in second.params} == {
            "client": ["app"],
            "page": ["2"],
            "per_page": ["1"],
            "q": ["a+b", "c"],
            "empty": [""],
        }

    async def test_next_page_is_cached_under_the_url_sent(self, upstream):
        sent, bodies = upstream
        bodies.extend(_two_pages(self.NEXT))
        async with httpx2.AsyncClient(params={"client": "app"}) as custom:
            client = AsyncDiscogs(token="test-token", http_client=custom, cache=True)
            _ = [item async for item in _releases(client)]
            async with client.cache_only():
                again = [item.id async for item in _releases(client)]
                # The link's query merged into the defaults, as page 2 was sent.
                link_params = {
                    "page": "2",
                    "per_page": "1",
                    "q": ["a+b", "c"],
                    "empty": "",
                }
                response = await client._send("GET", RELEASES, params=link_params)
            await client.close()

        assert again == [1, 2]
        assert response.json()["releases"][0]["id"] == 2
        assert len(sent) == 2


def _one(release_id: int | None, page: int, next_url: str | None) -> dict:
    """A one-item page of ``_releases`` (none for *release_id* ``None``)."""
    items = [] if release_id is None else [make_release(id=release_id)]
    return make_paginated_response(
        "releases", items, page=page, pages=2, per_page=1, next_url=next_url
    )


FIRST_PAGE = f"{RELEASES}?page=1&per_page=1"
# Page 1, padded past the length int() converts.
PADDED_1 = "0" * 5000 + "1"
CURSOR = f"{RELEASES}?cursor=b"


class TestNextLinkCycle:
    """A next link back to a page this iterator fetched raises before the request."""

    @pytest.mark.parametrize(
        ("bodies", "yielded"),
        [
            # A page linking to its own URL.
            pytest.param([_one(1, 1, FIRST_PAGE)] * 4, [1], id="self-link"),
            # Back to the first page, by number: its URL was built from parameters.
            pytest.param(
                [_one(1, 1, RELEASES_PAGE_2), _one(2, 2, f"{RELEASES}?page=1")] * 2,
                [1, 2],
                id="two-page-cycle",
            ),
            # The same number, written differently.
            pytest.param(
                [_one(1, 1, RELEASES_PAGE_2), _one(2, 2, f"{RELEASES}?page={PADDED_1}")]
                * 2,
                [1, 2],
                id="zero-padded-page",
            ),
            # Back to a followed link without a page number, by URL.
            pytest.param(
                [_one(1, 1, CURSOR), _one(2, 2, CURSOR)] * 2,
                [1, 2],
                id="url-without-page",
            ),
        ],
    )
    async def test_cycle_raises_without_repeating_items(
        self, client, respx_mock, bodies, yielded
    ):
        route = _serve(respx_mock, "/releases", bodies)
        page = _releases(client)
        ids = []

        with pytest.raises(DiscogsError, match="^GET /releases: the next link leads"):
            async for item in page:
                ids.append(item.id)

        assert ids == yielded
        assert route.call_count == len(yielded)
        # It keeps its place: the next call raises again, still without a request.
        with pytest.raises(DiscogsError, match="already fetched"):
            await anext(page)
        assert route.call_count == len(yielded)

    async def test_first_page_number_is_read_as_sent(self, client, respx_mock):
        bodies: list[object] = [
            _one(1, 1, RELEASES_PAGE_2),
            _one(2, 2, f"{RELEASES}?page=1"),
        ] * 2
        route = _serve(respx_mock, "/releases", bodies)
        page = AsyncPage(
            client=client,
            path="/releases",
            # Sent as page=1&per_page=1.
            params={"page": ["1"], "per_page": 1},
            model_cls=Release,
            items_key="releases",
        )
        ids = []

        with pytest.raises(DiscogsError, match=r"already fetched \(page 1\)"):
            async for item in page:
                ids.append(item.id)

        assert ids == [1, 2]
        assert route.call_count == 2

    async def test_empty_self_linked_page_raises_instead_of_spinning(
        self, client, respx_mock
    ):
        route = _serve(respx_mock, "/releases", [_one(None, 1, FIRST_PAGE)] * 4)

        with pytest.raises(DiscogsError, match=r"already fetched \(page 1\)"):
            await anext(_releases(client))

        assert route.call_count == 1

    async def test_fetch_and_a_retried_page_are_not_repeats(
        self, no_retry_client, respx_mock
    ):
        first = respx.MockResponse(200, json=_one(1, 1, RELEASES_PAGE_2))
        route = respx_mock.get("/releases").mock(
            side_effect=[
                first,
                first,
                respx.MockResponse(503),
                respx.MockResponse(200, json=_one(2, 2, None)),
                first,
            ]
        )
        page = _releases(no_retry_client)

        assert [r.id for r in (await page.fetch()).items] == [1]
        assert (await anext(page)).id == 1
        with pytest.raises(DiscogsAPIError):
            await anext(page)
        assert (await anext(page)).id == 2
        assert [r.id for r in (await page.fetch()).items] == [1]
        with pytest.raises(StopAsyncIteration):
            await anext(page)

        assert [str(call.request.url) for call in route.calls] == [
            FIRST_PAGE,
            FIRST_PAGE,
            RELEASES_PAGE_2,
            RELEASES_PAGE_2,
            FIRST_PAGE,
        ]


def _last(urls: dict) -> dict:
    """Page 2 of ``_releases``, with *urls* as its links."""
    body = _one(2, 2, None)
    body["pagination"]["urls"] = urls
    return body


class TestEndOfListing:
    """Iteration ends only once a fetched page offers no usable next link."""

    @pytest.mark.parametrize(
        "urls",
        [
            pytest.param({}, id="absent"),
            pytest.param({"next": None}, id="null"),
            pytest.param({"next": ""}, id="empty"),
        ],
    )
    async def test_last_page_without_a_next_link_stays_exhausted(
        self, client, respx_mock, urls
    ):
        route = _serve(
            respx_mock, "/releases", [_one(1, 1, RELEASES_PAGE_2), _last(urls)]
        )
        page = _releases(client)

        assert [item.id async for item in page] == [1, 2]
        for _ in range(2):
            with pytest.raises(StopAsyncIteration):
                await anext(page)

        assert page.page == 2
        assert page.next_url == urls.get("next")
        assert [str(call.request.url) for call in route.calls] == [
            FIRST_PAGE,
            RELEASES_PAGE_2,
        ]

    async def test_empty_first_page_with_a_next_link_is_followed(
        self, client, respx_mock
    ):
        route = _serve(
            respx_mock,
            "/releases",
            [_one(None, 1, RELEASES_PAGE_2), _one(2, 2, None)],
        )
        page = _releases(client)

        assert [item.id async for item in page] == [2]
        with pytest.raises(StopAsyncIteration):
            await anext(page)

        assert [str(call.request.url) for call in route.calls] == [
            FIRST_PAGE,
            RELEASES_PAGE_2,
        ]

    async def test_empty_first_page_without_a_next_link_is_not_requested_again(
        self, client, respx_mock
    ):
        route = _serve(respx_mock, "/releases", [_one(None, 1, None)])
        page = _releases(client)

        for _ in range(2):
            with pytest.raises(StopAsyncIteration):
                await anext(page)

        assert page.page == 1
        assert route.call_count == 1
