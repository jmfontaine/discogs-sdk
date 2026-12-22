"""A three-page artist release listing, for ``fetch()`` on a page iterator."""

from __future__ import annotations

import respx

from tests.conftest import BASE_URL, make_artist_release, make_paginated_response

PATH = "/artists/3857/releases"
PAGES = 3
PER_PAGE = 2


def page_url(page: int) -> str:
    return f"{BASE_URL}{PATH}?page={page}&per_page={PER_PAGE}"


def titles(page: int) -> list[str]:
    return [f"Track {page}.{i}" for i in range(PER_PAGE)]


ALL_TITLES = [t for page in range(1, PAGES + 1) for t in titles(page)]


def serve_three_pages(router: respx.MockRouter) -> respx.Route:
    """Serve a three-page listing, answering by the requested page number."""

    def respond(request):
        page = int(request.url.params.get("page", "1"))
        body = make_paginated_response(
            "releases",
            [
                make_artist_release(id=page * 10 + i, title=title)
                for i, title in enumerate(titles(page))
            ],
            page=page,
            pages=PAGES,
            per_page=PER_PAGE,
            total_items=PAGES * PER_PAGE,
            next_url=page_url(page + 1) if page < PAGES else None,
        )
        return respx.MockResponse(200, json=body)

    return router.get(PATH).mock(side_effect=respond)
