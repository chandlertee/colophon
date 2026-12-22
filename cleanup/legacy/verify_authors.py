#!/usr/bin/env python3
"""
verify_authors.py — Cross-check current title/authors against canonical
metadata fetched via ISBN.

For each book with an ISBN, fetches the canonical record via Calibre's
`fetch-ebook-metadata` (which queries Google Books, Amazon, Open Library,
etc.), then classifies the discrepancy:

  match           — title and authors agree (within fuzzy tolerance)
  title_changed   — authors agree, title differs
  authors_changed — title agrees, authors differ
  both_changed    — both differ
  unresolved      — fetch returned no results or errored

NEVER writes to the library. Produces a CSV review queue. A separate
`apply_decisions.py --section verify_authors --apply` consumes the
user's accept/reject decisions.

Results are cached to disk by ISBN — stop/resume the script freely; only
new books get fetched. Use --refresh to force re-fetch.

Expect ~5-15s per book on first run (network-bound through fetch-ebook-
metadata's multi-source query). For a library with ~700 books with ISBNs,
that's roughly 1-3 hours wall-clock for the initial pass.

Usage:
    python3 cleanup/verify_authors.py                  # full pass
    python3 cleanup/verify_authors.py --limit 10       # first 10, for testing
    python3 cleanup/verify_authors.py --refresh        # re-fetch cached
    python3 cleanup/verify_authors.py --isbn 9780...   # one book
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
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.fetcher import (
    find_fetcher, load_cache, save_cache, get_or_fetch, DEFAULT_CACHE,
)


DEFAULT_LIBRARY = "/path/to/Calibre Library"

# ---------------------------------------------------------------------------
# Normalization + similarity
# ---------------------------------------------------------------------------
CREDENTIAL_RE = re.compile(
    r"\b(?:dr|mr|mrs|ms|prof|sir|dame|lord|"
    r"ph\.?d|m\.?d|psy\.?d|ed\.?d|d\.?v\.?m|d\.?d\.?s|do|"
    r"esq|jr|sr|ii|iii|iv|mba|bsc|msc|m\.?a|b\.?a|b\.?s|"
    r"cpa|rn|lpn|lcsw|lpc"
    r")\.?\b",
    re.IGNORECASE,
)
ARTICLE_RE = re.compile(r"^(the|a|an)\s+", re.IGNORECASE)


def normalize_author_tokens(name: str) -> set[str]:
    """Lowercase, strip credentials/punctuation, return set of word tokens."""
    if not name:
        return set()
    s = name.lower()
    s = CREDENTIAL_RE.sub(" ", s)
    s = re.sub(r"[^a-z\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return set(t for t in s.split() if len(t) >= 2)


def author_match(a: str, b: str) -> bool:
    """Heuristic: do these two author strings refer to the same person?"""
    a_t = normalize_author_tokens(a)
    b_t = normalize_author_tokens(b)
    if not a_t or not b_t:
        return False
    common = a_t & b_t
    min_size = min(len(a_t), len(b_t))
    # If one side has only a single token (just a surname, say), require 1 match
    if min_size == 1:
        return len(common) >= 1
    return len(common) >= 2


def author_set_overlap(
    current: list[str], returned: list[str]
) -> tuple[float, list[str], list[str]]:
    """Greedy match. Returns (overlap_ratio, unmatched_current, unmatched_returned)."""
    if not current or not returned:
        return 0.0, current[:], returned[:]
    matched_current: set[int] = set()
    matched_returned: set[int] = set()
    for i, a in enumerate(current):
        for j, b in enumerate(returned):
            if j in matched_returned:
                continue
            if author_match(a, b):
                matched_current.add(i)
                matched_returned.add(j)
                break
    overlap = len(matched_current) / max(len(current), len(returned))
    unmatched_current = [a for i, a in enumerate(current) if i not in matched_current]
    unmatched_returned = [b for j, b in enumerate(returned) if j not in matched_returned]
    return overlap, unmatched_current, unmatched_returned


def normalize_title(t: str) -> str:
    """Lowercase, drop leading article, strip subtitle, strip punctuation."""
    if not t:
        return ""
    s = t.lower().strip()
    s = ARTICLE_RE.sub("", s)
    for sep in [": ", " — ", " - ", " – "]:
        if sep in s:
            s = s.split(sep, 1)[0]
            break
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def title_similarity(a: str, b: str) -> float:
    na = normalize_title(a)
    nb = normalize_title(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


# ---------------------------------------------------------------------------
# Verification + classification
# ---------------------------------------------------------------------------
@dataclass
class VerifyResult:
    book_id: int
    isbn: str
    current_title: str
    current_authors: list[str]
    returned_title: str | None
    returned_authors: list[str]
    title_sim: float
    authors_overlap: float
    classification: str
    fetch_status: str

    def needs_review(self) -> bool:
        return self.classification not in ("match", "unresolved")


def classify(
    current_title: str, current_authors: list[str],
    returned_title: str | None, returned_authors: list[str],
    title_threshold: float, authors_threshold: float,
) -> tuple[str, float, float]:
    if not returned_title and not returned_authors:
        return "unresolved", 0.0, 0.0
    t_sim = title_similarity(current_title or "", returned_title or "")
    a_overlap, _, _ = author_set_overlap(current_authors, returned_authors)
    title_ok = t_sim >= title_threshold
    authors_ok = a_overlap >= authors_threshold
    if title_ok and authors_ok:
        return "match", t_sim, a_overlap
    if title_ok and not authors_ok:
        return "authors_changed", t_sim, a_overlap
    if not title_ok and authors_ok:
        return "title_changed", t_sim, a_overlap
    return "both_changed", t_sim, a_overlap


def gather_books_with_isbn(db_path: Path) -> list[tuple[int, str, str, list[str]]]:
    """Return [(book_id, isbn_normalized, title, authors)] for every book
    with at least one ISBN (in `identifiers` or the legacy `books.isbn`)."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    book_cols = {row[1] for row in conn.execute("PRAGMA table_info(books)")}
    has_legacy_isbn = "isbn" in book_cols

    legacy_sel = "b.isbn AS legacy_isbn" if has_legacy_isbn else "NULL AS legacy_isbn"
    where_legacy = "OR (b.isbn IS NOT NULL AND b.isbn != '')" if has_legacy_isbn else ""

    rows = conn.execute(f"""
        SELECT b.id, b.title,
            {legacy_sel},
            (SELECT val FROM identifiers
             WHERE book = b.id AND type = 'isbn' LIMIT 1) AS isbn_id,
            (SELECT GROUP_CONCAT(a.name, '|||')
             FROM books_authors_link bal JOIN authors a ON a.id = bal.author
             WHERE bal.book = b.id) AS authors
        FROM books b
        WHERE EXISTS (SELECT 1 FROM identifiers i
                      WHERE i.book = b.id AND i.type = 'isbn')
              {where_legacy}
    """).fetchall()

    out: list[tuple[int, str, str, list[str]]] = []
    for r in rows:
        isbn = r["isbn_id"] or (r["legacy_isbn"] if has_legacy_isbn else None)
        if not isbn:
            continue
        isbn_norm = isbn.replace("-", "").replace(" ", "").upper()
        title = r["title"] or ""
        authors = (r["authors"] or "").split("|||") if r["authors"] else []
        authors = [a.strip() for a in authors if a.strip()]
        out.append((r["id"], isbn_norm, title, authors))

    conn.close()
    return out


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Cross-check current title/authors against canonical metadata via ISBN."
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--limit", type=int, default=None,
                        help="Only process first N books (for testing).")
    parser.add_argument("--refresh", action="store_true",
                        help="Re-fetch even if cached.")
    parser.add_argument("--isbn", default=None,
                        help="Verify a single ISBN.")
    parser.add_argument("--report", default="cleanup/reports/verify_authors_report.csv")
    parser.add_argument("--cache", default=str(DEFAULT_CACHE))
    parser.add_argument("--title-threshold", type=float, default=0.80,
                        help="Title similarity below this counts as 'changed' (default 0.80).")
    parser.add_argument("--authors-threshold", type=float, default=0.50,
                        help="Author overlap below this counts as 'changed' (default 0.50).")
    args = parser.parse_args()

    library = Path(args.library)
    db_path = library / "metadata.db"
    cache_path = Path(args.cache)

    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1

    try:
        fetcher_bin = find_fetcher()
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    print(f"fetcher:    {fetcher_bin}")
    print(f"library:    {library}")
    print(f"cache:      {cache_path}")
    print()

    books = gather_books_with_isbn(db_path)
    if args.isbn:
        target = args.isbn.replace("-", "").replace(" ", "").upper()
        books = [b for b in books if b[1] == target]
    if args.limit:
        books = books[: args.limit]

    cache = load_cache(cache_path)
    print(f"Books with ISBN to verify: {len(books)}")
    print(f"Cache currently holds:     {len(cache)} entries\n")

    results: list[VerifyResult] = []
    start = time.time()
    cached_hits = 0
    new_fetches = 0

    for i, (bid, isbn, current_title, current_authors) in enumerate(books, 1):
        was_cached = (isbn in cache) and not args.refresh
        meta = get_or_fetch(isbn, fetcher_bin, cache,
                            refresh=args.refresh, cache_path=cache_path)
        if was_cached:
            cached_hits += 1
        else:
            new_fetches += 1

        if meta.get("status") == "ok":
            returned_title = meta.get("title")
            returned_authors = meta.get("authors") or []
        else:
            returned_title = None
            returned_authors = []

        classification, t_sim, a_overlap = classify(
            current_title, current_authors,
            returned_title, returned_authors,
            args.title_threshold, args.authors_threshold,
        )

        results.append(VerifyResult(
            book_id=bid, isbn=isbn,
            current_title=current_title, current_authors=current_authors,
            returned_title=returned_title, returned_authors=returned_authors,
            title_sim=t_sim, authors_overlap=a_overlap,
            classification=classification,
            fetch_status=meta.get("status", "unknown"),
        ))

        if i % 5 == 0 or i == len(books):
            elapsed = time.time() - start
            rate = i / elapsed if elapsed > 0 else 0
            eta_min = (len(books) - i) / rate / 60 if rate > 0 else 0
            print(f"  [{i}/{len(books)}] cached={cached_hits} fetched={new_fetches} "
                  f"({rate:.2f}/s, ETA {eta_min:.1f}min)")

    elapsed = time.time() - start
    print(f"\nDone in {elapsed/60:.1f} min. "
          f"Cache hits: {cached_hits}, new fetches: {new_fetches}.\n")

    # Classification breakdown
    counts = Counter(r.classification for r in results)
    print("Classification breakdown:")
    for c, n in counts.most_common():
        pct = 100 * n / len(results) if results else 0
        print(f"  {c:<18s} {n:>4d}  ({pct:.1f}%)")
    print()

    # Write CSV review queue
    out_path = Path(args.report)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "book_id", "isbn", "classification",
            "title_sim", "authors_overlap",
            "current_title", "proposed_title",
            "current_authors", "proposed_authors",
            "fetch_status",
            "action",  # user fills with "accept" / "reject" / "" later
        ])
        for r in results:
            needs = r.needs_review()
            proposed_title = r.returned_title if needs else ""
            proposed_authors = " & ".join(r.returned_authors) if needs else ""
            w.writerow([
                r.book_id, r.isbn, r.classification,
                f"{r.title_sim:.2f}", f"{r.authors_overlap:.2f}",
                r.current_title,
                proposed_title or "",
                " & ".join(r.current_authors),
                proposed_authors,
                r.fetch_status,
                "",
            ])
    print(f"Report: {out_path}\n")

    # Sample needing review
    review = [r for r in results if r.needs_review()]
    if review:
        print(f"Sample needing review (first 10 of {len(review)}):")
        for r in review[:10]:
            print(f"  [#{r.book_id}] {r.classification} "
                  f"(t_sim={r.title_sim:.2f}, a_overlap={r.authors_overlap:.2f}, isbn={r.isbn})")
            print(f"     current : {r.current_title!r}")
            print(f"     proposed: {r.returned_title!r}")
            print(f"     current authors : {r.current_authors}")
            print(f"     proposed authors: {r.returned_authors}")
        print()

    unresolved = [r for r in results if r.classification == "unresolved"]
    if unresolved:
        print(f"Unresolved (fetch returned nothing): {len(unresolved)} books.")
        print("These ISBNs may be invalid, out of print, or not indexed by")
        print("Calibre's metadata sources. Listed in the report with action='unresolved'.\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
