"""Tests for `worker.pass_ai_metadata` — the path selection logic.

We mock the AIClient at the boundary (so no Ollama needed) and stand up
a minimal fake Calibre library on disk: metadata.db, scoreboard.db, plus
the right directory structure for `library.list_books()` to enumerate
the test books.

This is the most failure-prone piece of the worker — it gets to decide
between three execution paths per book — so the coverage is deliberately
thorough.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from cleanup import worker  # noqa: E402
from cleanup.lib import scoreboard  # noqa: E402
from cleanup.lib.ai import AIServiceError, AIServiceUnavailable  # noqa: E402


# ----- minimal Calibre library on disk -----

CALIBRE_SCHEMA = """
CREATE TABLE books (
    id INTEGER PRIMARY KEY,
    title TEXT,
    pubdate TEXT,
    path TEXT,
    has_cover BOOLEAN,
    series_index REAL DEFAULT 1.0
);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_authors_link (
    id INTEGER PRIMARY KEY, book INTEGER, author INTEGER
);
CREATE TABLE identifiers (
    book INTEGER, type TEXT, val TEXT
);
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_publishers_link (book INTEGER, publisher INTEGER);
CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
CREATE TABLE books_languages_link (book INTEGER, lang_code INTEGER);
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_tags_link (book INTEGER, tag INTEGER);
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_series_link (book INTEGER, series INTEGER);
CREATE TABLE data (book INTEGER, format TEXT);
"""


@pytest.fixture
def fake_library(tmp_path: Path):
    """A self-contained Calibre library directory + scoreboard.

    Yields the library path; the cleanup worker reads `metadata.db` straight
    from it (read-only) and writes scoreboard.db beside it.
    """
    lib = tmp_path / "lib"
    lib.mkdir()

    # metadata.db with our schema
    conn = sqlite3.connect(str(lib / "metadata.db"))
    conn.executescript(CALIBRE_SCHEMA)
    conn.commit()
    conn.close()

    # scoreboard.db schema
    scoreboard.init_db(lib / "scoreboard.db")

    # Clear the worker's module-level caches so each test starts fresh.
    worker._TEXT_CACHE.clear()
    worker._IMAGES_CACHE.clear()

    yield lib


def _insert_book(
    lib: Path,
    *,
    book_id: int,
    title: str,
    author: str = "Test Author",
    formats: list[str] = ("EPUB",),
    has_cover: bool = True,
    isbn: str | None = None,
):
    """Insert a book row + its directory + a fake format file."""
    book_dir_name = f"{title} ({book_id})"
    book_dir = lib / "Test Author" / book_dir_name
    book_dir.mkdir(parents=True)
    # File presence drives `book_files()`.
    for fmt in formats:
        (book_dir / f"book.{fmt.lower()}").write_bytes(b"FAKE")
    if has_cover:
        (book_dir / "cover.jpg").write_bytes(_tiny_jpeg())

    conn = sqlite3.connect(str(lib / "metadata.db"))
    conn.execute(
        "INSERT INTO books (id, title, path, has_cover) VALUES (?, ?, ?, ?)",
        (book_id, title, f"Test Author/{book_dir_name}", 1 if has_cover else 0),
    )
    # Author
    conn.execute("INSERT OR IGNORE INTO authors (id, name) VALUES (1, ?)", (author,))
    conn.execute(
        "INSERT INTO books_authors_link (book, author) VALUES (?, 1)", (book_id,)
    )
    for fmt in formats:
        conn.execute(
            "INSERT INTO data (book, format) VALUES (?, ?)", (book_id, fmt)
        )
    if isbn:
        conn.execute(
            "INSERT INTO identifiers (book, type, val) VALUES (?, 'isbn', ?)",
            (book_id, isbn),
        )
    conn.commit()
    conn.close()


def _tiny_jpeg() -> bytes:
    """Real 1×1 JPEG so PIL doesn't choke when the worker downscales."""
    return bytes.fromhex(
        "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707"
        "07090908"
        + "0a"
        + "0c14"
        + "0d"
        + "0c0b0b0c1912130f141d1a1f1e1d1a1c1c20242e2720222c231c1c2837292c30313434"
        "341f27393d38323c2e333432ffc00011080001000103012200021101031101ffc4001f"
        "0000010501010101010100000000000000000102030405060708090a0bffc400b51000"
        "0201030302040305050404000001"
        + "7d010203000411051221314106135161072271143281914223a106b14252d1f02433"
        "62728192a3b1c109233352f0156272d2e1f1247711357435617273f1247284911a1b1c"
        "12526a1d2e1f1227293a1b2c2dffda0008010100003f00fbd0ffd9"
    )


# ----- helpers -----

def _make_ai_response(**overrides):
    base = {
        "title": "Real Title",
        "authors": ["Real Author"],
        "isbn": None,
        "language": None,
        "publisher": None,
        "year": None,
        "confidence": 0.9,
        "evidence": "found",
        "source": "text",
    }
    base.update(overrides)
    return base


def _seed_scoreboard(sb_path: Path, book_id: int, **evidence_blocks):
    """Pre-populate evidence so we can test the 'skip if confidence >= 0.85' rule."""
    import json
    from datetime import datetime, timezone

    with scoreboard.connect(sb_path) as conn:
        scoreboard.upsert_book(
            conn,
            book_id=book_id,
            score=evidence_blocks.get("__score__", 0.0),
            isbn_score=0.0,
            status="untouched",
            evidence=evidence_blocks,
            proposed={},
            now_iso=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )


def _read_evidence(sb_path: Path, book_id: int) -> dict:
    import json
    with scoreboard.connect(sb_path) as conn:
        row = scoreboard.get_book(conn, book_id)
    return json.loads(row["evidence_json"]) if row else {}


# ----- tests -----

def test_path_c_refuses_when_no_text_no_images(monkeypatch, fake_library):
    """Book with no text + no cover → no AI call, low-conf evidence written."""
    _insert_book(fake_library, book_id=1, title="Empty Book", has_cover=False)
    # Force text extraction to return empty.
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "")
    monkeypatch.setattr(worker, "_collect_images", lambda *a, **kw: [])

    ai = MagicMock()
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(fake_library / "scoreboard.db", fake_library, ai, counters)

    ai.extract_metadata.assert_not_called()  # CRITICAL: no AI hallucination opportunity
    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    assert ev["ai"]["confidence"] == 0.10
    assert ev["ai"]["source"] == "none"
    assert "no usable input" in ev["ai"]["evidence"]


def test_path_a_text_only_when_text_is_long(monkeypatch, fake_library):
    """>=500 chars of text → AI called WITHOUT images (text path)."""
    _insert_book(fake_library, book_id=1, title="Book", has_cover=True)
    long_text = "The actual title page says Real Title. " * 20  # > 500 chars
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: long_text)
    # `_collect_images` is allowed to be called (cover-only) but worker should
    # not pass images when text is sufficient. We assert on the call args.
    monkeypatch.setattr(worker, "_collect_images", lambda library, book, *, want_pages: [])

    ai = MagicMock()
    ai.extract_metadata.return_value = _make_ai_response()
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(fake_library / "scoreboard.db", fake_library, ai, counters)

    ai.extract_metadata.assert_called_once()
    call_kwargs = ai.extract_metadata.call_args.kwargs
    assert call_kwargs["text"] == long_text
    # Either no images key, or an empty/None list.
    assert not call_kwargs.get("page_images")


def test_path_b_vision_when_text_short_and_images_present(monkeypatch, fake_library):
    """<500 chars of text + cover image → images sent to AI."""
    _insert_book(fake_library, book_id=1, title="Comic", has_cover=True)
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "")  # comic, no text
    fake_cover = b"\xff\xd8\xff\xe0fake-jpeg"
    monkeypatch.setattr(worker, "_collect_images", lambda *a, **kw: [fake_cover])

    ai = MagicMock()
    ai.extract_metadata.return_value = _make_ai_response(source="vision")
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(fake_library / "scoreboard.db", fake_library, ai, counters)

    ai.extract_metadata.assert_called_once()
    call_kwargs = ai.extract_metadata.call_args.kwargs
    assert call_kwargs["page_images"] is not None
    assert len(call_kwargs["page_images"]) == 1


def test_skips_book_with_high_confidence_unless_forced(monkeypatch, fake_library):
    """0.85+ confidence on an existing AI block short-circuits the call."""
    _insert_book(fake_library, book_id=1, title="Book", has_cover=True)
    _seed_scoreboard(
        fake_library / "scoreboard.db", 1,
        ai={"title": "Confirmed", "confidence": 0.92, "source": "text", "evidence": "ok"},
    )
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "irrelevant text")

    ai = MagicMock()
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(fake_library / "scoreboard.db", fake_library, ai, counters)

    ai.extract_metadata.assert_not_called()
    assert counters.skipped == 1


def test_force_reprocesses_high_confidence_books(monkeypatch, fake_library):
    """--force overrides the skip rule — important after a prompt change."""
    _insert_book(fake_library, book_id=1, title="Book", has_cover=True)
    _seed_scoreboard(
        fake_library / "scoreboard.db", 1,
        ai={"title": "Old Stale", "confidence": 0.95, "source": "text", "evidence": "stale"},
    )
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "x" * 600)
    monkeypatch.setattr(worker, "_collect_images", lambda *a, **kw: [])

    ai = MagicMock()
    ai.extract_metadata.return_value = _make_ai_response(title="Fresh")
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(
        fake_library / "scoreboard.db", fake_library, ai, counters, force=True,
    )

    ai.extract_metadata.assert_called_once()
    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    assert ev["ai"]["title"] == "Fresh"


def test_ai_error_stamps_evidence_when_no_good_prior(monkeypatch, fake_library):
    """When the AI call fails AND there's no useful prior evidence, write a
    low-confidence error stamp so the next run knows to retry instead of
    seeing a stale 0.9 hallucination."""
    _insert_book(fake_library, book_id=1, title="Comic", has_cover=True)
    # Prior was the v1 Gatsby hallucination — high confidence but `source=text`
    # with empty input text — i.e., evidence we don't trust.
    _seed_scoreboard(
        fake_library / "scoreboard.db", 1,
        ai={"title": "Hallucinated Gatsby", "confidence": 0.9, "source": "text",
            "evidence": "stale hallucination from when text was empty"},
    )
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "")
    monkeypatch.setattr(worker, "_collect_images", lambda *a, **kw: [b"fake-jpeg"])

    ai = MagicMock()
    ai.extract_metadata.side_effect = AIServiceError("ollama 504 timeout")
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(
        fake_library / "scoreboard.db", fake_library, ai, counters, force=True,
    )

    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    assert ev["ai"]["source"] == "error"
    assert ev["ai"]["confidence"] == 0.15
    assert "504" in ev["ai"]["evidence"]
    assert counters.errors == 1


def test_ai_error_does_NOT_overwrite_good_prior_evidence(monkeypatch, fake_library):
    """If a previous run had a confident, valid AI result (e.g. source=vision,
    conf=0.85, title=correct), a later timeout MUST NOT clobber it. The error
    is counted but the prior evidence stays.

    This is the regression we hit on the first --force re-run: books that had
    been correctly identified got reset to source=error because the second
    pass timed out.
    """
    _insert_book(fake_library, book_id=1, title="Comic", has_cover=True)
    _seed_scoreboard(
        fake_library / "scoreboard.db", 1,
        ai={"title": "The Last Avengers Story", "confidence": 0.85,
            "source": "vision", "evidence": "read from cover"},
    )
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "")
    monkeypatch.setattr(worker, "_collect_images", lambda *a, **kw: [b"fake-jpeg"])

    ai = MagicMock()
    ai.extract_metadata.side_effect = AIServiceError("ollama 504 timeout")
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(
        fake_library / "scoreboard.db", fake_library, ai, counters, force=True,
    )

    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    # Good prior preserved.
    assert ev["ai"]["title"] == "The Last Avengers Story"
    assert ev["ai"]["confidence"] == 0.85
    assert ev["ai"]["source"] == "vision"
    # Error still counted (so the user sees something went wrong).
    assert counters.errors == 1


def test_ai_unavailable_stops_pass_early(monkeypatch, fake_library):
    """Connection-level failure → break, don't keep hammering."""
    for i in range(1, 4):
        _insert_book(fake_library, book_id=i, title=f"Book {i}")
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "x" * 600)
    monkeypatch.setattr(worker, "_collect_images", lambda *a, **kw: [])

    ai = MagicMock()
    ai.extract_metadata.side_effect = AIServiceUnavailable("connect failed")
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(fake_library / "scoreboard.db", fake_library, ai, counters)

    # Only one call attempted before the break.
    assert ai.extract_metadata.call_count == 1
    assert counters.errors == 1


def test_archive_hint_passed_when_filename_useful(monkeypatch, fake_library):
    """The archive_internal_name hint reaches the AI as filename_hint."""
    _insert_book(fake_library, book_id=1, title="MUDDLED TITLE", formats=["CBZ"])
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "")
    monkeypatch.setattr(worker, "_collect_images", lambda *a, **kw: [b"jpg"])
    monkeypatch.setattr(
        worker, "_archive_hint",
        lambda library, book: "Real Title - Subtitle (Publisher)",
    )

    ai = MagicMock()
    ai.extract_metadata.return_value = _make_ai_response()
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(fake_library / "scoreboard.db", fake_library, ai, counters)

    kwargs = ai.extract_metadata.call_args.kwargs
    assert kwargs["filename_hint"] == "Real Title - Subtitle (Publisher)"


def test_ai_title_with_zero_context_overlap_is_derated(monkeypatch, fake_library):
    """If the AI returns a title that shares NO tokens with the embedded
    title, filename hint, or archive name, that's almost certainly a
    hallucination. Real-world hit: moondream returned "AVENGERS" as the
    title for a book whose stored title was "BATMAN BY GRANT MORRISON" and
    whose .cbr filename also said "BATMAN". The score and stored confidence
    must reflect that the proposal is unreliable.
    """
    _insert_book(fake_library, book_id=1,
                 title="BATMAN BY GRANT MORRISON, BOOK 1", has_cover=True)
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "")
    monkeypatch.setattr(worker, "_collect_images", lambda *a, **kw: [b"jpg"])
    monkeypatch.setattr(
        worker, "_archive_hint",
        lambda library, book: "BATMAN BY GRANT MORRISON - Book 1 (DC)",
    )

    ai = MagicMock()
    ai.extract_metadata.return_value = _make_ai_response(
        title="AVENGERS",  # ← shares no tokens with Batman context
        authors=["Some Person"],
        confidence=0.85,
        source="vision",
    )
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(
        fake_library / "scoreboard.db", fake_library, ai, counters, force=True,
    )

    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    # AI title still recorded (so the UI can show what was extracted) but at
    # a low effective confidence — well below the 0.70 needs_attention floor.
    assert ev["ai"]["title"] == "AVENGERS"
    assert ev["ai"]["confidence"] <= 0.30, (
        f"hallucination escaped derating: conf={ev['ai']['confidence']}"
    )
    # And surfaced in the evidence text so a human can see why.
    assert "no overlap" in (ev["ai"]["evidence"] or "").lower()


def test_ai_title_with_partial_overlap_is_kept(monkeypatch, fake_library):
    """The filter should NOT derate confident matches that overlap context.
    Real comic books: AI returns "The Last Avengers Story (1996)" for a
    book whose stored title is "AVENGERS" — shares the "AVENGERS" token,
    so it's a confident correction not a hallucination.
    """
    _insert_book(fake_library, book_id=1, title="AVENGERS", has_cover=True)
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "")
    monkeypatch.setattr(worker, "_collect_images", lambda *a, **kw: [b"jpg"])
    monkeypatch.setattr(
        worker, "_archive_hint",
        lambda library, book: "AVENGERS - THE LAST AVENGERS STORY",
    )

    ai = MagicMock()
    ai.extract_metadata.return_value = _make_ai_response(
        title="The Last Avengers Story (1996)",
        authors=["Peter David"],
        confidence=0.85,
        source="vision",
    )
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(
        fake_library / "scoreboard.db", fake_library, ai, counters, force=True,
    )

    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    assert ev["ai"]["title"] == "The Last Avengers Story (1996)"
    assert ev["ai"]["confidence"] == 0.85  # untouched


def test_new_ai_title_clears_stale_categorize(monkeypatch, fake_library):
    """When AI re-extracts and the title changes, the old categorize result
    must be cleared — those tags were derived from the wrong title."""
    _insert_book(fake_library, book_id=1, title="Book", has_cover=True)
    _seed_scoreboard(
        fake_library / "scoreboard.db", 1,
        ai={"title": "Old Wrong Title", "confidence": 0.5, "source": "text",
            "evidence": "weak"},
        category={
            "bisac": [{"code": "FIC027000", "label": "Romance", "confidence": 0.8}],
            "tags": ["contemporary romance"],
        },
    )
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "x" * 600)
    monkeypatch.setattr(worker, "_collect_images", lambda *a, **kw: [])

    ai = MagicMock()
    ai.extract_metadata.return_value = _make_ai_response(
        title="The Last Avengers Story", confidence=0.92,
    )
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(
        fake_library / "scoreboard.db", fake_library, ai, counters, force=True,
    )

    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    assert ev["ai"]["title"] == "The Last Avengers Story"
    # Stale category cleared.
    assert ev.get("category") == {}


def test_same_ai_title_preserves_categorize(monkeypatch, fake_library):
    """If the title didn't change on a re-run, keep the existing tags — no
    point making the next categorize pass redo work."""
    _insert_book(fake_library, book_id=1, title="Book", has_cover=True)
    _seed_scoreboard(
        fake_library / "scoreboard.db", 1,
        ai={"title": "Stable Title", "confidence": 0.6, "source": "text",
            "evidence": "ok"},
        category={"bisac": [{"code": "FIC028000", "label": "SF", "confidence": 0.8}],
                  "tags": ["sci-fi"]},
    )
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "x" * 600)
    monkeypatch.setattr(worker, "_collect_images", lambda *a, **kw: [])

    ai = MagicMock()
    ai.extract_metadata.return_value = _make_ai_response(
        title="Stable Title", confidence=0.92,
    )
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(
        fake_library / "scoreboard.db", fake_library, ai, counters, force=True,
    )

    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    assert ev["category"]["tags"] == ["sci-fi"]  # preserved


def test_path_c_uses_embedded_metadata_as_fallback(monkeypatch, fake_library):
    """When refusing the AI, the embedded title/authors must still propagate
    into the evidence (so downstream scoring isn't completely starved)."""
    _insert_book(fake_library, book_id=1, title="Embedded Title",
                 author="Embedded Author", has_cover=False)
    monkeypatch.setattr(worker, "_first_page_text", lambda *a, **kw: "")
    monkeypatch.setattr(worker, "_collect_images", lambda *a, **kw: [])

    ai = MagicMock()
    counters = worker.WorkerCounters(pass_name="ai_metadata", started_at="now")
    worker.pass_ai_metadata(fake_library / "scoreboard.db", fake_library, ai, counters)

    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    assert ev["ai"]["title"] == "Embedded Title"
    assert ev["ai"]["authors"] == ["Embedded Author"]
