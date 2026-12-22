"""Title/author/ISBN extraction from first-page text or images.

Strategy: text first (cheap, accurate when there's a text layer); switch to
the vision model only when text is empty or obviously OCR garbage. Callers
can force vision by passing images and empty text.
"""
from __future__ import annotations

import os
import re
from typing import Any

from cleanup.lib.ai.models import ExtractedMetadata, ExtractionSource
from cleanup.lib.ai.prompts import render

MODEL_VISION = os.environ.get("NOETICA_MODEL_VISION", "qwen2.5vl:7b")


_COMMON_WORDS = {
    "the", "a", "an", "and", "or", "of", "in", "to", "for", "by",
    "on", "with", "from", "is", "was", "are", "be", "this", "that",
}


def _looks_like_real_text(text: str) -> bool:
    if not text or len(text.strip()) < 200:
        return False
    words = re.findall(r"[a-zA-Z]{2,}", text.lower())
    if len(words) < 30:
        return False
    common_hits = sum(1 for w in words[:500] if w in _COMMON_WORDS)
    return common_hits / min(500, len(words)) >= 0.05


def _format_authors(authors: list[str]) -> str:
    return ", ".join(authors) if authors else "(none)"


def extract_metadata(
    client,
    *,
    text: str = "",
    page_images: list[str] | None = None,
    filename_hint: str | None = None,
    embedded_title: str | None = None,
    embedded_authors: list[str] | None = None,
    embedded_isbn: str | None = None,
) -> dict[str, Any]:
    """Return a validated ExtractedMetadata dict.

    Errors raised by the underlying client (`AIServiceUnavailable`,
    `AISchemaError`, etc.) propagate — the worker decides whether to skip
    or fail.
    """
    page_images = page_images or []
    embedded_authors = embedded_authors or []
    use_vision = bool(page_images) and not _looks_like_real_text(text)

    if use_vision:
        prompt = render(
            "extract_metadata_vision",
            embedded_title=embedded_title or "(none)",
            embedded_authors=_format_authors(embedded_authors),
            embedded_isbn=embedded_isbn or "(none)",
            filename_hint=filename_hint or "(none)",
        )
        data = client.structured(
            prompt,
            ExtractedMetadata.model_json_schema(),
            model=MODEL_VISION,
            images=page_images,
            options={"temperature": 0.0, "num_ctx": 8192},
        )
    else:
        prompt = render(
            "extract_metadata",
            text=text or "(empty)",
            embedded_title=embedded_title or "(none)",
            embedded_authors=_format_authors(embedded_authors),
            embedded_isbn=embedded_isbn or "(none)",
            filename_hint=filename_hint or "(none)",
        )
        data = client.structured(
            prompt,
            ExtractedMetadata.model_json_schema(),
            options={"temperature": 0.0, "num_ctx": 8192},
        )

    result = ExtractedMetadata.model_validate(data)
    # Pin source ourselves — the model occasionally lies about it.
    result.source = ExtractionSource.vision if use_vision else ExtractionSource.text
    return result.model_dump(mode="json")
