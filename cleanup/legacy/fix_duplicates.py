#!/usr/bin/env python3
"""
fix_duplicates.py — Merge duplicate book records into a single record per book.

When the same book exists in the library as several records (one per
format — an EPUB record, a PDF record, a MOBI record), this script
clusters them and merges each cluster into one survivor record with all
formats attached.

Detection tiers (base confidence):

  tier_isbn_exact (1.00):
    Same normalized ISBN, same edition. ISBN-10 / ISBN-13 of the same
    edition normalize to the same key.

  tier_title_author (0.95):
    Same normalized title + at least one author surname overlap, no
    ISBN signal.

  tier_isbn_cross_edition (0.85):
    Same ISBN, but edition markers in the titles disagree.

Confidence is derated by diff_flag penalties (titles_differ -0.15,
authors_differ -0.20, huge_size_disparity -0.10, same_format_different_size
-0.10, same_size_different_content -0.20), floored at 0.30.

Buckets — clusters are sorted into one of five buckets:

  safe          confidence >= 0.95 with no risky flags → auto-merge with --apply
                ALSO: tier_title_author clusters where authors don't disagree
                and every format is EPUB/MOBI — treated as obvious ebook dups
                regardless of ISBN
  glance        confidence >= 0.70, minor diffs → manual accept
  review        significant diffs (low confidence or size divergence) → manual accept
  cross_edition tier_isbn_cross_edition (always manual)
  title_author  tier_title_author with non-ebook formats or author divergence
                (manual review)

Survivor selection within each cluster: highest field-population score
(one point each for cover, ISBN, real authors, real title, publisher,
pubdate, series, comments, tags, languages, plus +1 per identifier);
tiebreak by lowest book_id.

Field merge — when survivor's field is blank or a placeholder, take the
value from the first loser (by book_id) that has a real value:
  title, authors, publisher, pubdate, series, series_index, comments

Tags and languages are unioned across all members (always merged, not
just blank-fill). Identifiers union with survivor winning on conflicts.

File handling (--apply):
  - Different format → add_format to survivor (preserves both files).
  - Same format, same size, SHA-256 matches → drop loser's copy on remove
    (binary-identical, no information lost).
  - Same format, different sizes → keep the larger file (replace or skip
    accordingly). Diff_flag surfaces the size disparity for visibility
    but does NOT block the merge.
  - Same format, same size, SHA-256 differs → BLOCKER, cluster does not
    auto-merge unless action='accept' (genuine content divergence).
  - calibredb remove on losers as the final step.

Backup-safe: safe_write_context snapshots metadata.db; the survivor's
directory accumulates copies from add_format before any remove happens.

Per-cluster overrides via the CSV's `action` column (set between
dry-run and --apply):
  - 'reject'  → skip this cluster even if tier_isbn_exact
  - 'accept'  → force-merge this cluster even if review-only tier
  - ''        → use tier default (auto-merge only isbn_exact)

Outputs:
  - fix_duplicates_report.csv   — full cluster list with diff_flags,
                                  action column for overrides
  - fix_duplicates_review.html  — self-contained visual review with
                                  cover thumbnails (sips, macOS)

Default mode is DRY-RUN. Pass --apply to write.

Usage:
    python3 cleanup/fix_duplicates.py
    python3 cleanup/fix_duplicates.py --apply
    python3 cleanup/fix_duplicates.py --apply --limit 5
"""
from __future__ import annotations

import argparse
import atexit
import base64
import csv
import hashlib
import html as html_lib
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.safety import (
    safe_write_context, CalibreWebRunningError, CalibreDesktopRunningError,
    BackupError,
)
from lib.calibre_api import (
    merge_cluster as _merge_cluster_via_api,
    find_calibre_debug,
)
from lib.paths import get_paths
from lib.audit_log import AuditLog
from lib.trash import Trash


DEFAULT_LIBRARY = "/path/to/Calibre Library"


# ---------------------------------------------------------------------------
# ISBN normalization
# ---------------------------------------------------------------------------
def _isbn13_mod10_check(s: str) -> bool:
    """Mod-10 checksum for ISBN-13. Note: all-zeros passes this (0 % 10 == 0),
    so callers must also enforce the 978/979 bookland prefix."""
    if len(s) != 13 or not s.isdigit():
        return False
    total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(s))
    return total % 10 == 0


def _isbn10_check(s: str) -> bool:
    """Mod-11 checksum for ISBN-10. Also rejects all-zeros."""
    s = s.upper()
    if len(s) != 10 or not re.fullmatch(r"\d{9}[\dX]", s):
        return False
    if s == "0" * 10:
        return False
    total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s))
    return total % 11 == 0


def _isbn10_to_isbn13(isbn10: str) -> str | None:
    """Convert a valid ISBN-10 to its ISBN-13 form."""
    s = isbn10.upper().replace("-", "").replace(" ", "")
    if len(s) != 10:
        return None
    body = "978" + s[:9]
    total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(body))
    check = (10 - total % 10) % 10
    return body + str(check)


def normalize_isbn(raw: str | None) -> str | None:
    """Return a canonical ISBN-13 string, or None if not parseable / not valid.

    Validation:
      - Real ISBN-13 must start with 978 or 979 (Bookland EAN prefix). This
        rejects placeholder garbage like 0000000000000 or 1111111111118 that
        passes a naive mod-10 check.
      - The mod-10 checksum must validate.
      - ISBN-10 inputs are validated (mod-11) then converted to ISBN-13.
    """
    if not raw:
        return None
    s = raw.upper().replace("-", "").replace(" ", "")
    if len(s) == 13 and s.isdigit():
        if not s.startswith(("978", "979")):
            return None
        if not _isbn13_mod10_check(s):
            return None
        return s
    if len(s) == 10 and re.fullmatch(r"\d{9}[\dX]", s):
        if not _isbn10_check(s):
            return None
        return _isbn10_to_isbn13(s)
    return None


# ---------------------------------------------------------------------------
# Title normalization and edition detection
# ---------------------------------------------------------------------------
EDITION_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
}


def extract_edition_number(title: str | None) -> int | None:
    """Return the edition number found in the title, or None if no marker.

    Recognizes 'Third Edition', 'thirdedition', '3rd ed', '3rd edition'.
    """
    if not title:
        return None
    m = re.search(
        r"(?<![a-z])(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s*edition",
        title, re.IGNORECASE,
    )
    if m:
        return EDITION_ORDINALS[m.group(1).lower()]
    m = re.search(r"\b(\d+)\s*(?:st|nd|rd|th)\s*(?:edition|ed)\.?\b", title, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None


def normalize_title(title: str | None) -> str:
    """Aggressive normalization for equality comparison: lowercase, strip
    edition markers, strip trademark symbols, collapse non-alphanumerics."""
    if not title:
        return ""
    t = title.lower()
    t = re.sub(r"[®™©]", "", t)
    # Strip edition markers so they don't make titles look different here;
    # the same-edition check happens separately via extract_edition_number.
    t = re.sub(
        r"\b(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s*edition\b",
        "", t,
    )
    t = re.sub(r"\b\d+\s*(?:st|nd|rd|th)\s*(?:edition|ed)\.?\b", "", t)
    t = re.sub(r"[^a-z0-9]", "", t)
    return t


# ---------------------------------------------------------------------------
# Author normalization
# ---------------------------------------------------------------------------
AUTHOR_PLACEHOLDERS = {"unknown", "anonymous", "n/a", ""}


def author_surnames(authors: list[str]) -> set[str]:
    """Lower-cased last-token surnames, excluding placeholders."""
    out: set[str] = set()
    for a in authors or []:
        if a.strip().lower() in AUTHOR_PLACEHOLDERS:
            continue
        tokens = a.strip().split()
        if not tokens:
            continue
        last = tokens[-1].lower().rstrip(".,;:")
        if last and len(last) >= 2:
            out.add(last)
    return out


# ---------------------------------------------------------------------------
# Book records — track every field we might want to merge or score on.
# ---------------------------------------------------------------------------
TITLE_PLACEHOLDERS = {"", "unknown", "untitled", "no title", "default", "book", "test"}


def is_blank_str(v: str | None, placeholders: set[str] = frozenset()) -> bool:
    """True if value is None, empty after strip, or in the placeholder set."""
    if v is None:
        return True
    s = str(v).strip().lower()
    if not s:
        return True
    return s in placeholders


def is_blank_authors(authors: list[str] | None) -> bool:
    if not authors:
        return True
    return all(a.strip().lower() in AUTHOR_PLACEHOLDERS for a in authors)


@dataclass
class BookRecord:
    book_id: int
    title: str
    authors: list[str]
    isbn: str | None              # normalized ISBN-13 when available
    raw_isbn: str | None
    identifiers: dict[str, str]   # type -> value (all identifiers)
    has_cover: bool
    formats: list[tuple[str, Path]]  # (FORMAT_UPPER, absolute_file_path)
    path: str                     # books.path
    book_dir: Path | None         # absolute on-disk directory for the book
    # Additional fields used for merging + scoring:
    publisher: str | None = None
    pubdate: str | None = None
    series: str | None = None
    series_index: float | None = None
    tags: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    comments: str | None = None   # description / comments column

    def population_score(self) -> int:
        """One point per non-blank field. Survivor selection prefers the
        most-populated record so we lose the least information on merge."""
        score = 0
        if self.has_cover:
            score += 1
        if not is_blank_str(self.isbn):
            score += 1
        if not is_blank_authors(self.authors):
            score += 1
        if not is_blank_str(self.title, TITLE_PLACEHOLDERS):
            score += 1
        if not is_blank_str(self.publisher):
            score += 1
        if not is_blank_str(self.pubdate):
            score += 1
        if not is_blank_str(self.series):
            score += 1
        if not is_blank_str(self.comments):
            score += 1
        if self.tags:
            score += 1
        if self.languages:
            score += 1
        score += len(self.identifiers)
        return score


@dataclass
class Cluster:
    tier: str                # "isbn_exact" | "isbn_cross_edition" | "title_author"
    base_confidence: float   # before diff_flag penalties
    records: list[BookRecord]
    key: str                 # the matching key (ISBN-13 or normalized title)
    note: str = ""
    # Filled in after plan_merge runs against this cluster:
    confidence: float = 0.0  # base_confidence minus diff_flag penalties
    diff_flags: list[str] = field(default_factory=list)
    bucket: str = ""         # "safe" | "glance" | "review" | "cross_edition" | "title_author"
    # Per-run survivor override (--survivor-id from the CLI / API). When set,
    # `survivor` returns the record with this book_id instead of the auto-pick.
    survivor_override: int | None = None

    @property
    def survivor(self) -> BookRecord:
        if self.survivor_override is not None:
            for r in self.records:
                if r.book_id == self.survivor_override:
                    return r
            # If the override ID doesn't match any member, fall back to auto-pick.
        return max(self.records, key=lambda r: (r.population_score(), -r.book_id))

    @property
    def losers(self) -> list[BookRecord]:
        s = self.survivor
        return [r for r in self.records if r.book_id != s.book_id]

    @property
    def auto_mergeable(self) -> bool:
        """Safe bucket = auto-merge candidate. The user's action='reject'
        overrides this; action='accept' force-merges other buckets."""
        return self.bucket == "safe"

    @property
    def is_exact(self) -> bool:
        """Cluster is in safe bucket AND has no file-divergence flags —
        i.e. same-format files (if any) are also same size and same SHA.
        These are the obvious-duplicate clusters the user can batch-merge."""
        if self.bucket != "safe":
            return False
        return not any(f in self.diff_flags for f in (
            "same_format_different_size", "same_size_different_content",
        ))


# ---------------------------------------------------------------------------
# Data load
# ---------------------------------------------------------------------------
def load_records(
    db_path: Path, library: Path, book_ids: list[int] | None = None,
) -> list[BookRecord]:
    """Load BookRecord(s) from metadata.db.

    If `book_ids` is provided, only load those specific books (used by the
    --from-csv fast path so single-cluster merges don't scan all 5K+ books).
    Otherwise loads every book in the library.
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    book_cols = {row[1] for row in conn.execute("PRAGMA table_info(books)")}
    has_legacy_isbn = "isbn" in book_cols
    isbn_col = "b.isbn AS legacy_isbn," if has_legacy_isbn else "NULL AS legacy_isbn,"

    # Inline integer list — these are validated ints from the caller, so
    # safe to format directly (SQLite doesn't support parameterized IN-lists
    # of arbitrary size without a workaround).
    where_clause = ""
    if book_ids is not None:
        if not book_ids:
            conn.close()
            return []
        ids_str = ",".join(str(int(i)) for i in book_ids)
        where_clause = f"WHERE b.id IN ({ids_str})"

    rows = conn.execute(f"""
        SELECT
            b.id, b.title, b.path, b.has_cover,
            b.pubdate, b.series_index,
            {isbn_col}
            (SELECT GROUP_CONCAT(a.name, '|||')
             FROM books_authors_link bal JOIN authors a ON a.id = bal.author
             WHERE bal.book = b.id) AS authors,
            (SELECT c.text FROM comments c WHERE c.book = b.id) AS comments_text,
            (SELECT p.name FROM books_publishers_link bpl
             JOIN publishers p ON p.id = bpl.publisher
             WHERE bpl.book = b.id LIMIT 1) AS publisher,
            (SELECT s.name FROM books_series_link bsl
             JOIN series s ON s.id = bsl.series
             WHERE bsl.book = b.id LIMIT 1) AS series,
            (SELECT GROUP_CONCAT(t.name, '|||')
             FROM books_tags_link btl JOIN tags t ON t.id = btl.tag
             WHERE btl.book = b.id) AS tags,
            (SELECT GROUP_CONCAT(l.lang_code, '|||')
             FROM books_languages_link bll JOIN languages l ON l.id = bll.lang_code
             WHERE bll.book = b.id) AS languages
        FROM books b
        {where_clause}
    """).fetchall()

    idents_per_book: dict[int, dict[str, str]] = defaultdict(dict)
    for r in conn.execute("SELECT book, type, val FROM identifiers"):
        idents_per_book[r["book"]][r["type"]] = r["val"]

    data_per_book: dict[int, list[tuple[str, str]]] = defaultdict(list)
    for r in conn.execute("SELECT book, format, name FROM data"):
        data_per_book[r["book"]].append((r["format"], r["name"] or ""))

    records: list[BookRecord] = []
    for row in rows:
        bid = row["id"]
        authors = (row["authors"] or "").split("|||") if row["authors"] else []
        authors = [a.strip() for a in authors if a.strip()]
        tags = (row["tags"] or "").split("|||") if row["tags"] else []
        tags = [t.strip() for t in tags if t.strip()]
        languages = (row["languages"] or "").split("|||") if row["languages"] else []
        languages = [l.strip() for l in languages if l.strip()]

        ids = dict(idents_per_book.get(bid, {}))
        raw_isbn = ids.get("isbn") or (row["legacy_isbn"] if has_legacy_isbn else None)
        isbn = normalize_isbn(raw_isbn)

        book_dir = library / row["path"] if row["path"] else None
        formats: list[tuple[str, Path]] = []
        for fmt, name in data_per_book.get(bid, []):
            if not name or not book_dir:
                continue
            fp = book_dir / f"{name}.{fmt.lower()}"
            formats.append((fmt.upper(), fp))

        series_idx = row["series_index"]
        # Calibre defaults series_index to 1.0 even for non-series books.
        # Treat 1.0 + no series name as "no series_index" for merge purposes.
        if series_idx is not None and not row["series"] and float(series_idx) == 1.0:
            series_idx = None

        records.append(BookRecord(
            book_id=bid,
            title=row["title"] or "",
            authors=authors,
            isbn=isbn,
            raw_isbn=raw_isbn,
            identifiers=ids,
            has_cover=bool(row["has_cover"]),
            formats=formats,
            path=row["path"] or "",
            book_dir=book_dir,
            publisher=row["publisher"],
            pubdate=row["pubdate"],
            series=row["series"],
            series_index=float(series_idx) if series_idx is not None else None,
            tags=tags,
            languages=languages,
            comments=row["comments_text"],
        ))

    conn.close()
    return records


# ---------------------------------------------------------------------------
# Clustering
# ---------------------------------------------------------------------------
def build_clusters(records: list[BookRecord]) -> list[Cluster]:
    """Two passes:
      Pass A: group by normalized ISBN. Split each ISBN cluster into
              same-edition vs cross-edition sub-clusters.
      Pass B: of records NOT placed in pass A, group by normalized title;
              keep only clusters with ≥1 author surname overlap across all
              members AND ≥2 records.
    """
    clusters: list[Cluster] = []
    placed: set[int] = set()

    by_isbn: dict[str, list[BookRecord]] = defaultdict(list)
    for r in records:
        if r.isbn:
            by_isbn[r.isbn].append(r)

    for isbn, group in by_isbn.items():
        if len(group) < 2:
            continue

        # Split by edition number. Records without an edition marker form
        # one bucket; each numbered edition forms its own.
        by_edition: dict[int | None, list[BookRecord]] = defaultdict(list)
        for r in group:
            by_edition[extract_edition_number(r.title)].append(r)

        # If everything landed in a single edition bucket (most common),
        # that's an isbn_exact cluster. Otherwise, the disagreement
        # between buckets is what makes it cross_edition.
        if len(by_edition) == 1:
            sub = next(iter(by_edition.values()))
            clusters.append(Cluster(
                tier="isbn_exact", base_confidence=1.00, records=sub, key=isbn,
                note="same ISBN, same edition (or all editions unmarked)",
            ))
            placed.update(r.book_id for r in sub)
        else:
            # Cross-edition: keep the whole group as one review cluster so
            # the human can see the edition split in one row.
            clusters.append(Cluster(
                tier="isbn_cross_edition", base_confidence=0.85, records=group, key=isbn,
                note=("same ISBN but edition markers disagree across records — "
                      "publisher reused ISBN, or one record's ISBN is wrong"),
            ))
            placed.update(r.book_id for r in group)

    # Pass B: title+author for records with no ISBN match yet.
    by_title: dict[str, list[BookRecord]] = defaultdict(list)
    for r in records:
        if r.book_id in placed:
            continue
        norm = normalize_title(r.title)
        if len(norm) < 5:
            # too short to be a reliable key (e.g. titles like "rust", "go")
            continue
        by_title[norm].append(r)

    for norm_title, group in by_title.items():
        if len(group) < 2:
            continue
        # Every record in the group must share at least one author surname
        # with every other. Use the intersection of all surname sets.
        surname_sets = [author_surnames(r.authors) for r in group]
        if not all(surname_sets):
            continue  # at least one record had no real-author signal
        common = set.intersection(*surname_sets)
        if not common:
            continue
        clusters.append(Cluster(
            tier="title_author", base_confidence=0.95, records=group, key=norm_title,
            note=f"matched on normalized title + shared surname(s): {sorted(common)}",
        ))

    # Score every cluster: diff_flags → confidence → bucket.
    for c in clusters:
        c.diff_flags = compute_diff_flags(c)
        c.confidence = compute_confidence(c.base_confidence, c.diff_flags)
        c.bucket = bucket_for(c)

    # Sort: safe first, then by confidence desc, then by size desc.
    bucket_order = {"safe": 0, "glance": 1, "review": 2,
                    "cross_edition": 3, "title_author": 4}
    clusters.sort(key=lambda c: (
        bucket_order.get(c.bucket, 9), -c.confidence, -len(c.records),
    ))
    return clusters


# ---------------------------------------------------------------------------
# Merge plan + execution — recoverable-by-default semantics
# ---------------------------------------------------------------------------
# File ops:
#   "add"   — different format from survivor → calibredb add_format (the file
#             ends up under survivor's directory; loser's whole dir then goes
#             to trash, providing a backup copy)
#   "trash" — same format as survivor (any size, any content) → no add_format;
#             survivor's file is NEVER touched. Loser's whole book directory
#             is moved to <library>/.cleanup-trash/ at apply time. The trash
#             move is reversible: user reviews trash, deletes when confident.
#
# No more blockers. SHA mismatches and size disparities still surface as
# diff_flags + confidence penalties, but they don't prevent auto-merge —
# the loser's file is preserved in trash either way.
HASH_CHUNK = 1024 * 1024  # 1 MB

# Module-level cache: keyed by (absolute_path, mtime, size). Lets us call
# sha256_file freely from clustering, planning, CSV writing, and HTML
# rendering without re-reading bytes off the disk multiple times.
#
# Two-tier cache:
#   _HASH_CACHE  — in-memory, this-run only. Avoids redundant hashing within
#                  one dry-run / --apply pass.
#   disk cache   — persisted to cleanup/cache/sha256.json, survives across
#                  runs. SHA-256ing all EPUB/MOBI files on an external drive
#                  is what makes build_clusters take ~100s; the disk cache
#                  cuts subsequent runs to under 10s.
_HASH_CACHE: dict[tuple[str, float, int], str] = {}
_SHA_DISK_CACHE: dict[str, dict] | None = None
_SHA_DISK_CACHE_PATH = Path("cleanup/cache/sha256.json")
_SHA_DISK_CACHE_DIRTY = False


def _load_sha_disk_cache() -> dict[str, dict]:
    global _SHA_DISK_CACHE
    if _SHA_DISK_CACHE is not None:
        return _SHA_DISK_CACHE
    try:
        import json
        with _SHA_DISK_CACHE_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            _SHA_DISK_CACHE = data
            return _SHA_DISK_CACHE
    except (OSError, ValueError):
        pass
    _SHA_DISK_CACHE = {}
    return _SHA_DISK_CACHE


def save_sha_disk_cache() -> None:
    """Persist the SHA cache. Called at process exit (registered via atexit)."""
    if _SHA_DISK_CACHE is None or not _SHA_DISK_CACHE_DIRTY:
        return
    try:
        import json
        _SHA_DISK_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _SHA_DISK_CACHE_PATH.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(_SHA_DISK_CACHE, f, separators=(",", ":"))
        tmp.replace(_SHA_DISK_CACHE_PATH)
    except OSError:
        pass


atexit.register(lambda: save_sha_disk_cache())


def sha256_file(path: Path) -> str | None:
    global _SHA_DISK_CACHE_DIRTY
    try:
        st = path.stat()
    except OSError:
        return None
    cache_key = (str(path), st.st_mtime, st.st_size)
    cached = _HASH_CACHE.get(cache_key)
    if cached is not None:
        return cached
    # Disk cache lookup. Entry shape: {"mtime": float, "size": int, "sha": hex}
    disk = _load_sha_disk_cache()
    entry = disk.get(str(path))
    if entry and entry.get("mtime") == st.st_mtime and entry.get("size") == st.st_size:
        digest = entry.get("sha")
        if digest:
            _HASH_CACHE[cache_key] = digest
            return digest
    h = hashlib.sha256()
    try:
        with path.open("rb") as f:
            while True:
                chunk = f.read(HASH_CHUNK)
                if not chunk:
                    break
                h.update(chunk)
    except OSError:
        return None
    digest = h.hexdigest()
    disk[str(path)] = {"mtime": st.st_mtime, "size": st.st_size, "sha": digest}
    _SHA_DISK_CACHE_DIRTY = True
    _HASH_CACHE[cache_key] = digest
    return digest


# Fields that get merged from loser → survivor when survivor's is blank.
# tags and languages are special (set union, not blank-fill).
FILLABLE_FIELDS: list[tuple[str, set[str]]] = [
    ("title",     TITLE_PLACEHOLDERS),
    ("publisher", set()),
    ("pubdate",   set()),
    ("series",    set()),
    ("comments",  set()),
]


@dataclass
class MergeAction:
    cluster: Cluster
    # (from_record, format, source_path, op) where op in {"add", "trash"}
    format_moves: list[tuple[BookRecord, str, Path, str]] = field(default_factory=list)
    # fields the survivor should gain from one or more losers
    field_fills: dict[str, tuple[str, int]] = field(default_factory=dict)
    new_identifiers: dict[str, str] = field(default_factory=dict)
    new_tags: list[str] = field(default_factory=list)
    new_languages: list[str] = field(default_factory=list)
    series_index_to_set: float | None = None
    # Kept for backward compatibility with the old CSV column; no longer
    # actually blocks auto-merge since trash provides recoverability.
    blockers: list[str] = field(default_factory=list)

    @property
    def has_blockers(self) -> bool:
        return False  # No more hard blockers under trash-by-default semantics.


def _stat_size(p: Path) -> int:
    try:
        return p.stat().st_size if p.exists() else 0
    except OSError:
        return 0


def plan_merge(cluster: Cluster) -> MergeAction:
    """Plan every change the merge would make. Pure — does not write.

    Under trash-by-default semantics:
      - different format → "add" (file copied to survivor via add_format)
      - same format any size → "trash" (loser's file preserved in trash;
        survivor's file is never overwritten)
    """
    action = MergeAction(cluster=cluster)
    survivor = cluster.survivor

    # Track formats the survivor will hold after the merge, starting from
    # what it has now. As we mark a loser's format for "add", record that
    # the survivor is about to gain it — otherwise a second loser carrying
    # the same format gets marked "add" too and calibredb add_format errors
    # out with --dont-replace.
    survivor_formats: dict[str, Path] = {fmt: p for fmt, p in survivor.formats}
    for loser in cluster.losers:
        for fmt, loser_path in loser.formats:
            if fmt not in survivor_formats:
                action.format_moves.append((loser, fmt, loser_path, "add"))
                survivor_formats[fmt] = loser_path
            else:
                # Same-format collision — survivor's file always wins;
                # loser's file goes to trash with the rest of its dir.
                action.format_moves.append((loser, fmt, loser_path, "trash"))

    # ---- Field fills (survivor blank → take from loser) ----
    # Walk losers in book_id order so behaviour is deterministic.
    losers_sorted = sorted(cluster.losers, key=lambda l: l.book_id)

    # Title / publisher / pubdate / series / comments
    for fname, placeholders in FILLABLE_FIELDS:
        survivor_val = getattr(survivor, fname)
        if not is_blank_str(survivor_val, placeholders):
            continue
        for loser in losers_sorted:
            loser_val = getattr(loser, fname)
            if not is_blank_str(loser_val, placeholders):
                action.field_fills[fname] = (loser_val, loser.book_id)
                break

    # Authors — same logic but the placeholder check is different
    if is_blank_authors(survivor.authors):
        for loser in losers_sorted:
            if not is_blank_authors(loser.authors):
                action.field_fills["authors"] = (
                    " & ".join(loser.authors), loser.book_id,
                )
                break

    # series_index: only fill if survivor doesn't have a series at all,
    # OR if we're filling survivor.series from a loser (then take that
    # loser's series_index too).
    if "series" in action.field_fills:
        src_bid = action.field_fills["series"][1]
        src_loser = next(l for l in losers_sorted if l.book_id == src_bid)
        if src_loser.series_index is not None:
            action.series_index_to_set = src_loser.series_index

    # Tags + languages: set union, NOT just blank-fill. Multi-valued fields
    # accumulate signal across records.
    survivor_tags = {t.lower() for t in survivor.tags}
    for loser in losers_sorted:
        for t in loser.tags:
            if t.lower() not in survivor_tags:
                survivor_tags.add(t.lower())
                action.new_tags.append(t)

    survivor_langs = {l.lower() for l in survivor.languages}
    for loser in losers_sorted:
        for l in loser.languages:
            if l.lower() not in survivor_langs:
                survivor_langs.add(l.lower())
                action.new_languages.append(l)

    # Identifiers — only types survivor doesn't already have
    survivor_id_types = set(survivor.identifiers.keys())
    for loser in losers_sorted:
        for t, v in loser.identifiers.items():
            if t in survivor_id_types or t in action.new_identifiers:
                continue
            action.new_identifiers[t] = v

    return action


def apply_merge(
    action: MergeAction, library: Path, trash: Trash,
) -> tuple[int, int, list[str]]:
    """Execute one cluster's merge via Calibre's Python API.

    Returns (formats_added, dirs_trashed, warnings).

    Steps:
      1. Read each loser's format files BEFORE we move the directory —
         the bridge needs the on-disk paths to call add_format.
      2. Move each loser's book directory into <library>/.cleanup-trash/.
         Cover, OPF, and all formats are preserved together for review.
      3. Run one calibre-debug subprocess that:
         a. set_field for survivor field-fills (title/authors/...).
         b. add_format for each loser's different-format file (now at
            its new path in trash).
         c. remove_books for the loser DB rows.
       All three happen in a single in-process new_api transaction —
       no per-command "another calibre running" check, no placeholder
       directory hack required.

    The caller is responsible for invoking this inside `safe_write_context`,
    which refuses to run if Calibre.app or calibre-web is alive.
    """
    survivor = action.cluster.survivor
    warnings: list[str] = []

    # ---- 1. Capture each loser's add-format source files BEFORE moving ----
    # plan_merge already deduplicates same-format collisions.
    formats_to_add: list[tuple[BookRecord, str, Path]] = []
    for loser, fmt, src, op in action.format_moves:
        if op != "add":
            continue
        if not src.exists():
            warnings.append(
                f"  loser #{loser.book_id} {fmt}: source file missing on disk ({src})"
            )
            continue
        formats_to_add.append((loser, fmt, src))

    # ---- 2. Move each loser's whole book directory to trash ----
    # We move now (before the DB merge) so a backup exists even if the
    # API call later fails. The bridge then reads format files from
    # their new location in trash.
    src_to_trash: dict[Path, Path] = {}
    dirs_trashed = 0
    for loser in action.cluster.losers:
        if loser.book_dir is None:
            warnings.append(
                f"  loser #{loser.book_id}: book_dir unknown; nothing to trash"
            )
            continue
        if not loser.book_dir.exists():
            warnings.append(
                f"  loser #{loser.book_id}: book_dir already missing on disk "
                f"({loser.book_dir})"
            )
            continue
        try:
            dest = trash.move_book_dir(
                loser.book_dir, loser.book_id, loser.title,
                script="fix_duplicates",
                reason=f"merged into survivor #{survivor.book_id} ({action.cluster.tier})",
            )
            if dest is not None:
                dirs_trashed += 1
                src_to_trash[loser.book_dir] = dest
        except Exception as e:
            warnings.append(
                f"  loser #{loser.book_id}: trash move failed: {str(e)[:200]}"
            )

    # Rewrite format source paths to point inside trash, since the original
    # book dirs no longer exist.
    formats_payload: list[dict[str, str]] = []
    for loser, fmt, src in formats_to_add:
        if loser.book_dir in src_to_trash:
            try:
                rel = src.relative_to(loser.book_dir)
            except ValueError:
                rel = Path(src.name)
            new_src = src_to_trash[loser.book_dir] / rel
        else:
            new_src = src
        if not new_src.exists():
            warnings.append(
                f"  loser #{loser.book_id} {fmt}: source file vanished after trash "
                f"move ({new_src})"
            )
            continue
        formats_payload.append({"fmt": fmt, "path": str(new_src)})

    # ---- 3. Build the field-fills payload + call calibre-debug ----
    fields_to_set: dict[str, str] = {}
    for fname, (value, _src_bid) in action.field_fills.items():
        fields_to_set[fname] = str(value)
    if action.series_index_to_set is not None:
        fields_to_set["series_index"] = str(action.series_index_to_set)
    if action.new_tags:
        merged_tags = sorted({*survivor.tags, *action.new_tags},
                             key=lambda x: x.lower())
        fields_to_set["tags"] = ",".join(merged_tags)
    if action.new_languages:
        merged_langs = sorted({*survivor.languages, *action.new_languages},
                              key=lambda x: x.lower())
        fields_to_set["languages"] = ",".join(merged_langs)
    if action.new_identifiers:
        merged_ids = dict(survivor.identifiers, **action.new_identifiers)
        fields_to_set["identifiers"] = ",".join(
            f"{k}:{v}" for k, v in merged_ids.items()
        )

    loser_ids = [l.book_id for l in action.cluster.losers]
    formats_added = 0
    try:
        result = _merge_cluster_via_api(
            library=library,
            survivor_id=survivor.book_id,
            loser_ids=loser_ids,
            field_fills=fields_to_set,
            formats_to_add=formats_payload,
        )
    except Exception as e:
        warnings.append(
            f"  calibre-debug bridge failed: {str(e)[:300]}"
        )
        return formats_added, dirs_trashed, warnings

    formats_added = result.get("formats_added", 0)
    for w in result.get("warnings") or []:
        warnings.append(f"  {w}")
    if not result.get("ok"):
        warnings.append(
            f"  merge transaction did not complete: "
            f"{result.get('error') or '(no error returned)'}"
        )

    return formats_added, dirs_trashed, warnings


# ---------------------------------------------------------------------------
# Diff flags, confidence, bucketing
# ---------------------------------------------------------------------------
# Diff_flag → penalty against base confidence. Multiple flags compound.
DIFF_PENALTIES: dict[str, float] = {
    "titles_differ":              0.15,
    "authors_differ":             0.20,
    "huge_size_disparity":        0.10,  # >=10x ratio in same-format collision
    "same_format_different_size": 0.05,  # mild heads-up; we keep the larger file
    "same_size_different_content": 0.20,  # same size + SHA mismatch (rare, suspicious)
    "same_format_collision":      0.00,  # the common case; surfaced but not penalized
}
CONFIDENCE_FLOOR = 0.30


def compute_confidence(base: float, diff_flags: list[str]) -> float:
    """Derate base by the sum of diff_flag penalties; floor at CONFIDENCE_FLOOR."""
    penalty = sum(DIFF_PENALTIES.get(f, 0.0) for f in diff_flags)
    return max(CONFIDENCE_FLOOR, round(base - penalty, 2))


# Risky flags push a cluster out of the safe bucket even at high confidence.
# same_format_different_size is NOT risky any more — we merge by keeping the
# larger file. Only true content divergence (same size, different SHA) or
# metadata divergence (titles/authors differ, huge size disparity) push out.
RISKY_FLAGS = {
    "titles_differ", "authors_differ",
    "huge_size_disparity",
    "same_size_different_content",
}

# Formats considered "interchangeable ebook duplicates" — when a title_author
# cluster's whole format set is a subset of these, we promote it to the safe
# bucket. Logic: same normalized title + author surname overlap is already
# a strong signal; restricting the format set to common conversions (no
# audiobook, no PDF, no scanned format) eliminates the obvious false-positive
# classes ("different edition" usually shows up as PDF/audio).
SAFE_EBOOK_FORMATS = {"EPUB", "MOBI"}


def _title_author_is_safe_to_auto_merge(cluster: Cluster) -> bool:
    if cluster.tier != "title_author":
        return False
    if "authors_differ" in cluster.diff_flags:
        return False
    if "same_size_different_content" in cluster.diff_flags:
        return False
    all_fmts = {fmt for r in cluster.records for fmt, _ in r.formats}
    if not all_fmts:
        return False
    return all_fmts.issubset(SAFE_EBOOK_FORMATS)


def bucket_for(cluster: Cluster) -> str:
    """One of safe / glance / review / cross_edition / title_author."""
    if cluster.tier == "isbn_cross_edition":
        return "cross_edition"
    if cluster.tier == "title_author":
        # Promote ebook-only title+author matches into safe so they auto-merge:
        # same normalized title, author surname overlap, formats all in
        # {EPUB, MOBI}. PDF / audiobook / etc. stay in the title_author
        # bucket for manual review.
        if _title_author_is_safe_to_auto_merge(cluster):
            return "safe"
        return "title_author"
    # tier == "isbn_exact"
    has_risky = any(f in RISKY_FLAGS for f in cluster.diff_flags)
    if cluster.confidence >= 0.95 and not has_risky:
        return "safe"
    if cluster.confidence >= 0.70 and "same_size_different_content" not in cluster.diff_flags:
        return "glance"
    return "review"


def compute_diff_flags(cluster: Cluster) -> list[str]:
    """Reasons this cluster might surprise the user when auto-merged."""
    flags: list[str] = []
    recs = cluster.records

    # titles_differ: any pair of titles disagree after edition-stripped normalization
    norms = {normalize_title(r.title) for r in recs}
    if len(norms) > 1:
        flags.append("titles_differ")

    # authors_differ: surname sets disagree across members (some have an author
    # the others don't). Placeholder-only records are ignored.
    surname_sets = [author_surnames(r.authors) for r in recs]
    real_sets = [s for s in surname_sets if s]
    if real_sets and any(s != real_sets[0] for s in real_sets):
        flags.append("authors_differ")

    # Same-format collisions: group files by FORMAT, then inspect sizes.
    by_fmt: dict[str, list[tuple[BookRecord, Path, int]]] = defaultdict(list)
    for r in recs:
        for fmt, p in r.formats:
            try:
                size = p.stat().st_size if p.exists() else 0
            except OSError:
                size = 0
            by_fmt[fmt].append((r, p, size))

    collision_seen = False
    diff_size_seen = False
    huge_seen = False
    same_size_diff_hash_seen = False
    for fmt, items in by_fmt.items():
        if len(items) < 2:
            continue
        collision_seen = True
        sizes = [s for _, _, s in items if s > 0]
        if not sizes:
            continue
        if len(set(sizes)) > 1:
            diff_size_seen = True
            if max(sizes) >= 10 * max(min(sizes), 1):
                huge_seen = True
        else:
            # All same size — verify a SHA across the group to surface
            # the rare "same size, different content" case.
            hashes = set()
            for _, p, s in items:
                if s == 0:
                    continue
                h = sha256_file(p)
                if h:
                    hashes.add(h)
            if len(hashes) > 1:
                same_size_diff_hash_seen = True

    if collision_seen:
        flags.append("same_format_collision")
    if diff_size_seen:
        flags.append("same_format_different_size")
    if huge_seen:
        flags.append("huge_size_disparity")
    if same_size_diff_hash_seen:
        flags.append("same_size_different_content")

    return flags


# ---------------------------------------------------------------------------
# CSV report (with action column users edit)
# ---------------------------------------------------------------------------
REPORT_COLUMNS = [
    "bucket", "tier", "confidence", "base_confidence", "match_key", "cluster_size",
    "survivor_id", "survivor_title", "survivor_authors", "survivor_score",
    "loser_ids", "loser_titles", "all_formats", "diff_flags",
    "field_fills", "blockers", "note", "auto_mergeable", "action",
]


def write_report(clusters: list[Cluster], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(REPORT_COLUMNS)
        for c in clusters:
            s = c.survivor
            losers = c.losers
            all_fmts = sorted({fmt for r in c.records for fmt, _ in r.formats})
            # Plan once so we can preview field fills + blockers in the CSV.
            plan = plan_merge(c)
            field_preview = "; ".join(
                f"{k}=({str(v)[:30]}, from #{src})"
                for k, (v, src) in plan.field_fills.items()
            )
            w.writerow([
                c.bucket,
                c.tier, f"{c.confidence:.2f}", f"{c.base_confidence:.2f}",
                c.key, len(c.records),
                s.book_id, s.title, " & ".join(s.authors), s.population_score(),
                ";".join(str(l.book_id) for l in losers),
                " || ".join(l.title for l in losers),
                ",".join(all_fmts),
                ";".join(c.diff_flags),
                field_preview,
                " | ".join(plan.blockers),
                c.note,
                "yes" if (c.auto_mergeable and not plan.has_blockers) else "no",
                "",  # action — user fills in with "reject" or "accept"
            ])


def _apply_single_cluster(
    cluster: Cluster, library: Path, paths, args,
) -> int:
    """Apply one cluster's merge through safe_write_context + audit log + trash.
    Used by the --from-csv fast path."""
    log = AuditLog(script="fix_duplicates", library=library, paths=paths, args=vars(args))
    trash = Trash(library)
    try:
        with safe_write_context(library, backup_dir=paths.backup_dir,
                                dry_run=False, skip_check=args.skip_check):
            print(f"\nMerging cluster {cluster.key!r} "
                  f"(survivor #{cluster.survivor.book_id}, "
                  f"{len(cluster.losers)} loser(s))")
            print(f"Trash dir: {trash.root}\n")
            start = time.time()
            plan = plan_merge(cluster)
            formats_added, dirs_trashed, warnings = apply_merge(plan, library, trash)
            elapsed = time.time() - start
            print(f"Done in {elapsed:.1f}s. Added {formats_added} formats, "
                  f"trashed {dirs_trashed} loser directories.")
            if warnings:
                print(f"\n{len(warnings)} warning(s):")
                for w in warnings:
                    print(w)
            log.record(
                cluster.survivor.book_id, "merge_cluster",
                tier=cluster.tier, bucket=cluster.bucket,
                confidence=cluster.confidence, diff_flags=cluster.diff_flags,
                key=cluster.key,
                survivor_title=cluster.survivor.title,
                field_fills={k: {"value": str(v), "from_loser": src}
                             for k, (v, src) in plan.field_fills.items()},
                new_identifiers=plan.new_identifiers,
                new_tags=plan.new_tags,
                new_languages=plan.new_languages,
                loser_ids=[l.book_id for l in cluster.losers],
                loser_titles=[l.title for l in cluster.losers],
                formats_added=formats_added,
                dirs_trashed=dirs_trashed,
                warnings=warnings,
                fast_path=True,
            )
            print(f"Audit log: {log.write()}")
            print(f"\nNote: cluster removed; re-run a dry-run to refresh the "
                  f"report CSV + HTML.")
    except (CalibreWebRunningError, CalibreDesktopRunningError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except BackupError as e:
        print(f"ERROR: backup failed — refusing to write. {e}", file=sys.stderr)
        return 1
    return 0


def cluster_from_csv_row(
    csv_path: Path, match_key: str, db_path: Path, library: Path,
) -> Cluster | None:
    """Fast-path constructor: find the row in fix_duplicates_report.csv
    with this match_key, then load only its member books from the DB and
    build a minimal Cluster. Skips full discovery (no all-books scan, no
    cross-cluster SHA hashing). Used by --from-csv for single-cluster
    merges in <5s.

    Returns None if the row isn't in the CSV.
    """
    if not csv_path.exists():
        return None

    target_row: dict[str, str] | None = None
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("match_key") or "") == match_key:
                target_row = row
                break
    if target_row is None:
        return None

    try:
        survivor_id = int(target_row.get("survivor_id") or 0)
    except (TypeError, ValueError):
        return None
    loser_ids: list[int] = []
    for piece in (target_row.get("loser_ids") or "").split(";"):
        piece = piece.strip()
        if piece:
            try:
                loser_ids.append(int(piece))
            except ValueError:
                continue

    all_ids = [survivor_id, *loser_ids]
    if not all_ids:
        return None

    records = load_records(db_path, library, book_ids=all_ids)
    # Order records survivor-first then losers, so default plan_merge picks
    # the same survivor we saved (even before survivor_override kicks in).
    by_id = {r.book_id: r for r in records}
    ordered: list[BookRecord] = []
    for bid in all_ids:
        if bid in by_id:
            ordered.append(by_id[bid])

    if len(ordered) < 2:
        # Something's amiss — either books were deleted since the CSV was
        # written, or the CSV is malformed. Don't merge.
        return None

    diff_flags = [
        f.strip() for f in (target_row.get("diff_flags") or "").split(";")
        if f.strip()
    ]
    try:
        base_conf = float(target_row.get("base_confidence") or "0")
    except ValueError:
        base_conf = 0.0
    try:
        conf = float(target_row.get("confidence") or "0")
    except ValueError:
        conf = 0.0

    cluster = Cluster(
        tier=target_row.get("tier") or "unknown",
        base_confidence=base_conf,
        records=ordered,
        key=match_key,
        note=target_row.get("note") or "",
        confidence=conf,
        diff_flags=diff_flags,
        bucket=target_row.get("bucket") or "",
    )
    # Force the survivor that the CSV recorded — keeps behaviour stable
    # even if the user has added/removed metadata since the dry-run that
    # produced the CSV.
    cluster.survivor_override = survivor_id
    return cluster


def load_actions(report_path: Path) -> dict[tuple[str, str], str]:
    """Read back the action column keyed by (tier, match_key) — stable across runs.

    Accepted action values: 'reject', 'accept'. Empty / anything else
    means 'use tier default'.
    """
    if not report_path.exists():
        return {}
    actions: dict[tuple[str, str], str] = {}
    with report_path.open("r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            a = (row.get("action") or "").strip().lower()
            if a in ("reject", "accept"):
                actions[(row["tier"], row["match_key"])] = a
    return actions


# ---------------------------------------------------------------------------
# HTML review (visual side-by-side with cover thumbnails)
# ---------------------------------------------------------------------------
def _sips_thumbnail_b64(cover_path: Path, max_dim: int = 150) -> str | None:
    """Resize via macOS `sips`, return base64 data URI. None on any failure."""
    if not cover_path.exists() or cover_path.stat().st_size == 0:
        return None
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        proc = subprocess.run(
            ["sips", "-Z", str(max_dim), str(cover_path), "--out", str(tmp_path)],
            capture_output=True, timeout=10,
        )
        if proc.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
            return None
        data = tmp_path.read_bytes()
        return f"data:image/jpeg;base64,{base64.b64encode(data).decode('ascii')}"
    except (subprocess.TimeoutExpired, OSError):
        return None
    finally:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass


def _thumbnail_b64_cached(
    book_id: int, cover_path: Path, cache_dir: Path,
) -> str | None:
    """Disk-cached wrapper around _sips_thumbnail_b64.

    Cache hits skip the cover file entirely — no stat, no sips. This is
    critical when the library lives on a slow external drive: 2000+
    stat()s on a USB disk dominate a warm-cache regen. The trade-off is
    that we don't notice if the user re-edits a cover; delete
    cleanup/cache/thumbnails/<slug>/ to force a rebuild.
    """
    cache_file = cache_dir / f"{book_id}.b64"
    if cache_file.exists():
        try:
            text = cache_file.read_text(encoding="ascii").strip()
            if text:
                return text
        except OSError:
            pass
    if not cover_path.exists() or cover_path.stat().st_size == 0:
        return None
    result = _sips_thumbnail_b64(cover_path)
    if result:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(result, encoding="ascii")
        except OSError:
            pass  # cache write is best-effort
    return result


def _format_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


HTML_STYLE = """
* { box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
       margin: 0; padding: 16px 24px; color: #1d1d1f; background: #f5f5f7; }
h1 { margin: 0 0 4px; font-size: 22px; }
h2 { margin: 24px 0 12px; font-size: 16px; color: #555; border-bottom: 1px solid #d2d2d7; padding-bottom: 4px; }
header.page p { color: #555; margin: 4px 0; font-size: 14px; }
code { font-family: 'SF Mono', Consolas, monospace; background: #ebebed; padding: 1px 4px; border-radius: 3px; font-size: 12px; }
.cluster { background: white; border: 1px solid #d2d2d7; border-radius: 8px; padding: 12px 16px; margin: 12px 0; }
.cluster header { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; }
.cluster header .key { font-family: 'SF Mono', Consolas, monospace; font-size: 13px; color: #444; }
.cluster header .conf { font-size: 12px; color: #6e6e73; }
.cluster header .size { font-size: 12px; color: #6e6e73; }
.flag { display: inline-block; font-size: 11px; padding: 2px 8px; border-radius: 10px;
        font-weight: 600; color: white; }
.flag-titles_differ { background: #ff3b30; }
.flag-authors_differ { background: #ff3b30; }
.flag-huge_size_disparity { background: #af52de; }
.flag-same_format_collision { background: #c7c7cc; color: #1d1d1f; }
.records { display: flex; flex-wrap: wrap; gap: 14px; }
.record { flex: 0 1 260px; display: flex; gap: 10px; padding: 8px; border-radius: 6px;
          background: #fbfbfd; border: 1px solid #e5e5ea; cursor: pointer; }
.record:hover { border-color: #0a84ff; }
.record.survivor { background: #e8f5e9; border-color: #34c759; }
.record .isbn { font-family: 'SF Mono', Consolas, monospace; font-size: 11px;
                color: #555; margin-top: 2px; }
.record .series { font-size: 11px; color: #555; margin-top: 2px; font-style: italic; }
.record .thumb { flex: 0 0 80px; height: 120px; background: #d2d2d7; border-radius: 4px;
                 display: flex; align-items: center; justify-content: center;
                 color: #8e8e93; font-size: 10px; overflow: hidden; }
.record .thumb img { max-width: 100%; max-height: 100%; }
.record .info { flex: 1; min-width: 0; }
.record .bid { font-weight: 700; font-size: 13px; }
.record .star { color: #34c759; font-size: 13px; margin-left: 4px; }
.record .score { font-size: 11px; color: #6e6e73; margin-left: 4px; }
.record .title { font-size: 13px; line-height: 1.3; margin-top: 2px; word-break: break-word; }
.record .authors { font-size: 12px; color: #555; margin-top: 2px; word-break: break-word; }
.record .formats { font-size: 11px; color: #555; margin-top: 6px; }
.record .formats table { border-collapse: collapse; }
.record .formats td { padding: 1px 6px 1px 0; font-family: 'SF Mono', Consolas, monospace; }
.record .formats td:last-child { color: #6e6e73; }
.cluster .note { font-size: 11px; color: #6e6e73; margin-top: 10px; font-style: italic; }
.empty { color: #6e6e73; font-style: italic; padding: 16px; }
button { font-family: inherit; }
.filter-bar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap;
              margin: 10px 0 16px; padding: 10px 12px; background: white;
              border: 1px solid #d2d2d7; border-radius: 6px; font-size: 13px;
              position: sticky; top: 0; z-index: 10;
              box-shadow: 0 2px 8px rgba(0,0,0,0.04); }
.btn-filter { background: #f5f5f7; }
.btn-filter.active { background: #1d1d1f; color: white; border-color: #1d1d1f; }
.btn-pick { font-size: 10px; padding: 2px 8px; margin: 2px 0;
            background: #ffeaa7; border-color: #fdcb6e; color: #5d4413; }
.btn-pick:hover { background: #fdcb6e; }
.cluster.hidden { display: none; }
h2.hidden, p.empty.hidden { display: none; }
.merge-bar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap;
             margin: 10px 0 16px; padding: 10px 12px; background: white;
             border: 1px solid #d2d2d7; border-radius: 6px; font-size: 13px; }
.merge-bar.disabled { opacity: 0.6; }
.btn { font-size: 12px; padding: 5px 12px; border-radius: 5px;
       border: 1px solid #d2d2d7; background: white; cursor: pointer;
       color: #1d1d1f; }
.btn:hover { background: #fbfbfd; }
.btn:disabled { opacity: 0.5; cursor: not-allowed; }
.btn-merge { background: #34c759; color: white; border-color: #34c759; }
.btn-merge:hover { background: #28a745; }
.btn-batch { background: #0a84ff; color: white; border-color: #0a84ff; }
.btn-batch:hover { background: #0064d2; }
.btn-row { font-size: 11px; padding: 3px 10px; margin-left: 8px;
           vertical-align: middle; }
.btn-merge-row { font-size: 10px; padding: 2px 8px; margin-top: 6px;
                 background: #34c759; color: white; border-color: #34c759; }
.btn-merge-row:hover { background: #28a745; }
.btn-batch-primary { font-size: 13px; padding: 7px 16px; font-weight: 600; }
.cluster.merged { opacity: 0.5; }
.cluster.merged::after { content: " ✓ merged"; color: #34c759; font-weight: 600; }
.serve-banner { background: #e8f5e9; border: 1px solid #34c759; padding: 8px 14px;
                border-radius: 6px; margin-bottom: 14px; font-size: 13px; }
.serve-banner.file { background: #fff3cd; border-color: #ffc107; }
#output { position: fixed; bottom: 20px; right: 20px; max-width: 600px;
          max-height: 50vh; overflow-y: auto; background: #1d1d1f; color: #e8e8ed;
          padding: 12px 16px; border-radius: 6px; font-family: 'SF Mono', Consolas,
          monospace; font-size: 11px; white-space: pre-wrap; word-break: break-all;
          z-index: 100; display: none; box-shadow: 0 4px 16px rgba(0,0,0,0.3); }
#output.show { display: block; }
#output .close { float: right; cursor: pointer; color: #8e8e93; font-weight: 700; }
.spinner { display: inline-block; width: 12px; height: 12px;
           border: 2px solid #d2d2d7; border-top-color: #0a84ff;
           border-radius: 50%; animation: spin 0.8s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
"""


def write_html_review(
    clusters: list[Cluster], out_path: Path, library: Path, slug: str,
) -> int:
    """Generate a self-contained HTML review of all clusters with cover
    thumbnails. Returns the number of thumbnails embedded.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    h = html_lib.escape

    buckets: dict[str, list[Cluster]] = defaultdict(list)
    for c in clusters:
        buckets[c.bucket].append(c)
    flagged = [c for c in clusters if c.diff_flags]

    # Pre-plan each cluster so we can preview field fills + blockers.
    plans_by_cluster: dict[int, MergeAction] = {
        id(c): plan_merge(c) for c in clusters
    }

    # Pre-compute thumbnails up front so we can show a count.
    # Disk-cache them under cleanup/cache/thumbnails/<slug>/ keyed by cover
    # mtime — subsequent regens skip sips on every unchanged book.
    thumb_dir = Path("cleanup/cache/thumbnails") / slug
    thumb_cache: dict[int, str | None] = {}
    for c in clusters:
        for r in c.records:
            if r.book_id not in thumb_cache and r.book_dir is not None:
                cover = r.book_dir / "cover.jpg"
                thumb_cache[r.book_id] = _thumbnail_b64_cached(
                    r.book_id, cover, thumb_dir,
                )

    parts: list[str] = []
    parts.append("<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>")
    parts.append(f"<title>Duplicate clusters — {h(slug)}</title>")
    parts.append(f"<style>{HTML_STYLE}</style></head><body>")
    parts.append("<header class='page'>")
    parts.append(f"<h1>Duplicate clusters — {h(slug)}</h1>")
    parts.append(f"<p>Library: <code>{h(str(library))}</code></p>")
    parts.append(
        f"<p>{len(clusters)} clusters · "
        f"{len(buckets.get('safe', []))} safe · "
        f"{len(buckets.get('glance', []))} glance · "
        f"{len(buckets.get('review', []))} review · "
        f"{len(buckets.get('cross_edition', []))} cross_edition · "
        f"{len(buckets.get('title_author', []))} title_author · "
        f"{len(flagged)} carry diff_flags · "
        f"{sum(1 for v in thumb_cache.values() if v)} thumbnails</p>"
    )
    parts.append(
        "<p>To skip a cluster from <code>--apply</code>, set its <code>action</code> "
        "column to <code>reject</code> in <code>fix_duplicates_report.csv</code>. "
        "To force-merge a non-safe cluster (or a safe cluster that was blocked "
        "by a file-level concern), set <code>accept</code>.</p>"
    )
    parts.append("</header>")

    def render_record(r: BookRecord, is_survivor: bool) -> str:
        thumb = thumb_cache.get(r.book_id)
        if thumb:
            thumb_html = f"<img src='{thumb}' alt=''>"
        else:
            thumb_html = "no cover"
        rows = []
        for fmt, p in r.formats:
            try:
                sz = p.stat().st_size if p.exists() else 0
            except OSError:
                sz = 0
            size_str = _format_size(sz) if sz else "missing"
            rows.append(f"<tr><td>{h(fmt)}</td><td>{h(size_str)}</td></tr>")
        formats_html = (
            "<div class='formats'><table>" + "".join(rows) + "</table></div>"
            if rows else "<div class='formats'>(no formats)</div>"
        )
        # Star is rendered by JS based on current selection (auto-pick at first;
        # user can click a different record's "Make survivor" button to override).
        star_span = (
            f"<span class='star js-star'>★ survivor</span>" if is_survivor
            else "<span class='star js-star' style='display:none;'>★ survivor</span>"
        )
        make_survivor_btn = (
            f"<button class='btn btn-pick js-make-survivor' "
            f"data-make-survivor='{r.book_id}' "
            f"style='{'display:none;' if is_survivor else ''}'>"
            f"Make survivor</button>"
        )
        merge_as_btn = (
            f"<button class='btn btn-merge-row js-merge-as-survivor' "
            f"data-merge-as='{r.book_id}' disabled>"
            f"Merge (this survives)</button>"
        )
        isbn_str = r.isbn or r.raw_isbn or "—"
        isbn_html = f"<div class='isbn'>ISBN {h(isbn_str)}</div>"
        series_html = ""
        if r.series:
            if r.series_index is not None:
                # Display "Foo #3" or "Foo #3.5" (strip trailing .0 for ints).
                idx = r.series_index
                idx_str = f"{idx:g}"
                series_html = (
                    f"<div class='series'>{h(r.series)} #{h(idx_str)}</div>"
                )
            else:
                series_html = f"<div class='series'>{h(r.series)}</div>"
        return (
            f"<div class='record {'survivor' if is_survivor else 'loser'}' "
            f"data-book-id='{r.book_id}' tabindex='0'>"
            f"<div class='thumb'>{thumb_html}</div>"
            f"<div class='info'>"
            f"<span class='bid'>#{r.book_id}</span>{star_span}"
            f"<span class='score'>({r.population_score()}pt)</span>"
            f"{make_survivor_btn}"
            f"<div class='title'>{h(r.title or '(no title)')}</div>"
            f"<div class='authors'>{h(' & '.join(r.authors) or '(no authors)')}</div>"
            f"{isbn_html}{series_html}"
            f"{formats_html}"
            f"{merge_as_btn}"
            f"</div></div>"
        )

    def render_cluster(c: Cluster) -> str:
        survivor = c.survivor
        plan = plans_by_cluster[id(c)]
        flags = c.diff_flags
        flag_html = "".join(f"<span class='flag flag-{f}'>{h(f)}</span>" for f in flags)
        records_html = render_record(survivor, True) + "".join(
            render_record(r, False) for r in c.losers
        )
        # Per-cluster Merge button — enabled only when served from the
        # control panel (window.location.protocol === 'http:').
        merge_btn = (
            f"<button class='btn btn-merge btn-row' "
            f"data-merge-key='{h(c.key)}' disabled>Merge this</button>"
        )
        # Field-fill preview
        fills_html = ""
        if plan.field_fills:
            fill_lines = []
            for fname, (value, src_bid) in plan.field_fills.items():
                preview = str(value)[:120]
                if len(str(value)) > 120:
                    preview += "…"
                fill_lines.append(
                    f"<li><strong>{h(fname)}</strong> ← <code>{h(preview)}</code> "
                    f"<span style='color:#6e6e73;'>from loser #{src_bid}</span></li>"
                )
            fills_html = (
                "<div class='note' style='font-style:normal;color:#1d1d1f;'>"
                "<strong>Field fills (survivor blanks → loser values):</strong>"
                f"<ul style='margin:4px 0;padding-left:22px;font-size:11px;'>"
                f"{''.join(fill_lines)}</ul></div>"
            )
        # Blocker preview
        blockers_html = ""
        if plan.blockers:
            blocker_lines = "".join(f"<li>{h(b)}</li>" for b in plan.blockers)
            blockers_html = (
                "<div class='note' style='font-style:normal;color:#ff3b30;'>"
                f"<strong>Blockers (cluster will not auto-merge):</strong>"
                f"<ul style='margin:4px 0;padding-left:22px;font-size:11px;'>"
                f"{blocker_lines}</ul></div>"
            )
        flags_attr = ",".join(c.diff_flags)
        exact_attr = "true" if c.is_exact else "false"
        return (
            f"<div class='cluster' data-cluster-key='{h(c.key)}' "
            f"data-bucket='{h(c.bucket)}' data-exact='{exact_attr}' "
            f"data-diff-flags='{h(flags_attr)}' "
            f"data-auto-survivor='{survivor.book_id}'>"
            "<header>"
            f"<span class='key'>{h(c.key)}</span>"
            f"<span class='conf'>conf {c.confidence:.2f} "
            f"(base {c.base_confidence:.2f})</span>"
            f"<span class='size'>{len(c.records)} records · {h(c.bucket)}</span>"
            f"{flag_html}"
            f"{merge_btn}"
            "</header>"
            f"<div class='records'>{records_html}</div>"
            f"{fills_html}{blockers_html}"
            f"<p class='note'>{h(c.note)}</p>"
            "</div>"
        )

    bucket_labels = [
        ("safe",          "Safe — auto-merge candidates"),
        ("glance",        "Glance — minor diffs, confidence ≥ 0.70"),
        ("review",        "Review — significant diffs, needs human eyes"),
        ("cross_edition", "Cross-edition — same ISBN, different editions"),
        ("title_author",  "Title+author match (no ISBN)"),
    ]
    # Filter chips — at the top of the page so the user can narrow what
    # they're looking at before scrolling through 1000+ clusters.
    safe_count = len(buckets.get("safe", []))
    exact_count = sum(1 for c in clusters if c.is_exact)
    parts.append(
        "<div class='filter-bar' id='filter-bar'>"
        "<span>Show:</span>"
        f"<button class='btn btn-filter active' data-filter='all'>All ({len(clusters)})</button>"
        f"<button class='btn btn-filter' data-filter='safe'>Safe ({safe_count})</button>"
        f"<button class='btn btn-filter' data-filter='exact'>Exact ({exact_count})</button>"
        "<span style='flex:1;'></span>"
        "<span>100% confidence batch merge:</span>"
        "<button class='btn btn-batch btn-batch-primary' data-batch='5' data-exact='true' "
        "  title='Merge the next 5 isbn-exact, no-penalty clusters' disabled>"
        "Merge next 5</button>"
        "<button class='btn btn-batch' data-batch='25' data-exact='true' "
        "  title='Merge the next 25 isbn-exact, no-penalty clusters' disabled>25</button>"
        "<button class='btn btn-batch' data-batch='100' data-exact='true' "
        "  title='Merge the next 100 isbn-exact, no-penalty clusters' disabled>100</button>"
        "<span class='disabled-note' style='color:#8e8e93;font-size:11px;margin-left:8px;'>"
        "(disabled — open via <code>cleanup/serve.py</code> to enable)</span>"
        "</div>"
    )

    for bucket_key, label in bucket_labels:
        group = buckets.get(bucket_key, [])
        parts.append(
            f"<h2 data-bucket-header='{h(bucket_key)}'>"
            f"{h(label)} ({len(group)})</h2>"
        )
        if not group:
            parts.append(f"<p class='empty' data-bucket-empty='{h(bucket_key)}'>(none)</p>")
            continue
        for c in group:
            parts.append(render_cluster(c))

    # Output panel + JS — wires up Merge buttons against serve.py endpoints.
    parts.append(
        "<div id='output'>"
        "<span class='close' onclick=\"this.parentNode.classList.remove('show')\">×</span>"
        "<span id='output-body'>(no output yet)</span></div>"
        "<script>" + MERGE_JS + "</script>"
    )
    parts.append("</body></html>")
    out_path.write_text("".join(parts), encoding="utf-8")
    return sum(1 for v in thumb_cache.values() if v)


# JS injected at the end of fix_duplicates_review.html.
# When the page is served via cleanup/serve.py (HTTP origin), Merge buttons
# enable themselves and POST to /api/merge_cluster or /api/merge_batch.
# When opened as a file:// URL, buttons stay disabled with a tooltip.
MERGE_JS = r"""
(function() {
  const served = window.location.protocol === 'http:' || window.location.protocol === 'https:';
  const banner = document.createElement('div');
  banner.className = served ? 'serve-banner' : 'serve-banner file';
  banner.textContent = served
    ? '✓ Served via cleanup/serve.py — click a record to pick survivor, then "Merge (this survives)" on that card. Or use the 100% confidence batch buttons up top. Losers go to .cleanup-trash/ — recoverable.'
    : '⚠ Opened as a file. Merge buttons are disabled. Run `python3 cleanup/serve.py` and open via http://127.0.0.1:8765/ to enable.';
  const header = document.querySelector('header.page');
  if (header) header.after(banner);

  if (!served) return;

  // Enable all buttons that wait for the server.
  for (const btn of document.querySelectorAll('button[data-merge-key], button[data-batch], button[data-merge-as]')) {
    btn.disabled = false;
  }
  for (const note of document.querySelectorAll('.disabled-note')) {
    note.style.display = 'none';
  }

  // Per-cluster survivor override (clusterKey -> bookId chosen by user).
  // If not present, the merge endpoint uses the auto-picked survivor.
  const survivorOverrides = {};

  // ---- Cross-reload memory of already-merged clusters ----
  // The single-cluster merge endpoint intentionally doesn't regenerate
  // this 33MB HTML page (it would take 4 min per click). So when the
  // user reloads the tab, every cluster they merged is back in the DOM.
  // We persist the merged keys in localStorage, scoped to the page URL
  // (i.e. per library report), and hide matching cards on load.
  //
  // The list naturally becomes irrelevant once a real dry-run regenerates
  // the HTML with a new cluster set — stale keys just won't match any
  // card. There's also a "Show merged" toggle in the filter bar in case
  // the user wants to see what they hid.
  const STORE_KEY = 'fixDup.merged:' + window.location.pathname;
  function loadMergedSet() {
    try { return new Set(JSON.parse(localStorage.getItem(STORE_KEY) || '[]')); }
    catch (e) { return new Set(); }
  }
  function saveMergedSet(s) {
    try { localStorage.setItem(STORE_KEY, JSON.stringify([...s])); }
    catch (e) { /* quota, ignore */ }
  }
  const mergedKeys = loadMergedSet();
  function markCardMerged(card) {
    if (!card) return;
    card.classList.add('merged');
    if (!showMergedToggle.checked) card.style.display = 'none';
  }
  function rememberMerged(key, card) {
    if (key) {
      mergedKeys.add(key);
      saveMergedSet(mergedKeys);
    }
    markCardMerged(card);
  }

  // Insert a "Show merged" toggle into the filter bar so the user can
  // peek back at what they've hidden, and a "Clear" button to forget.
  const filterBar = document.getElementById('filter-bar');
  const toggleWrap = document.createElement('span');
  toggleWrap.style.cssText = 'margin-left:12px;font-size:12px;color:#444;';
  toggleWrap.innerHTML =
    "<label style='cursor:pointer;'><input type='checkbox' id='show-merged'> show merged</label>"
    + " <button class='btn' id='clear-merged' style='font-size:11px;padding:2px 8px;'>clear ("
    + mergedKeys.size + ")</button>";
  if (filterBar) filterBar.appendChild(toggleWrap);
  const showMergedToggle = document.getElementById('show-merged');
  const clearMergedBtn = document.getElementById('clear-merged');
  showMergedToggle.addEventListener('change', () => {
    for (const card of document.querySelectorAll('.cluster.merged')) {
      card.style.display = showMergedToggle.checked ? '' : 'none';
    }
  });
  clearMergedBtn.addEventListener('click', () => {
    mergedKeys.clear();
    saveMergedSet(mergedKeys);
    for (const card of document.querySelectorAll('.cluster.merged')) {
      card.classList.remove('merged');
      card.style.display = '';
    }
    clearMergedBtn.textContent = 'clear (0)';
  });

  // Apply remembered hides on first paint.
  for (const card of document.querySelectorAll('.cluster')) {
    if (mergedKeys.has(card.dataset.clusterKey)) {
      markCardMerged(card);
    }
  }

  const output = document.getElementById('output');
  const outputBody = document.getElementById('output-body');
  function showOutput(text) {
    outputBody.textContent = text;
    output.classList.add('show');
  }
  async function postJSON(url, body) {
    const res = await fetch(url, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body || {}),
    });
    return await res.json();
  }
  function spinnerOn(btn) {
    btn.disabled = true;
    const sp = document.createElement('span');
    sp.className = 'spinner';
    sp.style.marginLeft = '6px';
    btn.appendChild(sp);
    return sp;
  }
  function spinnerOff(btn, sp) {
    btn.disabled = false;
    if (sp && sp.parentNode) sp.remove();
  }
  function fmtResult(data) {
    const lines = [
      '$ ' + (data.command || ''),
      '[exit ' + data.exit_code + ' · ' + data.elapsed_s + 's]',
      '',
    ];
    if (data.stdout) lines.push('--- stdout ---', data.stdout);
    if (data.stderr) lines.push('', '--- stderr ---', data.stderr);
    if (data.error)  lines.push('ERROR: ' + data.error);
    return lines.join('\n');
  }
  // Server tells us the cluster key is no longer in the CSV — usually
  // because the page is stale and the cluster was already merged.
  function isClusterAlreadyMerged(data) {
    const s = (data.stderr || '') + (data.stdout || '');
    return /not found in .*fix_duplicates_report\.csv/i.test(s);
  }

  // ---- setSurvivor: pick a record as survivor (visual + override state) ----
  function setSurvivor(card, newSurvivorId) {
    if (!card) return;
    survivorOverrides[card.dataset.clusterKey] = newSurvivorId;
    for (const rec of card.querySelectorAll('.record')) {
      const bid = parseInt(rec.dataset.bookId, 10);
      const isSurvivor = bid === newSurvivorId;
      rec.classList.toggle('survivor', isSurvivor);
      rec.classList.toggle('loser', !isSurvivor);
      const star = rec.querySelector('.js-star');
      if (star) star.style.display = isSurvivor ? '' : 'none';
      const makeBtn = rec.querySelector('.js-make-survivor');
      if (makeBtn) makeBtn.style.display = isSurvivor ? 'none' : '';
    }
  }

  // ---- Make survivor button (legacy: pick only, no merge) ----
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('button.js-make-survivor');
    if (!btn) return;
    const card = btn.closest('.cluster');
    setSurvivor(card, parseInt(btn.dataset.makeSurvivor, 10));
  });

  // ---- Click anywhere on a record card to pick it as survivor ----
  document.addEventListener('click', (e) => {
    // Ignore clicks that originated on a button — those have their own handlers.
    if (e.target.closest('button')) return;
    const rec = e.target.closest('.record');
    if (!rec) return;
    const card = rec.closest('.cluster');
    setSurvivor(card, parseInt(rec.dataset.bookId, 10));
  });

  // ---- Filter chips: All / Safe / Exact ----
  function applyFilter(filter) {
    const all = filter === 'all';
    for (const card of document.querySelectorAll('.cluster')) {
      let visible = all;
      if (!visible && filter === 'safe') {
        visible = card.dataset.bucket === 'safe';
      } else if (!visible && filter === 'exact') {
        visible = card.dataset.exact === 'true';
      }
      card.classList.toggle('hidden', !visible);
    }
    // Hide section headers that have no visible clusters under them.
    for (const h2 of document.querySelectorAll('h2[data-bucket-header]')) {
      const bk = h2.dataset.bucketHeader;
      let visibleCount = 0;
      // Walk forward until next h2 to count visible clusters under this header.
      let n = h2.nextElementSibling;
      while (n && n.tagName !== 'H2') {
        if (n.classList && n.classList.contains('cluster') && !n.classList.contains('hidden')) {
          visibleCount++;
        }
        n = n.nextElementSibling;
      }
      h2.classList.toggle('hidden', visibleCount === 0);
      const empty = document.querySelector(`p.empty[data-bucket-empty='${bk}']`);
      if (empty) empty.classList.toggle('hidden', filter !== 'all');
    }
  }
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('button.btn-filter');
    if (!btn) return;
    for (const b of document.querySelectorAll('button.btn-filter')) {
      b.classList.toggle('active', b === btn);
    }
    applyFilter(btn.dataset.filter);
  });

  // ---- Per-cluster Merge (header button — uses current survivor pick) ----
  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('button[data-merge-key]');
    if (!btn) return;
    const card = btn.closest('.cluster');
    const key = btn.dataset.mergeKey;
    const survivorId = survivorOverrides[key];
    const autoSurvivor = card ? card.dataset.autoSurvivor : null;
    const finalSurvivor = survivorId || autoSurvivor;
    const sp = spinnerOn(btn);
    showOutput('Merging cluster ' + key + ' (survivor #' + finalSurvivor + ')...');
    try {
      const body = {key};
      if (survivorId) body.survivor_id = survivorId;
      const data = await postJSON('/api/merge_cluster', body);
      if (data.exit_code !== 0 && isClusterAlreadyMerged(data)) {
        showOutput(
          'This cluster ' + key + ' is no longer in the report — it was already '
          + 'merged in a previous run.\\n\\nReload the page (Cmd-Shift-R) to see '
          + 'the current state.'
        );
        rememberMerged(key, card);
      } else {
        showOutput(fmtResult(data));
        if (data.exit_code === 0) rememberMerged(key, card);
      }
      clearMergedBtn.textContent = 'clear (' + mergedKeys.size + ')';
    } catch (err) {
      showOutput('Network error: ' + err.message);
    } finally {
      spinnerOff(btn, sp);
    }
  });

  // ---- Per-record Merge: pick this record as survivor + merge in one click ----
  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('button[data-merge-as]');
    if (!btn) return;
    const card = btn.closest('.cluster');
    if (!card) return;
    const bookId = parseInt(btn.dataset.mergeAs, 10);
    const key = card.dataset.clusterKey;
    setSurvivor(card, bookId);
    const sp = spinnerOn(btn);
    showOutput('Merging cluster ' + key + ' (survivor #' + bookId + ')...');
    try {
      const data = await postJSON('/api/merge_cluster', {key, survivor_id: bookId});
      if (data.exit_code !== 0 && isClusterAlreadyMerged(data)) {
        showOutput(
          'This cluster ' + key + ' is no longer in the report — it was already '
          + 'merged in a previous run.\\n\\nReload the page (Cmd-Shift-R) to see '
          + 'the current state.'
        );
        rememberMerged(key, card);
      } else {
        showOutput(fmtResult(data));
        if (data.exit_code === 0) rememberMerged(key, card);
      }
      clearMergedBtn.textContent = 'clear (' + mergedKeys.size + ')';
    } catch (err) {
      showOutput('Network error: ' + err.message);
    } finally {
      spinnerOff(btn, sp);
    }
  });

  // ---- Batch Merge ----
  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('button[data-batch]');
    if (!btn) return;
    const n = parseInt(btn.dataset.batch, 10);
    const exactOnly = btn.dataset.exact === 'true';
    const what = exactOnly ? 'exact' : 'safe';
    const sp = spinnerOn(btn);
    showOutput('Merging next ' + n + ' ' + what + ' clusters... '
               + '(first batch may take 2–3 min while the SHA cache warms; '
               + 'subsequent batches are seconds)');
    try {
      const data = await postJSON('/api/merge_batch', {
        bucket: 'safe', limit: n, exact_only: exactOnly,
      });
      showOutput(fmtResult(data));
      if (data.exit_code === 0) setTimeout(() => location.reload(), 1500);
    } catch (err) {
      showOutput('Network error: ' + err.message);
    } finally {
      spinnerOff(btn, sp);
    }
  });
})();
"""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(
        description="Cluster duplicate book records and merge them into one record per book."
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--apply", action="store_true",
                        help="Actually merge auto-mergeable clusters. Default is dry-run.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Apply at most N auto-merge clusters (still reports all).")
    parser.add_argument("--skip-check", action="store_true")
    parser.add_argument("--report", default=None,
                        help="Report CSV path "
                             "(default: cleanup/reports/<slug>/fix_duplicates_report.csv)")
    parser.add_argument("--html", default=None,
                        help="HTML review path "
                             "(default: cleanup/reports/<slug>/fix_duplicates_review.html)")
    parser.add_argument("--no-html", action="store_true",
                        help="Skip HTML review generation (saves a few seconds when "
                             "sips-thumbnailing every cover).")
    parser.add_argument("--only-cluster", default=None,
                        help="Apply only the cluster with this match_key (typically "
                             "an ISBN-13 or a normalized title). Implies --apply and "
                             "is permissive: merges the cluster even if it would "
                             "normally be in a non-safe bucket.")
    parser.add_argument("--survivor-id", type=int, default=None,
                        help="With --only-cluster, override the auto-picked survivor "
                             "with the book_id given here. Must be a member of the "
                             "named cluster. Without --only-cluster this flag is ignored.")
    parser.add_argument("--bucket", default=None,
                        choices=["safe", "glance", "review", "cross_edition", "title_author"],
                        help="With --apply, restrict the work set to clusters in this "
                             "bucket. Combine with --limit to batch-merge N at a time.")
    parser.add_argument("--exact-only", action="store_true",
                        help="With --bucket (typically 'safe'), further restrict to "
                             "'exact' clusters: no titles/authors divergence and no "
                             "file-size or content divergence among same-format files. "
                             "Use for confident bulk-merging of obvious duplicates.")
    parser.add_argument("--from-csv", action="store_true",
                        help="Fast path for single-cluster merges. With --only-cluster, "
                             "skip full cluster discovery and pull the cluster's member "
                             "books straight from fix_duplicates_report.csv. Brings "
                             "per-click merge time from ~30s+ down to <5s. CSV must "
                             "exist from a prior dry-run.")
    args = parser.parse_args()

    library = Path(args.library)
    db_path = library / "metadata.db"
    # --only-cluster implies --apply; pointless to dry-run a single targeted merge.
    if args.only_cluster:
        args.apply = True
    dry_run = not args.apply

    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1

    paths = get_paths(library)
    report_path = Path(args.report) if args.report else paths.report("fix_duplicates_report.csv")
    html_path = Path(args.html) if args.html else paths.report("fix_duplicates_review.html")

    if args.apply:
        try:
            find_calibre_debug()  # verify availability up front
        except FileNotFoundError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1

    print(f"library:   {library}  (slug: {paths.slug})")
    print(f"report:    {report_path}")
    if not args.no_html:
        print(f"html:      {html_path}")
    print(f"backups:   {paths.backup_dir}")
    print(f"mode:      {'DRY RUN' if dry_run else 'LIVE WRITE'}")
    print()

    # ---- Fast path: --from-csv + --only-cluster ----
    # Skip whole-library discovery; pull just the cluster's members from the CSV.
    if args.from_csv:
        if not args.only_cluster:
            print("ERROR: --from-csv requires --only-cluster",
                  file=sys.stderr)
            return 1
        if dry_run:
            print("ERROR: --from-csv has no point in dry-run; it's the "
                  "single-cluster apply fast path", file=sys.stderr)
            return 1
        print(f"Fast path: loading cluster {args.only_cluster!r} from CSV...")
        cluster = cluster_from_csv_row(
            report_path, args.only_cluster, db_path, library,
        )
        if cluster is None:
            print(f"ERROR: cluster {args.only_cluster!r} not found in {report_path} "
                  f"(or the CSV is missing/corrupt). Re-run a dry-run first.",
                  file=sys.stderr)
            return 1
        if args.survivor_id is not None:
            if not any(r.book_id == args.survivor_id for r in cluster.records):
                print(f"ERROR: book #{args.survivor_id} is not a member of "
                      f"cluster {cluster.key!r}. Members: "
                      f"{[r.book_id for r in cluster.records]}", file=sys.stderr)
                return 1
            cluster.survivor_override = args.survivor_id
        print(f"Cluster loaded ({len(cluster.records)} records, "
              f"bucket={cluster.bucket}, survivor=#{cluster.survivor.book_id}).")
        return _apply_single_cluster(cluster, library, paths, args)

    print("Loading book records...")
    records = load_records(db_path, library)
    print(f"Loaded {len(records)} records.\n")

    print("Building duplicate clusters...")
    clusters = build_clusters(records)
    by_bucket = Counter(c.bucket for c in clusters)
    by_tier = Counter(c.tier for c in clusters)

    affected_records = sum(len(c.records) for c in clusters)
    safe = [c for c in clusters if c.bucket == "safe"]
    glance = [c for c in clusters if c.bucket == "glance"]
    review = [c for c in clusters if c.bucket == "review"]
    cross = [c for c in clusters if c.bucket == "cross_edition"]
    titleauth = [c for c in clusters if c.bucket == "title_author"]

    print(f"Found {len(clusters)} duplicate clusters covering {affected_records} records.\n")
    print("Bucket breakdown (sectioned by how much eyeballing they need):")
    for label, group in [
        ("safe (auto-merge candidates)", safe),
        ("glance (minor diffs, conf >= 0.70)", glance),
        ("review (significant diffs)", review),
        ("cross_edition", cross),
        ("title_author (no ISBN)", titleauth),
    ]:
        if group:
            recs = sum(len(c.records) for c in group)
            print(f"  {label:<38s} {len(group):>4d} clusters / {recs} records")
    print()

    flag_counts: Counter[str] = Counter()
    flagged_clusters = 0
    for c in clusters:
        if c.diff_flags:
            flagged_clusters += 1
            for fl in c.diff_flags:
                flag_counts[fl] += 1
    if flagged_clusters:
        print(f"Diff_flags across clusters:")
        for fl, n in flag_counts.most_common():
            print(f"  {fl:<28s} {n}")
        print()

    auto = safe  # alias for the rest of the function
    review_all = glance + review + cross + titleauth
    auto_records = sum(len(c.records) for c in auto)

    if auto:
        print("Sample safe-bucket clusters (will auto-merge with --apply):")
        for c in auto[:5]:
            s = c.survivor
            losers = c.losers
            all_fmts = sorted({fmt for r in c.records for fmt, _ in r.formats})
            print(f"  ISBN {c.key} → survivor #{s.book_id} ({s.population_score()}pt) "
                  f"conf={c.confidence:.2f}, losers: {[l.book_id for l in losers]}")
            print(f"     title:   {s.title[:70]}")
            print(f"     formats: {all_fmts}")
        if len(auto) > 5:
            print(f"  ... and {len(auto) - 5} more")
        print()

    review = review_all  # rebind for the rest of main()
    if review:
        print("Sample non-safe clusters (need --apply with action='accept'):")
        for c in review[:5]:
            s = c.survivor
            losers = c.losers
            print(f"  [{c.tier}] key={c.key[:40]} → survivor #{s.book_id}, "
                  f"losers: {[l.book_id for l in losers]}")
            print(f"     {s.title[:70]}")
            for l in losers:
                print(f"     vs #{l.book_id}: {l.title[:70]}")
        if len(review) > 5:
            print(f"  ... and {len(review) - 5} more")
        print()

    write_report(clusters, report_path)
    print(f"CSV report:  {report_path}")
    if not args.no_html:
        print("Generating HTML review (sips thumbnailing covers)...")
        n_thumbs = write_html_review(clusters, html_path, library, paths.slug)
        print(f"HTML review: {html_path}  ({n_thumbs} cover thumbnails embedded)")
    print()

    # Action overrides from the CSV (set by user between dry-run and --apply).
    actions = load_actions(report_path) if report_path.exists() else {}
    rejected = [c for c in clusters if actions.get((c.tier, c.key)) == "reject"]
    forced = [c for c in clusters if actions.get((c.tier, c.key)) == "accept"
              and not c.auto_mergeable]
    if actions:
        print(f"Action overrides loaded from CSV: {len(rejected)} reject, {len(forced)} accept.")
        print()

    if dry_run:
        print("Dry run. Re-run with --apply to merge auto-mergeable clusters.")
        if review:
            print(f"Review-only clusters ({len(review)}) are reported but never auto-merged;")
            print(f"open the HTML to scan them, then set action='accept' in the CSV for")
            print(f"any you want to force-merge.")
        if not args.no_html:
            print(f"Open the HTML review to eyeball clusters with diff_flags:")
            print(f"  open {html_path}")
        return 0

    # Build the work list for --apply, honoring action overrides:
    #   - bucket == 'safe' AND no blockers AND action != 'reject' → merge
    #   - any cluster + action == 'accept' → merge (even with blockers)
    # --only-cluster KEY overrides everything: merges that one cluster.
    # --bucket BUCKET restricts the work set to that bucket only.
    to_merge: list[Cluster] = []
    blocked_safe: list[tuple[Cluster, list[str]]] = []

    if args.only_cluster:
        matches = [c for c in clusters if c.key == args.only_cluster]
        if not matches:
            print(f"ERROR: no cluster found with match_key {args.only_cluster!r}",
                  file=sys.stderr)
            return 1
        for c in matches:
            # Optional survivor override — user clicked a specific record as
            # survivor in the review HTML.
            if args.survivor_id is not None:
                if not any(r.book_id == args.survivor_id for r in c.records):
                    print(f"ERROR: book #{args.survivor_id} is not a member of "
                          f"cluster {c.key!r}. Cluster members: "
                          f"{[r.book_id for r in c.records]}", file=sys.stderr)
                    return 1
                c.survivor_override = args.survivor_id
                print(f"NOTE: survivor overridden to #{args.survivor_id} "
                      f"(auto-pick would have been #{c.survivor.book_id}).")
            to_merge.append(c)
    else:
        for c in clusters:
            if args.bucket and c.bucket != args.bucket:
                continue
            if args.exact_only and not c.is_exact:
                continue
            action = actions.get((c.tier, c.key), "")
            if action == "reject":
                continue
            plan = plan_merge(c)
            if action == "accept":
                to_merge.append(c)
                continue
            if c.auto_mergeable:
                if plan.has_blockers:
                    blocked_safe.append((c, plan.blockers))
                    continue
                to_merge.append(c)

    if blocked_safe:
        print(f"\n{len(blocked_safe)} safe-bucket cluster(s) were blocked from auto-merge")
        print("due to file-level concerns. Review and set action='accept' in the CSV to")
        print("force-merge any of these:")
        for c, blockers in blocked_safe[:10]:
            print(f"  #{c.survivor.book_id} {c.key}: {blockers[0]}")
        if len(blocked_safe) > 10:
            print(f"  ... and {len(blocked_safe) - 10} more")
        print()

    if not to_merge:
        print("Nothing to merge after applying action overrides + blocker filter.")
        return 0

    work = to_merge[: args.limit] if args.limit else to_merge
    log = AuditLog(script="fix_duplicates", library=library, paths=paths, args=vars(args))
    trash = Trash(library)
    try:
        with safe_write_context(library, backup_dir=paths.backup_dir,
                                dry_run=False, skip_check=args.skip_check):
            print(f"\nMerging {len(work)} cluster(s)...")
            print(f"Trash dir: {trash.root}\n")
            start = time.time()
            merged_clusters = 0
            total_formats_added = 0
            total_dirs_trashed = 0
            all_warnings: list[str] = []

            for i, c in enumerate(work, 1):
                action = plan_merge(c)
                formats_added, dirs_trashed, warnings = apply_merge(action, library, trash)
                merged_clusters += 1
                total_formats_added += formats_added
                total_dirs_trashed += dirs_trashed
                log.record(
                    c.survivor.book_id, "merge_cluster",
                    tier=c.tier, bucket=c.bucket,
                    confidence=c.confidence, diff_flags=c.diff_flags,
                    key=c.key,
                    survivor_title=c.survivor.title,
                    field_fills={k: {"value": str(v), "from_loser": src}
                                 for k, (v, src) in action.field_fills.items()},
                    new_identifiers=action.new_identifiers,
                    new_tags=action.new_tags,
                    new_languages=action.new_languages,
                    loser_ids=[l.book_id for l in c.losers],
                    loser_titles=[l.title for l in c.losers],
                    formats_added=formats_added,
                    dirs_trashed=dirs_trashed,
                    warnings=warnings,
                )
                for w in warnings:
                    all_warnings.append(f"cluster {c.key}: {w}")
                if i % 5 == 0 or i == len(work):
                    elapsed = time.time() - start
                    rate = i / elapsed if elapsed > 0 else 0
                    eta = (len(work) - i) / rate if rate > 0 else 0
                    print(f"  [{i}/{len(work)}] formats added={total_formats_added} "
                          f"dirs trashed={total_dirs_trashed} "
                          f"({rate:.2f}/s, ETA {eta:.0f}s)")

            elapsed = time.time() - start
            print(f"\nDone. Merged {merged_clusters} clusters, added {total_formats_added} "
                  f"new formats, trashed {total_dirs_trashed} loser directories in "
                  f"{elapsed:.0f}s.")
            print(f"Trash now contains the loser book files — review at:")
            print(f"  {trash.root}")
            print(f"  manifest: {trash.manifest_path}")
            print(f"Empty the trash with `python3 cleanup/trash.py empty` once you're "
                  f"satisfied with the merges.")
            if all_warnings:
                print(f"\n{len(all_warnings)} warning(s):")
                for w in all_warnings[:30]:
                    print(w)
                if len(all_warnings) > 30:
                    print(f"  ... and {len(all_warnings) - 30} more")
            print(f"Audit log: {log.write()}")

            # Refresh the report against the post-merge DB so the CSV/HTML
            # don't list the losers we just removed. Without this, the
            # dashboard's next render shows zombie entries until the user
            # runs a separate dry-run.
            if merged_clusters > 0:
                print(f"\nRefreshing report against post-merge DB...")
                fresh_records = load_records(db_path, library)
                fresh_clusters = build_clusters(fresh_records)
                write_report(fresh_clusters, report_path)
                print(f"  CSV refreshed: {report_path} "
                      f"({len(fresh_clusters)} clusters remain)")
                if not args.no_html:
                    n_thumbs = write_html_review(
                        fresh_clusters, html_path, library, paths.slug,
                    )
                    print(f"  HTML refreshed: {html_path} ({n_thumbs} thumbs)")
    except (CalibreWebRunningError, CalibreDesktopRunningError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except BackupError as e:
        print(f"ERROR: backup failed — refusing to write. {e}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
