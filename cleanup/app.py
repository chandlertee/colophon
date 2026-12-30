"""Single FastAPI app — the primary UX for AI-assisted Calibre cleanup.

Routes
------
UI:
    GET  /                   inbox (prioritized issues, color-coded by score)
    GET  /cluster/{id}       ★ cover-grid duplicate viewer
    GET  /book/{id}          single-book detail + AI proposal
    GET  /covers             cover triage
    GET  /categorize         BISAC + tag triage
    GET  /trash              junk triage

API:
    POST /api/book/{id}/accept-proposal
    POST /api/cluster/{id}/decision      (merge|distinct|defer)
    POST /api/book/{id}/trash
    POST /api/book/{id}/categories
    GET  /api/worker/status
    POST /api/worker/run

Asset helpers:
    GET  /covers/{book_id}.jpg     pass-through to Calibre's cover

The worker runs as a background coroutine when triggered; only one run at a
time. State lives in `scoreboard.db`, which the app reads on every request —
that keeps the UI honest even if state was mutated by the CLI worker.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import threading
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Path as PathParam, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from cleanup.lib import scoreboard
from cleanup.lib import fetcher as fetcher_mod
from cleanup.lib import isbn as isbn_lib
from cleanup.lib.audit_log import AuditLog
from cleanup.lib.calibredb import CalibreDB
from cleanup.lib.library import book_files, cover_path, get_book, list_books
from cleanup.lib.paths import get_paths
from cleanup.lib.safety import (
    safe_write_context,
    BackupError,
    CalibreWebRunningError,
    CalibreDesktopRunningError,
)
from cleanup.lib.trash import Trash
from cleanup import worker as worker_mod

logger = logging.getLogger(__name__)


# Library is set once at startup by argparse / env var.
LIBRARY: Path = Path(os.environ.get("CLEANUP_LIBRARY", ".")).expanduser().resolve()
SB_PATH: Path = LIBRARY / "scoreboard.db"

HERE = Path(__file__).parent
TEMPLATES_DIR = HERE / "templates"
STATIC_DIR = HERE / "static"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
app = FastAPI(title="Calibre Cleanup", version="0.2.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _is_cross_site(request: Request) -> bool:
    """True when a browser says this request came from some other site.

    The app has no login, so without this any web page open in the user's
    browser could POST to it (e.g. trash books). Browsers send
    `Sec-Fetch-Site` to localhost/HTTPS; over plain HTTP on a LAN they only
    send `Origin`. Non-browser clients (curl, scripts) send neither.
    """
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site:
        return fetch_site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    return bool(origin) and urlsplit(origin).netloc != request.headers.get("host")


@app.middleware("http")
async def _block_cross_site_writes(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS") and _is_cross_site(request):
        return JSONResponse({"detail": "cross-site request blocked"}, status_code=403)
    return await call_next(request)


# ----- worker control -----

_worker_lock = threading.Lock()
_worker_thread: threading.Thread | None = None


def _kick_worker(only: list[str] | None = None) -> bool:
    """Start a worker pass in a background thread. Returns True if started."""
    global _worker_thread
    if _worker_thread and _worker_thread.is_alive():
        return False
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():
            return False

        def _run():
            try:
                worker_mod.run(LIBRARY, only=only)
            except Exception:
                logger.exception("worker run failed")

        _worker_thread = threading.Thread(target=_run, daemon=True)
        _worker_thread.start()
        return True


# ----- DB helpers -----

def db_conn():
    return scoreboard.connect(SB_PATH)


def _book_view(conn, book_id: int) -> dict | None:
    """Combined view: scoreboard row + Calibre BookRecord + parsed evidence."""
    row = scoreboard.get_book(conn, book_id)
    book = get_book(LIBRARY, book_id)
    if not row and not book:
        return None
    evidence = json.loads(row["evidence_json"] or "{}") if row else {}
    proposed = json.loads(row["proposed_json"] or "{}") if row else {}
    return {
        "book_id": book_id,
        "score": float(row["score"]) if row else 0.0,
        "isbn_score": float(row["isbn_score"]) if row else 0.0,
        "status": row["status"] if row else "untouched",
        "decision": row["decision"] if row else "pending",
        "evidence": evidence,
        "proposed": proposed,
        "calibre": book,
    }


# ----- UI routes -----

# ----- task classification -----
#
# Books are bucketed into one of four work categories. The dashboard shows
# counts per category; each category has a focused review page. The ordering
# is the user's stated priority: Title/Author > Cover > Metadata. Duplicates
# and Junk stay as their own task-typed views.

def _classify_tasks(conn) -> dict:
    """One pass over every book → counts + book_ids per task bucket.

    `isbn`       books with a successful ISBN lookup whose canonical title/authors
                 differ from what Calibre stores. Highest-value bucket — the user
                 can one-click apply authoritative metadata.
    `titles`     books where AI is proposing a title/author different from Calibre
                 but there's no ISBN-verified answer. Lower confidence than `isbn`.
    `covers`     books with no cover or a flagged-junk cover.
    `metadata`   books that have title/author settled but lack BISAC/year/etc.
    `clusters`   pending duplicate-cluster decisions (own viewer already).
    `junk`       junk-classifier candidates (own viewer already).
    `confirmed`  bookkeeping count; user can drill in if curious.
    """
    rows = conn.execute(
        "SELECT book_id, score, status, decision, evidence_json FROM book"
    ).fetchall()
    buckets: dict[str, list[int]] = {
        "isbn": [], "titles": [], "covers": [], "metadata": [],
        "junk": [], "confirmed": [],
    }
    calibre_titles_by_id = _calibre_titles_map()
    for row in rows:
        bid = int(row["book_id"])
        ev = json.loads(row["evidence_json"] or "{}")
        ai = ev.get("ai") or {}
        ai_title = (ai.get("title") or "").strip()
        ai_authors = ai.get("authors") or []
        ai_conf = float(ai.get("confidence") or 0)
        ai_src = ai.get("source")
        calibre = calibre_titles_by_id.get(bid, {})
        cur_title = (calibre.get("title") or "").strip()
        cur_authors = calibre.get("authors") or []
        status = row["status"]
        decision = row["decision"] or "pending"

        # User-triaged books are done — respect the decision and don't keep
        # re-surfacing them. `accepted` rolls into the confirmed count;
        # `rejected` and `trashed` drop out of every active bucket entirely.
        # Worker re-runs refresh evidence but leave `decision` alone.
        if decision == "accepted":
            buckets["confirmed"].append(bid)
            continue
        if decision in ("rejected", "trashed"):
            continue

        # Junk has its own page; classify first.
        if status == "junk_candidate":
            buckets["junk"].append(bid)
            continue

        # Cover problems get their own page only if the title is already settled
        # (no point asking the user about a cover for a book whose title is
        # also a question mark).
        cover_missing = not (ev.get("cover") or {}).get("present", True)

        # ISBN bucket: fetched canonical metadata exists AND disagrees with
        # what's currently in Calibre. This is the most actionable bucket —
        # the user can one-click apply authoritative title/authors/publisher/year.
        fetched = ev.get("isbn_fetched") or {}
        fetched_title = fetched.get("title") if fetched.get("status") == "ok" else None
        if fetched_title:
            differs = (
                not _norm_match(fetched_title, cur_title)
                or (
                    fetched.get("authors")
                    and not _norm_authors_match(fetched["authors"], cur_authors)
                )
            )
            if differs:
                buckets["isbn"].append(bid)
                continue

        # Titles bucket: AI has SOMETHING to say and it differs from Calibre.
        # Only books that DIDN'T land in the isbn bucket fall through to here.
        has_title_proposal = (
            ai_title
            and ai_src in ("text", "vision")
            and ai_conf >= 0.50
            and (
                not _norm_match(ai_title, cur_title)
                or (ai_authors and not _norm_authors_match(ai_authors, cur_authors))
            )
        )
        if has_title_proposal:
            buckets["titles"].append(bid)
            continue

        # Cover bucket: title is OK (or we have no AI signal to fix it).
        if cover_missing:
            buckets["covers"].append(bid)
            continue

        # Metadata bucket: confirmed-ish but no categories yet.
        category = ev.get("category") or {}
        if status == "confirmed" and not category.get("bisac"):
            buckets["metadata"].append(bid)
            continue

        if status == "confirmed":
            buckets["confirmed"].append(bid)

    return buckets


def _calibre_titles_map() -> dict[int, dict]:
    """Bulk-read current Calibre titles+authors for every book.

    One read instead of N round-trips through `library.get_book()`."""
    out: dict[int, dict] = {}
    try:
        for book in list_books(LIBRARY):
            out[book.book_id] = {"title": book.title, "authors": book.authors}
    except FileNotFoundError:
        pass
    return out


def _norm_match(a: str, b: str) -> bool:
    """Loose title equivalence for 'is this an actual proposal?' check."""
    from cleanup.lib.similarity import normalize_title, ratio
    return ratio(normalize_title(a), normalize_title(b)) >= 0.85


def _norm_authors_match(a: list[str], b: list[str]) -> bool:
    from cleanup.lib.similarity import normalize_author
    return sorted(normalize_author(x) for x in a) == sorted(normalize_author(x) for x in b)


@app.get("/", response_class=HTMLResponse)
async def inbox(request: Request):
    """Dashboard — shows per-task counts. Each card links to a focused page."""
    with db_conn() as conn:
        buckets = _classify_tasks(conn)
        total = conn.execute("SELECT COUNT(*) AS n FROM book").fetchone()["n"]
        clusters = scoreboard.list_clusters(conn, decision="pending")[:30]
        status_meta = scoreboard.get_meta(conn, "status", "{}")

    counts = {k: len(v) for k, v in buckets.items()}
    counts["clusters"] = len(clusters)

    return templates.TemplateResponse(
        request,
        "inbox.html",
        {
            "library": LIBRARY,
            "counts": counts,
            "total": total,
            "clusters": clusters,
            "worker_status": json.loads(status_meta or "{}"),
        },
    )


def _title_task_view(conn, book_id: int) -> dict | None:
    """Build the side-by-side payload for one book on the /titles page.

    Includes the ISBN status — green/yellow/red — derived from whether the
    canonical metadata at that ISBN matches the AI/embedded titles. This
    lets the user confirm the ISBN is correct (the most actionable signal,
    since ISBN can fetch the rest of the metadata).
    """
    row = scoreboard.get_book(conn, book_id)
    if not row:
        return None
    ev = json.loads(row["evidence_json"] or "{}")
    ai = ev.get("ai") or {}
    book = get_book(LIBRARY, book_id)
    if not book:
        return None
    isbn_e = ev.get("isbn") or {}

    # Trust level for the ISBN, used by the template for the badge color.
    #   green  : fetched data confirms the ISBN matches AI/embedded title
    #   red    : fetched data points to a different book (ISBN is wrong)
    #   yellow : ISBN present but not fetchable / unverifiable
    #   none   : no ISBN at all
    trust = "none"
    canonical = isbn_e.get("canonical")
    if canonical:
        agrees = isbn_e.get("agrees_with_extracted")
        fetched_status = isbn_e.get("fetched_status")
        if agrees is True:
            trust = "green"
        elif agrees is False:
            trust = "red"
        elif fetched_status == "no_results":
            trust = "yellow"  # we tried, got nothing — not verifiable
        elif fetched_status is None:
            trust = "yellow"  # fetch hasn't run yet
        else:
            trust = "yellow"

    return {
        "book_id": book_id,
        "score": float(row["score"]),
        "status": row["status"],
        # Current (from Calibre's DB).
        "current": {
            "title": book.title,
            "authors": book.authors,
            "isbn": book.isbn,
        },
        # Proposed (from the AI extraction pass).
        "proposed": {
            "title": ai.get("title"),
            "authors": ai.get("authors") or [],
            "isbn": ai.get("isbn"),
            "year": ai.get("year"),
            "publisher": ai.get("publisher"),
            "confidence": float(ai.get("confidence") or 0),
            "source": ai.get("source"),
            "evidence": ai.get("evidence") or "",
        },
        # ISBN block + its canonical-metadata lookup.
        "isbn": {
            "canonical": canonical,
            "source": isbn_e.get("source"),
            "confidence": float(isbn_e.get("confidence") or 0),
            "trust": trust,
            "suspect": isbn_e.get("suspect", False),
            "fetched": {
                "status": isbn_e.get("fetched_status"),
                "title": isbn_e.get("fetched_title"),
                "authors": isbn_e.get("fetched_authors") or [],
                "year": isbn_e.get("fetched_year"),
                "publisher": isbn_e.get("fetched_publisher"),
                "language": isbn_e.get("fetched_language"),
                "tags": isbn_e.get("fetched_tags") or [],
                "series": isbn_e.get("fetched_series"),
                "series_index": isbn_e.get("fetched_series_index"),
                "description": isbn_e.get("fetched_description"),
            } if canonical else None,
        } if canonical else None,
        # On-disk cover availability for the large preview.
        "has_cover": (ev.get("cover") or {}).get("present", True),
    }


@app.get("/titles", response_class=HTMLResponse)
async def titles_page(request: Request):
    """Priority 1: books with a title/author proposal that differs from Calibre.

    Renders a single scroll of cards, each card = one book with current ↔
    proposed side-by-side and a large cover image. Per-card Accept / Reject
    buttons hit the existing /api/book/{id}/accept-proposal endpoint.
    """
    with db_conn() as conn:
        buckets = _classify_tasks(conn)
        items = [_title_task_view(conn, bid) for bid in buckets["titles"]]
        items = [i for i in items if i]
        # Highest-confidence proposals first — those are the cheap wins to
        # work through and build trust in the system before tackling the
        # uncertain ones.
        items.sort(key=lambda v: v["proposed"]["confidence"], reverse=True)

    return templates.TemplateResponse(
        request, "titles.html",
        {"items": items, "page_title": "Title / Author updates", "page_kind": "titles"},
    )


@app.get("/decisions", response_class=HTMLResponse)
async def decisions_page(request: Request):
    """List of books with a non-pending decision (accepted | rejected | trashed).

    Lets the user reopen something they previously skipped or accepted —
    each row has a quick flipper back to pending.
    """
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT book_id, status, decision, updated_at "
            "FROM book WHERE decision != 'pending' "
            "ORDER BY updated_at DESC"
        ).fetchall()
    cal = _calibre_titles_map()
    items = []
    for r in rows:
        bid = int(r["book_id"])
        meta = cal.get(bid, {})
        items.append({
            "book_id": bid,
            "title": meta.get("title") or "(missing)",
            "authors": meta.get("authors") or [],
            "decision": r["decision"],
            "status": r["status"],
            "updated_at": r["updated_at"],
        })
    return templates.TemplateResponse(
        request, "decisions.html", {"items": items},
    )


@app.get("/isbn", response_class=HTMLResponse)
async def isbn_page(request: Request):
    """Priority 0: books where a successful ISBN lookup contradicts Calibre.

    Uses the same per-book card layout as /titles (the title-task-view
    already carries an `isbn` block with fetched data). The user has the
    one-click "Apply all from ISBN" button on each card's deep-link, plus
    the standard accept/reject for AI proposals.
    """
    with db_conn() as conn:
        buckets = _classify_tasks(conn)
        items = [_title_task_view(conn, bid) for bid in buckets["isbn"]]
        items = [i for i in items if i]
        # Sort by ISBN scoreboard confidence (most trusted first).
        items.sort(
            key=lambda v: (v.get("isbn") or {}).get("confidence", 0.0),
            reverse=True,
        )
        # Count of green (externally-confirmed) cards — drives the bulk
        # "Apply all N confirmed" header button. Only green is bulk-appliable.
        green_count = sum(
            1 for i in items if (i.get("isbn") or {}).get("trust") == "green"
        )

    return templates.TemplateResponse(
        request, "titles.html",
        {"items": items, "page_title": "ISBN-verified updates",
         "page_kind": "isbn", "green_count": green_count},
    )


@app.get("/clusters", response_class=HTMLResponse)
async def clusters_index(request: Request):
    """List of pending duplicate clusters with quick previews. Each links
    to the cover-grid viewer where the actual decision happens."""
    with db_conn() as conn:
        clusters = scoreboard.list_clusters(conn, decision="pending")
        rows = []
        for c in clusters:
            members = scoreboard.cluster_members(conn, int(c["cluster_id"]))
            rows.append({
                "cluster": dict(c),
                "members": members[:6],
            })
    return templates.TemplateResponse(
        request, "clusters_index.html", {"rows": rows},
    )


def _active_cluster_members(conn, cluster_id: int) -> list[int]:
    """Cluster members, minus any the user has already trashed."""
    out = []
    for bid in scoreboard.cluster_members(conn, cluster_id):
        row = scoreboard.get_book(conn, bid)
        if not row or row["decision"] != "trashed":
            out.append(bid)
    return out


@app.get("/cluster/{cluster_id}", response_class=HTMLResponse)
async def cluster_view(request: Request, cluster_id: int):
    with db_conn() as conn:
        cluster_row = conn.execute(
            "SELECT * FROM cluster WHERE cluster_id = ?", (cluster_id,)
        ).fetchone()
        if not cluster_row:
            raise HTTPException(404, f"cluster {cluster_id} not found")
        member_ids = _active_cluster_members(conn, cluster_id)
        members = [_book_view(conn, bid) for bid in member_ids]
        members = [m for m in members if m]

    return templates.TemplateResponse(
        request,
        "cluster.html",
        {
            "cluster": dict(cluster_row),
            "reasonings": json.loads(cluster_row["ai_reasonings_json"] or "[]"),
            "differences": json.loads(cluster_row["differences_json"] or "[]"),
            "members": members,
        },
    )


@app.get("/book/{book_id}", response_class=HTMLResponse)
async def book_view(request: Request, book_id: int):
    with db_conn() as conn:
        view = _book_view(conn, book_id)
    if not view:
        raise HTTPException(404, f"book {book_id} not found")
    return templates.TemplateResponse(
        request, "book.html", {"b": view},
    )


@app.get("/covers", response_class=HTMLResponse)
async def covers_inbox(request: Request):
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM book
            WHERE json_extract(evidence_json, '$.cover.present') = 0
            ORDER BY score ASC LIMIT 80
            """
        ).fetchall()
        items = [_book_view(conn, int(r["book_id"])) for r in rows]
    return templates.TemplateResponse(
        request, "covers.html", {"items": [i for i in items if i]}
    )


@app.get("/categorize", response_class=HTMLResponse)
async def categorize_inbox(request: Request):
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM book
            WHERE status = 'confirmed' AND
                  (json_extract(evidence_json, '$.category.bisac') IS NULL OR
                   json_extract(evidence_json, '$.category.bisac') = '[]')
            ORDER BY book_id ASC LIMIT 80
            """
        ).fetchall()
        items = [_book_view(conn, int(r["book_id"])) for r in rows]
    return templates.TemplateResponse(
        request, "categorize.html", {"items": [i for i in items if i]}
    )


@app.get("/trash", response_class=HTMLResponse)
async def trash_inbox(request: Request):
    with db_conn() as conn:
        # Only undecided books: same rule as the dashboard's junk count.
        rows = conn.execute(
            """
            SELECT * FROM book
            WHERE status = 'junk_candidate' AND
                  COALESCE(decision, 'pending') NOT IN ('accepted', 'rejected', 'trashed')
            ORDER BY score ASC LIMIT 100
            """
        ).fetchall()
        items = [_book_view(conn, int(r["book_id"])) for r in rows]
    return templates.TemplateResponse(
        request, "trash.html", {"items": [i for i in items if i]}
    )


# ----- covers asset -----

@app.get("/covers/{book_id}.jpg")
async def cover_image(book_id: int):
    book = get_book(LIBRARY, book_id)
    if not book:
        raise HTTPException(404, f"book {book_id} not found")
    cp = cover_path(LIBRARY, book)
    if not cp or not cp.exists():
        # Return a 1x1 transparent gif so templates can use plain <img> without onerror.
        return FileResponse(STATIC_DIR / "no_cover.svg", media_type="image/svg+xml")
    return FileResponse(cp, media_type="image/jpeg")


def _placeholder_cover() -> FileResponse:
    return FileResponse(STATIC_DIR / "no_cover.svg", media_type="image/svg+xml")


def _fetched_cover_dest(canonical_isbn: str) -> Path:
    """Staging path where a downloaded publisher cover is cached, keyed by
    ISBN so libraries sharing an edition reuse one download."""
    return get_paths(LIBRARY).staging("fetched-covers", f"{canonical_isbn}.jpg")


# Defined as a SYNC handler so Starlette runs the (blocking) cover download in
# its threadpool rather than stalling the event loop.
@app.get("/fetched-cover/{book_id}.jpg")
def fetched_cover(book_id: int):
    """Publisher cover for the book's canonical ISBN — shown beside the local
    cover on the apply card so the user can confirm the match visually.

    Lazy + cached: downloaded on first view, served from staging thereafter.
    A `.miss` marker negatively-caches ISBNs with no available cover so the
    page doesn't re-shell-out on every render.
    """
    with db_conn() as conn:
        row = scoreboard.get_book(conn, book_id)
    if not row:
        return _placeholder_cover()
    ev = json.loads(row["evidence_json"] or "{}")
    canonical = (ev.get("isbn") or {}).get("canonical") \
        or (ev.get("isbn_fetched") or {}).get("isbn")
    canonical = isbn_lib.normalize_isbn(canonical) if canonical else None
    if not canonical:
        return _placeholder_cover()

    dest = _fetched_cover_dest(canonical)
    if dest.exists() and dest.stat().st_size > 0:
        return FileResponse(dest, media_type="image/jpeg")
    if dest.with_suffix(".miss").exists():
        return _placeholder_cover()

    try:
        fetcher_bin = fetcher_mod.find_fetcher()
    except FileNotFoundError:
        return _placeholder_cover()
    got = fetcher_mod.fetch_cover(canonical, fetcher_bin, dest)
    if got:
        return FileResponse(got, media_type="image/jpeg")
    # Negative-cache the miss.
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.with_suffix(".miss").write_text("", encoding="utf-8")
    return _placeholder_cover()


# ----- API: actions -----

class ClusterDecision(BaseModel):
    action: str  # merge | distinct | defer
    winner_id: int | None = None
    losers: list[int] = []


@app.post("/api/cluster/{cluster_id}/decision")
async def api_cluster_decision(cluster_id: int, body: ClusterDecision):
    with db_conn() as conn:
        cluster_row = conn.execute(
            "SELECT * FROM cluster WHERE cluster_id = ?", (cluster_id,)
        ).fetchone()
        if not cluster_row:
            raise HTTPException(404)
        members = _active_cluster_members(conn, cluster_id)

        if body.action == "defer":
            scoreboard.set_cluster_decision(conn, cluster_id, "deferred", body.winner_id, _now())
            return {"ok": True, "action": "deferred"}
        if body.action == "distinct":
            # No merge; mark cluster rejected, clear member's cluster evidence.
            scoreboard.set_cluster_decision(conn, cluster_id, "rejected", None, _now())
            for bid in members:
                scoreboard.merge_book_evidence(
                    conn,
                    bid,
                    {"cluster": {"decision": "rejected"}},
                    _now(),
                )
            return {"ok": True, "action": "rejected"}
        if body.action == "merge":
            if not body.winner_id or body.winner_id not in members:
                raise HTTPException(400, "winner_id must be a cluster member")
            losers = body.losers or [m for m in members if m != body.winner_id]
            if not losers:
                raise HTTPException(400, "nothing left to merge")
            # Perform merge with safety wrapper.
            try:
                _merge_cluster(body.winner_id, losers)
            except (BackupError, Exception) as e:  # noqa: BLE001
                raise HTTPException(500, f"merge failed: {e}") from e
            scoreboard.set_cluster_decision(conn, cluster_id, "accepted", body.winner_id, _now())
            for bid in members:
                scoreboard.merge_book_evidence(
                    conn,
                    bid,
                    {"cluster": {"decision": "accepted"}},
                    _now(),
                )
            return {"ok": True, "action": "merged", "winner_id": body.winner_id, "losers": losers}
    raise HTTPException(400, f"unknown action: {body.action}")


def _error_text(e: Exception) -> str:
    """Prefer calibredb's own stderr over 'returned non-zero exit status 1'."""
    return (getattr(e, "stderr", None) or "").strip() or str(e)


def _restore_trashed(trashed: Path, book_dir: Path) -> None:
    """Undo a `Trash.move_book_dir`: put a book's files back in the library."""
    if book_dir.exists():
        raise RuntimeError(f"{book_dir} already exists; files are still in {trashed}")
    # Calibre may have tidied away an author folder that was left empty.
    book_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(trashed), str(book_dir))


def _merge_cluster(winner_id: int, loser_ids: list[int]) -> None:
    """Take a backup, attach surviving formats to the winner, move loser files
    to trash, then remove losers from Calibre.

    Raises if any step fails, so the caller never records a merge that didn't
    happen. Files already trashed go back for every loser Calibre still lists.
    """
    paths = get_paths(LIBRARY)
    audit = AuditLog(
        script="ui_merge_cluster",
        library=LIBRARY,
        paths=paths,
        args={"winner_id": winner_id, "loser_ids": loser_ids},
    )
    db = CalibreDB(LIBRARY)
    trash = Trash(LIBRARY)
    moved: list[tuple[int, Path, Path]] = []  # (book_id, trashed, book_dir)
    try:
        with safe_write_context(LIBRARY, backup_dir=paths.backup_dir):
            winner = get_book(LIBRARY, winner_id)
            if not winner:
                raise RuntimeError(f"winner {winner_id} not found")
            losers = [b for b in (get_book(LIBRARY, lid) for lid in loser_ids) if b]

            # 1. Attach loser formats the winner doesn't already have.
            winner_formats = {f.upper() for f in winner.formats}
            for loser in losers:
                for f in book_files(LIBRARY, loser):
                    ext = f.suffix.upper().lstrip(".")
                    if ext and ext not in winner_formats:
                        db.add_format(winner_id, f, replace=False)
                        winner_formats.add(ext)
                        audit.record(winner_id, "add_format", source_book=loser.book_id,
                                     file=str(f), format=ext)

            # 2. Trash loser dirs first: calibredb's remove deletes whatever is
            #    still in them.
            for loser in losers:
                book_dir = LIBRARY / loser.path
                trashed = trash.move_book_dir(
                    book_dir, loser.book_id, loser.title or "", "ui_merge_cluster",
                    reason=f"merged into {winner_id}",
                )
                if trashed:
                    moved.append((loser.book_id, trashed, book_dir))
                    audit.record(loser.book_id, "trashed", path=str(trashed))

            # 3. Remove loser records.
            if losers:
                db.remove([b.book_id for b in losers])
                for loser in losers:
                    audit.record(loser.book_id, "removed")
    except Exception as e:  # noqa: BLE001
        message = _error_text(e)
        audit.error(None, message, losers=loser_ids)
        for bid, trashed, book_dir in moved:
            try:
                # A multi-book remove can fail partway; leave the ones that
                # really are gone in the trash.
                if get_book(LIBRARY, bid):
                    _restore_trashed(trashed, book_dir)
                    audit.record(bid, "restored", path=str(book_dir))
            except Exception as restore_error:  # noqa: BLE001
                audit.error(bid, f"restore failed: {restore_error}")
                message += f" (book {bid} not restored: {restore_error})"
        raise RuntimeError(message) from e
    finally:
        audit.write()


class AcceptProposal(BaseModel):
    accept_title: bool = True
    accept_authors: bool = True
    accept_isbn: bool = False
    title_override: str | None = None
    authors_override: list[str] | None = None
    isbn_override: str | None = None
    # Extended fields for "use ISBN data": when the ISBN lookup returns more
    # than just title/authors, the user can have all of it written through
    # in one click. Each is optional — only sent when present.
    publisher_override: str | None = None
    year_override: int | None = None
    # Richer OPF fields — written only when the client sends them (the
    # "Apply this ISBN's metadata" button does; the plain AI-title buttons
    # don't, so a manual title accept never clobbers existing series/tags).
    series_override: str | None = None
    series_index_override: float | None = None
    language_override: str | None = None
    tags_override: list[str] | None = None
    description_override: str | None = None
    # When true, write the cached publisher cover (downloaded for the book's
    # canonical ISBN) as the book's cover. No-op if no cover was downloaded.
    accept_cover: bool = False


def _build_accept_fields(view: dict, body: AcceptProposal) -> dict[str, str]:
    """Translate an accept-proposal request into calibredb's field dict.

    Pulled out of the single-book endpoint so the bulk "apply all
    ISBN-confirmed" path produces byte-for-byte identical writes — there must
    be exactly one place that decides how a proposal maps to Calibre fields.
    The only side effect is a read of the book's existing tags (so the fetched
    genre tags merge with, rather than replace, what the user already has).
    """
    ai = view["evidence"].get("ai") or {}
    title = body.title_override if body.title_override is not None else ai.get("title")
    authors = body.authors_override if body.authors_override is not None else ai.get("authors", [])
    isbn = body.isbn_override if body.isbn_override is not None else (view["evidence"].get("isbn") or {}).get("canonical")

    fields: dict[str, str] = {}
    if body.accept_title and title:
        fields["title"] = title
    if body.accept_authors and authors:
        fields["authors"] = " & ".join(authors)
    if body.accept_isbn and isbn:
        fields["identifiers"] = f"isbn:{isbn}"
    if body.publisher_override:
        fields["publisher"] = body.publisher_override
    if body.year_override:
        # Calibre's pubdate is an ISO date; year-only lookups land on Jan 1.
        fields["pubdate"] = f"{int(body.year_override):04d}-01-01"
    if body.series_override:
        fields["series"] = body.series_override
        # Default the index to 1.0 when a series is set without one, so
        # Calibre doesn't leave the book unsorted within the series.
        idx = body.series_index_override if body.series_index_override is not None else 1.0
        fields["series_index"] = f"{idx:g}"
    if body.language_override:
        fields["languages"] = body.language_override
    if body.description_override:
        fields["comments"] = body.description_override
    if body.tags_override:
        # Merge with the book's existing Calibre tags — the fetched genre tags
        # augment, never replace, what the user already has. `view["calibre"]`
        # is the BookRecord already loaded by `_book_view`.
        book = view["calibre"]
        merged = sorted({*(book.tags if book else []), *body.tags_override})
        fields["tags"] = ",".join(merged)
    if body.accept_cover:
        canonical = (view["evidence"].get("isbn") or {}).get("canonical") \
            or (view["evidence"].get("isbn_fetched") or {}).get("isbn")
        canonical = isbn_lib.normalize_isbn(canonical) if canonical else None
        cover_file = _fetched_cover_dest(canonical) if canonical else None
        if cover_file and cover_file.exists() and cover_file.stat().st_size > 0:
            fields["cover"] = str(cover_file)
    return fields


def _write_accepted(conn, db: CalibreDB, audit: AuditLog, book_id: int,
                    fields: dict[str, str]) -> None:
    """Write one book's fields through calibredb and mark it accepted.

    Must run inside an already-open `safe_write_context`. Shared by the single
    and bulk apply paths so both do set_metadata → audit → scoreboard decision
    in the same order: a failed write raises before the "accepted" decision is
    recorded, so the scoreboard never claims a book was applied when it wasn't.
    """
    db.set_metadata(book_id, fields)
    audit.record(book_id, "set_metadata", fields=fields)
    scoreboard.set_decision(conn, book_id, "accepted", _now())


@app.post("/api/book/{book_id}/accept-proposal")
async def api_accept_proposal(book_id: int, body: AcceptProposal):
    with db_conn() as conn:
        view = _book_view(conn, book_id)
        if not view:
            raise HTTPException(404)
        fields = _build_accept_fields(view, body)
        if not fields:
            return {"ok": False, "reason": "nothing to write"}

        paths = get_paths(LIBRARY)
        db = CalibreDB(LIBRARY)
        audit = AuditLog(script="ui_accept_proposal", library=LIBRARY, paths=paths,
                         args={"book_id": book_id, "fields": fields})
        try:
            with safe_write_context(LIBRARY, backup_dir=paths.backup_dir):
                _write_accepted(conn, db, audit, book_id, fields)
        except Exception as e:  # noqa: BLE001
            audit.error(book_id, str(e))
            audit.write()
            raise HTTPException(500, str(e)) from e
        audit.write()
        return {"ok": True, "written": fields}


def _proposal_from_fetched(view: dict) -> AcceptProposal:
    """Reconstruct the AcceptProposal the /isbn page's green "Apply this ISBN's
    metadata" button posts — but from stored evidence instead of the browser.

    The per-card button reads the fetched-* mirror fields out of the rendered
    DOM (`titles.html`'s `use-isbn-data` handler); here we read the same fields
    straight from the `isbn` evidence block. Feeding the result back through
    `_build_accept_fields` is what guarantees a bulk apply writes exactly what
    a one-at-a-time apply would. `isbn_override` is intentionally left unset so
    the field builder falls back to the canonical ISBN, matching the JS (which
    sends accept_isbn=true but no override).
    """
    ev = view["evidence"]
    isbn_e = ev.get("isbn") or {}
    has_cover = (ev.get("cover") or {}).get("present", True)
    authors = isbn_e.get("fetched_authors") or []
    return AcceptProposal(
        accept_title=True,
        accept_authors=True,
        accept_isbn=True,  # endorsing the ISBN itself, same as the green button
        title_override=isbn_e.get("fetched_title"),
        authors_override=authors or None,
        publisher_override=isbn_e.get("fetched_publisher") or None,
        year_override=isbn_e.get("fetched_year") or None,
        series_override=isbn_e.get("fetched_series") or None,
        series_index_override=isbn_e.get("fetched_series_index"),
        language_override=isbn_e.get("fetched_language") or None,
        tags_override=isbn_e.get("fetched_tags") or None,
        description_override=isbn_e.get("fetched_description") or None,
        # Grab the publisher cover only when the book has none — never silently
        # overwrite a cover the user already has (mirrors the per-card flow).
        accept_cover=not has_cover,
    )


@app.post("/api/isbn/apply-all")
async def api_isbn_apply_all():
    """Bulk-apply every green (externally-confirmed) ISBN card in one action.

    Clears the whole green pile on /isbn at once. We iterate the same `isbn`
    bucket the page renders, keep only books whose trust is "green" (fetched
    canonical metadata matches the extraction), and write the identical fields
    the per-card "Apply this ISBN's metadata" button would — via the shared
    `_proposal_from_fetched` → `_build_accept_fields` → `_write_accepted` path.

    Deliberately conservative:
    - Red/yellow ISBNs are skipped; those still need a human to eyeball the
      mismatch, so they're never applied unattended.
    - The whole batch shares ONE safety preflight + DB snapshot. If calibre-web
      / Calibre.app is running, the batch refuses up front with a single 409 —
      not a per-book error.
    - A single bad book is collected into `errors` and the batch continues, so
      one unwritable book can't strand the rest of the pile.
    """
    with db_conn() as conn:
        buckets = _classify_tasks(conn)
        # Only books that render green on /isbn are eligible for unattended
        # apply — resolve trust through the same view the page uses.
        green_ids = [
            bid for bid in buckets["isbn"]
            if (((_title_task_view(conn, bid) or {}).get("isbn") or {})
                .get("trust") == "green")
        ]
        if not green_ids:
            return {"applied": 0, "failed": 0, "errors": []}

        paths = get_paths(LIBRARY)
        db = CalibreDB(LIBRARY)
        audit = AuditLog(script="ui_isbn_apply_all", library=LIBRARY, paths=paths,
                         args={"book_ids": green_ids})

        applied = 0
        failed = 0
        errors: list[dict] = []
        try:
            with safe_write_context(LIBRARY, backup_dir=paths.backup_dir):
                for bid in green_ids:
                    try:
                        view = _book_view(conn, bid)
                        if not view:
                            raise RuntimeError(f"book {bid} not found")
                        fields = _build_accept_fields(view, _proposal_from_fetched(view))
                        if not fields:
                            raise RuntimeError("nothing to write")
                        _write_accepted(conn, db, audit, bid, fields)
                        applied += 1
                    except Exception as e:  # noqa: BLE001 — one bad book must not abort the batch
                        failed += 1
                        errors.append({"book_id": bid, "error": str(e)})
                        audit.error(bid, str(e))
        except (CalibreWebRunningError, CalibreDesktopRunningError, BackupError) as e:
            # Preflight / snapshot refused the whole batch — surface once, not
            # per book. No writes happened (the check runs before the loop).
            audit.error(None, str(e))
            audit.write()
            raise HTTPException(409, str(e)) from e
        audit.write()
        return {"applied": applied, "failed": failed, "errors": errors}


@app.post("/api/book/{book_id}/trash")
async def api_trash_book(book_id: int):
    book = get_book(LIBRARY, book_id)
    if not book:
        raise HTTPException(404)
    paths = get_paths(LIBRARY)
    db = CalibreDB(LIBRARY)
    trash = Trash(LIBRARY)
    audit = AuditLog(script="ui_trash_book", library=LIBRARY, paths=paths, args={"book_id": book_id})
    try:
        with safe_write_context(LIBRARY, backup_dir=paths.backup_dir):
            book_dir = LIBRARY / book.path
            trashed = trash.move_book_dir(
                book_dir, book_id, book.title or "", "ui_trash_book", reason="ui trash",
            )
            try:
                db.remove([book_id])
            except Exception:
                # Calibre still lists the book, so give it its files back.
                if trashed:
                    _restore_trashed(trashed, book_dir)
                raise
            audit.record(book_id, "trashed", path=str(trashed))
    except Exception as e:  # noqa: BLE001
        audit.error(book_id, str(e))
        audit.write()
        raise HTTPException(500, str(e)) from e
    audit.write()
    with db_conn() as conn:
        scoreboard.set_decision(conn, book_id, "trashed", _now())
    return {"ok": True}


class DecisionBody(BaseModel):
    decision: str  # "accepted" | "rejected" | "pending" — sticks across worker runs


@app.post("/api/book/{book_id}/decision")
async def api_set_decision(book_id: int, body: DecisionBody):
    """Persist a per-book decision in the scoreboard.

    Used for explicit Skip/Reject and "re-open this book" actions — the
    classifier honors `accepted` and `rejected` so the inbox doesn't keep
    re-surfacing books the user already triaged. Worker re-runs update
    evidence but leave the decision alone; clear it back to `pending`
    here if you want to re-review.
    """
    if body.decision not in ("accepted", "rejected", "pending"):
        raise HTTPException(400, "decision must be accepted | rejected | pending")
    with db_conn() as conn:
        scoreboard.set_decision(conn, book_id, body.decision, _now())
    return {"ok": True, "decision": body.decision}


class CategoryAccept(BaseModel):
    bisac: list[str] = []
    tags: list[str] = []
    write_tags_to_calibre: bool = True


@app.post("/api/book/{book_id}/categories")
async def api_categories(book_id: int, body: CategoryAccept):
    paths = get_paths(LIBRARY)
    db = CalibreDB(LIBRARY)
    audit = AuditLog(script="ui_categories", library=LIBRARY, paths=paths,
                     args={"book_id": book_id, "bisac": body.bisac, "tags": body.tags})

    fields = {
        "#fix_bisac": ",".join(body.bisac),
        "#fix_ai_tags": ",".join(body.tags),
    }
    if body.write_tags_to_calibre and body.tags:
        # Merge with existing Calibre tags.
        book = get_book(LIBRARY, book_id)
        merged = sorted({*(book.tags if book else []), *body.tags})
        fields["tags"] = ",".join(merged)

    try:
        with safe_write_context(LIBRARY, backup_dir=paths.backup_dir):
            db.set_metadata(book_id, fields)
            audit.record(book_id, "categorize", fields=fields)
    except Exception as e:  # noqa: BLE001
        audit.error(book_id, str(e))
        audit.write()
        raise HTTPException(500, str(e)) from e
    audit.write()
    return {"ok": True}


# ----- API: worker -----

@app.get("/api/worker/status")
async def api_worker_status():
    with db_conn() as conn:
        status = scoreboard.get_meta(conn, "status", "{}")
    return JSONResponse(json.loads(status or "{}"))


class WorkerRun(BaseModel):
    only: list[str] | None = None


@app.post("/api/worker/run")
async def api_worker_run(body: WorkerRun | None = None):
    only = body.only if body else None
    started = _kick_worker(only=only)
    return {"started": started, "already_running": not started}


# ----- helpers -----

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ----- entry point -----

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--no-browser", action="store_true",
                        help="Don't auto-open a browser.")
    parser.add_argument("--no-worker", action="store_true",
                        help="Don't kick off an initial worker pass at startup.")
    args = parser.parse_args()

    global LIBRARY, SB_PATH
    LIBRARY = args.library.expanduser().resolve()
    SB_PATH = LIBRARY / "scoreboard.db"
    os.environ["CLEANUP_LIBRARY"] = str(LIBRARY)

    if not (LIBRARY / "metadata.db").exists():
        print(f"✗ metadata.db not found at {LIBRARY/'metadata.db'}")
        return 1
    if not SB_PATH.exists():
        scoreboard.init_db(SB_PATH)
        print(f"✓ initialized {SB_PATH}")

    if not args.no_worker:
        _kick_worker()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(f"http://{args.host}:{args.port}/")).start()

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
