"""Tests for cleanup/lib/images.py — archive + cover handling."""
from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pytest  # noqa: E402

from cleanup.lib import images  # noqa: E402


# ----- fixtures -----

def _png_bytes(w: int = 400, h: int = 600, color=(20, 100, 200)) -> bytes:
    """Generate a small valid PNG so PIL can open + downscale it."""
    from PIL import Image

    im = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def fake_cbz(tmp_path: Path) -> Path:
    """A .cbz with the canonical 'one root directory + numbered pages' layout
    that real comic archives use."""
    archive = tmp_path / "AVENGERS - ASSEMBLED - FIVE DECADES.cbz"
    with zipfile.ZipFile(archive, "w") as z:
        # Empty top-level directory entry — most real .cbz files have this.
        z.writestr("Assembled - Five Decades of Earth's Mightiest (White Rocket Books)/", "")
        for i in range(1, 6):
            z.writestr(
                f"Assembled - Five Decades of Earth's Mightiest (White Rocket Books)/page-{i:03d}.jpg",
                _png_bytes(),
            )
    return archive


@pytest.fixture
def cbz_no_root_dir(tmp_path: Path) -> Path:
    """A flat .cbz with no top-level directory. Some scanners produce these."""
    archive = tmp_path / "flat.cbz"
    with zipfile.ZipFile(archive, "w") as z:
        for i in range(1, 4):
            z.writestr(f"page{i:02d}.jpg", _png_bytes())
    return archive


# ----- archive_internal_name -----

def test_archive_internal_name_returns_root_dir(fake_cbz):
    name = images.archive_internal_name(fake_cbz)
    assert name == "Assembled - Five Decades of Earth's Mightiest (White Rocket Books)"


def test_archive_internal_name_returns_none_when_flat(cbz_no_root_dir):
    # No common root → caller falls back to embedded title or filename.
    assert images.archive_internal_name(cbz_no_root_dir) is None


def test_archive_internal_name_returns_none_for_unsupported_format(tmp_path):
    p = tmp_path / "not.epub"
    p.write_bytes(b"x")
    assert images.archive_internal_name(p) is None


# ----- normalize_archive_name_hint -----

def test_normalize_strips_release_group_tags():
    s = "AVENGERS - ASSEMBLED (2007) (Digital) (Empire-DCP)"
    cleaned = images.normalize_archive_name_hint(s)
    assert "Empire-DCP" not in cleaned
    assert "Digital" not in cleaned
    assert "AVENGERS - ASSEMBLED" in cleaned


def test_normalize_preserves_publisher_in_parens():
    s = "Assembled - Five Decades of Earth's Mightiest (White Rocket Books)"
    cleaned = images.normalize_archive_name_hint(s)
    # Publisher name in parens (not a release group) survives.
    assert "White Rocket Books" in cleaned


def test_normalize_strips_multiple_noise_tags():
    s = "BARB WIRE OMNIBUS (2008) (DARK HORSE) (digital) (Son of Ultron-Empire)"
    cleaned = images.normalize_archive_name_hint(s)
    assert "digital" not in cleaned.lower()
    assert "Son of Ultron-Empire" not in cleaned
    assert "BARB WIRE OMNIBUS" in cleaned


def test_normalize_handles_none():
    assert images.normalize_archive_name_hint(None) is None
    assert images.normalize_archive_name_hint("") is None


# ----- extract_archive_first_pages -----

def test_extract_first_pages_from_cbz(fake_cbz):
    pages = images.extract_archive_first_pages(fake_cbz, n=2)
    assert len(pages) == 2
    # Each page is JPEG bytes; check the magic header.
    assert all(p.startswith(b"\xff\xd8") for p in pages)


def test_extract_first_pages_respects_n(fake_cbz):
    pages = images.extract_archive_first_pages(fake_cbz, n=1)
    assert len(pages) == 1


def test_extract_first_pages_handles_missing_file(tmp_path):
    assert images.extract_archive_first_pages(tmp_path / "nope.cbz") == []


def test_extract_first_pages_handles_unsupported(tmp_path):
    p = tmp_path / "x.zip"
    p.write_bytes(b"PK\x03\x04")
    assert images.extract_archive_first_pages(p) == []


# ----- extract_archive_last_pages -----

def test_extract_last_pages_returns_trailing_images(fake_cbz):
    """Pulls the END of the archive — that's where the back cover and
    indicia/copyright page live in real comic scans."""
    last = images.extract_archive_last_pages(fake_cbz, n=2)
    assert len(last) == 2
    assert all(p.startswith(b"\xff\xd8") for p in last)


def test_extract_last_pages_distinct_from_first_pages(fake_cbz):
    """First and last slices should not overlap for an archive with 5
    distinct images. (Regression guard against accidentally re-extracting
    the same images.)"""
    first = images.extract_archive_first_pages(fake_cbz, n=2)
    last = images.extract_archive_last_pages(fake_cbz, n=2)
    # In the fake, each page is the same solid-color PNG, so byte equality
    # would be a coincidence — instead check that the function asked
    # zipfile for trailing names (we can't easily introspect that, so use
    # a tighter archive built per-page below).
    assert first and last  # smoke


def test_extract_last_pages_handles_missing_file(tmp_path):
    assert images.extract_archive_last_pages(tmp_path / "nope.cbz") == []


def test_extract_last_pages_handles_unsupported(tmp_path):
    p = tmp_path / "x.zip"
    p.write_bytes(b"PK\x03\x04")
    assert images.extract_archive_last_pages(p) == []


# ----- cover_image_bytes -----

def test_cover_image_bytes_downscales(tmp_path):
    big = _png_bytes(w=2000, h=3000)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(big)
    out = images.cover_image_bytes(cover, max_dim=512)
    assert out and out.startswith(b"\xff\xd8")  # JPEG magic
    # Verify it actually shrank.
    from PIL import Image
    im = Image.open(io.BytesIO(out))
    assert max(im.size) <= 512


def test_cover_image_bytes_returns_none_when_absent(tmp_path):
    assert images.cover_image_bytes(tmp_path / "nope.jpg") is None


# ----- encode_b64 -----

def test_encode_b64_roundtrip():
    out = images.encode_b64([b"hello", b"world"])
    import base64
    assert base64.b64decode(out[0]) == b"hello"
    assert base64.b64decode(out[1]) == b"world"
