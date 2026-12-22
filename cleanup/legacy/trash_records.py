#!/usr/bin/env python3
"""
trash_records.py — Move whole book records into .cleanup-trash/ + drop
their DB rows.

Used by serve.py's `/api/trash` endpoint when the user trashes a card on
the deletion-candidates review page. The actual destructive work lives
here rather than inside the HTTP handler so the same flow can be run
from the CLI for batch cleanup or scripted recovery.

Each id is validated against the section's review CSV before we touch
anything — we refuse to remove a book that isn't actually in the
queued-for-deletion list. Belt-and-braces: this script is intentionally
narrow.

Usage:
    python3 cleanup/trash_records.py --book-ids 123,456,789 --apply
    python3 cleanup/trash_records.py --book-ids 123 --reason "manual" --apply
"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.safety import (
    safe_write_context, CalibreWebRunningError,
    CalibreDesktopRunningError, BackupError,
)
from lib.calibre_api import remove_books, CalibreAPIError, find_calibre_debug
from lib.paths import get_paths
from lib.audit_log import AuditLog
from lib.trash import Trash


DEFAULT_LIBRARY = "/path/to/Calibre Library"
SOURCE_CSV = "deletion_candidates.csv"  # the queue we validate against


def parse_ids(raw: str) -> list[int]:
    out: list[int] = []
    for piece in raw.split(","):
        piece = piece.strip()
        if not piece:
            continue
        try:
            out.append(int(piece))
        except ValueError:
            raise SystemExit(f"bad book id: {piece!r}")
    return out


def load_validated_ids(csv_path: Path) -> dict[int, dict]:
    """Return {book_id: row_dict} for every row in deletion_candidates.csv."""
    if not csv_path.exists():
        raise SystemExit(
            f"{csv_path} not found — run fix_covers first to generate the queue."
        )
    out: dict[int, dict] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            try:
                bid = int(row["book_id"])
            except (KeyError, ValueError):
                continue
            out[bid] = row
    return out


def lookup_book_dirs(library: Path, book_ids: list[int]) -> dict[int, Path]:
    """Resolve {book_id: book_dir} from metadata.db. We don't trust the CSV's
    cached book_dir column — paths drift if the library's been touched."""
    if not book_ids:
        return {}
    db_path = library / "metadata.db"
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        ids_sql = ",".join(str(int(i)) for i in book_ids)
        rows = conn.execute(
            f"SELECT id, path, title FROM books WHERE id IN ({ids_sql})"
        ).fetchall()
    finally:
        conn.close()
    return {row[0]: library / row[1] for row in rows if row[1]}


def main() -> int:
    parser = argparse.ArgumentParser(
        description=("Trash whole book records: move dir to .cleanup-trash/ + "
                     "drop DB row. Recoverable via undo.py.")
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--book-ids", required=True,
                        help="Comma-separated list of book IDs to trash.")
    parser.add_argument("--reason", default="garbage",
                        help="Short label written to the trash manifest.")
    parser.add_argument("--apply", action="store_true",
                        help="Required for actual writes. Without --apply, "
                             "prints the plan and exits.")
    parser.add_argument("--skip-check", action="store_true")
    parser.add_argument("--skip-validation", action="store_true",
                        help="Don't require ids to be in deletion_candidates.csv. "
                             "Only set this for manual one-off invocations.")
    parser.add_argument("--json", action="store_true",
                        help="Emit a machine-readable JSON summary on stdout.")
    args = parser.parse_args()

    library = Path(args.library)
    db_path = library / "metadata.db"
    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1

    paths = get_paths(library)
    book_ids = parse_ids(args.book_ids)
    if not book_ids:
        print("ERROR: no book ids supplied", file=sys.stderr)
        return 1

    # Validate against the queue unless explicitly opted out.
    queue: dict[int, dict] = {}
    if not args.skip_validation:
        csv_path = paths.report(SOURCE_CSV)
        queue = load_validated_ids(csv_path)
        unknown = [bid for bid in book_ids if bid not in queue]
        if unknown:
            print(
                f"ERROR: book id(s) not in {csv_path.name}: {unknown}. "
                f"Re-run fix_covers to refresh the queue, or pass "
                f"--skip-validation if you're sure.",
                file=sys.stderr,
            )
            return 1

    # Resolve book_dir from the live DB (don't trust the CSV cache).
    book_dirs = lookup_book_dirs(library, book_ids)
    missing_db = [bid for bid in book_ids if bid not in book_dirs]
    if missing_db:
        # These ids aren't in the DB anymore — treat as already-trashed,
        # no-op (don't fail the whole batch).
        print(f"WARN: {len(missing_db)} book id(s) not in DB "
              f"(already removed?): {missing_db}")

    work = [(bid, book_dirs[bid]) for bid in book_ids if bid in book_dirs]

    if args.apply:
        try:
            find_calibre_debug()
        except FileNotFoundError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1

    print(f"library:   {library}  (slug: {paths.slug})")
    print(f"backups:   {paths.backup_dir}")
    print(f"mode:      {'DRY RUN' if not args.apply else 'LIVE WRITE'}")
    print(f"books:     {len(work)} to trash, {len(missing_db)} already-gone")
    print()
    for bid, bdir in work[:20]:
        title = (queue.get(bid, {}).get("title") or "").strip()
        print(f"  #{bid:<5d}  {title[:60]}  ({bdir.name})")
    if len(work) > 20:
        print(f"  ... and {len(work) - 20} more")
    print()

    if not args.apply:
        print("Dry run. Re-run with --apply to commit.")
        if args.json:
            print(json.dumps({
                "ok": True, "dry_run": True,
                "would_trash": [bid for bid, _ in work],
                "already_gone": missing_db,
            }))
        return 0

    if not work and not missing_db:
        print("Nothing to do.")
        return 0

    log = AuditLog(script="trash_records", library=library, paths=paths,
                   args=vars(args))
    trash = Trash(library)
    summary = {
        "ok": False, "trashed_dirs": 0, "db_removed": [],
        "db_skipped": [], "warnings": [],
    }

    try:
        with safe_write_context(library, backup_dir=paths.backup_dir,
                                dry_run=False, skip_check=args.skip_check):
            # 1. Trash every book directory we can find.
            print(f"\nTrash dir: {trash.root}\n")
            trashed_dirs = 0
            for bid, bdir in work:
                title = (queue.get(bid, {}).get("title") or "").strip() or "(untitled)"
                if not bdir.exists():
                    summary["warnings"].append(
                        f"book #{bid}: book_dir already missing on disk ({bdir})"
                    )
                    continue
                try:
                    dest = trash.move_book_dir(
                        bdir, bid, title,
                        script="trash_records",
                        reason=args.reason,
                    )
                    if dest is not None:
                        trashed_dirs += 1
                        log.record(bid, "trash_book_dir",
                                   title=title,
                                   reason=args.reason,
                                   src=str(bdir), trash=str(dest))
                except Exception as e:
                    summary["warnings"].append(
                        f"book #{bid}: trash move failed: {str(e)[:200]}"
                    )
                    log.error(bid, f"trash move failed: {e}")

            summary["trashed_dirs"] = trashed_dirs

            # 2. Drop DB rows in a single calibre-debug subprocess.
            all_ids = [bid for bid, _ in work] + missing_db
            if all_ids:
                try:
                    result = remove_books(library=library, book_ids=all_ids)
                except (CalibreAPIError, FileNotFoundError) as e:
                    summary["warnings"].append(
                        f"calibre-debug remove_books failed: {str(e)[:300]}"
                    )
                    log.error(None, f"remove_books bridge failed: {e}")
                    result = None
                if result is not None:
                    summary["db_removed"] = result.get("removed") or []
                    summary["db_skipped"] = result.get("skipped") or []
                    for w in result.get("warnings") or []:
                        summary["warnings"].append(w)
                    if not result.get("ok"):
                        summary["warnings"].append(
                            f"remove transaction did not complete: "
                            f"{result.get('error') or '(no error)'}"
                        )
            summary["ok"] = True

            elapsed_log = log.write()

        # Out of context manager. Report.
        print(f"\nDone.")
        print(f"  directories trashed:    {summary['trashed_dirs']}")
        print(f"  DB rows removed:        {len(summary['db_removed'])}")
        if summary["db_skipped"]:
            print(f"  DB rows already gone:   {len(summary['db_skipped'])}")
        if summary["warnings"]:
            print(f"\n{len(summary['warnings'])} warning(s):")
            for w in summary["warnings"][:30]:
                print(f"  {w}")
        print(f"\nAudit log: {elapsed_log}")
        print(f"Trash:     {trash.root}")
    except CalibreWebRunningError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except CalibreDesktopRunningError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except BackupError as e:
        print(f"ERROR: backup failed — refusing to write. {e}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary))
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
