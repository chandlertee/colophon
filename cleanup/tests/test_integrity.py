"""Tests for cleanup/lib/integrity.py — ebook file structural checks."""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from cleanup.lib.integrity import check_format_integrity, MIN_BYTES  # noqa: E402


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def test_empty_file_is_broken(tmp_path):
    ok, reason = check_format_integrity(_write(tmp_path / "a.pdf", b""))
    assert not ok and "empty" in reason


def test_tiny_truncated_pdf_is_broken(tmp_path):
    # A 4 KB stub with a valid header but no body — the exact bug shape.
    ok, reason = check_format_integrity(_write(tmp_path / "a.pdf", b"%PDF-1.4\n" + b"\0" * 4000))
    assert not ok
    assert "truncated" in reason or "small" in reason


def test_pdf_without_eof_trailer_is_broken(tmp_path):
    # Big enough to pass the size gate, valid header, but no %%EOF trailer.
    data = b"%PDF-1.4\n" + b"x" * (MIN_BYTES + 100)
    ok, reason = check_format_integrity(_write(tmp_path / "a.pdf", data))
    assert not ok and "%%EOF" in reason


def test_complete_pdf_passes(tmp_path):
    data = b"%PDF-1.4\n" + b"x" * (MIN_BYTES + 100) + b"\n%%EOF\n"
    ok, reason = check_format_integrity(_write(tmp_path / "a.pdf", data))
    assert ok and reason == ""


def test_non_pdf_bytes_with_pdf_extension_is_broken(tmp_path):
    data = b"NOTAPDF" + b"x" * (MIN_BYTES + 100)
    ok, reason = check_format_integrity(_write(tmp_path / "a.pdf", data))
    assert not ok and "%PDF" in reason


def test_valid_epub_zip_passes(tmp_path):
    p = tmp_path / "book.epub"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("content.opf", "x" * (MIN_BYTES + 100))
    ok, reason = check_format_integrity(p)
    assert ok and reason == ""


def test_truncated_epub_is_broken(tmp_path):
    # Valid zip bytes then chopped — fails the ZIP signature/size or container check.
    p = tmp_path / "book.epub"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("content.opf", "x" * (MIN_BYTES + 500))
    raw = p.read_bytes()
    _write(p, raw[: len(raw) // 2])  # chop the central directory off the end
    ok, reason = check_format_integrity(p)
    assert not ok


def test_unknown_format_passes_on_size(tmp_path):
    # We don't know how to validate .xyz, so size+nonempty is enough.
    ok, reason = check_format_integrity(_write(tmp_path / "a.xyz", b"z" * (MIN_BYTES + 1)))
    assert ok and reason == ""
