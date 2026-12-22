#!/usr/bin/env python3
"""
fix_isbns.py — Backfill ISBNs into the `identifiers` table.

Some books in the library have a valid ISBN sitting in their filename, path,
or title — but it never got written into Calibre's `identifiers` table. This
script mines those, validates with proper ISBN-10/ISBN-13 checksums, and
writes them.

Sources (in priority order):
  1. title       — title is literally an ISBN (e.g. "0071549609.pdf")
  2. path        — book.path string contains a valid ISBN
  3. filename    — any of the file names in `data.name` contains a valid ISBN

Existing identifiers on a book are preserved (merged with the new ISBN,
never replaced). Books that already have an ISBN are skipped.

Does NOT modify title or author. The next step (verify_authors.py) is what
cross-checks current title/author against canonical metadata once we have
ISBN coverage.

Default mode is DRY-RUN. Pass --apply to write.

Usage:
    python3 cleanup/fix_isbns.py
    python3 cleanup/fix_isbns.py --apply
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


# ---------------------------------------------------------------------------
# ISBN validators and extractors
# ---------------------------------------------------------------------------
def is_valid_isbn10(s: str) -> bool:
    s = s.upper().replace("-", "").replace(" ", "")
    if len(s) != 10 or not re.fullmatch(r"\d{9}[\dX]", s):
        return False
    total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s))
    return total % 11 == 0


def is_valid_isbn13(s: str) -> bool:
    s = s.replace("-", "").replace(" ", "")
    if len(s) != 13 or not s.isdigit():
        return False
    total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(s))
    return total % 10 == 0


ISBN13_PAT = re.compile(r"(?<!\d)(97[89]\d{10})(?!\d)")
ISBN10_PAT = re.compile(r"(?<!\d)(\d{9}[\dXx])(?!\d)")


def find_valid_isbns(text: str) -> list[tuple[str, str]]:
    """Return [(isbn_normalized, isbn_type)] for all valid ISBNs in text."""
    if not text:
        return []
    found: list[tuple[str, str]] = []
    isbn13_spans: list[tuple[int, int]] = []
    for m in ISBN13_PAT.finditer(text):
        if is_valid_isbn13(m.group(1)):
            found.append((m.group(1), "isbn13"))
            isbn13_spans.append((m.start(), m.end()))
    for m in ISBN10_PAT.finditer(text):
        # Skip overlap with an ISBN-13 we already found
        if any(s <= m.start() < e for s, e in isbn13_spans):
            continue
        if is_valid_isbn10(m.group(1)):
            found.append((m.group(1).upper(), "isbn10"))
    return found


def is_title_an_isbn(title: str) -> tuple[bool, str | None, str | None]:
    """Returns (matches, normalized_isbn, isbn_type) for title-is-ISBN cases.

    Strips trailing file extensions before checking, so "0071549609.pdf"
    counts as an ISBN-as-title.
    """
    if not title:
        return False, None, None
    clean = re.sub(
        r"\.(pdf|epub|mobi|azw3?|djvu|txt|fb2|chm|lit|prc)$",
        "",
        title.strip(),
        flags=re.I,
    )
    clean = clean.replace("-", "").replace(" ", "").upper()
    if is_valid_isbn13(clean):
        return True, clean, "isbn13"
    if is_valid_isbn10(clean):
        return True, clean, "isbn10"
    return False, None, None


@dataclass
class IsbnFix:
    book_id: int
    title: str
    authors: str
    isbn: str
    isbn_type: str
    source: str  # "title" | "path" | "filename"
    existing_identifiers: dict[str, str]
    title_is_isbn: bool

    def proposed_identifiers(self) -> dict[str, str]:
        merged = dict(self.existing_identifiers)
        merged["isbn"] = self.isbn
        return merged

    def identifiers_field_value(self) -> str:
        """Format for calibredb -f identifiers:type1:val1,type2:val2"""
        ids = self.proposed_identifiers()
        return ",".join(f"{k}:{v}" for k, v in ids.items())


def gather_fixes(db_path: Path) -> list[IsbnFix]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    books_with_isbn = {
        r["book"] for r in conn.execute(
            "SELECT book FROM identifiers WHERE type='isbn'"
        )
    }
    book_cols = {row[1] for row in conn.execute("PRAGMA table_info(books)")}
    has_legacy_isbn = "isbn" in book_cols

    isbn_select = "b.isbn AS legacy_isbn," if has_legacy_isbn else "NULL AS legacy_isbn,"
    rows = conn.execute(f"""
        SELECT
            b.id, b.title, b.path,
            {isbn_select}
            (SELECT GROUP_CONCAT(a.name, ', ')
             FROM books_authors_link bal JOIN authors a ON a.id = bal.author
             WHERE bal.book = b.id) AS authors
        FROM books b
    """).fetchall()

    names_per_book: dict[int, list[str]] = {}
    for r in conn.execute("SELECT book, name FROM data"):
        names_per_book.setdefault(r["book"], []).append(r["name"] or "")

    fixes: list[IsbnFix] = []
    for row in rows:
        bid = row["id"]
        if bid in books_with_isbn:
            continue
        if has_legacy_isbn and row["legacy_isbn"]:
            continue

        title = row["title"] or ""
        path = row["path"] or ""
        names = names_per_book.get(bid, [])

        # Priority 1: title is itself an ISBN (strip extension first)
        chosen: tuple[str, str, str] | None = None  # (isbn, type, source)
        is_title_isbn, title_isbn, title_isbn_type = is_title_an_isbn(title)
        if is_title_isbn and title_isbn and title_isbn_type:
            chosen = (title_isbn, title_isbn_type, "title")

        # Priority 2: path. Strip trailing "(<id>)" so the Calibre book id
        # doesn't get mistaken for an ISBN.
        if not chosen:
            path_clean = re.sub(r"\s*\(\d+\)\s*$", "", path)
            cands = find_valid_isbns(path_clean)
            if cands:
                # Prefer ISBN-13 over ISBN-10
                isbn13 = next((c for c in cands if c[1] == "isbn13"), None)
                isbn10 = next((c for c in cands if c[1] == "isbn10"), None)
                best = isbn13 or isbn10
                if best:
                    chosen = (best[0], best[1], "path")

        # Priority 3: filenames
        if not chosen:
            for name in names:
                cands = find_valid_isbns(name)
                if cands:
                    isbn13 = next((c for c in cands if c[1] == "isbn13"), None)
                    isbn10 = next((c for c in cands if c[1] == "isbn10"), None)
                    best = isbn13 or isbn10
                    if best:
                        chosen = (best[0], best[1], "filename")
                        break

        if not chosen:
            continue

        existing = {
            r["type"]: r["val"]
            for r in conn.execute(
                "SELECT type, val FROM identifiers WHERE book = ?", (bid,)
            ).fetchall()
        }

        fixes.append(IsbnFix(
            book_id=bid,
            title=title,
            authors=row["authors"] or "",
            isbn=chosen[0],
            isbn_type=chosen[1],
            source=chosen[2],
            existing_identifiers=existing,
            title_is_isbn=(chosen[2] == "title"),
        ))

    conn.close()
    return fixes


def write_report(fixes: list[IsbnFix], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "book_id", "title", "authors", "isbn", "isbn_type", "source",
            "title_is_isbn", "existing_identifiers", "proposed_identifiers",
        ])
        for fx in fixes:
            w.writerow([
                fx.book_id, fx.title, fx.authors, fx.isbn, fx.isbn_type, fx.source,
                "yes" if fx.title_is_isbn else "no",
                "; ".join(f"{k}:{v}" for k, v in fx.existing_identifiers.items()),
                fx.identifiers_field_value(),
            ])


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Backfill ISBNs into the identifiers table."
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--apply", action="store_true",
                        help="Actually write changes. Default is dry-run.")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--skip-check", action="store_true")
    parser.add_argument("--report", default=None,
                        help="Report CSV path (default: cleanup/reports/<library-slug>/fix_isbns_report.csv)")
    args = parser.parse_args()

    library = Path(args.library)
    db_path = library / "metadata.db"
    dry_run = not args.apply

    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1

    paths = get_paths(library)
    report_path = Path(args.report) if args.report else paths.report("fix_isbns_report.csv")

    try:
        calibredb_bin = find_calibredb()
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    print(f"calibredb: {calibredb_bin}")
    print(f"library:   {library}  (slug: {paths.slug})")
    print(f"report:    {report_path}")
    print(f"backups:   {paths.backup_dir}")
    print(f"mode:      {'DRY RUN' if dry_run else 'LIVE WRITE'}")
    print()

    print("Mining ISBN candidates from title, path, and filenames...")
    fixes = gather_fixes(db_path)
    if args.limit:
        fixes = fixes[: args.limit]

    print(f"Found {len(fixes)} books with a recoverable ISBN.\n")

    by_source = Counter(f.source for f in fixes)
    by_type = Counter(f.isbn_type for f in fixes)
    print("Source breakdown:")
    for s, c in by_source.most_common():
        print(f"  {s:<10s} {c}")
    print()
    print("ISBN type:")
    for t, c in by_type.most_common():
        print(f"  {t:<10s} {c}")
    print()

    title_is_isbn_count = sum(1 for f in fixes if f.title_is_isbn)
    if title_is_isbn_count:
        print(f"NOTE: {title_is_isbn_count} books have ISBN-as-title (the title field IS")
        print(f"      the ISBN string). This script writes the ISBN identifier; the")
        print(f"      garbage title remains. verify_authors.py will fix titles later.")
        print()

    print("Sample (first 10):")
    for fx in fixes[:10]:
        print(f"  [#{fx.book_id}]  ISBN {fx.isbn} ({fx.isbn_type}, source={fx.source})")
        print(f"     title  : {fx.title[:80]}")
        print(f"     authors: {fx.authors[:80]}")
        if fx.existing_identifiers:
            print(f"     existing identifiers preserved: {fx.existing_identifiers}")
    print()

    write_report(fixes, report_path)
    print(f"Full report: {report_path}\n")

    if dry_run:
        print("Dry run. Re-run with --apply to write.")
        return 0

    # ---- LIVE WRITE ----
    log = AuditLog(script="fix_isbns", library=library, paths=paths, args=vars(args))
    try:
        with safe_write_context(library, backup_dir=paths.backup_dir,
                                dry_run=False, skip_check=args.skip_check):
            db = CalibreDB(library, calibredb_bin)

            print(f"Writing ISBNs for {len(fixes)} books...")
            start = time.time()
            applied = 0
            failed: list[tuple[int, str]] = []
            for i, fx in enumerate(fixes, 1):
                try:
                    db.set_metadata(fx.book_id, {"identifiers": fx.identifiers_field_value()})
                    applied += 1
                    log.record(fx.book_id, "set_isbn",
                               isbn=fx.isbn, source=fx.source,
                               existing_identifiers=fx.existing_identifiers)
                except Exception as e:
                    msg = str(e)[:200]
                    failed.append((fx.book_id, msg))
                    log.error(fx.book_id, msg, isbn=fx.isbn, source=fx.source)
                if i % 5 == 0 or i == len(fixes):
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
