"""Smoke tests for the FastAPI web app.

Catches the 'TemplateResponse signature mismatch' class of regression that
took down every UI route in one go. Each test hits a route with the
minimum library state needed and asserts a 200 + that the template rendered
(not just the framework returning 'Internal Server Error').
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from cleanup.lib import scoreboard  # noqa: E402


# Use the same fake-Calibre schema the worker tests use.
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
def library_and_client(tmp_path):
    """Stand up a minimal library + TestClient that points at it.

    The app reads LIBRARY from a module-global, set at startup from a CLI
    arg or env var. We set the env var BEFORE importing the app so the
    initial value is correct.
    """
    lib = tmp_path / "lib"
    lib.mkdir()
    conn = sqlite3.connect(str(lib / "metadata.db"))
    conn.executescript(CALIBRE_SCHEMA)
    # Seed one minimal book so non-empty paths have data to render.
    conn.execute("INSERT INTO authors (id, name) VALUES (1, 'A. Author')")
    conn.execute(
        "INSERT INTO books (id, title, path, has_cover) VALUES (1, 'Test', 'A. Author/Test (1)', 0)"
    )
    conn.execute("INSERT INTO books_authors_link (book, author) VALUES (1, 1)")
    conn.commit()
    conn.close()
    (lib / "A. Author" / "Test (1)").mkdir(parents=True)

    scoreboard.init_db(lib / "scoreboard.db")
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        scoreboard.merge_book_evidence(
            conn, 1,
            {"embedded": {"title": "Test", "authors": ["A. Author"]},
             "ai": {"title": "Test", "authors": ["A. Author"],
                    "confidence": 0.9, "source": "text", "evidence": "ok"}},
            "2026-05-27T00:00:00Z",
        )

    os.environ["CLEANUP_LIBRARY"] = str(lib)
    # Re-import app so it picks up the new LIBRARY.
    import importlib

    import cleanup.app as app_mod
    importlib.reload(app_mod)
    app_mod.LIBRARY = lib
    app_mod.SB_PATH = lib / "scoreboard.db"

    from fastapi.testclient import TestClient
    with TestClient(app_mod.app) as c:
        yield lib, c


# ----- UI smoke tests -----

def test_root_renders(library_and_client):
    lib, client = library_and_client
    resp = client.get("/")
    assert resp.status_code == 200, resp.text
    assert "Calibre Cleanup" in resp.text or "Inbox" in resp.text


def test_book_detail_renders(library_and_client):
    lib, client = library_and_client
    resp = client.get("/book/1")
    assert resp.status_code == 200, resp.text


def test_book_detail_404_for_missing(library_and_client):
    lib, client = library_and_client
    resp = client.get("/book/9999")
    assert resp.status_code == 404


def test_covers_inbox_renders(library_and_client):
    _, client = library_and_client
    resp = client.get("/covers")
    assert resp.status_code == 200, resp.text


def test_categorize_inbox_renders(library_and_client):
    _, client = library_and_client
    resp = client.get("/categorize")
    assert resp.status_code == 200, resp.text


def test_trash_inbox_renders(library_and_client):
    _, client = library_and_client
    resp = client.get("/trash")
    assert resp.status_code == 200, resp.text


def test_worker_status_api(library_and_client):
    _, client = library_and_client
    resp = client.get("/api/worker/status")
    assert resp.status_code == 200
    assert isinstance(resp.json(), dict)


def test_cover_image_falls_back_to_placeholder(library_and_client):
    """Book with no cover file returns the placeholder SVG, not a 404."""
    _, client = library_and_client
    resp = client.get("/covers/1.jpg")
    assert resp.status_code == 200
    assert "image/" in resp.headers["content-type"]


# ----- /titles task page -----

def test_titles_page_renders_empty(library_and_client):
    """When AI title matches Calibre title, no task — page renders empty."""
    _, client = library_and_client
    resp = client.get("/titles")
    assert resp.status_code == 200
    assert "Nothing to review" in resp.text


def test_titles_page_shows_book_when_proposal_differs(library_and_client):
    """Seed a book whose AI proposes a different title; it should show on /titles
    with current and proposed values both visible."""
    lib, client = library_and_client
    sb = lib / "scoreboard.db"
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(sb) as conn:
        scoreboard.merge_book_evidence(
            conn, 1,
            {"ai": {
                "title": "The Real Title",
                "authors": ["Real Author"],
                "confidence": 0.92,
                "source": "vision",
                "evidence": "read title from cover",
            }},
            now,
        )

    resp = client.get("/titles")
    assert resp.status_code == 200
    assert "The Real Title" in resp.text
    assert "Test" in resp.text  # the current title
    assert "vision" in resp.text
    assert "read title from cover" in resp.text


def test_titles_page_excludes_already_matching(library_and_client):
    """AI agrees with Calibre → don't show on /titles."""
    lib, client = library_and_client
    sb = lib / "scoreboard.db"
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(sb) as conn:
        scoreboard.merge_book_evidence(
            conn, 1,
            {"ai": {
                "title": "Test",
                "authors": ["A. Author"],
                "confidence": 0.95,
                "source": "text",
                "evidence": "matches embedded",
            }},
            now,
        )
    resp = client.get("/titles")
    assert resp.status_code == 200
    assert "Nothing to review" in resp.text


def test_titles_page_excludes_low_confidence_proposals(library_and_client):
    """Below-threshold AI proposals shouldn't clutter the queue."""
    lib, client = library_and_client
    sb = lib / "scoreboard.db"
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(sb) as conn:
        scoreboard.merge_book_evidence(
            conn, 1,
            {"ai": {
                "title": "Maybe Different",
                "authors": [],
                "confidence": 0.30,
                "source": "vision",
                "evidence": "low signal",
            }},
            now,
        )
    resp = client.get("/titles")
    assert resp.status_code == 200
    # 0.30 confidence ought not surface as a task.
    assert "Maybe Different" not in resp.text


def test_titles_page_orders_by_confidence_desc(library_and_client):
    """Highest-confidence proposals appear first (easy wins on top)."""
    lib, client = library_and_client
    sb = lib / "scoreboard.db"
    # Add a second book to the metadata.db.
    import sqlite3
    conn_c = sqlite3.connect(str(lib / "metadata.db"))
    conn_c.execute(
        "INSERT INTO books (id, title, path, has_cover) VALUES (2, 'Book Two', 'A. Author/Book Two (2)', 0)"
    )
    conn_c.execute("INSERT INTO books_authors_link (book, author) VALUES (2, 1)")
    conn_c.commit()
    conn_c.close()
    (lib / "A. Author" / "Book Two (2)").mkdir(parents=True)

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(sb) as conn:
        # Book 1 — lower confidence proposal
        scoreboard.merge_book_evidence(
            conn, 1,
            {"ai": {"title": "Lower Conf", "authors": [],
                    "confidence": 0.65, "source": "vision", "evidence": "ok"}},
            now,
        )
        # Book 2 — higher confidence proposal
        scoreboard.merge_book_evidence(
            conn, 2,
            {"embedded": {"title": "Book Two", "authors": ["A. Author"]},
             "ai": {"title": "Higher Conf", "authors": [],
                    "confidence": 0.95, "source": "vision", "evidence": "ok"}},
            now,
        )
    resp = client.get("/titles")
    body = resp.text
    assert resp.status_code == 200
    assert body.index("Higher Conf") < body.index("Lower Conf")


# ----- /clusters index -----

def test_clusters_index_empty(library_and_client):
    _, client = library_and_client
    resp = client.get("/clusters")
    assert resp.status_code == 200
    assert "No pending clusters" in resp.text


# ----- ISBN trust badge rendering on /titles -----

def _seed_book_with_ai_proposal(sb, **isbn_fields):
    """Seed book 1 with a fresh AI proposal so it shows on /titles, plus an
    optional ISBN block (varies the trust signal we want to test)."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(sb) as conn:
        blocks = {
            "ai": {"title": "The Real Title", "authors": ["Real Author"],
                   "confidence": 0.9, "source": "vision",
                   "evidence": "from cover"},
        }
        if isbn_fields:
            blocks["isbn"] = isbn_fields
        scoreboard.merge_book_evidence(conn, 1, blocks, now)


def test_titles_shows_green_isbn_when_fetched_data_matches(library_and_client):
    lib, client = library_and_client
    _seed_book_with_ai_proposal(
        lib / "scoreboard.db",
        canonical="9780441172719", source="copyright_label",
        confidence=0.85, suspect=False,
        agrees_with_extracted=True,
        fetched_status="ok",
        fetched_title="The Real Title",
        fetched_authors=["Real Author"],
        fetched_year=1965,
        fetched_publisher="Chilton",
    )
    resp = client.get("/titles")
    assert resp.status_code == 200
    assert "trust-green" in resp.text
    assert "confirmed by external lookup" in resp.text
    # Fetched-data panel must surface the canonical title.
    assert "External says this ISBN is" in resp.text
    assert "Chilton" in resp.text


def test_titles_shows_red_isbn_when_fetched_data_mismatches(library_and_client):
    lib, client = library_and_client
    _seed_book_with_ai_proposal(
        lib / "scoreboard.db",
        canonical="9780441172719", source="first_pages_bare",
        confidence=0.30, suspect=True,
        agrees_with_extracted=False,
        fetched_status="ok",
        fetched_title="The Great Gatsby",   # ← different book
        fetched_authors=["F. Scott Fitzgerald"],
    )
    resp = client.get("/titles")
    assert resp.status_code == 200
    assert "trust-red" in resp.text
    assert "mismatches external lookup" in resp.text
    # The user MUST see what the ISBN actually points to, for context.
    assert "The Great Gatsby" in resp.text


def test_titles_shows_yellow_isbn_when_no_fetch_data(library_and_client):
    lib, client = library_and_client
    _seed_book_with_ai_proposal(
        lib / "scoreboard.db",
        canonical="9780441172719", source="embedded_metadata",
        confidence=0.55, suspect=False,
        # No agrees_with_extracted, no fetched_status → unverified.
    )
    resp = client.get("/titles")
    assert resp.status_code == 200
    assert "trust-yellow" in resp.text
    assert "unverified" in resp.text


def test_titles_shows_no_isbn_state(library_and_client):
    """Books with no ISBN at all render the 'No ISBN available' banner."""
    lib, client = library_and_client
    _seed_book_with_ai_proposal(lib / "scoreboard.db")  # no isbn block
    resp = client.get("/titles")
    assert resp.status_code == 200
    assert "No ISBN available" in resp.text


def test_titles_use_isbn_data_button_shown_for_green(library_and_client):
    """When the ISBN is green and there's fetched data, offer a 'use ISBN data'
    button so the user can replace AI proposal with the canonical lookup."""
    lib, client = library_and_client
    _seed_book_with_ai_proposal(
        lib / "scoreboard.db",
        canonical="9780441172719", source="copyright_label",
        confidence=0.85, suspect=False,
        agrees_with_extracted=True,
        fetched_status="ok",
        fetched_title="Canonical Title",
        fetched_authors=["Canonical Author"],
    )
    resp = client.get("/titles")
    assert resp.status_code == 200
    # Apply-isbn button now lives inline with the fetched-data pane and is
    # styled per-trust. The action handle stays use-isbn-data.
    assert 'data-action="use-isbn-data"' in resp.text
    assert 'data-fetched-title="Canonical Title"' in resp.text


def test_titles_use_isbn_data_button_shown_with_warning_when_red(library_and_client):
    """Red-trust ISBN: button is shown but styled as a warning so the user
    can still apply if they've eyeballed the data. The heuristic compares
    fetched-title to AI/embedded title — a wrong AI extraction can flag a
    correct ISBN as red, so the button has to remain reachable."""
    lib, client = library_and_client
    _seed_book_with_ai_proposal(
        lib / "scoreboard.db",
        canonical="9780441172719", source="first_pages_bare",
        confidence=0.30, suspect=True,
        agrees_with_extracted=False,
        fetched_status="ok",
        fetched_title="Wrong Book",
    )
    resp = client.get("/titles")
    assert resp.status_code == 200
    assert 'data-action="use-isbn-data"' in resp.text
    assert 'apply-isbn-btn trust-red' in resp.text
    # Warning-style copy makes the override nature obvious.
    assert "Apply anyway" in resp.text


def test_titles_green_isbn_renders_primary_apply_button(library_and_client):
    """Green-trust ISBN: the apply-isbn button is the primary (green-styled)
    action sitting right below the fetched-metadata pane. The AI accept
    button is demoted to secondary."""
    lib, client = library_and_client
    _seed_book_with_ai_proposal(
        lib / "scoreboard.db",
        canonical="9780441172719", source="copyright_label",
        confidence=0.85, suspect=False,
        agrees_with_extracted=True,
        fetched_status="ok",
        fetched_title="Canonical Title",
        fetched_authors=["Canonical Author"],
        fetched_publisher="Canonical Press",
        fetched_year=2010,
    )
    resp = client.get("/titles")
    assert resp.status_code == 200
    assert 'apply-isbn-btn trust-green' in resp.text
    assert 'data-action="use-isbn-data"' in resp.text
    # AI accept-both is demoted to secondary when ISBN is green.
    import re
    m = re.search(r'class="btn-secondary"\s+data-action="accept-both"', resp.text)
    assert m, "expected accept-both to be secondary when ISBN trust is green"
    # Publisher + year should be encoded for the JS to send through.
    assert 'data-fetched-publisher="Canonical Press"' in resp.text
    assert 'data-fetched-year="2010"' in resp.text


def test_titles_yellow_isbn_offers_apply_alongside_ai(library_and_client):
    """Yellow ISBN: apply button is present (so the user can apply if they
    judge the fetched data correct) but the AI accept-both stays primary
    since we don't have a confident match."""
    lib, client = library_and_client
    _seed_book_with_ai_proposal(
        lib / "scoreboard.db",
        canonical="9780441172719", source="embedded_metadata",
        confidence=0.55, suspect=False,
        # agrees_with_extracted is None (unverified) → yellow trust
        fetched_status="ok",
        fetched_title="Maybe Right Book",
    )
    resp = client.get("/titles")
    assert resp.status_code == 200
    assert 'apply-isbn-btn trust-yellow' in resp.text
    # AI accept-both stays primary for yellow.
    import re
    m = re.search(r'class="btn-primary lg"\s+data-action="accept-both"', resp.text)
    assert m, "expected accept-both to remain primary for yellow ISBN"


def test_accept_proposal_writes_publisher_and_year_when_overrides_passed(
    library_and_client, monkeypatch,
):
    """The use-isbn-data flow sends publisher/year overrides — they must
    reach calibredb's set_metadata as `publisher` and `pubdate` fields."""
    lib, client = library_and_client
    # Set up an AI proposal so accept-proposal has something to merge with.
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        scoreboard.merge_book_evidence(
            conn, 1,
            {"ai": {"title": "AI Title", "authors": ["AI Author"],
                    "confidence": 0.9, "source": "vision"}},
            now,
        )

    # Mock CalibreDB so we capture exactly what gets written.
    written = {}
    class FakeDB:
        def __init__(self, *a, **kw): pass
        def set_metadata(self, bid, fields):
            written["bid"] = bid
            written["fields"] = fields

    # Patch the import inside cleanup.app.
    import cleanup.app as app_mod
    monkeypatch.setattr(app_mod, "CalibreDB", FakeDB)
    # Defuse the safety preflight so the test doesn't depend on Calibre.app
    # detection (we're using a fake library and a fake DB).
    from cleanup.lib import safety
    monkeypatch.setattr(safety, "is_calibre_desktop_running", lambda: False)
    monkeypatch.setattr(safety, "is_calibre_web_running", lambda url=None, timeout=None: False)
    # Bypass `safe_write_context`'s snapshot — there's no real metadata.db here.
    from contextlib import contextmanager
    @contextmanager
    def fake_safe(*a, **kw):
        yield None
    monkeypatch.setattr(app_mod, "safe_write_context", fake_safe)

    resp = client.post(
        "/api/book/1/accept-proposal",
        json={
            "accept_title": True,
            "accept_authors": True,
            "accept_isbn": True,
            "title_override": "Canonical Title",
            "authors_override": ["Canonical Author"],
            "isbn_override": "9780441172719",
            "publisher_override": "Canonical Press",
            "year_override": 2010,
        },
    )
    assert resp.status_code == 200, resp.text
    assert written["fields"]["title"] == "Canonical Title"
    assert written["fields"]["authors"] == "Canonical Author"
    assert written["fields"]["publisher"] == "Canonical Press"
    assert written["fields"]["pubdate"].startswith("2010")
    assert "isbn:9780441172719" in written["fields"]["identifiers"]


def test_accept_proposal_writes_series_tags_language_description(
    library_and_client, monkeypatch,
):
    """The richer OPF fields (series/series_index/language/tags/description)
    reach calibredb as series/series_index/languages/tags/comments. Tags are
    merged with the book's existing Calibre tags rather than replacing them."""
    lib, client = library_and_client
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        scoreboard.merge_book_evidence(
            conn, 1,
            {"ai": {"title": "AI Title", "authors": ["AI Author"],
                    "confidence": 0.9, "source": "vision"}},
            now,
        )

    written = {}
    class FakeDB:
        def __init__(self, *a, **kw): pass
        def set_metadata(self, bid, fields):
            written["fields"] = fields

    import cleanup.app as app_mod
    monkeypatch.setattr(app_mod, "CalibreDB", FakeDB)
    from cleanup.lib import safety
    monkeypatch.setattr(safety, "is_calibre_desktop_running", lambda: False)
    monkeypatch.setattr(safety, "is_calibre_web_running", lambda url=None, timeout=None: False)
    from contextlib import contextmanager
    @contextmanager
    def fake_safe(*a, **kw):
        yield None
    monkeypatch.setattr(app_mod, "safe_write_context", fake_safe)

    resp = client.post(
        "/api/book/1/accept-proposal",
        json={
            "accept_title": True, "accept_authors": True, "accept_isbn": False,
            "title_override": "Foundation and Empire",
            "authors_override": ["Isaac Asimov"],
            "series_override": "Foundation",
            "series_index_override": 2.0,
            "language_override": "eng",
            "tags_override": ["Science Fiction", "Space Opera"],
            "description_override": "Book two of the trilogy.",
        },
    )
    assert resp.status_code == 200, resp.text
    f = written["fields"]
    assert f["series"] == "Foundation"
    assert f["series_index"] == "2"
    assert f["languages"] == "eng"
    assert f["comments"] == "Book two of the trilogy."
    # Book 1 has no existing tags in the fixture, so the merge is just the
    # fetched tags (sorted).
    assert f["tags"] == "Science Fiction,Space Opera"


def test_accept_proposal_ignores_rich_fields_when_not_sent(
    library_and_client, monkeypatch,
):
    """A plain AI title-accept (no series/tags overrides) must NOT touch
    series/tags/comments — so manual title fixes never wipe existing data."""
    lib, client = library_and_client
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        scoreboard.merge_book_evidence(
            conn, 1,
            {"ai": {"title": "AI Title", "authors": ["AI Author"],
                    "confidence": 0.9, "source": "vision"}},
            now,
        )

    written = {}
    class FakeDB:
        def __init__(self, *a, **kw): pass
        def set_metadata(self, bid, fields):
            written["fields"] = fields

    import cleanup.app as app_mod
    monkeypatch.setattr(app_mod, "CalibreDB", FakeDB)
    from cleanup.lib import safety
    monkeypatch.setattr(safety, "is_calibre_desktop_running", lambda: False)
    monkeypatch.setattr(safety, "is_calibre_web_running", lambda url=None, timeout=None: False)
    from contextlib import contextmanager
    @contextmanager
    def fake_safe(*a, **kw):
        yield None
    monkeypatch.setattr(app_mod, "safe_write_context", fake_safe)

    resp = client.post(
        "/api/book/1/accept-proposal",
        json={"accept_title": True, "accept_authors": True},
    )
    assert resp.status_code == 200, resp.text
    f = written["fields"]
    assert "series" not in f
    assert "tags" not in f
    assert "comments" not in f
    assert "languages" not in f


def test_titles_renders_fetched_cover_and_rich_chips(library_and_client):
    """The apply card shows the fetched-cover image plus series/language/tag
    chips when the ISBN lookup returned them."""
    lib, client = library_and_client
    _seed_book_with_ai_proposal(
        lib / "scoreboard.db",
        canonical="9780441172719", source="copyright_label",
        confidence=0.85, suspect=False,
        agrees_with_extracted=True,
        fetched_status="ok",
        fetched_title="Foundation and Empire",
        fetched_authors=["Isaac Asimov"],
        fetched_series="Foundation",
        fetched_series_index=2.0,
        fetched_language="eng",
        fetched_tags=["Science Fiction", "Space Opera"],
        fetched_description="Book two of the trilogy.",
    )
    resp = client.get("/titles")
    assert resp.status_code == 200
    body = resp.text
    # Publisher-cover image for visual confirmation.
    assert '/fetched-cover/1.jpg' in body
    # Rich chips + blurb.
    assert "series: Foundation" in body
    assert "Science Fiction" in body
    assert "Book two of the trilogy." in body
    # The apply button carries the rich data for one-click write-through.
    assert 'data-fetched-series="Foundation"' in body
    assert 'data-fetched-tags="Science Fiction|Space Opera"' in body


# ----- fetched cover endpoint -----

def _seed_isbn_block(sb, canonical="9780441172719"):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(sb) as conn:
        scoreboard.merge_book_evidence(
            conn, 1,
            {"isbn": {"canonical": canonical, "source": "copyright_label",
                      "confidence": 0.85, "suspect": False}},
            now,
        )


def test_fetched_cover_serves_cached_file(library_and_client, tmp_path, monkeypatch):
    lib, client = library_and_client
    _seed_isbn_block(lib / "scoreboard.db")
    cover = tmp_path / "9780441172719.jpg"
    cover.write_bytes(b"\xff\xd8\xff\xe0JFIFcoverbytes")  # JPEG-ish

    import cleanup.app as app_mod
    monkeypatch.setattr(app_mod, "_fetched_cover_dest", lambda isbn: cover)

    resp = client.get("/fetched-cover/1.jpg")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("image/jpeg")
    assert resp.content == cover.read_bytes()


def test_fetched_cover_downloads_then_serves(library_and_client, tmp_path, monkeypatch):
    lib, client = library_and_client
    _seed_isbn_block(lib / "scoreboard.db")
    dest = tmp_path / "9780441172719.jpg"

    import cleanup.app as app_mod
    monkeypatch.setattr(app_mod, "_fetched_cover_dest", lambda isbn: dest)
    monkeypatch.setattr(app_mod.fetcher_mod, "find_fetcher", lambda: "/fake/bin")

    def fake_fetch_cover(isbn, fbin, dest_path, **kw):
        Path(dest_path).write_bytes(b"\xff\xd8\xffdownloaded")
        return Path(dest_path)
    monkeypatch.setattr(app_mod.fetcher_mod, "fetch_cover", fake_fetch_cover)

    resp = client.get("/fetched-cover/1.jpg")
    assert resp.status_code == 200
    assert resp.content == b"\xff\xd8\xffdownloaded"


def test_fetched_cover_negative_caches_miss(library_and_client, tmp_path, monkeypatch):
    """No cover found → placeholder + a .miss marker so a re-request doesn't
    shell out again."""
    lib, client = library_and_client
    _seed_isbn_block(lib / "scoreboard.db")
    dest = tmp_path / "9780441172719.jpg"

    import cleanup.app as app_mod
    monkeypatch.setattr(app_mod, "_fetched_cover_dest", lambda isbn: dest)
    monkeypatch.setattr(app_mod.fetcher_mod, "find_fetcher", lambda: "/fake/bin")

    calls = {"n": 0}
    def fake_fetch_cover(isbn, fbin, dest_path, **kw):
        calls["n"] += 1
        return None  # no cover available
    monkeypatch.setattr(app_mod.fetcher_mod, "fetch_cover", fake_fetch_cover)

    r1 = client.get("/fetched-cover/1.jpg")
    assert r1.status_code == 200
    assert "svg" in r1.headers["content-type"]  # placeholder
    assert dest.with_suffix(".miss").exists()

    r2 = client.get("/fetched-cover/1.jpg")  # should NOT re-download
    assert r2.status_code == 200
    assert calls["n"] == 1


def test_fetched_cover_placeholder_when_no_isbn(library_and_client):
    """Book with no canonical ISBN → placeholder, no crash."""
    _, client = library_and_client
    resp = client.get("/fetched-cover/1.jpg")
    assert resp.status_code == 200
    assert "svg" in resp.headers["content-type"]


def test_accept_proposal_applies_cover_when_flag_and_file_present(
    library_and_client, tmp_path, monkeypatch,
):
    """accept_cover=true writes the cached cover path as the `cover` field."""
    lib, client = library_and_client
    _seed_isbn_block(lib / "scoreboard.db")
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        scoreboard.merge_book_evidence(
            conn, 1,
            {"ai": {"title": "AI Title", "authors": ["AI Author"],
                    "confidence": 0.9, "source": "vision"}},
            now,
        )
    cover = tmp_path / "9780441172719.jpg"
    cover.write_bytes(b"\xff\xd8\xffcover")

    written = {}
    class FakeDB:
        def __init__(self, *a, **kw): pass
        def set_metadata(self, bid, fields):
            written["fields"] = fields

    import cleanup.app as app_mod
    monkeypatch.setattr(app_mod, "CalibreDB", FakeDB)
    monkeypatch.setattr(app_mod, "_fetched_cover_dest", lambda isbn: cover)
    from cleanup.lib import safety
    monkeypatch.setattr(safety, "is_calibre_desktop_running", lambda: False)
    monkeypatch.setattr(safety, "is_calibre_web_running", lambda url=None, timeout=None: False)
    from contextlib import contextmanager
    @contextmanager
    def fake_safe(*a, **kw):
        yield None
    monkeypatch.setattr(app_mod, "safe_write_context", fake_safe)

    resp = client.post(
        "/api/book/1/accept-proposal",
        json={"accept_title": True, "accept_cover": True,
              "title_override": "Canonical"},
    )
    assert resp.status_code == 200, resp.text
    assert written["fields"]["cover"] == str(cover)


# ----- inbox classifier: bucket routing -----

def _seed_book_with_fetched_isbn(sb, **isbn_fields):
    """Seed book 1 to look like a full real-pipeline run finished:

    - `isbn` block carries the canonical ISBN, the confidence score, AND
      the `fetched_*` mirror fields (that's where `_title_task_view`
      reads them).
    - `isbn_fetched` block carries the raw fetch result (that's where
      `_classify_tasks` reads `status` and `title`).
    - `ai` carries an extraction so the AI compare-row has something to show.

    Defaults shape a 'green-trust ISBN' with fetched title that differs
    from Calibre's 'Test'."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(sb) as conn:
        scoreboard.merge_book_evidence(
            conn, 1,
            {
                "isbn": isbn_fields.get("isbn_block") or {
                    "canonical": "9780441172719", "source": "copyright_label",
                    "confidence": 0.85, "suspect": False,
                    "agrees_with_extracted": True,
                    "fetched_status": "ok",
                    "fetched_title": "Authoritative Title",
                    "fetched_authors": ["Authoritative Author"],
                    "fetched_publisher": "Chilton",
                    "fetched_year": 1965,
                },
                "isbn_fetched": isbn_fields.get("fetched_block") or {
                    "status": "ok",
                    "title": "Authoritative Title",
                    "authors": ["Authoritative Author"],
                    "publisher": "Chilton",
                    "pubdate": "1965-08-01",
                    "isbn": "9780441172719",
                },
                "ai": {"title": "AI guess", "authors": ["AI A."],
                       "confidence": 0.7, "source": "text", "evidence": "ok"},
            },
            now,
        )


def test_inbox_routes_fetched_isbn_with_different_title_to_isbn_bucket(library_and_client):
    """Fetched ISBN metadata that disagrees with Calibre's stored title
    must land in the priority-0 `isbn` bucket — that's the user's
    one-click-apply queue."""
    lib, client = library_and_client
    _seed_book_with_fetched_isbn(lib / "scoreboard.db")
    # Calibre's title is 'Test' (set by the fixture). Fetched is
    # 'Authoritative Title'. They differ → isbn bucket.
    resp = client.get("/")
    assert resp.status_code == 200
    # The new priority-0 card surfaces the count.
    assert "books ready to apply from ISBN" in resp.text
    # And the count is at least 1 (the book we seeded).
    import re
    m = re.search(r'<h2>📚 (\d+) books ready', resp.text)
    assert m and int(m.group(1)) >= 1


def test_inbox_skips_accepted_books_from_active_buckets(library_and_client):
    """After Apply, decision=accepted lands in `confirmed` and stays out of
    `isbn` / `titles` — even if the (now stale) AI extraction looks
    different from the new Calibre title."""
    lib, client = library_and_client
    _seed_book_with_fetched_isbn(lib / "scoreboard.db")
    # Pre-set the decision as if the user already clicked Apply.
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        scoreboard.set_decision(conn, 1, "accepted", now)

    resp = client.get("/")
    import re
    m = re.search(r'<h2>📚 (\d+) books ready', resp.text)
    assert m and int(m.group(1)) == 0, "accepted book leaked into isbn bucket"
    m_titles = re.search(r'<h2>(\d+) title / author updates', resp.text)
    assert m_titles and int(m_titles.group(1)) == 0


def test_inbox_skips_rejected_books_from_active_buckets(library_and_client):
    """decision=rejected drops the book out of every active bucket."""
    lib, client = library_and_client
    _seed_book_with_fetched_isbn(lib / "scoreboard.db")
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        scoreboard.set_decision(conn, 1, "rejected", now)

    resp = client.get("/")
    import re
    m = re.search(r'<h2>📚 (\d+) books ready', resp.text)
    assert m and int(m.group(1)) == 0


# ----- /api/book/{id}/decision endpoint -----

def test_set_decision_writes_to_scoreboard(library_and_client):
    lib, client = library_and_client
    resp = client.post("/api/book/1/decision", json={"decision": "rejected"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "decision": "rejected"}

    with scoreboard.connect(lib / "scoreboard.db") as conn:
        row = scoreboard.get_book(conn, 1)
    assert row["decision"] == "rejected"


def test_set_decision_round_trip_accepted_then_pending(library_and_client):
    """Re-open path: accept → confirm written → flip to pending → confirm
    written. Drives the /decisions Re-open button."""
    lib, client = library_and_client
    for d in ("accepted", "pending"):
        r = client.post("/api/book/1/decision", json={"decision": d})
        assert r.status_code == 200
        with scoreboard.connect(lib / "scoreboard.db") as conn:
            row = scoreboard.get_book(conn, 1)
        assert row["decision"] == d


def test_set_decision_rejects_unknown_value(library_and_client):
    _, client = library_and_client
    resp = client.post("/api/book/1/decision", json={"decision": "maybe"})
    assert resp.status_code == 400


# ----- new routes: /decisions + /isbn -----

def test_decisions_page_renders_and_shows_only_non_pending(library_and_client):
    lib, client = library_and_client
    # Pending book — should NOT show up.
    # Add a second book with decision=rejected so we have something to render.
    import sqlite3
    cal = sqlite3.connect(str(lib / "metadata.db"))
    cal.execute(
        "INSERT INTO books (id, title, path, has_cover) "
        "VALUES (2, 'Skipped Book', 'A. Author/Skipped (2)', 0)"
    )
    cal.execute("INSERT INTO books_authors_link (book, author) VALUES (2, 1)")
    cal.commit()
    cal.close()

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        scoreboard.merge_book_evidence(conn, 2, {"embedded": {"title": "Skipped Book"}}, now)
        scoreboard.set_decision(conn, 2, "rejected", now)

    resp = client.get("/decisions")
    assert resp.status_code == 200
    assert "Skipped Book" in resp.text       # rejected → on page
    assert "Re-open" in resp.text             # the flipper button
    # Book 1 has the default pending decision (no set_decision call) → must NOT appear.
    # Its title 'Test' could collide so we check by absence of the data-book-id="1" row.
    assert 'data-book-id="1"' not in resp.text


def test_isbn_route_renders_with_isbn_bucket_only(library_and_client):
    lib, client = library_and_client
    _seed_book_with_fetched_isbn(lib / "scoreboard.db")
    resp = client.get("/isbn")
    assert resp.status_code == 200
    # Page heading reflects the parameterized title.
    assert "ISBN-verified updates" in resp.text
    # The ISBN apply button should be rendered for the seeded book.
    assert 'data-action="use-isbn-data"' in resp.text


# ----- bulk: POST /api/isbn/apply-all -----

def _add_calibre_book(lib, book_id, title):
    """Insert a second+ book row (and author link + on-disk dir) into the
    fake Calibre metadata.db, mirroring the fixture's single seeded book."""
    import sqlite3
    cal = sqlite3.connect(str(lib / "metadata.db"))
    path = f"A. Author/{title} ({book_id})"
    cal.execute(
        "INSERT INTO books (id, title, path, has_cover) VALUES (?, ?, ?, 0)",
        (book_id, title, path),
    )
    cal.execute("INSERT INTO books_authors_link (book, author) VALUES (?, 1)", (book_id,))
    cal.commit()
    cal.close()
    (lib / path).mkdir(parents=True, exist_ok=True)


def _seed_green_isbn(sb, book_id, canonical, fetched_title):
    """Seed a green-trust, in-the-isbn-bucket book: fetched data agrees with
    the extraction and the canonical title differs from Calibre's stored one."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(sb) as conn:
        scoreboard.merge_book_evidence(
            conn, book_id,
            {
                "isbn": {
                    "canonical": canonical, "source": "copyright_label",
                    "confidence": 0.85, "suspect": False,
                    "agrees_with_extracted": True, "fetched_status": "ok",
                    "fetched_title": fetched_title,
                    "fetched_authors": ["Authoritative Author"],
                },
                "isbn_fetched": {
                    "status": "ok", "title": fetched_title,
                    "authors": ["Authoritative Author"], "isbn": canonical,
                },
                "ai": {"title": "AI guess", "authors": ["AI A."],
                       "confidence": 0.7, "source": "text", "evidence": "ok"},
            },
            now,
        )


def _defuse_safety(monkeypatch, app_mod):
    """Patch out the real safety preflight + snapshot so write-path tests
    don't depend on a real metadata.db or a Calibre-process scan."""
    from cleanup.lib import safety
    monkeypatch.setattr(safety, "is_calibre_desktop_running", lambda: False)
    monkeypatch.setattr(safety, "is_calibre_web_running", lambda url=None, timeout=None: False)
    from contextlib import contextmanager
    @contextmanager
    def fake_safe(*a, **kw):
        yield None
    monkeypatch.setattr(app_mod, "safe_write_context", fake_safe)


def test_apply_all_isbn_applies_green_book(library_and_client, monkeypatch):
    """A green ISBN card is written with the same fields the per-card green
    button sends, and the book is marked accepted on the scoreboard."""
    lib, client = library_and_client
    _seed_book_with_fetched_isbn(lib / "scoreboard.db")  # book 1 = green

    written = []
    class FakeDB:
        def __init__(self, *a, **kw): pass
        def set_metadata(self, bid, fields):
            written.append((bid, fields))

    import cleanup.app as app_mod
    monkeypatch.setattr(app_mod, "CalibreDB", FakeDB)
    _defuse_safety(monkeypatch, app_mod)

    resp = client.post("/api/isbn/apply-all")
    assert resp.status_code == 200, resp.text
    summary = resp.json()
    assert summary == {"applied": 1, "failed": 0, "errors": []}

    assert len(written) == 1
    bid, fields = written[0]
    assert bid == 1
    # Same write the per-card green "Apply this ISBN's metadata" button makes.
    assert fields["title"] == "Authoritative Title"
    assert fields["authors"] == "Authoritative Author"
    assert fields["publisher"] == "Chilton"
    assert fields["pubdate"].startswith("1965")
    assert fields["identifiers"] == "isbn:9780441172719"

    with scoreboard.connect(lib / "scoreboard.db") as conn:
        assert scoreboard.get_book(conn, 1)["decision"] == "accepted"


def test_apply_all_isbn_skips_red_and_yellow(library_and_client, monkeypatch):
    """Only green cards are applied; red (fetched data disagrees) and yellow
    (unverified) stay untouched — they still need a human to eyeball them."""
    lib, client = library_and_client
    _seed_book_with_fetched_isbn(lib / "scoreboard.db")  # book 1 = green

    # Book 2 = red: fetched data points to a different book.
    _add_calibre_book(lib, 2, "Red")
    # Book 3 = yellow: ISBN present but unverified (no agrees_with_extracted).
    _add_calibre_book(lib, 3, "Yellow")
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        scoreboard.merge_book_evidence(conn, 2, {
            "isbn": {"canonical": "9780000000002", "source": "first_pages_bare",
                     "confidence": 0.3, "suspect": True,
                     "agrees_with_extracted": False, "fetched_status": "ok",
                     "fetched_title": "Wrong Book", "fetched_authors": ["X."]},
            "isbn_fetched": {"status": "ok", "title": "Wrong Book",
                             "authors": ["X."], "isbn": "9780000000002"},
            "ai": {"title": "ai", "authors": [], "confidence": 0.7, "source": "text"},
        }, now)
        scoreboard.merge_book_evidence(conn, 3, {
            "isbn": {"canonical": "9780000000003", "source": "embedded_metadata",
                     "confidence": 0.55, "suspect": False, "fetched_status": "ok",
                     "fetched_title": "Maybe Book", "fetched_authors": ["Y."]},
            "isbn_fetched": {"status": "ok", "title": "Maybe Book",
                             "authors": ["Y."], "isbn": "9780000000003"},
            "ai": {"title": "ai", "authors": [], "confidence": 0.7, "source": "text"},
        }, now)

    written = []
    class FakeDB:
        def __init__(self, *a, **kw): pass
        def set_metadata(self, bid, fields):
            written.append(bid)

    import cleanup.app as app_mod
    monkeypatch.setattr(app_mod, "CalibreDB", FakeDB)
    _defuse_safety(monkeypatch, app_mod)

    resp = client.post("/api/isbn/apply-all")
    assert resp.status_code == 200, resp.text
    summary = resp.json()
    assert summary["applied"] == 1
    assert summary["failed"] == 0
    # Only the green book was written; red + yellow were skipped entirely.
    assert written == [1]
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        assert scoreboard.get_book(conn, 2)["decision"] != "accepted"
        assert scoreboard.get_book(conn, 3)["decision"] != "accepted"


def test_apply_all_isbn_continues_past_per_book_failure(library_and_client, monkeypatch):
    """One book whose write blows up is collected into `errors` and the batch
    keeps going — the rest of the green pile still gets applied."""
    lib, client = library_and_client
    _seed_book_with_fetched_isbn(lib / "scoreboard.db")  # book 1 = green
    _add_calibre_book(lib, 2, "Second")
    _seed_green_isbn(lib / "scoreboard.db", 2, "9780000000002", "Second Authoritative")

    written = []
    class FakeDB:
        def __init__(self, *a, **kw): pass
        def set_metadata(self, bid, fields):
            if bid == 1:
                raise RuntimeError("calibredb boom")
            written.append(bid)

    import cleanup.app as app_mod
    monkeypatch.setattr(app_mod, "CalibreDB", FakeDB)
    _defuse_safety(monkeypatch, app_mod)

    resp = client.post("/api/isbn/apply-all")
    assert resp.status_code == 200, resp.text
    summary = resp.json()
    assert summary["applied"] == 1
    assert summary["failed"] == 1
    assert any(e["book_id"] == 1 and "boom" in e["error"] for e in summary["errors"])
    # Book 2 still written despite book 1 failing first.
    assert written == [2]
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        # Failed book is NOT marked accepted; the surviving one is.
        assert scoreboard.get_book(conn, 1)["decision"] != "accepted"
        assert scoreboard.get_book(conn, 2)["decision"] == "accepted"


def test_apply_all_isbn_blocked_by_safety_preflight(library_and_client, monkeypatch):
    """If Calibre.app is running, the whole batch refuses up front with one
    clear error (409) and writes nothing — not a per-book failure."""
    lib, client = library_and_client
    _seed_book_with_fetched_isbn(lib / "scoreboard.db")  # book 1 = green

    written = []
    class FakeDB:
        def __init__(self, *a, **kw): pass
        def set_metadata(self, bid, fields):
            written.append(bid)

    import cleanup.app as app_mod
    monkeypatch.setattr(app_mod, "CalibreDB", FakeDB)
    # Do NOT defuse safe_write_context — the real preflight must fire. Calibre
    # desktop "running" makes it refuse before any snapshot or write.
    from cleanup.lib import safety
    monkeypatch.setattr(safety, "is_calibre_web_running", lambda url=None, timeout=None: False)
    monkeypatch.setattr(safety, "is_calibre_desktop_running", lambda: True)

    resp = client.post("/api/isbn/apply-all")
    assert resp.status_code == 409, resp.text
    # Nothing written, nothing marked accepted.
    assert written == []
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        assert scoreboard.get_book(conn, 1)["decision"] != "accepted"


def test_apply_all_isbn_empty_when_no_green(library_and_client, monkeypatch):
    """No green cards → a clean zero summary, no writes attempted."""
    lib, client = library_and_client  # fixture book has no ISBN at all

    written = []
    class FakeDB:
        def __init__(self, *a, **kw): pass
        def set_metadata(self, bid, fields):
            written.append(bid)

    import cleanup.app as app_mod
    monkeypatch.setattr(app_mod, "CalibreDB", FakeDB)
    _defuse_safety(monkeypatch, app_mod)

    resp = client.post("/api/isbn/apply-all")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"applied": 0, "failed": 0, "errors": []}
    assert written == []


def test_isbn_page_shows_apply_all_button_with_count(library_and_client):
    """The /isbn header surfaces a bulk apply button labelled with the green
    count; /titles (same template) must not."""
    lib, client = library_and_client
    _seed_book_with_fetched_isbn(lib / "scoreboard.db")  # one green card

    resp = client.get("/isbn")
    assert resp.status_code == 200
    assert 'id="apply-all-isbn"' in resp.text
    assert "Apply all 1 confirmed" in resp.text

    # Same template on /titles must NOT render the bulk button.
    resp_titles = client.get("/titles")
    assert resp_titles.status_code == 200
    assert 'id="apply-all-isbn"' not in resp_titles.text


# ----- worker re-run preserves decisions (contract test) -----

def test_worker_ingest_does_not_reset_decision_column(library_and_client):
    """Running ingest again after the user has accepted a book must NOT
    flip decision back to pending. The whole 'rejected books don't keep
    coming back' contract depends on this."""
    lib, _ = library_and_client
    sb_path = lib / "scoreboard.db"

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with scoreboard.connect(sb_path) as conn:
        scoreboard.set_decision(conn, 1, "accepted", now)

    from cleanup import worker
    counters = worker.WorkerCounters(pass_name="ingest", started_at=now)
    worker.pass_ingest(sb_path, lib, counters)

    with scoreboard.connect(sb_path) as conn:
        row = scoreboard.get_book(conn, 1)
    assert row["decision"] == "accepted", (
        "ingest pass wiped a user decision — accepted/rejected books would "
        "keep returning to the inbox on every worker run"
    )
