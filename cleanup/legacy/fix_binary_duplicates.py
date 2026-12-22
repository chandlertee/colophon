#!/usr/bin/env python3
"""
fix_binary_duplicates.py — Find binary-identical format files across books.

fix_duplicates clusters by metadata (ISBN, title+author). This script
catches the residual case where the same file content lives under
multiple book records, regardless of metadata: e.g. the same EPUB
imported twice with different filenames and dissimilar titles. Those
slip past metadata-only clustering.

Detection:
  1. Enumerate every (book_id, format, file_path) in the library.
  2. Pre-filter by (format, size) — files of different sizes can't be
     binary-identical, so anything with a unique (format, size) is
     skipped before hashing.
  3. SHA-256 the survivors.
  4. Files sharing a hash form a binary-identical cluster of book
     records (records that own at least one identical file).

Merge plan (--apply):
  Same as fix_duplicates — pick a survivor by field-population score,
  add_format any non-duplicate loser formats to the survivor (larger
  file wins on same-format collisions), then calibredb remove the
  losers. Identifiers from losers are merged into the survivor for
  any types the survivor doesn't already carry.

WARNING: binary clusters can pair records with wildly different
metadata. The script always emits a CSV with diff_flags
(titles_differ, authors_differ, isbns_differ); --apply only commits
clusters with action='accept'. There is no auto-apply tier — every
binary cluster needs human eyes before commit.

Usage:
    python3 cleanup/fix_binary_duplicates.py --library "$LIB"
    python3 cleanup/fix_binary_duplicates.py --library "$LIB" --apply
"""
from __future__ import annotations

import argparse
import codecs
import csv
import hashlib
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.safety import safe_write_context, CalibreWebRunningError, BackupError
from lib.calibredb import CalibreDB, find_calibredb
from lib.paths import get_paths
from lib.audit_log import AuditLog
from lib.trash import Trash


DEFAULT_LIBRARY = "/path/to/Calibre Library"

AUTHOR_PLACEHOLDERS = {"unknown", "anonymous", "n/a", ""}
HASH_CHUNK = 1024 * 1024  # 1 MB chunks


@dataclass
class BookInfo:
    book_id: int
    title: str
    authors: list[str]
    isbn: str | None
    has_cover: bool
    has_description: bool
    identifiers: dict[str, str]
    book_dir: Path | None
    formats: list[tuple[str, Path]]  # (FORMAT, path)

    def population_score(self) -> int:
        score = 0
        if self.has_cover:
            score += 1
        if self.isbn:
            score += 1
        if any(a.strip().lower() not in AUTHOR_PLACEHOLDERS for a in self.authors):
            score += 1
        if self.has_description:
            score += 1
        score += len(self.identifiers)
        return score


@dataclass
class BinaryCluster:
    hash: str
    size: int
    members: list[tuple[BookInfo, str, Path]] = field(default_factory=list)
    # (book, format, path) — note the SAME book may appear once per
    # duplicated file (rare edge case).

    @property
    def unique_books(self) -> list[BookInfo]:
        seen: set[int] = set()
        out: list[BookInfo] = []
        for b, _, _ in self.members:
            if b.book_id not in seen:
                seen.add(b.book_id)
                out.append(b)
        return out

    @property
    def survivor(self) -> BookInfo:
        return max(self.unique_books, key=lambda b: (b.population_score(), -b.book_id))

    @property
    def losers(self) -> list[BookInfo]:
        s = self.survivor
        return [b for b in self.unique_books if b.book_id != s.book_id]


# ---------------------------------------------------------------------------
# Data load
# ---------------------------------------------------------------------------
def load_books(db_path: Path, library: Path) -> dict[int, BookInfo]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    rows = conn.execute("""
        SELECT b.id, b.title, b.path, b.has_cover,
            (SELECT GROUP_CONCAT(a.name, '|||')
             FROM books_authors_link bal JOIN authors a ON a.id = bal.author
             WHERE bal.book = b.id) AS authors,
            (SELECT length(c.text) FROM comments c WHERE c.book = b.id) AS desc_len
        FROM books b
    """).fetchall()

    idents_per_book: dict[int, dict[str, str]] = defaultdict(dict)
    for r in conn.execute("SELECT book, type, val FROM identifiers"):
        idents_per_book[r["book"]][r["type"]] = r["val"]

    data_per_book: dict[int, list[tuple[str, str]]] = defaultdict(list)
    for r in conn.execute("SELECT book, format, name FROM data"):
        data_per_book[r["book"]].append((r["format"], r["name"] or ""))

    out: dict[int, BookInfo] = {}
    for row in rows:
        bid = row["id"]
        authors = (row["authors"] or "").split("|||") if row["authors"] else []
        authors = [a.strip() for a in authors if a.strip()]
        ids = dict(idents_per_book.get(bid, {}))

        book_dir = library / row["path"] if row["path"] else None
        formats: list[tuple[str, Path]] = []
        for fmt, name in data_per_book.get(bid, []):
            if not name or not book_dir:
                continue
            fp = book_dir / f"{name}.{fmt.lower()}"
            formats.append((fmt.upper(), fp))

        out[bid] = BookInfo(
            book_id=bid,
            title=row["title"] or "",
            authors=authors,
            isbn=ids.get("isbn"),
            has_cover=bool(row["has_cover"]),
            has_description=bool(row["desc_len"] and row["desc_len"] > 0),
            identifiers=ids,
            book_dir=book_dir,
            formats=formats,
        )

    conn.close()
    return out


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------
def sha256_file(path: Path) -> str | None:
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
    return h.hexdigest()


def build_clusters(books: dict[int, BookInfo]) -> list[BinaryCluster]:
    """Two passes: pre-filter by (format, size), then SHA-256 the survivors."""
    # Pass 1: bucket files by (format, size). Anything with a unique
    # (format, size) can't be binary-identical to another file.
    by_size: dict[tuple[str, int], list[tuple[BookInfo, str, Path]]] = defaultdict(list)
    for book in books.values():
        for fmt, p in book.formats:
            try:
                size = p.stat().st_size
            except OSError:
                continue
            if size == 0:
                continue
            by_size[(fmt, size)].append((book, fmt, p))

    candidates = [g for g in by_size.values() if len(g) >= 2]
    total_to_hash = sum(len(g) for g in candidates)
    print(f"Size pre-filter: {sum(1 for g in by_size.values() if len(g) == 1)} unique, "
          f"{total_to_hash} files to hash across {len(candidates)} collision groups.")

    # Pass 2: hash everything in collision groups.
    by_hash: dict[str, list[tuple[BookInfo, str, Path]]] = defaultdict(list)
    sizes_by_hash: dict[str, int] = {}
    hashed = 0
    start = time.time()
    for group in candidates:
        for book, fmt, p in group:
            digest = sha256_file(p)
            if digest is None:
                continue
            by_hash[digest].append((book, fmt, p))
            sizes_by_hash[digest] = p.stat().st_size
            hashed += 1
            if hashed % 100 == 0:
                elapsed = time.time() - start
                rate = hashed / elapsed if elapsed > 0 else 0
                eta = (total_to_hash - hashed) / rate if rate > 0 else 0
                print(f"  hashed {hashed}/{total_to_hash} ({rate:.0f}/s, ETA {eta:.0f}s)")

    elapsed = time.time() - start
    print(f"Hashing done in {elapsed:.0f}s.\n")

    clusters: list[BinaryCluster] = []
    for digest, members in by_hash.items():
        # Distinct book ids only — a cluster of 1 book that happens to
        # have two binary-identical files under it is not a dedup target.
        distinct_bids = {b.book_id for b, _, _ in members}
        if len(distinct_bids) < 2:
            continue
        clusters.append(BinaryCluster(
            hash=digest, size=sizes_by_hash[digest], members=members,
        ))

    # Sort by member count desc, then size desc (big clusters first).
    clusters.sort(key=lambda c: (-len(c.unique_books), -c.size))
    return clusters


# ---------------------------------------------------------------------------
# Diff flags + report
# ---------------------------------------------------------------------------
def compute_diff_flags(cluster: BinaryCluster) -> list[str]:
    flags: list[str] = []
    books = cluster.unique_books
    titles = {b.title.strip().lower() for b in books if b.title}
    if len(titles) > 1:
        flags.append("titles_differ")
    surname_sets = [
        {a.strip().split()[-1].lower() for a in b.authors
         if a.strip() and a.strip().lower() not in AUTHOR_PLACEHOLDERS and a.strip().split()}
        for b in books
    ]
    real_sets = [s for s in surname_sets if s]
    if real_sets and any(s != real_sets[0] for s in real_sets):
        flags.append("authors_differ")
    isbns = {b.isbn for b in books if b.isbn}
    if len(isbns) > 1:
        flags.append("isbns_differ")
    return flags


REPORT_COLUMNS = [
    "hash", "size", "member_count",
    "survivor_id", "survivor_title", "survivor_authors", "survivor_isbn", "survivor_score",
    "loser_ids", "loser_titles", "loser_authors", "loser_isbns",
    "shared_format", "diff_flags", "action",
]


def write_report(clusters: list[BinaryCluster], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(REPORT_COLUMNS)
        for c in clusters:
            s = c.survivor
            losers = c.losers
            shared_fmt = c.members[0][1] if c.members else ""
            w.writerow([
                c.hash[:16] + "…", c.size, len(c.unique_books),
                s.book_id, s.title, " & ".join(s.authors), s.isbn or "", s.population_score(),
                ";".join(str(l.book_id) for l in losers),
                " || ".join(l.title for l in losers),
                " || ".join(" & ".join(l.authors) for l in losers),
                ";".join(l.isbn or "" for l in losers),
                shared_fmt,
                ";".join(compute_diff_flags(c)),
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


def load_actions(report_path: Path) -> dict[str, str]:
    """hash-prefix -> 'accept'/'reject' from the CSV action column."""
    if not report_path.exists():
        return {}
    actions: dict[str, str] = {}
    enc = detect_encoding(report_path)
    with report_path.open("r", encoding=enc, newline="") as f:
        for row in csv.DictReader(f):
            a = (row.get("action") or "").strip().lower()
            if a in ("reject", "accept"):
                actions[row["hash"]] = a
    return actions


# ---------------------------------------------------------------------------
# Merge — recoverable-by-default: loser dirs → trash, survivor files unchanged
# ---------------------------------------------------------------------------
def apply_merge(
    cluster: BinaryCluster, db: CalibreDB, trash: Trash,
) -> tuple[int, int, list[str]]:
    """Merge one binary-identical cluster.

    Returns (formats_added, dirs_trashed, warnings).

    Same rules as fix_duplicates: different-format files get add_format'd
    to survivor; loser book directories all go to trash; survivor's files
    are never touched. Identifiers from losers union into survivor.
    """
    survivor = cluster.survivor
    warnings: list[str] = []
    formats_added = 0
    dirs_trashed = 0

    # Add different-format files to survivor BEFORE the dir goes to trash.
    survivor_formats = {fmt for fmt, _ in survivor.formats}
    for loser in cluster.losers:
        for fmt, loser_path in loser.formats:
            if fmt in survivor_formats:
                continue  # same format → goes to trash with the rest of the dir
            if not loser_path.exists():
                warnings.append(
                    f"  loser #{loser.book_id} {fmt}: source file missing on disk"
                )
                continue
            try:
                db.add_format(survivor.book_id, loser_path, replace=False)
                formats_added += 1
            except Exception as e:
                warnings.append(
                    f"  loser #{loser.book_id} {fmt}: add_format failed: {str(e)[:160]}"
                )

    # Identifier merge — only types survivor doesn't have.
    new_idents: dict[str, str] = {}
    for loser in cluster.losers:
        for t, v in loser.identifiers.items():
            if t not in survivor.identifiers and t not in new_idents:
                new_idents[t] = v
    if new_idents:
        merged = dict(survivor.identifiers, **new_idents)
        try:
            db.set_metadata(survivor.book_id, {
                "identifiers": ",".join(f"{k}:{v}" for k, v in merged.items())
            })
        except Exception as e:
            warnings.append(
                f"  survivor #{survivor.book_id}: identifier merge failed: {str(e)[:160]}"
            )

    # Move each loser's whole book directory to trash.
    for loser in cluster.losers:
        if loser.book_dir is None or not loser.book_dir.exists():
            warnings.append(
                f"  loser #{loser.book_id}: book_dir missing on disk; nothing to trash"
            )
            continue
        try:
            dest = trash.move_book_dir(
                loser.book_dir, loser.book_id, loser.title,
                script="fix_binary_duplicates",
                reason=f"binary cluster (hash {cluster.hash[:12]}…) "
                       f"→ survivor #{survivor.book_id}",
            )
            if dest is not None:
                dirs_trashed += 1
        except Exception as e:
            warnings.append(
                f"  loser #{loser.book_id}: trash move failed: {str(e)[:160]}"
            )

    loser_ids = [l.book_id for l in cluster.losers]
    if loser_ids:
        try:
            db.remove(loser_ids)
        except Exception as e:
            warnings.append(f"  remove of losers {loser_ids} failed: {str(e)[:160]}")

    return formats_added, dirs_trashed, warnings


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(
        description="Find and merge binary-identical format files across book records."
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--apply", action="store_true",
                        help="Actually merge clusters marked action='accept' in the CSV.")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--skip-check", action="store_true")
    parser.add_argument("--report", default=None,
                        help="Report CSV path "
                             "(default: cleanup/reports/<slug>/fix_binary_duplicates_report.csv)")
    args = parser.parse_args()

    library = Path(args.library)
    db_path = library / "metadata.db"
    dry_run = not args.apply

    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1

    paths = get_paths(library)
    report_path = (
        Path(args.report) if args.report
        else paths.report("fix_binary_duplicates_report.csv")
    )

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

    print("Loading book records...")
    books = load_books(db_path, library)
    total_files = sum(len(b.formats) for b in books.values())
    print(f"Loaded {len(books)} books with {total_files} format files.\n")

    clusters = build_clusters(books)
    affected_records = sum(len(c.unique_books) for c in clusters)
    print(f"Found {len(clusters)} binary-identical clusters covering {affected_records} records.")
    print(f"  net records that could collapse: {affected_records - len(clusters)}\n")

    if clusters:
        flag_counts = Counter(f for c in clusters for f in compute_diff_flags(c))
        if flag_counts:
            print("Diff flags across clusters:")
            for fl, n in flag_counts.most_common():
                print(f"  {fl:<22s} {n}")
            print()

        print("Sample clusters:")
        for c in clusters[:5]:
            s = c.survivor
            losers = c.losers
            flags = compute_diff_flags(c)
            flag_str = " [" + " ".join(flags) + "]" if flags else ""
            print(f"  hash={c.hash[:12]}… size={c.size:,} "
                  f"({len(c.unique_books)} records){flag_str}")
            print(f"     survivor #{s.book_id}: {s.title[:70]}")
            for l in losers[:3]:
                print(f"     loser    #{l.book_id}: {l.title[:70]}")
            if len(losers) > 3:
                print(f"     ... and {len(losers) - 3} more losers")
        if len(clusters) > 5:
            print(f"  ... and {len(clusters) - 5} more clusters")
        print()

    write_report(clusters, report_path)
    print(f"CSV report: {report_path}\n")

    actions = load_actions(report_path)
    accepted = sum(1 for v in actions.values() if v == "accept")
    if accepted:
        print(f"Action overrides: {accepted} accept "
              f"({sum(1 for v in actions.values() if v == 'reject')} reject).\n")

    if dry_run:
        print("Dry run. Set action='accept' in the CSV for clusters you want merged,")
        print("then re-run with --apply. No auto-apply tier — binary clusters require")
        print("explicit accept because metadata can diverge significantly across members.")
        return 0

    # Build work set from accepted clusters only.
    work: list[BinaryCluster] = []
    for c in clusters:
        hkey = c.hash[:16] + "…"
        if actions.get(hkey) == "accept":
            work.append(c)

    if not work:
        print("No clusters marked action='accept' — nothing to write.")
        return 0

    if args.limit:
        work = work[: args.limit]

    log = AuditLog(script="fix_binary_duplicates", library=library, paths=paths, args=vars(args))
    trash = Trash(library)
    try:
        with safe_write_context(library, backup_dir=paths.backup_dir,
                                dry_run=False, skip_check=args.skip_check):
            db = CalibreDB(library, calibredb_bin)

            print(f"\nMerging {len(work)} accepted cluster(s)...")
            print(f"Trash dir: {trash.root}\n")
            start = time.time()
            total_formats_added = 0
            total_dirs_trashed = 0
            all_warnings: list[str] = []

            for i, c in enumerate(work, 1):
                formats_added, dirs_trashed, warnings = apply_merge(c, db, trash)
                total_formats_added += formats_added
                total_dirs_trashed += dirs_trashed
                log.record(
                    c.survivor.book_id, "merge_binary_cluster",
                    hash=c.hash, size=c.size,
                    survivor_title=c.survivor.title,
                    loser_ids=[l.book_id for l in c.losers],
                    loser_titles=[l.title for l in c.losers],
                    formats_added=formats_added,
                    dirs_trashed=dirs_trashed,
                    warnings=warnings,
                )
                for w in warnings:
                    all_warnings.append(f"cluster {c.hash[:12]}…: {w}")
                if i % 5 == 0 or i == len(work):
                    elapsed = time.time() - start
                    rate = i / elapsed if elapsed > 0 else 0
                    eta = (len(work) - i) / rate if rate > 0 else 0
                    print(f"  [{i}/{len(work)}] formats added={total_formats_added} "
                          f"dirs trashed={total_dirs_trashed} "
                          f"({rate:.2f}/s, ETA {eta:.0f}s)")

            elapsed = time.time() - start
            print(f"\nDone. Added {total_formats_added} formats, trashed "
                  f"{total_dirs_trashed} loser directories in {elapsed:.0f}s.")
            print(f"Trash now contains the loser files — review at:")
            print(f"  {trash.root}")
            if all_warnings:
                print(f"\n{len(all_warnings)} warning(s):")
                for w in all_warnings[:30]:
                    print(w)
                if len(all_warnings) > 30:
                    print(f"  ... and {len(all_warnings) - 30} more")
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
