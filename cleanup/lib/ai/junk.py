"""Junk classifier: is this scoreboard row a real book or a scrape artifact?"""
from __future__ import annotations

from cleanup.lib.ai.models import ClassifyJunkResult
from cleanup.lib.ai.prompts import render


def classify_junk(
    client,
    *,
    title: str | None,
    authors: list[str],
    sample_text: str,
    filename_hint: str | None = None,
    has_cover: bool = True,
    has_isbn: bool = False,
) -> dict:
    prompt = render(
        "classify_junk",
        title=title or "(none)",
        authors=", ".join(authors) if authors else "(none)",
        filename=filename_hint or "(none)",
        has_cover="yes" if has_cover else "no",
        has_isbn="yes" if has_isbn else "no",
        sample=(sample_text or "(empty)")[:3000],
    )
    data = client.structured(
        prompt,
        ClassifyJunkResult.model_json_schema(),
        options={"temperature": 0.0, "num_ctx": 4096},
    )
    return ClassifyJunkResult.model_validate(data).model_dump(mode="json")
