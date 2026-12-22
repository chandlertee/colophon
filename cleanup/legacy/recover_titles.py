#!/usr/bin/env python3
"""
recover_titles.py — Recover real titles for books in the `needs_lookup` pile.

For every book whose title looks mangled (filename-style, compound-word,
placeholder, etc.), try to recover the real metadata in this order:

  Strategy A — Embedded metadata (fast, ~0.5s per book):
    Run `ebook-meta` on the file itself. Many PDFs/EPUBs/MOBIs carry intact
    publisher metadata internally even when Calibre's stored metadata is
    garbage. If embedded title + authors look real, propose them.

  Strategy B — ISBN from embedded metadata or text (slow, network):
    If we got an ISBN from Strategy A but the title still looks broken, OR
    if Strategy A didn't return a useful title, scan the file (and the first
    few pages of any PDF) for an ISBN, then fetch canonical metadata via
    `fetch-ebook-metadata --isbn=...`.

  Strategy C — Title query (slow, network, lowest confidence):
    No ISBN anywhere. Use the embedded title (even if rough) as a query
    against `fetch-ebook-metadata --title=...` to find the canonical record.

Each proposal gets a confidence score and source label. NEVER auto-applies —
writes a review queue CSV with `action` empty for you to fill in.

Default mode is REPORT-ONLY (no writes). A separate
`apply_decisions.py --section recover_titles --apply` consumes the
accepted decisions and writes them via calibredb.

Usage:
    python3 cleanup/recover_titles.py                  # full pass over needs_lookup
    python3 cleanup/recover_titles.py --limit 10       # first 10 for testing
    python3 cleanup/recover_titles.py --book 925       # one specific book
    python3 cleanup/recover_titles.py --no-fetch       # skip network fallback
"""
from __future__ import annotations

import argparse
import csv
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.extract import (
    find_ebook_meta, find_ebook_convert, find_pdftotext,
    read_embedded_metadata,
    extract_pdf_first_pages, extract_epub_text, extract_via_convert,
    find_isbn_in_text,
    is_useful_title, is_useful_authors,
    NON_BOOK_FORMATS,
)
from lib.fetcher import (
    find_fetcher, load_cache, save_cache, fetch_metadata, DEFAULT_CACHE,
)
from lib.paths import get_paths


DEFAULT_LIBRARY = "/path/to/Calibre Library"

# Re-use audit's needs_lookup classifier here so we operate on the CURRENT
# state of the DB (after the mechanical fixers have already run).
TITLE_HEURISTICS = [
    ("contains_underscore",     re.compile(r"_")),
    ("file_extension_in_title", re.compile(r"\.(pdf|epub|mobi|azw3?|djvu|txt|fb2|chm|lit|prc|indd|cdr|dvi)\b", re.I)),
    ("hex_uuid_run",            re.compile(r"[0-9a-f]{8,}", re.I)),
    ("scrape_marker",           re.compile(r"\b(z-?lib|libgen|bookfi|bookzz|annas?[-_ ]?archive|oceanofpdf|demonoid|torrent[-_ ]?downloaded)\b", re.I)),
]
PLACEHOLDER_TITLES = {"unknown", "untitled", "no title", "default", "book", "test"}


def is_needs_lookup(title: str | None, authors: list[str]) -> bool:
    """Heuristic: does this book's title look mangled enough to need recovery?"""
    if not title or not title.strip():
        return True
    stripped = title.strip()
    if stripped.lower() in PLACEHOLDER_TITLES:
        return True
    if len(stripped) < 4:
        return True
    for _, pat in TITLE_HEURISTICS:
        if pat.search(stripped):
            return True
    # compound_word_title: long single word, all letters
    if " " not in stripped and len(stripped) >= 20 and stripped.isalpha():
        return True
    # all_lowercase: meaningful letter count, no caps anywhere
    letters = re.findall(r"[A-Za-z]", stripped)
    if len(letters) >= 6 and stripped == stripped.lower():
        return True
    return False


# Preferred format order for metadata extraction (cleanest first)
FORMAT_PRIORITY = ["EPUB", "AZW3", "MOBI", "PDF", "DJVU", "FB2", "AZW", "LIT", "PRC", "CHM"]


@dataclass
class Proposal:
    book_id: int
    current_title: str
    current_authors: list[str]
    proposed_title: str | None = None
    proposed_authors: list[str] = field(default_factory=list)
    proposed_isbn: str | None = None
    proposed_publisher: str | None = None
    proposed_pubdate: str | None = None
    source: str = ""              # "embedded" | "isbn_fetch" | "title_query" | "no_signal"
    confidence: float = 0.0
    notes: str = ""

    def has_useful_proposal(self) -> bool:
        return is_useful_title(self.proposed_title) or is_useful_authors(self.proposed_authors)


def score_confidence(source: str, has_isbn: bool, has_title: bool, has_authors: bool) -> float:
    """Heuristic 0-1 confidence."""
    score = 0.0
    if source == "embedded":
        score = 0.55
    elif source == "isbn_fetch":
        score = 0.80
    elif source == "title_query":
        score = 0.40
    if has_isbn:
        score += 0.10
    if has_title:
        score += 0.05
    if has_authors:
        score += 0.05
    return min(score, 1.0)


def gather_targets(db_path: Path, library: Path) -> list[dict]:
    """Find books needing recovery; return [{book_id, title, authors, formats: {fmt: path}}]."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    rows = conn.execute("""
        SELECT b.id, b.title, b.path,
            (SELECT GROUP_CONCAT(a.name, '|||')
             FROM books_authors_link bal JOIN authors a ON a.id = bal.author
             WHERE bal.book = b.id) AS authors
        FROM books b
    """).fetchall()

    data_rows = list(conn.execute("SELECT book, format, name FROM data"))
    data_per_book: dict[int, list[tuple[str, str]]] = defaultdict(list)
    for r in data_rows:
        data_per_book[r["book"]].append((r["format"], r["name"]))

    targets: list[dict] = []
    for row in rows:
        bid = row["id"]
        title = row["title"] or ""
        authors = (row["authors"] or "").split("|||") if row["authors"] else []
        authors = [a.strip() for a in authors if a.strip()]

        if not is_needs_lookup(title, authors):
            continue

        # Build {format: absolute file path} for this book
        book_dir = library / row["path"] if row["path"] else None
        formats: dict[str, Path] = {}
        for fmt, name in data_per_book.get(bid, []):
            if not name or not book_dir:
                continue
            file_path = book_dir / f"{name}.{fmt.lower()}"
            formats[fmt.upper()] = file_path

        targets.append({
            "book_id": bid,
            "title": title,
            "authors": authors,
            "formats": formats,
        })

    conn.close()
    return targets


def book_formats_in_priority(formats: dict[str, Path]) -> list[tuple[str, Path]]:
    """Return list of (format, path) ordered by extraction-cleanness, filtering
    out non-book formats and missing files."""
    out: list[tuple[str, Path]] = []
    for fmt in FORMAT_PRIORITY:
        if fmt in formats and fmt not in NON_BOOK_FORMATS and formats[fmt].exists():
            out.append((fmt, formats[fmt]))
    for fmt, p in formats.items():
        if fmt in NON_BOOK_FORMATS:
            continue
        if (fmt, p) not in out and p.exists():
            out.append((fmt, p))
    return out


def _norm_title(s: str) -> str:
    """Lowercase + strip non-alphanumeric for equality comparison."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def is_real_improvement(proposed_title: str | None, current_title: str) -> bool:
    """Is the proposed title actually better than the current?"""
    if not is_useful_title(proposed_title):
        return False
    if _norm_title(proposed_title) == _norm_title(current_title):
        return False
    # If the proposed title still matches the needs_lookup heuristics
    # (filename-style, all-lowercase compound, etc.), it's not an improvement.
    if is_needs_lookup(proposed_title, []):
        return False
    return True


EDITION_ORDINALS = {
    "first": "First", "second": "Second", "third": "Third", "fourth": "Fourth",
    "fifth": "Fifth", "sixth": "Sixth", "seventh": "Seventh", "eighth": "Eighth",
    "ninth": "Ninth", "tenth": "Tenth",
}


def extract_edition_info(text: str | None) -> str | None:
    """Find an edition marker anywhere in text. Returns 'Third Edition' style
    canonical form, or None if no edition marker is present.

    Matches:
      - compound: 'thirdedition' (no space, from squished filenames)
      - spaced:   'Third Edition'
      - numeric:  '3rd edition', '4th ed'
    """
    if not text:
        return None

    # Compound: "thirdedition"
    m = re.search(
        r"(?<![a-z])(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)edition",
        text, re.IGNORECASE,
    )
    if m:
        return f"{EDITION_ORDINALS[m.group(1).lower()]} Edition"

    # Spaced: "third edition"
    m = re.search(
        r"\b(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s+edition\b",
        text, re.IGNORECASE,
    )
    if m:
        return f"{EDITION_ORDINALS[m.group(1).lower()]} Edition"

    # Numeric: "3rd edition", "4th ed"
    m = re.search(r"\b(\d+)\s*(?:st|nd|rd|th)\s*(?:edition|ed)\.?\b", text, re.IGNORECASE)
    if m:
        n = int(m.group(1))
        if 10 <= n % 100 <= 20:
            suffix = "th"
        else:
            suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        return f"{n}{suffix} Edition"

    return None


ELLIPSIS_RE = re.compile(r"\.{3}|…")


def smart_title_merge(fetched_title: str | None, current_title: str) -> tuple[str | None, str]:
    """Compose the proposed title from a canonical fetched title and the
    current (mangled) title, trying to preserve information that's only in
    the current title — edition markers, in particular.

    Returns (effective_title, merge_kind):
        merge_kind ∈ {"full_replace", "suffix_preserved",
                      "edition_appended", "no_change"}
    """
    if not fetched_title:
        return None, "no_change"
    if not current_title:
        return fetched_title, "full_replace"

    # Normalize current: underscores → spaces, collapse whitespace
    norm_current = re.sub(r"_+", " ", current_title)
    norm_current = re.sub(r"\s+", " ", norm_current).strip()

    fetched_clean = fetched_title.strip()

    # Case 1: fetched is a clean prefix of current → preserve suffix
    if norm_current.lower().startswith(fetched_clean.lower()):
        suffix = norm_current[len(fetched_clean):].strip()
        suffix = suffix.lstrip(",;:-– ").strip()
        if suffix and len(suffix) <= 80:
            return f"{fetched_clean}, {suffix}", "suffix_preserved"
        return fetched_clean, "full_replace"

    # Case 2: current has edition info that fetched lacks → append it
    current_edition = extract_edition_info(current_title)
    if current_edition and not extract_edition_info(fetched_clean):
        return f"{fetched_clean}, {current_edition}", "edition_appended"

    return fetched_clean, "full_replace"


def has_quality_warning(title: str | None) -> str | None:
    """Return a human-readable warning if the title looks suspect, else None."""
    if not title:
        return None
    if ELLIPSIS_RE.search(title):
        return "title contains ellipsis (likely source-truncated)"
    return None


_AUTHOR_PLACEHOLDERS = {"unknown", "anonymous", "n/a", ""}


def _surname_set(authors: list[str]) -> set[str]:
    """Collect last-token-as-surname from each author name."""
    out: set[str] = set()
    for a in authors or []:
        tokens = a.strip().split()
        if not tokens:
            continue
        last = tokens[-1].lower().rstrip(".,;:")
        if last and len(last) >= 2:
            out.add(last)
    return out


def authors_diverge(current: list[str], proposed: list[str]) -> bool:
    """True when current has real (non-placeholder) authors and they share no
    surname with the proposed authors. Suggests a wrong-book ISBN match.
    """
    if not current or not proposed:
        return False
    cur_real = [a for a in current if a.strip().lower() not in _AUTHOR_PLACEHOLDERS]
    if not cur_real:
        return False  # current is all placeholders; trust fetched
    cur_s = _surname_set(cur_real)
    prop_s = _surname_set(proposed)
    if not cur_s or not prop_s:
        return False
    return cur_s.isdisjoint(prop_s)


def titles_compatible(current: str, proposed: str | None) -> bool:
    """Heuristic: do current and proposed plausibly refer to the same book?

    True if proposed is empty/missing, current is a placeholder, one
    normalizes to a substring of the other, or they share a long common
    prefix after normalization (handles compound-word titles like
    'fpgaprogramminghandbook' vs 'FPGA Programming Handbook').
    """
    if not proposed or not current:
        return True
    if not is_useful_title(current):
        return True  # current is placeholder; nothing to compare against

    norm_cur = re.sub(r"[^a-z0-9]", "", current.lower())
    norm_prop = re.sub(r"[^a-z0-9]", "", proposed.lower())
    if len(norm_cur) < 5 or len(norm_prop) < 5:
        return True

    if norm_cur in norm_prop or norm_prop in norm_cur:
        return True

    # Longest common prefix
    min_len = min(len(norm_cur), len(norm_prop))
    common = 0
    for i in range(min_len):
        if norm_cur[i] == norm_prop[i]:
            common = i + 1
        else:
            break
    return common >= max(15, int(min_len * 0.5))


def check_warnings(
    current_title: str,
    current_authors: list[str],
    proposed_title: str | None,
    proposed_authors: list[str],
) -> list[str]:
    """All quality warnings about a proposal. Empty list when nothing's wrong."""
    warnings: list[str] = []
    if proposed_title and ELLIPSIS_RE.search(proposed_title):
        warnings.append("title contains ellipsis (likely source-truncated)")
    if not titles_compatible(current_title, proposed_title):
        warnings.append("proposed title substantially different from current — possible wrong-ISBN match")
    if authors_diverge(current_authors, proposed_authors):
        cur_str = ", ".join(current_authors) or "(none)"
        prop_str = ", ".join(proposed_authors) or "(none)"
        warnings.append(f"authors don't match current ({cur_str} vs {prop_str})")
    return warnings


def scan_text_for_isbn(
    file_path: Path, fmt: str,
    pdftotext_bin: str | None, ebook_convert_bin: str | None,
) -> tuple[str, str] | None:
    """Try the right text extractor for this format, then search for an ISBN.
    Returns (isbn, source_label) or None.
    """
    text = ""
    if fmt == "PDF" and pdftotext_bin:
        text = extract_pdf_first_pages(file_path, pdftotext_bin, n_pages=5)
        source = "pdf_text"
    elif fmt == "EPUB":
        text = extract_epub_text(file_path)
        source = "epub_text"
    elif fmt in ("MOBI", "AZW3", "AZW", "PRC", "LIT", "FB2") and ebook_convert_bin:
        text = extract_via_convert(file_path, ebook_convert_bin)
        source = "convert_text"
    else:
        return None

    if not text:
        return None
    found = find_isbn_in_text(text)
    if not found:
        return None
    return found[0], source


def _fetch_cached(isbn: str, fetcher_bin: str, cache: dict, cache_path: Path) -> dict:
    if isbn in cache:
        return cache[isbn]
    result = fetch_metadata(isbn, fetcher_bin)
    result["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    cache[isbn] = result
    save_cache(cache, cache_path)
    return result


def recover_one(
    target: dict,
    ebook_meta_bin: str,
    pdftotext_bin: str | None,
    ebook_convert_bin: str | None,
    fetcher_bin: str | None,
    cache: dict,
    cache_path: Path,
    do_fetch: bool,
    debug: bool = False,
) -> Proposal:
    p = Proposal(
        book_id=target["book_id"],
        current_title=target["title"],
        current_authors=target["authors"],
    )

    # Filter to actual book formats
    formats_ordered = book_formats_in_priority(target["formats"])
    if debug:
        print(f"\n=== DEBUG book #{target['book_id']} ===")
        print(f"current title: {target['title']!r}")
        print(f"current authors: {target['authors']}")
        print(f"all formats: {dict(target['formats'])}")
        print(f"ordered for processing: {[(f, str(p)) for f, p in formats_ordered]}")
    if not formats_ordered:
        p.source = "non_book_format"
        non_book = [f for f in target["formats"] if f in NON_BOOK_FORMATS]
        p.notes = (f"only non-book formats present: {sorted(non_book)}"
                   if non_book else "no readable book file on disk")
        return p

    # ------------------------------------------------------------------
    # STRATEGY 1 (PRIMARY): scan the book's text for an ISBN, then fetch.
    # Try each available format in priority order until one yields an ISBN.
    # ------------------------------------------------------------------
    if do_fetch and fetcher_bin:
        for fmt, file_path in formats_ordered:
            if debug:
                # Extract text and show what we got
                text = ""
                if fmt == "PDF" and pdftotext_bin:
                    text = extract_pdf_first_pages(file_path, pdftotext_bin, n_pages=5)
                elif fmt == "EPUB":
                    text = extract_epub_text(file_path)
                elif fmt in ("MOBI", "AZW3", "AZW") and ebook_convert_bin:
                    text = extract_via_convert(file_path, ebook_convert_bin)
                print(f"\n  [{fmt}] {file_path}")
                print(f"    file exists: {file_path.exists()}")
                print(f"    text length: {len(text)} chars")
                if text:
                    preview = text[:400].replace("\n", " ")
                    print(f"    text first 400 chars: {preview!r}")
                    # Show every plausible digit sequence
                    digit_runs = re.findall(r"[\dX][\dX\-\s]{8,16}[\dX]", text, re.I)
                    print(f"    digit sequences found: {digit_runs[:10]}")
            found = scan_text_for_isbn(file_path, fmt, pdftotext_bin, ebook_convert_bin)
            if debug:
                print(f"    ISBN matched: {found}")
            if not found:
                continue
            isbn, text_source = found
            fetched = _fetch_cached(isbn, fetcher_bin, cache, cache_path)
            if debug:
                print(f"    fetch result: status={fetched.get('status')!r}")
                if fetched.get("status") == "ok":
                    print(f"      title:   {fetched.get('title')!r}")
                    print(f"      authors: {fetched.get('authors')}")
                else:
                    print(f"      error:   {fetched.get('error')!r}")
            if fetched.get("status") != "ok":
                p.notes = (f"ISBN {isbn} found in {text_source} but fetch failed: "
                           f"{fetched.get('status')} — {fetched.get('error', '')[:120]}")
                continue

            merged, merge_kind = smart_title_merge(fetched.get("title"), target["title"])
            p.source = "isbn_from_text"
            p.proposed_title = merged
            p.proposed_authors = fetched.get("authors") or []
            p.proposed_isbn = fetched.get("isbn") or isbn
            p.proposed_publisher = fetched.get("publisher")
            p.proposed_pubdate = fetched.get("pubdate")
            p.confidence = score_confidence(
                "isbn_fetch", True,
                is_useful_title(p.proposed_title),
                is_useful_authors(p.proposed_authors),
            )
            warnings = check_warnings(
                target["title"], target["authors"], merged, p.proposed_authors,
            )
            if warnings:
                p.confidence = min(p.confidence, 0.50)
            note_extras = ""
            if merge_kind in ("suffix_preserved", "edition_appended"):
                note_extras += f" [{merge_kind}]"
            if warnings:
                note_extras += f" [WARN: {'; '.join(warnings)}]"
            p.notes = f"src={fmt}; ISBN {isbn} mined from {text_source}, resolved via fetch{note_extras}"
            return p

    # ------------------------------------------------------------------
    # STRATEGY 2 (FALLBACK): embedded metadata — ONLY if it's a real
    # improvement over the current metadata.
    # ------------------------------------------------------------------
    for fmt, file_path in formats_ordered:
        embedded = read_embedded_metadata(file_path, ebook_meta_bin)
        if not embedded:
            continue
        embedded_title = embedded.get("title")
        embedded_authors = embedded.get("authors") or []
        embedded_isbn = embedded.get("isbn")

        # If embedded has an ISBN we haven't tried (unlikely after Strategy 1,
        # but possible if --no-fetch was set), and we can fetch, try it.
        if do_fetch and fetcher_bin and embedded_isbn and embedded_isbn not in cache:
            fetched = _fetch_cached(embedded_isbn, fetcher_bin, cache, cache_path)
            if fetched.get("status") == "ok":
                merged, merge_kind = smart_title_merge(fetched.get("title"), target["title"])
                p.source = "embedded_isbn_fetch"
                p.proposed_title = merged
                p.proposed_authors = fetched.get("authors") or []
                p.proposed_isbn = fetched.get("isbn") or embedded_isbn
                p.proposed_publisher = fetched.get("publisher")
                p.proposed_pubdate = fetched.get("pubdate")
                p.confidence = score_confidence(
                    "isbn_fetch", True,
                    is_useful_title(p.proposed_title),
                    is_useful_authors(p.proposed_authors),
                )
                warnings = check_warnings(
                    target["title"], target["authors"], merged, p.proposed_authors,
                )
                if warnings:
                    p.confidence = min(p.confidence, 0.50)
                note_extras = ""
                if merge_kind in ("suffix_preserved", "edition_appended"):
                    note_extras += f" [{merge_kind}]"
                if warnings:
                    note_extras += f" [WARN: {'; '.join(warnings)}]"
                p.notes = f"src={fmt}; embedded ISBN {embedded_isbn} resolved via fetch{note_extras}"
                return p

        # Embedded metadata as a proposal — only when it's a real improvement
        if is_real_improvement(embedded_title, target["title"]) or (
            not is_useful_authors(target["authors"]) and is_useful_authors(embedded_authors)
        ):
            p.source = "embedded"
            p.proposed_title = embedded_title if is_useful_title(embedded_title) else None
            p.proposed_authors = embedded_authors if is_useful_authors(embedded_authors) else []
            p.proposed_isbn = embedded_isbn
            p.proposed_publisher = embedded.get("publisher")
            p.proposed_pubdate = embedded.get("pubdate")
            p.confidence = score_confidence(
                "embedded",
                bool(embedded_isbn),
                is_useful_title(p.proposed_title),
                is_useful_authors(p.proposed_authors),
            )
            p.notes = f"src={fmt}; embedded metadata genuinely different from current"
            return p

    # ------------------------------------------------------------------
    # No signal anywhere
    # ------------------------------------------------------------------
    p.source = "no_signal"
    fmt_list = [f for f, _ in formats_ordered]
    # Preserve any earlier diagnostic note (e.g. "ISBN found but fetch failed")
    # rather than overwriting it with the generic message.
    if not p.notes:
        p.notes = (
            f"tried {fmt_list}; no ISBN in text, embedded metadata == current or also broken"
        )
    return p


def write_report(proposals: list[Proposal], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    proposals_sorted = sorted(proposals, key=lambda p: (p.source == "no_signal", p.confidence))
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "book_id", "source", "confidence",
            "current_title", "proposed_title",
            "current_authors", "proposed_authors",
            "proposed_isbn", "proposed_publisher", "proposed_pubdate",
            "notes", "action",
        ])
        for p in proposals_sorted:
            w.writerow([
                p.book_id, p.source, f"{p.confidence:.2f}",
                p.current_title, p.proposed_title or "",
                " & ".join(p.current_authors),
                " & ".join(p.proposed_authors),
                p.proposed_isbn or "",
                p.proposed_publisher or "",
                p.proposed_pubdate or "",
                p.notes, "",
            ])


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Recover real titles + authors for books in the needs_lookup pile."
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--book", type=int, default=None,
                        help="Only process a specific book id.")
    parser.add_argument("--no-fetch", action="store_true",
                        help="Skip the network metadata fetch; embedded only.")
    parser.add_argument("--debug", action="store_true",
                        help="Print per-book diagnostics (text extracts, digit candidates, etc.).")
    parser.add_argument("--report", default=None,
                        help="Report CSV path (default: cleanup/reports/<library-slug>/recover_titles_report.csv)")
    parser.add_argument("--cache", default=None,
                        help="ISBN cache path (default: cleanup/cache/isbn_metadata.json, shared)")
    args = parser.parse_args()

    library = Path(args.library)
    db_path = library / "metadata.db"
    paths = get_paths(library)
    cache_path = Path(args.cache) if args.cache else paths.cache_path
    report_path = Path(args.report) if args.report else paths.report("recover_titles_report.csv")

    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1

    try:
        ebook_meta_bin = find_ebook_meta()
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    pdftotext_bin = find_pdftotext()
    if not pdftotext_bin:
        print("WARN: pdftotext not found — PDF text ISBN scanning disabled.")
        print("      Install via `brew install poppler` to enable it.")
    ebook_convert_bin = find_ebook_convert()
    fetcher_bin = None
    if not args.no_fetch:
        try:
            fetcher_bin = find_fetcher()
        except FileNotFoundError as e:
            print(f"WARN: {e}", file=sys.stderr)
            print("      Continuing in --no-fetch mode.")

    do_fetch = not args.no_fetch and fetcher_bin is not None

    print(f"ebook-meta:    {ebook_meta_bin}")
    print(f"ebook-convert: {ebook_convert_bin or '(not found)'}")
    print(f"pdftotext:     {pdftotext_bin or '(not found)'}")
    print(f"fetcher:       {fetcher_bin or '(disabled)'}")
    print(f"library:       {library}  (slug: {paths.slug})")
    print(f"report:        {report_path}")
    print(f"cache:         {cache_path}")
    print(f"network:       {'enabled' if do_fetch else 'disabled'}")
    print()

    print("Scanning for needs_lookup books...")
    targets = gather_targets(db_path, library)
    if args.book:
        targets = [t for t in targets if t["book_id"] == args.book]
    if args.limit:
        targets = targets[: args.limit]
    print(f"Found {len(targets)} books needing recovery.\n")

    cache = load_cache(cache_path)
    print(f"Fetch cache holds {len(cache)} entries.\n")

    proposals: list[Proposal] = []
    start = time.time()
    for i, target in enumerate(targets, 1):
        p = recover_one(target, ebook_meta_bin, pdftotext_bin, ebook_convert_bin,
                        fetcher_bin, cache, cache_path, do_fetch, debug=args.debug)
        proposals.append(p)
        if i % 5 == 0 or i == len(targets):
            elapsed = time.time() - start
            rate = i / elapsed if elapsed > 0 else 0
            eta = (len(targets) - i) / rate if rate > 0 else 0
            print(f"  [{i}/{len(targets)}] ({rate:.2f}/s, ETA {eta:.0f}s)")

    elapsed = time.time() - start
    print(f"\nDone in {elapsed:.0f}s.\n")

    # Breakdowns
    by_source = Counter(p.source for p in proposals)
    print("Strategy breakdown:")
    for src in ["isbn_from_text", "embedded_isbn_fetch", "embedded",
                "no_signal", "non_book_format"]:
        if src in by_source:
            print(f"  {src:<20s} {by_source[src]}")
    # Any unexpected source
    for src, n in by_source.items():
        if src not in {"isbn_from_text", "embedded_isbn_fetch", "embedded",
                       "no_signal", "non_book_format"}:
            print(f"  {src:<20s} {n}")
    print()

    useful = [p for p in proposals if p.has_useful_proposal()]
    print(f"Useful proposals: {len(useful)} / {len(proposals)}")
    print()

    # Confidence histogram for useful proposals
    if useful:
        buckets = Counter()
        for p in useful:
            if p.confidence >= 0.80:
                buckets["high (>=0.80)"] += 1
            elif p.confidence >= 0.50:
                buckets["medium (0.50-0.80)"] += 1
            else:
                buckets["low (<0.50)"] += 1
        print("Confidence buckets:")
        for label in ["high (>=0.80)", "medium (0.50-0.80)", "low (<0.50)"]:
            if label in buckets:
                print(f"  {label:<22s} {buckets[label]}")
        print()

    # Samples
    print("Sample recoveries (highest confidence first):")
    samples = sorted(useful, key=lambda p: -p.confidence)[:10]
    for p in samples:
        print(f"  [#{p.book_id}]  {p.source} (conf={p.confidence:.2f})")
        print(f"     before: {p.current_title!r}  by  {p.current_authors}")
        print(f"     after:  {p.proposed_title!r}  by  {p.proposed_authors}")
        if p.proposed_isbn:
            print(f"     isbn:   {p.proposed_isbn}")
        if p.notes:
            print(f"     notes:  {p.notes}")
        print()

    write_report(proposals, report_path)
    print(f"Full report (sorted, lowest confidence first for easy review): {report_path}")
    print(f"Edit the `action` column ('accept' / 'reject'), then run")
    print(f"  python3 cleanup/apply_decisions.py --section recover_titles --apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
