"""Tests for cleanup/scan.py — the read-only heuristic triage scanner."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pytest  # noqa: E402

from cleanup import scan  # noqa: E402
from cleanup.lib import scoreboard  # noqa: E402


# ----- title heuristics -----

@pytest.mark.parametrize("title,expected_flag", [
    ("Microsoft Word - Lie Detection.doc", "msword_export"),
    (r"G:\A REUPLOAD\Words that Change Minds.pdf", "path_in_title"),
    ("D:\\Program Files\\eMule\\Incoming\\thing.pdf", "path_in_title"),
    ("Can't Say No.PDF", "file_extension_in_title"),
    ("Microsoft Word - 3D5EA9B6-57E8-0C26.doc", "hex_uuid_run"),
    ("untitled", "placeholder_title"),
    ("the science of getting rich", "all_lowercase"),
    ("BATTLE FOR THE MIND", "all_uppercase"),
    ("some_file_name", "contains_underscore"),
])
def test_classify_title_flags(title, expected_flag):
    assert expected_flag in scan.classify_title(title)


def test_classify_title_empty():
    assert scan.classify_title("") == ["empty_title"]
    assert scan.classify_title(None) == ["empty_title"]


def test_clean_title_has_no_flags():
    assert scan.classify_title("Battle for the Mind") == []


def test_year_suffix_is_not_a_long_digit_run():
    # "(1957)" is a plausible publication year — should flag year suffix,
    # NOT long_digit_run.
    flags = scan.classify_title("Battle for the Mind (1957)")
    assert "year_in_title_suffix" in flags
    assert "long_digit_run" not in flags


def test_recoverable_isbn_detected():
    assert scan.has_recoverable_isbn("books/0071588469.pdf")  # valid ISBN-10
    assert not scan.has_recoverable_isbn("books/just-a-title.pdf")


# ----- end-to-end scan over the fixture library -----

def test_scan_library_returns_flagged_and_considered(fixture_library):
    flagged, considered = scan.scan_library(fixture_library)
    assert considered > 0
    # Every flagged row carries an id, a positive score, and >=1 flag.
    for r in flagged:
        assert r["score"] > 0
        assert r["flags"]
    # Results are sorted worst-first.
    scores = [r["score"] for r in flagged]
    assert scores == sorted(scores, reverse=True)


def test_scan_skips_reviewed_books(fixture_library):
    """A book marked reviewed in the scoreboard drops out of the worklist."""
    flagged_before, _ = scan.scan_library(fixture_library)
    if not flagged_before:
        pytest.skip("fixture library has no flagged books to mark")
    target = flagged_before[0]["id"]

    sb_path = fixture_library / "scoreboard.db"
    scoreboard.init_db(sb_path)
    with scoreboard.connect(sb_path) as conn:
        scoreboard.set_reviewed(conn, target, True, "2026-06-16T00:00:00Z")

    flagged_after, _ = scan.scan_library(fixture_library, skip_reviewed=True)
    assert target not in {r["id"] for r in flagged_after}
    # ...but reappears when we ask to include reviewed books.
    flagged_incl, _ = scan.scan_library(fixture_library, skip_reviewed=False)
    assert target in {r["id"] for r in flagged_incl}
