#!/usr/bin/env python3
"""
fix_formats.py — Prune redundant ebook formats.

When a book has multiple formats, MOBI and AZW3 are redundant if the
book also carries EPUB or PDF: any modern reader handles EPUB, and PDF
covers the scanned/illustrated case. Keeping MOBI/AZW3 alongside burns
disk and confuses calibre-web's "Read in browser" picker.

Detection:
  - For each book record, list its formats (uppercased).
  - If MOBI or AZW3 is present AND (EPUB or PDF) is also present,
    flag MOBI and/or AZW3 as prunable on that book.
  - Books with ONLY MOBI/AZW3 are not flagged — we don't have a better
    rendition for them.

Apply (--apply, never auto):
  - For each row marked action='accept' in the CSV:
      1. Move each prunable format file to <library>/.cleanup-trash/.
      2. Call db.new_api.remove_formats() across the whole accepted
         set in ONE calibre-debug subprocess (via lib/calibre_api.py)
         so we don't pay per-format subprocess cost.
  - Wrapped in safe_write_context for backup + concurrent-writer checks.
  - Audit log written to cleanup/logs/.

Usage:
    python3 cleanup/fix_formats.py --library "$LIB"
    python3 cleanup/fix_formats.py --library "$LIB" --apply
"""
from __future__ import annotations

import argparse
import codecs
import csv
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.safety import (
    safe_write_context, CalibreWebRunningError,
    CalibreDesktopRunningError, BackupError,
)
from lib.calibre_api import prune_formats, CalibreAPIError, find_calibre_debug
from lib.paths import get_paths
from lib.audit_log import AuditLog
from lib.trash import Trash


DEFAULT_LIBRARY = "/path/to/Calibre Library"

# Formats that have a better-quality stablemate when one of KEEP_FORMATS
# is also attached. (Lowercase; we compare lowercased.)
PRUNE_FORMATS = {"mobi", "azw3"}
KEEP_FORMATS = {"epub", "pdf"}


@dataclass
class FormatTarget:
    book_id: int
    title: str
    authors: list[str]
    book_dir: Path | None
    all_formats: list[tuple[str, Path, int]]  # (FMT-uppercase, path, size_bytes)

    @property
    def kept_formats(self) -> list[str]:
        return sorted(
            {fmt for fmt, _, _ in self.all_formats if fmt.lower() not in PRUNE_FORMATS}
        )

    @property
    def prunable_entries(self) -> list[tuple[str, Path, int]]:
        return [
            (fmt, p, size) for fmt, p, size in self.all_formats
            if fmt.lower() in PRUNE_FORMATS
        ]

    @property
    def prunable_formats(self) -> list[str]:
        return sorted({fmt for fmt, _, _ in self.prunable_entries})

    @property
    def total_prunable_bytes(self) -> int:
        return sum(size for _, _, size in self.prunable_entries)


# ---------------------------------------------------------------------------
# Data load
# ---------------------------------------------------------------------------
def load_targets(db_path: Path, library: Path) -> list[FormatTarget]:
    """Return every book that has MOBI/AZW3 alongside a kept format (EPUB/PDF)."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    rows = conn.execute("""
        SELECT b.id, b.title, b.path,
            (SELECT GROUP_CONCAT(a.name, '|||')
             FROM books_authors_link bal JOIN authors a ON a.id = bal.author
             WHERE bal.book = b.id) AS authors
        FROM books b
    """).fetchall()

    data_per_book: dict[int, list[tuple[str, str]]] = defaultdict(list)
    for r in conn.execute("SELECT book, format, name FROM data"):
        data_per_book[r["book"]].append((r["format"], r["name"] or ""))

    conn.close()

    out: list[FormatTarget] = []
    for row in rows:
        bid = row["id"]
        entries = data_per_book.get(bid, [])
        if not entries:
            continue

        formats_lower = {fmt.lower() for fmt, _ in entries}
        has_prunable = bool(formats_lower & PRUNE_FORMATS)
        has_kept = bool(formats_lower & KEEP_FORMATS)
        if not (has_prunable and has_kept):
            continue

        book_dir = library / row["path"] if row["path"] else None
        if book_dir is None:
            continue

        formats: list[tuple[str, Path, int]] = []
        for fmt, name in entries:
            if not name:
                continue
            fp = book_dir / f"{name}.{fmt.lower()}"
            try:
                size = fp.stat().st_size
            except OSError:
                size = 0
            formats.append((fmt.upper(), fp, size))

        authors_str = row["authors"] or ""
        authors = [a.strip() for a in authors_str.split("|||") if a.strip()]

        out.append(FormatTarget(
            book_id=bid,
            title=row["title"] or "",
            authors=authors,
            book_dir=book_dir,
            all_formats=formats,
        ))

    # Largest savings first — surface the high-impact rows up top.
    out.sort(key=lambda t: -t.total_prunable_bytes)
    return out


# ---------------------------------------------------------------------------
# CSV report + action loading
# ---------------------------------------------------------------------------
REPORT_COLUMNS = [
    "book_id", "title", "authors",
    "kept_formats", "prunable_formats", "sizes_mb", "action",
]


def write_report(targets: list[FormatTarget], out_path: Path) -> None:
    """Write the report, preserving any prior `action` decisions.

    The cards UI and CLI both let the user mark rows accept/reject in
    this CSV; a naive overwrite on every dry-run would erase those
    decisions. We re-key on book_id and carry the action forward when
    the same book still appears in the new discovery pass.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prior_actions = load_actions(out_path)  # {} if file missing
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(REPORT_COLUMNS)
        for t in targets:
            sizes_mb = f"{t.total_prunable_bytes / (1024 * 1024):.1f}"
            w.writerow([
                t.book_id,
                t.title,
                " & ".join(t.authors),
                ",".join(t.kept_formats),
                ",".join(t.prunable_formats),
                sizes_mb,
                prior_actions.get(t.book_id, ""),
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
    """book_id -> 'accept'/'reject' from the CSV action column."""
    if not report_path.exists():
        return {}
    actions: dict[int, str] = {}
    enc = detect_encoding(report_path)
    with report_path.open("r", encoding=enc, newline="") as f:
        for row in csv.DictReader(f):
            a = (row.get("action") or "").strip().lower()
            if a not in ("accept", "reject"):
                continue
            try:
                actions[int(row["book_id"])] = a
            except (ValueError, KeyError):
                continue
    return actions


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------
def apply_prunes(
    targets: list[FormatTarget], library: Path, trash: Trash,
    log: AuditLog,
) -> tuple[int, int, list[str]]:
    """Trash prunable files for each accepted target, then drop the DB
    rows in ONE calibre-debug subprocess via prune_formats().

    Returns (files_trashed, formats_removed_via_api, warnings).
    """
    warnings: list[str] = []
    files_trashed = 0
    api_plan: dict[int, list[str]] = {}
    # Per-book trash info, for the audit log:
    per_book_trash: dict[int, list[dict]] = defaultdict(list)

    # Trash the actual format files FIRST so we have a recovery path even
    # if the DB call later fails. db.remove_formats also deletes files,
    # but ours is already moved by the time it runs (it'll log a warning
    # for the missing file path but the DB row removal still succeeds).
    for t in targets:
        prunable_fmts_for_book: list[str] = []
        # Source files that still exist on disk get moved as a group into
        # one per-book trash directory. Formats whose files are already
        # gone still get queued for DB removal so the row stays in sync.
        present: list[tuple[str, Path, int]] = []
        for fmt, path, size in t.prunable_entries:
            if path.exists():
                present.append((fmt, path, size))
            else:
                warnings.append(
                    f"  book #{t.book_id} {fmt}: format file missing on disk; "
                    f"will still drop DB row ({path})"
                )
                prunable_fmts_for_book.append(fmt)

        if present:
            try:
                _, moved = trash.move_files(
                    [p for _, p, _ in present], t.book_id, t.title,
                    script="fix_formats",
                    reason=f"prune {','.join(fmt for fmt, _, _ in present)} "
                           f"(kept {','.join(t.kept_formats)})",
                )
            except Exception as e:
                # Trash move failed — leave the files on disk untouched and
                # do NOT queue their DB removal (that would orphan files).
                # Missing-on-disk formats queued above stay queued: their
                # DB rows are stale pointers regardless of the trash op.
                warnings.append(
                    f"  book #{t.book_id}: trash move failed; skipping DB removal "
                    f"for present formats: {str(e)[:200]}"
                )
                moved = []

            for (fmt, src, size), new in zip(present, moved):
                files_trashed += 1
                per_book_trash[t.book_id].append({
                    "fmt": fmt, "src": str(src),
                    "trash": str(new), "size": size,
                })
                prunable_fmts_for_book.append(fmt)

        if prunable_fmts_for_book:
            api_plan[t.book_id] = prunable_fmts_for_book

    if not api_plan:
        return files_trashed, 0, warnings

    # One calibre-debug subprocess for the whole batch.
    try:
        result = prune_formats(library=library, plan=api_plan)
    except (CalibreAPIError, FileNotFoundError) as e:
        warnings.append(f"  calibre-debug prune_formats failed: {str(e)[:300]}")
        return files_trashed, 0, warnings

    for w in result.get("warnings") or []:
        warnings.append(f"  {w}")
    if not result.get("ok"):
        warnings.append(
            f"  prune transaction did not complete: "
            f"{result.get('error') or '(no error)'}"
        )

    removed_map: dict[int, list[str]] = {}
    for bid_str, fmts in (result.get("removed") or {}).items():
        try:
            removed_map[int(bid_str)] = list(fmts)
        except ValueError:
            continue

    formats_removed_via_api = sum(len(v) for v in removed_map.values())

    # Audit-log per book: what was trashed, what the API removed.
    for t in targets:
        if t.book_id not in api_plan:
            continue
        log.record(
            t.book_id, "prune_formats",
            title=t.title,
            kept_formats=t.kept_formats,
            requested_prune=api_plan[t.book_id],
            actually_removed=removed_map.get(t.book_id, []),
            files_trashed=per_book_trash.get(t.book_id, []),
        )

    return files_trashed, formats_removed_via_api, warnings


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(
        description="Prune MOBI/AZW3 when EPUB or PDF is also attached."
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--apply", action="store_true",
                        help="Actually trash + remove formats marked action='accept'.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Cap how many books to process in --apply.")
    parser.add_argument("--skip-check", action="store_true",
                        help="Don't refuse if calibre-web is running.")
    parser.add_argument("--report", default=None,
                        help="Report CSV path "
                             "(default: cleanup/reports/<slug>/fix_formats_report.csv)")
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
        else paths.report("fix_formats_report.csv")
    )

    if args.apply:
        try:
            find_calibre_debug()  # fail fast if missing
        except FileNotFoundError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1

    print(f"library:   {library}  (slug: {paths.slug})")
    print(f"report:    {report_path}")
    print(f"backups:   {paths.backup_dir}")
    print(f"mode:      {'DRY RUN' if dry_run else 'LIVE WRITE'}")
    print()

    print("Loading books with prunable formats...")
    targets = load_targets(db_path, library)

    # Headline stats: total file count, total disk savings.
    total_prune_files = sum(len(t.prunable_entries) for t in targets)
    total_prune_bytes = sum(t.total_prunable_bytes for t in targets)
    fmt_counts = Counter(
        fmt for t in targets for fmt, _, _ in t.prunable_entries
    )

    print(f"Found {len(targets)} book(s) with redundant MOBI/AZW3 formats.")
    if total_prune_files:
        print(f"  prunable files: {total_prune_files} "
              f"({total_prune_bytes / (1024**3):.2f} GB)")
        for fmt, n in fmt_counts.most_common():
            print(f"    {fmt:<6s} {n}")
        print()

    if targets:
        print("Top by disk savings:")
        for t in targets[:10]:
            saved_mb = t.total_prunable_bytes / (1024 * 1024)
            print(f"  #{t.book_id:<5d} drop {','.join(t.prunable_formats):<10s} "
                  f"keep {','.join(t.kept_formats):<10s} {saved_mb:6.1f} MB  "
                  f"{t.title[:60]}")
        if len(targets) > 10:
            print(f"  ... and {len(targets) - 10} more")
        print()

    write_report(targets, report_path)
    print(f"CSV report: {report_path}\n")

    actions = load_actions(report_path)
    accepted = sum(1 for v in actions.values() if v == "accept")
    rejected = sum(1 for v in actions.values() if v == "reject")
    if accepted or rejected:
        print(f"Action overrides: {accepted} accept, {rejected} reject.\n")

    if dry_run:
        print("Dry run. Set action='accept' in the CSV (or via the serve.py UI)")
        print("for rows you want pruned, then re-run with --apply.")
        return 0

    # Filter to accepted rows only — no auto-apply for this script.
    work = [t for t in targets if actions.get(t.book_id) == "accept"]
    if not work:
        print("No rows marked action='accept' — nothing to prune.")
        return 0
    if args.limit:
        work = work[: args.limit]

    log = AuditLog(script="fix_formats", library=library, paths=paths, args=vars(args))
    trash = Trash(library)
    try:
        with safe_write_context(library, backup_dir=paths.backup_dir,
                                dry_run=False, skip_check=args.skip_check):
            print(f"\nPruning formats for {len(work)} accepted book(s)...")
            print(f"Trash dir: {trash.root}\n")
            start = time.time()

            files_trashed, formats_removed, warnings = apply_prunes(
                work, library, trash, log,
            )

            elapsed = time.time() - start
            print(f"\nDone in {elapsed:.0f}s.")
            print(f"  files trashed:           {files_trashed}")
            print(f"  formats removed (DB):    {formats_removed}")
            print(f"Trash now contains the pruned files — review at:")
            print(f"  {trash.root}")

            if warnings:
                print(f"\n{len(warnings)} warning(s):")
                for w in warnings[:30]:
                    print(w)
                if len(warnings) > 30:
                    print(f"  ... and {len(warnings) - 30} more")
            print(f"\nAudit log: {log.write()}")
    except CalibreWebRunningError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except CalibreDesktopRunningError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except BackupError as e:
        print(f"ERROR: backup failed — refusing to write. {e}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
