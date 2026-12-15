"""Tests for the endpoint comparison in ``scripts/check_endpoint_coverage.py``.

The reference copy in ``reference/discogs_api/`` is git-ignored and absent in CI, so
these tests feed the comparison reference-shaped Markdown and the endpoint map the
extractor builds from the SDK sources.
"""

from __future__ import annotations

import importlib.util
import sys
import textwrap
from types import ModuleType

import pytest

from tests.conftest import REPO_ROOT


def _load(name: str) -> ModuleType:
    # `scripts/` is not a package, so load the file directly.
    spec = importlib.util.spec_from_file_location(
        name, REPO_ROOT / "scripts" / f"{name}.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve their own module through sys.modules while decorating.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# The checker imports `generate_endpoints` as a sibling module, as it does when run
# from `scripts/`.
if "generate_endpoints" not in sys.modules:
    _load("generate_endpoints")
checker = _load("check_endpoint_coverage")

LISTING = "/marketplace/listings/{}"


def test_each_route_pairs_with_the_method_link_before_it() -> None:
    page = textwrap.dedent(
        """\
        ## Listing

        [GET](Marketplace.md#marketplace-listing-get)

        `/marketplace/listings/{listing_id}{?curr_abbr}`

        [DELETE](Marketplace.md#marketplace-listing-delete)

        `/marketplace/listings/{listing_id}`

        [GET](Marketplace.md#marketplace-inventory-get)
        `/users/{username}/inventory{?status,sort,sort_order}`
        """
    )
    assert checker._page_endpoints(page, "Marketplace.md") == {
        ("GET", LISTING),
        ("DELETE", LISTING),
        ("GET", "/users/{}/inventory"),
    }


@pytest.mark.parametrize(
    "before",
    [
        "[GET](Marketplace.md#marketplace-listing-get)\n\nSome prose.",
        "Some prose.\n\n[GET](",
    ],
    ids=["prose-after-link", "truncated-link"],
)
def test_route_without_a_method_link_stops_the_check(before: str) -> None:
    page = f"{before}\n\n`/marketplace/listings/{{listing_id}}`\n"
    with pytest.raises(checker.ReferenceFormatError, match=r"Marketplace\.md:5:"):
        checker._page_endpoints(page, "Marketplace.md")


def test_dropped_operation_is_unreached_although_its_path_remains(
    capsys: pytest.CaptureFixture[str],
) -> None:
    endpoint_map = checker.build_map()
    documented = endpoint_map.endpoints()
    assert ("DELETE", LISTING) in documented
    without_delete = type(endpoint_map)(
        [
            row
            for row in endpoint_map.operations
            if (row.verb, checker.normalise_route(row.route)) != ("DELETE", LISTING)
        ],
        endpoint_map.oauth,
    )
    assert LISTING in without_delete.routes()

    assert not checker._compare(documented, without_delete.endpoints())

    out, err = capsys.readouterr()
    assert f"Reached by the SDK   : {len(documented) - 1}\n" in out
    assert err.splitlines() == [f"  UNREACHED     DELETE {LISTING}"]


def test_sent_pair_the_reference_lacks_is_undocumented(
    capsys: pytest.CaptureFixture[str],
) -> None:
    documented = {("GET", LISTING), ("DELETE", LISTING)}

    assert not checker._compare(documented, {*documented, ("PUT", LISTING)})

    _, err = capsys.readouterr()
    assert err.splitlines() == [f"  UNDOCUMENTED  PUT {LISTING}"]


def test_matching_pairs_pass(capsys: pytest.CaptureFixture[str]) -> None:
    documented = {("GET", LISTING), ("DELETE", LISTING)}

    assert checker._compare(documented, set(documented))

    out, err = capsys.readouterr()
    assert "Documented endpoints : 2\nReached by the SDK   : 2\n" in out
    assert err == ""
