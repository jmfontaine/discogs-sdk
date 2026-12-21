"""Helpers that combine endpoint calls for common use cases.

Each helper sends its requests through the SDK's public methods and follows the
design principles:
https://github.com/jmfontaine/discogs-sdk/blob/main/README.md#design-principles

Like ``discogs_sdk.oauth``, the module holds both variants: the plain name takes
a ``Discogs`` client and the ``async_`` one an ``AsyncDiscogs`` client.
"""

from discogs_sdk._async._helpers import (
    releases_added_since as async_releases_added_since,
)
from discogs_sdk._helpers_types import ReleaseBoundary, ReleasesAddedSince
from discogs_sdk._sync._helpers import releases_added_since

__all__ = [
    "ReleaseBoundary",
    "ReleasesAddedSince",
    "async_releases_added_since",
    "releases_added_since",
]
