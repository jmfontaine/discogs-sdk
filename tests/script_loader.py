"""Load a maintenance script from ``scripts/`` as a module.

``scripts/`` is not a package, so the tests load each script from its path.
"""

from __future__ import annotations

import importlib.util
import sys
from types import ModuleType

from tests.conftest import REPO_ROOT

SCRIPTS_DIR = REPO_ROOT / "scripts"


def load_script(
    name: str, *, register: bool = False, reuse: bool = False
) -> ModuleType:
    """Execute ``scripts/<name>.py`` and return it as a new module.

    Without ``reuse``, each call creates a fresh module. Without ``register``,
    the module stays out of ``sys.modules``, so a test may monkeypatch it
    without affecting any other caller.

    ``register`` puts the module in ``sys.modules`` under ``name`` before it
    executes, replacing any module already there. A script needs it when it
    defines dataclasses, which look their module up there while decorating, or
    when a script the same test module loads imports it by name, as
    ``check_endpoint_coverage`` imports ``generate_endpoints``. An import from a
    script the test does not load, such as ``check_distributions`` importing
    ``generate_skill_refs``, does not count.

    ``reuse``, which needs ``register``, returns the module already registered
    under ``name`` instead of loading a new one, so every caller that reuses it
    shares that module.
    """
    if reuse and not register:
        raise ValueError("reuse needs register: only a registered module is reused")
    if reuse and (existing := sys.modules.get(name)) is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    if register:
        sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
