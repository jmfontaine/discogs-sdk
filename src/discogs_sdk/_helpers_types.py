"""Result types for the helpers.

They live outside the generated variants so the sync and async helpers return
the very same classes, and so ``discogs_sdk.helpers`` can annotate both.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar

from discogs_sdk.models.release import Release


@dataclass(frozen=True)
class ReleaseBoundary:
    """The release that ended a ``releases_added_since()`` scan.

    Attributes:
        id: The release's Discogs ID.
        date_added: When it was added to Discogs, as its lookup reported it:
            strictly before the cutoff.
    """

    id: int
    date_added: datetime


@dataclass(frozen=True)
class ReleasesAddedSince:
    """What ``releases_added_since()`` found.

    Attributes:
        releases: Releases added on or after the cutoff, newest first, each
            fetched from ``/releases/{id}`` and carrying its ``date_added``.
        complete: ``True`` when the scan ran to its end: it reached a release
            added before the cutoff, or the search offered no next page. Even
            then the result is complete only if Discogs sorted the search as
            assumed. ``False`` when ``max_requests`` or an enclosing request
            budget stopped the scan first, so more releases may be in the window.
        boundary: The first release the scan found added strictly before the
            cutoff, which ended it. ``None`` when the scan ended without one: the
            search offered no next page, or a request limit stopped it first. So
            an empty ``releases`` with a ``boundary`` means the newest match
            with a ``date_added`` predates the cutoff, and without one that the search ran out of
            results (or, with ``complete=False``, was cut short).
    """

    releases: list[Release]
    complete: bool
    boundary: ReleaseBoundary | None = None

    # Declared so hash() names this class; the generated one fails on releases.
    __hash__: ClassVar[None] = None  # type: ignore[assignment]
