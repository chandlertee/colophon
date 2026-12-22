"""Background cleanup worker.

One long pass through the library that:

    ingest        → ensure every book has a scoreboard row
    extract       → pull first-page text into a per-book cache
    ai_metadata   → call noetica for title/author/ISBN extraction
    isbn_vision   → read ISBN off the copyright page when text has none
    isbn_fetch    → fetch canonical metadata for every candidate ISBN
    isbn_score    → score each ISBN against the accumulated evidence
    cluster       → build duplicate clusters from signatures + embeddings
    ai_confirm    → triple-confirm each unconfirmed cluster
    covers        → flag missing covers
    junk_detect   → classify suspect records
    categorize    → BISAC + AI tags for confirmed books
    sync          → write #fix_confidence / #fix_status / #fix_* into Calibre

Every pass is idempotent: it skips books whose relevant evidence block is
already fresh. Re-running the worker is safe and cheap.

AI passes degrade gracefully when noetica is unreachable — the worker
logs a warning and keeps going with the mechanical passes.

CLI:
    python -m cleanup.worker --library "/path/to/Calibre Library"
    python -m cleanup.worker --library "..." --only ingest,extract,cluster
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# Allow running as module from cleanup/'s parent.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cleanup.lib import scoreboard, similarity, isbn as isbn_lib  # noqa: E402
from cleanup.lib.ai import AIClient, AIServiceError, AIServiceUnavailable  # noqa: E402
from cleanup.lib.calibredb import CalibreDB  # noqa: E402
from cleanup.lib.extract import (  # noqa: E402
    extract_epub_text,
    extract_pdf_first_pages,
    extract_pdf_last_pages,
    extract_via_convert,
    find_ebook_convert,
    find_ebook_meta,
    find_isbn_in_text,
    find_pdftotext,
    is_useful_authors,
    is_useful_title,
    read_embedded_metadata,
)
from cleanup.lib import fetcher as fetcher_mod  # noqa: E402
from cleanup.lib.images import (  # noqa: E402
    archive_internal_name,
    cover_image_bytes,
    encode_b64,
    extract_archive_first_pages,
    extract_archive_last_pages,
    normalize_archive_name_hint,
    render_pdf_first_pages,
)
from cleanup.lib.library import BookRecord, book_files, cover_path, list_books  # noqa: E402
from cleanup.lib.paths import get_paths  # noqa: E402

logger = logging.getLogger(__name__)

ALL_PASSES = [
    "ingest",
    "extract",
    "verify_files",  # structural check: does each book's file actually open?
    "ai_metadata",
    "isbn_vision",  # NEW: read ISBN off the copyright page when text has none
    "isbn_fetch",   # NEW: pull canonical metadata for every candidate ISBN
    "isbn_score",   # now incorporates fetched-data agreement
    "cluster",
    "ai_confirm",
    "covers",
    "junk_detect",
    "categorize",
    "sync",
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class WorkerCounters:
    """Per-pass stats for status display."""

    pass_name: str = ""
    started_at: str = ""
    processed: int = 0
    skipped: int = 0
    errors: int = 0
    ai_calls: int = 0
    notes: list[str] = field(default_factory=list)


@dataclass
class WorkerStatus:
    """Worker process status, written to scoreboard meta for the web app."""

    library: str
    started_at: str
    finished_at: str | None = None
    current_pass: str | None = None
    ai_healthy: bool | None = None
    counters: dict[str, WorkerCounters] = field(default_factory=dict)
    error: str | None = None

    def to_json(self) -> str:
        return json.dumps(
            {
                "library": self.library,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "current_pass": self.current_pass,
                "ai_healthy": self.ai_healthy,
                "error": self.error,
                "counters": {
                    name: {
                        "pass_name": c.pass_name,
                        "started_at": c.started_at,
                        "processed": c.processed,
                        "skipped": c.skipped,
                        "errors": c.errors,
                        "ai_calls": c.ai_calls,
                        "notes": c.notes,
                    }
                    for name, c in self.counters.items()
                },
            },
            ensure_ascii=False,
        )


# Cache for extracted first-page text — avoids re-running pdftotext on every worker pass.
_TEXT_CACHE: dict[int, str] = {}
# Cache for collected images per book_id (list of JPEG bytes). Vision payloads are
# expensive to assemble — render PDF pages once, reuse.
_IMAGES_CACHE: dict[int, list[bytes]] = {}
# Minimum text length before we trust the text-only AI path. Below this we
# always reach for images; below MIN_AI_TEXT we refuse to even call the AI on
# the text path (would invite hallucination).
USEFUL_TEXT_THRESHOLD = 500
MIN_AI_TEXT = 80


def _first_page_text(library: Path, book: BookRecord, *, max_bytes: int = 12_000) -> str:
    """Best-effort text grab from the book. Now pulls BOTH the first N pages
    AND the last N pages — ISBNs frequently live on the back cover / indicia
    of trade paperbacks and comic collections, so a front-only scan misses
    them. The two ranges are concatenated with a marker so the ISBN regex
    can still walk the combined buffer.

    Caches per book_id for the worker's lifetime."""
    cached = _TEXT_CACHE.get(book.book_id)
    if cached is not None:
        return cached

    files = book_files(library, book)
    if not files:
        _TEXT_CACHE[book.book_id] = ""
        return ""

    # Prefer EPUB → PDF → other.
    files.sort(key=lambda p: 0 if p.suffix.lower() == ".epub" else 1 if p.suffix.lower() == ".pdf" else 2)
    text = ""
    for f in files:
        suffix = f.suffix.lower()
        if suffix == ".epub":
            text = extract_epub_text(f, max_bytes=max_bytes)
        elif suffix == ".pdf":
            pdftotext = find_pdftotext()
            if pdftotext:
                front = extract_pdf_first_pages(f, pdftotext, n_pages=5)
                back = extract_pdf_last_pages(f, pdftotext, n_pages=5)
                # Front is most useful for title-page detection; back is
                # most useful for ISBN. Concatenate front first so title
                # extraction prompts still see it in canonical position.
                combined = front
                if back and back not in front:
                    combined = f"{front}\n\n[---BACK PAGES---]\n\n{back}"
                text = combined[:max_bytes]
        if not text:
            convert = find_ebook_convert()
            if convert:
                text = extract_via_convert(f, convert, max_bytes=max_bytes)
        if text and len(text.strip()) > 200:
            break

    _TEXT_CACHE[book.book_id] = text
    return text


def _embedded_metadata(book: BookRecord, library: Path) -> dict:
    """Read embedded metadata via ebook-meta from the first format file."""
    files = book_files(library, book)
    if not files:
        return {}
    try:
        meta_bin = find_ebook_meta()
    except FileNotFoundError:
        return {}
    return read_embedded_metadata(files[0], meta_bin) or {}


def _collect_images(library: Path, book: BookRecord, *, want_pages: bool) -> list[bytes]:
    """Gather up to 3 images for the AI vision path.

    Always tries the cover (cheapest, always present when has_cover=True).
    When `want_pages=True`, also pulls first page(s) from the primary file:

      .cbz / .cbr → first 2 archive image entries (real interior pages)
      PDF         → first 2 rendered pages via pdftoppm

    Cached per book_id so re-running passes is free.
    """
    if book.book_id in _IMAGES_CACHE:
        return _IMAGES_CACHE[book.book_id]

    images: list[bytes] = []

    cover = cover_path(library, book)
    if cover:
        b = cover_image_bytes(cover)
        if b:
            images.append(b)

    if want_pages:
        files = book_files(library, book)
        # Prefer archive (.cbz/.cbr) → PDF → others.
        files.sort(key=lambda p: (
            0 if p.suffix.lower() in (".cbz", ".cbr") else
            1 if p.suffix.lower() == ".pdf" else 2
        ))
        for f in files:
            suffix = f.suffix.lower()
            page_imgs: list[bytes] = []
            if suffix in (".cbz", ".cbr"):
                # Front page (title/splash) + back page (indicia where ISBN
                # lives for comics). One of each = 2 images, still under the
                # vision-token-cost cap when combined with the cover.
                page_imgs = extract_archive_first_pages(f, n=1)
                page_imgs.extend(extract_archive_last_pages(f, n=1))
            elif suffix == ".pdf":
                page_imgs = render_pdf_first_pages(f, n=2)
            if page_imgs:
                images.extend(page_imgs)
                break  # one file is enough

    # Hard cap: vision token cost scales with image count.
    images = images[:3]
    _IMAGES_CACHE[book.book_id] = images
    return images


def _format_notes(evidence: dict) -> str:
    """Human-readable summary of what we found, written to `#fix_notes`.

    The previous format was cryptic field=value lines ("junk=book (0.55)")
    which weren't actionable in the Calibre UI. This version foregrounds
    the AI proposal so a user scanning the column knows what's been
    suggested without having to open the web app.

    Example output:

        Proposed title:  The Last Avengers Story
        Proposed authors: Peter David
        Confidence: 0.94 (vision · read title from cover)

        ISBN: 9780441172719 (copyright_label, conf 0.85)
        Classifier: book
    """
    ai = evidence.get("ai") or {}
    isbn_e = evidence.get("isbn") or {}
    junk = evidence.get("junk") or {}
    file_ev = evidence.get("file") or {}

    lines: list[str] = []

    # File problems lead — an unopenable file is the most important thing to
    # see in the column, above any (possibly-correct) metadata proposal.
    if file_ev.get("ok") is False:
        lines.append(f"⚠ FILE UNUSABLE: {file_ev.get('reason') or 'unknown'}")

    title = (ai.get("title") or "").strip()
    authors = ai.get("authors") or []
    if title:
        lines.append(f"Proposed title:   {title}")
        if authors:
            lines.append(f"Proposed authors: {', '.join(authors)}")
        conf_str = f"{float(ai.get('confidence', 0)):.2f}"
        src = ai.get("source") or "?"
        evidence_text = (ai.get("evidence") or "").strip()
        if evidence_text:
            lines.append(f"Confidence: {conf_str} ({src} · {evidence_text})")
        else:
            lines.append(f"Confidence: {conf_str} ({src})")
    elif ai.get("source") == "error":
        lines.append(f"AI failed: {(ai.get('evidence') or '').strip() or '(no detail)'}")
    elif ai.get("source") == "none":
        lines.append("AI skipped — no usable input (text empty, no cover/page images)")

    if isbn_e.get("canonical"):
        suspect = " — SUSPECT" if isbn_e.get("suspect") else ""
        lines.append(
            f"\nISBN: {isbn_e['canonical']} ({isbn_e.get('source', '?')}, "
            f"conf {float(isbn_e.get('confidence', 0)):.2f}){suspect}"
        )

    if junk.get("verdict") and junk["verdict"] != "book":
        lines.append(f"Classifier: {junk['verdict']} ({float(junk.get('confidence', 0)):.2f})")

    return "\n".join(lines) if lines else "no signal"


def _derate_if_context_orphan(
    ai_resp: dict | None,
    *,
    embedded_title: str | None,
    filename_hint: str | None,
) -> dict | None:
    """If the AI's proposed title shares no tokens with the surrounding
    context, cap its recorded confidence at 0.30 — context-orphan titles
    are almost always model hallucinations on vision-only inputs.

    Returns the response dict (possibly mutated). Safe on None / empty
    inputs.
    """
    if not ai_resp:
        return ai_resp
    ai_title = (ai_resp.get("title") or "").strip()
    if not ai_title:
        return ai_resp

    # Collect every context source we have.
    contexts: list[str] = []
    if embedded_title:
        contexts.append(embedded_title)
    if filename_hint:
        contexts.append(filename_hint)
    # If we have no context to compare against (rare — only happens for
    # books missing both embedded metadata and a file path), trust the AI.
    if not contexts:
        return ai_resp

    ai_tokens = set(similarity.normalize_title(ai_title).split())
    # Drop short generic tokens that overlap trivially (articles, "the").
    ai_tokens = {t for t in ai_tokens if len(t) >= 3}
    if not ai_tokens:
        return ai_resp

    for ctx in contexts:
        ctx_tokens = set(similarity.normalize_title(ctx).split())
        ctx_tokens = {t for t in ctx_tokens if len(t) >= 3}
        if ai_tokens & ctx_tokens:
            return ai_resp  # at least one shared meaningful token

    # No overlap with any context source — likely hallucination.
    ai_resp["confidence"] = min(float(ai_resp.get("confidence") or 0), 0.30)
    note = (
        f"⚠ no overlap with context (embedded: {embedded_title!r}, "
        f"filename: {filename_hint!r}); confidence capped at 0.30"
    )
    existing_evidence = (ai_resp.get("evidence") or "").strip()
    ai_resp["evidence"] = f"{existing_evidence}\n{note}" if existing_evidence else note
    return ai_resp


def _prior_is_trustworthy(prior_ai: dict, current_text_len: int) -> bool:
    """Decide whether a previous AI result is worth keeping in the face of a
    fresh transient failure.

    Trustworthy = came from a real extraction path (vision or text), recorded
    a confidence of at least 0.5, has a non-empty title, AND — if it claims
    `source: text` — the current text extraction also produced real text.
    The last clause catches the v1 Gatsby hallucination shape: a high-conf
    `source: text` result for a book whose file has no text layer. Such a
    prior is fake and an error stamp is genuinely an improvement.
    """
    if not prior_ai:
        return False
    src = prior_ai.get("source")
    if src in (None, "error", "none"):
        return False
    if float(prior_ai.get("confidence") or 0) < 0.5:
        return False
    if not (prior_ai.get("title") or "").strip():
        return False
    # source=text but no actual text available now → almost certainly a
    # legacy hallucination. Distrust.
    if src == "text" and current_text_len < MIN_AI_TEXT:
        return False
    return True


def _best_title(embedded: dict, book: BookRecord) -> str | None:
    """Prefer the embedded title only when it's plausibly real.

    `ebook-meta` happily returns "Book", "Unknown", or the literal filename
    as the title when no proper metadata is embedded. Those aren't better
    than the Calibre-stored title — they're worse — so we fall through.
    """
    et = embedded.get("title")
    if is_useful_title(et):
        return et
    return book.title


def _best_authors(embedded: dict, book: BookRecord) -> list[str]:
    """Prefer the embedded authors only when at least one looks real."""
    ea = embedded.get("authors") or []
    if is_useful_authors(ea):
        return ea
    return book.authors


def _archive_hint(library: Path, book: BookRecord) -> str | None:
    """Strongest filename hint we can produce: the internal directory name
    inside the .cbz/.cbr, cleaned of scanner-group tags. Falls back to the
    on-disk filename when the archive has nothing usable.
    """
    files = book_files(library, book)
    for f in files:
        if f.suffix.lower() in (".cbz", ".cbr"):
            inner = archive_internal_name(f)
            cleaned = normalize_archive_name_hint(inner)
            if cleaned:
                return cleaned
    return files[0].name if files else None


# ----- passes -----

def pass_ingest(sb_path: Path, library: Path, counters: WorkerCounters) -> None:
    """Ensure every book has a scoreboard row with embedded metadata captured."""
    books = list_books(library)
    with scoreboard.connect(sb_path) as conn:
        for book in books:
            embedded = {
                "title": book.title,
                "authors": book.authors,
                "isbn": book.isbn,
                "publisher": book.publisher,
                "languages": book.languages,
                "tags": book.tags,
                "formats": book.formats,
                "has_cover": book.has_cover,
                "path": book.path,
            }
            scoreboard.merge_book_evidence(
                conn,
                book.book_id,
                {"embedded": embedded},
                now_iso(),
            )
            counters.processed += 1


def pass_extract(sb_path: Path, library: Path, counters: WorkerCounters) -> None:
    """Warm the first-page text cache and record what we extracted.

    Stored as `evidence['text']['length']` only — we don't persist the text
    itself in scoreboard.db (too big). The in-memory cache serves subsequent
    passes during the same worker run.
    """
    books = list_books(library)
    with scoreboard.connect(sb_path) as conn:
        for book in books:
            text = _first_page_text(library, book)
            isbn_match = find_isbn_in_text(text) if text else None
            scoreboard.merge_book_evidence(
                conn,
                book.book_id,
                {
                    "text": {
                        "length": len(text),
                        "isbn_from_text": isbn_match[0] if isbn_match else None,
                        "isbn_source": (
                            "first_pages_bare" if isbn_match else None
                        ),
                    }
                },
                now_iso(),
            )
            counters.processed += 1


def pass_verify_files(sb_path: Path, library: Path, counters: WorkerCounters) -> None:
    """Check that each book's format file actually opens (structural check).

    High metadata confidence doesn't mean the ebook is readable — a truncated,
    corrupt, or placeholder file can still match a title/ISBN and score 1.0.
    We record a `file` evidence block; `derive_score` caps the overall score
    for a book whose primary file is broken, so it can never reach 'confirmed'
    on metadata identity alone.
    """
    from cleanup.lib.integrity import check_format_integrity

    books = list_books(library)
    with scoreboard.connect(sb_path) as conn:
        for book in books:
            files = book_files(library, book)
            if not files:
                scoreboard.merge_book_evidence(
                    conn, book.book_id,
                    {"file": {"ok": False, "reason": "no format files attached",
                              "format": None, "bytes": 0}},
                    now_iso(),
                )
                counters.processed += 1
                counters.notes.append(f"book {book.book_id}: no format files")
                continue
            # Judge the largest format file as the primary one.
            def _size(p: Path) -> int:
                try:
                    return p.stat().st_size
                except OSError:
                    return 0
            primary = max(files, key=_size)
            ok, reason = check_format_integrity(primary)
            scoreboard.merge_book_evidence(
                conn, book.book_id,
                {"file": {"ok": ok, "reason": reason,
                          "format": primary.suffix.lower().lstrip("."),
                          "bytes": _size(primary)}},
                now_iso(),
            )
            counters.processed += 1
            if not ok:
                counters.notes.append(f"book {book.book_id}: {reason}")


def pass_ai_metadata(
    sb_path: Path,
    library: Path,
    ai: AIClient,
    counters: WorkerCounters,
    force: bool = False,
) -> None:
    """Ask the AI for canonical title/authors/ISBN per book.

    Three execution paths, picked per book by what's actually available:

      A. Real text (>= USEFUL_TEXT_THRESHOLD chars)  → text-only call.
      B. Short or no text, images available           → vision call with
         cover + first 1-2 page images + cleaned filename hint.
      C. No text AND no images                        → DO NOT call the AI.
         We write a low-confidence "no signal" record directly. Previously
         this case let the model hallucinate (it would invent a Great
         Gatsby title page for empty input).

    Vision is reserved for path B because it's ~10× more expensive than text.
    """
    books = list_books(library)
    with scoreboard.connect(sb_path) as conn:
        for book in books:
            row = scoreboard.get_book(conn, book.book_id)
            evidence = json.loads(row["evidence_json"] or "{}") if row else {}
            if not force and evidence.get("ai", {}).get("confidence", 0) >= 0.85:
                counters.skipped += 1
                continue

            text = _first_page_text(library, book)
            embedded = _embedded_metadata(book, library)
            archive_hint = _archive_hint(library, book)

            text_len = len(text.strip())
            usable_text = text_len >= USEFUL_TEXT_THRESHOLD

            # Decide whether we need images. Cover is always-cheap; first
            # pages are only worth the trouble when text alone is weak.
            want_pages = not usable_text
            images = _collect_images(library, book, want_pages=want_pages)

            # ----- Path C: no signal at all → refuse to call AI -----
            if text_len < MIN_AI_TEXT and not images:
                scoreboard.merge_book_evidence(
                    conn, book.book_id,
                    {"ai": {
                        "title": _best_title(embedded, book),
                        "authors": _best_authors(embedded, book),
                        "isbn": embedded.get("isbn") or book.isbn,
                        "language": None,
                        "publisher": None,
                        "year": None,
                        "confidence": 0.10,
                        "evidence": (
                            "no usable input — text empty and no cover/page "
                            "images available. Embedded metadata is the only "
                            "signal and is not verified."
                        ),
                        "source": "none",
                    }},
                    now_iso(),
                )
                counters.skipped += 1
                continue

            # Cleaned hint > raw filename. Many .cbz internal names embed
            # the real title (`Assembled - Five Decades...`) when the
            # Calibre-stored title is something muddled.
            filename_hint = archive_hint

            try:
                resp = ai.extract_metadata(
                    text=text,
                    page_images=encode_b64(images) if images else None,
                    filename_hint=filename_hint,
                    embedded_title=_best_title(embedded, book),
                    embedded_authors=_best_authors(embedded, book),
                    embedded_isbn=embedded.get("isbn") or book.isbn,
                )
                counters.ai_calls += 1
                if images:
                    counters.notes.append(
                        f"book {book.book_id}: vision path "
                        f"({len(images)} img, text_len={text_len})"
                    )
            except AIServiceUnavailable as e:
                counters.errors += 1
                counters.notes.append(f"book {book.book_id}: {e}")
                # Stop hammering — noetica is down.
                logger.warning("ai_metadata: noetica unreachable, stopping pass: %s", e)
                break
            except AIServiceError as e:
                counters.errors += 1
                counters.notes.append(f"book {book.book_id}: {e}")
                # Only stamp the error when there isn't a *trustworthy* prior
                # result. A previous successful vision/text extraction with
                # decent confidence must NOT be clobbered by a transient
                # timeout — that regression was killing data we'd already
                # spent minutes earning. We DO overwrite when the prior was
                # `error`, `none`, or low-confidence text-on-empty-input
                # (the v1 Gatsby hallucination shape).
                prior = (evidence.get("ai") or {})
                if not _prior_is_trustworthy(prior, text_len):
                    scoreboard.merge_book_evidence(
                        conn, book.book_id,
                        {"ai": {
                            "title": _best_title(embedded, book),
                            "authors": _best_authors(embedded, book),
                            "isbn": embedded.get("isbn") or book.isbn,
                            "language": None, "publisher": None, "year": None,
                            "confidence": 0.15,
                            "evidence": f"AI call failed: {str(e)[:200]}",
                            "source": "error",
                        }},
                        now_iso(),
                    )
                continue

            # Hallucination filter: when AI returns a title that shares NO
            # meaningful tokens with the surrounding context (embedded title,
            # filename hint, archive name), it's almost certainly the model
            # confidently inventing something — moondream did this for
            # BATMAN BY GRANT MORRISON books, returning "AVENGERS" from the
            # cover. Keep the value (so the UI can show what was extracted)
            # but cap the confidence so it doesn't push the score upward.
            resp = _derate_if_context_orphan(
                resp,
                embedded_title=embedded.get("title") or book.title,
                filename_hint=archive_hint,
            )

            # When AI title changes, the prior categorize result was based on a
            # different (probably wrong) title — drop it so the next categorize
            # pass re-classifies against the new title. Otherwise users see
            # stale tags like "contemporary romance" on an Avengers comic that
            # was originally categorized when its title was garbled.
            prior_ai_title = (evidence.get("ai") or {}).get("title")
            new_ai_title = (resp or {}).get("title")
            new_blocks: dict = {"ai": resp}
            if prior_ai_title != new_ai_title and (evidence.get("category")):
                new_blocks["category"] = {}  # explicit clear

            scoreboard.merge_book_evidence(
                conn,
                book.book_id,
                new_blocks,
                now_iso(),
            )
            counters.processed += 1


# Minimum vision confidence before we'll trust an OCR'd ISBN. A blurry digit
# run is worse than none — it points the fetch at the wrong book.
VISION_ISBN_MIN_CONF = 0.50


def _has_any_isbn_candidate(evidence: dict, book: BookRecord) -> bool:
    """True if any non-vision source already gave us an ISBN. Vision scanning
    is expensive, so it only fires when nothing cheaper found one."""
    return bool(
        (evidence.get("embedded") or {}).get("isbn")
        or (evidence.get("ai") or {}).get("isbn")
        or (evidence.get("text") or {}).get("isbn_from_text")
        or book.isbn
    )


def _collect_copyright_images(library: Path, book: BookRecord) -> list[bytes]:
    """Render the pages most likely to carry an ISBN: the front matter of a
    PDF (cover → title → copyright) and the first + last pages of a comic
    archive (the indicia is usually on one of them). Capped at 4 images to
    bound vision-token cost."""
    files = book_files(library, book)
    files.sort(key=lambda p: (
        0 if p.suffix.lower() in (".cbz", ".cbr") else
        1 if p.suffix.lower() == ".pdf" else 2
    ))
    for f in files:
        suffix = f.suffix.lower()
        if suffix in (".cbz", ".cbr"):
            imgs = extract_archive_first_pages(f, n=2)
            imgs.extend(extract_archive_last_pages(f, n=2))
            if imgs:
                return imgs[:4]
        elif suffix == ".pdf":
            imgs = render_pdf_first_pages(f, n=4)
            if imgs:
                return imgs[:4]
    return []


def pass_isbn_vision(
    sb_path: Path,
    library: Path,
    ai: AIClient,
    counters: WorkerCounters,
    force: bool = False,
) -> None:
    """Read an ISBN off the copyright/indicia page via vision OCR.

    The recovery path for scanned PDFs and comics with no text layer: when no
    cheaper source produced an ISBN, render the front-matter / indicia pages
    and ask the vision model to transcribe any ISBN it can literally read.
    The result feeds the normal fetch → score → apply pipeline, so a scanned
    book can still reach the one-click ISBN queue.
    """
    books = list_books(library)
    with scoreboard.connect(sb_path) as conn:
        for book in books:
            row = scoreboard.get_book(conn, book.book_id)
            evidence = json.loads(row["evidence_json"] or "{}") if row else {}

            # Cheaper sources already found an ISBN → nothing to recover.
            if _has_any_isbn_candidate(evidence, book):
                counters.skipped += 1
                continue
            # Already scanned (idempotent) unless forced.
            if not force and "vision_isbn" in evidence:
                counters.skipped += 1
                continue

            images = _collect_copyright_images(library, book)
            if not images:
                counters.skipped += 1
                continue

            try:
                result = ai.scan_isbn(page_images=encode_b64(images))
                counters.ai_calls += 1
            except AIServiceUnavailable as e:
                counters.errors += 1
                counters.notes.append(f"isbn_vision: {e}")
                logger.warning("isbn_vision: noetica unreachable, stopping: %s", e)
                break
            except AIServiceError as e:
                counters.errors += 1
                counters.notes.append(f"book {book.book_id}: {e}")
                continue

            # Validate every returned candidate; keep the first checksum-valid
            # one whose confidence clears the bar.
            valid: str | None = None
            conf = float(result.get("confidence") or 0)
            if conf >= VISION_ISBN_MIN_CONF:
                for cand in result.get("isbns") or []:
                    canonical = isbn_lib.normalize_isbn(cand)
                    if canonical:
                        valid = canonical
                        break

            scoreboard.merge_book_evidence(
                conn, book.book_id,
                {"vision_isbn": {
                    "isbn": valid,
                    "confidence": conf,
                    "evidence": (result.get("evidence") or "").strip(),
                    "raw": result.get("isbns") or [],
                }},
                now_iso(),
            )
            counters.processed += 1
            if valid:
                counters.notes.append(
                    f"book {book.book_id}: vision read ISBN {valid} (conf {conf:.2f})"
                )


# Minimum AI confidence before we'll spend a title/author lookup trying to
# recover an ISBN. Below this the extracted title is too shaky to trust as a
# search key — a bad query just returns a confidently-wrong stranger.
TITLE_LOOKUP_MIN_CONF = 0.60


def _gather_isbn_candidates(evidence: dict, book: BookRecord) -> list[str]:
    """Every DISTINCT, checksum-valid ISBN this book might carry, in priority
    order. A book often prints hardcover / paperback / ebook ISBNs; the right
    one is whichever resolves to a record matching the extracted title.

    Order matters: the first title-matching `ok` fetch wins, so we lead with
    the sources most likely to be the book's own ISBN (its copyright page /
    embedded metadata) ahead of weaker ones. ISBN-10/13 alternates are NOT
    expanded here — they're a fallback wave in `_resolve_best_isbn`, tried
    only when no primary ISBN resolves.
    """
    raw_sources = [
        (evidence.get("isbn") or {}).get("canonical"),
        (evidence.get("embedded") or {}).get("isbn"),
        (evidence.get("ai") or {}).get("isbn"),
        (evidence.get("text") or {}).get("isbn_from_text"),
        (evidence.get("vision_isbn") or {}).get("isbn"),
        book.isbn,
    ]
    ordered: list[str] = []
    for raw in raw_sources:
        canonical = isbn_lib.normalize_isbn(raw)
        if canonical and canonical not in ordered:
            ordered.append(canonical)
    return ordered


def _store_block(result: dict, isbn: str) -> dict:
    """Normalize a fetch result into the evidence.isbn_fetched shape."""
    return {
        "isbn": result.get("isbn") or isbn,
        "status": result.get("status"),
        "title": result.get("title"),
        "authors": result.get("authors") or [],
        "publisher": result.get("publisher"),
        "pubdate": result.get("pubdate"),
        # Richer fields from the OPF — carried through so the apply step can
        # write series/tags/language/blurb in one click.
        "language": result.get("language"),
        "tags": result.get("tags") or [],
        "series": result.get("series"),
        "series_index": result.get("series_index"),
        "description": result.get("description"),
        "fetched_at": result.get("fetched_at"),
        "error": result.get("error") if result.get("status") != "ok" else None,
    }


def _resolve_best_isbn(
    candidates: list[str],
    extracted_title: str | None,
    fetcher_bin: str,
    cache: dict,
    cache_path: Path,
    book_id: int,
    counters: WorkerCounters,
) -> dict | None:
    """Fetch candidate ISBNs and return the store-block for the best one.

    "Best" = the first whose fetched title matches the extracted title (the
    ISBN is provably this book's); failing that, the first that resolved at
    all; failing that, the first attempt (so we still record a no_results).
    Returns None only when every fetch raised — the caller skips the book.

    Two waves: the primary candidate ISBNs first, then — only if none of them
    resolved — the ISBN-10/13 alternate of each, since a provider may index
    only the other form of the same identifier.
    """
    best_ok: dict | None = None
    first_result: dict | None = None

    def _try(isbn: str) -> dict | None:
        nonlocal best_ok, first_result
        try:
            result = fetcher_mod.get_or_fetch(
                isbn, fetcher_bin, cache, cache_path=cache_path,
            )
        except Exception as e:  # noqa: BLE001
            counters.errors += 1
            counters.notes.append(f"book {book_id} isbn fetch {isbn}: {e}")
            return None
        if first_result is None:
            first_result = _store_block(result, isbn)
        if result.get("status") == "ok":
            block = _store_block(result, isbn)
            if extracted_title and similarity.titles_match(
                result.get("title") or "", extracted_title
            ):
                return block  # provable match — best possible, stop early
            if best_ok is None:
                best_ok = block
    for isbn in candidates:
        hit = _try(isbn)
        if hit is not None:
            return hit
    # Primary wave produced a resolution — use it without spending fetches on
    # alternate forms.
    if best_ok is not None:
        return best_ok
    # No primary resolved: try the 10/13 alternate of each, looking for an ok.
    alternates: list[str] = []
    for isbn in candidates:
        for v in isbn_lib.isbn_variants(isbn):
            if v not in candidates and v not in alternates:
                alternates.append(v)
    for isbn in alternates:
        hit = _try(isbn)
        if hit is not None:
            return hit
    return best_ok or first_result


def _recover_isbn_by_title(
    ai: dict,
    extracted_title: str | None,
    fetcher_bin: str,
    cache: dict,
    cache_path: Path,
    counters: WorkerCounters,
) -> dict | None:
    """Title/author lookup to recover an ISBN for a book that has none.

    Only fires for a confident AI extraction (an uncertain title is a bad
    search key). Returns a store-block on a successful lookup that yielded an
    ISBN, else None (caller skips).
    """
    title = (ai.get("title") or "").strip()
    if not title or not is_useful_title(title):
        return None
    if float(ai.get("confidence") or 0) < TITLE_LOOKUP_MIN_CONF:
        return None
    if ai.get("source") not in ("text", "vision"):
        return None
    try:
        result = fetcher_mod.get_or_fetch_by_title(
            title, ai.get("authors") or [], fetcher_bin, cache, cache_path=cache_path,
        )
    except Exception as e:  # noqa: BLE001
        counters.errors += 1
        counters.notes.append(f"title lookup: {e}")
        return None
    if result.get("status") != "ok":
        return None
    recovered_isbn = isbn_lib.normalize_isbn(result.get("isbn"))
    if not recovered_isbn:
        return None  # lookup matched a record but it had no usable ISBN
    block = _store_block(result, recovered_isbn)
    block["source"] = "title_lookup"
    return block


def pass_isbn_fetch(sb_path: Path, library: Path, counters: WorkerCounters) -> None:
    """For every candidate ISBN, fetch its canonical metadata from external
    sources (Google Books / Amazon / Open Library / Goodreads via Calibre's
    `fetch-ebook-metadata`). Cached on disk so re-runs are free.

    Storing the fetched title/authors/year/publisher under
    `evidence.isbn_fetched` lets the next pass (isbn_score) decide whether
    the ISBN matches what the AI extracted from the actual book file —
    the strongest signal of "this ISBN is the right one for this book."
    """
    try:
        fetcher_bin = fetcher_mod.find_fetcher()
    except FileNotFoundError:
        counters.notes.append("fetch-ebook-metadata not found — install Calibre")
        logger.warning("isbn_fetch skipped: fetch-ebook-metadata not on PATH")
        return

    paths = get_paths(library)
    cache = fetcher_mod.load_cache(paths.cache_path)

    books = list_books(library)
    with scoreboard.connect(sb_path) as conn:
        for book in books:
            row = scoreboard.get_book(conn, book.book_id)
            evidence = json.loads(row["evidence_json"] or "{}") if row else {}

            already = evidence.get("isbn_fetched") or {}
            ai = evidence.get("ai") or {}
            extracted_title = (ai.get("title") or "").strip() \
                or (evidence.get("embedded") or {}).get("title")

            # Gather every DISTINCT ISBN this book might carry — a book often
            # prints hardcover / paperback / ebook ISBNs, and the right one
            # is whichever resolves to a record matching the extracted title.
            candidates = _gather_isbn_candidates(evidence, book)

            # Already have a good fetch for one of the live candidates (or its
            # 10/13 alternate)? Skip.
            known = {v for c in candidates for v in isbn_lib.isbn_variants(c)}
            if already.get("status") == "ok" and already.get("isbn") in known:
                counters.skipped += 1
                continue

            if not candidates:
                # No ISBN anywhere. Recovery path: when AI extracted a
                # confident title, a title/author lookup often *returns* the
                # ISBN, promoting this book to the one-click queue.
                recovered = _recover_isbn_by_title(
                    ai, extracted_title, fetcher_bin, cache, paths.cache_path, counters,
                )
                if recovered is None:
                    counters.skipped += 1
                    continue
                scoreboard.merge_book_evidence(
                    conn, book.book_id, {"isbn_fetched": recovered}, now_iso(),
                )
                counters.processed += 1
                counters.notes.append(
                    f"book {book.book_id}: title lookup → ISBN "
                    f"{recovered.get('isbn')} ({recovered.get('status')})"
                )
                continue

            stored = _resolve_best_isbn(
                candidates, extracted_title, fetcher_bin, cache,
                paths.cache_path, book.book_id, counters,
            )
            if stored is None:
                continue  # fetch error already recorded
            scoreboard.merge_book_evidence(
                conn, book.book_id, {"isbn_fetched": stored}, now_iso(),
            )
            counters.processed += 1
            counters.notes.append(
                f"book {book.book_id}: ISBN {stored.get('isbn')} → {stored.get('status')}"
            )


def pass_isbn_score(sb_path: Path, library: Path, counters: WorkerCounters) -> None:
    """Score every ISBN we know about against accumulated evidence."""
    books = list_books(library)
    with scoreboard.connect(sb_path) as conn:
        for book in books:
            row = scoreboard.get_book(conn, book.book_id)
            evidence = json.loads(row["evidence_json"] or "{}") if row else {}

            # Pick the best ISBN candidate: embedded > AI > text > Calibre stored.
            embedded_isbn = (evidence.get("embedded") or {}).get("isbn")
            ai_isbn = (evidence.get("ai") or {}).get("isbn")
            text_isbn = (evidence.get("text") or {}).get("isbn_from_text")
            vision_isbn = (evidence.get("vision_isbn") or {}).get("isbn")
            # A title/author lookup can recover an ISBN that lives ONLY in the
            # fetched block (no embedded/ai/text source). Honor it last so it
            # still gets scored and surfaces on the one-click queue.
            recovered_isbn = (evidence.get("isbn_fetched") or {}).get("isbn")

            chosen = (
                embedded_isbn or ai_isbn or text_isbn or vision_isbn
                or book.isbn or recovered_isbn
            )
            if not chosen:
                scoreboard.merge_book_evidence(
                    conn,
                    book.book_id,
                    {"isbn": isbn_lib.evidence_block(
                        isbn=None, canonical=None, source="none",
                        confidence=0.0, reasons=["no isbn anywhere"],
                    )},
                    now_iso(),
                )
                counters.processed += 1
                continue

            canonical = isbn_lib.normalize_isbn(chosen)
            source = (
                "copyright_label" if embedded_isbn and embedded_isbn == chosen
                else "ai_extracted" if ai_isbn and ai_isbn == chosen
                else "first_pages_bare" if text_isbn and text_isbn == chosen
                else "copyright_vision" if vision_isbn and vision_isbn == chosen
                else "title_lookup" if recovered_isbn and recovered_isbn == chosen
                else "embedded_metadata"
            )

            ai_title = (evidence.get("ai") or {}).get("title")
            embedded_title = (evidence.get("embedded") or {}).get("title")
            fetched = evidence.get("isbn_fetched") or {}
            fetched_title = fetched.get("title") if fetched.get("status") == "ok" else None

            agrees_with_embedded = _titles_agree(ai_title, embedded_title)
            # Strongest signal: does the canonical metadata at this ISBN match
            # what we extracted? Compare against BOTH AI-extracted and embedded
            # — either match is enough to confirm the ISBN is correct.
            agrees_with_ai = None
            if fetched_title:
                if _titles_agree(fetched_title, ai_title):
                    agrees_with_ai = True
                elif _titles_agree(fetched_title, embedded_title):
                    agrees_with_ai = True
                elif ai_title or embedded_title:
                    # We have something to compare against and it doesn't match.
                    agrees_with_ai = False

            conf, reasons = isbn_lib.score_isbn(
                isbn=chosen,
                source=source,
                agrees_with_ai=agrees_with_ai,
                agrees_with_embedded=agrees_with_embedded,
            )
            block = isbn_lib.evidence_block(
                isbn=chosen, canonical=canonical, source=source,
                confidence=conf, reasons=reasons,
                extra={
                    "fetched_status": fetched.get("status"),
                    "fetched_title": fetched.get("title"),
                    "fetched_authors": fetched.get("authors") or [],
                    "fetched_year": _year_from_pubdate(fetched.get("pubdate")),
                    "fetched_publisher": fetched.get("publisher"),
                    "fetched_language": fetched.get("language"),
                    "fetched_tags": fetched.get("tags") or [],
                    "fetched_series": fetched.get("series"),
                    "fetched_series_index": fetched.get("series_index"),
                    "fetched_description": fetched.get("description"),
                    "agrees_with_extracted": agrees_with_ai,
                },
            )
            scoreboard.merge_book_evidence(
                conn, book.book_id, {"isbn": block}, now_iso(),
            )
            counters.processed += 1


def _titles_agree(a: str | None, b: str | None) -> bool | None:
    """None if one side is missing; bool otherwise.

    Uses similarity.titles_match which is more forgiving than raw ratio —
    handles the common "X" / "X: A Subtitle" case that ISBN lookups produce.
    """
    if not a or not b:
        return None
    return similarity.titles_match(a, b)


def pass_cluster(sb_path: Path, library: Path, counters: WorkerCounters) -> None:
    """Build duplicate clusters using title+author signature.

    Embeddings would refine clusters further; if noetica is up we'll fetch
    them, but we do not require them — clustering works without.
    """
    books = list_books(library)
    candidates: list[similarity.ClusterCandidate] = []
    cover_paths: dict[int, str] = {}

    for book in books:
        cp = cover_path(library, book)
        if cp:
            cover_paths[book.book_id] = str(cp)
        candidates.append(
            similarity.ClusterCandidate(
                book_id=book.book_id,
                title=book.title or "",
                authors=book.authors,
                isbn_canonical=isbn_lib.normalize_isbn(book.isbn),
                isbn_confidence=0.0,  # filled below from scoreboard
                cover_phash=similarity.perceptual_hash(str(cp)) if cp else None,
            )
        )

    # Pull isbn_score and AI text into candidates from scoreboard.
    with scoreboard.connect(sb_path) as conn:
        for c in candidates:
            row = scoreboard.get_book(conn, c.book_id)
            if not row:
                continue
            evidence = json.loads(row["evidence_json"] or "{}")
            c.isbn_confidence = float((evidence.get("isbn") or {}).get("confidence", 0.0))
            ai = evidence.get("ai") or {}
            # If AI gave us a better title/authors, prefer them for signature.
            if ai.get("confidence", 0) >= 0.80:
                if ai.get("title"):
                    c.title = ai["title"]
                if ai.get("authors"):
                    c.authors = ai["authors"]

    clusters = similarity.build_clusters(candidates)

    with scoreboard.connect(sb_path) as conn:
        # Wipe stale cluster rows so removed merges don't linger.
        conn.execute("DELETE FROM cluster_member")
        conn.execute("DELETE FROM cluster")
        for member_ids in clusters:
            first = next(c for c in candidates if c.book_id == member_ids[0])
            sig = similarity.signature(first.title, first.authors)
            scoreboard.upsert_cluster(
                conn,
                signature=sig,
                member_book_ids=member_ids,
                relationship="unsure",
                ai_confidence=0.0,
                ai_agreed=False,
                now_iso=now_iso(),
            )
            counters.processed += 1


def pass_ai_confirm(
    sb_path: Path,
    library: Path,
    ai: AIClient,
    counters: WorkerCounters,
) -> None:
    """Triple-confirm each pending cluster via noetica."""
    with scoreboard.connect(sb_path) as conn:
        clusters = scoreboard.list_clusters(conn, decision="pending")
        # Process within a single connection so we update each cluster after AI returns.
        for cluster_row in clusters:
            cid = int(cluster_row["cluster_id"])
            members = scoreboard.cluster_members(conn, cid)
            if len(members) < 2:
                counters.skipped += 1
                continue

            # Pairwise AI confirm against the first member.
            anchor_id = members[0]
            anchor_book = _book_fingerprint(conn, library, anchor_id)
            min_conf = 1.0
            reasonings: list[str] = []
            differences: list[str] = []
            agreed_all = True
            relationship = "identical"
            for other_id in members[1:]:
                other_book = _book_fingerprint(conn, library, other_id)
                try:
                    verdict = ai.confirm_duplicate(anchor_book, other_book)
                    counters.ai_calls += 1
                except AIServiceUnavailable as e:
                    counters.errors += 1
                    counters.notes.append(f"cluster {cid}: {e}")
                    logger.warning("ai_confirm: noetica unreachable, stopping: %s", e)
                    return
                except AIServiceError as e:
                    counters.errors += 1
                    counters.notes.append(f"cluster {cid}: {e}")
                    continue

                if not verdict.get("is_duplicate"):
                    agreed_all = False
                min_conf = min(min_conf, float(verdict.get("confidence", 0.0)))
                reasonings.extend(verdict.get("reasonings", []))
                differences.extend(verdict.get("differences", []))
                relationship = verdict.get("relationship", relationship)

            scoreboard.upsert_cluster(
                conn,
                signature=cluster_row["signature"],
                member_book_ids=members,
                relationship=relationship,
                ai_confidence=round(min_conf, 3),
                ai_agreed=agreed_all,
                ai_reasonings=reasonings,
                differences=differences,
                now_iso=now_iso(),
            )

            # Roll the cluster verdict into each member's evidence for scoring.
            for bid in members:
                scoreboard.merge_book_evidence(
                    conn,
                    bid,
                    {"cluster": {
                        "cluster_id": cid,
                        "relationship": relationship,
                        "ai_confidence": round(min_conf, 3),
                        "agreed": agreed_all,
                        "decision": "pending",
                    }},
                    now_iso(),
                )

            counters.processed += 1


def _book_fingerprint(conn, library: Path, book_id: int) -> dict:
    """Build the dict that satisfies BookFingerprint for the AI client."""
    from cleanup.lib.library import get_book

    book = get_book(library, book_id)
    if not book:
        return {"id": book_id}

    row = scoreboard.get_book(conn, book_id)
    evidence = json.loads(row["evidence_json"] or "{}") if row else {}
    ai = evidence.get("ai") or {}
    files = book_files(library, book)
    biggest = max(files, key=lambda p: p.stat().st_size if p.exists() else 0) if files else None

    sample = _TEXT_CACHE.get(book_id, "")[:4000]

    return {
        "id": book_id,
        "title": ai.get("title") or book.title,
        "authors": ai.get("authors") or book.authors,
        "isbn": (evidence.get("isbn") or {}).get("canonical") or book.isbn,
        "publisher": book.publisher,
        "year": _year_from_pubdate(book.pubdate),
        "language": book.languages[0] if book.languages else None,
        "file_format": biggest.suffix.upper().lstrip(".") if biggest else None,
        "file_size_bytes": biggest.stat().st_size if biggest and biggest.exists() else None,
        "sample_text": sample,
    }


def _year_from_pubdate(s: str | None) -> int | None:
    if not s:
        return None
    try:
        return int(s[:4])
    except ValueError:
        return None


def pass_covers(sb_path: Path, library: Path, counters: WorkerCounters) -> None:
    """Flag missing covers."""
    books = list_books(library)
    with scoreboard.connect(sb_path) as conn:
        for book in books:
            present = book.has_cover and bool(cover_path(library, book))
            scoreboard.merge_book_evidence(
                conn,
                book.book_id,
                {"cover": {"present": present}},
                now_iso(),
            )
            counters.processed += 1


def pass_junk_detect(
    sb_path: Path,
    library: Path,
    ai: AIClient | None,
    counters: WorkerCounters,
) -> None:
    """Flag suspect records; use AI when available."""
    books = list_books(library)
    with scoreboard.connect(sb_path) as conn:
        for book in books:
            row = scoreboard.get_book(conn, book.book_id)
            evidence = json.loads(row["evidence_json"] or "{}") if row else {}
            heur = _heuristic_junk_signals(book)
            if heur["suspicion"] < 0.4 or ai is None:
                # Either looks fine, or we can't ask the AI.
                if heur["suspicion"] < 0.4:
                    scoreboard.merge_book_evidence(
                        conn,
                        book.book_id,
                        {"junk": {"verdict": "book", "confidence": 0.55,
                                  "reasoning": "no heuristic flags"}},
                        now_iso(),
                    )
                    counters.processed += 1
                else:
                    counters.skipped += 1
                continue

            text = _first_page_text(library, book)
            try:
                result = ai.classify_junk(
                    title=book.title,
                    authors=book.authors,
                    sample_text=text[:3000],
                    filename_hint=str(book_files(library, book)[0].name) if book_files(library, book) else None,
                    has_cover=book.has_cover,
                    has_isbn=bool((evidence.get("isbn") or {}).get("canonical")),
                )
                counters.ai_calls += 1
            except AIServiceUnavailable as e:
                counters.notes.append(f"junk_detect: {e}")
                logger.warning("junk_detect: noetica unreachable, stopping: %s", e)
                break
            except AIServiceError as e:
                counters.errors += 1
                counters.notes.append(f"book {book.book_id}: {e}")
                continue

            scoreboard.merge_book_evidence(
                conn,
                book.book_id,
                {"junk": result},
                now_iso(),
            )
            counters.processed += 1


def _heuristic_junk_signals(book: BookRecord) -> dict:
    """Cheap suspicion score [0,1] from book metadata alone."""
    score = 0.0
    flags: list[str] = []
    t = (book.title or "").strip().lower()
    if not t:
        score += 0.5
        flags.append("empty title")
    if t in {"unknown", "untitled", "document", "book"}:
        score += 0.4
        flags.append(f"placeholder title: {t}")
    if t.endswith((".pdf", ".epub", ".mobi", ".azw3")):
        score += 0.3
        flags.append("title is a filename")
    if not book.authors or any(a.lower() in {"unknown", "anonymous"} for a in book.authors):
        score += 0.2
        flags.append("no real authors")
    if not book.has_cover:
        score += 0.1
        flags.append("no cover")
    return {"suspicion": min(1.0, score), "flags": flags}


def pass_categorize(
    sb_path: Path,
    library: Path,
    ai: AIClient | None,
    counters: WorkerCounters,
) -> None:
    if ai is None:
        return
    books = list_books(library)
    with scoreboard.connect(sb_path) as conn:
        for book in books:
            row = scoreboard.get_book(conn, book.book_id)
            evidence = json.loads(row["evidence_json"] or "{}") if row else {}
            # Only categorize confirmed-ish books.
            score = float(row["score"]) if row else 0.0
            if score < 0.70:
                counters.skipped += 1
                continue
            if evidence.get("category"):
                counters.skipped += 1
                continue

            text = _first_page_text(library, book)
            title = (evidence.get("ai") or {}).get("title") or book.title
            authors = (evidence.get("ai") or {}).get("authors") or book.authors
            if not title:
                counters.skipped += 1
                continue
            try:
                result = ai.categorize(
                    title=title,
                    authors=authors,
                    sample_text=text[:3000],
                    isbn=(evidence.get("isbn") or {}).get("canonical"),
                )
                counters.ai_calls += 1
            except AIServiceUnavailable as e:
                counters.notes.append(f"categorize: {e}")
                logger.warning("categorize: noetica unreachable, stopping: %s", e)
                break
            except AIServiceError as e:
                counters.errors += 1
                counters.notes.append(f"book {book.book_id}: {e}")
                continue
            scoreboard.merge_book_evidence(
                conn,
                book.book_id,
                {"category": result},
                now_iso(),
            )
            counters.processed += 1


def pass_sync(
    sb_path: Path,
    library: Path,
    counters: WorkerCounters,
    dry_run: bool = False,
) -> None:
    """Write derived columns back into Calibre.

    We update:
      #fix_confidence       — overall score
      #fix_isbn_confidence  — ISBN score
      #fix_status           — derived status enum
      #fix_bisac            — BISAC codes
      #fix_ai_tags          — AI free-form tags
      #fix_notes            — short evidence summary
      #fix_reviewed         — human signoff (from scoreboard.reviewed_at)

    Fails fast if calibre-web or Calibre.app is running. Without this check
    every per-book set_metadata call would return the same conflict error
    (30 errors for a 30-book library) instead of one clear message at the
    start of the pass.
    """
    # Preflight: refuse to start the pass if a concurrent writer is up.
    # `dry_run` skips this so users can validate scoreboard state without
    # closing Calibre.app first.
    if not dry_run:
        try:
            from cleanup.lib.safety import (
                CalibreDesktopRunningError,
                CalibreWebRunningError,
                is_calibre_desktop_running,
                is_calibre_web_running,
            )
            if is_calibre_web_running():
                raise CalibreWebRunningError(
                    "calibre-web is running — refusing to sync. "
                    "Stop it (e.g. `docker compose stop calibre-web`) and re-run, "
                    "or run with --dry-run to inspect what would be written."
                )
            if is_calibre_desktop_running():
                raise CalibreDesktopRunningError(
                    "Calibre.app is running — refusing to sync. "
                    "Quit Calibre and re-run, or pass --dry-run."
                )
        except (CalibreWebRunningError, CalibreDesktopRunningError) as e:
            counters.errors += 1
            counters.notes.append(str(e))
            logger.error("sync preflight: %s", e)
            return

    db = CalibreDB(library)
    with scoreboard.connect(sb_path) as conn:
        rows = conn.execute(
            "SELECT book_id, score, isbn_score, status, evidence_json, reviewed_at FROM book"
        ).fetchall()
        for row in rows:
            bid = int(row["book_id"])
            evidence = json.loads(row["evidence_json"] or "{}")
            category = evidence.get("category") or {}
            bisac = ",".join(c.get("code", "") for c in category.get("bisac", []))
            tags = ",".join(category.get("tags", []))
            reviewed = bool(row["reviewed_at"])

            fields = {
                "#fix_confidence": f"{float(row['score']):.3f}",
                "#fix_isbn_confidence": f"{float(row['isbn_score']):.3f}",
                "#fix_status": row["status"],
                "#fix_bisac": bisac,
                "#fix_ai_tags": tags,
                "#fix_notes": _format_notes(evidence),
                # Human signoff. Calibre bool columns reject an empty string
                # ("Unknown value"), so write explicit true/false.
                "#fix_reviewed": "true" if reviewed else "false",
            }
            if dry_run:
                counters.processed += 1
                continue
            try:
                db.set_metadata(bid, fields)
                counters.processed += 1
            except Exception as e:  # noqa: BLE001
                counters.errors += 1
                counters.notes.append(f"book {bid}: {e}")


# ----- driver -----

def run(
    library: Path,
    *,
    only: list[str] | None = None,
    skip: list[str] | None = None,
    dry_run: bool = False,
    ai_url: str | None = None,
    force: bool = False,
) -> WorkerStatus:
    library = library.expanduser().resolve()
    sb_path = library / "scoreboard.db"
    if not sb_path.exists():
        scoreboard.init_db(sb_path)

    selected = [p for p in ALL_PASSES if (not only or p in only) and (not skip or p not in skip)]

    status = WorkerStatus(library=str(library), started_at=now_iso())

    with scoreboard.connect(sb_path) as conn:
        scoreboard.set_meta(conn, "status", status.to_json())

    # Open AI client once; some passes don't need it.
    ai: AIClient | None = None
    ai_cm: AIClient | None = None
    needs_ai = any(p in selected for p in ("ai_metadata", "isbn_vision", "ai_confirm", "junk_detect", "categorize"))
    if needs_ai:
        ai_cm = AIClient(base_url=ai_url) if ai_url else AIClient()
        ai = ai_cm.__enter__()
        status.ai_healthy = ai.is_healthy()
        if not status.ai_healthy:
            logger.warning(
                "noetica not healthy at %s — AI passes will be skipped.",
                ai.base_url,
            )

    try:
        for pass_name in selected:
            counter = WorkerCounters(pass_name=pass_name, started_at=now_iso())
            status.current_pass = pass_name
            status.counters[pass_name] = counter
            _persist_status(sb_path, status)

            t0 = time.time()
            try:
                if pass_name == "ingest":
                    pass_ingest(sb_path, library, counter)
                elif pass_name == "extract":
                    pass_extract(sb_path, library, counter)
                elif pass_name == "verify_files":
                    pass_verify_files(sb_path, library, counter)
                elif pass_name == "ai_metadata":
                    if ai and status.ai_healthy:
                        pass_ai_metadata(sb_path, library, ai, counter, force=force)
                elif pass_name == "isbn_vision":
                    if ai and status.ai_healthy:
                        pass_isbn_vision(sb_path, library, ai, counter, force=force)
                elif pass_name == "isbn_fetch":
                    pass_isbn_fetch(sb_path, library, counter)
                elif pass_name == "isbn_score":
                    pass_isbn_score(sb_path, library, counter)
                elif pass_name == "cluster":
                    pass_cluster(sb_path, library, counter)
                elif pass_name == "ai_confirm":
                    if ai and status.ai_healthy:
                        pass_ai_confirm(sb_path, library, ai, counter)
                elif pass_name == "covers":
                    pass_covers(sb_path, library, counter)
                elif pass_name == "junk_detect":
                    pass_junk_detect(sb_path, library, ai if status.ai_healthy else None, counter)
                elif pass_name == "categorize":
                    pass_categorize(sb_path, library, ai if status.ai_healthy else None, counter)
                elif pass_name == "sync":
                    pass_sync(sb_path, library, counter, dry_run=dry_run)
            except Exception as e:  # noqa: BLE001
                logger.exception("pass %s failed", pass_name)
                counter.errors += 1
                counter.notes.append(str(e))
                status.error = f"{pass_name}: {e}"

            counter.notes.append(f"elapsed {time.time()-t0:.1f}s")
            _persist_status(sb_path, status)

    finally:
        if ai_cm:
            ai_cm.__exit__(None, None, None)

    status.current_pass = None
    status.finished_at = now_iso()
    _persist_status(sb_path, status)
    return status


def _persist_status(sb_path: Path, status: WorkerStatus) -> None:
    with scoreboard.connect(sb_path) as conn:
        scoreboard.set_meta(conn, "status", status.to_json())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", required=True, type=Path)
    parser.add_argument("--only", help="Comma-separated pass names to run.")
    parser.add_argument("--skip", help="Comma-separated pass names to skip.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Don't write back to Calibre in the sync pass.")
    parser.add_argument("--ai-url", help="Override NOETICA_URL.")
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Re-run AI passes even on books that already have a high-confidence "
            "AI block. Useful after a prompt change or to scrub past "
            "hallucinations recorded with bogus high confidence."
        ),
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    only = [s.strip() for s in args.only.split(",")] if args.only else None
    skip = [s.strip() for s in args.skip.split(",")] if args.skip else None

    status = run(
        args.library,
        only=only,
        skip=skip,
        dry_run=args.dry_run,
        ai_url=args.ai_url,
        force=args.force,
    )

    print(f"\n✓ done in passes={list(status.counters.keys())}")
    for name, c in status.counters.items():
        print(f"  {name:15s} processed={c.processed:5d} skipped={c.skipped:5d} "
              f"errors={c.errors:3d} ai_calls={c.ai_calls:3d}")
    return 0 if not status.error else 1


if __name__ == "__main__":
    raise SystemExit(main())
