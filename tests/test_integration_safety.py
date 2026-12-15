"""The live integration workflows must not touch pre-existing user data.

These run the integration test bodies, and the sweep they rely on, against HTTP
mocks, so the destructive paths are exercised without a real account.
"""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any

import pytest
import respx
from _pytest.outcomes import Failed, Skipped

from discogs_sdk import Discogs
from tests.conftest import (
    make_collection_folder,
    make_collection_instance_created,
    make_paginated_response,
    mock_router,
)
from tests.integration import conftest as integration_conftest
from tests.integration import test_collection as collection_workflow
from tests.integration import test_wantlist as wantlist_workflow
from tests.integration.conftest import (
    CRUD_RELEASE_ID,
    LIFECYCLE_FOLDER_NAME,
    SCRATCH_FOLDER_NAME,
    TEST_FOLDER_PREFIX,
    WANT_MARKER,
    delete_test_folders,
)

USERNAME = "trent_reznor"
SCRATCH_FOLDER_ID = 42
FOLDERS_PATH = f"/users/{USERNAME}/collection/folders"
FOLDER_PATH = f"{FOLDERS_PATH}/{SCRATCH_FOLDER_ID}/releases"
# A folder the owner named with the suite's prefix in it: never ours.
NEAR_MISS_FOLDER_ID = 8
LIFECYCLE_FOLDER_ID = 43
LIFECYCLE_PATH = f"{FOLDERS_PATH}/{LIFECYCLE_FOLDER_ID}/releases"
# A release this suite never adds: The Downward Spiral.
FOREIGN_RELEASE_ID = 352665

EXISTING_INSTANCE = {
    "id": CRUD_RELEASE_ID,
    "instance_id": 10,
    "folder_id": SCRATCH_FOLDER_ID,
    "rating": 5,
    "notes": [{"field_id": 1, "value": "First pressing, keep"}],
    "basic_information": {"id": CRUD_RELEASE_ID, "title": "Pretty Hate Machine"},
}
CREATED_INSTANCE = {
    "id": CRUD_RELEASE_ID,
    "instance_id": 20,
    "folder_id": SCRATCH_FOLDER_ID,
    "basic_information": {"id": CRUD_RELEASE_ID, "title": "Pretty Hate Machine"},
}


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    """The delays ``eventually()`` asked for, none of them slept for real.

    Only the ``time`` name inside the integration conftest is replaced.
    Patching ``time.sleep`` by dotted path would replace it process-wide, the
    SDK's own retry sleeps included.
    """
    requested: list[float] = []
    monkeypatch.setattr(
        integration_conftest, "time", SimpleNamespace(sleep=requested.append)
    )
    return requested


def in_turn(*bodies):
    """A respx side effect serving each JSON body once, then the last for good.

    Stands in for a listing that lags behind a write and then catches up.
    """
    remaining = list(bodies)

    def respond(_request):
        body = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return respx.MockResponse(200, json=body)

    return respond


@pytest.fixture
def client():
    with Discogs(token="test-token") as discogs:
        yield discogs


@pytest.fixture
def scratch_folder():
    """Stand-in for the session fixture the collection workflow receives."""
    return SimpleNamespace(id=SCRATCH_FOLDER_ID)


def foreign_instance(folder_id: int) -> dict[str, Any]:
    """A copy of a release this suite never adds, as a folder listing shows it."""
    return {
        "id": FOREIGN_RELEASE_ID,
        "instance_id": 30,
        "folder_id": folder_id,
        "basic_information": {"id": FOREIGN_RELEASE_ID, "title": "The Downward Spiral"},
    }


class TestFolderSweep:
    """The sweep that reclaims debris is the suite's one unattended deletion."""

    @pytest.mark.parametrize(
        "near_miss_name",
        [
            "Old discogs-sdk integration stuff",
            f"{TEST_FOLDER_PREFIX} archive",
            f"{SCRATCH_FOLDER_NAME} (old)",
        ],
    )
    def test_deletes_only_folders_this_suite_owns(
        self, client, monkeypatch, near_miss_name
    ):
        # Claiming the near miss would refuse its foreign release; make that a
        # failure rather than a local skip.
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        with mock_router(assert_all_called=False) as router:
            router.get(FOLDERS_PATH).respond(
                200,
                json={
                    "folders": [
                        make_collection_folder(id=0, name="All"),
                        make_collection_folder(id=1, name="Uncategorized"),
                        make_collection_folder(id=7, name="Vinyl"),
                        make_collection_folder(
                            id=NEAR_MISS_FOLDER_ID, name=near_miss_name
                        ),
                        make_collection_folder(
                            id=LIFECYCLE_FOLDER_ID, name=LIFECYCLE_FOLDER_NAME
                        ),
                        make_collection_folder(
                            id=SCRATCH_FOLDER_ID, name=SCRATCH_FOLDER_NAME
                        ),
                    ]
                },
            )
            router.get(LIFECYCLE_PATH).respond(
                200, json=make_paginated_response("releases", [])
            )
            scratch_listed = router.get(FOLDER_PATH).respond(
                200, json=make_paginated_response("releases", [])
            )
            router.delete(f"{FOLDERS_PATH}/{LIFECYCLE_FOLDER_ID}").respond(204)
            router.delete(f"{FOLDERS_PATH}/{SCRATCH_FOLDER_ID}").respond(204)
            # Mocked so that touching the near miss fails the assertions below
            # rather than respx's unmatched-request guard.
            near_miss_path = f"{FOLDERS_PATH}/{NEAR_MISS_FOLDER_ID}/releases"
            near_miss_listed = router.get(near_miss_path).respond(
                200,
                json=make_paginated_response(
                    "releases", [foreign_instance(NEAR_MISS_FOLDER_ID)]
                ),
            )
            near_miss_deleted = router.delete(
                path__startswith=f"{FOLDERS_PATH}/{NEAR_MISS_FOLDER_ID}"
            ).respond(204)

            delete_test_folders(client, USERNAME)

            deleted = [
                call.request.url.path
                for call in router.calls
                if call.request.method == "DELETE"
            ]
            assert scratch_listed.called
            assert deleted == [
                f"{FOLDERS_PATH}/{LIFECYCLE_FOLDER_ID}",
                f"{FOLDERS_PATH}/{SCRATCH_FOLDER_ID}",
            ]
            assert near_miss_listed.call_count == 0
            assert near_miss_deleted.call_count == 0

    @pytest.mark.parametrize(
        ("name", "contents"),
        [
            pytest.param(
                SCRATCH_FOLDER_NAME,
                [CREATED_INSTANCE, foreign_instance(SCRATCH_FOLDER_ID)],
                id="scratch-holding-another-release",
            ),
            pytest.param(
                LIFECYCLE_FOLDER_NAME,
                [CREATED_INSTANCE],
                id="lifecycle-holding-a-release",
            ),
            pytest.param(
                SCRATCH_FOLDER_NAME,
                [{k: v for k, v in CREATED_INSTANCE.items() if k != "instance_id"}],
                id="scratch-copy-without-instance-id",
            ),
        ],
    )
    def test_unexpected_contents_stop_the_sweep_before_any_deletion(
        self, client, monkeypatch, name, contents
    ):
        """A folder of our name that cannot be swept safely stops the sweep.

        One holding a release we never put there is the owner's; one listing a
        copy without an instance ID gives its delete nothing to name.

        A clean folder of ours is listed first, so a sweep that deleted as it
        went would already have removed it.
        """
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        with mock_router(assert_all_called=False) as router:
            router.get(FOLDERS_PATH).respond(
                200,
                json={
                    "folders": [
                        make_collection_folder(id=7, name=SCRATCH_FOLDER_NAME),
                        make_collection_folder(id=SCRATCH_FOLDER_ID, name=name),
                    ]
                },
            )
            router.get(f"{FOLDERS_PATH}/7/releases").respond(
                200, json=make_paginated_response("releases", [])
            )
            router.get(FOLDER_PATH).respond(
                200, json=make_paginated_response("releases", contents)
            )
            # Mocked so that a deletion fails the assertion below rather than
            # respx's unmatched-request guard.
            router.delete(path__startswith="/").respond(204)

            with pytest.raises(
                Skipped, match=rf"folder {SCRATCH_FOLDER_ID} \({name!r}\)"
            ):
                delete_test_folders(client, USERNAME)

            assert {call.request.method for call in router.calls} == {"GET"}

    def test_unexpected_contents_fail_the_scheduled_job(self, client, monkeypatch):
        """A skip here would leave the scheduled job green and untested."""
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        with mock_router(assert_all_called=False) as router:
            router.get(FOLDERS_PATH).respond(
                200,
                json={
                    "folders": [
                        make_collection_folder(
                            id=SCRATCH_FOLDER_ID, name=SCRATCH_FOLDER_NAME
                        )
                    ]
                },
            )
            router.get(FOLDER_PATH).respond(
                200,
                json=make_paginated_response(
                    "releases", [foreign_instance(SCRATCH_FOLDER_ID)]
                ),
            )
            router.delete(path__startswith="/").respond(204)

            with pytest.raises(Failed, match=str(FOREIGN_RELEASE_ID)):
                delete_test_folders(client, USERNAME)

            assert {call.request.method for call in router.calls} == {"GET"}

    def test_empties_a_leftover_folder_before_deleting_it(self, client):
        with mock_router() as router:
            router.get(FOLDERS_PATH).respond(
                200,
                json={
                    "folders": [
                        make_collection_folder(
                            id=SCRATCH_FOLDER_ID, name=SCRATCH_FOLDER_NAME
                        )
                    ]
                },
            )
            # The instance is gone once deleted, and the next read shows that.
            router.get(FOLDER_PATH).mock(
                side_effect=in_turn(
                    make_paginated_response("releases", [CREATED_INSTANCE]),
                    make_paginated_response("releases", []),
                )
            )
            router.delete(f"{FOLDER_PATH}/{CRUD_RELEASE_ID}/instances/20").respond(204)
            router.delete(f"{FOLDERS_PATH}/{SCRATCH_FOLDER_ID}").respond(204)

            delete_test_folders(client, USERNAME)

            deleted = [
                call.request.url.path
                for call in router.calls
                if call.request.method == "DELETE"
            ]
            assert deleted == [
                f"{FOLDER_PATH}/{CRUD_RELEASE_ID}/instances/20",
                f"{FOLDERS_PATH}/{SCRATCH_FOLDER_ID}",
            ]

    def test_instance_already_gone_does_not_stop_the_sweep(self, client, sleeps):
        """A stale listing can still show the copy the test just removed."""
        with mock_router() as router:
            router.get(FOLDERS_PATH).respond(
                200,
                json={
                    "folders": [
                        make_collection_folder(id=1, name="Uncategorized"),
                        make_collection_folder(id=7, name="Vinyl"),
                        make_collection_folder(
                            id=SCRATCH_FOLDER_ID, name=SCRATCH_FOLDER_NAME
                        ),
                    ]
                },
            )
            router.get(FOLDER_PATH).mock(
                side_effect=in_turn(
                    make_paginated_response("releases", [CREATED_INSTANCE]),
                    make_paginated_response("releases", []),
                )
            )
            router.delete(f"{FOLDER_PATH}/{CRUD_RELEASE_ID}/instances/20").respond(
                404, json={"message": "Instance not found."}
            )
            router.delete(f"{FOLDERS_PATH}/{SCRATCH_FOLDER_ID}").respond(204)

            delete_test_folders(client, USERNAME)

            deleted = [
                call.request.url.path
                for call in router.calls
                if call.request.method == "DELETE"
            ]
            assert deleted == [
                f"{FOLDER_PATH}/{CRUD_RELEASE_ID}/instances/20",
                f"{FOLDERS_PATH}/{SCRATCH_FOLDER_ID}",
            ]
            assert sleeps == []

    def test_folder_that_never_shows_empty_is_left_for_the_next_run(
        self, client, sleeps
    ):
        with mock_router(assert_all_called=False) as router:
            router.get(FOLDERS_PATH).respond(
                200,
                json={
                    "folders": [
                        make_collection_folder(
                            id=SCRATCH_FOLDER_ID, name=SCRATCH_FOLDER_NAME
                        )
                    ]
                },
            )
            router.get(FOLDER_PATH).respond(
                200, json=make_paginated_response("releases", [CREATED_INSTANCE])
            )
            router.delete(f"{FOLDER_PATH}/{CRUD_RELEASE_ID}/instances/20").respond(204)
            folder_deleted = router.delete(
                f"{FOLDERS_PATH}/{SCRATCH_FOLDER_ID}"
            ).respond(204)

            with pytest.raises(AssertionError, match=f"'{SCRATCH_FOLDER_NAME}'"):
                delete_test_folders(client, USERNAME)

            assert folder_deleted.call_count == 0
            assert sleeps == [10.0] * 5


class TestCollectionLifecycle:
    def test_deletes_only_the_instance_it_created(self, client, scratch_folder):
        with mock_router() as router:
            router.post(f"{FOLDER_PATH}/{CRUD_RELEASE_ID}").respond(
                201,
                json=make_collection_instance_created(
                    instance_id=20, release_id=CRUD_RELEASE_ID
                ),
            )
            router.get(FOLDER_PATH).respond(
                200,
                json=make_paginated_response(
                    "releases", [EXISTING_INSTANCE, CREATED_INSTANCE]
                ),
            )
            deleted = router.delete(
                f"{FOLDER_PATH}/{CRUD_RELEASE_ID}/instances/20"
            ).respond(204)

            collection_workflow.TestCollectionReleases().test_add_and_remove_release(
                client, USERNAME, scratch_folder
            )

            assert deleted.call_count == 1
            # The pre-existing copy, with its notes and rating, was never touched.
            deleted_paths = [
                call.request.url.path
                for call in router.calls
                if call.request.method == "DELETE"
            ]
            assert deleted_paths == [f"{FOLDER_PATH}/{CRUD_RELEASE_ID}/instances/20"]

    def test_waits_for_a_listing_that_lags_behind_the_create(
        self, client, scratch_folder, sleeps
    ):
        with mock_router() as router:
            router.post(f"{FOLDER_PATH}/{CRUD_RELEASE_ID}").respond(
                201,
                json=make_collection_instance_created(
                    instance_id=20, release_id=CRUD_RELEASE_ID
                ),
            )
            router.get(FOLDER_PATH).mock(
                side_effect=in_turn(
                    make_paginated_response("releases", [EXISTING_INSTANCE]),
                    make_paginated_response("releases", [EXISTING_INSTANCE]),
                    make_paginated_response(
                        "releases", [EXISTING_INSTANCE, CREATED_INSTANCE]
                    ),
                )
            )
            deleted = router.delete(
                f"{FOLDER_PATH}/{CRUD_RELEASE_ID}/instances/20"
            ).respond(204)

            collection_workflow.TestCollectionReleases().test_add_and_remove_release(
                client, USERNAME, scratch_folder
            )

            assert deleted.call_count == 1
            assert sleeps == [10.0] * 2

    def test_verification_failure_still_removes_only_the_created_instance(
        self, client, scratch_folder, sleeps
    ):
        with mock_router() as router:
            router.post(f"{FOLDER_PATH}/{CRUD_RELEASE_ID}").respond(
                201,
                json=make_collection_instance_created(
                    instance_id=20, release_id=CRUD_RELEASE_ID
                ),
            )
            # The new instance is missing from the listing, so verification fails.
            router.get(FOLDER_PATH).respond(
                200, json=make_paginated_response("releases", [EXISTING_INSTANCE])
            )
            deleted = router.delete(
                f"{FOLDER_PATH}/{CRUD_RELEASE_ID}/instances/20"
            ).respond(204)

            with pytest.raises(AssertionError, match="never showed up"):
                collection_workflow.TestCollectionReleases().test_add_and_remove_release(
                    client, USERNAME, scratch_folder
                )

            assert deleted.call_count == 1
            assert sleeps == [10.0] * 5

    def test_failed_creation_deletes_nothing(self, client, scratch_folder):
        with mock_router() as router:
            router.post(f"{FOLDER_PATH}/{CRUD_RELEASE_ID}").mock(
                return_value=respx.MockResponse(
                    422, json={"message": "Cannot add to this folder"}
                )
            )

            with pytest.raises(Exception, match="Cannot add to this folder"):
                collection_workflow.TestCollectionReleases().test_add_and_remove_release(
                    client, USERNAME, scratch_folder
                )

            assert [call.request.method for call in router.calls] == ["POST"]


class TestFolderLifecycle:
    def test_waits_for_a_folder_listing_that_lags_behind_the_create(
        self, client, sleeps
    ):
        created = make_collection_folder(id=99, name=LIFECYCLE_FOLDER_NAME, count=0)
        existing = [
            make_collection_folder(id=0, name="All"),
            make_collection_folder(id=1, name="Uncategorized"),
        ]
        with mock_router() as router:
            router.post(FOLDERS_PATH).respond(201, json=created)
            router.get(FOLDERS_PATH).mock(
                side_effect=in_turn(
                    {"folders": existing}, {"folders": [*existing, created]}
                )
            )
            router.delete(f"{FOLDERS_PATH}/99").respond(204)

            collection_workflow.TestCollectionFolders().test_create_list_delete_folder(
                client, USERNAME
            )

            deleted = [
                call.request.url.path
                for call in router.calls
                if call.request.method == "DELETE"
            ]
            assert deleted == [f"{FOLDERS_PATH}/99"]
            assert sleeps == [10.0]


WANTLIST_PATH = f"/users/{USERNAME}/wants"


def single_want_page(
    ids: list[int], *, page: int, pages: int, total: int, link: bool = True
) -> dict[str, Any]:
    """A wantlist page of ``ids``, sized one want per page.

    It links onward while ``page < pages``, unless ``link`` is false.
    """
    next_url = None
    if link and page < pages:
        next_url = f"https://api.discogs.com{WANTLIST_PATH}?page={page + 1}&per_page=1"
    return make_paginated_response(
        "wants",
        [{"id": want_id} for want_id in ids],
        page=page,
        pages=pages,
        per_page=1,
        total_items=total,
        next_url=next_url,
    )


EXISTING_WANT = {
    "id": CRUD_RELEASE_ID,
    "rating": 4,
    "notes": "Looking for the original pressing",
    "basic_information": {"id": CRUD_RELEASE_ID, "title": "Pretty Hate Machine"},
}
LEFTOVER_WANT = {
    "id": CRUD_RELEASE_ID,
    "notes": WANT_MARKER,
    "basic_information": {"id": CRUD_RELEASE_ID, "title": "Pretty Hate Machine"},
}


class PagedWantlist:
    """A wantlist of ``size`` other wants, served page by page like Discogs.

    Once created, the suite's want stays out of the listing until the
    ``shows_after``-th single-item read, then appears last, the worst case for a
    scan. With ``count_leads`` it enters the count then, but never the listing.
    With ``leftover`` the suite's tagged want is already first in the list.
    Each listing request is recorded as ``(page, per_page)``.
    """

    def __init__(
        self,
        size: int,
        *,
        shows_after: int = 1,
        count_leads: bool = False,
        leftover: bool = False,
    ):
        self.wants: list[dict[str, Any]] = [
            {"id": want_id} for want_id in range(1, size + 1)
        ]
        if leftover:
            self.wants.insert(0, LEFTOVER_WANT)
        self.shows_after = shows_after
        self.count_leads = count_leads
        self.created = False
        self.probes = 0
        self.reads: list[tuple[int, int | None]] = []

    def create(self, _request):
        self.created = True
        return respx.MockResponse(201, json={"id": CRUD_RELEASE_ID, "notes": ""})

    def listing(self, request):
        params = request.url.params
        page = int(params.get("page", "1"))
        per_page = int(params["per_page"]) if "per_page" in params else None
        self.reads.append((page, per_page))
        if self.created and per_page == 1:
            self.probes += 1
        wants = list(self.wants)
        total = len(wants)
        shown = self.created and self.probes >= self.shows_after
        if shown and all(want["id"] != CRUD_RELEASE_ID for want in wants):
            total += 1
            if not self.count_leads:
                wants.append(LEFTOVER_WANT)
        size = per_page or 50  # Discogs' default page size
        pages = max(math.ceil(len(wants) / size), 1)
        next_url = None
        if page < pages:
            next_url = (
                f"https://api.discogs.com{WANTLIST_PATH}"
                f"?page={page + 1}&per_page={size}"
            )
        return respx.MockResponse(
            200,
            json=make_paginated_response(
                "wants",
                wants[(page - 1) * size : page * size],
                page=page,
                pages=pages,
                per_page=size,
                total_items=total,
                next_url=next_url,
            ),
        )

    def mount(self, router):
        router.get(WANTLIST_PATH).mock(side_effect=self.listing)
        router.put(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").mock(side_effect=self.create)
        router.post(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
            200, json=LEFTOVER_WANT
        )
        return router.delete(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(204)


class TestWantlistLifecycle:
    def test_pre_existing_want_survives_unchanged(self, client, monkeypatch):
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        with mock_router() as router:
            router.get(WANTLIST_PATH).respond(
                200, json=make_paginated_response("wants", [EXISTING_WANT])
            )

            with pytest.raises(Skipped):
                wantlist_workflow.TestWantlistCRUD().test_add_list_delete(
                    client, USERNAME
                )

            # No mutation was attempted against the user's existing want.
            assert {call.request.method for call in router.calls} == {"GET"}

    def test_pre_existing_want_fails_the_run_in_the_scheduled_job(
        self, client, monkeypatch
    ):
        """A skip here would leave the scheduled job green and untested."""
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        with mock_router() as router:
            router.get(WANTLIST_PATH).respond(
                200, json=make_paginated_response("wants", [EXISTING_WANT])
            )

            with pytest.raises(Failed):
                wantlist_workflow.TestWantlistCRUD().test_add_list_delete(
                    client, USERNAME
                )

            assert {call.request.method for call in router.calls} == {"GET"}

    @pytest.mark.parametrize(
        "scan",
        [
            # Discogs still catching up after a write: counted, not listed.
            [make_paginated_response("wants", [], total_items=1)],
            [{"pagination": {"page": 1, "pages": 1, "per_page": 100}, "wants": []}],
            # The same want on both pages: two listed, one of them twice.
            [
                single_want_page([1], page=1, pages=2, total=2),
                single_want_page([1], page=2, pages=2, total=2),
            ],
            # A want removed mid-scan: page 2 counts what was listed, but page 1
            # counted one more, which may have been ours.
            [
                single_want_page([1], page=1, pages=3, total=3),
                single_want_page([2], page=2, pages=2, total=2),
            ],
            # An empty page and then a page counting just what it lists.
            [
                single_want_page([], page=1, pages=2, total=2),
                single_want_page([1], page=2, pages=2, total=1),
            ],
            # Asked for page 2, Discogs answers with page 1 and another count.
            [
                single_want_page([1], page=1, pages=2, total=2),
                single_want_page([1], page=1, pages=1, total=1),
            ],
            # Both at once: an empty page 1, then page 1 again, counting just
            # what it lists. Iteration never shows the first page's count.
            [
                single_want_page([], page=1, pages=2, total=2),
                single_want_page([1], page=1, pages=1, total=1),
            ],
            # Two pages announced, but no link to the second.
            [single_want_page([1], page=1, pages=2, total=2, link=False)],
            # A page of one want listing two after an empty page 1.
            [
                single_want_page([], page=1, pages=2, total=2),
                single_want_page([1, 2], page=2, pages=2, total=2),
            ],
        ],
        ids=[
            "count_ahead",
            "no_count",
            "duplicate",
            "count_changed",
            "empty_page",
            "page_repeated",
            "empty_then_repeated",
            "page_unseen",
            "over_capacity",
        ],
    )
    @pytest.mark.parametrize(
        ("github_actions", "outcome"),
        [(None, Skipped), ("true", Failed)],
        ids=["local", "github_actions"],
    )
    def test_incomplete_scan_stops_before_any_write(
        self, client, monkeypatch, scan, github_actions, outcome
    ):
        """A want the scan missed may be the owner's: adding it would replace it.

        Locally the test skips; on GitHub Actions a skip would hide the hole,
        so it fails.
        """
        if github_actions is None:
            monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        else:
            monkeypatch.setenv("GITHUB_ACTIONS", github_actions)
        with mock_router() as router:
            router.get(WANTLIST_PATH).mock(side_effect=in_turn(*scan))

            # Both caught, so a skip where a failure is due fails this test
            # instead of skipping it.
            with pytest.raises((Skipped, Failed)) as stopped:
                wantlist_workflow.TestWantlistCRUD().test_add_list_delete(
                    client, USERNAME
                )

            assert stopped.type is outcome
            # No PUT, POST or DELETE: the scan alone, one request per page.
            assert [call.request.method for call in router.calls] == ["GET"] * len(scan)
            assert [call.request.url.params["page"] for call in router.calls] == [
                str(number) for number in range(1, len(scan) + 1)
            ]

    def test_incomplete_scan_fails_the_scheduled_job_before_any_write(
        self, client, monkeypatch
    ):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        with mock_router() as router:
            router.get(WANTLIST_PATH).respond(
                200, json=make_paginated_response("wants", [], total_items=1)
            )

            with pytest.raises(
                Failed, match="it listed 0 distinct wants against a count of 1"
            ):
                wantlist_workflow.TestWantlistCRUD().test_add_list_delete(
                    client, USERNAME
                )

            assert [call.request.method for call in router.calls] == ["GET"]

    def test_absent_want_completes_the_cycle_and_leaves_nothing_behind(self, client):
        with mock_router() as router:
            listing = router.get(WANTLIST_PATH).mock(
                side_effect=in_turn(
                    make_paginated_response("wants", []),
                    make_paginated_response("wants", [{"id": CRUD_RELEASE_ID}]),
                )
            )
            created = router.put(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                201, json={"id": CRUD_RELEASE_ID, "notes": ""}
            )
            tagged = router.post(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                200, json=LEFTOVER_WANT
            )
            deleted = router.delete(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(204)

            wantlist_workflow.TestWantlistCRUD().test_add_list_delete(client, USERNAME)

            assert created.call_count == 1
            assert tagged.call_count == 1
            assert deleted.call_count == 1
            # A full-page scan, a one-item probe that sees the count rise, then
            # the confirming scan.
            assert [call.request.url.params["per_page"] for call in listing.calls] == [
                "100",
                "1",
                "100",
            ]

    def test_tagging_failure_still_removes_the_new_want(self, client):
        """A want that was created must not survive a failure of the next call."""
        with mock_router() as router:
            router.get(WANTLIST_PATH).respond(
                200, json=make_paginated_response("wants", [])
            )
            router.put(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                201, json={"id": CRUD_RELEASE_ID, "notes": ""}
            )
            router.post(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").mock(
                return_value=respx.MockResponse(500, json={"message": "boom"})
            )
            deleted = router.delete(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(204)

            with pytest.raises(Exception, match="boom"):
                wantlist_workflow.TestWantlistCRUD().test_add_list_delete(
                    client, USERNAME
                )

            assert deleted.call_count == 1

    def test_want_that_never_shows_up_fails_and_is_still_removed(self, client, sleeps):
        with mock_router() as router:
            # Every read, the pre-check and each poll alike, comes back empty.
            router.get(WANTLIST_PATH).respond(
                200, json=make_paginated_response("wants", [])
            )
            router.put(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                201, json={"id": CRUD_RELEASE_ID, "notes": ""}
            )
            router.post(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                200, json=LEFTOVER_WANT
            )
            deleted = router.delete(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(204)

            with pytest.raises(AssertionError, match="never showed up"):
                wantlist_workflow.TestWantlistCRUD().test_add_list_delete(
                    client, USERNAME
                )

            assert deleted.call_count == 1
            # Every attempt but the last is followed by eventually()'s delay.
            assert sleeps == [10.0] * 5

    def test_own_leftover_want_is_reclaimed_rather_than_blocking_the_run(self, client):
        """A want the suite tagged is debris from a killed run, not user data."""
        with mock_router() as router:
            listing = router.get(WANTLIST_PATH).respond(
                200, json=make_paginated_response("wants", [LEFTOVER_WANT])
            )
            created = router.put(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                201, json=LEFTOVER_WANT
            )
            tagged = router.post(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                200, json=LEFTOVER_WANT
            )
            deleted = router.delete(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(204)

            wantlist_workflow.TestWantlistCRUD().test_add_list_delete(client, USERNAME)

            assert created.call_count == 1
            assert tagged.call_count == 1
            assert deleted.call_count == 1
            # The pre-check finds the leftover, so the count need not rise: one
            # probe, then the confirming scan.
            assert [call.request.url.params["per_page"] for call in listing.calls] == [
                "100",
                "1",
                "100",
            ]

    def test_own_leftover_is_reclaimed_from_a_page_that_disagrees(self, client):
        """Finding the tagged want needs no proof that the scan was complete."""
        with mock_router() as router:
            # Two pages announced, but no link to the second.
            router.get(WANTLIST_PATH).respond(
                200,
                json=make_paginated_response(
                    "wants", [LEFTOVER_WANT], pages=2, per_page=100, total_items=101
                ),
            )
            created = router.put(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                201, json=LEFTOVER_WANT
            )
            tagged = router.post(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                200, json=LEFTOVER_WANT
            )
            deleted = router.delete(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(204)

            wantlist_workflow.TestWantlistCRUD().test_add_list_delete(client, USERNAME)

            assert created.call_count == 1
            assert tagged.call_count == 1
            assert deleted.call_count == 1

    def test_leftover_on_a_later_page_is_awaited_at_that_page_count(self, client):
        """A count that fell mid-scan must not set a target the listing never reaches."""
        with mock_router() as router:
            listing = router.get(WANTLIST_PATH).mock(
                side_effect=in_turn(
                    single_want_page([1], page=1, pages=3, total=3),
                    # A want removed meanwhile: two left, ours among them.
                    make_paginated_response(
                        "wants",
                        [LEFTOVER_WANT],
                        page=2,
                        pages=2,
                        per_page=1,
                        total_items=2,
                    ),
                    make_paginated_response("wants", [LEFTOVER_WANT], total_items=2),
                )
            )
            router.put(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                201, json=LEFTOVER_WANT
            )
            router.post(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                200, json=LEFTOVER_WANT
            )
            deleted = router.delete(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(204)

            wantlist_workflow.TestWantlistCRUD().test_add_list_delete(client, USERNAME)

            assert deleted.call_count == 1
            # Two pages of the scan, one probe at the count of 2, one scan.
            assert listing.call_count == 4

    def test_listing_that_lags_behind_the_count_is_scanned_again(self, client, sleeps):
        with mock_router() as router:
            listing = router.get(WANTLIST_PATH).mock(
                side_effect=in_turn(
                    make_paginated_response("wants", []),
                    # The probe sees the count rise, the scan misses the want.
                    make_paginated_response("wants", [], total_items=1),
                    make_paginated_response("wants", [], total_items=1),
                    make_paginated_response("wants", [{"id": CRUD_RELEASE_ID}]),
                )
            )
            router.put(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                201, json={"id": CRUD_RELEASE_ID, "notes": ""}
            )
            router.post(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                200, json=LEFTOVER_WANT
            )
            deleted = router.delete(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(204)

            wantlist_workflow.TestWantlistCRUD().test_add_list_delete(client, USERNAME)

            assert deleted.call_count == 1
            # Once the count has risen, a later attempt scans without probing.
            assert [call.request.url.params["per_page"] for call in listing.calls] == [
                "100",
                "1",
                "100",
                "100",
            ]
        assert sleeps == [10.0]

    def test_count_without_the_want_fails_naming_what_was_listed(self, client, sleeps):
        """Naming the other want tells another writer apart from a lag."""
        with mock_router() as router:
            listing = router.get(WANTLIST_PATH).mock(
                side_effect=in_turn(
                    make_paginated_response("wants", []),
                    make_paginated_response("wants", [{"id": 1}]),
                )
            )
            router.put(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                201, json={"id": CRUD_RELEASE_ID, "notes": ""}
            )
            router.post(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                200, json=LEFTOVER_WANT
            )
            deleted = router.delete(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(204)

            with pytest.raises(
                AssertionError,
                match=r"never showed up.*counted 1 wants and showed 1\b",
            ):
                wantlist_workflow.TestWantlistCRUD().test_add_list_delete(
                    client, USERNAME
                )

            assert deleted.call_count == 1
            # The pre-check, the probe that sees the count rise, then one scan
            # per attempt: the whole budget of 8 reads.
            assert listing.call_count == 8
        assert sleeps == [10.0] * 5

    def test_rescans_are_sized_by_the_listing_they_last_saw(self, client, sleeps):
        """Wants added mid-run make each scan longer than the budget assumed."""
        second_page = f"https://api.discogs.com{WANTLIST_PATH}?page=2&per_page=100"
        grown = (
            make_paginated_response(
                "wants", [{"id": 1}], pages=2, total_items=102, next_url=second_page
            ),
            make_paginated_response(
                "wants", [{"id": 2}], page=2, pages=2, total_items=102
            ),
        )
        with mock_router() as router:
            listing = router.get(WANTLIST_PATH).mock(
                side_effect=in_turn(
                    # 99 wants before the create, so a budget of 8 reads.
                    make_paginated_response(
                        "wants",
                        [{"id": want_id} for want_id in range(3, 102)],
                        per_page=100,
                    ),
                    make_paginated_response("wants", [], total_items=100),
                    make_paginated_response("wants", [], total_items=100),
                    # Two more wants arrive: every later scan reads two pages.
                    *grown,
                    *grown,
                )
            )
            router.put(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                201, json={"id": CRUD_RELEASE_ID, "notes": ""}
            )
            router.post(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(
                200, json=LEFTOVER_WANT
            )
            deleted = router.delete(f"{WANTLIST_PATH}/{CRUD_RELEASE_ID}").respond(204)

            with pytest.raises(
                Failed, match="another scan would exceed the budget of 8 reads"
            ):
                wantlist_workflow.TestWantlistCRUD().test_add_list_delete(
                    client, USERNAME
                )

            assert deleted.call_count == 1
            # Pre-check, probe, a one-page scan, then two two-page scans: a
            # third would reach 9 reads.
            assert listing.call_count == 7
        assert sleeps == [10.0, 10.0]

    def test_large_wantlist_lagging_the_count_fails_after_one_scan(
        self, client, sleeps
    ):
        """Rescanning 21 pages per attempt would break the rate limit."""
        wantlist = PagedWantlist(2000, count_leads=True)
        with mock_router() as router:
            deleted = wantlist.mount(router)

            with pytest.raises(
                Failed, match="another scan would exceed the budget of 48 reads"
            ) as failure:
                wantlist_workflow.TestWantlistCRUD().test_add_list_delete(
                    client, USERNAME
                )

            assert deleted.call_count == 1
        assert str(failure.value).endswith(
            "the last listing counted 2001 wants and showed "
            "1, 2, 3, 4, 5, 6, 7, 8, 9, 10 and 1990 more"
        )
        scan = [(page, 100) for page in range(1, 21)]
        assert wantlist.reads == scan + [(1, 1)] + scan
        assert sleeps == []

    def test_large_wantlist_stays_inside_the_rate_limit(self, client, sleeps):
        wantlist = PagedWantlist(2000, shows_after=3)
        with mock_router() as router:
            deleted = wantlist.mount(router)

            wantlist_workflow.TestWantlistCRUD().test_add_list_delete(client, USERNAME)

            assert deleted.call_count == 1
        assert {per_page for _, per_page in wantlist.reads} == {100, 1}
        assert len(wantlist.reads) < 60
        pre_check = [(page, 100) for page in range(1, 21)]
        # One request per attempt until the count rises on the third, then one
        # scan of the 2,001 wants, ours last.
        probes = [(1, 1)] * 3
        confirm = [(page, 100) for page in range(1, 22)]
        assert wantlist.reads == pre_check + probes + confirm
        assert sleeps == [10.0, 10.0]

    def test_leftover_on_the_first_page_leaves_later_pages_unread(self, client):
        wantlist = PagedWantlist(2000, leftover=True)
        with mock_router() as router:
            deleted = wantlist.mount(router)

            wantlist_workflow.TestWantlistCRUD().test_add_list_delete(client, USERNAME)

            assert deleted.call_count == 1
        assert wantlist.reads == [(1, 100), (1, 1), (1, 100)]
