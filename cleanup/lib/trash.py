"""Recoverable trash for cleanup-pipeline scripts.

Scripts that would otherwise delete book files (fix_duplicates and
fix_binary_duplicates merge "losers" into a survivor) instead route
the loser's whole book directory through this module. Files end up at
`<library>/.cleanup-trash/<timestamp>-<book_id>-<title-slug>/` — same
filesystem as the library so moves are atomic and fast.

A `manifest.csv` at the trash root records every move so you can audit
what got trashed when, and from which script. Reviewing the trash and
deleting it is a manual step (or via the serve.py dashboard's trash card).

Layout:
    <library>/.cleanup-trash/
        manifest.csv                                          ← append-only log
        20260518-121308-2746-dont-f-cking-panic-the-shit/    ← one per move
            Don't F_cking Panic_ ... .epub
            cover.jpg
            metadata.opf

The leading dot keeps Calibre from picking up the trash dir as part of
the library on its next scan.
"""
from __future__ import annotations

import csv
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


TRASH_DIRNAME = ".cleanup-trash"
MANIFEST_NAME = "manifest.csv"
MANIFEST_COLUMNS = [
    "timestamp", "script", "reason", "book_id",
    "title", "source_path", "trash_path", "size_bytes",
]


def _slug(title: str, max_len: int = 40) -> str:
    """Filesystem-safe slug from a book title."""
    if not title:
        return "untitled"
    s = re.sub(r"[^\w\s-]", "", title).strip()
    s = re.sub(r"\s+", "-", s)[:max_len].strip("-").lower()
    return s or "untitled"


def _dir_size(path: Path) -> int:
    """Total bytes of all files under `path`. Best-effort."""
    total = 0
    try:
        for p in path.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    continue
    except OSError:
        pass
    return total


@dataclass
class TrashEntry:
    """One row from the manifest, surfaced for the trash-management UI."""
    timestamp: str
    script: str
    reason: str
    book_id: int
    title: str
    source_path: str
    trash_path: str
    size_bytes: int

    @property
    def trash_path_obj(self) -> Path:
        return Path(self.trash_path)

    @property
    def exists(self) -> bool:
        return self.trash_path_obj.exists()


class Trash:
    """Recoverable trash bound to a specific Calibre library.

    Same filesystem as the library so moves are O(1). Records every move
    to manifest.csv with full context.
    """

    def __init__(self, library_path: Path, dir_name: str = TRASH_DIRNAME):
        self.library = Path(library_path)
        self.root = self.library / dir_name
        self.manifest_path = self.root / MANIFEST_NAME

    # ---- writes ----
    def _ensure_init(self) -> None:
        if self.root.exists():
            return
        self.root.mkdir(parents=True, exist_ok=True)
        # Initialize manifest with header on first use.
        if not self.manifest_path.exists():
            with self.manifest_path.open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(MANIFEST_COLUMNS)

    def move_book_dir(
        self, src_dir: Path, book_id: int, title: str,
        script: str, reason: str = "",
    ) -> Path | None:
        """Move a book's entire directory into trash. Returns the new path,
        or None if there was nothing to move.

        Idempotent on collisions: appends `.1`, `.2`, etc. if a directory
        with the same name already exists in trash. (Happens at most when
        two clusters with the same survivor title get merged in the same
        second.)
        """
        if src_dir is None or not src_dir.exists():
            return None
        self._ensure_init()
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        base_name = f"{ts}-{book_id}-{_slug(title)}"
        dest = self.root / base_name
        counter = 1
        while dest.exists():
            dest = self.root / f"{base_name}.{counter}"
            counter += 1
        size = _dir_size(src_dir)
        shutil.move(str(src_dir), str(dest))
        with self.manifest_path.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([
                datetime.now().isoformat(timespec="seconds"),
                script, reason, book_id, title,
                str(src_dir), str(dest), size,
            ])
        return dest

    def move_files(
        self, src_files: list[Path], book_id: int, title: str,
        script: str, reason: str = "",
    ) -> tuple[Path | None, list[Path]]:
        """Move one or more loose files into a single per-book trash dir.

        Used when we want to retire individual format files (e.g.,
        fix_formats pruning MOBI/AZW3) without trashing the entire
        book directory the way merge does.

        Returns (trash_dir, moved_files). `moved_files` lists the new
        on-disk paths in trash order. `trash_dir` is None and the list
        empty if every source was missing.
        """
        existing = [p for p in src_files if p is not None and p.exists()]
        if not existing:
            return None, []

        self._ensure_init()
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        base_name = f"{ts}-{book_id}-{_slug(title)}"
        dest_dir = self.root / base_name
        counter = 1
        while dest_dir.exists():
            dest_dir = self.root / f"{base_name}.{counter}"
            counter += 1
        dest_dir.mkdir(parents=True, exist_ok=False)

        # Track every file moved; the manifest captures one row PER BOOK
        # describing the whole move event (parent dirs + summed size).
        moved: list[Path] = []
        total_size = 0
        # All sources should share a parent dir in practice (per-book
        # cleanup); we record the common parent as source_path so the
        # manifest stays scannable.
        src_parents = {p.parent for p in existing}
        common_src = (
            str(next(iter(src_parents))) if len(src_parents) == 1
            else f"{len(src_parents)} parent dirs"
        )

        for src in existing:
            try:
                total_size += src.stat().st_size
            except OSError:
                pass
            target = dest_dir / src.name
            # File-name collisions within one trash dir are unusual
            # (different formats have different extensions), but guard.
            n = 1
            while target.exists():
                target = dest_dir / f"{src.stem}.{n}{src.suffix}"
                n += 1
            shutil.move(str(src), str(target))
            moved.append(target)

        # One row per move event: parent dir on the source side,
        # trash subdir on the destination side, total bytes across all
        # files. `reason` carries the format list so users browsing the
        # manifest can tell what was moved without listing the dir.
        with self.manifest_path.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([
                datetime.now().isoformat(timespec="seconds"),
                script, reason, book_id, title,
                common_src, str(dest_dir), total_size,
            ])
        return dest_dir, moved

    # ---- reads ----
    def list_entries(self) -> list[TrashEntry]:
        """All manifest rows in chronological order (oldest first)."""
        if not self.manifest_path.exists():
            return []
        out: list[TrashEntry] = []
        with self.manifest_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                try:
                    out.append(TrashEntry(
                        timestamp=row.get("timestamp", ""),
                        script=row.get("script", ""),
                        reason=row.get("reason", ""),
                        book_id=int(row.get("book_id") or 0),
                        title=row.get("title", ""),
                        source_path=row.get("source_path", ""),
                        trash_path=row.get("trash_path", ""),
                        size_bytes=int(row.get("size_bytes") or 0),
                    ))
                except (TypeError, ValueError):
                    continue
        return out

    def stats(self) -> dict:
        """Summary stats for the trash card in the dashboard."""
        entries = self.list_entries()
        existing = [e for e in entries if e.exists]
        total_bytes = sum(e.size_bytes for e in existing)
        by_script: dict[str, int] = {}
        for e in existing:
            by_script[e.script] = by_script.get(e.script, 0) + 1
        return {
            "trash_dir": str(self.root),
            "exists": self.root.exists(),
            "entries_total": len(entries),
            "entries_present_on_disk": len(existing),
            "entries_missing_on_disk": len(entries) - len(existing),
            "total_bytes": total_bytes,
            "by_script": by_script,
            "oldest": entries[0].timestamp if entries else None,
            "newest": entries[-1].timestamp if entries else None,
        }

    # ---- destructive ops (caller must confirm) ----
    def empty(self) -> dict:
        """Recursively delete the entire trash directory + manifest.

        Returns a summary of what was deleted. Caller is expected to have
        confirmed with the user — this is irreversible. The manifest file
        is preserved (renamed to manifest-cleared-<ts>.csv) so the user
        retains a record of what they discarded.
        """
        if not self.root.exists():
            return {"removed_entries": 0, "removed_bytes": 0, "trash_dir": str(self.root)}
        entries = self.list_entries()
        existing = [e for e in entries if e.exists]
        removed_bytes = sum(e.size_bytes for e in existing)

        # Preserve the manifest under a new name so the user retains a record.
        if self.manifest_path.exists():
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            archive = self.root.parent / f".cleanup-trash-manifest-{ts}.csv"
            shutil.copy(self.manifest_path, archive)

        shutil.rmtree(self.root)
        return {
            "removed_entries": len(existing),
            "removed_bytes": removed_bytes,
            "trash_dir": str(self.root),
        }
