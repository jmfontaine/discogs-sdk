# This file is auto-generated from the async version.
# Do not edit directly — edit the corresponding file in _async/ instead.

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any, Generic, TypeVar

import httpx2
from pydantic import BaseModel

from discogs_sdk._base_client import expect_json, malformed_body
from discogs_sdk._exceptions import DiscogsError
from discogs_sdk._page_result import PageResult

if TYPE_CHECKING:
    from discogs_sdk._sync._client import Discogs
T = TypeVar("T", bound=BaseModel)
# The documented pagination counts: page number, page size, items, pages.
_COUNTS = ("page", "per_page", "items", "pages")


def _page_key(value: object) -> str | None:
    """*value*, a ``page`` parameter, as the key a fetched page is recorded under.

    Decimal digits compare by value, so ``01`` and ``1`` are the same page.
    """
    if value is None:
        return None
    text = str(value)
    # Stripped rather than converted: int() refuses digit strings over 4300 long.
    return text.lstrip("0") or "0" if text.isascii() and text.isdigit() else text


class SyncPage(Generic[T]):
    """Auto-paging iterator over Discogs paginated responses.

    Discogs pagination format::

        {
            "pagination": {"page": 1, "pages": 5, "urls": {"next": "..."}},
            "<items_key>": [...]
        }

    Give exactly one of ``items_key`` and ``items_path``: ``items_key`` names
    the items list at the top of the body, and ``items_path`` lists the keys
    to traverse into a nested body (e.g. submissions), the last one naming the
    list::

        {"submissions": {"releases": [...]}}
        items_path=["submissions", "releases"]

    Passing both, neither, or an empty ``items_path`` raises ``ValueError``.

    A body of any other shape raises ``DiscogsError`` and leaves the iterator
    where it was, and so does a count in ``pagination`` (``page``, ``per_page``,
    ``items``, ``pages``) that is neither an integer nor null, or a link in
    ``pagination.urls`` that is neither a string nor null. An absent
    ``pagination`` means no next page, an absent or null count or link means
    none, and an absent items key, at any depth, is an empty page.

    A ``next`` link that leads back to a page this iterator already fetched,
    by its URL or by its ``page`` number, raises ``DiscogsError`` before any
    request, and again on every later call.

    A page is a single-pass iterator for one consumer. Several tasks or threads
    iterating it race on its position and can fetch and yield a page twice, and
    an exhausted page yields nothing more; call ``.list()`` or ``search()``
    again for each consumer and each pass.
    """

    def __init__(
        self,
        client: Discogs,
        path: str,
        model_cls: type[T],
        items_key: str | None = None,
        *,
        params: dict[str, Any] | None = None,
        items_path: list[str] | None = None,
    ) -> None:
        # The flat items key is a path of one step, so one traversal serves both.
        if items_key is not None and items_path is None:
            self._items_path = [items_key]
        elif items_key is None and items_path:
            self._items_path = list(items_path)
        else:
            raise ValueError(
                "pass exactly one of items_key or items_path, and items_path must not be empty"
            )
        self._client = client
        self._path = path
        self._params = {"page": 1, **(params or {})}
        self._model_cls = model_cls
        self._items: list[T] = []
        self._index = 0
        # The links of the last page fetched. Its "next" link is the only source
        # of the successor URL: until a page arrives there is none, and the
        # listing's own URL is requested; after one, a missing, null or empty
        # link ends iteration once the buffer is used up.
        self._urls: dict[str, str | None] = {}
        self._first_page_fetched = False
        self._page_number: int | None = None
        self._per_page: int | None = None
        self._total_items: int | None = None
        self._total_pages: int | None = None
        # The URL sent and the page number of every page iteration has fetched,
        # so a next link back to one of them raises instead of looping. The first
        # page's URL is built from parameters, never taken from a link, so a link
        # back to it may differ in its other parameters: the number catches it.
        self._fetched_urls: set[str] = set()
        self._fetched_pages: set[str] = set()

    def _fetch_page(self) -> None:
        """Replace the buffer with the next page: the first, then each successor."""
        params: Mapping[str, Any] | None
        page_number: str | None
        next_link = self._urls.get("next")
        if next_link:
            url = self._client._resolve_next_url(next_link)
            link = httpx2.URL(url)
            page_number = _page_key(link.params.get("page"))
            params = None
            if self._client._http_client.params:
                # httpx2 replaces a URL's query with an injected client's default
                # parameters, so the link's query goes in as parameters for it to
                # merge into them, the link winning on a shared name. That
                # re-encodes the query, so a link is otherwise sent as it is.
                url = str(link.copy_with(query=None))
                params = link.params
        else:
            url = self._client._build_url(self._path)
            params = self._params
        # Exactly the URL the request goes to, the client's defaults included.
        sent = self._client._http_client.build_request("GET", url, params=params).url
        requested = str(sent)
        if not next_link:
            # The listing's own page parameter, as sent: a value such as ["1"]
            # goes out as page=1.
            page_number = _page_key(sent.params.get("page"))
        elif requested in self._fetched_urls or page_number in self._fetched_pages:
            # Before the request: following the link would yield that page's
            # items again, and an empty page linking to itself would never end.
            which = "" if page_number is None else f" (page {page_number})"
            raise DiscogsError(
                f"GET {self._path}: the next link leads back to a page this iterator already fetched{which}, so pagination would never end"
            )
        # The whole page, envelope and items, is parsed inside _send, so a page
        # that fails is neither cached nor served from the cache.
        pagination, urls, items = self._client._send(
            "GET", url, params=params, parse=self._parse_page
        )
        # Commit only once the whole page has parsed: a page that raises above
        # leaves the paginator as it was, so the next call requests it again.
        self._page_number = pagination.get("page")
        self._per_page = pagination.get("per_page")
        self._total_items = pagination.get("items")
        self._total_pages = pagination.get("pages")
        self._urls = urls
        self._items = items
        self._index = 0
        self._first_page_fetched = True
        self._fetched_urls.add(requested)
        if page_number is not None:
            self._fetched_pages.add(page_number)

    def _parse_page(
        self, data: Any
    ) -> tuple[dict[str, Any], dict[str, str | None], list[T]]:
        """Return a page body's ``pagination``, its ``urls`` and its items."""
        path = self._path
        body = expect_json(path, "response body", data, dict)
        # An absent "pagination" means no metadata and no next page.
        pagination = expect_json(path, '"pagination"', body.get("pagination", {}), dict)
        for key in _COUNTS:
            count = pagination.get(key)
            # A JSON boolean decodes to bool, which is an int to isinstance.
            if count is not None and type(count) is not int:
                raise malformed_body(
                    path, f'"pagination.{key}"', count, "an integer or null"
                )
        # The reference documents first/prev/next/last; only "next" drives the
        # iterator, but all four are worth surfacing. Null or empty means none.
        urls = expect_json(
            path, '"pagination.urls"', pagination.get("urls") or {}, dict
        )
        for key, link in urls.items():
            # A null link is kept as None: that page does not exist.
            if link is not None and (not isinstance(link, str)):
                raise malformed_body(
                    path, f'"pagination.urls.{key}"', link, "a string or null"
                )
        # An absent key at any depth is an empty page: a page of
        # /users/{username}/submissions can carry only some categories.
        keys = self._items_path
        container: dict[str, Any] = body
        raw_items: list[Any] = []
        for depth, key in enumerate(keys, start=1):
            if key not in container:
                break
            # No quotes inside the replacement field: ast.unparse renders those
            # differently across 3.13 patch releases, which breaks the sync check.
            step = ".".join(keys[:depth])
            name = f'"{step}"'
            if depth < len(keys):
                container = expect_json(path, name, container[key], dict)
            else:
                raw_items = expect_json(path, name, container[key], list)
        items = [self._model_cls.model_validate(item) for item in raw_items]
        return (pagination, urls, items)

    def fetch(self) -> PageResult[T]:
        """Fetch the page this listing was created for with one logical GET.

        That is the page and page size given to ``.list()`` or ``search()``
        (``page`` defaults to 1), never the page iteration has reached. The
        result is a new ``PageResult`` snapshot; reading it sends nothing.

        ``fetch()`` leaves this object alone: its position, buffered items and
        metadata properties stay as they were, so it can be called any number of
        times before, during or after iteration without changing what iteration
        yields. The request goes through the cache, ``on_request`` and the retry
        policy like any other, and the body is checked the same way as during
        iteration: a malformed envelope raises ``DiscogsError`` and an item that
        fails validation raises Pydantic's ``ValidationError``.
        """
        pagination, urls, items = self._client._send(
            "GET",
            self._client._build_url(self._path),
            params=self._params,
            parse=self._parse_page,
        )
        return PageResult(
            items=items,
            page=pagination.get("page"),
            per_page=pagination.get("per_page"),
            total_items=pagination.get("items"),
            total_pages=pagination.get("pages"),
            urls=dict(urls),
        )

    @property
    def page(self) -> int | None:
        """Current page number, or ``None`` if no page has been fetched yet."""
        return self._page_number

    @property
    def per_page(self) -> int | None:
        """Number of items per page, or ``None`` if no page has been fetched yet."""
        return self._per_page

    @property
    def total_items(self) -> int | None:
        """Total number of items across all pages, or ``None`` if no page has been fetched yet."""
        return self._total_items

    @property
    def total_pages(self) -> int | None:
        """Total number of pages, or ``None`` if no page has been fetched yet."""
        return self._total_pages

    @property
    def first_url(self) -> str | None:
        """URL of the first page, or ``None`` when the response omits it."""
        return self._urls.get("first")

    @property
    def prev_url(self) -> str | None:
        """URL of the previous page, or ``None`` when the response omits it."""
        return self._urls.get("prev")

    @property
    def next_url(self) -> str | None:
        """The next link as received, or ``None`` until iteration fetches a page.

        After that, ``None`` or ``""`` means no next page.
        """
        return self._urls.get("next")

    @property
    def last_url(self) -> str | None:
        """URL of the last page, or ``None`` when the response omits it."""
        return self._urls.get("last")

    def __iter__(self) -> Iterator[T]:
        return self

    def __next__(self) -> T:
        # The buffer is empty before the first page and after each page is used
        # up. A page can carry none of the selected items and still have
        # successors: /users/{username}/submissions splits each page into
        # releases, artists and labels, so one category is often empty mid-run.
        # Keep fetching until an item turns up or a fetched page offers no next.
        while self._index >= len(self._items):
            if self._first_page_fetched and (not self._urls.get("next")):
                raise StopIteration
            self._fetch_page()
        item = self._items[self._index]
        self._index += 1
        return item
