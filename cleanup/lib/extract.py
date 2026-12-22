"""Wrappers around Calibre's `ebook-meta` and other extraction tools.

`ebook-meta` reads embedded metadata directly from an ebook file (EPUB, MOBI,
AZW3, PDF, etc.) — much faster than `ebook-convert`, and for many books the
embedded metadata is intact even when Calibre's stored metadata is garbage.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import zipfile
from pathlib import Path

CANDIDATE_EBOOK_META = [
    "/Applications/calibre.app/Contents/MacOS/ebook-meta",
    "/opt/homebrew/bin/ebook-meta",
    "/usr/local/bin/ebook-meta",
]

CANDIDATE_EBOOK_CONVERT = [
    "/Applications/calibre.app/Contents/MacOS/ebook-convert",
    "/opt/homebrew/bin/ebook-convert",
    "/usr/local/bin/ebook-convert",
]

CANDIDATE_PDFTOTEXT = [
    "/opt/homebrew/bin/pdftotext",
    "/usr/local/bin/pdftotext",
    "/usr/bin/pdftotext",
]

# ISBN extraction (same logic as fix_isbns.py)
ISBN13_PAT = re.compile(r"(?<!\d)(97[89]\d{10})(?!\d)")
ISBN10_PAT = re.compile(r"(?<!\d)(\d{9}[\dXx])(?!\d)")


def find_ebook_meta() -> str:
    p = shutil.which("ebook-meta")
    if p:
        return p
    for c in CANDIDATE_EBOOK_META:
        if Path(c).exists():
            return c
    raise FileNotFoundError("ebook-meta not found. Install Calibre.app or `brew install --cask calibre`.")


def find_ebook_convert() -> str | None:
    p = shutil.which("ebook-convert")
    if p:
        return p
    for c in CANDIDATE_EBOOK_CONVERT:
        if Path(c).exists():
            return c
    return None


def find_pdftotext() -> str | None:
    p = shutil.which("pdftotext")
    if p:
        return p
    for c in CANDIDATE_PDFTOTEXT:
        if Path(c).exists():
            return c
    return None  # pdftotext is optional


def is_valid_isbn10(s: str) -> bool:
    s = s.upper().replace("-", "").replace(" ", "")
    if len(s) != 10 or not re.fullmatch(r"\d{9}[\dX]", s):
        return False
    return sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s)) % 11 == 0


def is_valid_isbn13(s: str) -> bool:
    s = s.replace("-", "").replace(" ", "")
    if len(s) != 13 or not s.isdigit():
        return False
    return sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(s)) % 10 == 0


def find_isbn_in_text(text: str) -> tuple[str, str] | None:
    """Find the FIRST valid ISBN in `text` by position. Returns (isbn, type).

    Books print their own ISBN on the copyright page, which appears very
    early in the file. Returning the earliest-by-position match biases
    toward the book's own ISBN and away from references to other books
    elsewhere in the text. Validates checksum on every candidate.
    """
    if not text:
        return None

    candidates: list[tuple[int, str, str]] = []  # (position, isbn, type)

    # Bare contiguous ISBN-13
    for m in ISBN13_PAT.finditer(text):
        if is_valid_isbn13(m.group(1)):
            candidates.append((m.start(), m.group(1), "isbn13"))

    # Bare contiguous ISBN-10
    for m in ISBN10_PAT.finditer(text):
        if is_valid_isbn10(m.group(1)):
            candidates.append((m.start(), m.group(1).upper(), "isbn10"))

    # Permissive: digit/dash/space runs of plausible length
    perm_pat = re.compile(r"(?<![\d])([\d][\d\-\s]{8,16}[\dXx])(?![\d])")
    for m in perm_pat.finditer(text):
        cand = re.sub(r"[\s\-]", "", m.group(1))
        if len(cand) == 13 and is_valid_isbn13(cand):
            candidates.append((m.start(), cand, "isbn13"))
        elif len(cand) == 10 and is_valid_isbn10(cand):
            candidates.append((m.start(), cand.upper(), "isbn10"))

    # ISBN-prefixed labels ("ISBN-13: 978-...")
    label_pat = re.compile(
        r"isbn(?:[\s\-]*1[03])?[\s:.\-]*([\d\-\sX]{10,20})",
        re.IGNORECASE,
    )
    for m in label_pat.finditer(text):
        cand = re.sub(r"[\s\-]", "", m.group(1)).upper()
        if len(cand) >= 13 and is_valid_isbn13(cand[:13]):
            candidates.append((m.start(), cand[:13], "isbn13"))
        elif len(cand) >= 10 and is_valid_isbn10(cand[:10]):
            candidates.append((m.start(), cand[:10], "isbn10"))

    if not candidates:
        return None

    # Earliest position wins
    candidates.sort(key=lambda c: c[0])
    return candidates[0][1], candidates[0][2]


def parse_ebook_meta_output(text: str) -> dict:
    """Parse the human-readable output of `ebook-meta`."""
    result: dict = {
        "title": None,
        "authors": [],
        "publisher": None,
        "pubdate": None,
        "isbn": None,
        "identifiers": {},
        "languages": [],
        "comments": None,
        "tags": [],
    }
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z()\s]+?)\s*:\s*(.+)$", line)
        if not m:
            continue
        key = m.group(1).strip().lower()
        val = m.group(2).strip()
        if not val:
            continue

        if key == "title":
            result["title"] = val
        elif key.startswith("author"):  # "Author(s)"
            result["authors"] = [a.strip() for a in val.split("&") if a.strip()]
        elif key == "publisher":
            result["publisher"] = val
        elif key == "published":
            result["pubdate"] = val
        elif key == "identifiers":
            for pair in val.split(","):
                pair = pair.strip()
                if ":" in pair:
                    t, v = pair.split(":", 1)
                    result["identifiers"][t.strip().lower()] = v.strip()
            result["isbn"] = result["identifiers"].get("isbn")
        elif key == "languages":
            result["languages"] = [x.strip() for x in val.split(",")]
        elif key == "tags":
            result["tags"] = [x.strip() for x in val.split(",")]
        elif key == "comments":
            result["comments"] = val
    return result


def read_embedded_metadata(file_path: Path, ebook_meta_bin: str, timeout: int = 30) -> dict | None:
    """Read embedded metadata from an ebook file. Returns dict or None on failure."""
    if not file_path.exists():
        return None
    try:
        proc = subprocess.run(
            [ebook_meta_bin, str(file_path)],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, Exception):
        return None
    if proc.returncode != 0:
        return None
    return parse_ebook_meta_output(proc.stdout)


def extract_pdf_first_pages(
    pdf_path: Path, pdftotext_bin: str, n_pages: int = 5, timeout: int = 30
) -> str:
    """Return text of first `n_pages` of a PDF. Empty string on failure or if no text layer."""
    if not pdf_path.exists():
        return ""
    try:
        proc = subprocess.run(
            [pdftotext_bin, "-l", str(n_pages), str(pdf_path), "-"],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, Exception):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout or ""


def extract_pdf_last_pages(
    pdf_path: Path, pdftotext_bin: str, n_pages: int = 5, timeout: int = 30
) -> str:
    """Return text of the LAST `n_pages` of a PDF.

    ISBNs frequently live on the back cover or the indicia / colophon page
    of trade paperbacks and comic collections — a back-pages pass roughly
    doubles the chance of finding one. Uses `pdfinfo` to compute the page
    count; falls back to the whole document (truncated to the last 20KB)
    if pdfinfo isn't on PATH.
    """
    if not pdf_path.exists():
        return ""
    pdfinfo = shutil.which("pdfinfo")
    if not pdfinfo:
        try:
            proc = subprocess.run(
                [pdftotext_bin, str(pdf_path), "-"],
                capture_output=True, text=True, timeout=timeout,
            )
            return (proc.stdout or "")[-20_000:] if proc.returncode == 0 else ""
        except (subprocess.TimeoutExpired, Exception):
            return ""

    try:
        info = subprocess.run(
            [pdfinfo, str(pdf_path)], capture_output=True, text=True, timeout=10,
        )
    except (subprocess.TimeoutExpired, Exception):
        return ""
    total = None
    for line in info.stdout.splitlines():
        if line.startswith("Pages:"):
            try:
                total = int(line.split(":", 1)[1].strip())
            except ValueError:
                total = None
            break
    if not total or total <= 0:
        return ""
    start = max(1, total - n_pages + 1)
    try:
        proc = subprocess.run(
            [pdftotext_bin, "-f", str(start), "-l", str(total), str(pdf_path), "-"],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, Exception):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def extract_epub_text(epub_path: Path, max_bytes: int = 80000) -> str:
    """Read the first few content files inside an EPUB and concatenate them.

    EPUBs are zip files; the content is in HTML/XHTML files. The early
    files almost always include the title page and copyright page where
    ISBNs live, so we don't need to extract the full book.
    """
    if not epub_path.exists():
        return ""
    chunks: list[str] = []
    total = 0
    try:
        with zipfile.ZipFile(epub_path) as z:
            html_names = sorted(
                n for n in z.namelist()
                if n.lower().endswith((".html", ".xhtml", ".htm"))
            )
            for name in html_names[:8]:  # first ~8 content files
                try:
                    raw = z.read(name)
                except KeyError:
                    continue
                try:
                    text = raw.decode("utf-8", errors="ignore")
                except Exception:
                    continue
                chunks.append(text)
                total += len(text)
                if total >= max_bytes:
                    break
    except (zipfile.BadZipFile, OSError):
        return ""
    return "\n".join(chunks)


def extract_via_convert(
    file_path: Path, ebook_convert_bin: str, max_bytes: int = 80000, timeout: int = 60
) -> str:
    """Last-resort text extraction via `ebook-convert` for MOBI/AZW3/etc."""
    if not file_path.exists():
        return ""
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tmp:
        out_path = tmp.name
    try:
        proc = subprocess.run(
            [ebook_convert_bin, str(file_path), out_path],
            capture_output=True, text=True, timeout=timeout,
        )
        if proc.returncode != 0 or not Path(out_path).exists():
            return ""
        with open(out_path, "rb") as f:
            data = f.read(max_bytes)
        return data.decode("utf-8", errors="ignore")
    except (subprocess.TimeoutExpired, Exception):
        return ""
    finally:
        try:
            Path(out_path).unlink()
        except FileNotFoundError:
            pass


# Formats that aren't really ebooks for our purposes; skip metadata recovery.
NON_BOOK_FORMATS = {"ZIP", "CBR", "CBZ", "CDR", "M4B", "MP3", "HTMLZ"}


# Treat these "title" strings as nothing useful — Calibre/file defaults
PLACEHOLDER_TITLES = {
    "unknown", "untitled", "no title", "default", "book", "test",
    "microsoft word - document1", "document", "(untitled)",
}


def is_useful_title(title: str | None) -> bool:
    """A heuristic for whether a returned title is worth proposing."""
    if not title:
        return False
    t = title.strip().lower()
    if not t or t in PLACEHOLDER_TITLES:
        return False
    if len(t) < 3:
        return False
    return True


def is_useful_authors(authors: list[str]) -> bool:
    if not authors:
        return False
    return any(a.strip().lower() not in ("unknown", "anonymous", "", "n/a") for a in authors)
