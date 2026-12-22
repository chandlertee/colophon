"""Tests for cleanup/lib/paths.py — slug derivation + path resolution."""
from __future__ import annotations

from pathlib import Path

from lib.paths import get_paths, library_slug


class TestLibrarySlug:
    def test_simple_name(self):
        assert library_slug(Path("/Volumes/Disk/My Books")) == "my-books"

    def test_spaces_collapse_to_dash(self):
        assert (library_slug(Path("/path/to/Calibre Library"))
                == "calibre-library")

    def test_trailing_slash_uses_parent(self):
        # Path("/path/to/Calibre Library/").name is '' so we
        # fall through to parent.name.
        p = Path("/path/to/Calibre Library/")
        assert library_slug(p) == "calibre-library"

    def test_punctuation_collapses(self):
        assert library_slug(Path("/foo/A!B@C#D")) == "a-b-c-d"

    def test_all_punctuation_falls_back(self):
        assert library_slug(Path("/foo/!!!")) == "library"

    def test_unicode_strips_to_ascii_runs(self):
        # Non-alphanum (including unicode letters via [^a-z0-9]+) collapses.
        result = library_slug(Path("/foo/Café Reader"))
        # Result must be lowercase and slug-safe; exact form is flexible.
        assert "-" in result or result.isalnum()
        assert result == result.lower()


class TestGetPaths:
    def test_returns_per_library_directories(self, tmp_path: Path):
        lib = tmp_path / "Calibre Library"
        lib.mkdir()
        paths = get_paths(lib, cleanup_root=tmp_path / "cleanup")
        assert paths.slug == "calibre-library"
        assert paths.library == lib
        assert paths.reports_dir == tmp_path / "cleanup" / "reports" / "calibre-library"
        assert paths.backup_dir == tmp_path / "cleanup" / "backups" / "calibre-library"

    def test_report_method_joins_filename(self, tmp_path: Path):
        paths = get_paths(tmp_path / "Lib", cleanup_root=tmp_path / "c")
        assert (paths.report("fix_formats_report.csv")
                == paths.reports_dir / "fix_formats_report.csv")

    def test_does_not_create_directories(self, tmp_path: Path):
        # get_paths must be a pure resolution — directories should be
        # created lazily by callers that actually write.
        paths = get_paths(tmp_path / "Lib", cleanup_root=tmp_path / "c")
        assert not paths.reports_dir.exists()
        assert not paths.backup_dir.exists()

    def test_cache_path_is_shared_across_libraries(self, tmp_path: Path):
        # ISBN cache is library-independent (canonical metadata for
        # an ISBN doesn't depend on which library asked).
        a = get_paths(tmp_path / "LibA", cleanup_root=tmp_path / "c")
        b = get_paths(tmp_path / "LibB", cleanup_root=tmp_path / "c")
        assert a.cache_path == b.cache_path
