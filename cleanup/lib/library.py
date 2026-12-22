"""Read-only enumeration of a Calibre library.

We read metadata.db directly (in read-only mode) to enumerate books. Writes
still go through `calibredb` so Calibre's derived state stays consistent —
but reads can be raw SQL: they're fast, cheap, and don't need Calibre to be
running.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class BookRecord:
    """Slim view of a Calibre book — only fields the worker actually uses."""

    book_id: int
    title: str | None
    authors: list[str] = field(default_factory=list)
    isbn: str | None = None
    pubdate: str | None = None
    publisher: str | None = None
    languages: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    series: str | None = None
    series_index: float | None = None
    path: str = ""               # relative path inside the library
    has_cover: bool = False
    formats: list[str] = field(default_factory=list)  # ["EPUB", "PDF"]

    @property
    def absolute_dir(self) -> Path | None:
        return Path(self._library) / self.path if getattr(self, "_library", None) else None

    def bind_library(self, library: Path) -> None:
        # Stash here so absolute_dir() works without threading the library through every call.
        self._library = library  # type: ignore[attr-defined]


def open_metadata_db_ro(library: Path) -> sqlite3.Connection:
    """Open metadata.db read-only via SQLite URI."""
    db = library / "metadata.db"
    if not db.exists():
        raise FileNotFoundError(f"metadata.db not found at {db}")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def list_books(library: Path) -> list[BookRecord]:
    """Return every book in the library as a BookRecord."""
    library = Path(library)
    conn = open_metadata_db_ro(library)
    try:
        rows = conn.execute(
            "SELECT id, title, pubdate, path, has_cover, series_index FROM books ORDER BY id"
        ).fetchall()
        out: list[BookRecord] = []
        for row in rows:
            bid = int(row["id"])
            rec = BookRecord(
                book_id=bid,
                title=row["title"],
                pubdate=str(row["pubdate"]) if row["pubdate"] else None,
                path=row["path"] or "",
                has_cover=bool(row["has_cover"]),
                series_index=row["series_index"] if row["series_index"] else None,
            )
            rec.authors = _authors_for(conn, bid)
            rec.isbn = _isbn_for(conn, bid)
            rec.publisher = _publisher_for(conn, bid)
            rec.languages = _languages_for(conn, bid)
            rec.tags = _tags_for(conn, bid)
            rec.series = _series_for(conn, bid)
            rec.formats = _formats_for(conn, bid)
            rec.bind_library(library)
            out.append(rec)
        return out
    finally:
        conn.close()


def get_book(library: Path, book_id: int) -> BookRecord | None:
    """Fetch a single BookRecord by ID. None if not found."""
    library = Path(library)
    conn = open_metadata_db_ro(library)
    try:
        row = conn.execute(
            "SELECT id, title, pubdate, path, has_cover, series_index FROM books WHERE id = ?",
            (book_id,),
        ).fetchone()
        if not row:
            return None
        bid = int(row["id"])
        rec = BookRecord(
            book_id=bid,
            title=row["title"],
            pubdate=str(row["pubdate"]) if row["pubdate"] else None,
            path=row["path"] or "",
            has_cover=bool(row["has_cover"]),
            series_index=row["series_index"] if row["series_index"] else None,
        )
        rec.authors = _authors_for(conn, bid)
        rec.isbn = _isbn_for(conn, bid)
        rec.publisher = _publisher_for(conn, bid)
        rec.languages = _languages_for(conn, bid)
        rec.tags = _tags_for(conn, bid)
        rec.series = _series_for(conn, bid)
        rec.formats = _formats_for(conn, bid)
        rec.bind_library(library)
        return rec
    finally:
        conn.close()


def book_files(library: Path, book: BookRecord) -> list[Path]:
    """Return absolute paths to every format file for `book`."""
    book_dir = library / book.path
    if not book_dir.exists():
        return []
    return [
        p for p in book_dir.iterdir()
        if p.is_file() and p.suffix.lower() != ".opf" and p.name.lower() != "cover.jpg"
    ]


def cover_path(library: Path, book: BookRecord) -> Path | None:
    """Conventional path to the cover image for a book, or None if absent."""
    if not book.has_cover:
        return None
    p = library / book.path / "cover.jpg"
    return p if p.exists() else None


# ----- private joins -----

def _authors_for(conn: sqlite3.Connection, bid: int) -> list[str]:
    rows = conn.execute(
        """
        SELECT authors.name FROM authors
        JOIN books_authors_link ON authors.id = books_authors_link.author
        WHERE books_authors_link.book = ?
        ORDER BY books_authors_link.id
        """,
        (bid,),
    ).fetchall()
    return [r["name"] for r in rows if r["name"]]


def _isbn_for(conn: sqlite3.Connection, bid: int) -> str | None:
    row = conn.execute(
        "SELECT val FROM identifiers WHERE book = ? AND type = 'isbn' LIMIT 1",
        (bid,),
    ).fetchone()
    return row["val"] if row else None


def _publisher_for(conn: sqlite3.Connection, bid: int) -> str | None:
    row = conn.execute(
        """
        SELECT publishers.name FROM publishers
        JOIN books_publishers_link ON publishers.id = books_publishers_link.publisher
        WHERE books_publishers_link.book = ? LIMIT 1
        """,
        (bid,),
    ).fetchone()
    return row["name"] if row else None


def _languages_for(conn: sqlite3.Connection, bid: int) -> list[str]:
    rows = conn.execute(
        """
        SELECT languages.lang_code FROM languages
        JOIN books_languages_link ON languages.id = books_languages_link.lang_code
        WHERE books_languages_link.book = ?
        """,
        (bid,),
    ).fetchall()
    return [r["lang_code"] for r in rows if r["lang_code"]]


def _tags_for(conn: sqlite3.Connection, bid: int) -> list[str]:
    rows = conn.execute(
        """
        SELECT tags.name FROM tags
        JOIN books_tags_link ON tags.id = books_tags_link.tag
        WHERE books_tags_link.book = ?
        """,
        (bid,),
    ).fetchall()
    return [r["name"] for r in rows if r["name"]]


def _series_for(conn: sqlite3.Connection, bid: int) -> str | None:
    row = conn.execute(
        """
        SELECT series.name FROM series
        JOIN books_series_link ON series.id = books_series_link.series
        WHERE books_series_link.book = ? LIMIT 1
        """,
        (bid,),
    ).fetchone()
    return row["name"] if row else None


def _formats_for(conn: sqlite3.Connection, bid: int) -> list[str]:
    rows = conn.execute(
        "SELECT format FROM data WHERE book = ?",
        (bid,),
    ).fetchall()
    return [r["format"] for r in rows if r["format"]]
