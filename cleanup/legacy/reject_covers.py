#!/usr/bin/env python3
"""
reject_covers.py — Revert a fix_covers install: trash the cover.jpg
and clear has_cover for one or more books.

Used by serve.py's `/api/reject_cover` endpoint when the user clicks ✗
on a /cards/review_covers card. Pulled into a standalone CLI so the
HTTP layer stays read-only, matching how trash_records.py is wired.

The book ids are NOT validated against any CSV — fix_covers stages
its installs through the audit log, not a queue, and the user is
explicitly opting in to revert. (Compare trash_records.py which DOES
validate against deletion_candidates.csv because the trash there is a
much harder destructive action.)

Usage:
    python3 cleanup/reject_covers.py --book-ids 123,456 --apply
    python3 cleanup/reject_covers.py --book-ids 7 --json --apply
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.safety import (
    safe_write_context, CalibreWebRunningError,
    CalibreDesktopRunningError, BackupError,
)
from lib.calibre_api import remove_covers, CalibreAPIError, find_calibre_debug
from lib.paths import get_paths
from lib.audit_log import AuditLog
from lib.trash import Trash


DEFAULT_LIBRARY = "/path/to/Calibre Library"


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


def lookup_book_info(library: Path, book_ids: list[int]
                     ) -> dict[int, dict[str, str]]:
    """{book_id: {title, relpath}} from metadata.db."""
    if not book_ids:
        return {}
    db = library / "metadata.db"
    if not db.exists():
        return {}
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        ids_sql = ",".join(str(int(i)) for i in book_ids)
        rows = conn.execute(
            f"SELECT id, title, path FROM books WHERE id IN ({ids_sql})"
        ).fetchall()
    finally:
        conn.close()
    return {r["id"]: {"title": r["title"] or "", "path": r["path"] or ""}
            for r in rows}


def main() -> int:
    parser = argparse.ArgumentParser(
        description=("Revert a cover install: trash cover.jpg, clear "
                     "has_cover. Recoverable via undo.py + the trash dir."),
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--book-ids", required=True,
                        help="Comma-separated list of book ids.")
    parser.add_argument("--apply", action="store_true",
                        help="Required for actual writes.")
    parser.add_argument("--skip-check", action="store_true")
    parser.add_argument("--json", action="store_true",
                        help="Emit a machine-readable JSON summary.")
    args = parser.parse_args()

    library = Path(args.library)
    if not (library / "metadata.db").exists():
        print(f"ERROR: metadata.db not found at {library}", file=sys.stderr)
        return 1

    paths = get_paths(library)
    book_ids = parse_ids(args.book_ids)
    if not book_ids:
        print("ERROR: no book ids supplied", file=sys.stderr)
        return 1

    if args.apply:
        try:
            find_calibre_debug()
        except FileNotFoundError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1

    info = lookup_book_info(library, book_ids)
    print(f"library: {library}  (slug: {paths.slug})")
    print(f"mode:    {'DRY RUN' if not args.apply else 'LIVE WRITE'}")
    print(f"books:   {len(book_ids)} requested, {len(info)} found in DB")
    for bid in book_ids:
        meta = info.get(bid, {})
        cover = library / meta.get("path", "") / "cover.jpg" if meta else None
        marker = "✓ has cover.jpg" if (cover and cover.exists()) else "(no cover file)"
        print(f"  #{bid:<5d}  {meta.get('title','(unknown)')[:60]:<60s}  {marker}")
    print()

    if not args.apply:
        print("Dry run. Re-run with --apply.")
        if args.json:
            print(json.dumps({"ok": True, "dry_run": True}))
        return 0

    log = AuditLog(script="reject_covers", library=library, paths=paths,
                   args=vars(args))
    trash = Trash(library)
    summary = {"ok": False, "trashed": 0, "removed": [],
               "skipped": [], "warnings": []}

    try:
        with safe_write_context(library, backup_dir=paths.backup_dir,
                                dry_run=False, skip_check=args.skip_check):
            # 1. Trash cover.jpg per book where it exists on disk.
            for bid in book_ids:
                meta = info.get(bid)
                if not meta:
                    summary["warnings"].append(
                        f"book #{bid}: not in DB"
                    )
                    continue
                cover = library / meta["path"] / "cover.jpg"
                if not cover.exists():
                    summary["warnings"].append(
                        f"book #{bid}: cover.jpg already missing"
                    )
                    continue
                title = meta.get("title", "") or f"book {bid}"
                try:
                    trash.move_files(
                        [cover], book_id=bid, title=title,
                        script="reject_covers",
                        reason="cover review: ✗ rejected",
                    )
                    summary["trashed"] += 1
                except Exception as e:
                    summary["warnings"].append(
                        f"book #{bid}: trash failed: {str(e)[:160]}"
                    )

            # 2. Clear has_cover via new_api bridge — single subprocess.
            try:
                bridge = remove_covers(library=library, book_ids=book_ids)
            except (CalibreAPIError, FileNotFoundError) as e:
                summary["warnings"].append(
                    f"remove_covers bridge failed: {str(e)[:200]}"
                )
                log.error(None, f"remove_covers bridge: {e}")
                bridge = None
            if bridge is not None:
                summary["removed"] = bridge.get("removed") or []
                summary["skipped"] = bridge.get("skipped") or []
                summary["warnings"].extend(bridge.get("warnings") or [])
                if not bridge.get("ok"):
                    summary["warnings"].append(
                        f"bridge did not complete: "
                        f"{bridge.get('error') or '(no error)'}"
                    )
                for bid in summary["removed"]:
                    log.record(bid, "clear_has_cover",
                               title=info.get(bid, {}).get("title", ""))
                summary["ok"] = True

            log_path = log.write()
    except CalibreWebRunningError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except CalibreDesktopRunningError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except BackupError as e:
        print(f"ERROR: backup failed: {e}", file=sys.stderr)
        return 1

    print(f"\nDone.")
    print(f"  covers trashed: {summary['trashed']}")
    print(f"  DB cleared:     {len(summary['removed'])}")
    if summary["warnings"]:
        for w in summary["warnings"][:20]:
            print(f"  warn: {w}")
    print(f"\nAudit log: {log_path}")

    if args.json:
        print(json.dumps(summary))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
