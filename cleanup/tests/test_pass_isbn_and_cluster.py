"""Tests for the mechanical-but-critical passes: ISBN scoring, clustering, sync.

These passes don't talk to noetica (or only optionally), so they're
deterministic and cheap to test. The biggest risks they protect against:

  - ISBN scoring trusting a body-of-text reference more than the copyright page
  - Cluster builder grouping same-title-different-author books together
  - Sync pass over-writing Calibre when --dry-run was passed
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from cleanup import worker  # noqa: E402
from cleanup.lib import scoreboard, similarity  # noqa: E402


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


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ----- fixtures -----

@pytest.fixture
def fake_library(tmp_path: Path):
    lib = tmp_path / "lib"
    lib.mkdir()
    conn = sqlite3.connect(str(lib / "metadata.db"))
    conn.executescript(CALIBRE_SCHEMA)
    conn.commit()
    conn.close()
    scoreboard.init_db(lib / "scoreboard.db")
    worker._TEXT_CACHE.clear()
    worker._IMAGES_CACHE.clear()
    yield lib


def _insert_book(lib, *, book_id, title, author="A. Author", isbn=None):
    """Insert a book + ensure its author exists with a unique row.

    Reuses an existing authors row when the name matches (Calibre's actual
    behavior), otherwise creates a new one. Earlier versions of this helper
    hardcoded `author id = 1`, which silently merged distinct authors into
    one — masking same-title-different-author clustering bugs.
    """
    book_dir = lib / author / f"{title} ({book_id})"
    book_dir.mkdir(parents=True)
    (book_dir / "book.epub").write_bytes(b"x")
    conn = sqlite3.connect(str(lib / "metadata.db"))
    conn.execute(
        "INSERT INTO books (id, title, path, has_cover) VALUES (?, ?, ?, 0)",
        (book_id, title, f"{author}/{title} ({book_id})"),
    )
    existing = conn.execute(
        "SELECT id FROM authors WHERE name = ?", (author,)
    ).fetchone()
    if existing:
        author_id = existing[0]
    else:
        cur = conn.execute("INSERT INTO authors (name) VALUES (?)", (author,))
        author_id = cur.lastrowid
    conn.execute(
        "INSERT INTO books_authors_link (book, author) VALUES (?, ?)",
        (book_id, author_id),
    )
    conn.execute("INSERT INTO data (book, format) VALUES (?, 'EPUB')", (book_id,))
    if isbn:
        conn.execute(
            "INSERT INTO identifiers (book, type, val) VALUES (?, 'isbn', ?)",
            (book_id, isbn),
        )
    conn.commit()
    conn.close()


def _seed_evidence(sb_path, book_id, **blocks):
    with scoreboard.connect(sb_path) as conn:
        scoreboard.merge_book_evidence(conn, book_id, blocks, _now())


def _read_evidence(sb_path, book_id):
    with scoreboard.connect(sb_path) as conn:
        row = scoreboard.get_book(conn, book_id)
    return json.loads(row["evidence_json"]) if row else {}


# ----- pass_isbn_score -----

def test_isbn_score_no_isbn_anywhere_records_zero_with_reason(fake_library):
    _insert_book(fake_library, book_id=1, title="No ISBN Book", isbn=None)
    _seed_evidence(fake_library / "scoreboard.db", 1,
                   embedded={"title": "x", "authors": [], "isbn": None},
                   ai={"title": "x", "authors": [], "isbn": None})
    counters = worker.WorkerCounters(pass_name="isbn", started_at=_now())
    worker.pass_isbn_score(fake_library / "scoreboard.db", fake_library, counters)

    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    assert ev["isbn"]["confidence"] == 0.0
    assert ev["isbn"]["source"] == "none"


def test_isbn_score_prefers_embedded_over_calibre_db(fake_library):
    """Embedded ISBN (from the file) is more trustworthy than the Calibre row."""
    _insert_book(fake_library, book_id=1, title="Book", isbn="0000000000")  # garbage
    _seed_evidence(fake_library / "scoreboard.db", 1,
                   embedded={"isbn": "9780441172719", "title": "Dune", "authors": []},
                   ai={"title": "Dune", "authors": [], "isbn": None})

    counters = worker.WorkerCounters(pass_name="isbn", started_at=_now())
    worker.pass_isbn_score(fake_library / "scoreboard.db", fake_library, counters)

    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    assert ev["isbn"]["raw"] == "9780441172719"
    assert ev["isbn"]["source"] == "copyright_label"
    assert ev["isbn"]["confidence"] > 0.5


def test_isbn_score_suspect_flag_set_below_threshold(fake_library):
    """Body-of-text ISBN gets low confidence → marked suspect."""
    _insert_book(fake_library, book_id=1, title="Book")
    _seed_evidence(fake_library / "scoreboard.db", 1,
                   embedded={"isbn": None},
                   ai={"isbn": None},
                   text={"isbn_from_text": "9780441172719", "isbn_source": "body_reference"})
    counters = worker.WorkerCounters(pass_name="isbn", started_at=_now())
    worker.pass_isbn_score(fake_library / "scoreboard.db", fake_library, counters)

    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    # text-source ISBN starts low and stays under 0.7 → suspect
    assert ev["isbn"]["suspect"] is True


def test_isbn_score_agreement_with_embedded_title_boosts(fake_library):
    """ISBN agrees with AI title that matches embedded title → confidence up."""
    _insert_book(fake_library, book_id=1, title="Book")
    _seed_evidence(
        fake_library / "scoreboard.db", 1,
        embedded={"isbn": "9780441172719", "title": "Dune", "authors": ["Frank Herbert"]},
        ai={"title": "Dune", "authors": ["Frank Herbert"], "isbn": "9780441172719",
            "confidence": 0.9},
    )
    counters = worker.WorkerCounters(pass_name="isbn", started_at=_now())
    worker.pass_isbn_score(fake_library / "scoreboard.db", fake_library, counters)
    ev = _read_evidence(fake_library / "scoreboard.db", 1)
    assert ev["isbn"]["suspect"] is False  # corroborated, trusted


# ----- pass_cluster -----

def test_cluster_groups_books_with_same_normalized_title_author(fake_library):
    _insert_book(fake_library, book_id=1, title="Dune", author="Frank Herbert")
    _insert_book(fake_library, book_id=2, title="DUNE", author="Frank Herbert")
    _insert_book(fake_library, book_id=3, title="dune", author="frank herbert")

    counters = worker.WorkerCounters(pass_name="cluster", started_at=_now())
    worker.pass_cluster(fake_library / "scoreboard.db", fake_library, counters)

    with scoreboard.connect(fake_library / "scoreboard.db") as conn:
        clusters = scoreboard.list_clusters(conn)
        assert len(clusters) == 1
        members = scoreboard.cluster_members(conn, int(clusters[0]["cluster_id"]))
        assert sorted(members) == [1, 2, 3]


def test_cluster_keeps_same_title_different_authors_apart(fake_library):
    """Two books named 'Foundation' by different authors must NOT cluster.
    This is the failure mode the user explicitly called out."""
    _insert_book(fake_library, book_id=1, title="Foundation", author="Isaac Asimov")
    _insert_book(fake_library, book_id=2, title="Foundation", author="Mervyn Peake")

    counters = worker.WorkerCounters(pass_name="cluster", started_at=_now())
    worker.pass_cluster(fake_library / "scoreboard.db", fake_library, counters)

    with scoreboard.connect(fake_library / "scoreboard.db") as conn:
        clusters = scoreboard.list_clusters(conn)
        assert clusters == []  # different surnames → no cluster


def test_cluster_uses_ai_title_when_high_confidence(fake_library):
    """If AI gave us a corrected title at conf >= 0.80, signature is built
    from the AI value — that's the whole point of running AI first."""
    _insert_book(fake_library, book_id=1, title="MUDDLED TITLE 1", author="Author")
    _insert_book(fake_library, book_id=2, title="MUDDLED TITLE 2", author="Author")
    sb = fake_library / "scoreboard.db"
    _seed_evidence(sb, 1, ai={"title": "Real Title", "authors": ["Author"], "confidence": 0.9})
    _seed_evidence(sb, 2, ai={"title": "Real Title", "authors": ["Author"], "confidence": 0.9})

    counters = worker.WorkerCounters(pass_name="cluster", started_at=_now())
    worker.pass_cluster(sb, fake_library, counters)

    with scoreboard.connect(sb) as conn:
        clusters = scoreboard.list_clusters(conn)
        assert len(clusters) == 1


def test_cluster_ignores_ai_title_below_threshold(fake_library):
    """Low-conf AI titles don't override the Calibre title in clustering —
    we don't want a hallucinated AI title to merge unrelated books."""
    _insert_book(fake_library, book_id=1, title="REAL DIFFERENT 1", author="Author")
    _insert_book(fake_library, book_id=2, title="REAL DIFFERENT 2", author="Author")
    sb = fake_library / "scoreboard.db"
    # AI claims both are "Foo" but at low confidence; should be ignored.
    _seed_evidence(sb, 1, ai={"title": "Foo", "authors": ["Author"], "confidence": 0.5})
    _seed_evidence(sb, 2, ai={"title": "Foo", "authors": ["Author"], "confidence": 0.5})

    counters = worker.WorkerCounters(pass_name="cluster", started_at=_now())
    worker.pass_cluster(sb, fake_library, counters)

    with scoreboard.connect(sb) as conn:
        # Calibre titles differ → no cluster despite the AI claiming they match.
        assert scoreboard.list_clusters(conn) == []


def test_cluster_replaces_stale_clusters_on_rerun(fake_library):
    """Re-running cluster pass must wipe old clusters so a removed match
    doesn't linger as a phantom decision."""
    sb = fake_library / "scoreboard.db"

    # First pass: 3 matching books.
    _insert_book(fake_library, book_id=1, title="Dune", author="Frank")
    _insert_book(fake_library, book_id=2, title="Dune", author="Frank")
    _insert_book(fake_library, book_id=3, title="Dune", author="Frank")
    worker.pass_cluster(sb, fake_library, worker.WorkerCounters(
        pass_name="x", started_at=_now()))
    with scoreboard.connect(sb) as conn:
        first = scoreboard.list_clusters(conn)
        assert len(first) == 1

    # Now book 3 gets a different AI title at high conf — should drop from cluster.
    _seed_evidence(sb, 3, ai={"title": "Totally Different", "authors": ["Frank"], "confidence": 0.9})
    worker.pass_cluster(sb, fake_library, worker.WorkerCounters(
        pass_name="x", started_at=_now()))
    with scoreboard.connect(sb) as conn:
        clusters = scoreboard.list_clusters(conn)
        assert len(clusters) == 1
        members = scoreboard.cluster_members(conn, int(clusters[0]["cluster_id"]))
        assert sorted(members) == [1, 2]  # 3 gone


# ----- pass_sync -----

def test_sync_dry_run_does_not_call_calibredb(monkeypatch, fake_library):
    """--dry-run must not hit calibredb at all."""
    _insert_book(fake_library, book_id=1, title="Book")
    _seed_evidence(fake_library / "scoreboard.db", 1,
                   ai={"title": "x", "authors": [], "isbn": None, "confidence": 0.5})

    # Fail loudly if anything tries to call set_metadata.
    fake_db = MagicMock()
    fake_db.set_metadata.side_effect = AssertionError("set_metadata called in dry-run!")
    monkeypatch.setattr(worker, "CalibreDB", lambda *a, **kw: fake_db)

    counters = worker.WorkerCounters(pass_name="sync", started_at=_now())
    worker.pass_sync(fake_library / "scoreboard.db", fake_library, counters,
                     dry_run=True)
    fake_db.set_metadata.assert_not_called()
    assert counters.processed == 1


def test_sync_writes_all_fix_columns(monkeypatch, fake_library):
    """All six custom columns are populated per book."""
    _insert_book(fake_library, book_id=1, title="Book")
    _seed_evidence(
        fake_library / "scoreboard.db", 1,
        ai={"title": "Real", "authors": ["A"], "isbn": None,
            "confidence": 0.95, "evidence": "title page",
            "source": "text"},
        isbn={"canonical": "9780441172719", "confidence": 0.85,
              "source": "copyright_label", "suspect": False},
        category={"bisac": [{"code": "FIC028000", "label": "x", "confidence": 0.9}],
                  "tags": ["sci-fi", "epic"]},
        junk={"verdict": "book", "confidence": 0.95},
    )

    fake_db = MagicMock()
    monkeypatch.setattr(worker, "CalibreDB", lambda *a, **kw: fake_db)
    # Sync's preflight refuses if calibre-web is reachable. The test runs on
    # dev machines where calibre-web might be up on :8083 — short-circuit
    # the check so the test stays hermetic.
    from cleanup.lib import safety as _safety
    monkeypatch.setattr(_safety, "is_calibre_web_running", lambda *a, **kw: False)

    counters = worker.WorkerCounters(pass_name="sync", started_at=_now())
    worker.pass_sync(fake_library / "scoreboard.db", fake_library, counters,
                     dry_run=False)

    fake_db.set_metadata.assert_called_once()
    book_id_arg, fields = fake_db.set_metadata.call_args.args
    assert book_id_arg == 1
    # All six custom columns present.
    for col in ("#fix_confidence", "#fix_isbn_confidence", "#fix_status",
                "#fix_bisac", "#fix_ai_tags", "#fix_notes"):
        assert col in fields
    assert fields["#fix_bisac"] == "FIC028000"
    assert "sci-fi" in fields["#fix_ai_tags"]
    assert "title page" in fields["#fix_notes"]


def test_sync_counts_errors_when_calibredb_fails(monkeypatch, fake_library):
    _insert_book(fake_library, book_id=1, title="Book")
    _seed_evidence(fake_library / "scoreboard.db", 1,
                   ai={"title": "x", "authors": [], "isbn": None, "confidence": 0.5})

    # Defeat the preflight so this test exercises the per-book error path.
    from cleanup.lib import safety
    monkeypatch.setattr(safety, "is_calibre_desktop_running", lambda: False)
    monkeypatch.setattr(safety, "is_calibre_web_running", lambda url=None, timeout=None: False)

    fake_db = MagicMock()
    fake_db.set_metadata.side_effect = RuntimeError("calibredb returned non-zero")
    monkeypatch.setattr(worker, "CalibreDB", lambda *a, **kw: fake_db)

    counters = worker.WorkerCounters(pass_name="sync", started_at=_now())
    worker.pass_sync(fake_library / "scoreboard.db", fake_library, counters,
                     dry_run=False)
    assert counters.errors == 1


def test_sync_refuses_when_calibre_desktop_running(monkeypatch, fake_library):
    """Preflight catches Calibre.app and aborts ONCE — not 30 times per book."""
    _insert_book(fake_library, book_id=1, title="Book")
    _insert_book(fake_library, book_id=2, title="Book2")
    _seed_evidence(fake_library / "scoreboard.db", 1,
                   ai={"title": "x", "authors": [], "isbn": None, "confidence": 0.5})

    from cleanup.lib import safety
    monkeypatch.setattr(safety, "is_calibre_desktop_running", lambda: True)
    monkeypatch.setattr(safety, "is_calibre_web_running", lambda url=None, timeout=None: False)

    fake_db = MagicMock()
    fake_db.set_metadata.side_effect = AssertionError(
        "should NOT call calibredb when desktop is running"
    )
    monkeypatch.setattr(worker, "CalibreDB", lambda *a, **kw: fake_db)

    counters = worker.WorkerCounters(pass_name="sync", started_at=_now())
    worker.pass_sync(fake_library / "scoreboard.db", fake_library, counters,
                     dry_run=False)
    fake_db.set_metadata.assert_not_called()
    assert counters.errors == 1  # exactly one — the preflight failure


def test_sync_refuses_when_calibre_web_running(monkeypatch, fake_library):
    _insert_book(fake_library, book_id=1, title="Book")
    _seed_evidence(fake_library / "scoreboard.db", 1,
                   ai={"title": "x", "authors": [], "isbn": None, "confidence": 0.5})

    from cleanup.lib import safety
    monkeypatch.setattr(safety, "is_calibre_desktop_running", lambda: False)
    monkeypatch.setattr(safety, "is_calibre_web_running", lambda url=None, timeout=None: True)

    fake_db = MagicMock()
    monkeypatch.setattr(worker, "CalibreDB", lambda *a, **kw: fake_db)

    counters = worker.WorkerCounters(pass_name="sync", started_at=_now())
    worker.pass_sync(fake_library / "scoreboard.db", fake_library, counters,
                     dry_run=False)
    fake_db.set_metadata.assert_not_called()
    assert counters.errors == 1


def test_sync_dry_run_bypasses_preflight(monkeypatch, fake_library):
    """--dry-run lets users validate scoreboard state with Calibre.app open."""
    _insert_book(fake_library, book_id=1, title="Book")
    _seed_evidence(fake_library / "scoreboard.db", 1,
                   ai={"title": "x", "authors": [], "isbn": None, "confidence": 0.5})

    from cleanup.lib import safety
    monkeypatch.setattr(safety, "is_calibre_desktop_running", lambda: True)  # would block
    fake_db = MagicMock()
    monkeypatch.setattr(worker, "CalibreDB", lambda *a, **kw: fake_db)

    counters = worker.WorkerCounters(pass_name="sync", started_at=_now())
    worker.pass_sync(fake_library / "scoreboard.db", fake_library, counters,
                     dry_run=True)
    fake_db.set_metadata.assert_not_called()
    assert counters.processed == 1  # dry-run "processed" the book successfully
    assert counters.errors == 0
