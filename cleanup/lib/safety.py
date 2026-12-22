"""Pre-write safety for Calibre cleanup tools.

Every write against `metadata.db` is wrapped in `safe_write_context()`, which:
  1. Refuses to proceed if calibre-web is reachable (concurrent writers risk
     SQLite corruption).
  2. Snapshots the DB to a backup directory using SQLite's own backup API
     (WAL-aware, transactionally consistent — safer than `shutil.copy`).
  3. Establishes a permanent baseline backup on first run.
  4. Prunes old timestamped snapshots, keeping the most recent N.

Usage:
    from lib.safety import safe_write_context
    with safe_write_context(library_path) as db_path:
        # ... perform writes (e.g. via calibredb) ...
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

DEFAULT_BACKUP_DIR = Path("cleanup/backups")
BASELINE_NAME = "metadata-baseline.db"
KEEP_RECENT = 10
CALIBRE_WEB_URL = os.environ.get("CALIBRE_WEB_URL", "http://localhost:8083/")


class CalibreWebRunningError(Exception):
    """calibre-web appears to be running — refusing to write."""


class CalibreDesktopRunningError(Exception):
    """Calibre.app desktop is running — refusing to write.

    Calibre's own `calibredb remove` refuses to run when another Calibre
    process holds the library. The result is half-applied merges: formats
    get added, directories get trashed, but loser DB rows remain. We catch
    this up-front so the user closes Calibre before we start the work.
    """


class BackupError(Exception):
    """The pre-write snapshot failed."""


def is_calibre_web_running(url: str = CALIBRE_WEB_URL, timeout: float = 1.0) -> bool:
    """Best-effort: is there an HTTP server reachable at calibre-web's port?"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status < 500
    except urllib.error.URLError:
        return False
    except Exception:
        return False


# POSIX ERE (see is_calibre_desktop_running) — must stay free of PCRE-only
# constructs like (?:...) and \b so macOS/BSD pgrep can compile it.
CALIBRE_DESKTOP_PGREP_PATTERN = r"calibre\.app/|/calibre-(server|gui|parallel)|/calibre$"


def is_calibre_desktop_running() -> bool:
    """Detect a running Calibre.app / calibre / calibre-server process.

    Uses pgrep with a regex that targets the Calibre desktop binaries
    only — we don't want to flag the cleanup scripts themselves, even
    though their command line contains "calibre".

    The pattern is POSIX ERE, NOT PCRE: macOS/BSD `pgrep` compiles with
    `regcomp` and rejects `(?:...)` non-capturing groups and `\b` word
    boundaries (it exits 2 — "repetition-operator operand invalid"). Use a
    plain capturing group and anchors only. A regex/usage error (exit >=2) is
    treated as "can't tell" → assume running, so a broken probe fails closed
    (blocks writes) instead of silently green-lighting them.
    """
    try:
        proc = subprocess.run(
            ["pgrep", "-fl", CALIBRE_DESKTOP_PGREP_PATTERN],
            capture_output=True, text=True, timeout=2,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    if proc.returncode == 1:
        return False  # pgrep: no matching process
    if proc.returncode != 0:
        # pgrep error (bad regex, etc.) — fail closed rather than pretend
        # nothing is running.
        return True
    for line in proc.stdout.splitlines():
        # Belt and braces: exclude our own scripts / calibre-debug spawns.
        lower = line.lower()
        if "calibre-debug" in lower or "fix_duplicates" in lower or "serve.py" in lower:
            continue
        if "cleanup/" in lower:
            continue
        return True
    return False


def snapshot_db(db_path: Path, backup_dir: Path) -> Path:
    """Take a SQLite backup of `db_path` into `backup_dir`. Returns the new file.

    Uses sqlite3.Connection.backup() which performs a consistent online
    snapshot even if the source is in WAL mode.
    """
    if not db_path.exists():
        raise BackupError(f"source DB not found: {db_path}")

    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = backup_dir / f"metadata-{ts}.db"

    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    dst = sqlite3.connect(str(out_path))
    try:
        src.backup(dst)
    except Exception as e:
        try:
            out_path.unlink()
        except FileNotFoundError:
            pass
        raise BackupError(f"sqlite backup failed: {e}") from e
    finally:
        dst.close()
        src.close()

    # Permanent baseline on first run
    baseline = backup_dir / BASELINE_NAME
    if not baseline.exists():
        shutil.copy(out_path, baseline)

    # Retention: keep most recent KEEP_RECENT non-baseline snapshots
    snapshots = sorted(
        [p for p in backup_dir.glob("metadata-*.db") if p.name != BASELINE_NAME],
        reverse=True,
    )
    for old in snapshots[KEEP_RECENT:]:
        try:
            old.unlink()
        except FileNotFoundError:
            pass

    return out_path


@contextmanager
def safe_write_context(
    library_path: Path,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    dry_run: bool = False,
    skip_check: bool = False,
):
    """Context manager that ensures the DB is safe to write to.

    Args:
        library_path: directory containing metadata.db
        backup_dir:   where snapshots are written
        dry_run:      if True, skip backup and checks (no writes will happen)
        skip_check:   if True, do not refuse on calibre-web running
    """
    db_path = Path(library_path) / "metadata.db"
    if not db_path.exists():
        raise BackupError(f"metadata.db not found at {db_path}")

    if dry_run:
        print("[safety] DRY RUN — backup and write checks skipped")
        yield db_path
        return

    if not skip_check and is_calibre_web_running():
        raise CalibreWebRunningError(
            f"calibre-web appears to be running at {CALIBRE_WEB_URL}. "
            "Stop it before applying changes (e.g. `docker compose stop calibre-web`). "
            "Pass --skip-check if you're certain it's safe."
        )
    if not skip_check and is_calibre_desktop_running():
        raise CalibreDesktopRunningError(
            "Calibre.app (or calibre-server) is running. Quit it before "
            "applying changes — calibredb's internal lock will refuse "
            "writes and leave half-merged book records. "
            "Pass --skip-check if you're certain it's safe."
        )

    snapshot = snapshot_db(db_path, Path(backup_dir))
    print(f"[safety] DB snapshot saved: {snapshot}")
    baseline = Path(backup_dir) / BASELINE_NAME
    if baseline.exists():
        print(f"[safety] baseline preserved:  {baseline}")

    yield db_path
