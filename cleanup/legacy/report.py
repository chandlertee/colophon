#!/usr/bin/env python3
"""
report.py — One-page HTML dashboard summarizing every cleanup CSV.

Walks `cleanup/reports/<slug>/` and `cleanup/logs/`, parses every CSV it
recognizes (audit, fix_*, recover_titles, verify_authors), and renders
a single self-contained HTML page: one card per script with summary
stats, sample rows, pending-decision badges, and links out to the full
CSV / external HTML review (e.g. fix_duplicates_review.html).

The CSVs remain the source of truth — the dashboard never edits them.
It's a scan-and-render tool you re-run after any cleanup pass to see
the current state of pending decisions.

Usage:
    python3 cleanup/report.py --library "$LIB"
    python3 cleanup/report.py --library "$LIB" --open    # open in browser
"""
from __future__ import annotations

import argparse
import csv
import html as html_lib
import json
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.paths import get_paths


DEFAULT_LIBRARY = "/path/to/Calibre Library"
LOGS_DIR = Path("cleanup/logs")
SAMPLE_ROWS = 8

# Action-column values that mean "user has decided" (vs empty = undecided).
DECIDED = {"accept", "accepted", "yes", "y", "true", "1", "ok", "reject"}


# ---------------------------------------------------------------------------
# Section model — one per script that has output to show
# ---------------------------------------------------------------------------
@dataclass
class Section:
    slug: str                          # short id used in nav anchors
    title: str                         # display title
    status: str                        # "clean" | "review" | "auto" | "errors" | "missing"
    badge: str                         # short text shown next to title
    headline: str                      # one-line key stat
    bullets: list[str] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)
    sample_rows: list[list[str]] = field(default_factory=list)
    total_rows: int = 0
    csv_path: Path | None = None
    html_path: Path | None = None      # external HTML viewer (e.g. fix_duplicates_review.html)


STATUS_COLOR = {
    "clean":   "#34c759",  # green — nothing to do
    "auto":    "#0a84ff",  # blue — auto-applicable changes pending
    "review":  "#ff9500",  # amber — needs human review
    "errors":  "#ff3b30",  # red — failures recorded
    "missing": "#8e8e93",  # grey — script hasn't run
}


# ---------------------------------------------------------------------------
# CSV helpers
# ---------------------------------------------------------------------------
def read_csv(path: Path, limit: int | None = None) -> tuple[list[str], list[list[str]], int]:
    """Returns (columns, rows, total_count). Reads up to `limit` data rows."""
    if not path.exists():
        return [], [], 0
    rows: list[list[str]] = []
    total = 0
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        try:
            columns = next(reader)
        except StopIteration:
            return [], [], 0
        for row in reader:
            total += 1
            if limit is None or len(rows) < limit:
                rows.append(row)
    return columns, rows, total


def count_csv(path: Path) -> int:
    if not path.exists():
        return 0
    n = 0
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        try:
            next(reader)
        except StopIteration:
            return 0
        for _ in reader:
            n += 1
    return n


def csv_action_summary(path: Path) -> dict[str, int]:
    """Count rows by action-column state: decided / pending / empty."""
    out = {"decided": 0, "empty": 0, "total": 0}
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None or "action" not in reader.fieldnames:
            return out
        for row in reader:
            out["total"] += 1
            v = (row.get("action") or "").strip().lower()
            if v in DECIDED:
                out["decided"] += 1
            else:
                out["empty"] += 1
    return out


# ---------------------------------------------------------------------------
# Section builders — one per script
# ---------------------------------------------------------------------------
def section_audit(paths) -> Section | None:
    summary_path = paths.report("audit_summary.txt")
    if not summary_path.exists():
        return Section(
            slug="audit", title="Audit", status="missing",
            badge="not run", headline="Run `python3 cleanup/audit.py` first.",
        )
    lines = summary_path.read_text(encoding="utf-8").splitlines()
    headline = next((l for l in lines if l.startswith("Total books:")), "audit_summary.txt")
    # Pull the key counters as bullets
    interesting = []
    for l in lines:
        for prefix in ("Books flagged", "Missing covers", "Placeholder / unknown author",
                       "Pipe (|) in author field", "No ISBN"):
            if l.startswith(prefix):
                interesting.append(l.strip())
                break
    return Section(
        slug="audit", title="Audit", status="clean",
        badge="snapshot",
        headline=headline.strip(),
        bullets=interesting,
        csv_path=summary_path,  # not technically CSV, but the file to link to
    )


def section_fix_pipes(paths) -> Section | None:
    csv_path = paths.report("fix_pipes_report.csv")
    columns, rows, total = read_csv(csv_path, SAMPLE_ROWS)
    if total == 0 and not csv_path.exists():
        return None
    return Section(
        slug="fix_pipes", title="fix_pipes",
        status="auto" if total > 0 else "clean",
        badge=f"{total} rows" if total else "no changes",
        headline=f"{total} author records with pipe-separator bug to normalize."
                 if total else "All authors clean — no `Name| Credential` rows.",
        columns=columns, sample_rows=rows, total_rows=total, csv_path=csv_path,
    )


def section_fix_year_suffix(paths) -> Section | None:
    csv_path = paths.report("fix_year_suffix_report.csv")
    columns, rows, total = read_csv(csv_path, SAMPLE_ROWS)
    if total == 0 and not csv_path.exists():
        return None
    return Section(
        slug="fix_year_suffix", title="fix_year_suffix",
        status="auto" if total > 0 else "clean",
        badge=f"{total} rows" if total else "no changes",
        headline=f"{total} titles with trailing `(YYYY)` to strip."
                 if total else "No trailing-year titles remain.",
        columns=columns, sample_rows=rows, total_rows=total, csv_path=csv_path,
    )


def section_fix_isbns(paths) -> Section | None:
    csv_path = paths.report("fix_isbns_report.csv")
    columns, rows, total = read_csv(csv_path, SAMPLE_ROWS)
    if total == 0 and not csv_path.exists():
        return None
    return Section(
        slug="fix_isbns", title="fix_isbns",
        status="auto" if total > 0 else "clean",
        badge=f"{total} rows" if total else "no changes",
        headline=f"{total} ISBNs to claim from filenames / paths / title-is-ISBN cases."
                 if total else "No recoverable ISBNs in filenames or paths.",
        columns=columns, sample_rows=rows, total_rows=total, csv_path=csv_path,
    )


def section_fix_duplicates(paths) -> Section | None:
    csv_path = paths.report("fix_duplicates_report.csv")
    html_path = paths.report("fix_duplicates_review.html")
    columns, rows, total = read_csv(csv_path, SAMPLE_ROWS)
    if total == 0 and not csv_path.exists():
        return None

    # Counts by tier and action
    actions = csv_action_summary(csv_path)
    auto_count = 0
    review_count = 0
    rejected = 0
    accepted = 0
    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if (row.get("auto_mergeable") or "").lower() == "yes":
                    auto_count += 1
                else:
                    review_count += 1
                a = (row.get("action") or "").strip().lower()
                if a == "reject":
                    rejected += 1
                elif a in ("accept", "accepted", "yes", "y"):
                    accepted += 1

    bullets = [
        f"{auto_count} auto-mergeable clusters (same ISBN, same edition)",
        f"{review_count} review-only clusters (cross-edition or title+author match)",
        f"{rejected} marked reject · {accepted} marked accept · "
        f"{actions['empty']} undecided",
    ]
    if html_path.exists():
        bullets.append(f"Visual review: {html_path.name} (cover thumbnails embedded)")

    status = "review" if review_count else ("auto" if auto_count else "clean")
    return Section(
        slug="fix_duplicates", title="fix_duplicates",
        status=status,
        badge=f"{total} clusters",
        headline=f"{total} duplicate clusters covering {auto_count + review_count} cluster groups.",
        bullets=bullets,
        columns=columns, sample_rows=rows, total_rows=total,
        csv_path=csv_path,
        html_path=html_path if html_path.exists() else None,
    )


def section_fix_covers(paths) -> Section | None:
    csv_path = paths.report("fix_covers_report.csv")
    deletion_path = paths.report("deletion_candidates.csv")
    columns, rows, total = read_csv(csv_path, SAMPLE_ROWS)
    if total == 0 and not csv_path.exists():
        return None
    fetchable = garbage = unfetchable = 0
    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                c = (row.get("classification") or "").lower()
                if c == "fetchable":
                    fetchable += 1
                elif c == "garbage":
                    garbage += 1
                elif c == "unfetchable":
                    unfetchable += 1

    deletion_total = count_csv(deletion_path)
    bullets = [
        f"{fetchable} fetchable · {garbage} garbage (deletion candidates) · "
        f"{unfetchable} unfetchable (no ISBN, no useful title)",
    ]
    if deletion_total:
        bullets.append(
            f"Deletion review: {deletion_path.name} ({deletion_total} rows) — "
            f"the cleanup never deletes; act on these manually in calibre-web"
        )
    status = "review" if (deletion_total or unfetchable) else ("auto" if fetchable else "clean")
    return Section(
        slug="fix_covers", title="fix_covers",
        status=status,
        badge=f"{total} missing covers",
        headline=f"{total} books missing a cover; {fetchable} fetchable via fetch-ebook-metadata.",
        bullets=bullets,
        columns=columns, sample_rows=rows, total_rows=total, csv_path=csv_path,
    )


def section_recover_titles(paths) -> Section | None:
    csv_path = paths.report("recover_titles_report.csv")
    columns, rows, total = read_csv(csv_path, SAMPLE_ROWS)
    if total == 0 and not csv_path.exists():
        return None
    actions = csv_action_summary(csv_path)
    useful = 0
    no_signal = 0
    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                src = (row.get("source") or "").lower()
                if src == "no_signal":
                    no_signal += 1
                elif row.get("proposed_title") or row.get("proposed_authors"):
                    useful += 1
    bullets = [
        f"{useful} useful proposals · {no_signal} no_signal (no recoverable metadata)",
        f"{actions['decided']} decisions made · {actions['empty']} undecided",
        "Apply accepted via `python3 cleanup/apply_decisions.py --section recover_titles --apply`",
    ]
    status = "review" if actions["empty"] else "clean"
    return Section(
        slug="recover_titles", title="recover_titles",
        status=status,
        badge=f"{total} proposals",
        headline=f"{total} books scanned; {useful} have a usable proposal to review.",
        bullets=bullets,
        columns=columns, sample_rows=rows, total_rows=total, csv_path=csv_path,
    )


def section_verify_authors(paths) -> Section | None:
    csv_path = paths.report("verify_authors_report.csv")
    # verify_authors actually writes to cleanup/reports/<file>.csv (un-slugged) currently
    if not csv_path.exists():
        unslugged = Path("cleanup/reports/verify_authors_report.csv")
        if unslugged.exists():
            csv_path = unslugged
    columns, rows, total = read_csv(csv_path, SAMPLE_ROWS)
    if total == 0 and not csv_path.exists():
        return None
    actions = csv_action_summary(csv_path)
    by_class = {"match": 0, "title_changed": 0, "authors_changed": 0,
                "both_changed": 0, "unresolved": 0}
    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                c = (row.get("classification") or "").lower()
                if c in by_class:
                    by_class[c] += 1
    drift = by_class["title_changed"] + by_class["authors_changed"] + by_class["both_changed"]
    bullets = [
        f"{by_class['match']} match · {drift} drift "
        f"({by_class['title_changed']} title, {by_class['authors_changed']} authors, "
        f"{by_class['both_changed']} both) · {by_class['unresolved']} unresolved",
        f"{actions['decided']} decisions made · {actions['empty']} undecided",
        "Apply accepted via `python3 cleanup/apply_decisions.py --section verify_authors --apply`",
    ]
    status = "review" if drift > 0 and actions["empty"] > 0 else "clean"
    return Section(
        slug="verify_authors", title="verify_authors",
        status=status,
        badge=f"{drift} drift entries",
        headline=f"{total} ISBN-bearing books cross-checked; {drift} show drift from canonical metadata.",
        bullets=bullets,
        columns=columns, sample_rows=rows, total_rows=total, csv_path=csv_path,
    )


def section_fix_series(paths) -> Section | None:
    csv_path = paths.report("fix_series_report.csv")
    columns, rows, total = read_csv(csv_path, SAMPLE_ROWS)
    if total == 0 and not csv_path.exists():
        return None
    high = medium = 0
    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if (row.get("tier") or "").lower() == "high":
                    high += 1
                elif (row.get("tier") or "").lower() == "medium":
                    medium += 1
    actions = csv_action_summary(csv_path)
    bullets = [
        f"{high} high-confidence (auto-apply) · {medium} medium-confidence (review)",
        f"{actions['decided']} decisions made · {actions['empty']} undecided",
    ]
    status = "review" if medium and actions["empty"] else ("auto" if high else "clean")
    return Section(
        slug="fix_series", title="fix_series",
        status=status,
        badge=f"{total} candidates",
        headline=f"{total} titles look like 'Series, Book N: Subtitle' patterns.",
        bullets=bullets,
        columns=columns, sample_rows=rows, total_rows=total, csv_path=csv_path,
    )


def section_fix_binary_duplicates(paths) -> Section | None:
    csv_path = paths.report("fix_binary_duplicates_report.csv")
    columns, rows, total = read_csv(csv_path, SAMPLE_ROWS)
    if total == 0 and not csv_path.exists():
        return None
    accepted = 0
    titles_differ = 0
    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if (row.get("action") or "").strip().lower() in ("accept", "accepted", "yes", "y"):
                    accepted += 1
                if "titles_differ" in (row.get("diff_flags") or ""):
                    titles_differ += 1
    bullets = [
        f"{total} binary-identical clusters · {accepted} marked accept",
        f"{titles_differ} clusters have titles_differ flag — "
        f"the gold that ISBN/title clustering missed",
        "Manual review required for every cluster (no auto-apply tier).",
    ]
    status = "review" if total else "clean"
    return Section(
        slug="fix_binary_duplicates", title="fix_binary_duplicates",
        status=status,
        badge=f"{total} clusters",
        headline=f"{total} SHA-256 clusters; same file content under different records.",
        bullets=bullets,
        columns=columns, sample_rows=rows, total_rows=total, csv_path=csv_path,
    )


def section_audit_logs(paths) -> Section | None:
    """Recent --apply runs from cleanup/logs/."""
    if not LOGS_DIR.exists():
        return None
    files = sorted(LOGS_DIR.glob(f"*-{paths.slug}-*.json"), reverse=True)[:10]
    if not files:
        return None
    columns = ["when", "script", "applied", "failed"]
    rows: list[list[str]] = []
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        rows.append([
            data.get("started_at", "?"),
            data.get("script", "?"),
            str(data.get("applied", 0)),
            str(data.get("failed", 0)),
        ])
    return Section(
        slug="audit_logs", title="Recent --apply runs",
        status="clean",
        badge=f"{len(files)} log(s)",
        headline=f"Last {len(files)} --apply runs recorded in cleanup/logs/.",
        bullets=[f"Logs path: {LOGS_DIR.resolve()}"],
        columns=columns, sample_rows=rows, total_rows=len(rows),
    )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
HTML_STYLE = """
* { box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
       margin: 0; padding: 0; color: #1d1d1f; background: #f5f5f7; }
.container { max-width: 1200px; margin: 0 auto; padding: 24px; }
h1 { margin: 0 0 6px; font-size: 26px; }
.subtitle { color: #555; font-size: 14px; margin: 0 0 24px; }
code { font-family: 'SF Mono', Consolas, monospace; background: #ebebed;
       padding: 1px 5px; border-radius: 3px; font-size: 12px; }
nav.toc { background: white; border: 1px solid #d2d2d7; border-radius: 8px;
          padding: 14px 18px; margin-bottom: 20px; }
nav.toc a { display: inline-block; margin: 4px 12px 4px 0; color: #0a84ff;
            text-decoration: none; font-size: 13px; }
nav.toc a:hover { text-decoration: underline; }
.card { background: white; border: 1px solid #d2d2d7; border-radius: 8px;
        padding: 16px 20px; margin: 16px 0; scroll-margin-top: 16px; }
.card header { display: flex; align-items: center; gap: 12px; margin-bottom: 8px; }
.card h2 { margin: 0; font-size: 18px; }
.badge { font-size: 11px; padding: 3px 9px; border-radius: 12px;
         font-weight: 600; color: white; }
.headline { color: #1d1d1f; font-size: 14px; margin: 6px 0 10px; }
ul.bullets { margin: 8px 0; padding-left: 22px; color: #444; font-size: 13px; }
ul.bullets li { margin: 2px 0; }
.links { font-size: 13px; margin: 10px 0; }
.links a { color: #0a84ff; text-decoration: none; margin-right: 16px; }
.links a:hover { text-decoration: underline; }
.sample { margin-top: 12px; overflow-x: auto; }
table.sample { width: 100%; border-collapse: collapse; font-size: 12px;
               font-family: 'SF Mono', Consolas, monospace; }
table.sample th { text-align: left; background: #fbfbfd; padding: 6px 8px;
                  border-bottom: 1px solid #d2d2d7; color: #555; font-weight: 600;
                  position: sticky; top: 0; }
table.sample td { padding: 4px 8px; border-bottom: 1px solid #f0f0f3;
                  vertical-align: top; max-width: 320px;
                  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.more { font-size: 11px; color: #6e6e73; text-align: right; padding-top: 6px; }
.empty { color: #6e6e73; font-style: italic; padding: 16px; text-align: center; }
"""


def render_section(s: Section, h) -> str:
    badge_color = STATUS_COLOR.get(s.status, "#8e8e93")
    parts = [f"<section class='card' id='{h(s.slug)}'>"]
    parts.append("<header>")
    parts.append(f"<h2>{h(s.title)}</h2>")
    parts.append(f"<span class='badge' style='background:{badge_color};'>{h(s.badge)}</span>")
    parts.append("</header>")
    parts.append(f"<p class='headline'>{h(s.headline)}</p>")
    if s.bullets:
        parts.append("<ul class='bullets'>")
        for b in s.bullets:
            parts.append(f"<li>{h(b)}</li>")
        parts.append("</ul>")
    links = []
    if s.csv_path:
        links.append(f"<a href='{h(s.csv_path.name)}'>📄 {h(s.csv_path.name)}</a>")
    if s.html_path:
        links.append(f"<a href='{h(s.html_path.name)}'>🖼️ {h(s.html_path.name)}</a>")
    if links:
        parts.append(f"<div class='links'>{' '.join(links)}</div>")
    if s.sample_rows:
        parts.append("<div class='sample'><table class='sample'>")
        parts.append("<thead><tr>")
        for c in s.columns:
            parts.append(f"<th>{h(c)}</th>")
        parts.append("</tr></thead><tbody>")
        for row in s.sample_rows:
            parts.append("<tr>")
            for cell in row:
                cell_str = str(cell)
                if len(cell_str) > 80:
                    cell_str = cell_str[:77] + "…"
                parts.append(f"<td title='{h(str(cell))}'>{h(cell_str)}</td>")
            parts.append("</tr>")
        parts.append("</tbody></table>")
        if s.total_rows > len(s.sample_rows):
            parts.append(
                f"<div class='more'>showing {len(s.sample_rows)} of {s.total_rows} rows — "
                f"see CSV for the rest</div>"
            )
        parts.append("</div>")
    parts.append("</section>")
    return "".join(parts)


def render_dashboard(sections: list[Section], library: Path, slug: str) -> str:
    h = html_lib.escape
    parts = [
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>",
        f"<title>Cleanup dashboard — {h(slug)}</title>",
        f"<style>{HTML_STYLE}</style></head><body><div class='container'>",
        f"<h1>Cleanup dashboard — {h(slug)}</h1>",
        f"<p class='subtitle'>Library: <code>{h(str(library))}</code> · "
        f"generated {datetime.now().isoformat(timespec='seconds')}</p>",
    ]
    # Top-of-page status counters
    pending = [s for s in sections if s.status == "review"]
    auto = [s for s in sections if s.status == "auto"]
    if pending or auto:
        msg = []
        if pending:
            msg.append(f"<strong>{len(pending)} section(s)</strong> need review")
        if auto:
            msg.append(f"<strong>{len(auto)} section(s)</strong> have auto-applicable changes pending")
        parts.append(f"<p class='subtitle'>{' · '.join(msg)}</p>")

    # Table of contents
    parts.append("<nav class='toc'>")
    for s in sections:
        color = STATUS_COLOR.get(s.status, "#8e8e93")
        parts.append(
            f"<a href='#{h(s.slug)}'>"
            f"<span class='badge' style='background:{color};margin-right:6px;'>"
            f"{h(s.badge)}</span>{h(s.title)}</a>"
        )
    parts.append("</nav>")

    for s in sections:
        parts.append(render_section(s, h))

    if not sections:
        parts.append("<div class='empty'>No reports found. "
                     "Run `python3 cleanup/clean.py --apply` first.</div>")

    parts.append("</div></body></html>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
SECTION_BUILDERS = [
    section_audit,
    section_fix_pipes,
    section_fix_year_suffix,
    section_fix_isbns,
    section_fix_duplicates,
    section_fix_covers,
    section_recover_titles,
    section_verify_authors,
    section_fix_series,
    section_fix_binary_duplicates,
    section_audit_logs,
]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate one-page HTML dashboard from all cleanup CSVs."
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY)
    parser.add_argument("--out", default=None,
                        help="Output HTML path "
                             "(default: cleanup/reports/<slug>/dashboard.html)")
    parser.add_argument("--open", action="store_true",
                        help="Open the dashboard in the default browser after writing.")
    args = parser.parse_args()

    library = Path(args.library)
    paths = get_paths(library)
    out_path = Path(args.out) if args.out else paths.report("dashboard.html")

    print(f"library:   {library}  (slug: {paths.slug})")
    print(f"reports:   {paths.reports_dir}")
    print(f"out:       {out_path}")
    print()

    sections: list[Section] = []
    for builder in SECTION_BUILDERS:
        s = builder(paths)
        if s is not None:
            sections.append(s)

    print(f"Built {len(sections)} sections:")
    for s in sections:
        marker = {
            "clean": "✓", "auto": "↻", "review": "⚠",
            "errors": "✗", "missing": "·",
        }.get(s.status, "·")
        print(f"  {marker}  {s.title:<26s} {s.badge}")
    print()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_dashboard(sections, library, paths.slug),
                        encoding="utf-8")
    print(f"Wrote: {out_path}  ({out_path.stat().st_size / 1024:.1f} KB)")

    if args.open:
        try:
            subprocess.run(["open", str(out_path)], check=False)
        except OSError:
            pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
