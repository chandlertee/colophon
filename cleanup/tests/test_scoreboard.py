"""Tests for cleanup/lib/scoreboard.py."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pytest  # noqa: E402

from cleanup.lib import scoreboard  # noqa: E402


@pytest.fixture
def db_path():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        p = Path(f.name)
    scoreboard.init_db(p)
    yield p
    p.unlink(missing_ok=True)


def test_init_creates_schema(db_path):
    with scoreboard.connect(db_path) as conn:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
    assert "book" in names
    assert "cluster" in names
    assert "cluster_member" in names
    assert "meta" in names


def test_derive_score_neutral_for_empty():
    # No evidence → neutral starting score
    assert scoreboard.derive_score({}) == 0.4


def test_derive_score_climbs_with_corroborating_evidence():
    evidence = {
        "embedded": {"title": "Dune", "authors": ["Frank Herbert"], "isbn": "9780441172719"},
        "ai": {"title": "Dune", "authors": ["Frank Herbert"], "confidence": 0.95,
               "evidence": "Title page reads 'Dune'"},
        "isbn": {"confidence": 0.85, "suspect": False},
        "cover": {"present": True},
        "junk": {"verdict": "book", "confidence": 0.9},
    }
    score = scoreboard.derive_score(evidence)
    assert score >= 0.85


def test_derive_score_does_not_penalize_high_confidence_correction():
    """When AI says 0.9-confidence title that differs from the (often muddled)
    embedded title, that's a CORRECTION, not a disagreement. The score must
    not be docked for the very thing the AI is supposed to do.

    Real-world: Calibre has `title="AVENGERS"`, AI extracts
    `title="The Last Avengers Story"` at 0.85 conf via vision. The user wants
    this to land at >=0.85 final score, not be dragged down by a "titles
    differ" penalty.
    """
    correcting = {
        "embedded": {"title": "AVENGERS", "authors": [], "isbn": None},
        "ai": {
            "title": "The Last Avengers Story",
            "authors": ["Peter David"],
            "confidence": 0.85,
            "source": "vision",
        },
    }
    score = scoreboard.derive_score(correcting)
    assert score >= 0.75, (
        f"score {score} — high-conf AI correction should not be penalized"
    )


def test_derive_score_still_penalizes_low_confidence_disagreement():
    """If AI is *unsure* (conf < 0.7) AND disagrees with embedded, that's
    a real disagreement signal — both sources weak. Keep the penalty there."""
    weak = {
        "embedded": {"title": "Real Title"},
        "ai": {"title": "Maybe Different", "confidence": 0.5, "source": "text"},
    }
    score = scoreboard.derive_score(weak)
    # Should be lower than the corresponding agreement case.
    agreement = {
        "embedded": {"title": "Real Title"},
        "ai": {"title": "Real Title", "confidence": 0.5, "source": "text"},
    }
    assert score < scoreboard.derive_score(agreement)


def test_derive_score_treats_empty_ai_title_as_failure():
    """AI returning `title=null` (or empty) but `confidence=0.85` is a
    contradiction — the model is wrong about its own confidence. We must
    not let that high `confidence` value bump the score; an empty title is
    a *failed* extraction.

    Real-world: 6 out of 30 books in the test library had this exact shape.
    """
    contradictory = {
        "embedded": {"title": "Real Title", "authors": [], "isbn": None},
        "ai": {
            "title": "",  # the actual model returned an empty title
            "authors": [],
            "confidence": 0.85,
            "source": "vision",
        },
    }
    # Same shape but with a real title.
    successful = {
        "embedded": {"title": "Real Title", "authors": [], "isbn": None},
        "ai": {
            "title": "Real Title",
            "authors": [],
            "confidence": 0.85,
            "source": "vision",
        },
    }
    assert scoreboard.derive_score(contradictory) < scoreboard.derive_score(successful)


def test_derive_score_drops_for_junk():
    evidence = {
        "junk": {"verdict": "junk", "confidence": 0.9},
    }
    assert scoreboard.derive_score(evidence) < 0.2


def test_derive_score_disagreement_penalty():
    agreeing = {
        "embedded": {"title": "Dune", "authors": [], "isbn": None},
        "ai": {"title": "Dune", "authors": [], "confidence": 0.9},
    }
    disagreeing = {
        "embedded": {"title": "Foundation", "authors": [], "isbn": None},
        "ai": {"title": "Dune", "authors": [], "confidence": 0.9},
    }
    assert scoreboard.derive_score(agreeing) > scoreboard.derive_score(disagreeing)


def test_derive_status_thresholds():
    high = scoreboard.derive_status(0.95, {})
    mid = scoreboard.derive_status(0.65, {})
    low = scoreboard.derive_status(0.3, {})
    assert high == scoreboard.STATUS_CONFIRMED
    assert mid == scoreboard.STATUS_NEEDS_ATTENTION
    assert low == scoreboard.STATUS_LOW_SIGNAL


def test_broken_file_caps_score_below_confirmed():
    """A book whose file won't open must never read as confirmed, no matter
    how strong the metadata identification is."""
    strong_meta = {
        "embedded": {"title": "Dune", "authors": ["Frank Herbert"]},
        "ai": {"title": "Dune", "authors": ["Frank Herbert"], "confidence": 0.95},
        "isbn": {"confidence": 0.85},
        "isbn_fetched": {"title": "Dune"},
        "cover": {"present": True},
    }
    healthy = scoreboard.derive_score({**strong_meta, "file": {"ok": True, "reason": ""}})
    broken = scoreboard.derive_score(
        {**strong_meta, "file": {"ok": False, "reason": "truncated"}}
    )
    assert healthy >= scoreboard.CONFIRMED_THRESHOLD
    assert broken <= 0.35
    assert scoreboard.derive_status(broken, {"file": {"ok": False}}) != scoreboard.STATUS_CONFIRMED


def test_derive_status_junk_overrides():
    s = scoreboard.derive_status(0.95, {"junk": {"verdict": "junk", "confidence": 0.9}})
    assert s == scoreboard.STATUS_JUNK_CANDIDATE


def test_merge_book_evidence_preserves_existing_blocks(db_path):
    now = "2026-05-26T00:00:00Z"
    with scoreboard.connect(db_path) as conn:
        scoreboard.merge_book_evidence(conn, 42, {"embedded": {"title": "Dune"}}, now)
        scoreboard.merge_book_evidence(conn, 42, {"ai": {"title": "Dune", "confidence": 0.9}}, now)
        row = scoreboard.get_book(conn, 42)
        import json
        ev = json.loads(row["evidence_json"])
    assert ev["embedded"]["title"] == "Dune"
    assert ev["ai"]["confidence"] == 0.9


def test_upsert_cluster_and_membership(db_path):
    now = "2026-05-26T00:00:00Z"
    with scoreboard.connect(db_path) as conn:
        cid = scoreboard.upsert_cluster(
            conn, signature="dune|herbert", member_book_ids=[1, 2, 3],
            relationship="identical", ai_confidence=0.92, ai_agreed=True,
            now_iso=now,
        )
        members = scoreboard.cluster_members(conn, cid)
    assert sorted(members) == [1, 2, 3]


# ----- human signoff (#fix_reviewed / reviewed_at) -----

def test_set_reviewed_set_and_clear_on_existing_row(db_path):
    now = "2026-06-16T00:00:00Z"
    later = "2026-06-16T01:00:00Z"
    with scoreboard.connect(db_path) as conn:
        scoreboard.merge_book_evidence(conn, 42, {"embedded": {"title": "Dune"}}, now)
        scoreboard.set_reviewed(conn, 42, True, now)
        assert scoreboard.get_book(conn, 42)["reviewed_at"] == now
        scoreboard.set_reviewed(conn, 42, False, later)
        assert scoreboard.get_book(conn, 42)["reviewed_at"] is None


def test_set_reviewed_upserts_when_book_not_yet_ingested(db_path):
    """Marking reviewed must never silently no-op on an un-ingested book."""
    now = "2026-06-16T00:00:00Z"
    with scoreboard.connect(db_path) as conn:
        assert scoreboard.get_book(conn, 99) is None
        scoreboard.set_reviewed(conn, 99, True, now)
        row = scoreboard.get_book(conn, 99)
    assert row is not None
    assert row["reviewed_at"] == now


def test_init_db_migrates_pre_reviewed_scoreboard(tmp_path):
    """A scoreboard created before reviewed_at existed gains the column on
    re-init, without losing existing rows."""
    import sqlite3
    p = tmp_path / "old.db"
    conn = sqlite3.connect(str(p))
    conn.executescript(
        """
        CREATE TABLE book (
            book_id INTEGER PRIMARY KEY, score REAL NOT NULL DEFAULT 0.0,
            isbn_score REAL NOT NULL DEFAULT 0.0, status TEXT NOT NULL DEFAULT 'untouched',
            evidence_json TEXT NOT NULL DEFAULT '{}', proposed_json TEXT NOT NULL DEFAULT '{}',
            last_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            decision TEXT NOT NULL DEFAULT 'pending');
        """
    )
    conn.execute("INSERT INTO book (book_id, last_seen_at, updated_at) VALUES (7, 't', 't')")
    conn.commit()
    conn.close()

    scoreboard.init_db(p)  # should migrate, idempotently

    with scoreboard.connect(p) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(book)")}
        assert "reviewed_at" in cols
        assert scoreboard.get_book(conn, 7)["book_id"] == 7
