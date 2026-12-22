#!/usr/bin/env python3
"""
audit.py — Read-only audit of a Calibre library.

Reads `metadata.db` and produces a categorized summary plus CSV reports of
books that need attention. Categories:

  - mechanical    : deterministic field-mapping fixes (year-in-title, pipe in
                    author, ISBN buried in title or filename, etc.). No
                    external lookups needed.
  - needs_lookup  : title is mangled to the point that we need OCR /
                    external metadata sources to recover the real title.
  - stylistic     : all-caps / all-lowercase-but-otherwise-fine. Cosmetic.
  - review        : low-confidence flags worth a human eye.

Never writes to the library. Safe to run while calibre-web is up.

Usage:
    python3 audit.py
    python3 audit.py --library "/path/to/Calibre Library"
    python3 audit.py --library "..." --out custom/reports/path
"""
from __future__ import annotations

import argparse
import csv
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.paths import get_paths

DEFAULT_LIBRARY = "/path/to/Calibre Library"

# ---------------------------------------------------------------------------
# ISBN validators
# ---------------------------------------------------------------------------
def is_valid_isbn10(s: str) -> bool:
    """ISBN-10: 10 chars, last may be 'X' (=10). Sum(d_i * (10-i)) % 11 == 0."""
    s = s.upper().replace("-", "").replace(" ", "")
    if len(s) != 10 or not re.fullmatch(r"\d{9}[\dX]", s):
        return False
    total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s))
    return total % 11 == 0


def is_valid_isbn13(s: str) -> bool:
    """ISBN-13: 13 digits. Sum(d_i * (1 or 3 alternating)) % 10 == 0."""
    s = s.replace("-", "").replace(" ", "")
    if len(s) != 13 or not s.isdigit():
        return False
    total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(s))
    return total % 10 == 0


# Match candidate ISBN-10 (10 digits, last may be X) and ISBN-13 (13 digits).
# Boundary uses non-digit lookarounds to avoid catching middles of longer runs.
ISBN13_PAT = re.compile(r"(?<!\d)(97[89]\d{10})(?!\d)")
ISBN10_PAT = re.compile(r"(?<!\d)(\d{9}[\dXx])(?!\d)")


def find_valid_isbns(text: str) -> list[str]:
    """Return all valid ISBNs (10 or 13) found in the given text."""
    if not text:
        return []
    found: list[str] = []
    for m in ISBN13_PAT.finditer(text):
        if is_valid_isbn13(m.group(1)):
            found.append(m.group(1))
    for m in ISBN10_PAT.finditer(text):
        # Skip if it overlaps with an already-found ISBN-13
        if any(m.group(1) in f for f in found):
            continue
        if is_valid_isbn10(m.group(1)):
            found.append(m.group(1).upper())
    return found


# ---------------------------------------------------------------------------
# Heuristics
# ---------------------------------------------------------------------------
# Patterns that are still pure regex matches on the title.
TITLE_HEURISTICS: list[tuple[str, re.Pattern]] = [
    ("contains_underscore",     re.compile(r"_")),
    ("file_extension_in_title", re.compile(r"\.(pdf|epub|mobi|azw3?|djvu|txt|fb2|chm|lit|prc|indd|cdr|dvi)\b", re.I)),
    ("hex_uuid_run",            re.compile(r"[0-9a-f]{8,}", re.I)),
    ("scrape_site_marker",      re.compile(r"\b(z-?lib|libgen|bookfi|bookzz|annas?[-_ ]?archive|oceanofpdf|demonoid)\b", re.I)),
    ("scrape_phrase_marker",    re.compile(r"\b(torrent[-_ ]?downloaded|free[-_ ]?download|full[-_ ]?text|ebook[-_ ]?download)\b", re.I)),
]

# Year suffix: title ends with " (YYYY)" where YYYY is plausible publication year.
YEAR_SUFFIX_PAT = re.compile(r"\s*\((1[6-9]\d{2}|20\d{2})\)\s*$")

# Format suffix: title ends with " (pdf)", " (epub)", etc.
FORMAT_SUFFIX_PAT = re.compile(r"\s*\((pdf|epub|mobi|azw3?|djvu|txt|fb2|chm)\)\s*$", re.I)

# Refined bracketed clutter: only fires if brackets contain a domain, an
# ISBN-like digit run, or a known scraper marker. Real bracketed subtitles
# (e.g. "[50 Build-it-yourself Projects]") don't fire.
BRACKETED_CLUTTER_PAT = re.compile(
    r"\[[^\]]*("
    r"\b\w+\.(com|org|net|io|to|is|me)\b"
    r"|\d{10,}"
    r"|z-?lib|libgen|bookfi|bookzz|annas?[-_ ]?archive|oceanofpdf|demonoid"
    r")[^\]]*\]", re.I,
)

# Long digit runs that are NOT plausibly a year. Fires on 5+ consecutive
# digits anywhere, OR a 4-digit run that is outside 1700-2099, OR a 4-digit
# run that isn't surrounded by year-context characters.
LONG_DIGIT_PAT = re.compile(r"(?<!\d)(\d{5,})(?!\d)")
FOUR_DIGIT_PAT = re.compile(r"(?<!\d)(\d{4})(?!\d)")

PLACEHOLDER_TITLES = {"unknown", "untitled", "no title", "default", "book", "test"}
PLACEHOLDER_AUTHORS = {"unknown", "anonymous", "n/a", "test", ""}
VERY_SHORT_TITLE = 4

# Mapping of every flag to its action category.
CATEGORY = {
    # Mechanical: deterministic field-mapping fixes
    "pipe_in_author":           "mechanical",
    "year_in_title_suffix":     "mechanical",
    "format_in_title_suffix":   "mechanical",
    "isbn_as_title":            "mechanical",
    "path_has_isbn_candidate":  "mechanical",
    # Needs_lookup: title is mangled, need OCR / metadata fetch
    "contains_underscore":      "needs_lookup",
    "file_extension_in_title":  "needs_lookup",
    "hex_uuid_run":             "needs_lookup",
    "scrape_site_marker":       "needs_lookup",
    "scrape_phrase_marker":     "needs_lookup",
    "bracketed_tag_clutter":    "needs_lookup",
    "all_lowercase":            "needs_lookup",
    "placeholder_title":        "needs_lookup",
    "empty_title":              "needs_lookup",
    "compound_word_title":      "needs_lookup",
    # Stylistic / review
    "all_uppercase":            "stylistic",
    "very_short_title":         "review",
    "long_digit_run":           "review",
}


def is_plausible_year(s: str) -> bool:
    n = int(s)
    return 1700 <= n <= 2099


def classify_title(title: str | None) -> list[str]:
    """Return a list of heuristic flag names that fire on this title."""
    flags: list[str] = []
    if title is None or not title.strip():
        return ["empty_title"]
    stripped = title.strip()
    low = stripped.lower()

    if low in PLACEHOLDER_TITLES:
        flags.append("placeholder_title")
    if len(stripped) < VERY_SHORT_TITLE:
        flags.append("very_short_title")

    # Year / format suffix as separate, more-specific signals
    if YEAR_SUFFIX_PAT.search(stripped):
        flags.append("year_in_title_suffix")
    if FORMAT_SUFFIX_PAT.search(stripped):
        flags.append("format_in_title_suffix")
    if BRACKETED_CLUTTER_PAT.search(stripped):
        flags.append("bracketed_tag_clutter")

    # Title that IS an ISBN (10 or 13 digits, possibly with hyphens)
    stripped_no_dash = stripped.replace("-", "").replace(" ", "")
    if is_valid_isbn10(stripped_no_dash) or is_valid_isbn13(stripped_no_dash):
        flags.append("isbn_as_title")

    # Refined long_digit_run: 5+ consecutive digits anywhere, OR
    # a 4-digit run that isn't a plausible year (1700-2099).
    if LONG_DIGIT_PAT.search(stripped):
        flags.append("long_digit_run")
    else:
        for m in FOUR_DIGIT_PAT.finditer(stripped):
            if not is_plausible_year(m.group(1)):
                flags.append("long_digit_run")
                break

    # Single-token compound (no spaces, 20+ chars). Catches
    # "fpgaprogramminghandbook" etc. explicitly.
    if " " not in stripped and len(stripped) >= 20 and stripped.isalpha():
        flags.append("compound_word_title")

    # Case heuristics — only meaningful with enough letters
    letters = re.findall(r"[A-Za-z]", stripped)
    if len(letters) >= 6:
        if stripped == stripped.lower():
            flags.append("all_lowercase")
        elif stripped == stripped.upper():
            flags.append("all_uppercase")

    # Pattern-based regex flags
    for name, pat in TITLE_HEURISTICS:
        if pat.search(stripped):
            flags.append(name)

    return flags


def main() -> int:
    parser = argparse.ArgumentParser(description="Calibre library audit (read-only)")
    parser.add_argument("--library", default=DEFAULT_LIBRARY,
                        help=f"Path to Calibre library (default: {DEFAULT_LIBRARY!r})")
    parser.add_argument("--out", default=None,
                        help="Output directory (default: cleanup/reports/<library-slug>/)")
    args = parser.parse_args()

    library = Path(args.library)
    db_path = library / "metadata.db"
    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1

    paths = get_paths(library)
    out_dir = Path(args.out) if args.out else paths.reports_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"library: {library}  (slug: {paths.slug})")
    print(f"reports: {out_dir}\n")

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # Schema check
    book_cols = {row[1] for row in conn.execute("PRAGMA table_info(books)")}
    has_legacy_isbn_col = "isbn" in book_cols

    isbn_select = "b.isbn," if has_legacy_isbn_col else "NULL AS isbn,"
    rows = conn.execute(f"""
        SELECT
            b.id, b.title, b.has_cover, b.path,
            {isbn_select}
            (SELECT GROUP_CONCAT(a.name, ', ')
             FROM books_authors_link bal
             JOIN authors a ON a.id = bal.author
             WHERE bal.book = b.id) AS authors
        FROM books b
    """).fetchall()
    total = len(rows)

    # Format mix and per-book file names (data.name has the actual filename
    # without extension — important for ISBN-from-filename mining).
    format_counts: Counter[str] = Counter()
    formats_per_book: dict[int, list[str]] = defaultdict(list)
    names_per_book: dict[int, list[str]] = defaultdict(list)
    for r in conn.execute("SELECT book, format, name FROM data"):
        format_counts[r["format"]] += 1
        formats_per_book[r["book"]].append(r["format"])
        if r["name"]:
            names_per_book[r["book"]].append(r["name"])

    isbns_via_identifiers: set[int] = {
        r["book"] for r in conn.execute("SELECT book FROM identifiers WHERE type='isbn'")
    }

    # ------------------------------------------------------------------
    # Classify every book
    # ------------------------------------------------------------------
    flagged_rows: list[dict] = []
    missing_cover_rows: list[dict] = []
    flag_counter: Counter[str] = Counter()
    category_counter: Counter[str] = Counter()
    placeholder_author_count = 0
    no_isbn_count = 0
    no_formats_count = 0
    pipe_in_author_count = 0

    for b in rows:
        title = b["title"] or ""
        authors = (b["authors"] or "").strip()
        bid = b["id"]
        path = b["path"] or ""
        fmts = formats_per_book.get(bid, [])
        names = names_per_book.get(bid, [])

        flags = classify_title(title)

        # Author-level flags
        if "|" in authors:
            flags.append("pipe_in_author")
            pipe_in_author_count += 1

        author_norm = authors.lower()
        if author_norm in PLACEHOLDER_AUTHORS:
            placeholder_author_count += 1

        # ISBN mining from path + filename + title (free, no OCR)
        has_isbn = bool(b["isbn"]) or bid in isbns_via_identifiers
        if not has_isbn:
            no_isbn_count += 1
            # Try to find a valid ISBN in path / filenames / title
            search_blob = " ".join([path, title, " ".join(names)])
            candidates = find_valid_isbns(search_blob)
            if candidates:
                flags.append("path_has_isbn_candidate")

        if not fmts:
            no_formats_count += 1

        if flags:
            categories = sorted({CATEGORY.get(f, "review") for f in flags})
            for f in flags:
                flag_counter[f] += 1
            for c in categories:
                category_counter[c] += 1
            flagged_rows.append({
                "id": bid,
                "title": title,
                "authors": authors,
                "has_cover": b["has_cover"],
                "formats": ",".join(sorted(set(fmts))),
                "category": ";".join(categories),
                "flags": ";".join(flags),
                "path": path,
            })

        if not b["has_cover"]:
            missing_cover_rows.append({
                "id": bid,
                "title": title,
                "authors": authors,
                "formats": ",".join(sorted(set(fmts))),
                "path": path,
            })

    # Bucket flagged rows by primary category (mechanical > needs_lookup >
    # stylistic > review — pick the most actionable category each book has).
    PRIORITY = ["mechanical", "needs_lookup", "stylistic", "review"]
    def primary_category(cats: str) -> str:
        cat_set = set(cats.split(";"))
        for p in PRIORITY:
            if p in cat_set:
                return p
        return "review"

    by_category: dict[str, list[dict]] = defaultdict(list)
    for r in flagged_rows:
        by_category[primary_category(r["category"])].append(r)

    # ------------------------------------------------------------------
    # Write CSV reports — one per category, plus the missing-covers list
    # ------------------------------------------------------------------
    def write_csv(path: Path, rows_: list[dict]) -> None:
        if not rows_:
            path.write_text("")
            return
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows_[0].keys()))
            w.writeheader()
            w.writerows(rows_)

    csv_paths = {
        "mechanical":   out_dir / "flagged_mechanical.csv",
        "needs_lookup": out_dir / "flagged_needs_lookup.csv",
        "stylistic":    out_dir / "flagged_stylistic.csv",
        "review":       out_dir / "flagged_review.csv",
    }
    for cat, p in csv_paths.items():
        write_csv(p, by_category.get(cat, []))
    write_csv(out_dir / "missing_covers.csv", missing_cover_rows)

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------
    def pct(n: int) -> str:
        return f"{n} ({100 * n / total:.1f}%)" if total else "0"

    lines: list[str] = [
        f"Calibre library audit — {datetime.now().isoformat(timespec='seconds')}",
        f"Library:      {library}",
        f"Reports dir:  {out_dir.resolve()}",
        "",
        f"Total books:                              {total}",
        f"Books flagged (any heuristic):            {pct(len(flagged_rows))}",
        f"  by primary category:",
        f"    mechanical (deterministic fix):       {pct(len(by_category.get('mechanical', [])))}",
        f"    needs_lookup (OCR/metadata fetch):    {pct(len(by_category.get('needs_lookup', [])))}",
        f"    stylistic (cosmetic):                 {pct(len(by_category.get('stylistic', [])))}",
        f"    review (low-confidence flag):         {pct(len(by_category.get('review', [])))}",
        "",
        f"Missing covers (has_cover = 0):           {pct(len(missing_cover_rows))}",
        f"Placeholder / unknown author:             {pct(placeholder_author_count)}",
        f"Pipe (|) in author field:                 {pct(pipe_in_author_count)}",
        f"No ISBN (legacy col + identifiers):       {pct(no_isbn_count)}",
        f"No format files attached:                 {pct(no_formats_count)}",
        "",
        "Flag breakdown (a book can match multiple flags):",
    ]
    if flag_counter:
        max_name = max(len(n) for n in flag_counter)
        for flag, count in flag_counter.most_common():
            cat = CATEGORY.get(flag, "review")
            lines.append(f"  [{cat:12s}] {flag:<{max_name}}  {pct(count)}")
    else:
        lines.append("  (no titles flagged)")

    lines += ["", "Format mix (book-format pairs):"]
    total_fmt_pairs = sum(format_counts.values())
    for fmt, count in format_counts.most_common():
        share = f"{100 * count / total_fmt_pairs:.1f}%" if total_fmt_pairs else "0"
        lines.append(f"  {fmt:<10s}  {count:>6d}  ({share})")

    # Sample rows per category for sanity-checking
    for cat in ["mechanical", "needs_lookup", "stylistic", "review"]:
        bucket = by_category.get(cat, [])
        if bucket:
            lines += ["", f"First 10 in '{cat}' category:"]
            for r in bucket[:10]:
                t = r["title"] or "(empty)"
                short = (t[:65] + "…") if len(t) > 65 else t
                lines.append(f"  [{r['flags']}]  {short}")

    lines += [
        "",
        "Reports written:",
        f"  - flagged_mechanical.csv     ({len(by_category.get('mechanical', []))} rows)",
        f"  - flagged_needs_lookup.csv   ({len(by_category.get('needs_lookup', []))} rows)",
        f"  - flagged_stylistic.csv      ({len(by_category.get('stylistic', []))} rows)",
        f"  - flagged_review.csv         ({len(by_category.get('review', []))} rows)",
        f"  - missing_covers.csv         ({len(missing_cover_rows)} rows)",
    ]

    summary = "\n".join(lines)
    print(summary)
    (out_dir / "audit_summary.txt").write_text(summary + "\n", encoding="utf-8")

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
