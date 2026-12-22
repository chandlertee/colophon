#!/usr/bin/env python3
"""
trash.py — List and empty the cleanup pipeline's trash directory.

Scripts that merge book records (fix_duplicates, fix_binary_duplicates)
move "loser" book directories into `<library>/.cleanup-trash/` instead
of deleting them. This script is the human-facing tool to review what's
in there and empty it once you're confident.

Usage:
    python3 cleanup/trash.py list   --library "$LIB"
    python3 cleanup/trash.py stats  --library "$LIB"
    python3 cleanup/trash.py empty  --library "$LIB" --apply
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.trash import Trash


DEFAULT_LIBRARY = "/path/to/Calibre Library"


def _fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} GB"


def cmd_stats(trash: Trash) -> int:
    s = trash.stats()
    print(f"Trash dir: {s['trash_dir']}")
    print(f"Exists:    {s['exists']}")
    print(f"Entries:   {s['entries_total']} total "
          f"({s['entries_present_on_disk']} present, "
          f"{s['entries_missing_on_disk']} already removed)")
    print(f"Disk use:  {_fmt_size(s['total_bytes'])}")
    if s["oldest"]:
        print(f"Oldest:    {s['oldest']}")
    if s["newest"]:
        print(f"Newest:    {s['newest']}")
    if s["by_script"]:
        print()
        print("By script:")
        for script, n in sorted(s["by_script"].items()):
            print(f"  {script:<24s} {n}")
    return 0


def cmd_list(trash: Trash, limit: int | None = None) -> int:
    entries = trash.list_entries()
    if not entries:
        print("(trash is empty or has never been used)")
        return 0
    if limit:
        entries = entries[-limit:]
    print(f"{len(entries)} entries (oldest first):")
    print(f"{'#':<4} {'when':<20} {'script':<24} {'book_id':<8} "
          f"{'size':>10}  title")
    print("-" * 96)
    for i, e in enumerate(entries):
        marker = "  " if e.exists else "✗ "  # ✗ = already cleaned up
        print(f"{i:<4} {marker}{e.timestamp:<18s} {e.script:<24s} "
              f"{e.book_id:<8d} {_fmt_size(e.size_bytes):>10}  "
              f"{e.title[:60]}")
    if any(not e.exists for e in entries):
        print()
        print("✗ marker means the entry was logged but the trashed directory "
              "no longer exists on disk (already emptied manually).")
    return 0


def cmd_empty(trash: Trash, apply: bool) -> int:
    s = trash.stats()
    if not s["exists"]:
        print(f"Nothing to empty — trash dir does not exist ({s['trash_dir']}).")
        return 0
    if s["entries_present_on_disk"] == 0:
        print("Trash dir exists but contains no entries on disk.")
        if not apply:
            print("Pass --apply to remove the (empty) trash dir anyway.")
            return 0

    print(f"Trash:     {s['trash_dir']}")
    print(f"Entries:   {s['entries_present_on_disk']} present on disk")
    print(f"Disk use:  {_fmt_size(s['total_bytes'])}")
    print()

    if not apply:
        print("This is a dry run. Re-run with --apply to delete the trash dir.")
        print()
        print("⚠  --apply is irreversible. Make sure you've verified the merges")
        print("   you've performed before emptying. Once gone, the original")
        print("   loser book files cannot be recovered from cleanup.")
        return 0

    result = trash.empty()
    print(f"Removed {result['removed_entries']} entries, "
          f"{_fmt_size(result['removed_bytes'])} freed.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="List or empty the cleanup pipeline's trash directory."
    )
    parser.add_argument("command", choices=["stats", "list", "empty"],
                        help="What to do. 'stats' is a summary; 'list' shows "
                             "every entry; 'empty' removes the trash dir.")
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--apply", action="store_true",
                        help="Only meaningful for 'empty'. Required to actually delete.")
    parser.add_argument("--limit", type=int, default=None,
                        help="With 'list', show only the last N entries.")
    args = parser.parse_args()

    library = Path(args.library)
    trash = Trash(library)

    if args.command == "stats":
        return cmd_stats(trash)
    if args.command == "list":
        return cmd_list(trash, args.limit)
    if args.command == "empty":
        return cmd_empty(trash, args.apply)
    return 1


if __name__ == "__main__":
    sys.exit(main())
