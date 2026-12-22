"""Mark books as human-verified-clean (or clear that signoff).

`#fix_status=confirmed` is the MACHINE's verdict (confidence score ≥ 0.90).
This is the separate, human signal: a person looked at the row and vouched
for it. It's stored as `reviewed_at` in the scoreboard and mirrored to the
`#fix_reviewed` Calibre column by the worker's `sync` pass.

Marking a book reviewed only touches the scoreboard (fast, no Calibre lock).
Run a `sync` pass afterwards to push `#fix_reviewed` into Calibre so it shows
in calibre-web.

Usage:
    # mark the worst-batch ids reviewed after you've cleaned them
    python -m cleanup.review --library "<LIB>" --mark 1,2,476,1002
    python -m cleanup.review --library "<LIB>" --mark-from worst100.csv

    # take a signoff back
    python -m cleanup.review --library "<LIB>" --unmark 476

    # see what's been reviewed
    python -m cleanup.review --library "<LIB>" --list
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

# Allow running as a module from the cleanup/ parent dir.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cleanup.lib import scoreboard  # noqa: E402
from cleanup.make_subset import load_ids  # noqa: E402  (reuse id-file parsing)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--library", required=True, type=Path)
    p.add_argument("--mark", default=None, help="Comma/space separated ids to mark reviewed")
    p.add_argument("--mark-from", type=Path, default=None, help="File of ids to mark (.csv/.json/.txt)")
    p.add_argument("--unmark", default=None, help="Comma/space separated ids to clear")
    p.add_argument("--list", action="store_true", help="List reviewed book ids and exit")
    args = p.parse_args(argv)

    library: Path = args.library.expanduser()
    sb_path = library / "scoreboard.db"
    if not sb_path.exists():
        print(
            f"✗ scoreboard.db not found at {sb_path}\n"
            f'  Bootstrap the library first: python -m cleanup.bootstrap --library "{library}"',
            file=sys.stderr,
        )
        return 1

    # Ensure the reviewed_at column exists (upgrades pre-existing scoreboards).
    scoreboard.init_db(sb_path)
    now = _now()

    with scoreboard.connect(sb_path) as conn:
        if args.list:
            rows = conn.execute(
                "SELECT book_id, reviewed_at FROM book "
                "WHERE reviewed_at IS NOT NULL AND reviewed_at != '' ORDER BY book_id"
            ).fetchall()
            print(f"{len(rows)} book(s) marked reviewed:")
            for r in rows:
                print(f"  {r['book_id']:>6}  {r['reviewed_at']}")
            return 0

        to_mark = load_ids(args.mark, args.mark_from)
        to_unmark = load_ids(args.unmark, None)
        if not to_mark and not to_unmark:
            print("✗ nothing to do — pass --mark / --mark-from / --unmark / --list.", file=sys.stderr)
            return 1

        for bid in to_mark:
            scoreboard.set_reviewed(conn, bid, True, now)
        for bid in to_unmark:
            scoreboard.set_reviewed(conn, bid, False, now)

    if to_mark:
        print(f"✓ marked {len(to_mark)} book(s) reviewed.")
    if to_unmark:
        print(f"✓ cleared review on {len(to_unmark)} book(s).")
    print(
        "→ run a sync pass to mirror #fix_reviewed into Calibre (Calibre must be quit):\n"
        f'    python -m cleanup.worker --library "{library}" --only sync'
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
