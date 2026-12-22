"""Tests for the worker's image-collection + archive-hint helpers.

These use real .cbz fixtures (small synthetic ones) and exercise the
integration with `lib/images.py` end-to-end — no mocking of the image
extraction layer.
"""
from __future__ import annotations

import io
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from cleanup import worker  # noqa: E402
from cleanup.lib.library import BookRecord  # noqa: E402


# ----- fixtures -----

def _png_bytes(color=(20, 100, 200)) -> bytes:
    from PIL import Image

    im = Image.new("RGB", (400, 600), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _jpeg_bytes(color=(200, 50, 50)) -> bytes:
    from PIL import Image

    im = Image.new("RGB", (300, 450), color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


@dataclass
class _FakeBook:
    """A BookRecord-shaped object for the helpers. We don't use a real
    BookRecord because list_books() reads from a metadata.db, and these
    helpers only touch the on-disk side."""
    book_id: int
    title: str
    authors: list[str]
    path: str
    has_cover: bool
    formats: list[str]
    isbn: str | None = None
    publisher: str | None = None
    languages: list = None
    tags: list = None
    series: str | None = None
    series_index: float | None = None

    def bind_library(self, library):  # match BookRecord interface
        pass


@pytest.fixture(autouse=True)
def _clear_caches():
    """Each test starts with empty worker caches."""
    worker._TEXT_CACHE.clear()
    worker._IMAGES_CACHE.clear()
    yield


def _make_book_dir(
    library: Path,
    book_id: int,
    title: str,
    *,
    formats: dict[str, bytes],   # {"cbz": ..., "pdf": ..., etc}
    has_cover: bool = True,
    archive_root_dir: str | None = None,
) -> _FakeBook:
    """Create a fake Calibre-shaped book directory on disk."""
    rel = f"Test Author/{title} ({book_id})"
    book_dir = library / rel
    book_dir.mkdir(parents=True, exist_ok=True)

    if has_cover:
        (book_dir / "cover.jpg").write_bytes(_jpeg_bytes())

    formats_list: list[str] = []
    for ext, payload in formats.items():
        if ext.lower() == "cbz" and archive_root_dir is not None:
            # Wrap the payload as a real .cbz containing N images under a root dir.
            cbz = io.BytesIO()
            with zipfile.ZipFile(cbz, "w") as z:
                # Empty top-level dir entry — real archives have this.
                z.writestr(f"{archive_root_dir}/", "")
                for i in range(1, 4):
                    z.writestr(f"{archive_root_dir}/page-{i:03d}.jpg", _jpeg_bytes())
            (book_dir / f"book.{ext.lower()}").write_bytes(cbz.getvalue())
        else:
            (book_dir / f"book.{ext.lower()}").write_bytes(payload)
        formats_list.append(ext.upper())

    return _FakeBook(
        book_id=book_id, title=title, authors=["Test Author"],
        path=rel, has_cover=has_cover, formats=formats_list,
        languages=[], tags=[],
    )


# ----- _collect_images -----

def test_collect_images_returns_cover_only_when_want_pages_false(tmp_path):
    book = _make_book_dir(tmp_path, 1, "Book", formats={"epub": b"FAKE"})
    images = worker._collect_images(tmp_path, book, want_pages=False)
    assert len(images) == 1  # just the cover
    assert images[0].startswith(b"\xff\xd8")  # JPEG magic


def test_collect_images_returns_empty_when_no_cover_and_no_pages_wanted(tmp_path):
    book = _make_book_dir(tmp_path, 1, "Book", formats={"epub": b"FAKE"}, has_cover=False)
    images = worker._collect_images(tmp_path, book, want_pages=False)
    assert images == []


def test_collect_images_includes_cover_and_archive_pages(tmp_path):
    book = _make_book_dir(
        tmp_path, 1, "Comic",
        formats={"cbz": b""},
        archive_root_dir="Real Title (Publisher)",
    )
    images = worker._collect_images(tmp_path, book, want_pages=True)
    # Cover + 2 archive pages (n=2 in worker's call), capped at 3.
    assert len(images) == 3
    assert all(img.startswith(b"\xff\xd8") for img in images)


def test_collect_images_hard_caps_at_three(tmp_path):
    """Even if cover + many pages were available, we ship at most 3."""
    book = _make_book_dir(
        tmp_path, 1, "Book",
        formats={"cbz": b""},
        archive_root_dir="x",
    )
    images = worker._collect_images(tmp_path, book, want_pages=True)
    assert len(images) <= 3


def test_collect_images_is_cached(tmp_path):
    """Re-running passes shouldn't re-extract images for the same book."""
    book = _make_book_dir(tmp_path, 42, "Book", formats={"epub": b"FAKE"})
    a = worker._collect_images(tmp_path, book, want_pages=False)
    # Mutate the file system — second call should NOT see this.
    (tmp_path / "Test Author/Book (42)/cover.jpg").unlink()
    b = worker._collect_images(tmp_path, book, want_pages=False)
    assert a == b  # cache hit returns the same list


def test_collect_images_handles_missing_cover_gracefully(tmp_path):
    """has_cover=True but cover.jpg actually missing → no crash, no fake bytes."""
    book = _make_book_dir(tmp_path, 1, "Book", formats={"epub": b"FAKE"})
    (tmp_path / "Test Author/Book (1)/cover.jpg").unlink()
    images = worker._collect_images(tmp_path, book, want_pages=False)
    assert images == []


def test_collect_images_skips_pdf_when_text_present(tmp_path):
    """want_pages=False = the text path was usable, no need to render PDF pages."""
    book = _make_book_dir(tmp_path, 1, "Book", formats={"pdf": b"%PDF-1.4 minimal"})
    images = worker._collect_images(tmp_path, book, want_pages=False)
    # Only cover, no rendered PDF pages.
    assert len(images) == 1


# ----- _archive_hint -----

def test_archive_hint_returns_cleaned_internal_dir(tmp_path):
    book = _make_book_dir(
        tmp_path, 1, "STORED-TITLE",
        formats={"cbz": b""},
        archive_root_dir="Real Title - Subtitle (Publisher Co)",
    )
    hint = worker._archive_hint(tmp_path, book)
    assert hint == "Real Title - Subtitle (Publisher Co)"


def test_archive_hint_strips_release_group_tags(tmp_path):
    book = _make_book_dir(
        tmp_path, 1, "STORED",
        formats={"cbz": b""},
        archive_root_dir="AVENGERS - ASSEMBLED (2007) (Digital) (Empire-DCP)",
    )
    hint = worker._archive_hint(tmp_path, book)
    assert "Empire-DCP" not in hint
    assert "Digital" not in hint
    assert "AVENGERS - ASSEMBLED" in hint


def test_archive_hint_falls_back_to_filename_when_no_root_dir(tmp_path):
    """A flat .cbz (no shared root) → use the on-disk filename instead."""
    rel = "Test Author/Book (1)"
    book_dir = tmp_path / rel
    book_dir.mkdir(parents=True)
    cbz = io.BytesIO()
    with zipfile.ZipFile(cbz, "w") as z:
        # No common parent.
        z.writestr("page-001.jpg", _jpeg_bytes())
        z.writestr("page-002.jpg", _jpeg_bytes())
    (book_dir / "flat-archive.cbz").write_bytes(cbz.getvalue())

    book = _FakeBook(
        book_id=1, title="Book", authors=["x"], path=rel,
        has_cover=False, formats=["CBZ"], languages=[], tags=[],
    )
    hint = worker._archive_hint(tmp_path, book)
    assert hint == "flat-archive.cbz"


def test_archive_hint_returns_filename_for_epub(tmp_path):
    """Non-archive formats fall through to the disk filename."""
    book = _make_book_dir(tmp_path, 1, "Book", formats={"epub": b"PK\x03\x04"})
    hint = worker._archive_hint(tmp_path, book)
    assert hint == "book.epub"


def test_archive_hint_none_when_book_has_no_files(tmp_path):
    rel = "Test Author/Book (1)"
    (tmp_path / rel).mkdir(parents=True)
    book = _FakeBook(
        book_id=1, title="Book", authors=["x"], path=rel,
        has_cover=False, formats=[], languages=[], tags=[],
    )
    hint = worker._archive_hint(tmp_path, book)
    assert hint is None
