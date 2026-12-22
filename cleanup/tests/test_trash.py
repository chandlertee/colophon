"""Tests for cleanup/lib/trash.py — directory moves and the new
multi-file move that lands one manifest row per book.
"""
from __future__ import annotations

import csv
from pathlib import Path

import pytest

from lib.trash import Trash, MANIFEST_COLUMNS


@pytest.fixture
def trash(tmp_path: Path) -> Trash:
    """A Trash bound to a fake library under tmp_path."""
    library = tmp_path / "library"
    library.mkdir()
    return Trash(library)


def _read_manifest(trash: Trash) -> list[dict]:
    """Return manifest rows as dicts (header preserved)."""
    if not trash.manifest_path.exists():
        return []
    with trash.manifest_path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


class TestMoveBookDir:
    def test_moves_directory_into_trash(self, trash: Trash, tmp_path: Path):
        book_dir = trash.library / "Author Name" / "Book Title (42)"
        book_dir.mkdir(parents=True)
        (book_dir / "file.epub").write_bytes(b"x" * 100)

        dest = trash.move_book_dir(
            book_dir, book_id=42, title="Book Title",
            script="test", reason="testing",
        )
        assert dest is not None
        assert dest.exists()
        assert (dest / "file.epub").exists()
        assert not book_dir.exists()

    def test_returns_none_for_missing_source(self, trash: Trash):
        result = trash.move_book_dir(
            trash.library / "missing", book_id=99, title="x",
            script="test",
        )
        assert result is None

    def test_writes_one_manifest_row(self, trash: Trash):
        book_dir = trash.library / "x" / "Book (1)"
        book_dir.mkdir(parents=True)
        (book_dir / "a.epub").write_bytes(b"hello")

        trash.move_book_dir(book_dir, 1, "Book", "fix_dups", "merged")

        rows = _read_manifest(trash)
        assert len(rows) == 1
        row = rows[0]
        assert row["book_id"] == "1"
        assert row["script"] == "fix_dups"
        assert row["reason"] == "merged"
        assert row["title"] == "Book"
        # size_bytes is the directory recursive size
        assert int(row["size_bytes"]) >= 5

    def test_collision_appends_suffix(self, trash: Trash):
        # Two moves that would land on the same slug.
        for i in range(2):
            book = trash.library / f"src_{i}" / "Book (1)"
            book.mkdir(parents=True)
            (book / "f.epub").write_bytes(b"x")
            trash.move_book_dir(book, 1, "Book", "test")

        # Two distinct destination subdirs should now exist under root.
        children = sorted([p.name for p in trash.root.iterdir()
                           if p.is_dir()])
        assert len(children) == 2
        # Suffix collision logic appends '.1', '.2', ...
        assert any(c.endswith(".1") for c in children) or len(set(children)) == 2


class TestMoveFiles:
    def test_moves_multiple_files_into_one_dir(self, trash: Trash):
        book_dir = trash.library / "X" / "Y (5)"
        book_dir.mkdir(parents=True)
        mobi = book_dir / "Y.mobi"; mobi.write_bytes(b"M" * 200)
        azw3 = book_dir / "Y.azw3"; azw3.write_bytes(b"A" * 300)

        dest_dir, moved = trash.move_files(
            [mobi, azw3], book_id=5, title="Y",
            script="fix_formats", reason="prune MOBI,AZW3 (kept EPUB)",
        )
        assert dest_dir is not None
        assert len(moved) == 2
        assert (dest_dir / "Y.mobi").exists()
        assert (dest_dir / "Y.azw3").exists()
        # Source files are gone.
        assert not mobi.exists()
        assert not azw3.exists()

    def test_manifest_has_one_row_per_book_not_per_file(self, trash: Trash):
        """Regression: PR #8 wrote one row per file. PR 5 collapses to
        one row per move event."""
        book_dir = trash.library / "X" / "Y (5)"
        book_dir.mkdir(parents=True)
        for name, bytes_ in (("Y.mobi", b"M" * 100), ("Y.azw3", b"A" * 50)):
            (book_dir / name).write_bytes(bytes_)

        trash.move_files(
            [book_dir / "Y.mobi", book_dir / "Y.azw3"],
            book_id=5, title="Y",
            script="fix_formats", reason="prune MOBI,AZW3",
        )

        rows = _read_manifest(trash)
        assert len(rows) == 1, f"expected one row, got {len(rows)}: {rows}"
        row = rows[0]
        assert row["book_id"] == "5"
        # Total size is the SUM of all moved files.
        assert int(row["size_bytes"]) == 150
        # trash_path is the per-book trash dir, not an individual file.
        assert Path(row["trash_path"]).is_dir()

    def test_skips_missing_sources(self, trash: Trash):
        book_dir = trash.library / "X" / "Y (5)"
        book_dir.mkdir(parents=True)
        real = book_dir / "real.mobi"; real.write_bytes(b"x")
        ghost = book_dir / "ghost.mobi"  # never created

        dest_dir, moved = trash.move_files(
            [real, ghost], book_id=5, title="Y",
            script="test", reason="",
        )
        assert dest_dir is not None
        assert len(moved) == 1
        assert moved[0].name == "real.mobi"

    def test_no_sources_returns_none(self, trash: Trash):
        result, moved = trash.move_files(
            [trash.library / "nonexistent.mobi"],
            book_id=1, title="x", script="test",
        )
        assert result is None
        assert moved == []
        # No manifest written for a no-op.
        assert not trash.manifest_path.exists()


class TestStats:
    def test_empty_trash_stats(self, trash: Trash):
        stats = trash.stats()
        assert stats["entries_total"] == 0
        assert stats["total_bytes"] == 0
        assert stats["exists"] is False

    def test_stats_after_moves(self, trash: Trash):
        book_dir = trash.library / "X" / "B (1)"
        book_dir.mkdir(parents=True)
        (book_dir / "f.epub").write_bytes(b"x" * 100)
        trash.move_book_dir(book_dir, 1, "B", "test")

        stats = trash.stats()
        assert stats["entries_total"] == 1
        assert stats["entries_present_on_disk"] == 1
        assert stats["total_bytes"] >= 100
        assert "test" in stats["by_script"]
