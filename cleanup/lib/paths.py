"""Per-library path resolution for cleanup scripts.

Calibre supports multiple libraries; each cleanup script accepts --library
pointing at one of them. We derive a slug from the library's directory name
and route per-library outputs (reports, backups) into subdirectories named
after that slug. The ISBN metadata cache stays shared across libraries —
canonical metadata for an ISBN is the same regardless of which library
asked, so any cache hit is a real saving.

Layout:
  cleanup/
    reports/<slug>/...           ← per-library, one folder per library
    backups/<slug>/...           ← per-library, includes baseline + snapshots
    cache/isbn_metadata.json     ← shared across all libraries
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


def library_slug(library_path: Path) -> str:
    """Filesystem-safe slug from a library path.

    Uses the last directory name, lowercased, with non-alphanumeric runs
    collapsed to '-'. Falls back to 'library' on weird inputs.

    Examples:
        '/path/to/Calibre Library'   -> 'calibre-library'
        '/Users/me/Calibre Library Tech'     -> 'calibre-library-tech'
        '/Volumes/Disk/My Books'             -> 'my-books'
    """
    library_path = Path(library_path)
    name = library_path.name or library_path.parent.name
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "library"


@dataclass
class LibraryPaths:
    """Resolved on-disk locations for a given Calibre library."""

    slug: str
    library: Path
    reports_dir: Path
    backup_dir: Path
    staging_dir: Path  # regenerable, per-library scratch for proposals (covers etc.)
    cache_path: Path  # shared across all libraries (ISBN-keyed)

    def report(self, name: str) -> Path:
        """Path to a named report file under this library's reports dir."""
        return self.reports_dir / name

    def staging(self, *parts: str) -> Path:
        """Path under this library's staging dir (created on first write)."""
        p = self.staging_dir
        for part in parts:
            p = p / part
        return p


def get_paths(library_path: Path, cleanup_root: Path = Path("cleanup")) -> LibraryPaths:
    """Resolve all per-library output paths for `library_path`.

    Does not create the directories — that happens lazily when the scripts
    write into them (safe_write_context handles backups; report writes
    handle their own mkdir).
    """
    library_path = Path(library_path)
    slug = library_slug(library_path)
    return LibraryPaths(
        slug=slug,
        library=library_path,
        reports_dir=cleanup_root / "reports" / slug,
        backup_dir=cleanup_root / "backups" / slug,
        staging_dir=cleanup_root / "staging" / slug,
        cache_path=cleanup_root / "cache" / "isbn_metadata.json",
    )
