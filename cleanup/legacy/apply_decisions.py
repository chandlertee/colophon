#!/usr/bin/env python3
"""
apply_decisions.py — Commit accepted rows from a review CSV.

Replaces the older two-script approach (apply_review.py for
recover_titles, fix_metadata_drift.py for verify_authors) with a single
script that dispatches on --section. The planner per section knows
which CSV columns map to which calibredb field, and any per-row
filtering rules.

Sections:
    --section recover_titles   reads recover_titles_report.csv
                              writes title / authors / pubdate / publisher
                              and merges proposed_isbn into identifiers.
    --section verify_authors   reads verify_authors_report.csv
                              writes title / authors for accepted rows
                              with a writable classification.

Both flows share the same safety model:
    - Default DRY RUN; --apply to write.
    - Snapshot metadata.db via safe_write_context before any writes.
    - Refuse to run if calibre-web is alive (override with --skip-check).
    - Structured JSON audit log under cleanup/logs/.

Usage:
    python3 cleanup/apply_decisions.py --section recover_titles
    python3 cleanup/apply_decisions.py --section verify_authors --apply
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.safety import safe_write_context, CalibreWebRunningError, BackupError
from lib.calibre_api import (
    set_metadata_bulk, CalibreAPIError, find_calibre_debug,
)
from lib.paths import get_paths, LibraryPaths
from lib.audit_log import AuditLog


DEFAULT_LIBRARY = "/path/to/Calibre Library"

ACCEPT_VALUES = {"accept", "accepted", "yes", "y", "true", "1", "ok"}


def detect_encoding(path: Path) -> str:
    """Pick an encoding from the first 4 bytes. Handles Numbers UTF-16
    exports without manual conversion."""
    with path.open("rb") as f:
        head = f.read(4)
    if head.startswith(codecs.BOM_UTF16_LE) or head.startswith(codecs.BOM_UTF16_BE):
        return "utf-16"
    if head.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    return "utf-8"


def read_review_csv(path: Path) -> list[dict[str, str]]:
    enc = detect_encoding(path)
    with path.open("r", encoding=enc, newline="") as f:
        reader = csv.DictReader(f)
        return [
            {k: (v or "").strip() for k, v in row.items() if k is not None}
            for row in reader
        ]


def is_accepted(value: str) -> bool:
    return value.strip().lower() in ACCEPT_VALUES


def load_existing_identifiers(db_path: Path) -> dict[int, dict[str, str]]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    out: dict[int, dict[str, str]] = {}
    for r in conn.execute("SELECT book, type, val FROM identifiers"):
        out.setdefault(r["book"], {})[r["type"]] = r["val"]
    conn.close()
    return out


@dataclass
class PlannedWrite:
    book_id: int
    fields: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, str] = field(default_factory=dict)  # for logging

    def is_empty(self) -> bool:
        return not self.fields


# ---------------------------------------------------------------------------
# Per-section planners
# ---------------------------------------------------------------------------
def plan_recover_titles(
    row: dict[str, str], *, existing_ids: dict[int, dict[str, str]],
) -> PlannedWrite | None:
    """Plan a write for an accepted recover_titles row.

    Writes: title, authors, pubdate, publisher, identifiers (ISBN merge
    preserves existing asin/google/etc).
    """
    book_id = int(row["book_id"])
    p = PlannedWrite(book_id=book_id, metadata={
        "source": row.get("source", ""),
        "confidence": row.get("confidence", ""),
    })

    for col, field_name in (
        ("proposed_title", "title"),
        ("proposed_authors", "authors"),  # already " & "-joined by reporter
        ("proposed_pubdate", "pubdate"),
        ("proposed_publisher", "publisher"),
    ):
        v = row.get(col, "")
        if v:
            p.fields[field_name] = v

    isbn = row.get("proposed_isbn", "")
    if isbn:
        isbn_norm = re.sub(r"[\s\-]", "", isbn).upper()
        merged = dict(existing_ids.get(book_id, {}))
        merged["isbn"] = isbn_norm
        p.fields["identifiers"] = ",".join(f"{k}:{v}" for k, v in merged.items())

    return p if not p.is_empty() else None


WRITABLE_CLASSIFICATIONS = {"title_changed", "authors_changed", "both_changed"}


def plan_verify_authors(row: dict[str, str], **_: object) -> PlannedWrite | None:
    """Plan a write for an accepted verify_authors row.

    Only writes for `title_changed` / `authors_changed` / `both_changed`.
    Ignores `match` and `unresolved` even if marked accept (no-op).
    """
    cls = row.get("classification", "")
    if cls not in WRITABLE_CLASSIFICATIONS:
        return None
    book_id = int(row["book_id"])
    p = PlannedWrite(book_id=book_id, metadata={"classification": cls})

    if cls in ("title_changed", "both_changed"):
        v = row.get("proposed_title", "")
        if v:
            p.fields["title"] = v
    if cls in ("authors_changed", "both_changed"):
        v = row.get("proposed_authors", "")
        if v:
            p.fields["authors"] = v

    return p if not p.is_empty() else None


PlannerFn = Callable[..., PlannedWrite | None]


@dataclass
class SectionConfig:
    name: str
    csv_name: str
    fallback_paths: list[str]  # un-slugged fallbacks
    planner: PlannerFn
    group_by: str | None      # CSV column to summarize accepted rows by
    needs_identifiers: bool   # load identifiers table for ISBN merging?
    audit_action: str         # label written to the audit log


SECTIONS: dict[str, SectionConfig] = {
    "recover_titles": SectionConfig(
        name="recover_titles",
        csv_name="recover_titles_report.csv",
        fallback_paths=[],
        planner=plan_recover_titles,
        group_by="source",
        needs_identifiers=True,
        audit_action="apply_proposal",
    ),
    "verify_authors": SectionConfig(
        name="verify_authors",
        csv_name="verify_authors_report.csv",
        # verify_authors historically wrote to the un-slugged location.
        fallback_paths=["cleanup/reports/verify_authors_report.csv"],
        planner=plan_verify_authors,
        group_by="classification",
        needs_identifiers=False,
        audit_action="apply_drift",
    ),
}


def resolve_report(section: SectionConfig, paths: LibraryPaths,
                   override: str | None) -> Path:
    if override:
        return Path(override)
    slugged = paths.report(section.csv_name)
    if slugged.exists():
        return slugged
    for fb in section.fallback_paths:
        p = Path(fb)
        if p.exists():
            return p
    return slugged  # canonical path even if missing (so error msg is meaningful)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(
        description=("Commit accepted rows from a review CSV. "
                     "Replaces apply_review.py + fix_metadata_drift.py."),
    )
    parser.add_argument("--section", required=True, choices=sorted(SECTIONS),
                        help="Which review CSV to consume.")
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--report", default=None,
                        help="Override review CSV path.")
    parser.add_argument("--apply", action="store_true",
                        help="Actually write. Default is dry-run.")
    parser.add_argument("--skip-check", action="store_true",
                        help="Skip the 'is calibre-web running?' guard.")
    args = parser.parse_args()

    section = SECTIONS[args.section]
    library = Path(args.library)
    db_path = library / "metadata.db"
    paths = get_paths(library)
    report_path = resolve_report(section, paths, args.report)
    dry_run = not args.apply

    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1
    if not report_path.exists():
        print(f"ERROR: report not found at {report_path}", file=sys.stderr)
        return 1

    try:
        calibre_debug_bin = find_calibre_debug()
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    encoding = detect_encoding(report_path)
    print(f"section:      {section.name}")
    print(f"calibre-debug: {calibre_debug_bin}")
    print(f"library:      {library}  (slug: {paths.slug})")
    print(f"report:       {report_path} ({encoding})")
    print(f"backups:      {paths.backup_dir}")
    print(f"mode:         {'DRY RUN' if dry_run else 'LIVE WRITE'}")
    print()

    rows = read_review_csv(report_path)
    print(f"Loaded {len(rows)} rows.")
    accepted = [r for r in rows if is_accepted(r.get("action", ""))]
    print(f"Accepted: {len(accepted)}")
    if not accepted:
        print(f"\nNothing to apply. Fill 'accept' in the action column "
              f"of rows you want to write.")
        return 0

    if section.group_by:
        groups = Counter(r.get(section.group_by, "") for r in accepted)
        print(f"\nAccepted by {section.group_by}:")
        for k, n in groups.most_common():
            print(f"  {k:<22s} {n}")
        print()

    planner_kwargs: dict[str, object] = {}
    if section.needs_identifiers:
        planner_kwargs["existing_ids"] = load_existing_identifiers(db_path)

    plans: list[PlannedWrite] = []
    skipped = 0
    for r in accepted:
        try:
            p = section.planner(r, **planner_kwargs)
        except (ValueError, KeyError):
            skipped += 1
            continue
        if p is None or p.is_empty():
            skipped += 1
            continue
        plans.append(p)

    if skipped:
        print(f"Skipping {skipped} accepted rows with no writable values.\n")

    print(f"Will write to {len(plans)} books. Sample (first 10):")
    for p in plans[:10]:
        meta_str = ", ".join(f"{k}={v}" for k, v in p.metadata.items() if v)
        print(f"  [#{p.book_id}] ({meta_str})" if meta_str else f"  [#{p.book_id}]")
        for k, v in p.fields.items():
            short = (v[:90] + "…") if len(v) > 90 else v
            print(f"     {k:<13s} {short}")
        print()

    if dry_run:
        print("Dry run. Re-run with --apply to write.")
        return 0

    # ---- LIVE WRITE ----
    # One calibre-debug subprocess writes every accepted row in a
    # single in-process transaction (vs the per-row CLI spawn the
    # previous implementation paid).
    log = AuditLog(script=f"apply_decisions:{section.name}",
                   library=library, paths=paths, args=vars(args))
    bulk_plan: dict[int, dict[str, str]] = {p.book_id: p.fields for p in plans}
    try:
        with safe_write_context(library, backup_dir=paths.backup_dir,
                                dry_run=False, skip_check=args.skip_check):
            print(f"Applying {len(plans)} writes via calibre-debug "
                  f"(single transaction)...")
            start = time.time()
            try:
                result = set_metadata_bulk(library=library, plan=bulk_plan)
            except (CalibreAPIError, FileNotFoundError) as e:
                print(f"ERROR: bulk write failed: {e}", file=sys.stderr)
                log.error(None, f"set_metadata_bulk bridge failed: {e}")
                log.write()
                return 1
            elapsed = time.time() - start

            applied_ids = set(result.get("applied") or [])
            for p in plans:
                if p.book_id in applied_ids:
                    log.record(p.book_id, section.audit_action,
                               fields=p.fields, **p.metadata)
                else:
                    log.error(p.book_id, "not applied (see bridge warnings)",
                              fields=p.fields, **p.metadata)
            for w in result.get("warnings") or []:
                print(f"  warn: {w}")
            for e in result.get("errors") or []:
                print(f"  ERROR: {e}", file=sys.stderr)

            print(f"\nDone in {elapsed:.1f}s.")
            print(f"  applied: {len(applied_ids)} book(s)")
            print(f"  fields:  {dict((k, len(v)) for k, v in (result.get('fields_written') or {}).items())}")
            if not result.get("ok"):
                print(f"  ERROR: bulk transaction did not complete cleanly: "
                      f"{result.get('error') or '(see errors above)'}",
                      file=sys.stderr)
            print(f"Audit log: {log.write()}")
            return 0 if result.get("ok") else 1
    except CalibreWebRunningError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except BackupError as e:
        print(f"ERROR: backup failed — refusing to write. {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
