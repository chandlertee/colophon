#!/usr/bin/env python3
"""
fix_year_suffix.py — Strip trailing (YYYY) from titles.

Many titles have a parenthetical year wedged into the title field as a
trailing parenthetical: "Internet of Things with Arduino Cookbook (2016)".
The year doesn't belong in the title — it's noise.

DEFAULT BEHAVIOR: strip the trailing `(YYYY)` from the title. Do NOT modify
`pubdate`. We can't reliably tell if that year was the publication date, a
reprint year, an edition year, or just noise — so we don't guess. The year
is preserved in the report CSV and in the backup snapshot if you want it.

OPT-IN (--with-pubdate): also fill in `pubdate = YYYY-01-01` for books where
pubdate is currently empty (Calibre's sentinel). Never overwrites an existing
pubdate. Useful if you'd rather have a best-guess year than no year.

Default mode is DRY-RUN. Pass --apply to write.

Usage:
    python3 cleanup/fix_year_suffix.py                       # dry-run, strip only
    python3 cleanup/fix_year_suffix.py --apply               # write, strip only
    python3 cleanup/fix_year_suffix.py --with-pubdate        # dry-run, also fill empty pubdates
    python3 cleanup/fix_year_suffix.py --with-pubdate --apply
"""
from __future__ import annotations

import argparse
import csv
import re
import sqlite3
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.safety import safe_write_context, CalibreWebRunningError, BackupError
from lib.calibredb import CalibreDB, find_calibredb
from lib.paths import get_paths
from lib.audit_log import AuditLog


DEFAULT_LIBRARY = "/path/to/Calibre Library"

# Trailing " (YYYY)" where YYYY is a plausible publication year
YEAR_SUFFIX_PAT = re.compile(r"\s*\((1[6-9]\d{2}|20\d{2})\)\s*$")


@dataclass
class YearFix:
    book_id: int
    original_title: str
    proposed_title: str
    extracted_year: int
    current_pubdate_year: int | None  # None means Calibre's "unknown" sentinel
    will_set_pubdate: bool            # True only if --with-pubdate AND pubdate empty


def parse_pubdate_year(pubdate_str: str | None) -> int | None:
    """Extract the year from a Calibre pubdate string, or None if it's the sentinel.

    Calibre stores "unknown" as `0101-01-01 00:00:00+00:00`. Anything with a
    year < 1000 is treated as missing.
    """
    if not pubdate_str:
        return None
    try:
        year = int(pubdate_str[:4])
        return year if year >= 1000 else None
    except (ValueError, IndexError):
        return None


def gather_fixes(db_path: Path, with_pubdate: bool) -> list[YearFix]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    rows = conn.execute("SELECT id, title, pubdate FROM books").fetchall()
    fixes: list[YearFix] = []

    for row in rows:
        title = row["title"] or ""
        m = YEAR_SUFFIX_PAT.search(title)
        if not m:
            continue

        year = int(m.group(1))
        new_title = title[: m.start()].rstrip()
        if not new_title:
            continue  # never strip to an empty title

        pub_year = parse_pubdate_year(row["pubdate"])
        # Only set pubdate if explicitly requested AND current is empty —
        # never overwrite an existing pubdate.
        will_set = with_pubdate and pub_year is None

        fixes.append(YearFix(
            book_id=row["id"],
            original_title=title,
            proposed_title=new_title,
            extracted_year=year,
            current_pubdate_year=pub_year,
            will_set_pubdate=will_set,
        ))

    conn.close()
    return fixes


def write_report(fixes: list[YearFix], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "book_id", "original_title", "proposed_title",
            "extracted_year", "current_pubdate_year", "will_set_pubdate",
        ])
        for fx in fixes:
            w.writerow([
                fx.book_id, fx.original_title, fx.proposed_title,
                fx.extracted_year,
                "" if fx.current_pubdate_year is None else fx.current_pubdate_year,
                "yes" if fx.will_set_pubdate else "no",
            ])


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Strip trailing (YYYY) from titles. Pubdate is NOT touched by default."
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--apply", action="store_true",
                        help="Actually write changes. Default is dry-run.")
    parser.add_argument("--with-pubdate", action="store_true",
                        help="ALSO fill pubdate=YYYY-01-01, but ONLY for books "
                             "whose pubdate is currently empty. Never overwrites.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Only process the first N matches.")
    parser.add_argument("--skip-check", action="store_true",
                        help="Skip the 'is calibre-web running?' guard.")
    parser.add_argument("--report", default=None,
                        help="Report CSV path (default: cleanup/reports/<library-slug>/fix_year_suffix_report.csv)")
    args = parser.parse_args()

    library = Path(args.library)
    db_path = library / "metadata.db"
    dry_run = not args.apply

    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1

    paths = get_paths(library)
    report_path = Path(args.report) if args.report else paths.report("fix_year_suffix_report.csv")

    try:
        calibredb_bin = find_calibredb()
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    print(f"calibredb:    {calibredb_bin}")
    print(f"library:      {library}  (slug: {paths.slug})")
    print(f"report:       {report_path}")
    print(f"backups:      {paths.backup_dir}")
    print(f"mode:         {'DRY RUN' if dry_run else 'LIVE WRITE'}")
    print(f"pubdate:      {'WILL FILL empties (--with-pubdate)' if args.with_pubdate else 'leave untouched'}")
    print()

    print("Scanning for titles ending in (YYYY)...")
    fixes = gather_fixes(db_path, with_pubdate=args.with_pubdate)
    if args.limit:
        fixes = fixes[: args.limit]

    will_set_count = sum(1 for f in fixes if f.will_set_pubdate)
    strip_only_count = len(fixes) - will_set_count

    print(f"Found {len(fixes)} titles with trailing (YYYY).")
    print(f"  Title strip only:                {strip_only_count}")
    if args.with_pubdate:
        print(f"  Title strip + fill empty pubdate: {will_set_count}")
    print()

    # Sub-buckets for visibility
    have_pubdate = sum(1 for f in fixes if f.current_pubdate_year is not None)
    empty_pubdate = len(fixes) - have_pubdate
    print(f"Current pubdate state across these {len(fixes)} books:")
    print(f"  pubdate already set:  {have_pubdate}")
    print(f"  pubdate empty:        {empty_pubdate}")
    print()

    print("Sample (first 15):")
    for fx in fixes[:15]:
        if fx.current_pubdate_year is None:
            pub_note = "pubdate empty"
        else:
            agree = "==" if fx.current_pubdate_year == fx.extracted_year else "!="
            pub_note = f"pubdate={fx.current_pubdate_year} {agree} title-year={fx.extracted_year}"
        pubdate_action = (f"  -> will set pubdate={fx.extracted_year}-01-01"
                          if fx.will_set_pubdate else "")
        print(f"  [#{fx.book_id}]  ({pub_note}){pubdate_action}")
        print(f"     before: {fx.original_title}")
        print(f"     after:  {fx.proposed_title}")
    print()

    write_report(fixes, report_path)
    print(f"Full report: {report_path}")
    print()

    if dry_run:
        print("Dry run. Re-run with --apply to write.")
        if not args.with_pubdate:
            print("(Tip: add --with-pubdate if you want empty pubdates filled with the title year.)")
        return 0

    # ---- LIVE WRITE ----
    log = AuditLog(script="fix_year_suffix", library=library, paths=paths, args=vars(args))
    try:
        with safe_write_context(library, backup_dir=paths.backup_dir,
                                dry_run=False, skip_check=args.skip_check):
            db = CalibreDB(library, calibredb_bin)

            print(f"Applying {len(fixes)} title strips"
                  + (f" (+ {will_set_count} pubdate fills)" if args.with_pubdate else "")
                  + "...")
            start = time.time()
            applied = 0
            failed: list[tuple[int, str]] = []
            for i, fx in enumerate(fixes, 1):
                fields: dict[str, str] = {"title": fx.proposed_title}
                if fx.will_set_pubdate:
                    fields["pubdate"] = f"{fx.extracted_year}-01-01"
                try:
                    db.set_metadata(fx.book_id, fields)
                    applied += 1
                    log.record(fx.book_id, "strip_year_suffix",
                               old_title=fx.current_title, new_title=fx.proposed_title,
                               extracted_year=fx.extracted_year,
                               pubdate_set=fx.will_set_pubdate)
                except Exception as e:
                    msg = str(e)[:200]
                    failed.append((fx.book_id, msg))
                    log.error(fx.book_id, msg, old_title=fx.current_title)
                if i % 10 == 0 or i == len(fixes):
                    elapsed = time.time() - start
                    rate = i / elapsed if elapsed > 0 else 0
                    eta = (len(fixes) - i) / rate if rate > 0 else 0
                    print(f"  [{i}/{len(fixes)}] applied={applied} "
                          f"failed={len(failed)} ({rate:.1f}/s, ETA {eta:.0f}s)")

            elapsed = time.time() - start
            print(f"\nDone. Applied {applied}, failed {len(failed)} in {elapsed:.0f}s.")
            if failed:
                print("\nFailures:")
                for bid, msg in failed[:20]:
                    print(f"  #{bid}: {msg[:160]}")
            print(f"Audit log: {log.write()}")
    except CalibreWebRunningError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except BackupError as e:
        print(f"ERROR: backup failed — refusing to write. {e}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
