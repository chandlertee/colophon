"""Cheap, dependency-light integrity checks for ebook files.

A high metadata-confidence score says we know WHICH book a record is; it says
nothing about whether the file actually opens. This module answers the second
question with fast structural checks (magic bytes, minimum size, container
sanity) — no full parse, no Calibre shell-out — so the worker can flag
truncated / corrupt / placeholder files that would otherwise sail through at
high confidence.

Deliberately conservative: a format we don't know how to validate passes on
"non-empty and not absurdly small" alone, so we never flag a file we can't
actually judge.
"""
from __future__ import annotations

import zipfile
from pathlib import Path

# A real ebook is essentially never smaller than this. Below it, the file is a
# stub, a truncated copy, or a placeholder. (The bug that motivated this module
# left 4 KB single-block truncations behind.)
MIN_BYTES = 8192

# Formats that are really ZIP containers under the hood.
ZIP_FORMATS = {".epub", ".azw3", ".cbz", ".docx", ".zip"}


def check_format_integrity(path: Path) -> tuple[bool, str]:
    """Return ``(ok, reason)`` for a single ebook file.

    ``ok=True`` means the file passes basic structural checks for its type;
    ``reason`` is empty on success and a one-line explanation on failure.
    """
    try:
        size = path.stat().st_size
    except OSError as e:
        return False, f"unreadable: {e}"

    if size == 0:
        return False, "empty file (0 bytes)"
    if size < MIN_BYTES:
        return False, f"suspiciously small ({size:,} bytes) — likely truncated or a placeholder"

    ext = path.suffix.lower()
    try:
        with path.open("rb") as f:
            head = f.read(8)
    except OSError as e:
        return False, f"unreadable: {e}"

    if ext == ".pdf":
        if not head.startswith(b"%PDF"):
            return False, "missing %PDF header — not a real PDF"
        # A complete PDF ends with an %%EOF trailer; truncated ones lose it.
        try:
            with path.open("rb") as f:
                f.seek(max(0, size - 2048))
                tail = f.read()
        except OSError as e:
            return False, f"unreadable tail: {e}"
        if b"%%EOF" not in tail:
            return False, "no %%EOF trailer — PDF is truncated/incomplete"
        return True, ""

    if ext in ZIP_FORMATS:
        if not head.startswith(b"PK\x03\x04"):
            return False, f"missing ZIP signature — not a valid {ext.lstrip('.')} container"
        try:
            with zipfile.ZipFile(path) as z:
                bad = z.testzip()
            if bad is not None:
                return False, f"corrupt entry in container: {bad}"
        except zipfile.BadZipFile as e:
            return False, f"bad zip container: {e}"
        return True, ""

    if ext in (".mobi", ".azw", ".prc"):
        # PalmDB header carries the type+creator at offset 60 (e.g. "BOOKMOBI").
        try:
            with path.open("rb") as f:
                f.seek(60)
                marker = f.read(8)
        except OSError as e:
            return False, f"unreadable: {e}"
        if b"BOOK" not in marker and b"TPZ" not in marker:
            return False, "missing MOBI/PalmDB signature"
        return True, ""

    # Unknown / unvalidated format — size + non-empty is the most we assert.
    return True, ""
