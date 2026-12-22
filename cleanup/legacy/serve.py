#!/usr/bin/env python3
"""
serve.py — Localhost interactive control panel for the cleanup pipeline.

Bind to 127.0.0.1 only; never exposed to the network. Wraps the existing
fix_*.py scripts and CSV-based action workflow in a small HTTP server +
single-page frontend, so per-row accept/reject and per-step --apply
happen via clicks instead of spreadsheet editing.

The server is stateless — every state read parses the CSVs on disk;
every state write updates the CSVs on disk. Scripts run as subprocess
calls, no daemon process. Refreshing the page always shows ground truth.

Endpoints:
  GET  /                              dashboard HTML
  GET  /api/state                     all sections + counts + sample rows
  POST /api/action                    {section, key, action} → write CSV
  POST /api/dry_run/<section>         re-run the section's dry-run
  POST /api/apply/<section>           run --apply, return stdout/stderr
  GET  /reports/<file>                pass-through to cleanup/reports/<slug>/<file>

Usage:
  python3 cleanup/serve.py --library "$LIB"
  python3 cleanup/serve.py --library "$LIB" --port 8765 --no-browser
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.paths import get_paths, LibraryPaths
from lib.trash import Trash


DEFAULT_LIBRARY = "/path/to/Calibre Library"
DEFAULT_PORT = 8765
SAMPLE_ROWS = 20

# Action-column values that mean "user has decided".
ACCEPT_VALUES = {"accept", "accepted", "yes", "y", "true", "1", "ok"}


# ---------------------------------------------------------------------------
# Section metadata
# ---------------------------------------------------------------------------
# For each section we know:
#   - key:            stable id used in URLs and JS
#   - title:          display label
#   - script:         python module under cleanup/ (no .py)
#   - csv:            report CSV filename (under cleanup/reports/<slug>/)
#   - html:           optional companion HTML viewer
#   - key_col:        CSV column that uniquely identifies a row (for action writes)
#                     None ⇒ rows can't be individually accepted/rejected;
#                     apply-it-all-or-nothing only.
#   - apply_supported: whether --apply is meaningful (False for audit, report-only steps)
SECTIONS: list[dict[str, Any]] = [
    {"key": "audit", "title": "Audit",
     "script": "audit", "csv": "audit_summary.txt", "html": None,
     "key_col": None, "apply_supported": False,
     "description": "Read-only library snapshot. Run this first to see the current state."},

    {"key": "fix_pipes", "title": "fix_pipes",
     "script": "fix_pipes", "csv": "fix_pipes_report.csv", "html": None,
     "key_col": "book_id", "apply_supported": True,
     "description": "Normalize `Name| Credential` author bugs."},

    {"key": "fix_year_suffix", "title": "fix_year_suffix",
     "script": "fix_year_suffix", "csv": "fix_year_suffix_report.csv", "html": None,
     "key_col": "book_id", "apply_supported": True,
     "description": "Strip trailing `(YYYY)` from titles."},

    {"key": "fix_isbns", "title": "fix_isbns",
     "script": "fix_isbns", "csv": "fix_isbns_report.csv", "html": None,
     "key_col": "book_id", "apply_supported": True,
     "description": "Claim ISBNs from filenames / paths / title-is-ISBN."},

    {"key": "fix_duplicates", "title": "fix_duplicates",
     "script": "fix_duplicates", "csv": "fix_duplicates_report.csv",
     "html": "fix_duplicates_review.html",
     "key_col": "match_key", "apply_supported": True,
     "description": ("Cluster + merge duplicate records. Safe bucket auto-merges "
                     "(unless `reject`). Other buckets need `accept` to merge.")},

    {"key": "fix_covers", "title": "fix_covers",
     "script": "fix_covers", "csv": "fix_covers_report.csv", "html": None,
     "key_col": None, "apply_supported": True,
     "description": "Fetch covers; emit deletion_candidates.csv for manual review."},

    {"key": "recover_titles", "title": "recover_titles",
     "script": "recover_titles", "csv": "recover_titles_report.csv", "html": None,
     "key_col": "book_id", "apply_supported": False,
     # The cards page for this section runs apply through the sibling
     # `apply_review` route (which already shells out to apply_decisions).
     # Keeps the cards UX self-contained while preserving the URL-stable
     # apply endpoint everything else uses.
     "cards_apply_via": "apply_review",
     "description": ("Text-scan books for ISBN, fetch canonical metadata. "
                     "Apply accepted rows via apply_decisions.")},

    {"key": "apply_review", "title": "apply_review",
     "script": "apply_decisions", "csv": "recover_titles_report.csv", "html": None,
     "key_col": "book_id", "apply_supported": True,
     "script_extra_args": ["--section", "recover_titles"],
     "description": "Commit accepted rows from recover_titles_report.csv."},

    {"key": "verify_authors", "title": "verify_authors",
     "script": "verify_authors", "csv": "verify_authors_report.csv", "html": None,
     "key_col": "book_id", "apply_supported": False,
     # The cards page for this section runs apply through the sibling
     # `fix_metadata_drift` route (shells out to apply_decisions
     # --section verify_authors). Same pattern as recover_titles uses
     # apply_review.
     "cards_apply_via": "fix_metadata_drift",
     "description": "ISBN cross-check; reports drift from canonical metadata."},

    {"key": "fix_metadata_drift", "title": "fix_metadata_drift",
     "script": "apply_decisions", "csv": "verify_authors_report.csv", "html": None,
     "key_col": "book_id", "apply_supported": True,
     "script_extra_args": ["--section", "verify_authors"],
     "description": "Apply accepted rows from verify_authors_report.csv."},

    {"key": "fix_series", "title": "fix_series",
     "script": "fix_series", "csv": "fix_series_report.csv", "html": None,
     "key_col": "book_id", "apply_supported": True,
     "description": "Extract series + index from titles like `Series, Book N: Subtitle`."},

    {"key": "fix_binary_duplicates", "title": "fix_binary_duplicates",
     "script": "fix_binary_duplicates", "csv": "fix_binary_duplicates_report.csv",
     "html": None,
     "key_col": "hash", "apply_supported": True,
     "description": "SHA-256 sweep — binary-identical files under different records."},

    {"key": "fix_formats", "title": "fix_formats",
     "script": "fix_formats", "csv": "fix_formats_report.csv", "html": None,
     "key_col": "book_id", "apply_supported": True,
     "description": ("Drop redundant MOBI/AZW3 when EPUB or PDF is also "
                     "attached. Pruned files go to .cleanup-trash/. "
                     "Requires action='accept' per row (no auto-apply).")},

    {"key": "propose_covers", "title": "Propose covers",
     # New propose-before-install flow: fix_covers --stage-only fetches
     # candidates into cleanup/staging/<slug>/covers/ and queues them
     # in cover_proposals.csv. The cards page lets the user accept or
     # reject each candidate; accepted rows get installed via the
     # `install_staged_covers` sibling apply route.
     "script": "fix_covers", "csv": "cover_proposals.csv", "html": None,
     "script_extra_args": ["--stage-only"],
     "key_col": "book_id", "apply_supported": True,
     "cards_apply_via": "install_staged_covers",
     "description": ("Fetched cover candidates awaiting review. Click into "
                     "the cards UI, ✓ to install, ✗ to drop the staged file.")},

    {"key": "install_staged_covers", "title": "install_staged_covers",
     # Apply-only sibling for propose_covers: shells out to
     # `fix_covers --install-staged --apply` which reads cover_proposals.csv
     # and installs only rows marked accept (rejected rows have their
     # staged files deleted; pending rows are left alone).
     "script": "fix_covers", "csv": "cover_proposals.csv", "html": None,
     "script_extra_args": ["--install-staged"],
     "key_col": "book_id", "apply_supported": True,
     "description": ("Commit accepted rows from cover_proposals.csv into "
                     "the library and clear the rejected ones.")},

    {"key": "review_covers", "title": "Review fetched covers",
     # Data source is the most-recent fix_covers audit log, not a CSV.
     # Discovery is implicit (the prior fix_covers run did the fetch);
     # this section is a post-hoc QA surface for "did we install the
     # right cover?". No --apply route — the cards page's ✗ button
     # calls /api/reject_cover directly.
     "script": "fix_covers", "csv": None, "html": None,
     "key_col": "book_id", "apply_supported": False,
     "description": ("Review covers that fix_covers just installed. "
                     "✓ to keep, ✗ to revert (trashes cover.jpg and "
                     "clears has_cover).")},

    {"key": "delete_candidates", "title": "Garbage records",
     # Discovery happens inside fix_covers — this section is a review
     # surface for its deletion_candidates.csv. There's no separate
     # script to run; the cards page exposes one-click trash instead.
     "script": "fix_covers", "csv": "deletion_candidates.csv", "html": None,
     "key_col": "book_id", "apply_supported": False,
     "description": ("Books that look like junk (tmp filenames, torrent "
                     "markers, scraper artefacts). One click in the card "
                     "view moves them to .cleanup-trash/ and drops the "
                     "DB row. Recoverable via undo.py.")},
]


SECTION_BY_KEY: dict[str, dict[str, Any]] = {s["key"]: s for s in SECTIONS}

# Sections that render a visual cover-thumbnail card UI at /cards/<key>.
# These are the sections where eyeballing a row is worth more than reading
# a table cell — anywhere the user is making a judgement call.
CARDS_SECTIONS: set[str] = {"fix_formats", "delete_candidates",
                            "recover_titles", "verify_authors",
                            "review_covers", "propose_covers",
                            "fix_pipes", "fix_year_suffix", "fix_isbns"}


# ---------------------------------------------------------------------------
# Book directory resolution (for cover thumbnails)
# ---------------------------------------------------------------------------
def lookup_book_info(library: Path, book_ids: list[int]) -> dict[int, dict[str, str]]:
    """Bulk lookup of {book_id: {title, authors}} from metadata.db.

    Used by sections whose primary data source isn't a CSV (currently
    review_covers, which reads from the fix_covers audit log).
    """
    if not book_ids:
        return {}
    db_path = library / "metadata.db"
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        ids_sql = ",".join(str(int(i)) for i in book_ids)
        title_rows = conn.execute(
            f"SELECT id, title FROM books WHERE id IN ({ids_sql})"
        ).fetchall()
        author_rows = conn.execute(
            f"SELECT bal.book, a.name "
            f"FROM books_authors_link bal JOIN authors a ON a.id = bal.author "
            f"WHERE bal.book IN ({ids_sql}) ORDER BY bal.id"
        ).fetchall()
    finally:
        conn.close()
    out: dict[int, dict[str, str]] = {
        bid: {"title": title or "", "authors": ""}
        for bid, title in title_rows
    }
    by_author: dict[int, list[str]] = {}
    for bid, name in author_rows:
        by_author.setdefault(bid, []).append(name)
    for bid, names in by_author.items():
        if bid in out:
            out[bid]["authors"] = " & ".join(names)
    return out


def load_review_covers_rows(library: Path, paths: LibraryPaths
                            ) -> tuple[list[dict[str, str]], str | None]:
    """Build pseudo-CSV rows from the most-recent fix_covers audit log.

    Returns (rows, log_filename). Rows are shaped to match the existing
    decorator/decorate_card contract: dict-of-string with book_id, title,
    authors, plus section-specific extras the decorator picks up.
    """
    logs_dir = Path("cleanup/logs")
    pattern = f"fix_covers-{paths.slug}-*.json"
    candidates = sorted(logs_dir.glob(pattern), reverse=True)
    if not candidates:
        return [], None
    latest = candidates[0]
    try:
        data = json.loads(latest.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return [], latest.name

    changes = data.get("changes") or []
    set_cover_events = [c for c in changes if c.get("action") == "set_cover"]
    book_ids = [int(c["book_id"]) for c in set_cover_events if c.get("book_id")]
    info = lookup_book_info(library, book_ids)

    rows: list[dict[str, str]] = []
    for c in set_cover_events:
        bid = int(c.get("book_id") or 0)
        meta = info.get(bid, {})
        # Stringify the query for human display — fix_covers stores it
        # as a dict like {"isbn": "9780..."} or {"title": "...", "authors": "..."}.
        q = c.get("query") or {}
        if isinstance(q, dict):
            query_str = ", ".join(f"{k}={v}" for k, v in q.items())
        else:
            query_str = str(q)
        rows.append({
            "book_id": str(bid),
            "title": meta.get("title", ""),
            "authors": meta.get("authors", ""),
            "query": query_str,
            "isbn": str(c.get("isbn") or ""),
            "log_file": latest.name,
            "action": "",
        })
    return rows, latest.name


def get_book_dirs(library: Path, book_ids: list[int]) -> dict[int, str]:
    """Return {book_id: relative_path} for each id that has a row in books.

    Used by /covers/<id> to find the cover.jpg on disk. The relative path
    is the value of books.path — we don't normalize it, calibre stores it
    in OS-native form already.
    """
    if not book_ids:
        return {}
    db_path = library / "metadata.db"
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        ids_sql = ",".join(str(int(i)) for i in book_ids)
        rows = conn.execute(
            f"SELECT id, path FROM books WHERE id IN ({ids_sql})"
        ).fetchall()
    finally:
        conn.close()
    return {row[0]: row[1] for row in rows if row[1]}


# ---------------------------------------------------------------------------
# CSV helpers
# ---------------------------------------------------------------------------
def resolve_csv(section: dict[str, Any], paths: LibraryPaths) -> Path | None:
    """Find the section's CSV — try slugged path, fall back to un-slugged."""
    csv_name = section["csv"]
    if not csv_name:
        return None
    slugged = paths.report(csv_name)
    if slugged.exists():
        return slugged
    unslugged = Path("cleanup/reports") / csv_name
    if unslugged.exists():
        return unslugged
    return slugged  # return the canonical (slugged) path even if missing


def read_csv_rows(path: Path, limit: int | None = None
                  ) -> tuple[list[str], list[dict[str, str]], int]:
    """Return (columns, rows, total). Tolerates UTF-8 BOM."""
    if not path.exists():
        return [], [], 0
    rows: list[dict[str, str]] = []
    total = 0
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        columns = reader.fieldnames or []
        for row in reader:
            total += 1
            if limit is None or len(rows) < limit:
                rows.append({k: (v or "") for k, v in row.items()})
    return columns, rows, total


def update_csv_action(path: Path, key_col: str, key: str, action: str) -> int:
    """Set `action` for the row whose `key_col` equals `key`. Returns rows updated.

    Action accepted values: 'accept', 'reject', '' (clear). Anything else
    is rejected via ValueError.
    """
    if action not in ("accept", "reject", ""):
        raise ValueError(f"action must be accept/reject/'', got {action!r}")
    if not path.exists():
        raise FileNotFoundError(path)

    columns, all_rows, _ = read_csv_rows(path, limit=None)
    if "action" not in columns:
        raise ValueError(f"{path.name} has no action column — not editable")
    if key_col not in columns:
        raise ValueError(f"{path.name} has no {key_col!r} column")

    updated = 0
    for row in all_rows:
        if row.get(key_col, "") == key:
            row["action"] = action
            updated += 1

    # Atomic write: tempfile + replace.
    tmp = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="", delete=False,
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp",
    )
    try:
        writer = csv.DictWriter(tmp, fieldnames=columns)
        writer.writeheader()
        for row in all_rows:
            writer.writerow(row)
        tmp.close()
        os.replace(tmp.name, path)
    except Exception:
        try:
            os.unlink(tmp.name)
        except FileNotFoundError:
            pass
        raise
    return updated


def csv_action_summary(path: Path) -> dict[str, int]:
    """Count rows by action state: accepted / rejected / empty / total."""
    out = {"accept": 0, "reject": 0, "empty": 0, "total": 0}
    if not path.exists():
        return out
    _, rows, _ = read_csv_rows(path, limit=None)
    for row in rows:
        a = (row.get("action") or "").strip().lower()
        out["total"] += 1
        if a == "reject":
            out["reject"] += 1
        elif a in ACCEPT_VALUES:
            out["accept"] += 1
        else:
            out["empty"] += 1
    return out


# ---------------------------------------------------------------------------
# Script execution (subprocess)
# ---------------------------------------------------------------------------
def run_script(script_name: str, library: Path, extra_args: list[str]) -> dict[str, Any]:
    """Run cleanup/<script>.py with --library <library> [extra]. Returns
    {exit_code, stdout, stderr, command, elapsed_s}. Captures both streams."""
    script_path = Path(__file__).parent / f"{script_name}.py"
    if not script_path.exists():
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": f"script not found: {script_path}",
            "command": "",
            "elapsed_s": 0.0,
        }
    cmd = ["python3", str(script_path), "--library", str(library), *extra_args]
    start = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        return {
            "exit_code": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "command": " ".join(shlex.quote(c) for c in cmd),
            "elapsed_s": round(time.time() - start, 1),
        }
    except subprocess.TimeoutExpired:
        return {
            "exit_code": -2,
            "stdout": "",
            "stderr": f"timed out after 3600s",
            "command": " ".join(shlex.quote(c) for c in cmd),
            "elapsed_s": round(time.time() - start, 1),
        }


# ---------------------------------------------------------------------------
# State construction
# ---------------------------------------------------------------------------
def build_section_state(section: dict[str, Any], paths: LibraryPaths) -> dict[str, Any]:
    csv_path = resolve_csv(section, paths)
    columns, rows, total = read_csv_rows(csv_path, limit=SAMPLE_ROWS) if csv_path else ([], [], 0)
    actions = csv_action_summary(csv_path) if csv_path else {
        "accept": 0, "reject": 0, "empty": 0, "total": 0,
    }
    html_path = paths.report(section["html"]) if section.get("html") else None
    if html_path and not html_path.exists():
        html_path = None
    # Embed mtime as a cache-buster query param so the browser fetches the
    # regenerated HTML instead of serving the stale 33MB blob it cached
    # from a previous dry-run.
    html_mtime = int(html_path.stat().st_mtime) if html_path else None

    status = "missing"
    if csv_path and csv_path.exists():
        if total == 0:
            status = "clean"
        elif actions["empty"] > 0 or actions["total"] == 0:
            status = "review" if section["key_col"] else "auto"
        else:
            status = "auto"

    return {
        "key": section["key"],
        "title": section["title"],
        "description": section["description"],
        "script": section["script"],
        "csv": csv_path.name if csv_path else None,
        "csv_path": str(csv_path) if csv_path else None,
        "html": html_path.name if html_path else None,
        "html_mtime": html_mtime,
        "key_col": section["key_col"],
        "apply_supported": section["apply_supported"],
        "status": status,
        "total_rows": total,
        "actions": actions,
        "columns": columns,
        "rows": rows,
    }


def build_trash_state(library: Path) -> dict[str, Any]:
    """Stats for the trash card in the dashboard."""
    trash = Trash(library)
    stats = trash.stats()
    # Surface the most-recent entries so the user can scan at a glance.
    entries = trash.list_entries()
    recent = [
        {
            "timestamp": e.timestamp, "script": e.script, "reason": e.reason,
            "book_id": e.book_id, "title": e.title,
            "trash_path": e.trash_path, "size_bytes": e.size_bytes,
            "exists": e.exists,
        }
        for e in entries[-10:]
    ]
    return {**stats, "recent": recent}


def build_state(paths: LibraryPaths) -> dict[str, Any]:
    return {
        "library": str(paths.library),
        "slug": paths.slug,
        "reports_dir": str(paths.reports_dir),
        "sections": [build_section_state(s, paths) for s in SECTIONS],
        "trash": build_trash_state(paths.library),
        "cards_sections": sorted(CARDS_SECTIONS),
    }


# ---------------------------------------------------------------------------
# Visual cards: section-specific card decoration
# ---------------------------------------------------------------------------
def decorate_card(section_key: str, row: dict[str, str]) -> dict[str, Any]:
    """Turn a CSV row into a card-shaped JSON object.

    Returns at least {row_key, book_id, title, authors, action, decoration},
    where `decoration` is the section-specific fact panel. Sections without
    a registered decorator get a generic dump of the remaining columns.
    """
    book_id_str = row.get("book_id") or ""
    try:
        book_id: int | None = int(book_id_str)
    except ValueError:
        book_id = None

    base: dict[str, Any] = {
        "row_key": book_id_str,
        "book_id": book_id,
        "title": row.get("title", ""),
        "authors": row.get("authors", ""),
        "action": (row.get("action") or "").strip().lower(),
    }

    if section_key == "review_covers":
        base["decoration"] = {
            "type": "cover_review",
            "query": row.get("query", ""),
            "isbn": row.get("isbn", ""),
            "log_file": row.get("log_file", ""),
        }
        return base

    if section_key == "propose_covers":
        # cover_proposals.csv columns: book_id, title, authors, isbn,
        # source_query, staged_path, action. The card pulls the staged
        # cover preview from /staged_covers/<book_id> rather than the
        # book's own (still-missing) cover.jpg.
        base["decoration"] = {
            "type": "cover_proposal",
            "isbn": row.get("isbn", ""),
            "source_query": row.get("source_query", ""),
            "staged_path": row.get("staged_path", ""),
        }
        return base

    if section_key == "verify_authors":
        # classification value space: match / title_changed / authors_changed
        # / both_changed / unresolved. Only the *_changed ones have a
        # writable proposal.
        classification = row.get("classification", "")
        try:
            title_sim = float(row.get("title_sim") or "")
        except ValueError:
            title_sim = None
        try:
            authors_overlap = float(row.get("authors_overlap") or "")
        except ValueError:
            authors_overlap = None
        base["decoration"] = {
            "type": "author_drift",
            "classification": classification,
            "current_title": row.get("current_title", ""),
            "proposed_title": row.get("proposed_title", ""),
            "current_authors": row.get("current_authors", ""),
            "proposed_authors": row.get("proposed_authors", ""),
            "isbn": row.get("isbn", ""),
            "title_sim": title_sim,
            "authors_overlap": authors_overlap,
            "fetch_status": row.get("fetch_status", ""),
        }
        base["title"] = row.get("current_title") or base["title"]
        return base

    if section_key == "recover_titles":
        # Parse [WARN: ...] markers out of the notes column so the UI
        # can render them as red badges instead of a wall of text.
        notes = row.get("notes") or ""
        warnings: list[str] = []
        for chunk in notes.split("["):
            if chunk.startswith("WARN:"):
                # `WARN: text]` — strip the trailing ']'
                w = chunk[len("WARN:"):].split("]", 1)[0].strip()
                if w:
                    warnings.append(w)
        # Confidence is a float 0..1; surface as both raw and clamped.
        conf_raw = row.get("confidence") or ""
        try:
            confidence = max(0.0, min(1.0, float(conf_raw)))
        except ValueError:
            confidence = None
        base["decoration"] = {
            "type": "title_recovery",
            "current_title": row.get("current_title", ""),
            "proposed_title": row.get("proposed_title", ""),
            "current_authors": row.get("current_authors", ""),
            "proposed_authors": row.get("proposed_authors", ""),
            "proposed_isbn": row.get("proposed_isbn", ""),
            "proposed_publisher": row.get("proposed_publisher", ""),
            "proposed_pubdate": row.get("proposed_pubdate", ""),
            "source": row.get("source", ""),
            "confidence": confidence,
            "warnings": warnings,
            "notes": notes,  # full text for tooltip / debugging
        }
        # The card title comes from current_title — override the base
        # row-level title so the card heading reads as the user expects.
        base["title"] = row.get("current_title") or base["title"]
        return base

    if section_key == "delete_candidates":
        base["decoration"] = {
            "type": "garbage",
            "reason": row.get("reason", ""),
            "formats": [f.strip() for f in (row.get("formats") or "").split(",")
                        if f.strip()],
            "book_dir": row.get("book_dir", ""),
        }
        return base

    if section_key == "fix_pipes":
        # CSV columns: book_id, title, current_authors, proposed_authors,
        # action, changed. NB the CSV's "action" column is currently
        # overloaded with fix_pipes' own action_summary (e.g. "rename_pipe")
        # — surface it as the operation type so the user can see what
        # transform will run. The serve.py user-action machinery writes
        # accept/reject into the same column but those values are ignored
        # by fix_pipes --apply (which regenerates fixes from the DB
        # every run).
        base["decoration"] = {
            "type": "author_pipe",
            "current_authors": row.get("current_authors", ""),
            "proposed_authors": row.get("proposed_authors", ""),
            "operation": row.get("action", ""),
            "changed": (row.get("changed") or "").lower() == "yes",
        }
        return base

    if section_key == "fix_year_suffix":
        # CSV columns: book_id, original_title, proposed_title,
        # extracted_year, current_pubdate_year, will_set_pubdate.
        will_set_pubdate = (row.get("will_set_pubdate") or "").lower() == "yes"
        base["decoration"] = {
            "type": "title_year_strip",
            "original_title": row.get("original_title", ""),
            "proposed_title": row.get("proposed_title", ""),
            "extracted_year": row.get("extracted_year", ""),
            "current_pubdate_year": row.get("current_pubdate_year", ""),
            "will_set_pubdate": will_set_pubdate,
        }
        # Override base.title so the card heading shows the title being changed.
        base["title"] = row.get("original_title") or base["title"]
        return base

    if section_key == "fix_isbns":
        # CSV columns: book_id, title, authors, isbn, isbn_type, source,
        # title_is_isbn, existing_identifiers, proposed_identifiers.
        title_is_isbn = (row.get("title_is_isbn") or "").lower() == "yes"
        base["decoration"] = {
            "type": "isbn_claim",
            "isbn": row.get("isbn", ""),
            "isbn_type": row.get("isbn_type", ""),
            "source": row.get("source", ""),
            "title_is_isbn": title_is_isbn,
            "existing_identifiers": row.get("existing_identifiers", ""),
            "proposed_identifiers": row.get("proposed_identifiers", ""),
        }
        return base

    if section_key == "fix_formats":
        kept = [f.strip() for f in (row.get("kept_formats") or "").split(",") if f.strip()]
        prunable = [f.strip() for f in (row.get("prunable_formats") or "").split(",") if f.strip()]
        sizes_mb_str = row.get("sizes_mb") or ""
        try:
            sizes_mb = float(sizes_mb_str)
        except ValueError:
            sizes_mb = 0.0
        base["decoration"] = {
            "type": "format_prune",
            "kept_formats": kept,
            "prunable_formats": prunable,
            "sizes_mb": sizes_mb,
        }
        return base

    # Fallback: surface remaining columns verbatim so the frontend can at
    # least show *something* useful while we add a real decorator later.
    base["decoration"] = {
        "type": "generic",
        "fields": {k: v for k, v in row.items()
                   if k not in {"book_id", "title", "authors", "action"}},
    }
    return base


def build_cards_page(
    section: dict[str, Any], paths: LibraryPaths,
    offset: int, limit: int, status_filter: str | None,
) -> dict[str, Any]:
    """Read the section's CSV and return a paginated, decorated card list.

    `status_filter` filters by action column: 'undecided', 'accept', 'reject',
    or None for all rows.
    """
    # review_covers reads from the most-recent fix_covers audit log
    # instead of a CSV. Every other section flows through the standard
    # csv → decorate → paginate path.
    log_source: str | None = None
    if section["key"] == "review_covers":
        all_rows, log_source = load_review_covers_rows(paths.library, paths)
    else:
        csv_path = resolve_csv(section, paths)
        _, all_rows, _ = read_csv_rows(csv_path, limit=None) if csv_path else ([], [], 0)

    if status_filter == "undecided":
        all_rows = [r for r in all_rows
                    if (r.get("action") or "").strip().lower() not in
                       (ACCEPT_VALUES | {"reject"})]
    elif status_filter == "accept":
        all_rows = [r for r in all_rows
                    if (r.get("action") or "").strip().lower() in ACCEPT_VALUES]
    elif status_filter == "reject":
        all_rows = [r for r in all_rows
                    if (r.get("action") or "").strip().lower() == "reject"]

    total = len(all_rows)
    window = all_rows[offset : offset + limit] if limit > 0 else all_rows[offset:]
    cards = [decorate_card(section["key"], row) for row in window]

    # `apply_via` lets a card view route its Apply button to a SIBLING
    # section's apply route — used by `recover_titles` so its cards page
    # invokes apply_decisions (wired through the `apply_review` section)
    # without having to flatten the two sections into one.
    apply_via = section.get("cards_apply_via") or section["key"]
    apply_via_section = SECTION_BY_KEY.get(apply_via, section)
    return {
        "section": section["key"],
        "title": section["title"],
        "description": section["description"],
        "apply_supported": apply_via_section.get("apply_supported", False),
        "apply_via": apply_via,
        "key_col": section["key_col"],
        "filter": status_filter or "all",
        "offset": offset,
        "limit": limit,
        "total": total,
        "cards": cards,
        # Only set when the source isn't a CSV (currently just
        # review_covers, sourced from an audit log).
        "log_source": log_source,
    }


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------
class CleanupHandler(BaseHTTPRequestHandler):
    # paths injected from main()
    library: Path = Path(DEFAULT_LIBRARY)
    paths: LibraryPaths = get_paths(library)

    def log_message(self, format: str, *args: Any) -> None:
        # Quieter logs; only show errors / non-200s.
        if args and len(args) >= 2:
            try:
                status = int(args[1])
                if 200 <= status < 400:
                    return
            except (ValueError, TypeError):
                pass
        super().log_message(format, *args)

    # -- helpers --
    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(
        self, body: bytes, content_type: str, status: int = 200,
        cache_control: str | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if cache_control is not None:
            self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    # -- routing --
    def do_GET(self) -> None:
        url = urllib.parse.urlparse(self.path)
        path = url.path

        if path == "/" or path == "/index.html":
            self._send_bytes(FRONTEND_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/api/state":
            self._send_json(build_state(self.paths))
            return

        if path.startswith("/covers/"):
            tail = path[len("/covers/"):]
            try:
                book_id = int(tail)
            except ValueError:
                self._send_json({"error": "bad book_id"}, status=400)
                return
            dirs = get_book_dirs(self.library, [book_id])
            rel = dirs.get(book_id)
            if not rel:
                self._send_json({"error": "book not found"}, status=404)
                return
            cover = self.library / rel / "cover.jpg"
            if not cover.exists() or not cover.is_file():
                self._send_json({"error": "no cover"}, status=404)
                return
            # cache for 5 minutes — covers rarely change, and a cards page
            # reload shouldn't re-fetch dozens of identical images.
            self._send_bytes(
                cover.read_bytes(), "image/jpeg",
                cache_control="private, max-age=300",
            )
            return

        if path.startswith("/staged_covers/"):
            # Serve a fetched-but-not-yet-installed cover from the
            # per-library staging dir. Used by /cards/propose_covers to
            # show the candidate the user is being asked to accept.
            tail = path[len("/staged_covers/"):]
            try:
                book_id = int(tail)
            except ValueError:
                self._send_json({"error": "bad book_id"}, status=400)
                return
            staged = self.paths.staging("covers") / f"{book_id}.jpg"
            if not staged.exists() or not staged.is_file():
                self._send_json({"error": "no staged cover"}, status=404)
                return
            self._send_bytes(
                staged.read_bytes(), "image/jpeg",
                cache_control="private, max-age=60",
            )
            return

        if path.startswith("/cards/"):
            section_key = path[len("/cards/"):]
            section = SECTION_BY_KEY.get(section_key)
            if not section or section_key not in CARDS_SECTIONS:
                self._send_json({"error": "no card view for this section"},
                                status=404)
                return
            body = CARDS_HTML.replace("__SECTION_KEY__", section_key) \
                             .replace("__SECTION_TITLE__", section["title"])
            self._send_bytes(body.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path.startswith("/api/cards/"):
            section_key = path[len("/api/cards/"):]
            section = SECTION_BY_KEY.get(section_key)
            if not section or section_key not in CARDS_SECTIONS:
                self._send_json({"error": "no card view for this section"},
                                status=404)
                return
            qs = urllib.parse.parse_qs(url.query)
            def _int_param(name: str, default: int, lo: int, hi: int) -> int:
                try:
                    v = int(qs.get(name, [str(default)])[0])
                except (TypeError, ValueError):
                    return default
                return max(lo, min(hi, v))
            offset = _int_param("offset", 0, 0, 100000)
            limit = _int_param("limit", 50, 1, 200)
            status_filter_raw = (qs.get("filter", ["all"])[0] or "all").lower()
            status_filter = (status_filter_raw
                             if status_filter_raw in
                                ("all", "undecided", "accept", "reject")
                             else "all")
            payload = build_cards_page(
                section, self.paths, offset, limit,
                None if status_filter == "all" else status_filter,
            )
            self._send_json(payload)
            return

        if path.startswith("/reports/"):
            fname = path[len("/reports/"):]
            # Sanitize: no path traversal
            if "/" in fname or ".." in fname or not fname:
                self._send_json({"error": "bad filename"}, status=400)
                return
            file_path = self.paths.reports_dir / fname
            if not file_path.exists() or not file_path.is_file():
                self._send_json({"error": "not found"}, status=404)
                return
            # Best-effort content type
            ct = "text/html; charset=utf-8" if fname.endswith(".html") \
                 else "text/csv; charset=utf-8" if fname.endswith(".csv") \
                 else "text/plain; charset=utf-8"
            # no-store: report files are regenerated by dry-run/apply; serving
            # a stale browser-cached copy makes the dashboard look broken.
            self._send_bytes(file_path.read_bytes(), ct, cache_control="no-store")
            return

        self._send_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:
        url = urllib.parse.urlparse(self.path)
        path = url.path

        if path == "/api/action":
            try:
                payload = json.loads(self._read_body() or b"{}")
            except json.JSONDecodeError:
                self._send_json({"error": "invalid json"}, status=400)
                return
            section_key = payload.get("section")
            row_key = payload.get("key")
            action = (payload.get("action") or "").strip().lower()
            section = SECTION_BY_KEY.get(section_key)
            if not section:
                self._send_json({"error": f"unknown section {section_key!r}"}, status=400)
                return
            if not section["key_col"]:
                self._send_json(
                    {"error": f"section {section_key!r} has no per-row action support"},
                    status=400,
                )
                return
            csv_path = resolve_csv(section, self.paths)
            if not csv_path or not csv_path.exists():
                self._send_json({"error": "no CSV to write"}, status=404)
                return
            try:
                updated = update_csv_action(
                    csv_path, section["key_col"], str(row_key), action,
                )
            except (ValueError, FileNotFoundError) as e:
                self._send_json({"error": str(e)}, status=400)
                return
            self._send_json({"ok": True, "updated": updated,
                             "actions": csv_action_summary(csv_path)})
            return

        if path.startswith("/api/dry_run/"):
            section_key = path[len("/api/dry_run/"):]
            section = SECTION_BY_KEY.get(section_key)
            if not section:
                self._send_json({"error": "unknown section"}, status=404)
                return
            extra = list(section.get("script_extra_args") or [])
            result = run_script(section["script"], self.library, extra)
            self._send_json(result)
            return

        if path.startswith("/api/apply/"):
            section_key = path[len("/api/apply/"):]
            section = SECTION_BY_KEY.get(section_key)
            if not section:
                self._send_json({"error": "unknown section"}, status=404)
                return
            if not section["apply_supported"]:
                self._send_json(
                    {"error": f"{section_key} does not support --apply"}, status=400,
                )
                return
            extra = list(section.get("script_extra_args") or []) + ["--apply"]
            result = run_script(section["script"], self.library, extra)
            self._send_json(result)
            return

        if path == "/api/merge_cluster":
            # Merge a single fix_duplicates cluster by match_key.
            # Body: {"key": "9781234567890", "survivor_id": 1234}  (survivor_id optional)
            # Uses --from-csv fast path: reads cluster from CSV instead of
            # re-discovering all clusters. Typical click <5s instead of ~30s+.
            try:
                payload = json.loads(self._read_body() or b"{}")
            except json.JSONDecodeError:
                self._send_json({"error": "invalid json"}, status=400)
                return
            cluster_key = payload.get("key")
            if not cluster_key:
                self._send_json({"error": "missing 'key'"}, status=400)
                return
            extra_args = [
                "--only-cluster", str(cluster_key),
                "--from-csv", "--no-html",
            ]
            survivor_id = payload.get("survivor_id")
            if survivor_id is not None:
                try:
                    sid = int(survivor_id)
                    extra_args.extend(["--survivor-id", str(sid)])
                except (TypeError, ValueError):
                    self._send_json({"error": "survivor_id must be int"}, status=400)
                    return
            result = run_script("fix_duplicates", self.library, extra_args)
            self._send_json(result)
            return

        if path == "/api/reject_cover":
            # ✗ click on a /cards/review_covers card. Shells out to
            # reject_covers.py so the destructive write stays in a
            # cron-runnable, testable CLI (mirrors /api/trash).
            try:
                payload = json.loads(self._read_body() or b"{}")
            except json.JSONDecodeError:
                self._send_json({"error": "invalid json"}, status=400)
                return
            raw_ids = payload.get("book_ids") or []
            if not isinstance(raw_ids, list) or not raw_ids:
                self._send_json({"error": "book_ids must be a non-empty list"},
                                status=400)
                return
            ids: list[int] = []
            for x in raw_ids:
                try:
                    ids.append(int(x))
                except (TypeError, ValueError):
                    self._send_json({"error": f"bad book_id: {x!r}"}, status=400)
                    return
            if len(ids) > 100:
                self._send_json({"error": "too many ids — cap is 100"},
                                status=400)
                return
            result = run_script("reject_covers", self.library, [
                "--book-ids", ",".join(str(i) for i in ids),
                "--apply", "--json",
            ])
            structured: dict[str, Any] | None = None
            for line in (result.get("stdout") or "").splitlines()[::-1]:
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        structured = json.loads(line)
                        break
                    except json.JSONDecodeError:
                        continue
            self._send_json({**result, "result": structured})
            return

        if path == "/api/trash":
            # One-click trash for garbage records. Shells out to
            # trash_records.py so the destructive write stays in a
            # standalone, cron-runnable, testable script. Body:
            #   {"book_ids": [123, 456], "reason": "garbage"}
            try:
                payload = json.loads(self._read_body() or b"{}")
            except json.JSONDecodeError:
                self._send_json({"error": "invalid json"}, status=400)
                return
            raw_ids = payload.get("book_ids") or []
            if not isinstance(raw_ids, list) or not raw_ids:
                self._send_json({"error": "book_ids must be a non-empty list"},
                                status=400)
                return
            ids: list[int] = []
            for x in raw_ids:
                try:
                    ids.append(int(x))
                except (TypeError, ValueError):
                    self._send_json({"error": f"bad book_id: {x!r}"}, status=400)
                    return
            if len(ids) > 200:
                self._send_json({"error": "too many ids — cap is 200 per call"},
                                status=400)
                return
            reason = (payload.get("reason") or "garbage").strip() or "garbage"
            result = run_script("trash_records", self.library, [
                "--book-ids", ",".join(str(i) for i in ids),
                "--reason", reason,
                "--apply",
                "--json",
            ])
            # trash_records.py prints a JSON line at the end of stdout
            # when --json is set. Pull it out so the frontend has a
            # structured summary in addition to the raw log.
            structured: dict[str, Any] | None = None
            for line in (result.get("stdout") or "").splitlines()[::-1]:
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        structured = json.loads(line)
                        break
                    except json.JSONDecodeError:
                        continue
            self._send_json({**result, "result": structured})
            return

        if path == "/api/trash/empty":
            # Destructive — irreversibly removes the trash directory.
            # Caller is expected to have confirmed via UI prompt.
            trash = Trash(self.library)
            try:
                result = trash.empty()
            except Exception as e:
                self._send_json({"error": f"trash empty failed: {e}"}, status=500)
                return
            self._send_json({"ok": True, **result})
            return

        if path == "/api/merge_batch":
            # Batch-merge first N clusters in a bucket.
            # Body: {"bucket": "safe", "limit": 5, "exact_only": false}
            try:
                payload = json.loads(self._read_body() or b"{}")
            except json.JSONDecodeError:
                self._send_json({"error": "invalid json"}, status=400)
                return
            bucket = payload.get("bucket")
            limit = payload.get("limit")
            exact_only = bool(payload.get("exact_only"))
            if bucket not in ("safe", "glance", "review",
                              "cross_edition", "title_author"):
                self._send_json({"error": f"bad bucket {bucket!r}"}, status=400)
                return
            try:
                n = int(limit)
            except (TypeError, ValueError):
                self._send_json({"error": "limit must be an integer"}, status=400)
                return
            if n < 1 or n > 500:
                self._send_json({"error": "limit must be 1..500"}, status=400)
                return
            # Note: NO --no-html. fix_duplicates --apply now regenerates the
            # report against the post-merge DB at the end of the run, and
            # the dashboard reloads the HTML once it finishes — so we want
            # that HTML fresh.
            extra_args = ["--apply", "--bucket", bucket, "--limit", str(n)]
            if exact_only:
                extra_args.append("--exact-only")
            result = run_script("fix_duplicates", self.library, extra_args)
            self._send_json(result)
            return

        self._send_json({"error": "not found"}, status=404)


# ---------------------------------------------------------------------------
# Frontend (single-page HTML + inline CSS/JS)
# ---------------------------------------------------------------------------
FRONTEND_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Cleanup control panel</title>
<style>
* { box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
       margin: 0; padding: 0; color: #1d1d1f; background: #f5f5f7; font-size: 14px; }
.container { max-width: 1280px; margin: 0 auto; padding: 20px; }
h1 { font-size: 24px; margin: 0 0 4px; }
.subtitle { color: #555; font-size: 13px; margin: 0 0 20px; }
code { font-family: 'SF Mono', Consolas, monospace; background: #ebebed;
       padding: 1px 5px; border-radius: 3px; font-size: 12px; }
nav.toc { background: white; border: 1px solid #d2d2d7; border-radius: 8px;
          padding: 10px 14px; margin-bottom: 16px; display: flex;
          flex-wrap: wrap; gap: 8px; }
nav.toc a { color: #0a84ff; text-decoration: none; font-size: 12px;
            display: inline-flex; align-items: center; gap: 4px; }
nav.toc a:hover { text-decoration: underline; }
.badge { font-size: 11px; padding: 2px 8px; border-radius: 10px;
         font-weight: 600; color: white; white-space: nowrap; }
.badge.clean { background: #34c759; }
.badge.auto { background: #0a84ff; }
.badge.review { background: #ff9500; }
.badge.errors { background: #ff3b30; }
.badge.missing { background: #8e8e93; }
section.card { background: white; border: 1px solid #d2d2d7; border-radius: 8px;
               padding: 14px 18px; margin: 12px 0; scroll-margin-top: 12px; }
section.card header { display: flex; align-items: center; gap: 10px;
                      flex-wrap: wrap; margin-bottom: 6px; }
section.card h2 { margin: 0; font-size: 17px; flex: 0 0 auto; }
section.card .desc { color: #555; font-size: 12px; margin: 4px 0 10px; }
.action-bar { display: flex; gap: 8px; margin: 10px 0; }
button { font-size: 12px; padding: 5px 12px; border-radius: 5px;
         border: 1px solid #d2d2d7; background: white; cursor: pointer;
         font-family: inherit; color: #1d1d1f; }
button:hover { background: #fbfbfd; }
button.primary { background: #0a84ff; color: white; border-color: #0a84ff; }
button.primary:hover { background: #0064d2; }
button.danger { background: #ff3b30; color: white; border-color: #ff3b30; }
button.danger:hover { background: #cc2f26; }
button.green { background: #34c759; color: white; border-color: #34c759; }
button.green:hover { background: #28a745; }
button:disabled { opacity: 0.5; cursor: not-allowed; }
.counts { display: flex; gap: 10px; font-size: 12px; color: #555;
          margin: 8px 0; flex-wrap: wrap; }
.counts span { display: inline-flex; align-items: center; gap: 3px; }
.csv-link { font-size: 12px; color: #0a84ff; }
table.rows { width: 100%; border-collapse: collapse; font-size: 12px;
             margin-top: 10px; }
table.rows th { text-align: left; background: #fbfbfd; padding: 5px 8px;
                border-bottom: 1px solid #d2d2d7; color: #555;
                font-weight: 600; position: sticky; top: 0; }
table.rows td { padding: 4px 8px; border-bottom: 1px solid #f0f0f3;
                vertical-align: top; max-width: 280px;
                overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
table.rows tr.acted-accept { background: #e8f5e9; }
table.rows tr.acted-reject { background: #ffebee; }
.action-cell { white-space: nowrap; }
.action-cell button { padding: 2px 7px; font-size: 11px; margin-right: 2px; }
.output-panel { background: #1d1d1f; color: #e8e8ed; padding: 10px 14px;
                border-radius: 6px; font-family: 'SF Mono', Consolas, monospace;
                font-size: 11px; white-space: pre-wrap; word-break: break-all;
                max-height: 320px; overflow-y: auto; margin-top: 10px;
                display: none; }
.output-panel.show { display: block; }
.toast { position: fixed; bottom: 20px; right: 20px;
         background: #1d1d1f; color: white; padding: 10px 16px;
         border-radius: 6px; font-size: 13px; opacity: 0; transition: opacity 0.2s;
         pointer-events: none; }
.toast.show { opacity: 1; }
.more { font-size: 11px; color: #6e6e73; margin-top: 4px; }
.spinner { display: inline-block; width: 12px; height: 12px;
           border: 2px solid #d2d2d7; border-top-color: #0a84ff;
           border-radius: 50%; animation: spin 0.8s linear infinite;
           vertical-align: middle; }
@keyframes spin { to { transform: rotate(360deg); } }
.empty { color: #6e6e73; font-style: italic; padding: 10px 0; }
.group-header { font-size: 11px; text-transform: uppercase; letter-spacing: 0.08em;
                color: #6e6e73; font-weight: 700; margin: 20px 4px 4px;
                padding-top: 8px; border-top: 1px solid #d2d2d7; }
.group-header:first-child { border-top: none; padding-top: 0; }
</style>
</head>
<body>
<div class="container">
  <h1>Cleanup control panel</h1>
  <p class="subtitle" id="lib-info">loading…</p>
  <nav class="toc" id="toc"></nav>
  <div id="sections"></div>
</div>
<div class="toast" id="toast"></div>
<script>
const STATUS_LABEL = {
  clean: "clean", auto: "auto-applicable", review: "needs review",
  errors: "errors", missing: "not run",
};

let state = null;

async function fetchState() {
  const res = await fetch("/api/state");
  state = await res.json();
  render();
}

function toast(msg, ms = 2200) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.classList.add("show");
  setTimeout(() => t.classList.remove("show"), ms);
}

function render() {
  document.getElementById("lib-info").innerHTML =
    "Library: <code>" + esc(state.library) + "</code> · slug <code>"
    + esc(state.slug) + "</code> · reports <code>" + esc(state.reports_dir) + "</code>";

  // TOC
  const toc = document.getElementById("toc");
  toc.innerHTML = "";
  const cardKeys = new Set(state.cards_sections || []);
  for (const s of state.sections) {
    const a = document.createElement("a");
    a.href = "#" + s.key;
    const cardBadge = (cardKeys.has(s.key) || s.key === "fix_duplicates")
      ? " <span title='visual review available' style='margin-left:4px;'>🖼️</span>"
      : "";
    a.innerHTML = "<span class='badge " + s.status + "'>" + STATUS_LABEL[s.status]
                  + "</span>" + esc(s.title) + cardBadge;
    toc.appendChild(a);
  }

  // Group sections under section headings so 13 dashboard cards don't
  // feel like a wall. The script keys remain the source of truth — this
  // is purely a visual divider.
  const GROUPS = [
    {key: "overview", title: "Overview",
     members: ["audit"]},
    {key: "mechanical", title: "Mechanical fixes",
     members: ["fix_pipes", "fix_year_suffix", "fix_isbns", "fix_series"]},
    {key: "dups", title: "Duplicates",
     members: ["fix_duplicates", "fix_binary_duplicates"]},
    {key: "review", title: "Review queues",
     members: ["recover_titles", "apply_review",
               "verify_authors", "fix_metadata_drift"]},
    {key: "covers_garbage", title: "Covers & garbage",
     members: ["fix_covers", "propose_covers", "install_staged_covers",
               "review_covers", "delete_candidates"]},
    {key: "formats", title: "Format cleanup",
     members: ["fix_formats"]},
  ];
  const sectionByKey = Object.fromEntries(state.sections.map(s => [s.key, s]));
  const placed = new Set();
  const container = document.getElementById("sections");
  container.innerHTML = "";
  for (const g of GROUPS) {
    const present = g.members.filter(k => sectionByKey[k]);
    if (!present.length) continue;
    const h = document.createElement("div");
    h.className = "group-header";
    h.textContent = g.title;
    container.appendChild(h);
    for (const k of present) {
      container.appendChild(renderSection(sectionByKey[k]));
      placed.add(k);
    }
  }
  // Anything we forgot to group falls through at the end.
  for (const s of state.sections) {
    if (!placed.has(s.key)) container.appendChild(renderSection(s));
  }

  // Trash card lives at the bottom.
  if (state.trash) container.appendChild(renderTrash(state.trash));
}

function fmtSize(n) {
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  if (n < 1024 * 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + " MB";
  return (n / 1024 / 1024 / 1024).toFixed(2) + " GB";
}

function renderTrash(t) {
  const card = document.createElement("section");
  card.className = "card";
  card.id = "trash";
  const present = t.entries_present_on_disk || 0;
  const status = present > 0 ? "review" : "clean";
  const recentRows = (t.recent || []).reverse().map(e => {
    const marker = e.exists ? "" : " (already removed)";
    return `<tr><td>${esc(e.timestamp)}</td><td>${esc(e.script)}</td>`
      + `<td>${e.book_id}</td><td>${esc(e.title.slice(0, 60))}${marker}</td>`
      + `<td>${fmtSize(e.size_bytes)}</td></tr>`;
  }).join("");
  card.innerHTML = `
    <header>
      <h2>Trash</h2>
      <span class="badge ${status}">${present} present</span>
      <span class="csv-link">📁 ${esc(t.trash_dir)}</span>
    </header>
    <p class="desc">
      Books merged by fix_duplicates / fix_binary_duplicates have their
      loser directories moved here instead of being deleted. Review what's
      here, then empty when you're satisfied with the merges.
    </p>
    <div class="counts">
      <span>📦 <strong>${present}</strong> entries present on disk</span>
      <span>💾 <strong>${fmtSize(t.total_bytes || 0)}</strong> total</span>
      ${t.oldest ? `<span>🕐 oldest <strong>${esc(t.oldest)}</strong></span>` : ""}
      ${t.newest ? `<span>🕓 newest <strong>${esc(t.newest)}</strong></span>` : ""}
    </div>
    <div class="action-bar">
      <button class="danger" data-action="empty_trash" ${present ? "" : "disabled"}>
        Empty trash (irreversible)
      </button>
    </div>
    <div class="output-panel" id="output-trash"></div>
    ${recentRows ? `<table class="rows"><thead><tr>
        <th>timestamp</th><th>script</th><th>book_id</th><th>title</th><th>size</th>
      </tr></thead><tbody>${recentRows}</tbody></table>
      <div class="more">showing the 10 most recent entries — see manifest.csv for the rest</div>` : ""}
  `;
  return card;
}

function renderSection(s) {
  const card = document.createElement("section");
  card.className = "card";
  card.id = s.key;
  // Append the file's mtime as a query param so the browser doesn't serve a
  // stale cached copy after a fresh dry-run regenerated the report.
  const htmlBust = s.html_mtime ? "?t=" + s.html_mtime : "";
  const csvLink = s.csv
    ? "<a class='csv-link' href='/reports/" + esc(s.csv) + "' target='_blank'>📄 " + esc(s.csv) + "</a>"
    : "";
  const htmlLink = s.html
    ? " <a class='csv-link' href='/reports/" + esc(s.html) + htmlBust + "' target='_blank'>🖼️ " + esc(s.html) + "</a>"
    : "";
  const buttons = [];
  buttons.push("<button data-action='dry_run' data-section='" + esc(s.key)
               + "'>Refresh dry-run</button>");
  if (s.apply_supported) {
    buttons.push("<button class='primary' data-action='apply' data-section='" + esc(s.key)
                 + "'>Apply this step</button>");
  }

  // Visual-card sections (fix_formats etc.) get a prominent CTA pointing
  // at /cards/<key> — the cover-thumbnail review surface, much faster
  // than scanning the CSV row table below.
  const hasCards = (state.cards_sections || []).includes(s.key);
  // For fix_duplicates, surface the visual review HTML as the primary
  // call-to-action — it's where the user does the actual cluster-by-cluster
  // review with covers + per-record survivor pick + per-cluster Merge buttons.
  const isDuplicates = s.key === "fix_duplicates";
  let primaryCTA = "";
  if (hasCards && s.total_rows > 0) {
    primaryCTA = `
      <div style="background:#e3f2fd;border:1px solid #2196f3;border-radius:6px;
                  padding:12px 16px;margin:10px 0;">
        <strong>🖼️ Open visual review →</strong>
        <a href="/cards/${esc(s.key)}" target="_blank"
           style="margin-left:8px;color:#0a84ff;font-weight:600;">${esc(s.title)} cards</a>
        <div style="font-size:12px;color:#555;margin-top:6px;">
          Cover thumbnails for every row, one click to accept or reject.
          Faster than scanning the CSV table below.
        </div>
      </div>
    `;
  } else if (hasCards) {
    // Card surface exists for this section but no rows are available yet —
    // either the dry-run hasn't been run or the section is clean. Surface
    // the affordance anyway so the user knows visual review is the
    // intended workflow once data lands.
    const hint = s.status === "clean"
      ? "Section is currently clean — no rows to review."
      : "Run a dry-run first to populate the card review.";
    primaryCTA = `
      <div style="background:#f5f5f7;border:1px dashed #c0c0c8;border-radius:6px;
                  padding:10px 14px;margin:10px 0;color:#555;font-size:13px;">
        <strong style="color:#1d1d1f;">🖼️ Visual review:</strong>
        <a href="/cards/${esc(s.key)}" target="_blank"
           style="margin-left:6px;color:#0a84ff;">${esc(s.title)} cards</a>
        <span style="margin-left:6px;color:#6e6e73;">— ${esc(hint)}</span>
      </div>
    `;
  } else if (isDuplicates && s.html) {
    primaryCTA = `
      <div style="background:#e3f2fd;border:1px solid #2196f3;border-radius:6px;
                  padding:12px 16px;margin:10px 0;">
        <strong>🖼️ Open the visual review →</strong>
        <a href="/reports/${esc(s.html)}${htmlBust}" target="_blank"
           style="margin-left:8px;color:#0a84ff;font-weight:600;">${esc(s.html)}</a>
        ${s.html_mtime
          ? `<div style="font-size:11px;color:#6e6e73;margin-top:4px;">
              regenerated ${new Date(s.html_mtime * 1000).toLocaleString()}
            </div>`
          : ""}
        <div style="font-size:12px;color:#555;margin-top:6px;">
          Cover thumbnails for every record, click <strong>Make survivor</strong> to override
          the auto-pick, click <strong>Merge this</strong> per cluster.
          Use the <strong>Exact</strong> filter + batch buttons up top to bulk-merge
          obvious duplicates (same format + same size + same content).
        </div>
      </div>
    `;
  } else if (isDuplicates) {
    primaryCTA = `
      <div style="background:#fff3cd;border:1px solid #ffc107;border-radius:6px;
                  padding:12px 16px;margin:10px 0;font-size:13px;">
        Visual review HTML not generated yet. Click <strong>Refresh dry-run</strong>
        below to generate it.
      </div>
    `;
  }

  card.innerHTML = `
    <header>
      <h2>${esc(s.title)}</h2>
      <span class="badge ${s.status}">${STATUS_LABEL[s.status]}</span>
      ${csvLink}${htmlLink}
    </header>
    <p class="desc">${esc(s.description)}</p>
    ${primaryCTA}
    <div class="counts">
      <span>📊 <strong>${s.total_rows}</strong> rows</span>
      <span>✅ <strong>${s.actions.accept}</strong> accepted</span>
      <span>🚫 <strong>${s.actions.reject}</strong> rejected</span>
      <span>⬜ <strong>${s.actions.empty}</strong> undecided</span>
    </div>
    <div class="action-bar">${buttons.join("")}</div>
    <div class="output-panel" id="output-${esc(s.key)}"></div>
  `;

  if (s.rows.length > 0) {
    const table = document.createElement("table");
    table.className = "rows";
    const cols = s.columns.filter(c => c !== "action");
    const showActions = s.key_col && s.columns.includes("action");
    table.innerHTML = "<thead><tr>"
      + (showActions ? "<th>action</th>" : "")
      + cols.map(c => "<th>" + esc(c) + "</th>").join("")
      + "</tr></thead>";
    const tbody = document.createElement("tbody");
    for (const row of s.rows) {
      const tr = document.createElement("tr");
      const currAction = (row.action || "").toLowerCase().trim();
      if (currAction === "accept" || currAction === "yes" || currAction === "y") {
        tr.className = "acted-accept";
      } else if (currAction === "reject") {
        tr.className = "acted-reject";
      }
      if (showActions) {
        const key = row[s.key_col];
        tr.innerHTML = `<td class="action-cell">
            <button class="green" data-action="accept" data-section="${esc(s.key)}" data-key="${esc(key)}">✓</button>
            <button class="danger" data-action="reject" data-section="${esc(s.key)}" data-key="${esc(key)}">✗</button>
            <button data-action="clear" data-section="${esc(s.key)}" data-key="${esc(key)}">−</button>
          </td>`;
      }
      tr.innerHTML += cols.map(c => {
        const v = row[c] || "";
        const truncated = v.length > 80 ? v.slice(0, 77) + "…" : v;
        return `<td title="${esc(v)}">${esc(truncated)}</td>`;
      }).join("");
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    card.appendChild(table);
    if (s.total_rows > s.rows.length) {
      const more = document.createElement("div");
      more.className = "more";
      more.textContent = `showing ${s.rows.length} of ${s.total_rows} rows — see CSV for the rest`;
      card.appendChild(more);
    }
  } else if (s.csv) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "No rows in this report — either nothing to do, or the script hasn't run yet.";
    card.appendChild(empty);
  }

  return card;
}

function esc(s) {
  return String(s == null ? "" : s)
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;");
}

document.addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const action = btn.dataset.action;
  const section = btn.dataset.section;

  if (action === "accept" || action === "reject" || action === "clear") {
    const value = action === "clear" ? "" : action;
    const res = await fetch("/api/action", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({section, key: btn.dataset.key, action: value}),
    });
    const data = await res.json();
    if (data.error) { toast("Error: " + data.error); return; }
    toast(`${value || "cleared"} (${data.updated} row${data.updated !== 1 ? "s" : ""})`);
    fetchState();
    return;
  }

  if (action === "empty_trash") {
    if (!confirm("Empty the trash? This permanently deletes all loser book "
                 + "files that were preserved during previous merges.\\n\\n"
                 + "Make sure you've reviewed and confirmed those merges first. "
                 + "The manifest CSV is preserved separately.")) return;
    btn.disabled = true;
    const out = document.getElementById("output-trash");
    out.classList.add("show");
    out.textContent = "emptying trash...";
    try {
      const res = await fetch("/api/trash/empty", {method: "POST"});
      const data = await res.json();
      if (data.error) {
        out.textContent = "ERROR: " + data.error;
        toast("Error: " + data.error);
      } else {
        out.textContent = `Removed ${data.removed_entries} entries `
                         + `(${(data.removed_bytes / 1024 / 1024).toFixed(1)} MB freed).`;
        toast("Trash emptied");
        fetchState();
      }
    } finally {
      btn.disabled = false;
    }
    return;
  }

  if (action === "dry_run" || action === "apply") {
    const out = document.getElementById("output-" + section);
    out.classList.add("show");
    out.textContent = "running...";
    btn.disabled = true;
    const spinner = document.createElement("span");
    spinner.className = "spinner";
    spinner.style.marginLeft = "8px";
    btn.parentNode.appendChild(spinner);
    try {
      const url = "/api/" + action + "/" + encodeURIComponent(section);
      const res = await fetch(url, {method: "POST"});
      const data = await res.json();
      const lines = [
        "$ " + data.command,
        "[exit " + data.exit_code + " · " + data.elapsed_s + "s]",
        "",
        "--- stdout ---",
        data.stdout || "(empty)",
      ];
      if (data.stderr) {
        lines.push("", "--- stderr ---", data.stderr);
      }
      out.textContent = lines.join("\n");
      toast(`${section} ${action} → exit ${data.exit_code}`);
      fetchState();
    } finally {
      btn.disabled = false;
      spinner.remove();
    }
    return;
  }
});

fetchState();
setInterval(fetchState, 30000);  // background refresh every 30s
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Visual cards page (one HTML template shared across CARDS_SECTIONS).
# The page fetches /api/cards/<section> and renders a cover-thumbnail card
# per row with section-specific decoration. Section key is templated in
# at request time so the same HTML works for every card-enabled section.
# ---------------------------------------------------------------------------
CARDS_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>__SECTION_TITLE__ — visual review</title>
<style>
* { box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
       margin: 0; padding: 0; color: #1d1d1f; background: #f5f5f7; font-size: 14px; }
.topbar { background: white; border-bottom: 1px solid #d2d2d7;
          padding: 12px 24px; position: sticky; top: 0; z-index: 10;
          display: flex; gap: 14px; align-items: center; flex-wrap: wrap; }
.topbar h1 { font-size: 17px; margin: 0; flex: 0 0 auto; }
.topbar .crumb { color: #6e6e73; font-size: 12px; }
.topbar a { color: #0a84ff; text-decoration: none; font-size: 12px; }
.topbar a:hover { text-decoration: underline; }
.filters { display: flex; gap: 4px; margin-left: auto; }
.filters button { font-size: 12px; padding: 5px 10px; border: 1px solid #d2d2d7;
                  background: white; border-radius: 5px; cursor: pointer; }
.filters button.active { background: #0a84ff; color: white; border-color: #0a84ff; }
.apply-bar { padding: 10px 24px; background: #fffbe6; border-bottom: 1px solid #f0e0a0;
             font-size: 13px; display: flex; gap: 12px; align-items: center; }
.apply-bar button { font-size: 13px; padding: 6px 14px; border-radius: 5px;
                    background: #0a84ff; color: white; border: 1px solid #0a84ff;
                    cursor: pointer; font-weight: 600; }
.apply-bar button:disabled { opacity: 0.5; cursor: not-allowed; }
.grid { padding: 16px 24px; display: grid;
        grid-template-columns: repeat(auto-fill, minmax(420px, 1fr)); gap: 14px; }
.card { background: white; border: 1px solid #d2d2d7; border-radius: 8px;
        padding: 12px; display: grid; grid-template-columns: 80px 1fr auto;
        gap: 12px; align-items: start; transition: opacity 0.15s; }
.card.acted-accept { background: #f1f8f4; border-color: #34c759; }
.card.acted-reject { background: #fdf3f2; border-color: #ff3b30; }
.cover { width: 80px; height: 120px; background: #ebebed; border-radius: 4px;
         object-fit: cover; display: block; }
.cover.missing { display: flex; align-items: center; justify-content: center;
                 color: #8e8e93; font-size: 11px; text-align: center; }
.meta { min-width: 0; }
.meta .title { font-weight: 600; font-size: 14px; margin-bottom: 2px;
               word-wrap: break-word; }
.meta .authors { color: #6e6e73; font-size: 12px; margin-bottom: 8px;
                 word-wrap: break-word; }
.badges { display: flex; gap: 4px; flex-wrap: wrap; }
.fmt { font-size: 11px; padding: 2px 8px; border-radius: 10px;
       font-weight: 600; font-family: 'SF Mono', Consolas, monospace; }
.fmt.keep { background: #d8f1de; color: #176430; }
.fmt.drop { background: #fcdcdb; color: #a01a13; text-decoration: line-through; }
.garbage-reason { display: inline-block; font-size: 11px; padding: 2px 8px;
                  border-radius: 10px; font-weight: 600; background: #fcdcdb;
                  color: #a01a13; margin-bottom: 6px; }
.path { font-family: 'SF Mono', Consolas, monospace; font-size: 10px;
        color: #6e6e73; word-break: break-all; margin-top: 4px; }
.actions button.trash { color: #a01a13; border-color: #ff3b30; }
.actions button.trash:hover { background: #ff3b30; color: white; }
.card.trashed { opacity: 0.3; pointer-events: none; }
/* Title-recovery decoration: stacked before/after rows + confidence bar */
.diff-row { display: grid; grid-template-columns: 60px 1fr; gap: 6px;
            font-size: 12px; margin-bottom: 3px; line-height: 1.3; }
.diff-row .label { color: #6e6e73; font-size: 10px; text-transform: uppercase;
                   letter-spacing: 0.04em; padding-top: 1px; }
.diff-row.was { color: #6e6e73; }
.diff-row.was .label { color: #a01a13; }
.diff-row.now { color: #1d1d1f; font-weight: 500; }
.diff-row.now .label { color: #176430; }
.diff-row.unchanged { color: #6e6e73; }
.diff-row.unchanged .label { color: #8e8e93; }
.conf-bar { display: inline-block; width: 90px; height: 6px; border-radius: 3px;
            background: #ebebed; vertical-align: middle; overflow: hidden;
            margin-left: 6px; }
.conf-bar > span { display: block; height: 100%; background: #34c759;
                   border-radius: 3px; }
.conf-bar.low > span { background: #ff9500; }
.conf-bar.very-low > span { background: #ff3b30; }
.deco-row { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 6px;
            font-size: 11px; align-items: center; color: #555; }
.source-badge { background: #e3f2fd; color: #0a4d96; padding: 1px 8px;
                border-radius: 10px; font-weight: 600;
                font-family: 'SF Mono', Consolas, monospace; }
.warn-badge { background: #fff3cd; color: #856404; padding: 1px 8px;
              border-radius: 10px; font-weight: 600; }
/* Author-drift classification badges — colour-coded by severity. */
.class-badge { font-size: 11px; padding: 2px 8px; border-radius: 10px;
               font-weight: 600;
               font-family: 'SF Mono', Consolas, monospace; }
.class-badge.match { background: #d8f1de; color: #176430; }
.class-badge.title_changed { background: #fff3cd; color: #856404; }
.class-badge.authors_changed { background: #fcdcdb; color: #a01a13; }
.class-badge.both_changed { background: #fcdcdb; color: #a01a13; }
.class-badge.unresolved { background: #ebebed; color: #6e6e73; }
.deco { font-size: 12px; margin-top: 8px; color: #555; }
.deco strong { color: #1d1d1f; }
.actions { display: flex; flex-direction: column; gap: 4px; }
.actions button { font-size: 13px; padding: 5px 8px; border-radius: 4px;
                  border: 1px solid #d2d2d7; background: white; cursor: pointer;
                  font-family: inherit; min-width: 38px; }
.actions button.accept { color: #176430; border-color: #34c759; }
.actions button.accept:hover, .actions button.accept.on { background: #34c759; color: white; }
.actions button.reject { color: #a01a13; border-color: #ff3b30; }
.actions button.reject:hover, .actions button.reject.on { background: #ff3b30; color: white; }
.actions button.clear { color: #6e6e73; }
.pagination { padding: 14px 24px; display: flex; gap: 10px; align-items: center;
              justify-content: center; font-size: 13px; }
.pagination button { padding: 6px 14px; }
.toast { position: fixed; bottom: 20px; right: 20px; background: #1d1d1f;
         color: white; padding: 10px 16px; border-radius: 6px; font-size: 13px;
         opacity: 0; transition: opacity 0.2s; pointer-events: none; z-index: 20; }
.toast.show { opacity: 1; }
.empty { padding: 40px; text-align: center; color: #6e6e73; }
.output { margin: 0 24px 16px; background: #1d1d1f; color: #e8e8ed; padding: 12px;
          border-radius: 6px; font-family: 'SF Mono', Consolas, monospace;
          font-size: 11px; white-space: pre-wrap; max-height: 320px;
          overflow-y: auto; display: none; }
.output.show { display: block; }
</style>
</head>
<body>
<div class="topbar">
  <h1>__SECTION_TITLE__</h1>
  <span class="crumb">visual review</span>
  <a href="/">← back to dashboard</a>
  <div class="filters">
    <button data-filter="all" class="active">All</button>
    <button data-filter="undecided">Undecided</button>
    <button data-filter="accept">Accepted</button>
    <button data-filter="reject">Rejected</button>
  </div>
</div>
<div class="apply-bar" id="apply-bar" style="display:none">
  <span id="apply-bar-text">…</span>
  <button id="apply-btn">Apply accepted rows</button>
</div>
<div id="output" class="output"></div>
<div id="grid" class="grid"></div>
<div class="pagination">
  <button id="prev">← prev</button>
  <span id="page-info">…</span>
  <button id="next">next →</button>
</div>
<div class="toast" id="toast"></div>
<script>
const SECTION = "__SECTION_KEY__";
const PAGE_SIZE = 60;
let state = { offset: 0, filter: "all", total: 0, cards: [],
               apply_supported: false, apply_via: SECTION };

function esc(s) {
  return String(s == null ? "" : s)
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;");
}
function toast(msg, ms = 1800) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.classList.add("show");
  setTimeout(() => t.classList.remove("show"), ms);
}

async function load() {
  const url = `/api/cards/${SECTION}?offset=${state.offset}&limit=${PAGE_SIZE}&filter=${state.filter}`;
  const res = await fetch(url);
  const data = await res.json();
  state.total = data.total;
  let cards = data.cards || [];
  // For cover_review, hide any book_ids the user has already locally
  // dismissed via ✓. State lives in localStorage so it survives reloads
  // until the next fix_covers run produces a different log file (at
  // which point the dismissals naturally cycle out — different IDs).
  if (cards.length && cards[0].decoration
      && cards[0].decoration.type === "cover_review") {
    const stateKey = "cover-review-dismissed:" + SECTION;
    let dismissed = [];
    try { dismissed = JSON.parse(localStorage.getItem(stateKey) || "[]"); }
    catch (e) { dismissed = []; }
    const dismissedSet = new Set(dismissed.map(x => parseInt(x)));
    cards = cards.filter(c => !dismissedSet.has(c.book_id));
  }
  state.cards = cards;
  state.apply_supported = !!data.apply_supported;
  state.apply_via = data.apply_via || SECTION;
  render();
}

function renderCard(c) {
  const card = document.createElement("div");
  card.className = "card";
  if (c.action === "accept" || c.action === "yes" || c.action === "y") {
    card.classList.add("acted-accept");
  } else if (c.action === "reject") {
    card.classList.add("acted-reject");
  }

  // propose_covers cards show the STAGED candidate (not-yet-installed)
  // rather than the book's still-missing cover.jpg.
  const coverEndpoint = (c.decoration && c.decoration.type === "cover_proposal")
    ? "/staged_covers/"
    : "/covers/";
  const coverHtml = c.book_id != null
    ? `<img class="cover" src="${coverEndpoint}${c.book_id}" alt=""
            onerror="this.replaceWith(Object.assign(document.createElement('div'),
                                                    {className:'cover missing',textContent:'no cover'}))">`
    : `<div class="cover missing">no id</div>`;

  // Section-specific decoration block
  let decoHtml = "";
  const d = c.decoration || {};
  if (d.type === "format_prune") {
    const keep = (d.kept_formats || []).map(f =>
      `<span class="fmt keep">${esc(f)}</span>`).join("");
    const drop = (d.prunable_formats || []).map(f =>
      `<span class="fmt drop">${esc(f)}</span>`).join("");
    decoHtml = `
      <div class="badges">${keep}${drop}</div>
      <div class="deco">drop <strong>${esc((d.prunable_formats||[]).join(", "))}</strong>
           · save <strong>${(d.sizes_mb || 0).toFixed(1)} MB</strong></div>
    `;
  } else if (d.type === "author_drift") {
    // Authors are the primary diff for this section. Title comes
    // along when classification is title_changed or both_changed.
    const cls = d.classification || "";
    const authorsChanged = cls === "authors_changed" || cls === "both_changed";
    const titleChanged = cls === "title_changed" || cls === "both_changed";
    const authorRows = authorsChanged
      ? `<div class="diff-row was"><span class="label">was</span><span>${esc(d.current_authors || "(blank)")}</span></div>
         <div class="diff-row now"><span class="label">now</span><span>${esc(d.proposed_authors || "(blank)")}</span></div>`
      : `<div class="diff-row unchanged"><span class="label">authors</span><span>${esc(d.current_authors || "(blank)")}</span></div>`;
    const titleRows = titleChanged
      ? `<div class="diff-row was"><span class="label">was</span><span>${esc(d.current_title || "(blank)")}</span></div>
         <div class="diff-row now"><span class="label">now</span><span>${esc(d.proposed_title || "(blank)")}</span></div>`
      : `<div class="diff-row unchanged"><span class="label">title</span><span>${esc(d.current_title || "(blank)")}</span></div>`;
    // Similarity bars. authors_overlap tends to be the more diagnostic
    // signal — surface both, with title above authors to match the
    // diff-row order.
    function _bar(v) {
      if (v == null) return "";
      const cls = v < 0.5 ? "very-low" : (v < 0.8 ? "low" : "");
      return `<span class="conf-bar ${cls}"><span style="width:${(v * 100).toFixed(0)}%"></span></span>`;
    }
    const sims = [];
    if (d.title_sim != null) {
      sims.push(`<span title="title similarity ${d.title_sim.toFixed(2)}">title ${_bar(d.title_sim)}</span>`);
    }
    if (d.authors_overlap != null) {
      sims.push(`<span title="authors overlap ${d.authors_overlap.toFixed(2)}">authors ${_bar(d.authors_overlap)}</span>`);
    }
    const isbnTag = d.isbn ? `<span class="source-badge">isbn ${esc(d.isbn)}</span>` : "";
    decoHtml = `
      ${titleRows}
      ${authorRows}
      <div class="deco-row">
        ${cls ? `<span class="class-badge ${esc(cls)}">${esc(cls)}</span>` : ""}
        ${isbnTag}
        ${sims.join("")}
      </div>
    `;
  } else if (d.type === "title_recovery") {
    // Stack current vs proposed for both title and authors. If they
    // match (nothing actually changed for that field), collapse to one
    // greyed-out "unchanged" row.
    const titleChanged = (d.current_title || "") !== (d.proposed_title || "")
                         && (d.proposed_title || "").length > 0;
    const authorsChanged = (d.current_authors || "") !== (d.proposed_authors || "")
                           && (d.proposed_authors || "").length > 0;
    const titleRows = titleChanged
      ? `<div class="diff-row was"><span class="label">was</span><span>${esc(d.current_title || "(blank)")}</span></div>
         <div class="diff-row now"><span class="label">now</span><span>${esc(d.proposed_title)}</span></div>`
      : `<div class="diff-row unchanged"><span class="label">title</span><span>${esc(d.current_title || "(blank)")}</span></div>`;
    const authorRows = authorsChanged
      ? `<div class="diff-row was"><span class="label">was</span><span>${esc(d.current_authors || "(blank)")}</span></div>
         <div class="diff-row now"><span class="label">now</span><span>${esc(d.proposed_authors)}</span></div>`
      : `<div class="diff-row unchanged"><span class="label">authors</span><span>${esc(d.current_authors || "(blank)")}</span></div>`;
    const conf = (d.confidence == null) ? null : d.confidence;
    const confClass = conf == null ? "" : (conf < 0.5 ? " very-low" : (conf < 0.75 ? " low" : ""));
    const confHtml = conf == null ? "" : `
      <span title="confidence ${conf.toFixed(2)}">
        <span class="conf-bar${confClass}"><span style="width:${(conf * 100).toFixed(0)}%"></span></span>
      </span>`;
    const warnings = (d.warnings || []).map(w =>
      `<span class="warn-badge" title="${esc(w)}">⚠ ${esc(w.length > 30 ? w.slice(0, 27) + '…' : w)}</span>`
    ).join("");
    const extras = [];
    if (d.proposed_isbn) extras.push(`isbn ${esc(d.proposed_isbn)}`);
    if (d.proposed_publisher) extras.push(esc(d.proposed_publisher));
    if (d.proposed_pubdate) extras.push(esc(d.proposed_pubdate).slice(0, 10));
    decoHtml = `
      ${titleRows}
      ${authorRows}
      <div class="deco-row">
        ${d.source ? `<span class="source-badge">${esc(d.source)}</span>` : ""}
        ${confHtml}
        ${warnings}
      </div>
      ${extras.length ? `<div class="deco">${extras.join(" · ")}</div>` : ""}
    `;
  } else if (d.type === "cover_review") {
    const q = d.query ? `<div class="deco"><strong>query:</strong> ${esc(d.query)}</div>` : "";
    const isbnTag = d.isbn ? `<span class="source-badge">isbn ${esc(d.isbn)}</span>` : "";
    decoHtml = `
      <div class="deco-row">${isbnTag}</div>
      ${q}
      <div class="deco" style="font-size:11px;color:#8e8e93;margin-top:6px;">
        Click ✓ to confirm this is the right cover, or ✗ to revert the install.
      </div>
    `;
  } else if (d.type === "cover_proposal") {
    // propose_covers: a candidate has been fetched into staging but NOT
    // installed. Accept ⇒ install on next "Apply this step"; reject ⇒
    // drop the staged file.
    const q = d.source_query
      ? `<div class="deco"><strong>query:</strong> ${esc(d.source_query)}</div>`
      : "";
    const isbnTag = d.isbn
      ? `<span class="source-badge">isbn ${esc(d.isbn)}</span>`
      : "";
    decoHtml = `
      <div class="deco-row">${isbnTag}<span class="source-badge">staged</span></div>
      ${q}
      <div class="deco" style="font-size:11px;color:#8e8e93;margin-top:6px;">
        Candidate cover fetched and waiting. ✓ to install on next apply,
        ✗ to drop the staged file.
      </div>
    `;
  } else if (d.type === "garbage") {
    const fmts = (d.formats || []).map(f =>
      `<span class="fmt drop">${esc(f)}</span>`).join("");
    decoHtml = `
      <div class="garbage-reason">${esc(d.reason || "garbage")}</div>
      <div class="badges">${fmts}</div>
      ${d.book_dir ? `<div class="path">${esc(d.book_dir)}</div>` : ""}
    `;
  } else if (d.type === "author_pipe") {
    // fix_pipes: 'Name| Credential' → 'Name, Credential' (or merged authors).
    const opTag = d.operation
      ? `<span class="source-badge">${esc(d.operation)}</span>`
      : "";
    decoHtml = `
      <div class="diff-row was"><span class="label">was</span><span>${esc(d.current_authors || "(blank)")}</span></div>
      <div class="diff-row now"><span class="label">now</span><span>${esc(d.proposed_authors || "(blank)")}</span></div>
      <div class="deco-row">${opTag}</div>
    `;
  } else if (d.type === "title_year_strip") {
    // fix_year_suffix: strip trailing (YYYY) from titles.
    const yearTag = d.extracted_year
      ? `<span class="source-badge">year ${esc(d.extracted_year)}</span>`
      : "";
    const pubdateNote = d.will_set_pubdate
      ? `<span class="warn-badge" title="will populate pubdate">⚠ also sets pubdate=${esc(d.extracted_year)}-01-01</span>`
      : "";
    decoHtml = `
      <div class="diff-row was"><span class="label">was</span><span>${esc(d.original_title || "(blank)")}</span></div>
      <div class="diff-row now"><span class="label">now</span><span>${esc(d.proposed_title || "(blank)")}</span></div>
      <div class="deco-row">${yearTag}${pubdateNote}</div>
    `;
  } else if (d.type === "isbn_claim") {
    // fix_isbns: claim ISBN from filename/path/title-is-isbn. Wrong ISBN
    // propagates to covers + verify_authors so this is the highest-risk
    // mechanical fix — surface the source and existing identifiers loudly.
    const titleIsIsbnWarn = d.title_is_isbn
      ? `<span class="warn-badge" title="title was the ISBN itself">⚠ title-is-isbn</span>`
      : "";
    const sourceTag = d.source
      ? `<span class="source-badge">${esc(d.source)}</span>`
      : "";
    const typeTag = d.isbn_type
      ? `<span class="source-badge">${esc(d.isbn_type)}</span>`
      : "";
    decoHtml = `
      <div class="diff-row was"><span class="label">was</span><span>${esc(d.existing_identifiers || "(none)")}</span></div>
      <div class="diff-row now"><span class="label">now</span><span>${esc(d.proposed_identifiers || "(blank)")}</span></div>
      <div class="deco-row">
        <span class="source-badge">isbn ${esc(d.isbn || "")}</span>
        ${typeTag}${sourceTag}${titleIsIsbnWarn}
      </div>
    `;
  } else if (d.fields) {
    decoHtml = Object.entries(d.fields)
      .filter(([k, v]) => v && v.length)
      .map(([k, v]) => `<div class="deco"><strong>${esc(k)}:</strong> ${esc(v).slice(0, 200)}</div>`)
      .join("");
  }

  // Per-section action buttons:
  //   garbage      → single Trash button (one-click destructive)
  //   cover_review → ✓ Looks right (no-op, marks reviewed locally) and
  //                  ✗ revert (POST /api/reject_cover)
  //   default      → accept / reject / clear
  const isGarbage = d.type === "garbage";
  const isCoverReview = d.type === "cover_review";
  const isAccept = card.classList.contains("acted-accept");
  const isReject = card.classList.contains("acted-reject");
  let actionsHtml;
  if (isGarbage) {
    actionsHtml = `<button class="trash" data-action="trash" data-key="${esc(c.row_key)}"
               title="Move book dir to .cleanup-trash/, drop DB row">
         🗑 Trash
       </button>`;
  } else if (isCoverReview) {
    actionsHtml = `
      <button class="accept" data-action="cover_ok" data-key="${esc(c.row_key)}"
              title="Looks right — dismiss from review queue">✓</button>
      <button class="reject" data-action="cover_reject" data-key="${esc(c.row_key)}"
              title="Wrong cover — trash and clear has_cover">✗</button>`;
  } else {
    actionsHtml = `<button class="accept ${isAccept ? "on" : ""}" data-action="accept" data-key="${esc(c.row_key)}">✓</button>
       <button class="reject ${isReject ? "on" : ""}" data-action="reject" data-key="${esc(c.row_key)}">✗</button>
       <button class="clear" data-action="clear" data-key="${esc(c.row_key)}">−</button>`;
  }

  card.innerHTML = `
    ${coverHtml}
    <div class="meta">
      <div class="title">${esc(c.title || "(untitled)")}</div>
      <div class="authors">${esc(c.authors || "")}</div>
      ${decoHtml}
    </div>
    <div class="actions">${actionsHtml}</div>
  `;
  return card;
}

function render() {
  const grid = document.getElementById("grid");
  grid.innerHTML = "";
  if (!state.cards.length) {
    const e = document.createElement("div");
    e.className = "empty";
    e.textContent = state.total === 0
      ? "No rows for this section yet. Run the dry-run from the dashboard."
      : "No rows match the current filter.";
    grid.appendChild(e);
  } else {
    for (const c of state.cards) grid.appendChild(renderCard(c));
  }

  const end = Math.min(state.offset + state.cards.length, state.total);
  document.getElementById("page-info").textContent =
    state.total === 0 ? "0 rows"
      : `${state.offset + 1}–${end} of ${state.total}`;
  document.getElementById("prev").disabled = state.offset === 0;
  document.getElementById("next").disabled = end >= state.total;

  // Filter button highlight
  for (const b of document.querySelectorAll(".filters button")) {
    b.classList.toggle("active", b.dataset.filter === state.filter);
  }

  // Apply bar
  if (state.apply_supported) {
    document.getElementById("apply-bar").style.display = "";
    const via = state.apply_via;
    const route = via === SECTION
      ? `<code>${esc(via)}</code>`
      : `the <code>${esc(via)}</code> apply route`;
    document.getElementById("apply-bar-text").innerHTML =
      `${state.total} row(s) match the current filter. Apply will run`
      + ` ${route} across all rows marked <strong>accept</strong> in the`
      + ` CSV (regardless of filter).`;
  }
}

document.getElementById("grid").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const action = btn.dataset.action;
  const key = btn.dataset.key;
  const card = btn.closest(".card");

  if (action === "cover_ok") {
    // Local-only dismissal: stash the book_id in localStorage so the
    // same cover doesn't reappear on next dashboard load. Cleared
    // automatically the next time fix_covers runs (different log file).
    const stateKey = "cover-review-dismissed:" + SECTION;
    let dismissed = [];
    try { dismissed = JSON.parse(localStorage.getItem(stateKey) || "[]"); }
    catch (e) { dismissed = []; }
    dismissed.push(parseInt(key));
    localStorage.setItem(stateKey, JSON.stringify(dismissed));
    card.classList.add("trashed");  // reuse the fade-out style
    toast(`Dismissed #${key}`);
    return;
  }

  if (action === "cover_reject") {
    const title = card.querySelector(".title").textContent;
    if (!confirm(`Revert the cover install for "${title}"?\n\n`
                 + `cover.jpg will be moved to .cleanup-trash/ and `
                 + `has_cover cleared. Recoverable via undo.py.`)) return;
    btn.disabled = true;
    btn.textContent = "⏳";
    try {
      const res = await fetch("/api/reject_cover", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({book_ids: [parseInt(key)]}),
      });
      const data = await res.json();
      const r = data.result || {};
      if (data.exit_code !== 0 || !r.ok) {
        toast("Reject failed — see output");
        document.getElementById("output").classList.add("show");
        document.getElementById("output").textContent =
          "$ " + data.command + "\n[exit " + data.exit_code + "]\n\n"
          + (data.stdout || "") + "\n--- stderr ---\n" + (data.stderr || "");
        btn.disabled = false;
        btn.textContent = "✗";
        return;
      }
      card.classList.add("trashed");
      toast(`Reverted #${key}`);
    } catch (err) {
      toast("Network error");
      btn.disabled = false;
      btn.textContent = "✗";
    }
    return;
  }

  if (action === "trash") {
    const title = card.querySelector(".title").textContent;
    if (!confirm(`Trash "${title}"?\n\nThe whole book directory will be `
                 + `moved to .cleanup-trash/ and the DB row removed. `
                 + `Recoverable via undo.py.`)) return;
    btn.disabled = true;
    btn.textContent = "⏳ trashing…";
    try {
      const res = await fetch("/api/trash", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({book_ids: [parseInt(key)], reason: "garbage"}),
      });
      const data = await res.json();
      const r = data.result || {};
      if (data.exit_code !== 0 || !r.ok) {
        toast("Trash failed — see output");
        document.getElementById("output").classList.add("show");
        document.getElementById("output").textContent =
          "$ " + data.command + "\n[exit " + data.exit_code + "]\n\n"
          + (data.stdout || "") + "\n--- stderr ---\n" + (data.stderr || "");
        btn.disabled = false;
        btn.textContent = "🗑 Trash";
        return;
      }
      card.classList.add("trashed");
      toast(`Trashed #${key}`);
    } catch (err) {
      toast("Network error");
      btn.disabled = false;
      btn.textContent = "🗑 Trash";
    }
    return;
  }

  const value = action === "clear" ? "" : action;
  const res = await fetch("/api/action", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({section: SECTION, key, action: value}),
  });
  const data = await res.json();
  if (data.error) { toast("Error: " + data.error); return; }
  toast(`${value || "cleared"}`);
  // Local update: rerender just this card. Cheap and avoids round-trip.
  card.classList.remove("acted-accept", "acted-reject");
  if (value === "accept") card.classList.add("acted-accept");
  if (value === "reject") card.classList.add("acted-reject");
  for (const b of card.querySelectorAll("button[data-action]")) {
    b.classList.toggle("on", b.dataset.action === value);
  }
});

document.querySelector(".filters").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-filter]");
  if (!btn) return;
  state.filter = btn.dataset.filter;
  state.offset = 0;
  load();
});

document.getElementById("prev").addEventListener("click", () => {
  state.offset = Math.max(0, state.offset - PAGE_SIZE);
  load();
});
document.getElementById("next").addEventListener("click", () => {
  state.offset += PAGE_SIZE;
  load();
});

document.getElementById("apply-btn").addEventListener("click", async () => {
  if (!confirm("Run `" + SECTION + " --apply` against all rows marked"
               + " 'accept' in the CSV?\n\nThis will move files to"
               + " .cleanup-trash/ and remove them from the Calibre DB."
               + " Recoverable via undo.py.")) return;
  const btn = document.getElementById("apply-btn");
  btn.disabled = true;
  const out = document.getElementById("output");
  out.classList.add("show");
  out.textContent = "running...";
  try {
    const res = await fetch("/api/apply/" + (state.apply_via || SECTION),
                            {method: "POST"});
    const data = await res.json();
    const lines = [
      "$ " + data.command,
      "[exit " + data.exit_code + " · " + data.elapsed_s + "s]",
      "",
      "--- stdout ---",
      data.stdout || "(empty)",
    ];
    if (data.stderr) lines.push("", "--- stderr ---", data.stderr);
    out.textContent = lines.join("\n");
    toast("apply → exit " + data.exit_code);
    load();
  } finally {
    btn.disabled = false;
  }
});

load();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(
        description="Localhost interactive control panel for the cleanup pipeline."
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true",
                        help="Don't auto-open the dashboard in the default browser.")
    args = parser.parse_args()

    library = Path(args.library)
    paths = get_paths(library)

    if not (library / "metadata.db").exists():
        print(f"ERROR: metadata.db not found at {library}/metadata.db", file=sys.stderr)
        return 1

    # Inject runtime state into the handler class.
    CleanupHandler.library = library
    CleanupHandler.paths = paths

    url = f"http://127.0.0.1:{args.port}/"
    print(f"library:  {library}  (slug: {paths.slug})")
    print(f"reports:  {paths.reports_dir}")
    print(f"serving:  {url}")
    print(f"NOTE: bound to 127.0.0.1 only — never exposed to the network.")
    print(f"      Press Ctrl-C to stop.")
    print()

    if not args.no_browser:
        # Open browser in a daemon thread so it doesn't block server startup.
        def open_browser() -> None:
            time.sleep(0.3)
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=open_browser, daemon=True).start()

    # Bind to localhost only — never expose to the network.
    server = ThreadingHTTPServer(("127.0.0.1", args.port), CleanupHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down.")
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
