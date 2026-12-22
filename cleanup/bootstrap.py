"""One-time bootstrap: install custom columns and the scoreboard.

Idempotent — safe to re-run. Adds the small set of custom columns this
project needs, then creates `scoreboard.db` (a per-library SQLite file used
by the worker and web app).

Columns we add:
  #fix_confidence       float      0-1 overall confidence
  #fix_status           enum       untouched|needs_attention|confirmed|low_signal|junk_candidate|cluster_member
  #fix_isbn_confidence  float      0-1 ISBN trust score (separate from overall)
  #fix_bisac            text       comma-separated BISAC codes
  #fix_ai_tags          text       comma-separated AI tags
  #fix_notes            comments   human-readable evidence summary
  #fix_reviewed         bool       human signoff — "I checked this, it's clean"

Usage:
    python -m cleanup.bootstrap --library "/path/to/Calibre Library"
"""
from __future__ import annotations

import argparse
import sqlite3
import subprocess
import sys
from pathlib import Path

# Allow running as a module from the cleanup/ parent dir or as a script.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cleanup.lib.calibredb import find_calibredb  # noqa: E402


# (lookup_name, display_name, datatype, is_multiple, is_editable, display_options)
COLUMNS: list[tuple[str, str, str, bool, dict | None]] = [
    ("fix_confidence", "Fix · Confidence", "float", False, None),
    (
        "fix_status",
        "Fix · Status",
        "enumeration",
        False,
        {
            "enum_values": [
                "untouched",
                "needs_attention",
                "confirmed",
                "low_signal",
                "junk_candidate",
                "cluster_member",
            ],
            "enum_colors": [
                "gray",
                "orange",
                "green",
                "red",
                "purple",
                "blue",
            ],
        },
    ),
    ("fix_isbn_confidence", "Fix · ISBN Confidence", "float", False, None),
    ("fix_bisac", "Fix · BISAC", "text", False, None),
    ("fix_ai_tags", "Fix · AI Tags", "text", False, None),
    ("fix_notes", "Fix · Notes", "comments", False, None),
    # Human signoff — distinct from #fix_status (which is the MACHINE's
    # confidence-derived state). This is a person saying "I looked at this row
    # and it's clean", set via `python -m cleanup.review --mark <ids>`.
    ("fix_reviewed", "Fix · Reviewed", "bool", False, None),
]


def existing_column_names(library: Path) -> set[str]:
    """Read the set of installed custom-column lookup names directly from metadata.db."""
    db = library / "metadata.db"
    if not db.exists():
        raise FileNotFoundError(f"metadata.db not found at {db}")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT label FROM custom_columns").fetchall()
        return {r[0] for r in rows}
    finally:
        conn.close()


def add_column(
    library: Path,
    calibredb: str,
    lookup: str,
    display: str,
    datatype: str,
    is_multiple: bool,
    options: dict | None,
) -> None:
    """Wrap `calibredb add_custom_column`."""
    cmd = [calibredb, "--with-library", str(library), "add_custom_column"]
    if is_multiple:
        cmd.append("--is-multiple")
    if options:
        import json

        cmd.extend(["--display", json.dumps(options)])
    cmd.extend([lookup, display, datatype])
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"calibredb add_custom_column failed for {lookup}: {proc.stderr.strip()}"
        )


def init_scoreboard(library: Path) -> Path:
    """Create scoreboard.db beside metadata.db. Returns its path."""
    from cleanup.lib.scoreboard import init_db

    sb_path = library / "scoreboard.db"
    init_db(sb_path)
    return sb_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", required=True, type=Path)
    parser.add_argument(
        "--columns-only",
        action="store_true",
        help="Skip scoreboard creation; only add custom columns.",
    )
    parser.add_argument(
        "--scoreboard-only",
        action="store_true",
        help="Skip custom columns; only create the scoreboard.",
    )
    args = parser.parse_args()

    library: Path = args.library.expanduser().resolve()
    if not (library / "metadata.db").exists():
        print(f"✗ metadata.db not found at {library / 'metadata.db'}", file=sys.stderr)
        return 1

    if not args.scoreboard_only:
        calibredb = find_calibredb()
        existing = existing_column_names(library)
        for lookup, display, datatype, is_multiple, options in COLUMNS:
            if lookup in existing:
                print(f"  · {lookup} already present")
                continue
            print(f"  + adding column #{lookup}: {display} ({datatype})")
            add_column(library, calibredb, lookup, display, datatype, is_multiple, options)
        print("✓ custom columns installed")

    if not args.columns_only:
        sb_path = init_scoreboard(library)
        print(f"✓ scoreboard.db ready at {sb_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
