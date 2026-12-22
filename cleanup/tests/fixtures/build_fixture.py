#!/usr/bin/env python3
"""
build_fixture.py — Generate the synthetic Calibre library used by tests.

Run once on a dev machine that has Calibre installed; commit the
resulting `library/` directory. Tests pick it up via the
`fixture_library` pytest fixture, which copies it to a tmp_path per
test so mutations don't leak between runs.

The library shape is hand-crafted to cover the specific scenarios our
tests need to exercise:

    Book A — "Format Prune Target"           EPUB+MOBI
             (fix_formats should flag MOBI for removal)
    Book B — "Multi-format Heavy"            EPUB+AZW3+PDF
             (fix_formats should flag both AZW3 and a redundant copy
              depending on rules; verifies multi-format detection)
    Book C — "MOBI-Only Survivor"            MOBI only
             (fix_formats must NOT flag this book)
    Book D — "tmpXXXXXX garbage scrape"      EPUB
             (audit/fix_covers garbage-title detection)
    Book E — "Dup Source"                    EPUB, ISBN 9780000000001
    Book F — "Dup Twin"                      EPUB, ISBN 9780000000001
             (fix_duplicates should cluster E and F)

We use calibredb for the schema-creating bits (it owns the metadata.db
shape and derived-column triggers) and write format files with minimal
valid bytes so add_format doesn't reject them.

Usage:
    python3 cleanup/tests/fixtures/build_fixture.py
    python3 cleanup/tests/fixtures/build_fixture.py --rebuild
"""
from __future__ import annotations

import argparse
import io
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path


HERE = Path(__file__).resolve().parent
LIBRARY_DIR = HERE / "library"


def find_calibredb() -> str:
    candidates = [
        "/Applications/calibre.app/Contents/MacOS/calibredb",
        "/opt/homebrew/bin/calibredb",
        "/usr/local/bin/calibredb",
    ]
    for c in candidates:
        if Path(c).exists():
            return c
    on_path = shutil.which("calibredb")
    if on_path:
        return on_path
    raise SystemExit(
        "calibredb not found. Install Calibre.app or run "
        "`brew install --cask calibre`."
    )


def minimal_epub(title: str, author: str) -> bytes:
    """Build a valid 4-file EPUB in memory. ~500 bytes."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        # mimetype MUST be the first entry, stored uncompressed, no extra
        # fields. Calibre's EPUB sniffer is strict about this.
        info = zipfile.ZipInfo("mimetype")
        info.compress_type = zipfile.ZIP_STORED
        z.writestr(info, "application/epub+zip")
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>'
            '<container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles>'
            '<rootfile full-path="content.opf" '
            'media-type="application/oebps-package+xml"/>'
            '</rootfiles></container>',
        )
        z.writestr(
            "content.opf",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
            'unique-identifier="bookid">'
            f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:title>{title}</dc:title>'
            f'<dc:creator>{author}</dc:creator>'
            f'<dc:identifier id="bookid">fixture-{title}</dc:identifier>'
            f'<dc:language>en</dc:language>'
            f'</metadata>'
            '<manifest>'
            '<item id="chap1" href="chap1.html" '
            'media-type="application/xhtml+xml"/>'
            '</manifest>'
            '<spine><itemref idref="chap1"/></spine>'
            '</package>',
        )
        z.writestr(
            "chap1.html",
            f"<html><body><h1>{title}</h1><p>Fixture content.</p>"
            f"</body></html>",
        )
    return buf.getvalue()


def minimal_pdf() -> bytes:
    """Minimum-syntax PDF with one empty page."""
    return (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R "
        b"/MediaBox [0 0 612 792] >>\nendobj\n"
        b"xref\n0 4\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"0000000054 00000 n \n"
        b"0000000101 00000 n \n"
        b"trailer\n<< /Size 4 /Root 1 0 R >>\n"
        b"startxref\n164\n%%EOF\n"
    )


def minimal_mobi() -> bytes:
    """Minimum PDB header + BOOKMOBI signature. Calibre's add_format
    accepts this; add() with sniffing might not — we only use add_format
    for MOBI/AZW3 in the builder so the laxer path is fine."""
    name = b"Fixture\x00" * 4  # 32 bytes
    name = name[:32]
    header = (
        name
        + b"\x00\x00"          # attributes
        + b"\x00\x00"          # version
        + b"\x00\x00\x00\x00"  # creation time
        + b"\x00\x00\x00\x00"  # modification time
        + b"\x00\x00\x00\x00"  # last backup time
        + b"\x00\x00\x00\x00"  # modification number
        + b"\x00\x00\x00\x00"  # appInfoID
        + b"\x00\x00\x00\x00"  # sortInfoID
        + b"BOOK"              # type
        + b"MOBI"              # creator
        + b"\x00\x00\x00\x00"  # uniqueIDseed
        + b"\x00\x00\x00\x00"  # nextRecordListID
        + b"\x00\x00"          # numRecords
    )
    assert len(header) == 78, len(header)
    # Pad with a few bytes so file size is realistic.
    return header + b"\x00" * 64


def minimal_azw3() -> bytes:
    # AZW3 uses the same PDB envelope as MOBI; the differentiation is in
    # the inner MOBI-record format. For add_format-only use, this works.
    return minimal_mobi()


def calibredb(cdb: str, library: Path, *args: str) -> str:
    cmd = [cdb, "--with-library", str(library), *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return proc.stdout


def add_book(cdb: str, library: Path, file_path: Path) -> int:
    """`calibredb add` prints 'Added book ids: NN' on success."""
    out = calibredb(cdb, library, "add", str(file_path))
    for line in out.splitlines():
        if line.lower().startswith("added book ids"):
            return int(line.rsplit(":", 1)[1].strip().split(",")[0])
    raise RuntimeError(f"could not parse book id from: {out!r}")


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--rebuild", action="store_true",
                   help="Delete an existing fixture library before building.")
    args = p.parse_args()

    cdb = find_calibredb()

    if LIBRARY_DIR.exists():
        if not args.rebuild:
            print(f"fixture library already exists at {LIBRARY_DIR}")
            print(f"pass --rebuild to recreate")
            return 0
        print(f"removing existing {LIBRARY_DIR}")
        shutil.rmtree(LIBRARY_DIR)

    LIBRARY_DIR.mkdir(parents=True)
    print(f"building fixture library at {LIBRARY_DIR}")

    # Stage placeholder format files in a tmpdir.
    import tempfile
    with tempfile.TemporaryDirectory() as td_str:
        td = Path(td_str)
        # Pre-generate one of each format. add_format will be called
        # multiple times referencing the same source path; that's fine.
        epub_path = td / "stage.epub"
        epub_path.write_bytes(minimal_epub("Stage", "Anon"))
        pdf_path = td / "stage.pdf"
        pdf_path.write_bytes(minimal_pdf())
        mobi_path = td / "stage.mobi"
        mobi_path.write_bytes(minimal_mobi())
        azw3_path = td / "stage.azw3"
        azw3_path.write_bytes(minimal_azw3())

        # Each entry: (title, author, isbn, formats_after_initial_epub)
        spec = [
            ("Format Prune Target", "Author A", "",
             [("MOBI", mobi_path)]),
            ("Multi-format Heavy", "Author B", "",
             [("AZW3", azw3_path), ("PDF", pdf_path)]),
            # Book C: MOBI only. We have to add via EPUB then add_format
            # MOBI then remove_format EPUB so it ends up MOBI-only.
            ("MOBI-Only Survivor", "Author C", "",
             [("MOBI", mobi_path), ("__remove_epub__", None)]),
            ("tmp7f3a92a4 garbage scrape", "Unknown", "",
             []),
            ("Dup Source", "Author E", "9780000000001",
             []),
            ("Dup Twin", "Author E", "9780000000001",
             []),
        ]

        # Per-book initial EPUB (unique title so paths don't collide).
        for i, (title, author, isbn, extras) in enumerate(spec, 1):
            epub_for_book = td / f"book{i}.epub"
            epub_for_book.write_bytes(minimal_epub(title, author))
            book_id = add_book(cdb, LIBRARY_DIR, epub_for_book)
            print(f"  book #{book_id}: {title}")

            calibredb(cdb, LIBRARY_DIR, "set_metadata", str(book_id),
                      "-f", f"title:{title}",
                      "-f", f"authors:{author}")
            if isbn:
                calibredb(cdb, LIBRARY_DIR, "set_metadata", str(book_id),
                          "-f", f"identifiers:isbn:{isbn}")

            for fmt, src in extras:
                if fmt == "__remove_epub__":
                    calibredb(cdb, LIBRARY_DIR, "remove_format",
                              str(book_id), "EPUB")
                    print(f"    removed EPUB")
                    continue
                calibredb(cdb, LIBRARY_DIR, "add_format", str(book_id), str(src))
                print(f"    added {fmt}")

    # Sanity: dump book ids+formats for the README of the fixture.
    out = calibredb(cdb, LIBRARY_DIR, "list",
                    "--for-machine",
                    "--fields", "id,title,authors,formats,identifiers")
    summary_path = HERE / "library_summary.json"
    summary_path.write_text(out)

    # Clean calibre's own dot-directories. We rmtree these AFTER the
    # final calibredb call so calibre doesn't lazily recreate them.
    # .caltrash is calibre's internal trash (leftover from remove_format).
    # .calnotes is for per-book notes and starts empty.
    for d in (LIBRARY_DIR / ".caltrash", LIBRARY_DIR / ".calnotes"):
        if d.exists():
            shutil.rmtree(d)
    print(f"\nsummary: {summary_path}")
    print(f"\nFixture built. Commit:")
    print(f"  {LIBRARY_DIR.relative_to(HERE.parents[2])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
