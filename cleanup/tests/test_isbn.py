"""Tests for cleanup/lib/isbn.py."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from cleanup.lib import isbn  # noqa: E402


VALID_13 = "9780441172719"   # Dune
VALID_10 = "0441172717"      # Dune
BAD_13 = "9780441172710"     # checksum off


def test_normalize_isbn_accepts_valid():
    assert isbn.normalize_isbn(VALID_13) == VALID_13
    assert isbn.normalize_isbn("978-0-441-17271-9") == VALID_13
    assert isbn.normalize_isbn(VALID_10) == VALID_10


def test_normalize_isbn_rejects_bad_checksum():
    assert isbn.normalize_isbn(BAD_13) is None
    assert isbn.normalize_isbn("abc") is None
    assert isbn.normalize_isbn("") is None
    assert isbn.normalize_isbn(None) is None


def test_isbn10_to_13_roundtrips_dune():
    assert isbn.isbn10_to_13(VALID_10) == VALID_13


def test_isbn13_to_10_roundtrips_dune():
    assert isbn.isbn13_to_10(VALID_13) == VALID_10


def test_isbn13_to_10_rejects_979_prefix():
    """979-prefixed ISBN-13s never had an ISBN-10 equivalent."""
    # 9791234567896 — valid 979 checksum.
    nine79 = isbn.normalize_isbn("9791234567896")
    assert nine79 is not None
    assert isbn.isbn13_to_10(nine79) is None


def test_isbn_conversions_reject_garbage():
    assert isbn.isbn10_to_13("notanisbn") is None
    assert isbn.isbn13_to_10("notanisbn") is None
    assert isbn.isbn10_to_13(BAD_13) is None


def test_isbn_variants_lists_both_forms_13_first():
    v = isbn.isbn_variants(VALID_10)
    assert v[0] == VALID_13          # 13-form leads
    assert VALID_10 in v
    assert len(v) == 2


def test_isbn_variants_dedupes_and_handles_invalid():
    assert isbn.isbn_variants(None) == []
    assert isbn.isbn_variants("garbage") == []
    # A 979 ISBN has no 10-form, so only itself.
    nine79 = isbn.normalize_isbn("9791234567896")
    assert isbn.isbn_variants(nine79) == [nine79]


def test_score_isbn_copyright_label_high():
    conf, reasons = isbn.score_isbn(isbn=VALID_13, source="copyright_label")
    assert conf >= 0.6
    assert any("copyright_label" in r for r in reasons)


def test_score_isbn_filename_only_low():
    conf, _ = isbn.score_isbn(isbn=VALID_13, source="filename")
    assert conf < 0.4


def test_score_isbn_agreement_boosts():
    base, _ = isbn.score_isbn(isbn=VALID_13, source="copyright_label")
    boosted, _ = isbn.score_isbn(
        isbn=VALID_13, source="copyright_label", agrees_with_ai=True,
    )
    assert boosted > base


def test_score_isbn_disagreement_penalty():
    base, _ = isbn.score_isbn(isbn=VALID_13, source="copyright_label")
    penalized, _ = isbn.score_isbn(
        isbn=VALID_13, source="copyright_label", agrees_with_ai=False,
    )
    assert penalized < base


def test_score_isbn_invalid_is_zero():
    conf, reasons = isbn.score_isbn(isbn=BAD_13, source="copyright_label")
    assert conf == 0.0
    assert any("checksum" in r for r in reasons)


def test_evidence_block_marks_suspect():
    block = isbn.evidence_block(
        isbn=VALID_13, canonical=VALID_13, source="filename",
        confidence=0.25, reasons=["weak"],
    )
    assert block["suspect"] is True


def test_evidence_block_marks_trusted():
    block = isbn.evidence_block(
        isbn=VALID_13, canonical=VALID_13, source="copyright_label",
        confidence=0.85, reasons=["strong"],
    )
    assert block["suspect"] is False
