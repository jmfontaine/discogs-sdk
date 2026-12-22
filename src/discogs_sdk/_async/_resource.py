from __future__ import annotations

if True:  # ASYNC
    import asyncio
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import httpx2
from pydantic import BaseModel

from discogs_sdk._base_client import expect_json

if TYPE_CHECKING:
    from discogs_sdk._async._client import AsyncDiscogs

_M = TypeVar("_M", bound=BaseModel)


class AsyncAPIResource:
    def __init__(self, client: AsyncDiscogs) -> None:
        self._client = client

    async def _get_list(
        self, path: str, model_cls: type[_M], items_key: str
    ) -> list[_M]:
        """GET a keyed array and return it validated.

        Validation runs inside ``_send``, so a body that fails is never cached and
        a cached one that fails is never served. A body that is not an object, or
        whose *items_key* is not an array, raises ``DiscogsError``; an absent
        *items_key* is an empty list.
        """

        def parse(data: Any) -> list[_M]:
            body = expect_json(path, "response body", data, dict)
            items = expect_json(path, f'"{items_key}"', body.get(items_key, []), list)
            return [model_cls.model_validate(item) for item in items]

        return await self._client._send(
            "GET", self._client._build_url(path), parse=parse
        )

    def _parse_response(self, response: httpx2.Response, model_cls: type[_M]) -> _M:
        """Return a validated model. Failures already raised in ``_send``."""
        return model_cls.model_validate(response.json())

    async def _delete(self, path: str) -> httpx2.Response:
        return await self._request("DELETE", path)

    async def _get_binary(self, path: str) -> bytes:
        response = await self._client._send("GET", self._client._build_url(path))
        return response.content

    async def _post(
        self, path: str, *, json: dict[str, Any] | None = None
    ) -> httpx2.Response:
        return await self._request("POST", path, json=json)

    async def _post_file(
        self, path: str, *, file_path: str | os.PathLike[str]
    ) -> httpx2.Response:
        p = Path(file_path)
        if True:  # ASYNC
            # Reading a whole CSV would stall every task on the loop.
            data = await asyncio.to_thread(p.read_bytes)
        else:
            data = p.read_bytes()
        return await self._client._send(
            "POST",
            self._client._build_url(path),
            files={"upload": (p.name, data, "text/csv")},
        )

    async def _put(
        self, path: str, *, json: dict[str, Any] | None = None
    ) -> httpx2.Response:
        return await self._request("PUT", path, json=json)

    async def _request(
        self, method: str, path: str, *, json: dict[str, Any] | None = None
    ) -> httpx2.Response:
        return await self._client._send(
            method, self._client._build_url(path), json=json
        )


class UserScopedResource(AsyncAPIResource):
    """A resource of one user.

    The username stays raw here; each method encodes it where it builds a path.
    """

    def __init__(self, client: AsyncDiscogs, username: str) -> None:
        super().__init__(client)
        self._username = username


class ReleaseScopedResource(AsyncAPIResource):
    """A resource of one release.

    The release id stays raw here; each method encodes it where it builds a path.
    """

    def __init__(self, client: AsyncDiscogs, release_id: int) -> None:
        super().__init__(client)
        self._release_id = release_id
