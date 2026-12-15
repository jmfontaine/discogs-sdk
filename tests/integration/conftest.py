"""Shared fixtures for integration tests.

These tests hit the real Discogs API. They require DISCOGS_TOKEN set in the
environment and are excluded from the default test run. Use ``just test-integration``
to run them explicitly.

Rate limits: authenticated requests are limited to 60/min. All fixtures are
session-scoped so we create a single client for the entire run. Keep total
API calls modest (<40) to stay well within the limit.

Every read-back of a write polls through ``eventually()``: one request when the
write is already visible, which is the common case, and up to ``attempts`` (6)
when it lags. Budget each read-back at six requests in the worst case. The
folder sweep polls the same way after emptying a folder.
"""

import contextlib
import os
import time
from collections.abc import Callable
from typing import NoReturn

import pytest

from discogs_sdk import Discogs, NotFoundError


# KLUDGE: sleep-based polling. A wantlist write is not visible to the next read
# for tens of seconds, and the API exposes nothing to wait on, so the only lever
# is retrying. Measured on 2026-09-13: a `PUT /users/{u}/wants/{id}` that
# returned 201 was still missing from `GET /users/{u}/wants` after 17s and
# present after 37s. Collection reads poll too, although their lag has not been
# measured. Remove this if Discogs ever makes writes read-your-own.
def eventually(
    predicate: Callable[[], bool], *, attempts: int = 6, delay: float = 10.0
) -> bool:
    """Poll ``predicate`` until it holds, to absorb the observed write lag.

    Defaults cover a 50s window, comfortably past the worst lag measured so far.
    Each attempt costs one API call, so keep ``attempts`` small: the suite shares
    a 60/min budget.
    """
    for attempt in range(attempts):
        if predicate():
            return True
        if attempt < attempts - 1:
            time.sleep(delay)
    return False


# ── Well-known NIN-related Discogs IDs ───────────────────────────────────

ARTIST_ID = 3857  # Nine Inch Nails
MASTER_ID = 3719  # The Downward Spiral (master)
RELEASE_ID = 8851865  # The Downward Spiral (US CD, 1994)
LABEL_ID = 647  # Nothing Records
CRUD_RELEASE_ID = 9154868  # Pretty Hate Machine (for wantlist/collection CRUD)

# ── Tags for everything this suite creates ───────────────────────────────
#
# Nothing here resets the account: a folder or want the suite creates is removed
# by the test that created it. A run killed mid-test (cancelled job, timeout,
# dropped connection) skips that cleanup, so every write is tagged and the next
# run reclaims what it recognises as its own. That is the whole of the reset
# story, and it only works for tagged objects.

TEST_FOLDER_PREFIX = "discogs-sdk integration"
SCRATCH_FOLDER_NAME = f"{TEST_FOLDER_PREFIX} scratch"
LIFECYCLE_FOLDER_NAME = f"{TEST_FOLDER_PREFIX} lifecycle"
# Every folder this suite creates, by exact name, with the releases it may hold
# when the sweep finds it: only the scratch folder ever receives one.
TEST_FOLDERS: dict[str, frozenset[int]] = {
    SCRATCH_FOLDER_NAME: frozenset({CRUD_RELEASE_ID}),
    LIFECYCLE_FOLDER_NAME: frozenset(),
}
WANT_MARKER = "added by the discogs-sdk integration suite"


def delete_test_folders(client, username: str) -> None:
    """Delete every collection folder this suite owns, emptying it first.

    A folder is the suite's only when its name is exactly one in
    ``TEST_FOLDERS`` and it holds nothing but the releases listed there for it.
    The owner may name a folder anything, so a shared prefix proves nothing, and
    neither does a matching name alone. Every matching folder is checked before
    the first deletion: one holding anything else, or a copy without the
    ``instance_id`` its delete needs, stops the sweep with nothing deleted,
    through ``unavailable()``, which names the folder. Discogs refuses to delete
    a non-empty folder, hence emptying it first.

    Each listing is materialised before anything is deleted: the paginator
    fetches pages as it is consumed, and removing items mid-iteration shifts the
    page boundaries under it.

    Listings lag behind writes. A stale one can show an instance that is already
    gone, whose delete then answers 404; that counts as done. After emptying a
    folder, the sweep polls its listing until it shows empty, and fails naming
    the folder if it never does, leaving it for the next run's sweep.
    """
    collection = client.users.get(username).collection
    claimed = []
    for folder in collection.folders.list():
        allowed = TEST_FOLDERS.get(folder.name)
        if allowed is None:
            continue
        releases = collection.folders.get(folder.id).releases
        items = list(releases.list())
        foreign = sorted({item.id for item in items} - allowed)
        if foreign:
            unavailable(
                f"Collection folder {folder.id} ({folder.name!r}) holds release(s) "
                f"{', '.join(map(str, foreign))}, which this suite never adds "
                "there, so it belongs to the account owner; refusing to delete "
                "any folder"
            )
        copies = [
            (item.id, item.instance_id)
            for item in items
            if item.instance_id is not None
        ]
        if len(copies) < len(items):
            unavailable(
                f"Collection folder {folder.id} ({folder.name!r}) lists a copy "
                "without an instance_id, so the copy to delete cannot be "
                "identified; refusing to delete any folder"
            )
        claimed.append((folder, releases, copies))
    for folder, releases, copies in claimed:
        _empty_folder(folder, releases, copies)
        collection.folders.delete(folder.id)


def _empty_folder(folder, releases, copies: list[tuple[int, int]]) -> None:
    """Delete each ``(release_id, instance_id)`` copy, then await an empty listing."""
    for release_id, instance_id in copies:
        with contextlib.suppress(NotFoundError):
            releases.get(release_id).instances.delete(instance_id)
    # A listing that was empty to begin with needs no second look.
    if copies:
        assert eventually(lambda: not list(releases.list())), (
            f"folder {folder.id} ({folder.name!r}) still lists releases after "
            "they were deleted; it is left for the next run's sweep"
        )


def unavailable(reason: str) -> NoReturn:
    """Skip locally, fail on GitHub Actions.

    A leftover this suite cannot claim means the test stops running. Locally
    that is the right answer — the account may be the developer's own, and its
    data is not ours to touch. In the scheduled job it is a silent hole in the
    one thing that watches for API change, so it has to be loud there.

    ``GITHUB_ACTIONS`` rather than ``CI``: editors and terminals set ``CI``
    (this repo's own dev shell does), which would turn every local skip into a
    failure.
    """
    if os.environ.get("GITHUB_ACTIONS"):
        pytest.fail(reason)
    pytest.skip(reason)


@pytest.fixture(scope="session")
def token():
    tok = os.environ.get("DISCOGS_TOKEN")
    if not tok:
        pytest.skip("DISCOGS_TOKEN not set")
    return tok


@pytest.fixture(scope="session")
def client(token):
    with Discogs(token=token) as c:
        yield c


@pytest.fixture(scope="session")
def username(client):
    """Authenticated user's username, resolved once per session."""
    return client.user.identity().username


@pytest.fixture(scope="session")
def scratch_folder(client, username):
    """A collection folder owned by this suite, empty at both ends of the run.

    Writes go here rather than into folder 1 (Uncategorized): that folder holds
    the account's real copies, and a leftover instance there is
    indistinguishable from one the owner added. Anything a previous run left is
    swept before the fresh folder is created, so a killed run costs nothing.
    """
    delete_test_folders(client, username)
    folder = client.users.get(username).collection.folders.create(
        name=SCRATCH_FOLDER_NAME
    )
    yield folder
    delete_test_folders(client, username)
