"""Tests for async Collection resource."""

from __future__ import annotations

import json

import pytest
import respx

from discogs_sdk._exceptions import NotFoundError
from discogs_sdk.models.collection import (
    CollectionField,
    CollectionFolder,
    CollectionInstanceCreated,
    CollectionItem,
    CollectionValue,
)
from tests.conftest import (
    make_collection_field,
    make_collection_folder,
    make_collection_instance_created,
    make_collection_item,
    make_collection_value,
    make_paginated_response,
)


class TestCollectionFoldersList:
    async def test_returns_list_not_page(self, client, respx_mock):
        """Non-paginated: returns list[CollectionFolder], not AsyncPage."""
        respx_mock.get("/users/trent_reznor/collection/folders").mock(
            return_value=respx.MockResponse(
                200,
                json={
                    "folders": [
                        make_collection_folder(id=0),
                        make_collection_folder(id=1, name="Custom"),
                    ]
                },
            )
        )
        lazy = client.users.get("trent_reznor")
        result = await lazy.collection.folders.list()
        assert isinstance(result, list)
        assert len(result) == 2
        assert all(isinstance(f, CollectionFolder) for f in result)

    async def test_absent_folders_is_an_empty_list(self, client, respx_mock):
        respx_mock.get("/users/trent_reznor/collection/folders").respond(200, json={})
        lazy = client.users.get("trent_reznor")
        assert await lazy.collection.folders.list() == []


class TestCollectionFoldersGet:
    def test_get_returns_lazy_no_http(self, client, respx_mock):
        lazy = client.users.get("trent_reznor")
        _folder = lazy.collection.folders.get(0)
        assert respx_mock.calls.call_count == 0

    async def test_get_resolves(self, client, respx_mock):
        respx_mock.get("/users/trent_reznor/collection/folders/0").mock(
            return_value=respx.MockResponse(200, json=make_collection_folder())
        )
        lazy = client.users.get("trent_reznor")
        result = await lazy.collection.folders.get(0)
        assert isinstance(result, CollectionFolder)
        assert result.name == "All"


class TestCollectionFoldersCRUD:
    async def test_create(self, client, respx_mock):
        route = respx_mock.post("/users/trent_reznor/collection/folders").mock(
            return_value=respx.MockResponse(
                201, json=make_collection_folder(id=2, name="New")
            )
        )
        lazy = client.users.get("trent_reznor")
        result = await lazy.collection.folders.create(name="New")
        assert isinstance(result, CollectionFolder)
        assert result.name == "New"
        request = route.calls.last.request
        assert json.loads(request.content) == {"name": "New"}
        assert not request.url.params

    async def test_update(self, client, respx_mock):
        route = respx_mock.post("/users/trent_reznor/collection/folders/2").mock(
            return_value=respx.MockResponse(
                200, json=make_collection_folder(id=2, name="Renamed")
            )
        )
        lazy = client.users.get("trent_reznor")
        result = await lazy.collection.folders.update(2, name="Renamed")
        assert result.name == "Renamed"
        request = route.calls.last.request
        assert json.loads(request.content) == {"name": "Renamed"}
        assert not request.url.params

    async def test_delete(self, client, respx_mock):
        respx_mock.delete("/users/trent_reznor/collection/folders/2").mock(
            return_value=respx.MockResponse(204)
        )
        lazy = client.users.get("trent_reznor")
        await lazy.collection.folders.delete(2)

    async def test_delete_error(self, client, respx_mock):
        respx_mock.delete("/users/trent_reznor/collection/folders/999").mock(
            return_value=respx.MockResponse(404, json={"message": "Not Found"})
        )
        lazy = client.users.get("trent_reznor")
        with pytest.raises(NotFoundError):
            await lazy.collection.folders.delete(999)


class TestFolderReleases:
    async def test_list(self, client, respx_mock):
        route = respx_mock.get(
            "/users/trent_reznor/collection/folders/0/releases"
        ).mock(
            return_value=respx.MockResponse(
                200,
                json=make_paginated_response("releases", [make_collection_item()]),
            )
        )
        lazy = client.users.get("trent_reznor")
        folder = lazy.collection.folders.get(0)
        results = [item async for item in folder.releases.list()]
        assert len(results) == 1
        assert isinstance(results[0], CollectionItem)
        # Unset filters are not sent; the paginator only supplies the first page.
        assert dict(route.calls.last.request.url.params) == {"page": "1"}

    async def test_list_sends_every_filter(self, client, respx_mock):
        route = respx_mock.get(
            "/users/trent_reznor/collection/folders/0/releases"
        ).mock(
            return_value=respx.MockResponse(
                200,
                json=make_paginated_response("releases", [make_collection_item()]),
            )
        )
        folder = client.users.get("trent_reznor").collection.folders.get(0)
        _ = [
            item
            async for item in folder.releases.list(
                sort="added", sort_order="desc", page=2, per_page=50
            )
        ]
        params = route.calls.last.request.url.params
        assert params["sort"] == "added"
        assert params["sort_order"] == "desc"
        assert params["page"] == "2"
        assert params["per_page"] == "50"

    async def test_create_returns_the_new_instance_identity(self, client, respx_mock):
        route = respx_mock.post(
            "/users/trent_reznor/collection/folders/1/releases/352665"
        ).mock(
            return_value=respx.MockResponse(
                201, json=make_collection_instance_created(instance_id=20)
            )
        )
        folder = client.users.get("trent_reznor").collection.folders.get(1)

        created = await folder.releases.create(release_id=352665)

        assert isinstance(created, CollectionInstanceCreated)
        assert created.instance_id == 20
        request = route.calls.last.request
        assert request.content == b""
        assert not request.url.params
        assert created.resource_url.endswith("/instances/20")

    async def test_create_error(self, client, respx_mock):
        respx_mock.post("/users/trent_reznor/collection/folders/1/releases/999").mock(
            return_value=respx.MockResponse(404, json={"message": "Not Found"})
        )
        lazy = client.users.get("trent_reznor")
        folder = lazy.collection.folders.get(1)
        with pytest.raises(NotFoundError):
            await folder.releases.create(release_id=999)


class TestFolderReleaseRef:
    def test_get_returns_ref_no_http(self, client, respx_mock):
        lazy = client.users.get("trent_reznor")
        folder = lazy.collection.folders.get(0)
        ref = folder.releases.get(400027)
        assert respx_mock.calls.call_count == 0
        # ref has instances accessor
        _ = ref.instances
        assert respx_mock.calls.call_count == 0


class TestDeepChaining:
    def test_deep_chain_no_http(self, client, respx_mock):
        """folders.get(3).releases.get(rid).instances.get(iid).fields — no HTTP at any step."""
        lazy = client.users.get("trent_reznor")
        folder = lazy.collection.folders.get(3)
        release_ref = folder.releases.get(400027)
        instance_ref = release_ref.instances.get(42)
        _fields = instance_ref.fields
        assert respx_mock.calls.call_count == 0

    async def test_instance_fields_update(self, client, respx_mock):
        route = respx_mock.post(
            "/users/trent_reznor/collection/folders/3/releases/400027/instances/42/fields/1"
        ).mock(return_value=respx.MockResponse(204))
        lazy = client.users.get("trent_reznor")
        folder = lazy.collection.folders.get(3)
        ref = folder.releases.get(400027)
        instance = ref.instances.get(42)
        await instance.fields.update(1, value="Mint (M)")
        assert json.loads(route.calls.last.request.content) == {"value": "Mint (M)"}
        assert not route.calls.last.request.url.params

    async def test_instance_fields_update_error(self, client, respx_mock):
        respx_mock.post(
            "/users/trent_reznor/collection/folders/3/releases/400027/instances/42/fields/1"
        ).mock(return_value=respx.MockResponse(404, json={"message": "Not Found"}))
        lazy = client.users.get("trent_reznor")
        folder = lazy.collection.folders.get(3)
        instance = folder.releases.get(400027).instances.get(42)
        with pytest.raises(NotFoundError):
            await instance.fields.update(1, value="Mint (M)")


class TestCollectionInstances:
    async def test_update(self, client, respx_mock):
        route = respx_mock.post(
            "/users/trent_reznor/collection/folders/0/releases/400027/instances/1"
        ).mock(return_value=respx.MockResponse(204))
        lazy = client.users.get("trent_reznor")
        folder = lazy.collection.folders.get(0)
        ref = folder.releases.get(400027)
        await ref.instances.update(1, rating=4)
        assert json.loads(route.calls.last.request.content) == {"rating": 4}
        assert not route.calls.last.request.url.params

    async def test_update_error(self, client, respx_mock):
        respx_mock.post(
            "/users/trent_reznor/collection/folders/0/releases/400027/instances/1"
        ).mock(return_value=respx.MockResponse(404, json={"message": "Not Found"}))
        lazy = client.users.get("trent_reznor")
        folder = lazy.collection.folders.get(0)
        ref = folder.releases.get(400027)
        with pytest.raises(NotFoundError):
            await ref.instances.update(1, rating=4)

    @pytest.mark.parametrize(
        ("fields", "body"),
        [
            ({"folder_id": 2, "rating": 5}, {"folder_id": 2, "rating": 5}),
            ({"rating": 5}, {"rating": 5}),
            # A falsy value is still a value: only None is left out.
            ({"rating": 0}, {"rating": 0}),
        ],
    )
    async def test_update_sends_only_given_fields(
        self, client, respx_mock, fields, body
    ):
        route = respx_mock.post(
            "/users/trent_reznor/collection/folders/0/releases/400027/instances/1"
        ).mock(return_value=respx.MockResponse(204))
        ref = client.users.get("trent_reznor").collection.folders.get(0)
        await ref.releases.get(400027).instances.update(1, **fields)
        assert json.loads(route.calls[0].request.content) == body

    async def test_update_rejects_a_misspelled_field(self, client, respx_mock):
        ref = client.users.get("trent_reznor").collection.folders.get(0)
        with pytest.raises(TypeError):
            await ref.releases.get(400027).instances.update(1, ratings=5)  # ty: ignore[unknown-argument]
        assert respx_mock.calls.call_count == 0

    async def test_delete(self, client, respx_mock):
        respx_mock.delete(
            "/users/trent_reznor/collection/folders/0/releases/400027/instances/1"
        ).mock(return_value=respx.MockResponse(204))
        lazy = client.users.get("trent_reznor")
        folder = lazy.collection.folders.get(0)
        ref = folder.releases.get(400027)
        await ref.instances.delete(1)

    async def test_delete_error(self, client, respx_mock):
        respx_mock.delete(
            "/users/trent_reznor/collection/folders/0/releases/400027/instances/1"
        ).mock(return_value=respx.MockResponse(404, json={"message": "Not Found"}))
        lazy = client.users.get("trent_reznor")
        folder = lazy.collection.folders.get(0)
        ref = folder.releases.get(400027)
        with pytest.raises(NotFoundError):
            await ref.instances.delete(1)


class TestCollectionReleases:
    async def test_cross_folder_list(self, client, respx_mock):
        respx_mock.get("/users/trent_reznor/collection/releases/400027").mock(
            return_value=respx.MockResponse(
                200,
                json=make_paginated_response("releases", [make_collection_item()]),
            )
        )
        lazy = client.users.get("trent_reznor")
        ref = lazy.collection.releases.get(400027)
        results = [item async for item in ref.list()]
        assert len(results) == 1
        assert isinstance(results[0], CollectionItem)


class TestCollectionFields:
    async def test_list_returns_list_not_page(self, client, respx_mock):
        respx_mock.get("/users/trent_reznor/collection/fields").mock(
            return_value=respx.MockResponse(
                200, json={"fields": [make_collection_field()]}
            )
        )
        lazy = client.users.get("trent_reznor")
        result = await lazy.collection.fields.list()
        assert isinstance(result, list)
        assert len(result) == 1
        assert isinstance(result[0], CollectionField)

    async def test_absent_fields_is_an_empty_list(self, client, respx_mock):
        respx_mock.get("/users/trent_reznor/collection/fields").respond(200, json={})
        lazy = client.users.get("trent_reznor")
        assert await lazy.collection.fields.list() == []


class TestCollectionValue:
    async def test_get(self, client, respx_mock):
        respx_mock.get("/users/trent_reznor/collection/value").mock(
            return_value=respx.MockResponse(200, json=make_collection_value())
        )
        lazy = client.users.get("trent_reznor")
        result = await lazy.collection.value.get()
        assert isinstance(result, CollectionValue)
        assert result.median == "$10.00"


class TestCollectionModels:
    async def test_folder_required_fields(self, client, respx_mock):
        respx_mock.get("/users/trent_reznor/collection/folders/0").mock(
            return_value=respx.MockResponse(200, json={"id": 0, "name": "All"})
        )
        lazy = client.users.get("trent_reznor")
        result = await lazy.collection.folders.get(0)
        assert result.count is None

    async def test_folder_extra_allow(self, client, respx_mock):
        respx_mock.get("/users/trent_reznor/collection/folders/0").mock(
            return_value=respx.MockResponse(
                200, json={"id": 0, "name": "All", "_unknown_extra_field": "test"}
            )
        )
        lazy = client.users.get("trent_reznor")
        result = await lazy.collection.folders.get(0)
        assert result.model_extra["_unknown_extra_field"] == "test"


class TestUsernamePathEncoding:
    async def test_folders_list_encodes_username_once(self, client, respx_mock):
        route = respx_mock.route().respond(200, json={"folders": []})
        await client.users.get("a/b?c#d").collection.folders.list()
        path = route.calls.last.request.url.raw_path
        assert path == b"/users/a%2Fb%3Fc%23d/collection/folders"

    async def test_deep_chain_encodes_username_once(self, client, respx_mock):
        route = respx_mock.route().respond(204)
        folder = client.users.get("a/b?c#d").collection.folders.get(1)
        instance = folder.releases.get(352665).instances.get(7)
        await instance.fields.update(3, value="Mint")
        assert route.calls.last.request.url.raw_path == (
            b"/users/a%2Fb%3Fc%23d/collection/folders/1"
            b"/releases/352665/instances/7/fields/3"
        )
