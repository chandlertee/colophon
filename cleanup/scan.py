"""Fast, read-only triage scan of a Calibre library.

Ranks every book by how badly its metadata looks, using pure heuristics —
no AI, no network, no Docker. Reads `metadata.db` in read-only mode, so it
is safe to run while calibre-web (or anything else) is using the library.

This is the cheap front door to the cleanup workflow: run it to find the
worst offenders, hand the top-N to `make_subset` to build a practice
library, then bring up the full AI worker on that subset.

If a `scoreboard.db` sits beside `metadata.db` and books have been marked
reviewed (see the `#fix_reviewed` column / `reviewed_at` field), those books
are skipped by default — the worst list only shows what still needs eyes.

Usage:
    python -m cleanup.scan --library "/path/to/Calibre Library"
    python -m cleanup.scan --library "..." --top 100 --csv worst100.csv
    python -m cleanup.scan --library "..." --top 100 --json worst100.json --ids
    python -m cleanup.scan --library "..." --include-reviewed   # don't skip verified
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# ISBN validators (a title that IS an ISBN, or a missing-but-recoverable ISBN)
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


def has_recoverable_isbn(text: str) -> bool:
    """True if a valid ISBN is sitting in the path / filename / title."""
    if not text:
        return False
    for m in ISBN13_PAT.finditer(text):
        if is_valid_isbn13(m.group(1)):
            return True
    for m in ISBN10_PAT.finditer(text):
        if is_valid_isbn10(m.group(1)):
            return True
    return False


# ---------------------------------------------------------------------------
# Title / author heuristics — each flag carries a severity weight. The book's
# offense score is the sum of its flags' weights; we rank worst-first.
# ---------------------------------------------------------------------------
TITLE_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("contains_underscore",     re.compile(r"_")),
    ("file_extension_in_title", re.compile(r"\.(pdf|epub|mobi|azw3?|djvu|txt|fb2|chm|lit|prc|doc|docx|indd|cdr|dvi)\b", re.I)),
    ("path_in_title",           re.compile(r"(^[a-z]:\\|/|\\\\)", re.I)),
    ("msword_export",           re.compile(r"^microsoft word\s*-", re.I)),
    ("hex_uuid_run",            re.compile(r"[0-9a-f]{8,}", re.I)),
    ("scrape_site_marker",      re.compile(r"\b(z-?lib|libgen|bookfi|bookzz|annas?[-_ ]?archive|oceanofpdf|demonoid)\b", re.I)),
    ("scrape_phrase_marker",    re.compile(r"\b(reupload|torrent[-_ ]?downloaded|free[-_ ]?download|full[-_ ]?text|ebook[-_ ]?download)\b", re.I)),
]

YEAR_SUFFIX_PAT = re.compile(r"\s*\((1[6-9]\d{2}|20\d{2})\)\s*$")
FORMAT_SUFFIX_PAT = re.compile(r"\s*\((pdf|epub|mobi|azw3?|djvu|txt|fb2|chm)\)\s*$", re.I)
BRACKETED_CLUTTER_PAT = re.compile(
    r"\[[^\]]*("
    r"\b\w+\.(com|org|net|io|to|is|me)\b"
    r"|\d{10,}"
    r"|z-?lib|libgen|bookfi|bookzz|annas?[-_ ]?archive|oceanofpdf|demonoid"
    r")[^\]]*\]", re.I,
)
LONG_DIGIT_PAT = re.compile(r"(?<!\d)(\d{5,})(?!\d)")
FOUR_DIGIT_PAT = re.compile(r"(?<!\d)(\d{4})(?!\d)")

PLACEHOLDER_TITLES = {"unknown", "untitled", "no title", "default", "book", "test", "document1"}
PLACEHOLDER_AUTHORS = {"unknown", "anonymous", "n/a", "na", "test", "", "administrator",
                       "customer", "owner", "user", "me", "www", "floppy", "compaq"}
VERY_SHORT_TITLE = 4

# Higher weight = worse. Tuned so structural garbage (file paths, msword
# exports, empty titles) floats above merely-cosmetic issues.
WEIGHTS: dict[str, float] = {
    "empty_title":              10.0,
    "path_in_title":             9.0,
    "msword_export":             8.0,
    "placeholder_title":         8.0,
    "file_extension_in_title":   7.0,
    "scrape_site_marker":        7.0,
    "scrape_phrase_marker":      7.0,
    "no_formats":                7.0,
    "hex_uuid_run":              6.0,
    "isbn_as_title":             5.0,
    "bracketed_tag_clutter":     5.0,
    "long_digit_run":            4.0,
    "compound_word_title":       4.0,
    "placeholder_author":        4.0,
    "very_short_title":          3.5,
    "contains_underscore":       3.0,
    "pipe_in_author":            3.0,
    "year_in_title_suffix":      3.0,
    "format_in_title_suffix":    3.0,
    "all_lowercase":             2.0,
    "all_uppercase":             2.0,
    "missing_cover":             1.0,
    "no_isbn":                   0.5,
}


def is_plausible_year(s: str) -> bool:
    return 1700 <= int(s) <= 2099


def classify_title(title: str | None) -> list[str]:
    """Heuristic flags that fire on a title."""
    if title is None or not title.strip():
        return ["empty_title"]
    stripped = title.strip()
    low = stripped.lower()
    flags: list[str] = []

    if low in PLACEHOLDER_TITLES:
        flags.append("placeholder_title")
    if len(stripped) < VERY_SHORT_TITLE:
        flags.append("very_short_title")
    if YEAR_SUFFIX_PAT.search(stripped):
        flags.append("year_in_title_suffix")
    if FORMAT_SUFFIX_PAT.search(stripped):
        flags.append("format_in_title_suffix")
    if BRACKETED_CLUTTER_PAT.search(stripped):
        flags.append("bracketed_tag_clutter")

    no_sep = stripped.replace("-", "").replace(" ", "")
    if is_valid_isbn10(no_sep) or is_valid_isbn13(no_sep):
        flags.append("isbn_as_title")

    if LONG_DIGIT_PAT.search(stripped):
        flags.append("long_digit_run")
    else:
        for m in FOUR_DIGIT_PAT.finditer(stripped):
            if not is_plausible_year(m.group(1)):
                flags.append("long_digit_run")
                break

    if " " not in stripped and len(stripped) >= 20 and stripped.isalpha():
        flags.append("compound_word_title")

    letters = re.findall(r"[A-Za-z]", stripped)
    if len(letters) >= 6:
        if stripped == stripped.lower():
            flags.append("all_lowercase")
        elif stripped == stripped.upper():
            flags.append("all_uppercase")

    for name, pat in TITLE_PATTERNS:
        if pat.search(stripped):
            flags.append(name)

    return flags


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------
def reviewed_book_ids(library: Path) -> set[int]:
    """Book ids a human has marked verified-clean, read from scoreboard.db.

    Returns an empty set if the scoreboard or the column doesn't exist yet
    (i.e. the library hasn't been bootstrapped for review tracking).
    """
    sb = library / "scoreboard.db"
    if not sb.exists():
        return set()
    conn = sqlite3.connect(f"file:{sb}?mode=ro", uri=True)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(book)")}
        if "reviewed_at" not in cols:
            return set()
        rows = conn.execute(
            "SELECT book_id FROM book WHERE reviewed_at IS NOT NULL AND reviewed_at != ''"
        ).fetchall()
        return {int(r[0]) for r in rows}
    except sqlite3.Error:
        return set()
    finally:
        conn.close()


def scan_library(library: Path, skip_reviewed: bool = True) -> tuple[list[dict[str, Any]], int]:
    """Scan the library.

    Returns `(flagged, considered)` where `flagged` is every flagged book
    (each with its flags and offense score, sorted worst-first) and
    `considered` is the number of books actually examined (total minus any
    skipped because already-reviewed)."""
    db_path = library / "metadata.db"
    if not db_path.exists():
        raise FileNotFoundError(f"metadata.db not found at {db_path}")

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        book_cols = {r[1] for r in conn.execute("PRAGMA table_info(books)")}
        isbn_select = "b.isbn," if "isbn" in book_cols else "NULL AS isbn,"
        rows = conn.execute(f"""
            SELECT b.id, b.title, b.has_cover, b.path,
                   {isbn_select}
                   (SELECT GROUP_CONCAT(a.name, ', ')
                      FROM books_authors_link bal
                      JOIN authors a ON a.id = bal.author
                     WHERE bal.book = b.id) AS authors
              FROM books b
        """).fetchall()

        formats_per_book: dict[int, list[str]] = {}
        names_per_book: dict[int, list[str]] = {}
        for r in conn.execute("SELECT book, format, name FROM data"):
            formats_per_book.setdefault(r["book"], []).append(r["format"])
            if r["name"]:
                names_per_book.setdefault(r["book"], []).append(r["name"])

        isbn_books = {
            r["book"] for r in conn.execute("SELECT book FROM identifiers WHERE type='isbn'")
        }
    finally:
        conn.close()

    skip = reviewed_book_ids(library) if skip_reviewed else set()

    results: list[dict[str, Any]] = []
    for b in rows:
        bid = int(b["id"])
        if bid in skip:
            continue
        title = b["title"] or ""
        authors = (b["authors"] or "").strip()
        path = b["path"] or ""
        fmts = formats_per_book.get(bid, [])
        names = names_per_book.get(bid, [])

        flags = classify_title(title)

        if "|" in authors:
            flags.append("pipe_in_author")
        if authors.lower() in PLACEHOLDER_AUTHORS:
            flags.append("placeholder_author")

        has_isbn = bool(b["isbn"]) or bid in isbn_books
        if not has_isbn:
            # Only flag missing ISBN as a real problem when we can't trivially
            # recover one from the path/filename/title.
            blob = " ".join([path, title, " ".join(names)])
            if not has_recoverable_isbn(blob):
                flags.append("no_isbn")

        if not fmts:
            flags.append("no_formats")
        if not b["has_cover"]:
            flags.append("missing_cover")

        if not flags:
            continue

        score = round(sum(WEIGHTS.get(f, 1.0) for f in flags), 2)
        results.append({
            "id": bid,
            "score": score,
            "title": title,
            "authors": authors,
            "formats": ",".join(sorted(set(fmts))),
            "has_cover": bool(b["has_cover"]),
            "flags": flags,
            "path": path,
        })

    results.sort(key=lambda r: (-r["score"], r["id"]))
    considered = len(rows) - len(skip)
    return results, considered


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def print_summary(all_flagged: list[dict[str, Any]], total_considered: int) -> None:
    flag_counter: Counter[str] = Counter()
    for r in all_flagged:
        for f in r["flags"]:
            flag_counter[f] += 1

    print(f"Flagged {len(all_flagged)} of {total_considered} considered books.\n")
    print("Flag breakdown (a book can match several):")
    width = max((len(f) for f in flag_counter), default=0)
    for flag, count in flag_counter.most_common():
        print(f"  {flag:<{width}}  {count:>5}   (weight {WEIGHTS.get(flag, 1.0)})")
    print()


def print_table(rows: list[dict[str, Any]]) -> None:
    if not rows:
        print("Nothing flagged. 🎉")
        return
    print(f"{'#':>3}  {'id':>5}  {'score':>5}  title / author / flags")
    print("-" * 80)
    for i, r in enumerate(rows, 1):
        title = (r["title"] or "(empty)")[:60]
        print(f"{i:>3}  {r['id']:>5}  {r['score']:>5.1f}  {title}")
        meta = f"        by {r['authors'] or '(no author)'}  ·  {r['formats'] or 'NO FORMATS'}"
        print(meta[:100])
        print(f"        flags: {', '.join(r['flags'])}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--library", required=True, type=Path, help="Path to the Calibre library")
    p.add_argument("--top", type=int, default=50, help="How many worst offenders to print (default 50)")
    p.add_argument("--csv", type=Path, default=None, help="Write the worst --top rows to this CSV")
    p.add_argument("--json", type=Path, default=None, help="Write the worst --top rows to this JSON")
    p.add_argument("--ids", action="store_true", help="Also print a bare comma-separated id list (feed to make_subset)")
    p.add_argument("--include-reviewed", action="store_true",
                   help="Don't skip books already marked verified-clean")
    args = p.parse_args(argv)

    library: Path = args.library.expanduser()
    try:
        flagged, considered = scan_library(library, skip_reviewed=not args.include_reviewed)
    except FileNotFoundError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1

    print_summary(flagged, total_considered=considered)
    worst = flagged[: args.top]
    print(f"Worst {len(worst)} offenders:\n")
    print_table(worst)

    if args.csv:
        with args.csv.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["id", "score", "title", "authors", "formats", "has_cover", "flags", "path"])
            for r in worst:
                w.writerow([r["id"], r["score"], r["title"], r["authors"],
                            r["formats"], r["has_cover"], ";".join(r["flags"]), r["path"]])
        print(f"\n✓ wrote {len(worst)} rows to {args.csv}")

    if args.json:
        args.json.write_text(json.dumps(worst, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"✓ wrote {len(worst)} rows to {args.json}")

    if args.ids:
        print("\nids: " + ",".join(str(r["id"]) for r in worst))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
