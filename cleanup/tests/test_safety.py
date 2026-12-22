"""Tests for cleanup/lib/safety.py — the writer-check guards.

Regression coverage for a macOS-specific bug: the desktop-detection pgrep
pattern was PCRE (`(?:...)`, `\b`), which BSD pgrep rejects with exit code 2.
The old code treated any non-zero exit as "not running", so the guard
silently never fired on macOS and writes could race a running Calibre.app.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pytest  # noqa: E402

from cleanup.lib import safety  # noqa: E402


@pytest.mark.skipif(shutil.which("pgrep") is None, reason="pgrep not available")
def test_desktop_pattern_is_pgrep_compatible():
    """The pattern must compile under the platform's real pgrep (POSIX ERE).

    A bad regex makes pgrep exit 2 ("repetition-operator operand invalid").
    Run it against the live process table; we don't care whether it matches,
    only that it does NOT error out (exit 0 = match, 1 = no match are both OK).
    """
    proc = subprocess.run(
        ["pgrep", "-f", safety.CALIBRE_DESKTOP_PGREP_PATTERN],
        capture_output=True, text=True, timeout=5,
    )
    assert proc.returncode in (0, 1), (
        f"pgrep rejected the pattern (exit {proc.returncode}): {proc.stderr.strip()}"
    )


def test_desktop_running_false_when_no_match(monkeypatch):
    monkeypatch.setattr(
        safety.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=""),
    )
    assert safety.is_calibre_desktop_running() is False


def test_desktop_running_true_when_match(monkeypatch):
    line = "66432 /Applications/calibre.app/Contents/MacOS/calibre"
    monkeypatch.setattr(
        safety.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=line + "\n", stderr=""),
    )
    assert safety.is_calibre_desktop_running() is True


def test_desktop_running_fails_closed_on_pgrep_error(monkeypatch):
    """A regex/usage error (exit >=2) must be treated as 'assume running' so a
    broken probe blocks writes rather than silently allowing them."""
    monkeypatch.setattr(
        safety.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=2, stdout="", stderr="bad regex"),
    )
    assert safety.is_calibre_desktop_running() is True


def test_desktop_running_ignores_calibre_debug_spawns(monkeypatch):
    """A calibre-debug helper matches the pattern (calibre.app/) but is one of
    our own spawns, so it must not be counted as the desktop app running."""
    line = "123 /Applications/calibre.app/Contents/MacOS/calibre-debug --run-plugin"
    monkeypatch.setattr(
        safety.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=line + "\n", stderr=""),
    )
    assert safety.is_calibre_desktop_running() is False
