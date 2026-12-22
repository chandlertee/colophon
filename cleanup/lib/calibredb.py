"""Thin subprocess wrapper around the `calibredb` CLI.

We use calibredb (not direct SQL) for writes because Calibre maintains
derived state — `author_sort`, the `books.sort` column, full-text search
caches — that has to stay consistent with the primary fields. calibredb
handles all of that for us.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


CANDIDATE_PATHS = [
    "/Applications/calibre.app/Contents/MacOS/calibredb",
    "/opt/homebrew/bin/calibredb",
    "/usr/local/bin/calibredb",
]


def find_calibredb() -> str:
    """Locate the `calibredb` binary. Raises FileNotFoundError if not found."""
    onpath = shutil.which("calibredb")
    if onpath:
        return onpath
    for candidate in CANDIDATE_PATHS:
        if Path(candidate).exists():
            return candidate
    raise FileNotFoundError(
        "calibredb not found in PATH or standard macOS locations. "
        "Install Calibre.app from calibre-ebook.com or `brew install --cask calibre`."
    )


class CalibreDB:
    """Wrapper bound to a specific Calibre library path."""

    def __init__(self, library_path: Path, calibredb_bin: str | None = None):
        self.library_path = Path(library_path)
        self.bin = calibredb_bin or find_calibredb()

    def _run(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess:
        cmd = [self.bin, "--with-library", str(self.library_path), *args]
        return subprocess.run(cmd, check=check, capture_output=True, text=True)

    def set_metadata(self, book_id: int, fields: dict[str, str]) -> subprocess.CompletedProcess:
        """Set one or more metadata fields in a single calibredb call.

        `fields` is {field_name: value}, e.g. {"title": "...", "pubdate": "2016-01-01"}.
        """
        if not fields:
            raise ValueError("fields dict must contain at least one entry")
        args = ["set_metadata", str(book_id)]
        for k, v in fields.items():
            args.extend(["-f", f"{k}:{v}"])
        return self._run(args)

    def set_authors(self, book_id: int, authors: list[str]) -> subprocess.CompletedProcess:
        """Replace the authors for a book with the given list.

        Multiple authors are joined with ' & ' per Calibre's CLI convention.
        Raises subprocess.CalledProcessError on failure (with stderr captured).
        """
        cleaned = [a.strip() for a in authors if a.strip()]
        if not cleaned:
            raise ValueError("authors list must contain at least one non-empty name")
        return self.set_metadata(book_id, {"authors": " & ".join(cleaned)})

    def add_format(
        self, book_id: int, ebook_file: Path, replace: bool = True
    ) -> subprocess.CompletedProcess:
        """Attach an ebook file to an existing book record.

        If `replace=False` and the format already exists on the record,
        calibredb leaves the existing file alone. We use that to preserve
        the larger of two same-format duplicates when merging clusters.
        """
        args = ["add_format"]
        if not replace:
            args.append("--dont-replace")
        args.extend([str(book_id), str(ebook_file)])
        return self._run(args)

    def remove(self, book_ids: list[int]) -> subprocess.CompletedProcess:
        """Remove one or more books from the library.

        Calibre's `remove` deletes the record AND the on-disk files for it
        — there is no soft-delete flag in the CLI. Caller is responsible
        for moving any files worth keeping to the survivor first.
        """
        if not book_ids:
            raise ValueError("book_ids must contain at least one id")
        return self._run(["remove", ",".join(str(i) for i in book_ids)])
