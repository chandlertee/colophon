"""Tests for `worker.pass_isbn_fetch` and the fetched-data-aware scoring.

The fetcher itself is mocked at the boundary so tests are hermetic and
deterministic — no network, no Calibre binary needed.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from cleanup import worker  # noqa: E402
from cleanup.lib import scoreboard  # noqa: E402


# Reuse the fake-library fixture pattern from the other worker test file.
CALIBRE_SCHEMA = """
CREATE TABLE books (
    id INTEGER PRIMARY KEY, title TEXT, pubdate TEXT, path TEXT,
    has_cover BOOLEAN, series_index REAL DEFAULT 1.0
);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
CREATE TABLE identifiers (book INTEGER, type TEXT, val TEXT);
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
def fake_library(tmp_path):
    import sqlite3
    lib = tmp_path / "lib"
    lib.mkdir()
    conn = sqlite3.connect(str(lib / "metadata.db"))
    conn.executescript(CALIBRE_SCHEMA)
    conn.execute("INSERT INTO authors (id, name) VALUES (1, 'A. Author')")
    conn.execute(
        "INSERT INTO books (id, title, path, has_cover) VALUES (1, 'Test', 'A. Author/Test (1)', 0)"
    )
    conn.execute("INSERT INTO books_authors_link (book, author) VALUES (1, 1)")
    conn.commit()
    conn.close()
    (lib / "A. Author" / "Test (1)").mkdir(parents=True)
    scoreboard.init_db(lib / "scoreboard.db")
    worker._TEXT_CACHE.clear()
    worker._IMAGES_CACHE.clear()
    yield lib


def _seed(sb, book_id, **blocks):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(sb) as conn:
        scoreboard.merge_book_evidence(conn, book_id, blocks, now)


def _evidence(sb, book_id):
    with scoreboard.connect(sb) as conn:
        row = scoreboard.get_book(conn, book_id)
    return json.loads(row["evidence_json"])


# ----- pass_isbn_fetch -----

def test_isbn_fetch_skips_books_without_canonical_isbn(fake_library):
    """No isbn block → nothing to fetch, skip cleanly."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1, embedded={"title": "x"})  # no isbn block

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher", return_value="/fake/bin"), \
         patch.object(worker.fetcher_mod, "load_cache", return_value={}), \
         patch.object(worker.fetcher_mod, "get_or_fetch") as mock_fetch:
        worker.pass_isbn_fetch(sb, fake_library, counters)

    mock_fetch.assert_not_called()
    assert counters.skipped == 1


def test_isbn_fetch_stores_canonical_metadata(fake_library):
    """Successful fetch writes title/authors/publisher into evidence.isbn_fetched."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          embedded={"title": "x"},
          isbn={"canonical": "9780441172719", "source": "embedded_metadata",
                "confidence": 0.5, "suspect": False})

    fetched_result = {
        "status": "ok",
        "title": "Dune",
        "authors": ["Frank Herbert"],
        "publisher": "Chilton",
        "pubdate": "1965-08-01",
        "isbn": "9780441172719",
        "fetched_at": "2026-05-27T00:00:00",
    }

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher", return_value="/fake/bin"), \
         patch.object(worker.fetcher_mod, "load_cache", return_value={}), \
         patch.object(worker.fetcher_mod, "get_or_fetch", return_value=fetched_result):
        worker.pass_isbn_fetch(sb, fake_library, counters)

    ev = _evidence(sb, 1)
    assert ev["isbn_fetched"]["status"] == "ok"
    assert ev["isbn_fetched"]["title"] == "Dune"
    assert ev["isbn_fetched"]["authors"] == ["Frank Herbert"]
    assert ev["isbn_fetched"]["isbn"] == "9780441172719"


def test_isbn_fetch_falls_back_to_ai_isbn_when_isbn_block_empty(fake_library):
    """isbn_fetch runs BEFORE isbn_score in ALL_PASSES, so on a fresh run
    evidence.isbn.canonical is empty even though evidence.ai.isbn is
    populated. The pass must fall back to the candidate sources directly
    or no fetch ever happens — exactly the regression that landed in
    production until the worker.py fix in this branch."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          embedded={"title": "x", "isbn": None},
          ai={"title": "y", "isbn": "978-0-441-17271-9", "confidence": 0.9})
    # No `isbn` block — that's the bug scenario.

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher", return_value="/fake/bin"), \
         patch.object(worker.fetcher_mod, "load_cache", return_value={}), \
         patch.object(worker.fetcher_mod, "get_or_fetch",
                      return_value={"status": "ok", "title": "Dune", "authors": [],
                                    "isbn": "9780441172719", "publisher": None,
                                    "pubdate": None, "fetched_at": "x"}) as mock_fetch:
        worker.pass_isbn_fetch(sb, fake_library, counters)

    # The hyphenated AI ISBN was normalized before being handed to the fetcher.
    mock_fetch.assert_called_once()
    isbn_arg = mock_fetch.call_args.args[0]
    assert isbn_arg == "9780441172719"
    assert counters.processed == 1
    ev = _evidence(sb, 1)
    assert ev["isbn_fetched"]["status"] == "ok"


def test_isbn_fetch_falls_back_to_embedded_isbn(fake_library):
    """Calibre's own metadata.db ISBN should be used when nothing else has one."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1, embedded={"title": "x", "isbn": "9780441172719"})

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher", return_value="/fake/bin"), \
         patch.object(worker.fetcher_mod, "load_cache", return_value={}), \
         patch.object(worker.fetcher_mod, "get_or_fetch",
                      return_value={"status": "ok", "title": "Dune", "authors": [],
                                    "isbn": "9780441172719", "publisher": None,
                                    "pubdate": None, "fetched_at": "x"}) as mock_fetch:
        worker.pass_isbn_fetch(sb, fake_library, counters)

    mock_fetch.assert_called_once()
    assert mock_fetch.call_args.args[0] == "9780441172719"
    assert counters.processed == 1


def test_isbn_fetch_falls_back_to_text_isbn(fake_library):
    """Bare-ISBN found by the text scanner in the first pages."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          embedded={"title": "x"},
          text={"isbn_from_text": "9780441172719", "length": 1234})

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher", return_value="/fake/bin"), \
         patch.object(worker.fetcher_mod, "load_cache", return_value={}), \
         patch.object(worker.fetcher_mod, "get_or_fetch",
                      return_value={"status": "ok", "title": "x", "authors": [],
                                    "isbn": "9780441172719", "publisher": None,
                                    "pubdate": None, "fetched_at": "x"}) as mock_fetch:
        worker.pass_isbn_fetch(sb, fake_library, counters)

    mock_fetch.assert_called_once()
    assert counters.processed == 1


def test_isbn_fetch_caches_per_isbn_skip_on_rerun(fake_library):
    """Already-fetched ISBN with same canonical → skip without re-calling fetcher."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          embedded={"title": "x"},
          isbn={"canonical": "9780441172719", "source": "embedded_metadata",
                "confidence": 0.5, "suspect": False},
          isbn_fetched={"isbn": "9780441172719", "status": "ok",
                        "title": "Dune", "authors": ["Frank Herbert"]})

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher", return_value="/fake/bin"), \
         patch.object(worker.fetcher_mod, "load_cache", return_value={}), \
         patch.object(worker.fetcher_mod, "get_or_fetch") as mock_fetch:
        worker.pass_isbn_fetch(sb, fake_library, counters)

    mock_fetch.assert_not_called()
    assert counters.skipped == 1


def test_isbn_fetch_refetches_when_canonical_changes(fake_library):
    """A different ISBN since the last fetch → re-fetch."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          embedded={"title": "x"},
          isbn={"canonical": "9780441172719", "source": "embedded_metadata",
                "confidence": 0.5, "suspect": False},
          isbn_fetched={"isbn": "0000000000", "status": "ok",  # stale ISBN
                        "title": "Stale Title"})

    new_result = {"status": "ok", "title": "Dune", "authors": ["Frank Herbert"],
                  "isbn": "9780441172719", "publisher": None, "pubdate": None,
                  "fetched_at": "now"}

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher", return_value="/fake/bin"), \
         patch.object(worker.fetcher_mod, "load_cache", return_value={}), \
         patch.object(worker.fetcher_mod, "get_or_fetch", return_value=new_result):
        worker.pass_isbn_fetch(sb, fake_library, counters)

    ev = _evidence(sb, 1)
    assert ev["isbn_fetched"]["title"] == "Dune"
    assert ev["isbn_fetched"]["isbn"] == "9780441172719"


def test_isbn_fetch_handles_no_results_gracefully(fake_library):
    """ISBN not found in any source → status 'no_results', not an error."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          embedded={"title": "x"},
          isbn={"canonical": "9780441172719", "source": "embedded_metadata",
                "confidence": 0.5, "suspect": False})

    no_result = {"status": "no_results", "error": "not found",
                 "fetched_at": "now"}

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher", return_value="/fake/bin"), \
         patch.object(worker.fetcher_mod, "load_cache", return_value={}), \
         patch.object(worker.fetcher_mod, "get_or_fetch", return_value=no_result):
        worker.pass_isbn_fetch(sb, fake_library, counters)

    ev = _evidence(sb, 1)
    assert ev["isbn_fetched"]["status"] == "no_results"
    assert counters.processed == 1
    assert counters.errors == 0


def test_isbn_fetch_skips_when_fetcher_binary_missing(fake_library):
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          embedded={"title": "x"},
          isbn={"canonical": "9780441172719", "source": "embedded_metadata",
                "confidence": 0.5, "suspect": False})

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher",
                      side_effect=FileNotFoundError("not installed")):
        worker.pass_isbn_fetch(sb, fake_library, counters)

    assert any("fetch-ebook-metadata not found" in n for n in counters.notes)


# ----- copyright-page vision ISBN scan -----

def test_isbn_vision_skips_when_isbn_already_present(fake_library):
    """A cheaper source already has an ISBN → don't spend a vision call."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1, embedded={"title": "x", "isbn": "9780441172719"})

    ai = Mock()
    counters = worker.WorkerCounters(pass_name="isbn_vision", started_at="now")
    with patch.object(worker, "_collect_copyright_images", return_value=[b"img"]):
        worker.pass_isbn_vision(sb, fake_library, ai, counters)

    ai.scan_isbn.assert_not_called()
    assert counters.skipped == 1


def test_isbn_vision_recovers_isbn_from_copyright_page(fake_library):
    """No ISBN anywhere + readable copyright page → store the OCR'd ISBN."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1, ai={"title": "Dune", "authors": [], "confidence": 0.5,
                     "source": "vision"})  # no isbn field

    ai = Mock()
    ai.scan_isbn.return_value = {
        "isbns": ["978-0-441-17271-9"], "confidence": 0.9,
        "evidence": "ISBN-13 on copyright page",
    }
    counters = worker.WorkerCounters(pass_name="isbn_vision", started_at="now")
    with patch.object(worker, "_collect_copyright_images", return_value=[b"img"]):
        worker.pass_isbn_vision(sb, fake_library, ai, counters)

    ai.scan_isbn.assert_called_once()
    ev = _evidence(sb, 1)
    assert ev["vision_isbn"]["isbn"] == "9780441172719"  # normalized
    assert counters.processed == 1


def test_isbn_vision_rejects_low_confidence_read(fake_library):
    """A blurry read below the confidence bar stores no usable ISBN."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1, ai={"title": "Dune", "confidence": 0.5, "source": "vision"})

    ai = Mock()
    ai.scan_isbn.return_value = {
        "isbns": ["9780441172719"], "confidence": 0.3, "evidence": "blurry",
    }
    counters = worker.WorkerCounters(pass_name="isbn_vision", started_at="now")
    with patch.object(worker, "_collect_copyright_images", return_value=[b"img"]):
        worker.pass_isbn_vision(sb, fake_library, ai, counters)

    ev = _evidence(sb, 1)
    assert ev["vision_isbn"]["isbn"] is None


def test_isbn_vision_skips_when_no_images(fake_library):
    """No renderable page images (e.g. a bare EPUB) → skip, no AI call."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1, ai={"title": "Dune", "confidence": 0.5, "source": "vision"})

    ai = Mock()
    counters = worker.WorkerCounters(pass_name="isbn_vision", started_at="now")
    with patch.object(worker, "_collect_copyright_images", return_value=[]):
        worker.pass_isbn_vision(sb, fake_library, ai, counters)

    ai.scan_isbn.assert_not_called()
    assert counters.skipped == 1


def test_isbn_vision_idempotent_skips_rescanned_book(fake_library):
    """A book already carrying a vision_isbn block isn't re-scanned."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          ai={"title": "Dune", "confidence": 0.5, "source": "vision"},
          vision_isbn={"isbn": None, "confidence": 0.2, "evidence": "blurry",
                       "raw": []})

    ai = Mock()
    counters = worker.WorkerCounters(pass_name="isbn_vision", started_at="now")
    with patch.object(worker, "_collect_copyright_images", return_value=[b"img"]):
        worker.pass_isbn_vision(sb, fake_library, ai, counters)

    ai.scan_isbn.assert_not_called()
    assert counters.skipped == 1


def test_isbn_score_uses_vision_recovered_isbn(fake_library):
    """An ISBN that exists only in the vision_isbn block must be scored with
    source copyright_vision and surface for fetch/apply."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          ai={"title": "Dune", "authors": ["Frank Herbert"], "confidence": 0.6,
              "source": "vision"},
          vision_isbn={"isbn": "9780441172719", "confidence": 0.9,
                       "evidence": "ISBN-13 on copyright page", "raw": ["..."]})

    counters = worker.WorkerCounters(pass_name="isbn_score", started_at="now")
    worker.pass_isbn_score(sb, fake_library, counters)

    isbn = _evidence(sb, 1)["isbn"]
    assert isbn["canonical"] == "9780441172719"
    assert isbn["source"] == "copyright_vision"


# ----- multi-candidate resolution -----

def test_isbn_fetch_picks_candidate_whose_title_matches_extracted(fake_library):
    """Two different ISBNs on the book; the one whose fetched title matches
    the AI-extracted title wins — even though it's not first in priority."""
    sb = fake_library / "scoreboard.db"
    # embedded ISBN points to the WRONG book; AI ISBN points to the right one.
    _seed(sb, 1,
          embedded={"title": "Dune", "isbn": "9780451524935"},   # 1984's ISBN
          ai={"title": "Dune", "authors": ["Frank Herbert"], "confidence": 0.9,
              "source": "vision", "isbn": "9780441172719"})       # Dune's ISBN

    def fake_fetch(isbn_arg, *a, **kw):
        table = {
            "9780451524935": {"status": "ok", "title": "1984",
                              "authors": ["George Orwell"], "isbn": "9780451524935"},
            "9780441172719": {"status": "ok", "title": "Dune",
                              "authors": ["Frank Herbert"], "isbn": "9780441172719"},
        }
        return {**table[isbn_arg], "publisher": None, "pubdate": None, "fetched_at": "x"}

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher", return_value="/fake/bin"), \
         patch.object(worker.fetcher_mod, "load_cache", return_value={}), \
         patch.object(worker.fetcher_mod, "get_or_fetch", side_effect=fake_fetch):
        worker.pass_isbn_fetch(sb, fake_library, counters)

    ev = _evidence(sb, 1)
    # The Dune ISBN (title match) is the stored winner, not the first-priority
    # embedded ISBN that resolves to 1984.
    assert ev["isbn_fetched"]["isbn"] == "9780441172719"
    assert ev["isbn_fetched"]["title"] == "Dune"


def test_isbn_fetch_falls_back_to_alternate_form_when_primary_no_results(fake_library):
    """Primary ISBN-13 returns nothing; its ISBN-10 alternate resolves. The
    pass should try the alternate and store the hit."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          ai={"title": "Dune", "authors": ["Frank Herbert"], "confidence": 0.9,
              "source": "vision", "isbn": "9780441172719"})

    def fake_fetch(isbn_arg, *a, **kw):
        if isbn_arg == "0441172717":  # the ISBN-10 alternate
            return {"status": "ok", "title": "Dune", "authors": ["Frank Herbert"],
                    "isbn": "9780441172719", "publisher": None, "pubdate": None,
                    "fetched_at": "x"}
        return {"status": "no_results", "error": "nope", "fetched_at": "x"}

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher", return_value="/fake/bin"), \
         patch.object(worker.fetcher_mod, "load_cache", return_value={}), \
         patch.object(worker.fetcher_mod, "get_or_fetch", side_effect=fake_fetch):
        worker.pass_isbn_fetch(sb, fake_library, counters)

    ev = _evidence(sb, 1)
    assert ev["isbn_fetched"]["status"] == "ok"
    assert ev["isbn_fetched"]["title"] == "Dune"


# ----- title/author recovery fallback -----

def test_isbn_fetch_recovers_isbn_via_title_lookup_when_none_present(fake_library):
    """No ISBN anywhere, but a confident AI title → title/author lookup
    recovers the ISBN and stores it as a title_lookup fetch."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          ai={"title": "Dune", "authors": ["Frank Herbert"], "confidence": 0.9,
              "source": "vision"})  # NO isbn field anywhere

    recovered = {"status": "ok", "title": "Dune", "authors": ["Frank Herbert"],
                 "isbn": "9780441172719", "publisher": "Chilton",
                 "pubdate": "1965-08-01", "fetched_at": "x"}

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher", return_value="/fake/bin"), \
         patch.object(worker.fetcher_mod, "load_cache", return_value={}), \
         patch.object(worker.fetcher_mod, "get_or_fetch") as mock_isbn, \
         patch.object(worker.fetcher_mod, "get_or_fetch_by_title",
                      return_value=recovered) as mock_title:
        worker.pass_isbn_fetch(sb, fake_library, counters)

    mock_isbn.assert_not_called()          # no ISBN candidates to fetch
    mock_title.assert_called_once()         # title fallback fired
    ev = _evidence(sb, 1)
    assert ev["isbn_fetched"]["isbn"] == "9780441172719"
    assert ev["isbn_fetched"]["source"] == "title_lookup"
    assert counters.processed == 1


def test_isbn_fetch_no_title_recovery_for_low_confidence_ai(fake_library):
    """An uncertain AI title is a bad search key — don't spend a lookup."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          ai={"title": "Maybe Dune", "authors": [], "confidence": 0.4,
              "source": "vision"})

    counters = worker.WorkerCounters(pass_name="isbn_fetch", started_at="now")
    with patch.object(worker.fetcher_mod, "find_fetcher", return_value="/fake/bin"), \
         patch.object(worker.fetcher_mod, "load_cache", return_value={}), \
         patch.object(worker.fetcher_mod, "get_or_fetch_by_title") as mock_title:
        worker.pass_isbn_fetch(sb, fake_library, counters)

    mock_title.assert_not_called()
    assert counters.skipped == 1


def test_isbn_score_scores_title_recovered_isbn(fake_library):
    """An ISBN that lives ONLY in isbn_fetched (recovered via title lookup)
    must still be scored and surfaced — source labeled title_lookup."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          ai={"title": "Dune", "authors": ["Frank Herbert"], "confidence": 0.9,
              "source": "vision"},
          isbn_fetched={"isbn": "9780441172719", "status": "ok",
                        "title": "Dune", "authors": ["Frank Herbert"],
                        "source": "title_lookup"})

    counters = worker.WorkerCounters(pass_name="isbn_score", started_at="now")
    worker.pass_isbn_score(sb, fake_library, counters)

    isbn = _evidence(sb, 1)["isbn"]
    assert isbn["canonical"] == "9780441172719"
    assert isbn["source"] == "title_lookup"
    assert isbn["agrees_with_extracted"] is True


# ----- isbn_score integration with fetched data -----

def test_isbn_score_marks_trusted_when_fetched_title_matches_ai(fake_library):
    """ISBN-fetched title matches AI-extracted title → high confidence,
    suspect=False, agrees_with_extracted=True."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          embedded={"isbn": "9780441172719", "title": "Some Mangled Title"},
          ai={"title": "Dune", "authors": ["Frank Herbert"], "confidence": 0.9,
              "source": "vision"},
          isbn_fetched={"isbn": "9780441172719", "status": "ok",
                        "title": "Dune", "authors": ["Frank Herbert"]})

    counters = worker.WorkerCounters(pass_name="isbn_score", started_at="now")
    worker.pass_isbn_score(sb, fake_library, counters)

    ev = _evidence(sb, 1)
    isbn = ev["isbn"]
    assert isbn["confidence"] >= 0.7
    assert isbn["suspect"] is False
    assert isbn["agrees_with_extracted"] is True


def test_isbn_score_marks_suspect_when_fetched_title_disagrees(fake_library):
    """ISBN points to a DIFFERENT book than what AI extracted → suspect."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          embedded={"isbn": "9780441172719", "title": "Dune"},
          ai={"title": "Dune", "authors": ["Frank Herbert"], "confidence": 0.9,
              "source": "vision"},
          isbn_fetched={"isbn": "9780441172719", "status": "ok",
                        "title": "The Great Gatsby",  # ← different book!
                        "authors": ["F. Scott Fitzgerald"]})

    counters = worker.WorkerCounters(pass_name="isbn_score", started_at="now")
    worker.pass_isbn_score(sb, fake_library, counters)

    ev = _evidence(sb, 1)
    isbn = ev["isbn"]
    assert isbn["agrees_with_extracted"] is False
    assert isbn["suspect"] is True
    assert isbn["fetched_title"] == "The Great Gatsby"  # surface what it points to


def test_isbn_score_includes_fetched_data_in_block(fake_library):
    """The web app needs the fetched title/authors/year directly on the isbn
    block — assert they're embedded."""
    sb = fake_library / "scoreboard.db"
    _seed(sb, 1,
          embedded={"isbn": "9780441172719"},
          ai={"title": "Dune", "authors": ["Frank Herbert"], "confidence": 0.9},
          isbn_fetched={"isbn": "9780441172719", "status": "ok",
                        "title": "Dune", "authors": ["Frank Herbert"],
                        "publisher": "Chilton", "pubdate": "1965-08-01"})

    counters = worker.WorkerCounters(pass_name="isbn_score", started_at="now")
    worker.pass_isbn_score(sb, fake_library, counters)

    isbn = _evidence(sb, 1)["isbn"]
    assert isbn["fetched_title"] == "Dune"
    assert isbn["fetched_authors"] == ["Frank Herbert"]
    assert isbn["fetched_year"] == 1965
    assert isbn["fetched_publisher"] == "Chilton"


# ----- derive_score with fetched data -----

def test_derive_score_strongly_corroborated_by_matching_isbn_fetch():
    """AI title + ISBN-fetched title both saying 'Dune' → score climbs HIGHER
    than the same AI conf alone would produce."""
    with_fetch = {
        "embedded": {"title": "Dune"},
        "ai": {"title": "Dune", "confidence": 0.85, "source": "text"},
        "isbn_fetched": {"status": "ok", "title": "Dune",
                         "authors": ["Frank Herbert"]},
    }
    without_fetch = {
        "embedded": {"title": "Dune"},
        "ai": {"title": "Dune", "confidence": 0.85, "source": "text"},
    }
    assert scoreboard.derive_score(with_fetch) > scoreboard.derive_score(without_fetch)


def test_derive_score_penalized_when_isbn_points_to_different_book():
    """The catastrophic case: ISBN is wrong. Score drops below the
    'AI alone' baseline as a warning."""
    misleading = {
        "embedded": {"title": "Dune"},
        "ai": {"title": "Dune", "confidence": 0.85, "source": "text"},
        "isbn_fetched": {"status": "ok", "title": "The Great Gatsby",
                         "authors": ["F. Scott Fitzgerald"]},
    }
    without_fetch = {
        "embedded": {"title": "Dune"},
        "ai": {"title": "Dune", "confidence": 0.85, "source": "text"},
    }
    assert scoreboard.derive_score(misleading) < scoreboard.derive_score(without_fetch)


def test_derive_score_unchanged_when_isbn_fetch_unavailable():
    """no_results / no isbn → fetched data doesn't perturb the score."""
    no_fetch = {
        "ai": {"title": "Dune", "confidence": 0.85, "source": "text"},
    }
    no_results = {
        "ai": {"title": "Dune", "confidence": 0.85, "source": "text"},
        "isbn_fetched": {"status": "no_results", "title": None},
    }
    assert abs(scoreboard.derive_score(no_fetch) - scoreboard.derive_score(no_results)) < 0.01
