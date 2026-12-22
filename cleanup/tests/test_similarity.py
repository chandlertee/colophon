"""Tests for cleanup/lib/similarity.py."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from cleanup.lib import similarity  # noqa: E402


def test_normalize_title_strips_leading_articles():
    assert similarity.normalize_title("The Hobbit") == "hobbit"
    assert similarity.normalize_title("A Game of Thrones") == "game of thrones"
    assert similarity.normalize_title("An Inspector Calls") == "inspector calls"


def test_normalize_title_handles_diacritics_and_punctuation():
    assert similarity.normalize_title("Les Misérables") == "les miserables"
    assert similarity.normalize_title("Don't Panic!") == "dont panic"
    assert similarity.normalize_title("Title (2019 ed.)") == "title"


def test_normalize_author_takes_surname():
    assert similarity.normalize_author("J. R. R. Tolkien") == "tolkien"
    assert similarity.normalize_author("Ursula K. Le Guin") == "guin"
    assert similarity.normalize_author("") == ""


def test_signature_orders_authors():
    s1 = similarity.signature("Dune", ["Frank Herbert", "Brian Herbert"])
    s2 = similarity.signature("Dune", ["Brian Herbert", "Frank Herbert"])
    assert s1 == s2  # author order doesn't matter


def test_signature_distinguishes_same_title_different_authors():
    s1 = similarity.signature("Foundation", ["Isaac Asimov"])
    s2 = similarity.signature("Foundation", ["Mervyn Peake"])
    assert s1 != s2


def test_build_clusters_groups_matching_signatures():
    candidates = [
        similarity.ClusterCandidate(book_id=1, title="Dune", authors=["Frank Herbert"], isbn_canonical=None, isbn_confidence=0),
        similarity.ClusterCandidate(book_id=2, title="Dune", authors=["Frank Herbert"], isbn_canonical=None, isbn_confidence=0),
        similarity.ClusterCandidate(book_id=3, title="Foundation", authors=["Isaac Asimov"], isbn_canonical=None, isbn_confidence=0),
    ]
    clusters = similarity.build_clusters(candidates)
    assert len(clusters) == 1
    assert sorted(clusters[0]) == [1, 2]


def test_build_clusters_keeps_same_title_different_authors_apart():
    candidates = [
        similarity.ClusterCandidate(book_id=1, title="Foundation", authors=["Isaac Asimov"], isbn_canonical=None, isbn_confidence=0),
        similarity.ClusterCandidate(book_id=2, title="Foundation", authors=["Mervyn Peake"], isbn_canonical=None, isbn_confidence=0),
    ]
    clusters = similarity.build_clusters(candidates)
    assert clusters == []  # signatures differ, no cluster


def test_cosine():
    assert similarity.cosine([1, 0, 0], [1, 0, 0]) == 1.0
    assert abs(similarity.cosine([1, 0, 0], [0, 1, 0])) < 1e-9
    assert similarity.cosine([], [1, 2]) == 0.0


def test_phash_distance():
    assert similarity.phash_distance("ff00ff00", "ff00ff00") == 0
    # one bit flipped
    assert similarity.phash_distance("ff00ff00", "ff00ff01") == 1
    assert similarity.phash_distance(None, "ff00") is None


# ----- titles_match (used to compare AI/embedded/fetched titles) -----

def test_titles_match_handles_subtitle_appended():
    """Real-world: ISBN lookup often returns a longer title that starts with
    the short title plus a subtitle. Must still count as a match.

    Single-word title prefixes ("Dune" → "Dune Messiah") are deliberately
    excluded — they're too easily wrong. The covering test is
    `test_titles_match_rejects_single_word_coincidence` below.
    """
    # The exact case the user hit:
    assert similarity.titles_match("Beyond Palomar",
                                   "Beyond Palomar: A Love and Rockets Book")
    assert similarity.titles_match("Beyond Palomar: A Love and Rockets Book",
                                   "Beyond Palomar")  # symmetric
    assert similarity.titles_match("Beyond Palomar (Love and Rockets)",
                                   "Beyond Palomar: A Love and Rockets Book")


def test_titles_match_handles_punctuation_only_difference():
    """Backstagers case — colon vs space inside the title."""
    assert similarity.titles_match("The Backstagers Complete Collection",
                                   "The Backstagers: Complete Collection")


def test_titles_match_rejects_unrelated_titles():
    assert not similarity.titles_match("Dune", "The Great Gatsby")
    assert not similarity.titles_match("Foundation", "Beyond Palomar")


def test_titles_match_rejects_single_word_coincidence():
    """A single shared word is too generic — 'Avengers' is the start of many
    distinct works ('Avengers: Endgame', 'Avengers vs. X-Men', etc.)."""
    assert not similarity.titles_match("Avengers", "Avengers vs X-Men")
    assert not similarity.titles_match("Batman", "Batman: Year One")
    assert not similarity.titles_match("Dune", "Dune Messiah")


def test_titles_match_returns_false_on_empty():
    assert not similarity.titles_match("", "Dune")
    assert not similarity.titles_match("Dune", "")
    assert not similarity.titles_match(None, "Dune")
    assert not similarity.titles_match("Dune", None)
