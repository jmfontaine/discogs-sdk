"""The loader the tests use for the maintenance scripts in ``scripts/``.

A loaded script that leaks into ``sys.modules``, or a module shared between
callers, makes a test's result depend on which test module ran first.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator

import pytest

from tests.script_loader import load_script

SCRIPTS = ("generate_endpoints", "generate_skill_refs")


@pytest.fixture(autouse=True)
def _isolate_script_modules() -> Iterator[None]:
    """Start each test with the scripts out of ``sys.modules``, then restore them."""
    saved = {name: sys.modules.pop(name) for name in SCRIPTS if name in sys.modules}
    try:
        yield
    finally:
        for name in SCRIPTS:
            sys.modules.pop(name, None)
        sys.modules.update(saved)


def test_a_plain_load_is_fresh_and_unregistered() -> None:
    first = load_script("generate_skill_refs")
    second = load_script("generate_skill_refs")

    assert first is not second
    assert "generate_skill_refs" not in sys.modules


def test_a_registered_load_replaces_the_registered_module() -> None:
    first = load_script("generate_endpoints", register=True)
    second = load_script("generate_endpoints", register=True)

    assert first is not second
    assert sys.modules["generate_endpoints"] is second


def test_reuse_returns_the_registered_module_or_registers_a_new_one() -> None:
    loaded = load_script("generate_endpoints", register=True, reuse=True)

    assert sys.modules["generate_endpoints"] is loaded
    assert load_script("generate_endpoints", register=True, reuse=True) is loaded


def test_reuse_requires_register() -> None:
    with pytest.raises(ValueError, match="register"):
        load_script("generate_skill_refs", reuse=True)
