#!/usr/bin/env python3
"""
undo.py — List and restore snapshots of metadata.db taken by the cleanup pipeline.

Every --apply run of a cleanup script wraps its writes in
`safe_write_context()`, which snapshots metadata.db into
`cleanup/backups/<slug>/metadata-YYYYMMDD-HHMMSS.db` before touching
anything. A permanent baseline lives at `metadata-baseline.db`, set on
first run and never overwritten. This script makes those snapshots
restorable in a single command.

Restore is itself reversible: before overwriting metadata.db, undo.py
takes a fresh `metadata-pre-undo-YYYYMMDD-HHMMSS.db` snapshot. You can
restore *that* if you change your mind.

Default mode is DRY-RUN. Pass --apply to actually overwrite metadata.db.

Usage:
    python3 cleanup/undo.py --library "$LIB"                  # list snapshots
    python3 cleanup/undo.py --library "$LIB" --list           # same
    python3 cleanup/undo.py --library "$LIB" --restore latest
    python3 cleanup/undo.py --library "$LIB" --restore baseline
    python3 cleanup/undo.py --library "$LIB" --restore metadata-20260516-233630.db
    python3 cleanup/undo.py --library "$LIB" --restore baseline --apply
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.safety import (
    BASELINE_NAME, is_calibre_web_running, snapshot_db,
    BackupError, CalibreWebRunningError, CALIBRE_WEB_URL,
)
from lib.paths import get_paths
from lib.audit_log import AuditLog


DEFAULT_LIBRARY = "/path/to/Calibre Library"


# ---------------------------------------------------------------------------
# Snapshot listing
# ---------------------------------------------------------------------------
def list_snapshots(backup_dir: Path) -> list[Path]:
    """All snapshot files in backup_dir, baseline first then newest-first."""
    if not backup_dir.exists():
        return []
    baseline = backup_dir / BASELINE_NAME
    timestamped = sorted(
        (p for p in backup_dir.glob("metadata-*.db") if p.name != BASELINE_NAME),
        reverse=True,
    )
    out: list[Path] = []
    if baseline.exists():
        out.append(baseline)
    out.extend(timestamped)
    return out


def is_valid_sqlite(path: Path) -> bool:
    """Confirm path is a real SQLite DB (not random garbage)."""
    if not path.exists() or path.stat().st_size < 100:
        return False
    try:
        with path.open("rb") as f:
            header = f.read(16)
    except OSError:
        return False
    return header.startswith(b"SQLite format 3\x00")


def count_books(db_path: Path) -> int | None:
    """Quick book count from a SQLite DB. None on any failure."""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT COUNT(*) FROM books").fetchone()
            return int(row[0]) if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def humanize_age(ts: datetime) -> str:
    delta = datetime.now() - ts
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def print_snapshot_table(snapshots: list[Path], current_db: Path) -> None:
    if not snapshots:
        print("No snapshots found. (Have you run any --apply step yet?)")
        return

    current_count = count_books(current_db) if current_db.exists() else None
    current_size = current_db.stat().st_size if current_db.exists() else 0

    print(f"{'#':<3} {'name':<34} {'when':<12} {'size':>9}  books  Δbooks")
    print("-" * 80)
    for i, p in enumerate(snapshots):
        try:
            mtime = datetime.fromtimestamp(p.stat().st_mtime)
            size = p.stat().st_size
        except OSError:
            mtime, size = None, 0
        when = humanize_age(mtime) if mtime else "?"
        books = count_books(p)
        books_str = str(books) if books is not None else "?"
        if books is not None and current_count is not None:
            diff = books - current_count
            diff_str = f"{diff:+d}" if diff else "—"
        else:
            diff_str = "?"
        marker = " (baseline)" if p.name == BASELINE_NAME else ""
        name = p.name + marker
        print(f"{i:<3} {name:<34} {when:<12} {size/1024/1024:>6.2f}M  "
              f"{books_str:>5}  {diff_str:>6}")
    print()
    print(f"current metadata.db: {current_size/1024/1024:>6.2f}M  "
          f"{current_count if current_count is not None else '?':>5} books")
    print()
    print("Δbooks shows snapshot - current. Negative = restoring would shrink the library.")


# ---------------------------------------------------------------------------
# Snapshot resolution
# ---------------------------------------------------------------------------
def resolve_snapshot(spec: str, backup_dir: Path) -> Path:
    """Map a user spec to an actual snapshot path. Raises FileNotFoundError if it can't resolve."""
    snapshots = list_snapshots(backup_dir)
    by_name = {p.name: p for p in snapshots}

    if spec in ("baseline", BASELINE_NAME):
        baseline = backup_dir / BASELINE_NAME
        if not baseline.exists():
            raise FileNotFoundError(f"No baseline snapshot at {baseline}")
        return baseline

    if spec == "latest":
        non_baseline = [p for p in snapshots if p.name != BASELINE_NAME]
        if not non_baseline:
            raise FileNotFoundError(
                f"No timestamped snapshots in {backup_dir}. "
                "Try --restore baseline if a baseline exists."
            )
        return non_baseline[0]  # already sorted newest-first

    # By index?
    if spec.isdigit():
        i = int(spec)
        if i < 0 or i >= len(snapshots):
            raise FileNotFoundError(
                f"Index {i} out of range — only {len(snapshots)} snapshots available."
            )
        return snapshots[i]

    # By filename?
    if spec in by_name:
        return by_name[spec]

    # By absolute or relative path?
    p = Path(spec)
    if p.exists() and p.is_file():
        return p

    raise FileNotFoundError(
        f"Snapshot {spec!r} not found. Try 'latest', 'baseline', a number from the "
        f"index column, or one of the filenames in --list."
    )


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------
def restore(
    snapshot: Path, library: Path, backup_dir: Path,
    apply: bool, skip_check: bool,
) -> int:
    db_path = library / "metadata.db"

    if not is_valid_sqlite(snapshot):
        print(f"ERROR: {snapshot} is not a valid SQLite file. Refusing to restore.",
              file=sys.stderr)
        return 1

    snap_count = count_books(snapshot)
    cur_count = count_books(db_path) if db_path.exists() else None

    print(f"snapshot: {snapshot}")
    print(f"  size:   {snapshot.stat().st_size/1024/1024:.2f} MB")
    print(f"  books:  {snap_count if snap_count is not None else '?'}")
    print()
    if db_path.exists():
        print(f"current:  {db_path}")
        print(f"  size:   {db_path.stat().st_size/1024/1024:.2f} MB")
        print(f"  books:  {cur_count if cur_count is not None else '?'}")
    else:
        print(f"current:  (no metadata.db at {db_path})")
    print()

    if snap_count is not None and cur_count is not None:
        diff = snap_count - cur_count
        if diff < 0:
            print(f"⚠ Restoring will SHRINK the library by {-diff} book(s).")
            print(f"  Books added after this snapshot was taken will be removed from the catalog.")
            print(f"  Their on-disk files will become orphans (still on disk, but no Calibre record).")
            print()
        elif diff > 0:
            print(f"⚠ Restoring will GROW the library by {diff} book(s).")
            print(f"  Books that were removed after this snapshot will reappear in the catalog,")
            print(f"  but their on-disk files may no longer exist (yielding 'missing format' errors).")
            print()

    if not apply:
        print("Dry run. Re-run with --apply to actually restore.")
        return 0

    # Live restore path.
    if not skip_check and is_calibre_web_running():
        print(f"ERROR: calibre-web appears to be running at {CALIBRE_WEB_URL}.\n"
              f"Stop it before restoring (e.g. `docker compose stop calibre-web`).\n"
              f"Pass --skip-check if you're certain it's safe.", file=sys.stderr)
        return 1

    # Take a pre-undo snapshot so the restore is itself reversible.
    if db_path.exists():
        try:
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            pre = backup_dir / f"metadata-pre-undo-{ts}.db"
            backup_dir.mkdir(parents=True, exist_ok=True)
            # Use the same SQLite-backup API safe_write_context uses — WAL-aware.
            src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            dst = sqlite3.connect(str(pre))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            print(f"[safety] pre-undo snapshot of current state: {pre}")
        except sqlite3.Error as e:
            print(f"ERROR: pre-undo snapshot failed ({e}). Refusing to restore.",
                  file=sys.stderr)
            return 1
    else:
        print("[safety] no current metadata.db to snapshot; restoring into empty slot.")

    shutil.copy(snapshot, db_path)
    print(f"\nRestored {snapshot.name} → {db_path}")

    log = AuditLog(script="undo", library=library, paths=get_paths(library))
    log.record(0, "restore_snapshot",
               snapshot=str(snapshot), snapshot_books=snap_count,
               previous_books=cur_count)
    print(f"Audit log: {log.write()}")

    print(f"To undo this undo, re-run with --restore latest --apply (the pre-undo")
    print(f"snapshot is now the most recent timestamped backup).")
    return 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(
        description="List and restore snapshots of metadata.db.",
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--list", action="store_true",
                        help="List available snapshots (default action if no --restore given).")
    parser.add_argument("--restore", default=None,
                        help="Snapshot to restore: 'latest', 'baseline', a list index, "
                             "a filename, or a full path.")
    parser.add_argument("--apply", action="store_true",
                        help="Actually overwrite metadata.db. Default is dry-run.")
    parser.add_argument("--skip-check", action="store_true",
                        help="Bypass the calibre-web liveness check.")
    args = parser.parse_args()

    library = Path(args.library)
    db_path = library / "metadata.db"
    paths = get_paths(library)

    print(f"library:   {library}  (slug: {paths.slug})")
    print(f"backups:   {paths.backup_dir}")
    print()

    if args.restore is None or args.list:
        snapshots = list_snapshots(paths.backup_dir)
        print_snapshot_table(snapshots, db_path)
        if args.restore is None:
            return 0
        print()

    try:
        snap = resolve_snapshot(args.restore, paths.backup_dir)
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    return restore(snap, library, paths.backup_dir, args.apply, args.skip_check)


if __name__ == "__main__":
    sys.exit(main())
