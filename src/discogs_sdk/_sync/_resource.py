# This file is auto-generated from the async version.
# Do not edit directly — edit the corresponding file in _async/ instead.

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import httpx2
from pydantic import BaseModel

from discogs_sdk._base_client import expect_json

if TYPE_CHECKING:
    from discogs_sdk._sync._client import Discogs
_M = TypeVar("_M", bound=BaseModel)


class SyncAPIResource:
    def __init__(self, client: Discogs) -> None:
        self._client = client

    def _get_list(self, path: str, model_cls: type[_M], items_key: str) -> list[_M]:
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

        return self._client._send("GET", self._client._build_url(path), parse=parse)

    def _parse_response(self, response: httpx2.Response, model_cls: type[_M]) -> _M:
        """Return a validated model. Failures already raised in ``_send``."""
        return model_cls.model_validate(response.json())

    def _delete(self, path: str) -> httpx2.Response:
        return self._request("DELETE", path)

    def _get_binary(self, path: str) -> bytes:
        response = self._client._send("GET", self._client._build_url(path))
        return response.content

    def _post(
        self, path: str, *, json: dict[str, Any] | None = None
    ) -> httpx2.Response:
        return self._request("POST", path, json=json)

    def _post_file(
        self, path: str, *, file_path: str | os.PathLike[str]
    ) -> httpx2.Response:
        p = Path(file_path)
        data = p.read_bytes()
        return self._client._send(
            "POST",
            self._client._build_url(path),
            files={"upload": (p.name, data, "text/csv")},
        )

    def _put(self, path: str, *, json: dict[str, Any] | None = None) -> httpx2.Response:
        return self._request("PUT", path, json=json)

    def _request(
        self, method: str, path: str, *, json: dict[str, Any] | None = None
    ) -> httpx2.Response:
        return self._client._send(method, self._client._build_url(path), json=json)


class UserScopedResource(SyncAPIResource):
    """A resource of one user.

    The username stays raw here; each method encodes it where it builds a path.
    """

    def __init__(self, client: Discogs, username: str) -> None:
        super().__init__(client)
        self._username = username


class ReleaseScopedResource(SyncAPIResource):
    """A resource of one release.

    The release id stays raw here; each method encodes it where it builds a path.
    """

    def __init__(self, client: Discogs, release_id: int) -> None:
        super().__init__(client)
        self._release_id = release_id
