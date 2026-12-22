#!/usr/bin/env python3
"""
fix_pipes.py — Repair the pipe-in-author bug in a Calibre library.

Some authors in the library are stored with `|` instead of `,` (or instead
of being separate author records). This script parses each affected entry,
classifies what the pipe was doing, and applies the right fix via calibredb.

Three transformations are recognized:
  - sort_form_swap     : "Lastname| Firstname"        -> "Firstname Lastname"
  - credential_attach  : "Name| Credential"           -> "Name, Credential"
  - split_N_authors    : "A| B| C"                    -> [A, B, C]
  ...with credentials (Ph.D., Jr., M.D., etc.) attached to the preceding name
  when they appear in a multi-author list.

Default mode is DRY-RUN: prints proposed changes and writes a CSV report,
but doesn't touch the database. Pass --apply to actually write.

Usage:
    python3 cleanup/fix_pipes.py                       # dry-run
    python3 cleanup/fix_pipes.py --apply               # live write
    python3 cleanup/fix_pipes.py --limit 20            # only process 20 books
    python3 cleanup/fix_pipes.py --apply --skip-check  # bypass calibre-web check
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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.safety import (
    safe_write_context,
    CalibreWebRunningError,
    BackupError,
)
from lib.calibredb import CalibreDB, find_calibredb
from lib.paths import get_paths
from lib.audit_log import AuditLog


DEFAULT_LIBRARY = "/path/to/Calibre Library"

# Tokens that, when found between pipes/commas, attach to the preceding name
# rather than being treated as a separate author.
CREDENTIALS_NORMALIZED = {
    "jr", "sr", "ii", "iii", "iv", "v",
    "phd", "md", "psyd", "edd", "dvm", "dds", "do",
    "mba", "bsc", "msc", "ma", "ba", "bs", "msee",
    "esq", "cpa", "rn", "lpn", "lcsw", "lpc",
}

# Display form for normalized credentials.
PRETTY = {
    "phd": "Ph.D.", "md": "M.D.", "psyd": "Psy.D.",
    "edd": "Ed.D.", "dvm": "D.V.M.", "dds": "D.D.S.", "do": "D.O.",
    "jr": "Jr.", "sr": "Sr.",
    "ii": "II", "iii": "III", "iv": "IV", "v": "V",
    "mba": "MBA", "bsc": "BSc", "msc": "MSc", "msee": "MSEE",
    "ma": "M.A.", "ba": "B.A.", "bs": "B.S.",
    "esq": "Esq.", "cpa": "CPA",
    "rn": "RN", "lpn": "LPN", "lcsw": "LCSW", "lpc": "LPC",
}


def _normalize(token: str) -> str:
    return token.strip().lower().replace(".", "").replace(" ", "")


def is_credential(token: str) -> bool:
    return _normalize(token) in CREDENTIALS_NORMALIZED


def prettify(token: str) -> str:
    return PRETTY.get(_normalize(token), token.strip())


@dataclass
class AuthorParse:
    """Result of parsing one pipe-containing author entry."""
    original: str
    parsed: list[str]
    action: str

    def changed(self) -> bool:
        return self.original.strip() != " & ".join(self.parsed).strip()


# ---------------------------------------------------------------------------
# Pre-processing: strip noise that shouldn't be in author fields at all
# ---------------------------------------------------------------------------
# Year parentheticals like "(1995)", "(1947-1964)", "(1947| 1964)", "(2010, 2015)"
YEAR_PAREN_PAT = re.compile(
    r"\(\s*(?:1[6-9]\d{2}|20\d{2})"
    r"(?:\s*[|/\-,;]\s*(?:1[6-9]\d{2}|20\d{2}))*"
    r"\s*\)"
)

# Role markers: editor, translator, illustrator, etc. inside parens
ROLE_MARKER_PAT = re.compile(
    r"\(\s*("
    r"eds?|editors?|"
    r"trans|tr|translators?|translated|"
    r"comp|compilers?|compiled|"
    r"int|introd|intro|"
    r"foreword|fwd|preface|pref|"
    r"illustrator|illus|ill|"
    r"narrator|narr"
    r")\.?\s*\)",
    re.IGNORECASE,
)

# Leading "Edited by" prefix
EDITED_BY_PAT = re.compile(r"^\s*edited\s+by\s+", re.IGNORECASE)


def preprocess(name: str) -> str:
    """Strip year parens, role markers, "Edited by" prefix, and balance parens.

    Examples:
        "Carroll| David (1995)"              -> "Carroll| David"
        "Eshbach| Lloyd (ed) (1947| 1964)"   -> "Eshbach| Lloyd"
        "Edited by Ray W. Christner|"        -> "Ray W. Christner"
        "Harris| Joseph(2006))"              -> "Harris| Joseph"   (strays cleaned)
    """
    s = name
    s = YEAR_PAREN_PAT.sub("", s)
    s = ROLE_MARKER_PAT.sub("", s)
    s = EDITED_BY_PAT.sub("", s)
    # If parens are now imbalanced, strip every paren — they're leftovers.
    if s.count("(") != s.count(")"):
        s = re.sub(r"[()]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = s.rstrip(",; ")
    return s


def _parse_group(group: str) -> tuple[list[str], str]:
    """Parse one author group (after `;` splitting). Handles `|` and `,`.

    Returns (parsed_authors, action_label).
    """
    if "|" not in group:
        return [group.strip()], "no_change"

    pipe_parts = [p.strip() for p in group.split("|") if p.strip()]

    # Sort-form swap: single pipe, surname-only on the left, no credentials
    if len(pipe_parts) == 2:
        left, right = pipe_parts
        left_compact = left.replace("-", "")
        if (
            " " not in left_compact
            and len(left) >= 2
            and not is_credential(left)
            and not is_credential(right)
            and "," not in right
        ):
            return [f"{right} {left}"], "sort_form_swap"

    # General walk: tokens from | and , — credentials attach to previous name
    SENTINEL = "\x00"
    blob = group.replace("|", SENTINEL).replace(",", SENTINEL)
    tokens = [t.strip() for t in blob.split(SENTINEL) if t.strip()]

    result: list[str] = []
    for tok in tokens:
        if is_credential(tok) and result:
            result[-1] = f"{result[-1]}, {prettify(tok)}"
        else:
            result.append(tok)

    if not result:
        return [group.strip()], "no_change"
    if len(result) == 1:
        action = "credential_attach" if "," in result[0] else "cleanup"
    else:
        action = f"split_{len(result)}_authors"
    return result, action


def parse_piped_author(name: str) -> AuthorParse:
    """Parse a single `authors.name` value that may contain `|`, `;`, `,`.

    Pipeline:
      1. Strip year parens, role markers, "Edited by" prefix.
      2. Split on `;` into author groups (semicolons are between-author).
      3. For each group, run `_parse_group` (handles `|` and `,`).
      4. De-dupe while preserving order.
    """
    original = name
    cleaned = preprocess(name)

    if not cleaned:
        return AuthorParse(original, [original.strip()], "empty_after_clean")

    noise_stripped = (cleaned != name.strip())

    # No multi-author separators at all
    if "|" not in cleaned and ";" not in cleaned:
        action = "stripped_noise" if noise_stripped else "no_change"
        return AuthorParse(original, [cleaned], action)

    # Split on `;` first (between-author separator)
    groups = [g.strip() for g in cleaned.split(";")] if ";" in cleaned else [cleaned]
    groups = [g for g in groups if g]

    parsed_flat: list[str] = []
    group_actions: list[str] = []
    for grp in groups:
        gparsed, gaction = _parse_group(grp)
        parsed_flat.extend(gparsed)
        if gaction != "no_change":
            group_actions.append(gaction)

    # De-dupe preserving order; strip stray trailing punct on each author
    seen: set[str] = set()
    final: list[str] = []
    for a in parsed_flat:
        a = a.strip().rstrip(",; ")
        if a and a not in seen:
            seen.add(a)
            final.append(a)

    if not final:
        return AuthorParse(original, [original.strip()], "empty_after_parse")

    # Compute the action label
    if not group_actions:
        action = "stripped_noise" if noise_stripped else "no_change"
    elif len(groups) > 1:
        # Multi-group (semicolon-separated authors)
        action = f"split_{len(final)}_authors"
    else:
        action = group_actions[0]

    if noise_stripped and action not in ("stripped_noise", "no_change"):
        action = f"{action}+stripped_noise"

    return AuthorParse(original, final, action)


@dataclass
class BookFix:
    book_id: int
    title: str
    current_authors_raw: list[str]
    proposed_authors: list[str]
    parses: list[AuthorParse]

    def changed(self) -> bool:
        return self.current_authors_raw != self.proposed_authors

    def action_summary(self) -> str:
        actions = [p.action for p in self.parses if p.changed()]
        return ";".join(actions) if actions else "no_change"


def gather_books(db_path: Path) -> list[BookFix]:
    """Find every book with at least one piped author; build the BookFix list."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    book_ids = [r["book"] for r in conn.execute("""
        SELECT DISTINCT bal.book
        FROM books_authors_link bal
        JOIN authors a ON a.id = bal.author
        WHERE a.name LIKE '%|%'
        ORDER BY bal.book
    """)]

    fixes: list[BookFix] = []
    for bid in book_ids:
        row = conn.execute("SELECT title FROM books WHERE id = ?", (bid,)).fetchone()
        title = row["title"] if row else "(unknown)"
        author_rows = conn.execute("""
            SELECT a.name
            FROM books_authors_link bal
            JOIN authors a ON a.id = bal.author
            WHERE bal.book = ?
            ORDER BY bal.id
        """, (bid,)).fetchall()

        current = [r["name"] for r in author_rows]
        parses = [parse_piped_author(name) for name in current]

        proposed_flat: list[str] = []
        for p in parses:
            proposed_flat.extend(p.parsed)

        # De-dupe while preserving order
        seen: set[str] = set()
        proposed: list[str] = []
        for a in proposed_flat:
            key = a.strip()
            if key and key not in seen:
                seen.add(key)
                proposed.append(key)

        fixes.append(BookFix(
            book_id=bid, title=title,
            current_authors_raw=current,
            proposed_authors=proposed,
            parses=parses,
        ))

    conn.close()
    return fixes


# ---------------------------------------------------------------------------
# Phase 2 — SQL cleanup of duplicate links + orphan author rows
# ---------------------------------------------------------------------------
# `calibredb set_metadata authors:...` sometimes ADDS a new clean author record
# without REMOVING the old piped one — leaving the book linked to both. This
# phase detects those leftover duplicates and unlinks them, then removes any
# now-orphaned piped author rows. Direct SQL because calibredb won't do it.

def find_duplicate_piped_links(db_path: Path) -> list[dict]:
    """Piped author-to-book links that have a cleaned counterpart (matching
    what parse_piped_author would propose) ALSO linked to the same book.
    Each such piped link is a safe-to-remove leftover.
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    piped_links = conn.execute("""
        SELECT bal.id AS link_id, bal.book, a.id AS piped_author_id,
               a.name AS piped_name
          FROM books_authors_link bal
          JOIN authors a ON a.id = bal.author
         WHERE a.name LIKE '%|%'
    """).fetchall()

    out: list[dict] = []
    for r in piped_links:
        parse = parse_piped_author(r["piped_name"])
        # If parser couldn't transform it (returned the same value), skip —
        # nothing safe to do here.
        if parse.parsed == [r["piped_name"].strip()]:
            continue
        for cleaned in parse.parsed:
            counterpart = conn.execute("""
                SELECT a.id, a.name FROM authors a
                  JOIN books_authors_link bal ON bal.author = a.id
                 WHERE bal.book = ?
                   AND LOWER(a.name) = LOWER(?)
                   AND a.id != ?
                 LIMIT 1
            """, (r["book"], cleaned, r["piped_author_id"])).fetchone()
            if counterpart:
                out.append({
                    "link_id": r["link_id"],
                    "book_id": r["book"],
                    "piped_name": r["piped_name"],
                    "piped_author_id": r["piped_author_id"],
                    "cleaned_name": counterpart["name"],
                    "cleaned_author_id": counterpart["id"],
                })
                break
    conn.close()
    return out


def find_orphan_piped_authors(db_path: Path) -> list[tuple[int, str]]:
    """Author rows with pipe in name but zero linked books — safe to delete."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = conn.execute("""
        SELECT a.id, a.name FROM authors a
         WHERE a.name LIKE '%|%'
           AND NOT EXISTS (
             SELECT 1 FROM books_authors_link bal WHERE bal.author = a.id
           )
    """).fetchall()
    conn.close()
    return [(r[0], r[1]) for r in rows]


def find_rename_candidates(db_path: Path) -> list[dict]:
    """Piped author rows that are still linked to books AND have no cleaned
    counterpart in the authors table. Safe to rename the row directly via SQL
    (which Calibre's CLI sometimes refuses to do via set_metadata).

    Only handles cases where the parser produces exactly ONE cleaned author —
    multi-author piped rows (rare; e.g. "First1 Last1| First2 Last2") need
    splitting into separate rows and we leave those for manual review.
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    piped = conn.execute("""
        SELECT a.id, a.name FROM authors a
         WHERE a.name LIKE '%|%'
           AND EXISTS (
             SELECT 1 FROM books_authors_link bal WHERE bal.author = a.id
           )
    """).fetchall()

    out: list[dict] = []
    for r in piped:
        parse = parse_piped_author(r["name"])
        if len(parse.parsed) != 1:
            continue
        cleaned = parse.parsed[0]
        if cleaned == r["name"].strip():
            continue  # parser couldn't transform
        # If a different author with the cleaned name already exists, this is
        # a duplicate-link case (handled separately) — skip here.
        existing = conn.execute(
            "SELECT id FROM authors WHERE LOWER(name) = LOWER(?) AND id != ?",
            (cleaned, r["id"]),
        ).fetchone()
        if existing:
            continue
        out.append({
            "author_id": r["id"],
            "old_name": r["name"],
            "new_name": cleaned,
        })

    conn.close()
    return out


def apply_renames(db_path: Path, renames: list[dict]) -> int:
    """Direct SQL UPDATE on authors.name + .sort. Returns count renamed."""
    conn = sqlite3.connect(str(db_path))
    try:
        for r in renames:
            conn.execute(
                "UPDATE authors SET name = ?, "
                "                   sort = REPLACE(sort, '| ', ', ') "
                "             WHERE id = ?",
                (r["new_name"], r["author_id"]),
            )
        conn.commit()
        return len(renames)
    finally:
        conn.close()


def apply_phase2_cleanup(db_path: Path, duplicate_link_ids: list[int]) -> tuple[int, int]:
    """Run the actual SQL. Unlink duplicates, then delete now-orphaned piped
    author rows (re-detected after unlinking, since unlinking may create new
    orphans). Returns (links_deleted, authors_deleted).
    """
    conn = sqlite3.connect(str(db_path))
    try:
        if duplicate_link_ids:
            placeholders = ",".join("?" for _ in duplicate_link_ids)
            conn.execute(
                f"DELETE FROM books_authors_link WHERE id IN ({placeholders})",
                duplicate_link_ids,
            )
        # Re-detect orphans now that links may have changed
        orphan_ids = [r[0] for r in conn.execute("""
            SELECT a.id FROM authors a
             WHERE a.name LIKE '%|%'
               AND NOT EXISTS (
                 SELECT 1 FROM books_authors_link bal WHERE bal.author = a.id
               )
        """)]
        if orphan_ids:
            placeholders = ",".join("?" for _ in orphan_ids)
            conn.execute(
                f"DELETE FROM authors WHERE id IN ({placeholders})",
                orphan_ids,
            )
        conn.commit()
        return len(duplicate_link_ids), len(orphan_ids)
    finally:
        conn.close()


def write_report(fixes: list[BookFix], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["book_id", "title", "current_authors", "proposed_authors", "action", "changed"])
        for fx in fixes:
            w.writerow([
                fx.book_id, fx.title,
                " | ".join(fx.current_authors_raw),
                " & ".join(fx.proposed_authors),
                fx.action_summary(),
                "yes" if fx.changed() else "no",
            ])


def main() -> int:
    parser = argparse.ArgumentParser(description="Repair pipe-in-author corruption.")
    parser.add_argument("--library", default=DEFAULT_LIBRARY,
                        help=f"Calibre library path (default: {DEFAULT_LIBRARY!r})")
    parser.add_argument("--apply", action="store_true",
                        help="Actually write changes. Default is dry-run.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Only process the first N books (useful for testing).")
    parser.add_argument("--skip-check", action="store_true",
                        help="Skip the 'is calibre-web running?' guard.")
    parser.add_argument("--report", default=None,
                        help="Where to write the change report CSV "
                             "(default: cleanup/reports/<library-slug>/fix_pipes_report.csv)")
    args = parser.parse_args()

    library = Path(args.library)
    dry_run = not args.apply
    db_path = library / "metadata.db"
    if not db_path.exists():
        print(f"ERROR: metadata.db not found at {db_path}", file=sys.stderr)
        return 1

    paths = get_paths(library)
    report_path = Path(args.report) if args.report else paths.report("fix_pipes_report.csv")

    try:
        calibredb_bin = find_calibredb()
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    print(f"calibredb: {calibredb_bin}")
    print(f"library:   {library}  (slug: {paths.slug})")
    print(f"report:    {report_path}")
    print(f"backups:   {paths.backup_dir}")
    print(f"mode:      {'DRY RUN' if dry_run else 'LIVE WRITE'}")
    print()

    print("Scanning for books with | in author...")
    fixes = gather_books(db_path)
    if args.limit:
        fixes = fixes[: args.limit]

    changed = [f for f in fixes if f.changed()]
    unchanged = len(fixes) - len(changed)
    print(f"Found {len(fixes)} books with piped authors; "
          f"{len(changed)} have a proposed change, {unchanged} unchanged.\n")

    # Show a sample
    print("Sample transformations (first 20 changed):")
    for fx in changed[:20]:
        print(f"  [#{fx.book_id}] {fx.title[:70]}")
        print(f"     current : {' | '.join(fx.current_authors_raw)}")
        print(f"     proposed: {' & '.join(fx.proposed_authors)}")
        print(f"     action  : {fx.action_summary()}")
        print()

    # Action summary
    counts: Counter[str] = Counter(f.action_summary() for f in changed)
    print("Action breakdown:")
    for action, count in counts.most_common():
        print(f"  {action:<32s} {count}")
    print(f"  {'no_change':<32s} {unchanged}")
    print()

    write_report(fixes, report_path)
    print(f"Full report: {report_path}")
    print()

    # --- PHASE 2 detection (always runs; in dry-run mode just reports) ---
    print("Phase 2 — direct-SQL cleanup of leftover piped state")
    duplicates = find_duplicate_piped_links(db_path)
    renames = find_rename_candidates(db_path)
    orphans = find_orphan_piped_authors(db_path)
    print(f"  Duplicate piped links to unlink (clean counterpart exists): {len(duplicates)}")
    print(f"  Piped authors to rename in place (no counterpart):          {len(renames)}")
    print(f"  Orphan piped author rows to delete (no books linked):       {len(orphans)}")
    if duplicates:
        print("  Sample duplicate links (first 10):")
        for d in duplicates[:10]:
            print(f"    book #{d['book_id']}: unlink '{d['piped_name']}' "
                  f"→ '{d['cleaned_name']}' already linked")
    if renames:
        print("  Sample rename candidates (first 10):")
        for r in renames[:10]:
            print(f"    author #{r['author_id']}: '{r['old_name']}' → '{r['new_name']}'")
    if orphans:
        print("  Sample orphan author rows (first 5):")
        for aid, name in orphans[:5]:
            print(f"    author #{aid}: '{name}'")
    print()

    if dry_run:
        print("This was a dry run. Re-run with --apply to run Phase 1 (calibredb) "
              "+ Phase 2 (SQL cleanup).")
        return 0

    # ---- LIVE WRITE ----
    log = AuditLog(script="fix_pipes", library=library, paths=paths, args=vars(args))
    try:
        with safe_write_context(library, backup_dir=paths.backup_dir,
                                dry_run=False, skip_check=args.skip_check):
            db = CalibreDB(library, calibredb_bin)

            print(f"Applying {len(changed)} changes via calibredb...")
            start = time.time()
            applied = 0
            failed: list[tuple[int, str]] = []
            for i, fx in enumerate(changed, 1):
                try:
                    db.set_authors(fx.book_id, fx.proposed_authors)
                    applied += 1
                    log.record(fx.book_id, "set_authors_phase1",
                               old_authors=fx.current_authors,
                               new_authors=fx.proposed_authors)
                except Exception as e:
                    msg = str(e)
                    failed.append((fx.book_id, msg))
                    log.error(fx.book_id, msg[:200],
                              old_authors=fx.current_authors,
                              new_authors=fx.proposed_authors)
                if i % 25 == 0 or i == len(changed):
                    elapsed = time.time() - start
                    rate = i / elapsed if elapsed > 0 else 0
                    remaining = (len(changed) - i) / rate if rate > 0 else 0
                    print(f"  [{i}/{len(changed)}] applied={applied} "
                          f"failed={len(failed)} ({rate:.1f}/s, ETA {remaining:.0f}s)")

            elapsed = time.time() - start
            print(f"\nDone with Phase 1. Applied {applied}, failed {len(failed)} in {elapsed:.0f}s.")
            if failed:
                print("\nFailures:")
                for bid, msg in failed[:20]:
                    print(f"  #{bid}: {msg[:160]}")

            # --- PHASE 2 apply ---
            print("\nPhase 2 — running SQL cleanup...")
            # Re-detect post-Phase 1 (state may have changed)
            dup_now = find_duplicate_piped_links(db_path)
            link_ids = [d["link_id"] for d in dup_now]
            links_deleted, authors_deleted = apply_phase2_cleanup(db_path, link_ids)
            print(f"  Phase 2a: unlinked {links_deleted} duplicate links, "
                  f"deleted {authors_deleted} orphan rows.")
            log.record(0, "phase2a_sql_cleanup",
                       links_deleted=links_deleted, authors_deleted=authors_deleted)

            # Now rename whatever piped authors remain (with no counterpart)
            renames_now = find_rename_candidates(db_path)
            renamed = apply_renames(db_path, renames_now)
            print(f"  Phase 2b: renamed {renamed} piped author rows in place.")
            log.record(0, "phase2b_sql_rename", renamed=renamed)

            # Final sweep: anything left?
            still_dups = find_duplicate_piped_links(db_path)
            still_rename = find_rename_candidates(db_path)
            still_orphan = find_orphan_piped_authors(db_path)
            still_piped = still_dups or still_rename or still_orphan
            if still_piped:
                print(f"NOTE: {len(still_dups)} duplicates, {len(still_rename)} "
                      f"rename candidates, {len(still_orphan)} orphan rows still "
                      f"remain — these are typically multi-author piped rows "
                      f"that need manual splitting.")
            else:
                print("All pipe-related links and orphan rows resolved.")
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
