#!/usr/bin/env python3
"""
backup_metadata.py — Refresh per-book OPF metadata backups.

Calibre keeps a `metadata.opf` next to every book's format files. Those
OPFs are auto-updated every time `calibredb` writes — so under normal
operation the cleanup pipeline keeps them in sync for free. The exception
is direct-SQL writes (e.g. fix_pipes Phase 2b's author rename, which
edits `authors.name` directly because calibredb silently no-ops on
"equivalent" values). Those bypass the OPF refresh, leaving stale data.

Run this after any cleanup pass that included SQL writes. It executes:

    calibredb backup_metadata --all

which forces re-generation of every book's OPF, regardless of whether
it's currently in sync. Catastrophic recovery is the OPFs' real job:
if metadata.db ever dies, you can rebuild the library by re-importing
the OPF files alongside the format files.

Default mode is DRY-RUN — prints what it would do. Pass --apply to run.

Usage:
    python3 cleanup/backup_metadata.py --library "$LIB"
    python3 cleanup/backup_metadata.py --library "$LIB" --apply
"""
from __future__ import annotations

import argparse
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.calibredb import find_calibredb
from lib.safety import is_calibre_web_running, CALIBRE_WEB_URL
from lib.paths import get_paths


DEFAULT_LIBRARY = "/path/to/Calibre Library"


def count_books(db_path: Path) -> int:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM books").fetchone()[0])
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Refresh per-book OPF metadata backups via calibredb."
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--apply", action="store_true",
                        help="Actually run calibredb backup_metadata. Default is dry-run.")
    parser.add_argument("--skip-check", action="store_true",
                        help="Bypass the calibre-web liveness check.")
    args = parser.parse_args()

    library = Path(args.library)
    db_path = library / "metadata.db"
    paths = get_paths(library)

    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1

    try:
        calibredb_bin = find_calibredb()
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    n_books = count_books(db_path)

    print(f"calibredb: {calibredb_bin}")
    print(f"library:   {library}  (slug: {paths.slug})")
    print(f"books:     {n_books}")
    print(f"mode:      {'DRY RUN' if not args.apply else 'LIVE WRITE'}")
    print()

    if not args.apply:
        print(f"Would run: {calibredb_bin} --with-library '{library}' backup_metadata --all")
        print()
        print(f"This forces re-generation of metadata.opf in each of the {n_books} book")
        print(f"directories. Expect ~{n_books * 0.02:.0f}s on local disk, longer on USB.")
        print()
        print("Re-run with --apply to do it.")
        return 0

    # Live write path
    if not args.skip_check and is_calibre_web_running():
        print(f"ERROR: calibre-web appears to be running at {CALIBRE_WEB_URL}.\n"
              f"Stop it before refreshing OPFs (e.g. `docker compose stop calibre-web`).\n"
              f"Pass --skip-check if you're certain it's safe.", file=sys.stderr)
        return 1

    print(f"Running calibredb backup_metadata --all over {n_books} books...")
    start = time.time()
    proc = subprocess.run(
        [calibredb_bin, "--with-library", str(library), "backup_metadata", "--all"],
        capture_output=False,
    )
    elapsed = time.time() - start

    if proc.returncode != 0:
        print(f"\nERROR: calibredb exited {proc.returncode} after {elapsed:.0f}s.",
              file=sys.stderr)
        return 1

    print(f"\nDone in {elapsed:.0f}s. {n_books} OPF files refreshed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
