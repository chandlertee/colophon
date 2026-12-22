"""ISBN trust scoring.

Treats every ISBN as evidence, not ground truth. An ISBN's confidence is a
function of *how* we got it and what corroborates it. Below ~0.7 the worker
excludes it from duplicate clustering and surfaces it for human review.

Signals:
  1. Checksum valid (already filtered by extract.py, but re-checked here)
  2. Source: where did we find it?
       - on the copyright page near "ISBN:" label → high
       - bare digit run on first page                → medium
       - filename only                                → low
       - body of the text (e.g. references)           → very low
  3. Agreement: does the title+authors at this ISBN (from fetched metadata)
     match the AI-extracted title+authors? → strong signal either way
"""
from __future__ import annotations

import re
from typing import Any

from .extract import is_valid_isbn10, is_valid_isbn13


# Source weights — pre-agreement contribution to confidence
_SOURCE_BASE = {
    "copyright_label": 0.65,   # "ISBN: 978..." on copyright page
    "copyright_vision": 0.60,  # read off the copyright/indicia page by vision OCR
    "first_pages_bare": 0.45,  # naked digits on first 1-2 pages
    "embedded_metadata": 0.55, # came from ebook-meta
    "ai_extracted": 0.50,      # AI surfaced it
    "title_lookup": 0.45,      # recovered via title/author search, not the book itself
    "filename": 0.25,
    "body_reference": 0.10,    # mentioned later in text — could be a citation
    "unknown": 0.30,
}


def normalize_isbn(s: str | None) -> str | None:
    """Strip hyphens/spaces, uppercase the X. Returns None on bad input."""
    if not s:
        return None
    s = re.sub(r"[\s\-]", "", s).upper()
    if len(s) == 13 and s.isdigit() and is_valid_isbn13(s):
        return s
    if len(s) == 10 and re.fullmatch(r"\d{9}[\dX]", s) and is_valid_isbn10(s):
        return s
    return None


def isbn10_to_13(isbn10: str) -> str | None:
    """Convert a valid ISBN-10 to its ISBN-13 (978-prefixed) form.

    Same book, different printing of the identifier — useful when one source
    has the 10-digit form and the metadata provider only indexes the 13.
    Returns None on invalid input.
    """
    s = re.sub(r"[\s\-]", "", isbn10 or "").upper()
    if len(s) != 10 or not is_valid_isbn10(s):
        return None
    core = "978" + s[:9]
    check = (10 - sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(core)) % 10) % 10
    return core + str(check)


def isbn13_to_10(isbn13: str) -> str | None:
    """Convert a 978-prefixed ISBN-13 back to its ISBN-10 form.

    Only 978-prefixed ISBN-13s have a 10-digit equivalent; 979-prefixed ones
    return None (they never had an ISBN-10).
    """
    s = re.sub(r"[\s\-]", "", isbn13 or "").upper()
    if len(s) != 13 or not s.isdigit() or not is_valid_isbn13(s):
        return None
    if not s.startswith("978"):
        return None
    core = s[3:12]
    check = sum((10 - i) * int(c) for i, c in enumerate(core)) % 11
    check_digit = "X" if (11 - check) % 11 == 10 else str((11 - check) % 11)
    return core + check_digit


def isbn_variants(isbn: str | None) -> list[str]:
    """Return the canonical ISBN plus its 10/13 alternate form, deduped.

    The 13-form is always listed first when present (metadata providers index
    it more reliably). Returns [] on invalid input.
    """
    canonical = normalize_isbn(isbn)
    if not canonical:
        return []
    if len(canonical) == 13:
        alt = isbn13_to_10(canonical)
        variants = [canonical] + ([alt] if alt else [])
    else:
        alt = isbn10_to_13(canonical)
        # 13-form leads — providers index it more reliably.
        variants = ([alt] if alt else []) + [canonical]
    # Dedupe preserving order.
    out: list[str] = []
    for v in variants:
        if v and v not in out:
            out.append(v)
    return out


def score_isbn(
    *,
    isbn: str | None,
    source: str = "unknown",
    agrees_with_ai: bool | None = None,
    agrees_with_embedded: bool | None = None,
    cover_matches_at_isbn: bool | None = None,
) -> tuple[float, list[str]]:
    """Return (confidence, reasons[]) for this ISBN.

    `source`: where we got the ISBN — one of the keys in _SOURCE_BASE.
    Boolean agreement signals: True/False/None (None = unknown).
    """
    reasons: list[str] = []
    if not isbn:
        return 0.0, ["no isbn"]

    canonical = normalize_isbn(isbn)
    if not canonical:
        return 0.0, ["invalid checksum or shape"]

    score = _SOURCE_BASE.get(source, _SOURCE_BASE["unknown"])
    reasons.append(f"source={source} base={score:.2f}")

    if agrees_with_ai is True:
        score += 0.20
        reasons.append("agrees with AI-extracted title/authors (+0.20)")
    elif agrees_with_ai is False:
        score -= 0.30
        reasons.append("disagrees with AI-extracted title/authors (-0.30)")

    if agrees_with_embedded is True:
        score += 0.10
        reasons.append("agrees with embedded metadata (+0.10)")
    elif agrees_with_embedded is False:
        score -= 0.15
        reasons.append("disagrees with embedded metadata (-0.15)")

    if cover_matches_at_isbn is True:
        score += 0.10
        reasons.append("local cover matches ISBN's canonical cover (+0.10)")
    elif cover_matches_at_isbn is False:
        score -= 0.10
        reasons.append("local cover differs from ISBN's canonical cover (-0.10)")

    score = max(0.0, min(1.0, score))
    return round(score, 3), reasons


SUSPECT_THRESHOLD = 0.70


def is_suspect(confidence: float) -> bool:
    return confidence < SUSPECT_THRESHOLD


def evidence_block(
    *,
    isbn: str | None,
    canonical: str | None,
    source: str,
    confidence: float,
    reasons: list[str],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Standard shape for evidence['isbn'] in the scoreboard."""
    block: dict[str, Any] = {
        "raw": isbn,
        "canonical": canonical,
        "source": source,
        "confidence": confidence,
        "reasons": reasons,
        "suspect": is_suspect(confidence),
    }
    if extra:
        block.update(extra)
    return block
