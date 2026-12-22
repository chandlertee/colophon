"""Pydantic models + value coercers for AI book-metadata calls.

These were ported here from noetica when its `/v1/books/*` convenience layer
was retired. noetica is now domain-agnostic — it serves only generic
structured-output and embedding primitives. The books-domain prompts,
response schemas, and post-processing rules live in this package.

Field naming is snake_case. Validators run in `mode='before'` so they can
coerce the noisy output of local language models (stringified years, floats
where ints belong, comma-strings where lists belong, confidences outside
[0, 1]) without bouncing requests.
"""
from __future__ import annotations

import re
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, field_validator


_MIN_PLAUSIBLE_YEAR = 1500
_MAX_PLAUSIBLE_YEAR = 2200


def _coerce_year(v: Any) -> int | None:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        i = v
    elif isinstance(v, float):
        if not v.is_integer():
            return None
        i = int(v)
    elif isinstance(v, str):
        s = v.strip()
        if not s.isdigit() and not (s.startswith("-") and s[1:].isdigit()):
            m = re.fullmatch(r"\s*(\d{1,5})\s*", s)
            if not m:
                return None
            i = int(m.group(1))
        else:
            i = int(s)
    else:
        return None
    if i < _MIN_PLAUSIBLE_YEAR or i > _MAX_PLAUSIBLE_YEAR:
        return None
    return i


def _coerce_confidence(v: Any) -> float:
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        f = float(v)
    elif isinstance(v, str):
        s = v.strip().rstrip("%")
        try:
            f = float(s)
            if "%" in v:
                f /= 100.0
        except ValueError:
            return 0.0
    else:
        return 0.0
    return max(0.0, min(1.0, f))


def _coerce_authors(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        parts = [p.strip() for p in v.split(",")]
        return [p for p in parts if p]
    if isinstance(v, list):
        cleaned: list[str] = []
        for item in v:
            if item is None:
                continue
            if isinstance(item, str):
                t = item.strip()
                if t:
                    cleaned.append(t)
            else:
                cleaned.append(str(item))
        return cleaned
    return []


_BOILERPLATE_PATTERNS = (
    re.compile(r"\bCover\s*:.*\bIndicia\s*:", re.IGNORECASE),
    re.compile(r"^\s*Title\s*:\s*", re.IGNORECASE),
    re.compile(r"^\s*Cover\s*:\s*", re.IGNORECASE),
    re.compile(r"^\s*Page\s+\d+\s*:", re.IGNORECASE),
)

_TITLE_LEADING_NOISE = re.compile(r"^[\s\.\-\*•‣◦·⁃#>]+")


def _coerce_title(v: Any) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str):
        return None
    s = v.strip()
    if not s:
        return None
    if any(p.search(s) for p in _BOILERPLATE_PATTERNS):
        return None
    s = _TITLE_LEADING_NOISE.sub("", s).strip()
    if not s:
        return None
    if not any(ch.isalnum() for ch in s):
        return None
    return s


def _coerce_isbn(v: Any) -> str | None:
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        return None
    cleaned = re.sub(r"[\s\-]", "", v).upper()
    if re.fullmatch(r"\d{9,12}[\dX]?", cleaned):
        return v.strip()
    return None


# ----- shared -----

class Health(BaseModel):
    ok: bool
    ollama_reachable: bool
    models_present: dict[str, bool]
    detail: str | None = None


class ExtractionSource(str, Enum):
    text = "text"
    vision = "vision"


# ----- extract-metadata -----

class ExtractedMetadata(BaseModel):
    title: str | None = None
    authors: list[str] = Field(default_factory=list)
    isbn: str | None = None
    language: str | None = None
    publisher: str | None = None
    year: int | None = None
    confidence: float = 0.0
    evidence: str = ""
    source: ExtractionSource = ExtractionSource.text

    @field_validator("title", mode="before")
    @classmethod
    def _coerce_title_field(cls, v: Any) -> str | None:
        return _coerce_title(v)

    @field_validator("source", mode="before")
    @classmethod
    def _coerce_source_field(cls, v: Any) -> str:
        # The service overrides this after validation; just pass enum guard.
        if v in (None, "", "null"):
            return "text"
        if isinstance(v, str) and v not in ("text", "vision"):
            return "text"
        return v

    @field_validator("year", mode="before")
    @classmethod
    def _coerce_year_field(cls, v: Any) -> int | None:
        return _coerce_year(v)

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_confidence_field(cls, v: Any) -> float:
        return _coerce_confidence(v)

    @field_validator("authors", mode="before")
    @classmethod
    def _coerce_authors_field(cls, v: Any) -> list[str]:
        return _coerce_authors(v)

    @field_validator("isbn", mode="before")
    @classmethod
    def _coerce_isbn_field(cls, v: Any) -> str | None:
        return _coerce_isbn(v)


# ----- scan-isbn (copyright-page vision) -----

class ScannedISBN(BaseModel):
    """ISBNs read off a copyright / indicia page image by the vision model.

    Pure OCR-style extraction: the model is asked ONLY to transcribe digit
    runs it can literally see next to an ISBN label, never to recall a book's
    ISBN from memory. Checksum validation happens downstream in isbn.py.
    """
    isbns: list[str] = Field(default_factory=list)
    confidence: float = 0.0
    evidence: str = ""

    @field_validator("isbns", mode="before")
    @classmethod
    def _coerce_isbns(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            v = [v]
        out: list[str] = []
        for item in v if isinstance(v, list) else []:
            coerced = _coerce_isbn(item) if item is not None else None
            if coerced:
                out.append(coerced)
        return out

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_confidence_field(cls, v: Any) -> float:
        return _coerce_confidence(v)


# ----- confirm-duplicate -----

class BookFingerprint(BaseModel):
    id: int | str | None = None
    title: str | None = None
    authors: list[str] = Field(default_factory=list)
    isbn: str | None = None
    publisher: str | None = None
    year: int | None = None
    language: str | None = None
    page_count: int | None = None
    file_format: str | None = None
    file_size_bytes: int | None = None
    sample_text: str = ""

    @field_validator("sample_text")
    @classmethod
    def _trim_sample(cls, v: str) -> str:
        return v[:8_000]


class DuplicateRelationship(str, Enum):
    identical = "identical"
    same_work_different_edition = "same-work-different-edition"
    same_work_different_translation = "same-work-different-translation"
    different_works = "different-works"
    unsure = "unsure"


class TripleConfirmResult(BaseModel):
    is_duplicate: bool
    confidence: float = Field(ge=0.0, le=1.0)
    relationship: DuplicateRelationship
    reasonings: list[str]
    differences: list[str] = Field(default_factory=list)
    agreed: bool


# Internal per-prompt schemas (not part of the public surface but used by
# duplicates.py to validate each individual call's output).

class IdentityResp(BaseModel):
    same_work: bool
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str = ""

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_conf(cls, v: Any) -> float:
        return _coerce_confidence(v)


class DifferencesResp(BaseModel):
    differences: list[str] = Field(default_factory=list)
    any_substantive: bool = False


class RelationshipResp(BaseModel):
    relationship: DuplicateRelationship
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str = ""

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_conf(cls, v: Any) -> float:
        return _coerce_confidence(v)


# ----- classify-junk -----

class JunkVerdict(str, Enum):
    book = "book"
    junk = "junk"
    uncertain = "uncertain"


class ClassifyJunkResult(BaseModel):
    verdict: JunkVerdict
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_conf(cls, v: Any) -> float:
        return _coerce_confidence(v)


# ----- categorize -----

class BISACCode(BaseModel):
    code: str
    label: str
    confidence: float = Field(ge=0.0, le=1.0)

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_conf(cls, v: Any) -> float:
        return _coerce_confidence(v)


class CategorizeResult(BaseModel):
    bisac: list[BISACCode] = Field(default_factory=list, max_length=5)
    tags: list[str] = Field(default_factory=list, max_length=10)
