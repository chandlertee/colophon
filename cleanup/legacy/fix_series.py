#!/usr/bin/env python3
"""
fix_series.py — Extract series + index from titles like "Series, Book 3: Subtitle".

Calibre tracks series and series_index as first-class metadata fields,
but many imports stuff the series info into the title instead. This
script finds books with no series populated, extracts what it can from
the title, and writes via calibredb.

Two confidence tiers:

  high (--apply auto-merges):
    Explicit series marker AND a subtitle after the number — both parts
    are unambiguous. Patterns:
      "<Series>, Book N: <Subtitle>"      (also Vol, Volume, Bk, #)
      "<Series> #N - <Subtitle>"           (also : – —)
      "<Series>, Vol N – <Subtitle>"
    → series=<Series>, series_index=N, title=<Subtitle>

  medium (review-only by default; --apply with action='accept'):
    Explicit marker but no subtitle to extract. The title stays as the
    series name; only series + series_index get set. Patterns:
      "<Series>, Book N"
      "<Series> #N"
      "<Series> (Book N)"
    → series=<Series>, series_index=N, title unchanged

Ambiguous trailing numbers (e.g. "Foundation 3" with no marker) are
skipped — too many false positives ("Catch-22", "1984", etc.).

Same CSV + action-column overrides as fix_duplicates: edit the
`action` column to `reject` (skip an auto row) or `accept` (force a
review row to merge). Default dry-run; --apply writes via calibredb.

Usage:
    python3 cleanup/fix_series.py --library "$LIB"
    python3 cleanup/fix_series.py --library "$LIB" --apply
"""
from __future__ import annotations

import argparse
import codecs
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

ACCEPT_VALUES = {"accept", "accepted", "yes", "y", "true", "1", "ok"}

# Series-marker keywords. Case-insensitive. The number can be 1-3 digits
# — keeps us out of trouble with things like ISBN-shaped trailing runs.
MARKER = r"(?:#|Book|Bk\.?|Vol\.?|Volume)"
NUM = r"(\d{1,3})"
SEP = r"[\s,]+"

# High-confidence: series, marker, number, separator, subtitle
PAT_HIGH = re.compile(
    rf"^(?P<series>.+?){SEP}{MARKER}\s*{NUM}\s*[:\-–—]\s*(?P<subtitle>\S.+?)\s*$",
    re.IGNORECASE,
)
# Medium-confidence: series, marker, number — no subtitle
PAT_MED_TRAIL = re.compile(
    rf"^(?P<series>.+?){SEP}{MARKER}\s*{NUM}\s*$",
    re.IGNORECASE,
)
PAT_MED_PAREN = re.compile(
    rf"^(?P<series>.+?)\s*\({MARKER}\s*{NUM}\)\s*$",
    re.IGNORECASE,
)


@dataclass
class Proposal:
    book_id: int
    tier: str                  # "high" | "medium"
    current_title: str
    proposed_series: str
    proposed_index: int
    proposed_title: str        # may equal current_title for medium tier
    matched_pattern: str

    @property
    def title_changes(self) -> bool:
        return self.proposed_title != self.current_title


def parse_title(title: str) -> Proposal | None:
    """Try the patterns in order. Return the first match, or None."""
    if not title or len(title) < 4:
        return None

    m = PAT_HIGH.match(title)
    if m:
        series = m.group("series").strip().rstrip(",;:-–— ").strip()
        if not series:
            return None
        return Proposal(
            book_id=0,  # caller fills in
            tier="high",
            current_title=title,
            proposed_series=series,
            proposed_index=int(m.group(2)),
            proposed_title=m.group("subtitle").strip(),
            matched_pattern="<series>, marker N : <subtitle>",
        )

    m = PAT_MED_TRAIL.match(title)
    if m:
        series = m.group("series").strip().rstrip(",;:-–— ").strip()
        if not series:
            return None
        return Proposal(
            book_id=0,
            tier="medium",
            current_title=title,
            proposed_series=series,
            proposed_index=int(m.group(2)),
            proposed_title=series,
            matched_pattern="<series>, marker N",
        )

    m = PAT_MED_PAREN.match(title)
    if m:
        series = m.group("series").strip().rstrip(",;:-–— ").strip()
        if not series:
            return None
        return Proposal(
            book_id=0,
            tier="medium",
            current_title=title,
            proposed_series=series,
            proposed_index=int(m.group(2)),
            proposed_title=series,
            matched_pattern="<series> (marker N)",
        )

    return None


def gather_proposals(db_path: Path) -> list[Proposal]:
    """Find books with no series populated and a title matching one of the patterns."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # books.series_index defaults to 1.0 in Calibre — it's per-book column.
    # Series NAME comes from the series table via books_series_link.
    books_with_series = {
        r[0] for r in conn.execute("SELECT DISTINCT book FROM books_series_link")
    }
    rows = conn.execute("SELECT id, title FROM books").fetchall()
    conn.close()

    proposals: list[Proposal] = []
    for row in rows:
        if row["id"] in books_with_series:
            continue
        p = parse_title(row["title"] or "")
        if p:
            p.book_id = row["id"]
            proposals.append(p)
    return proposals


# ---------------------------------------------------------------------------
# Report / action overrides (same shape as fix_duplicates)
# ---------------------------------------------------------------------------
REPORT_COLUMNS = [
    "book_id", "tier", "matched_pattern",
    "current_title", "proposed_title", "proposed_series", "proposed_index",
    "title_changes", "auto_applies", "action",
]


def write_report(proposals: list[Proposal], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("", encoding="utf-8")  # truncate
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(REPORT_COLUMNS)
        # High first, then medium; within each, sort by book_id for stable diffs.
        for p in sorted(proposals, key=lambda x: (x.tier != "high", x.book_id)):
            w.writerow([
                p.book_id, p.tier, p.matched_pattern,
                p.current_title, p.proposed_title,
                p.proposed_series, p.proposed_index,
                "yes" if p.title_changes else "no",
                "yes" if p.tier == "high" else "no",
                "",
            ])


def detect_encoding(path: Path) -> str:
    with path.open("rb") as f:
        head = f.read(4)
    if head.startswith(codecs.BOM_UTF16_LE) or head.startswith(codecs.BOM_UTF16_BE):
        return "utf-16"
    if head.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    return "utf-8"


def load_actions(report_path: Path) -> dict[int, str]:
    """book_id -> 'accept' or 'reject' from the CSV's action column."""
    if not report_path.exists():
        return {}
    actions: dict[int, str] = {}
    with report_path.open("r", encoding=detect_encoding(report_path), newline="") as f:
        for row in csv.DictReader(f):
            a = (row.get("action") or "").strip().lower()
            if a in ("reject", "accept") or a in ACCEPT_VALUES:
                normalized = "reject" if a == "reject" else "accept"
                try:
                    actions[int(row["book_id"])] = normalized
                except (KeyError, ValueError):
                    continue
    return actions


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract series + index from titles into Calibre's series fields."
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--apply", action="store_true",
                        help="Actually write changes. Default is dry-run.")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--skip-check", action="store_true")
    parser.add_argument("--report", default=None,
                        help="Report CSV path "
                             "(default: cleanup/reports/<slug>/fix_series_report.csv)")
    args = parser.parse_args()

    library = Path(args.library)
    db_path = library / "metadata.db"
    dry_run = not args.apply

    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1

    paths = get_paths(library)
    report_path = Path(args.report) if args.report else paths.report("fix_series_report.csv")

    calibredb_bin = None
    if args.apply:
        try:
            calibredb_bin = find_calibredb()
        except FileNotFoundError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1

    print(f"library:   {library}  (slug: {paths.slug})")
    print(f"report:    {report_path}")
    print(f"backups:   {paths.backup_dir}")
    print(f"mode:      {'DRY RUN' if dry_run else 'LIVE WRITE'}")
    print()

    print("Scanning books with no series populated...")
    proposals = gather_proposals(db_path)
    print(f"Found {len(proposals)} candidate titles.\n")

    by_tier = Counter(p.tier for p in proposals)
    print("Confidence breakdown:")
    for tier in ("high", "medium"):
        if tier in by_tier:
            print(f"  {tier:<8s} {by_tier[tier]}")
    print()

    high = [p for p in proposals if p.tier == "high"]
    medium = [p for p in proposals if p.tier == "medium"]

    if high:
        print("Sample high-confidence (auto-merge with --apply):")
        for p in high[:5]:
            print(f"  [#{p.book_id}]  series={p.proposed_series!r} #{p.proposed_index}")
            print(f"     title: {p.current_title!r} → {p.proposed_title!r}")
        if len(high) > 5:
            print(f"  ... and {len(high) - 5} more")
        print()

    if medium:
        print("Sample medium-confidence (review-only; set action='accept' to merge):")
        for p in medium[:5]:
            print(f"  [#{p.book_id}]  series={p.proposed_series!r} #{p.proposed_index}")
            print(f"     title unchanged: {p.current_title!r}")
        if len(medium) > 5:
            print(f"  ... and {len(medium) - 5} more")
        print()

    write_report(proposals, report_path)
    print(f"CSV report: {report_path}\n")

    actions = load_actions(report_path) if report_path.exists() else {}
    if actions:
        rejected = sum(1 for v in actions.values() if v == "reject")
        accepted = sum(1 for v in actions.values() if v == "accept")
        print(f"Action overrides loaded: {rejected} reject, {accepted} accept.\n")

    if dry_run:
        print("Dry run. Re-run with --apply to write high-confidence rows.")
        if medium:
            print(f"Medium-confidence rows ({len(medium)}) are reported but never auto-apply;")
            print(f"set action='accept' in the CSV for any you want to commit.")
        return 0

    # Build the work set respecting action overrides.
    work: list[Proposal] = []
    for p in proposals:
        action = actions.get(p.book_id, "")
        if action == "reject":
            continue
        if p.tier == "high" or action == "accept":
            work.append(p)

    if not work:
        print("Nothing to write after applying action overrides.")
        return 0

    if args.limit:
        work = work[: args.limit]

    log = AuditLog(script="fix_series", library=library, paths=paths, args=vars(args))
    try:
        with safe_write_context(library, backup_dir=paths.backup_dir,
                                dry_run=False, skip_check=args.skip_check):
            db = CalibreDB(library, calibredb_bin)

            print(f"\nWriting series + index for {len(work)} books...")
            start = time.time()
            applied = 0
            failed: list[tuple[int, str]] = []
            for i, p in enumerate(work, 1):
                fields: dict[str, str] = {
                    "series": p.proposed_series,
                    "series_index": str(p.proposed_index),
                }
                if p.title_changes:
                    fields["title"] = p.proposed_title
                try:
                    db.set_metadata(p.book_id, fields)
                    applied += 1
                    log.record(p.book_id, "set_series",
                               tier=p.tier, old_title=p.current_title, fields=fields)
                except Exception as e:
                    msg = str(e)[:200]
                    failed.append((p.book_id, msg))
                    log.error(p.book_id, msg, tier=p.tier)
                if i % 10 == 0 or i == len(work):
                    elapsed = time.time() - start
                    rate = i / elapsed if elapsed > 0 else 0
                    eta = (len(work) - i) / rate if rate > 0 else 0
                    print(f"  [{i}/{len(work)}] applied={applied} "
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
