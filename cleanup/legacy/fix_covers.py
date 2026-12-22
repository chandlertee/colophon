#!/usr/bin/env python3
"""
fix_covers.py — Fetch missing covers; surface garbage entries for deletion.

Two outputs from one pass over books where `has_cover = 0`:

  1. Cover fetch — for books whose title/author/ISBN looks real, query
     `fetch-ebook-metadata --cover=...` (preferring ISBN if we have one,
     falling back to --title + --authors). On success, install cover.jpg
     into the book's directory and flip `books.has_cover = 1`.

  2. Deletion candidates — books whose title is obvious garbage (test,
     tmpXXXX, Torrent_downloaded_..., UNREGISTERED markers, etc.) get
     written to a separate review CSV with an `action` column. This script
     NEVER deletes — human-in-the-loop only (the cards UI exposes
     one-click trash via `/api/trash`, or run `trash_records.py` directly).

Existing metadata is preserved. We only touch `has_cover` and the
`cover.jpg` file on disk.

Default mode is DRY-RUN. Pass --apply to write.

Usage:
    python3 cleanup/fix_covers.py
    python3 cleanup/fix_covers.py --apply
    python3 cleanup/fix_covers.py --apply --limit 3
"""
from __future__ import annotations

import argparse
import csv
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.safety import safe_write_context, CalibreWebRunningError, BackupError
from lib.calibredb import CalibreDB, find_calibredb
from lib.fetcher import find_fetcher
from lib.extract import is_useful_title, is_useful_authors
from lib.paths import get_paths
from lib.audit_log import AuditLog


DEFAULT_LIBRARY = "/path/to/Calibre Library"

# Patterns that mark a book as obvious garbage — almost certainly a
# leftover from a scraper/transcoder/temp-file accident, not a real book.
# Conservative: a title must match one of these to be flagged. Borderline
# cases (e.g. "Unknown" placeholder titles) don't go here — those are
# repairable, not deletable.
GARBAGE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("tmp_filename",        re.compile(r"^tmp[A-Za-z0-9_\-]{2,}$", re.I)),
    ("test_placeholder",    re.compile(r"^test$", re.I)),
    ("torrent_marker",      re.compile(r"torrent[_\s\-]?downloaded", re.I)),
    ("unregistered_marker", re.compile(r"unregistered\s+version", re.I)),
    ("easy_chm_marker",     re.compile(r"^Easy\s+CHM\b", re.I)),
    ("scrape_marker",       re.compile(r"\b(z-?lib|libgen|bookfi|bookzz|annas?[-_ ]?archive|oceanofpdf|demonoid)\b", re.I)),
]


@dataclass
class CoverTarget:
    book_id: int
    title: str
    authors: list[str]
    isbn: str | None
    book_dir: Path                  # absolute on-disk dir for the book
    formats: list[str]              # e.g. ["EPUB", "PDF"]
    garbage_reason: str | None = None
    fetch_query: dict[str, str] = field(default_factory=dict)  # what we'd pass to fetcher

    @property
    def classification(self) -> str:
        if self.garbage_reason:
            return "garbage"
        if self.fetch_query:
            return "fetchable"
        return "unfetchable"


def classify_garbage(title: str) -> str | None:
    """Return the matching garbage-pattern label, or None if the title looks real."""
    if not title:
        return None
    t = title.strip()
    if not t:
        return None
    for label, pat in GARBAGE_PATTERNS:
        if pat.search(t):
            return label
    return None


def build_fetch_query(title: str, authors: list[str], isbn: str | None) -> dict[str, str]:
    """Decide what we'd pass to fetch-ebook-metadata.

    Prefer ISBN when present. Otherwise need a useful title (authors are
    a nice-to-have for disambiguation but not required).
    """
    q: dict[str, str] = {}
    if isbn:
        q["isbn"] = isbn
        return q
    if is_useful_title(title):
        q["title"] = title.strip()
        if is_useful_authors(authors):
            q["authors"] = " & ".join(a.strip() for a in authors if a.strip())
    return q


def gather_targets(db_path: Path, library: Path) -> list[CoverTarget]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    rows = conn.execute("""
        SELECT b.id, b.title, b.path,
            (SELECT GROUP_CONCAT(a.name, '|||')
             FROM books_authors_link bal JOIN authors a ON a.id = bal.author
             WHERE bal.book = b.id) AS authors
        FROM books b
        WHERE b.has_cover = 0
    """).fetchall()

    isbns: dict[int, str] = {
        r["book"]: r["val"]
        for r in conn.execute(
            "SELECT book, val FROM identifiers WHERE type = 'isbn'"
        )
    }

    formats_per_book: dict[int, list[str]] = {}
    for r in conn.execute("SELECT book, format FROM data"):
        formats_per_book.setdefault(r["book"], []).append(r["format"])

    targets: list[CoverTarget] = []
    for row in rows:
        bid = row["id"]
        title = (row["title"] or "").strip()
        authors_raw = (row["authors"] or "").split("|||") if row["authors"] else []
        authors = [a.strip() for a in authors_raw if a.strip()]
        book_dir = library / row["path"] if row["path"] else library

        garbage = classify_garbage(title)
        isbn = isbns.get(bid)
        query = {} if garbage else build_fetch_query(title, authors, isbn)

        targets.append(CoverTarget(
            book_id=bid,
            title=title,
            authors=authors,
            isbn=isbn,
            book_dir=book_dir,
            formats=formats_per_book.get(bid, []),
            garbage_reason=garbage,
            fetch_query=query,
        ))

    conn.close()
    return targets


def fetch_cover(
    target: CoverTarget,
    fetcher_bin: str,
    timeout: int = 90,
) -> tuple[Path | None, str]:
    """Call fetch-ebook-metadata to download a cover to a tempfile.

    Returns (cover_path, status_message). cover_path is None on failure.
    """
    if not target.fetch_query:
        return None, "no fetch query (no ISBN, no useful title)"

    tmpdir = Path(tempfile.mkdtemp(prefix="fix_covers_"))
    cover_path = tmpdir / "cover.jpg"
    args = [fetcher_bin, f"--cover={cover_path}",
            f"--timeout={min(timeout - 10, 60)}"]
    for k, v in target.fetch_query.items():
        args.append(f"--{k}={v}")

    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None, f"timeout after {timeout}s"
    except Exception as e:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None, f"fetch crashed: {str(e)[:160]}"

    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip().splitlines()
        msg = stderr[-1] if stderr else "non-zero exit"
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None, f"fetcher failed: {msg[:160]}"

    if not cover_path.exists() or cover_path.stat().st_size == 0:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None, "fetcher returned no cover image"

    return cover_path, "ok"


def install_cover(cover_src: Path, target: CoverTarget, db: CalibreDB) -> None:
    """Install a fetched cover via `calibredb set_metadata --field cover:...`.

    calibredb both copies the image into the book's directory as `cover.jpg`
    AND sets `books.has_cover = 1`. Direct SQL won't work — Calibre's books
    table has triggers that call `title_sort()`, a SQLite function only
    registered inside Calibre's own DB connections.
    """
    db.set_metadata(target.book_id, {"cover": str(cover_src)})


def write_main_report(targets: list[CoverTarget], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "book_id", "classification", "title", "authors", "isbn",
            "formats", "fetch_query", "garbage_reason", "book_dir",
        ])
        for t in sorted(targets, key=lambda x: (x.classification, x.book_id)):
            w.writerow([
                t.book_id, t.classification, t.title, " & ".join(t.authors),
                t.isbn or "",
                ",".join(t.formats),
                "; ".join(f"{k}={v}" for k, v in t.fetch_query.items()),
                t.garbage_reason or "",
                str(t.book_dir),
            ])


def write_deletion_csv(targets: list[CoverTarget], out_path: Path) -> int:
    """Write the deletion-candidates review CSV. Returns row count."""
    rows = [t for t in targets if t.garbage_reason]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "book_id", "title", "authors", "formats", "reason", "book_dir", "action",
        ])
        for t in sorted(rows, key=lambda x: x.book_id):
            w.writerow([
                t.book_id, t.title, " & ".join(t.authors),
                ",".join(t.formats),
                t.garbage_reason or "",
                str(t.book_dir),
                "",
            ])
    return len(rows)


PROPOSALS_COLUMNS = [
    "book_id", "title", "authors", "isbn", "source_query",
    "staged_path", "action",
]


def write_proposals_csv(rows: list[dict[str, str]], out_path: Path) -> None:
    """Write/refresh cover_proposals.csv preserving prior `action` values.

    Per-row decisions live in the CSV's `action` column. If the user has
    already accepted/rejected a row in a prior run, keep that decision
    when we re-run with --stage-only.
    """
    prior_actions: dict[str, str] = {}
    if out_path.exists():
        try:
            with out_path.open("r", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    bid = (r.get("book_id") or "").strip()
                    if bid:
                        prior_actions[bid] = (r.get("action") or "").strip()
        except OSError:
            prior_actions = {}

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=PROPOSALS_COLUMNS)
        w.writeheader()
        for r in rows:
            bid = str(r.get("book_id", ""))
            r["action"] = prior_actions.get(bid, "") or r.get("action", "")
            w.writerow({k: r.get(k, "") for k in PROPOSALS_COLUMNS})


def stage_cover(cover_src: Path, target: CoverTarget,
                staging_root: Path) -> Path:
    """Move a freshly-fetched cover into the per-library staging directory.

    Returns the persisted path. The caller is responsible for cleaning up
    the original tmpdir (we move, not copy, so tmpdir is left empty but
    safe to rmtree).
    """
    staging_root.mkdir(parents=True, exist_ok=True)
    dest = staging_root / f"{target.book_id}.jpg"
    shutil.move(str(cover_src), str(dest))
    return dest


def read_proposals(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as f:
        return list(csv.DictReader(f))


_ACCEPT_VALUES = {"accept", "accepted", "yes", "y", "true", "1", "ok"}
_REJECT_VALUES = {"reject", "rejected", "no", "n", "false", "0"}


def install_staged_from_proposals(
    proposals_path: Path,
    library: Path,
    db: CalibreDB,
    log: AuditLog,
) -> tuple[int, int, list[tuple[int, str]]]:
    """Install accepted staged covers; delete rejected staged files.

    Returns (installed, rejected, failures). Rows with a blank action
    are left alone — the user hasn't decided yet.
    """
    rows = read_proposals(proposals_path)
    installed = 0
    rejected = 0
    failures: list[tuple[int, str]] = []
    remaining: list[dict[str, str]] = []
    for r in rows:
        action = (r.get("action") or "").strip().lower()
        try:
            book_id = int(r.get("book_id") or 0)
        except ValueError:
            book_id = 0
        staged = Path(r.get("staged_path") or "")
        if action in _ACCEPT_VALUES and book_id and staged.exists():
            try:
                db.set_metadata(book_id, {"cover": str(staged)})
                installed += 1
                log.record(book_id, "install_staged",
                           staged_path=str(staged),
                           source_query=r.get("source_query", ""))
                staged.unlink(missing_ok=True)
            except Exception as e:
                msg = f"install failed: {str(e)[:160]}"
                failures.append((book_id, msg))
                log.error(book_id, msg, staged_path=str(staged))
                remaining.append(r)
        elif action in _REJECT_VALUES and book_id:
            if staged.exists():
                staged.unlink(missing_ok=True)
            log.record(book_id, "reject_staged",
                       staged_path=str(staged),
                       source_query=r.get("source_query", ""))
            rejected += 1
        else:
            remaining.append(r)

    # Rewrite the CSV with only the still-pending rows so the cards view
    # doesn't show stale entries for covers that were just installed.
    with proposals_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=PROPOSALS_COLUMNS)
        w.writeheader()
        for r in remaining:
            w.writerow({k: r.get(k, "") for k in PROPOSALS_COLUMNS})

    return installed, rejected, failures


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch missing covers; emit a deletion-candidates review CSV."
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--apply", action="store_true",
                        help="Actually fetch + install covers. Default is dry-run.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Process at most N fetchable books (still reports all).")
    parser.add_argument("--skip-check", action="store_true")
    parser.add_argument("--report", default=None,
                        help="Main report CSV path (default: cleanup/reports/<slug>/fix_covers_report.csv)")
    parser.add_argument("--deletion-report", default=None,
                        help="Deletion candidates CSV path "
                             "(default: cleanup/reports/<slug>/deletion_candidates.csv)")
    parser.add_argument("--stage-only", action="store_true",
                        help="Fetch covers to cleanup/staging/<slug>/covers/ "
                             "and write cover_proposals.csv instead of "
                             "installing. Use the /cards/propose_covers UI "
                             "to review and install accepted candidates.")
    parser.add_argument("--install-staged", action="store_true",
                        help="Install accepted rows from cover_proposals.csv. "
                             "Does not fetch — assumes a prior --stage-only "
                             "run produced the staged candidates. Rejected "
                             "rows have their staged files deleted; pending "
                             "rows are left untouched.")
    args = parser.parse_args()

    if args.stage_only and args.install_staged:
        print("ERROR: --stage-only and --install-staged are mutually exclusive",
              file=sys.stderr)
        return 1

    library = Path(args.library)
    db_path = library / "metadata.db"
    dry_run = not args.apply

    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1

    paths = get_paths(library)
    report_path = Path(args.report) if args.report else paths.report("fix_covers_report.csv")
    deletion_path = Path(args.deletion_report) if args.deletion_report \
        else paths.report("deletion_candidates.csv")
    proposals_path = paths.report("cover_proposals.csv")
    staging_root = paths.staging("covers")

    fetcher_bin = None
    calibredb_bin = None
    if args.apply:
        try:
            if not args.install_staged:
                fetcher_bin = find_fetcher()
            calibredb_bin = find_calibredb()
        except FileNotFoundError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1

    # --install-staged short-circuits the discovery pass entirely: it
    # only reads cover_proposals.csv and acts on the user's accept/reject
    # decisions. No DB scan, no fetching.
    if args.install_staged:
        if not args.apply:
            print("--install-staged requires --apply (the install is a write).",
                  file=sys.stderr)
            return 1
        if not proposals_path.exists():
            print(f"No proposals CSV at {proposals_path} — nothing to install.")
            return 0
        log = AuditLog(script="fix_covers", library=library, paths=paths,
                       args=vars(args))
        try:
            with safe_write_context(library, backup_dir=paths.backup_dir,
                                    dry_run=False, skip_check=args.skip_check):
                db = CalibreDB(library, calibredb_bin)
                installed, rejected, failures = install_staged_from_proposals(
                    proposals_path, library, db, log,
                )
                print(f"Installed {installed} accepted, dropped {rejected} "
                      f"rejected, {len(failures)} failures.")
                for bid, msg in failures[:20]:
                    print(f"  #{bid}: {msg}")
                print(f"Audit log: {log.write()}")
        except CalibreWebRunningError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        except BackupError as e:
            print(f"ERROR: backup failed — refusing to write. {e}", file=sys.stderr)
            return 1
        return 0

    print(f"library:        {library}  (slug: {paths.slug})")
    print(f"report:         {report_path}")
    print(f"deletion CSV:   {deletion_path}")
    print(f"backups:        {paths.backup_dir}")
    print(f"fetcher:        {fetcher_bin or '(not needed in dry-run)'}")
    print(f"mode:           {'DRY RUN' if dry_run else 'LIVE WRITE'}")
    print()

    print("Scanning books with has_cover = 0...")
    targets = gather_targets(db_path, library)
    print(f"Found {len(targets)} books missing a cover.\n")

    by_class = Counter(t.classification for t in targets)
    print("Classification:")
    for label in ("fetchable", "garbage", "unfetchable"):
        if label in by_class:
            print(f"  {label:<13s} {by_class[label]}")
    print()

    fetchable = [t for t in targets if t.classification == "fetchable"]
    garbage = [t for t in targets if t.classification == "garbage"]
    unfetchable = [t for t in targets if t.classification == "unfetchable"]

    if garbage:
        print("Deletion candidates (NOT deleted — review CSV only):")
        for t in garbage[:10]:
            print(f"  [#{t.book_id}]  ({t.garbage_reason})  {t.title[:70]}")
        if len(garbage) > 10:
            print(f"  ... and {len(garbage) - 10} more")
        print()

    if unfetchable:
        print("Unfetchable (no ISBN, no useful title) — left untouched:")
        for t in unfetchable[:10]:
            print(f"  [#{t.book_id}]  title={t.title!r} authors={t.authors}")
        if len(unfetchable) > 10:
            print(f"  ... and {len(unfetchable) - 10} more")
        print()

    if fetchable:
        print("Fetchable (would query fetch-ebook-metadata):")
        for t in fetchable[:10]:
            q = "; ".join(f"--{k}={v[:50]}" for k, v in t.fetch_query.items())
            print(f"  [#{t.book_id}]  {q}")
        if len(fetchable) > 10:
            print(f"  ... and {len(fetchable) - 10} more")
        print()

    write_main_report(targets, report_path)
    n_del = write_deletion_csv(targets, deletion_path)
    print(f"Main report:        {report_path}")
    print(f"Deletion candidates: {deletion_path}  ({n_del} rows)")
    print()

    if dry_run:
        print("Dry run. Re-run with --apply to fetch covers.")
        if n_del:
            print(f"Review {deletion_path} and decide on deletions separately.")
        return 0

    # ---- LIVE WRITE ----
    if not fetchable:
        print("No fetchable books — nothing to write.")
        return 0

    work = fetchable[: args.limit] if args.limit else fetchable
    log = AuditLog(script="fix_covers", library=library, paths=paths, args=vars(args))

    if args.stage_only:
        # Stage-only mode: fetch every candidate but DO NOT install. Writes
        # cover_proposals.csv for the cards UI to drive
        # accept-then-install (`fix_covers --install-staged --apply`).
        # No safe_write_context: staging writes touch only the per-library
        # staging dir, never metadata.db or the book directories.
        print(f"\nStaging covers for {len(work)} books "
              f"(will NOT install — review at /cards/propose_covers)...")
        start = time.time()
        staged = 0
        failed: list[tuple[int, str]] = []
        proposal_rows: list[dict[str, str]] = []
        for i, t in enumerate(work, 1):
            cover_path, status = fetch_cover(t, fetcher_bin)
            if cover_path is None:
                failed.append((t.book_id, status))
                log.error(t.book_id, status, query=t.fetch_query)
            else:
                try:
                    dest = stage_cover(cover_path, t, staging_root)
                    staged += 1
                    log.record(t.book_id, "staged_cover",
                               query=t.fetch_query, isbn=t.isbn,
                               staged_path=str(dest))
                    proposal_rows.append({
                        "book_id": str(t.book_id),
                        "title": t.title,
                        "authors": " & ".join(t.authors),
                        "isbn": t.isbn or "",
                        "source_query": "; ".join(
                            f"{k}={v}" for k, v in t.fetch_query.items()
                        ),
                        "staged_path": str(dest),
                        "action": "",
                    })
                except Exception as e:
                    msg = f"stage failed: {str(e)[:160]}"
                    failed.append((t.book_id, msg))
                    log.error(t.book_id, msg, query=t.fetch_query)
                finally:
                    shutil.rmtree(cover_path.parent, ignore_errors=True)
            if i % 3 == 0 or i == len(work):
                elapsed = time.time() - start
                rate = i / elapsed if elapsed > 0 else 0
                eta = (len(work) - i) / rate if rate > 0 else 0
                print(f"  [{i}/{len(work)}] staged={staged} "
                      f"failed={len(failed)} ({rate:.2f}/s, ETA {eta:.0f}s)")

        write_proposals_csv(proposal_rows, proposals_path)
        elapsed = time.time() - start
        print(f"\nDone. Staged {staged}, failed {len(failed)} in {elapsed:.0f}s.")
        print(f"Proposals CSV: {proposals_path}")
        print(f"Staging dir:   {staging_root}")
        print("Review at /cards/propose_covers, then run:")
        print(f"  python3 cleanup/fix_covers.py --library {library!r} "
              f"--install-staged --apply")
        if failed:
            print("\nFailures:")
            for bid, msg in failed[:20]:
                print(f"  #{bid}: {msg}")
        print(f"Audit log: {log.write()}")
    else:
        try:
            with safe_write_context(library, backup_dir=paths.backup_dir,
                                    dry_run=False, skip_check=args.skip_check):
                db = CalibreDB(library, calibredb_bin)
                print(f"\nFetching covers for {len(work)} books...")
                start = time.time()
                installed = 0
                failed = []
                for i, t in enumerate(work, 1):
                    cover_path, status = fetch_cover(t, fetcher_bin)
                    if cover_path is None:
                        failed.append((t.book_id, status))
                        log.error(t.book_id, status, query=t.fetch_query)
                    else:
                        try:
                            install_cover(cover_path, t, db)
                            installed += 1
                            log.record(t.book_id, "set_cover",
                                       query=t.fetch_query, isbn=t.isbn)
                        except Exception as e:
                            msg = f"install failed: {str(e)[:160]}"
                            failed.append((t.book_id, msg))
                            log.error(t.book_id, msg, query=t.fetch_query)
                        finally:
                            shutil.rmtree(cover_path.parent, ignore_errors=True)
                    if i % 3 == 0 or i == len(work):
                        elapsed = time.time() - start
                        rate = i / elapsed if elapsed > 0 else 0
                        eta = (len(work) - i) / rate if rate > 0 else 0
                        print(f"  [{i}/{len(work)}] installed={installed} "
                              f"failed={len(failed)} ({rate:.2f}/s, ETA {eta:.0f}s)")

                elapsed = time.time() - start
                print(f"\nDone. Installed {installed}, failed {len(failed)} in {elapsed:.0f}s.")
                if failed:
                    print("\nFailures:")
                    for bid, msg in failed[:20]:
                        print(f"  #{bid}: {msg}")
                print(f"Audit log: {log.write()}")
        except CalibreWebRunningError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        except BackupError as e:
            print(f"ERROR: backup failed — refusing to write. {e}", file=sys.stderr)
            return 1

    if n_del:
        print()
        print(f"Reminder: {n_del} deletion candidates were written to:")
        print(f"  {deletion_path}")
        print("Review and decide on those separately (this script does not delete).")

    return 0


if __name__ == "__main__":
    sys.exit(main())
