"""Categorize: BISAC subject codes + free-form tags.

The model picks codes from the bundled BISAC subset (~140 codes). We
validate that returned codes exist in the subset and drop hallucinated
ones; trust our own labels rather than whatever the model emits.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from cleanup.lib.ai.models import BISACCode, CategorizeResult
from cleanup.lib.ai.prompts import render

_BISAC_PATH = Path(__file__).parent / "bisac_subjects.json"


@lru_cache(maxsize=1)
def _bisac_codes() -> dict[str, str]:
    raw = json.loads(_BISAC_PATH.read_text(encoding="utf-8"))
    return raw["codes"]


def _format_bisac_for_prompt() -> str:
    return "\n".join(f"  {code} — {label}" for code, label in _bisac_codes().items())


def _filter_to_valid(returned: list[BISACCode]) -> list[BISACCode]:
    valid = _bisac_codes()
    out: list[BISACCode] = []
    for entry in returned:
        if entry.code in valid:
            entry.label = valid[entry.code]
            out.append(entry)
    return out


def categorize(
    client,
    *,
    title: str,
    authors: list[str],
    blurb: str | None = None,
    sample_text: str = "",
    isbn: str | None = None,
) -> dict:
    prompt = render(
        "categorize",
        title=title,
        authors=", ".join(authors) if authors else "(none)",
        isbn=isbn or "(none)",
        blurb=(blurb or "(none)")[:1500],
        sample=(sample_text or "(none)")[:3000],
        bisac_codes=_format_bisac_for_prompt(),
    )
    data = client.structured(
        prompt,
        CategorizeResult.model_json_schema(),
        options={"temperature": 0.0, "num_ctx": 8192},
    )
    result = CategorizeResult.model_validate(data)

    result.bisac = _filter_to_valid(result.bisac)
    seen: set[str] = set()
    tags_clean: list[str] = []
    for t in result.tags:
        t = t.strip().lower().lstrip("#")
        if t and t not in seen:
            seen.add(t)
            tags_clean.append(t)
    result.tags = tags_clean[:10]

    return result.model_dump(mode="json")
