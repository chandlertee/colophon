"""Shared pytest fixtures for the cleanup test suite.

The headline fixture is `fixture_library`: it copies the checked-in
synthetic Calibre library at `cleanup/tests/fixtures/library/` into a
per-test `tmp_path`, so each test gets a pristine copy to mutate
without disturbing the source tree.

The fixture deliberately mirrors a real Calibre library on disk —
real metadata.db, real per-book directories, real format files (even
if their bytes are placeholders). That lets us exercise SQLite reads,
calibredb writes, and calibre-debug bridges end-to-end against
something cheap to spin up.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest


# Make `cleanup/...` modules importable without installing the project.
# The cleanup scripts use `sys.path.insert(0, parent_dir)` at the top of
# every file to pick up `lib.*`; we do the same here so test imports
# resolve `cleanup.lib.calibre_api` style paths the natural way.
REPO_ROOT = Path(__file__).resolve().parents[2]
CLEANUP_DIR = REPO_ROOT / "cleanup"
for p in (REPO_ROOT, CLEANUP_DIR):
    sp = str(p)
    if sp not in sys.path:
        sys.path.insert(0, sp)


FIXTURE_SRC = Path(__file__).resolve().parent / "fixtures" / "library"


@pytest.fixture(autouse=True)
def _neutralize_writer_guards(request, monkeypatch):
    """Tests must not depend on whether the dev machine happens to have
    Calibre.app or calibre-web running. Force both writer-guards to
    'not running' for every test, so write-path tests stay hermetic.

    Excludes `test_safety`, which exercises the real detection logic. (This
    fixture exists because the desktop guard used to be silently broken on
    macOS — once it was fixed to actually detect Calibre.app, any write test
    run with Calibre open would otherwise fail.)
    """
    if request.module.__name__.rsplit(".", 1)[-1] == "test_safety":
        return
    from cleanup.lib import safety
    monkeypatch.setattr(safety, "is_calibre_web_running", lambda *a, **kw: False)
    monkeypatch.setattr(safety, "is_calibre_desktop_running", lambda *a, **kw: False)


@pytest.fixture
def fixture_library(tmp_path: Path) -> Path:
    """Copy the synthetic Calibre library into tmp_path and yield its path.

    The copy is shallow-but-real — every file lives on disk, just in a
    throwaway location, so calibredb / calibre-debug see a normal-looking
    library and tests can mutate it freely.
    """
    if not FIXTURE_SRC.exists():
        pytest.skip(
            f"fixture library not built yet — run "
            f"`python3 cleanup/tests/fixtures/build_fixture.py` to create "
            f"{FIXTURE_SRC}"
        )
    dest = tmp_path / "library"
    shutil.copytree(FIXTURE_SRC, dest)
    return dest


def _have_calibre_debug() -> bool:
    """Used to gate `needs_calibre` tests."""
    try:
        from lib.calibre_api import find_calibre_debug
    except ImportError:
        return False
    try:
        find_calibre_debug()
    except FileNotFoundError:
        return False
    return True


@pytest.fixture(scope="session")
def have_calibre_debug() -> bool:
    return _have_calibre_debug()


def pytest_collection_modifyitems(config, items):
    """Auto-skip @pytest.mark.needs_calibre when calibre-debug is missing."""
    if _have_calibre_debug():
        return
    skip_marker = pytest.mark.skip(
        reason="calibre-debug binary not found — install Calibre.app or "
               "`brew install --cask calibre` to run bridge tests"
    )
    for item in items:
        if "needs_calibre" in item.keywords:
            item.add_marker(skip_marker)
