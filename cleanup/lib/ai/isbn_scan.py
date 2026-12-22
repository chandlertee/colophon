"""Copyright-page ISBN scan — vision-only OCR of the ISBN off a page image.

The recovery path for scanned PDFs and comic indicia that have no text layer:
`extract.py`'s text scanner finds nothing, so there's no ISBN to fetch and
the book can never reach the high-value one-click apply queue. A targeted
vision pass that reads the ISBN straight off the copyright/indicia page fills
that gap, feeding the recovered ISBN into the normal fetch → score → apply
pipeline.
"""
from __future__ import annotations

import os
from typing import Any

from cleanup.lib.ai.models import ScannedISBN
from cleanup.lib.ai.prompts import render

MODEL_VISION = os.environ.get("NOETICA_MODEL_VISION", "qwen2.5vl:7b")


def scan_isbn(client, *, page_images: list[str]) -> dict[str, Any]:
    """Return a validated ScannedISBN dict from copyright-page images.

    `page_images` is a list of base64-encoded JPEGs. Raises the same client
    errors as other domain calls; the worker decides whether to skip or stop.
    """
    if not page_images:
        return ScannedISBN().model_dump(mode="json")
    prompt = render("scan_isbn")
    data = client.structured(
        prompt,
        ScannedISBN.model_json_schema(),
        model=MODEL_VISION,
        images=page_images,
        options={"temperature": 0.0, "num_ctx": 4096},
    )
    return ScannedISBN.model_validate(data).model_dump(mode="json")
