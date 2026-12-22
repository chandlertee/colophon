"""Image-based first-page extraction for the worker.

Three image sources, by file type:

  cover.jpg          — always present when book.has_cover; cheapest source.
                       Often only has series art for comics; less reliable
                       than the first interior page for titles.
  .cbz / .cbr        — unzip/unrar the archive, take the first 1-3 page
                       images. For comics, the first page is usually the
                       splash page with the actual story title + creators.
  PDF (no text)      — render the first 2 pages via pdftoppm. For scanned
                       books with no text layer.

We downscale every image to fit `max_dim` on the longer side and re-encode
JPEG. The vision model's context window scales with image dimensions —
1024px on the longest side is the sweet spot for qwen2-vl: enough resolution
to read printed text on a cover, not so much that we burn tokens.

We also expose `archive_internal_name()` — the top-level directory name
inside a .cbz/.cbr archive. In practice this is uploaded by scanners and
is often a *better* title than what Calibre has stored.
"""
from __future__ import annotations

import base64
import io
import logging
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

logger = logging.getLogger(__name__)


# Heuristic limits
DEFAULT_MAX_DIM = 1024
DEFAULT_MAX_IMAGES = 3
DEFAULT_JPEG_QUALITY = 80


# ----- binary discovery -----

def find_pdftoppm() -> str | None:
    p = shutil.which("pdftoppm")
    if p:
        return p
    for c in ("/opt/homebrew/bin/pdftoppm", "/usr/local/bin/pdftoppm", "/usr/bin/pdftoppm"):
        if Path(c).exists():
            return c
    return None


def find_unar() -> str | None:
    """Locate `unar` (preferred) or `unrar` for .cbr extraction.

    `unar` is the free Unarchiver tool (`brew install unar`); `unrar` is the
    classic but not free. Either works.
    """
    for name in ("unar", "unrar"):
        p = shutil.which(name)
        if p:
            return p
        for c in (f"/opt/homebrew/bin/{name}", f"/usr/local/bin/{name}"):
            if Path(c).exists():
                return c
    return None


# ----- archive metadata -----

_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".gif")


def _looks_like_image(name: str) -> bool:
    return name.lower().endswith(_IMAGE_EXTS)


def archive_internal_name(file_path: Path) -> str | None:
    """For .cbz/.cbr: return the topmost directory inside the archive, or
    the longest common prefix across entries if there's no single root dir.

    Returns None on failure or unsupported format.
    """
    if not file_path.exists():
        return None
    suffix = file_path.suffix.lower()
    try:
        if suffix == ".cbz":
            with zipfile.ZipFile(file_path) as z:
                names = [n for n in z.namelist() if not n.startswith("__MACOSX/")]
        elif suffix == ".cbr":
            unar = find_unar()
            if not unar:
                return None
            # `unar -l` lists archive contents to stdout; we parse names from
            # column 2 of the listing. (lsar is the canonical name on Mac.)
            lsar = shutil.which("lsar") or find_unar()
            proc = subprocess.run(
                [lsar, str(file_path)],
                capture_output=True, text=True, timeout=10,
            )
            if proc.returncode != 0:
                return None
            names = [
                line.strip()
                for line in proc.stdout.splitlines()
                if line.strip() and not line.startswith(str(file_path.name))
            ]
        else:
            return None
    except (zipfile.BadZipFile, subprocess.TimeoutExpired, OSError):
        return None

    if not names:
        return None

    # If every entry starts with the same prefix, use it.
    first_dir = names[0].split("/", 1)[0] if "/" in names[0] else ""
    if first_dir and all(n.startswith(first_dir + "/") or n == first_dir for n in names):
        return first_dir
    return None


# ----- image extraction -----

def cover_image_bytes(cover_path: Path, max_dim: int = DEFAULT_MAX_DIM) -> bytes | None:
    """Read + downscale a cover. Returns JPEG bytes or None on failure."""
    if not cover_path or not cover_path.exists():
        return None
    try:
        with open(cover_path, "rb") as f:
            raw = f.read()
    except OSError:
        return None
    return _downscale(raw, max_dim)


def extract_archive_first_pages(
    file_path: Path,
    *,
    n: int = 2,
    max_dim: int = DEFAULT_MAX_DIM,
) -> list[bytes]:
    """Pull the first `n` image entries from a .cbz or .cbr, return JPEG bytes.

    .cbz: pure zipfile, no external tools.
    .cbr: unar/unrar via subprocess into a tempdir, then read first images.

    Returns [] on any failure (missing binary, bad archive, no images).
    """
    if not file_path.exists():
        return []
    suffix = file_path.suffix.lower()
    if suffix == ".cbz":
        return _cbz_first_pages(file_path, n=n, max_dim=max_dim)
    if suffix == ".cbr":
        return _cbr_first_pages(file_path, n=n, max_dim=max_dim)
    return []


def extract_archive_last_pages(
    file_path: Path,
    *,
    n: int = 2,
    max_dim: int = DEFAULT_MAX_DIM,
) -> list[bytes]:
    """Pull the LAST `n` image entries from a .cbz or .cbr.

    The back cover and indicia page (where comics print the ISBN, copyright
    notice, and publication metadata) are at the end of the archive. Pairs
    naturally with `extract_archive_first_pages` to give the AI both the
    title-side and the rights-side of the book.
    """
    if not file_path.exists():
        return []
    suffix = file_path.suffix.lower()
    if suffix == ".cbz":
        return _cbz_last_pages(file_path, n=n, max_dim=max_dim)
    if suffix == ".cbr":
        return _cbr_last_pages(file_path, n=n, max_dim=max_dim)
    return []


def _cbz_first_pages(file_path: Path, *, n: int, max_dim: int) -> list[bytes]:
    out: list[bytes] = []
    try:
        with zipfile.ZipFile(file_path) as z:
            # Sort image entries by name — comics scanners use zero-padded
            # numbers (001, 002, ...) which sort correctly.
            images = sorted(
                (info for info in z.infolist()
                 if _looks_like_image(info.filename)
                 and not info.filename.startswith("__MACOSX/")),
                key=lambda i: i.filename,
            )
            for info in images[:n]:
                try:
                    raw = z.read(info.filename)
                except (KeyError, zipfile.BadZipFile):
                    continue
                downsized = _downscale(raw, max_dim)
                if downsized:
                    out.append(downsized)
    except (zipfile.BadZipFile, OSError) as e:
        logger.debug("cbz extract failed for %s: %s", file_path, e)
    return out


def _cbz_last_pages(file_path: Path, *, n: int, max_dim: int) -> list[bytes]:
    out: list[bytes] = []
    try:
        with zipfile.ZipFile(file_path) as z:
            images = sorted(
                (info for info in z.infolist()
                 if _looks_like_image(info.filename)
                 and not info.filename.startswith("__MACOSX/")),
                key=lambda i: i.filename,
            )
            for info in images[-n:]:
                try:
                    raw = z.read(info.filename)
                except (KeyError, zipfile.BadZipFile):
                    continue
                downsized = _downscale(raw, max_dim)
                if downsized:
                    out.append(downsized)
    except (zipfile.BadZipFile, OSError) as e:
        logger.debug("cbz last-pages extract failed for %s: %s", file_path, e)
    return out


def _cbr_first_pages(file_path: Path, *, n: int, max_dim: int) -> list[bytes]:
    unar = find_unar()
    if not unar:
        logger.debug("cbr extract skipped: unar/unrar not installed")
        return []
    with tempfile.TemporaryDirectory(prefix="cbr-") as tmp:
        try:
            # `unar -q -o <dir> <archive>` extracts quietly into <dir>/<archive-name>/...
            proc = subprocess.run(
                [unar, "-q", "-o", tmp, str(file_path)],
                capture_output=True, text=True, timeout=60,
            )
            if proc.returncode != 0:
                logger.debug("unar failed for %s: %s", file_path, proc.stderr[:200])
                return []
        except subprocess.TimeoutExpired:
            return []

        # Recursively find the first N images by sorted name.
        images = sorted(
            p for p in Path(tmp).rglob("*")
            if p.is_file() and _looks_like_image(p.name)
        )
        out: list[bytes] = []
        for p in images[:n]:
            try:
                raw = p.read_bytes()
            except OSError:
                continue
            downsized = _downscale(raw, max_dim)
            if downsized:
                out.append(downsized)
        return out


def _cbr_last_pages(file_path: Path, *, n: int, max_dim: int) -> list[bytes]:
    """Same as _cbr_first_pages but takes the trailing slice."""
    unar = find_unar()
    if not unar:
        return []
    with tempfile.TemporaryDirectory(prefix="cbr-") as tmp:
        try:
            proc = subprocess.run(
                [unar, "-q", "-o", tmp, str(file_path)],
                capture_output=True, text=True, timeout=60,
            )
            if proc.returncode != 0:
                return []
        except subprocess.TimeoutExpired:
            return []

        images = sorted(
            p for p in Path(tmp).rglob("*")
            if p.is_file() and _looks_like_image(p.name)
        )
        out: list[bytes] = []
        for p in images[-n:]:
            try:
                raw = p.read_bytes()
            except OSError:
                continue
            downsized = _downscale(raw, max_dim)
            if downsized:
                out.append(downsized)
        return out


def render_pdf_first_pages(
    pdf_path: Path,
    *,
    n: int = 2,
    max_dim: int = DEFAULT_MAX_DIM,
    dpi: int = 110,
) -> list[bytes]:
    """Render the first `n` pages of a PDF to JPEG via pdftoppm.

    DPI 110 at default max_dim 1024 keeps each image well under 1MB. Returns
    [] when pdftoppm isn't installed or the PDF is unreadable.
    """
    if not pdf_path.exists():
        return []
    bin_ = find_pdftoppm()
    if not bin_:
        return []
    with tempfile.TemporaryDirectory(prefix="pdfimg-") as tmp:
        out_prefix = Path(tmp) / "page"
        try:
            proc = subprocess.run(
                [bin_, "-jpeg", "-f", "1", "-l", str(n), "-r", str(dpi),
                 str(pdf_path), str(out_prefix)],
                capture_output=True, text=True, timeout=60,
            )
        except subprocess.TimeoutExpired:
            return []
        if proc.returncode != 0:
            logger.debug("pdftoppm failed for %s: %s", pdf_path, proc.stderr[:200])
            return []
        rendered = sorted(Path(tmp).glob("page-*.jpg"))
        out: list[bytes] = []
        for r in rendered:
            try:
                raw = r.read_bytes()
            except OSError:
                continue
            downsized = _downscale(raw, max_dim)
            if downsized:
                out.append(downsized)
        return out


# ----- helpers -----

def _downscale(raw: bytes, max_dim: int, quality: int = DEFAULT_JPEG_QUALITY) -> bytes | None:
    """Return JPEG bytes scaled so the longest side is <= max_dim.

    PIL is mandatory here (cheap to install). Returns None if the image
    can't be decoded — pages occasionally contain DRMed or zero-byte entries.
    """
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover
        # Without PIL, send raw bytes — the model will still see them, just
        # with worse token economics.
        return raw

    try:
        with Image.open(io.BytesIO(raw)) as im:
            im = im.convert("RGB")
            longest = max(im.size)
            if longest > max_dim:
                ratio = max_dim / longest
                new_size = (int(im.size[0] * ratio), int(im.size[1] * ratio))
                im = im.resize(new_size, Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue()
    except Exception as e:
        logger.debug("downscale failed: %s", e)
        return None


def encode_b64(images: list[bytes]) -> list[str]:
    """Base64-encode a list of image-bytes for the JSON API payload."""
    return [base64.b64encode(b).decode("ascii") for b in images]


def normalize_archive_name_hint(internal_name: str | None) -> str | None:
    """Clean up an archive's internal directory name into something
    title-like, dropping common release-group/source tags.

    Examples:
      'Assembled - Five Decades of Earth\\'s Mightiest (White Rocket Books)'
         → unchanged (publisher in parens is useful)
      'AVENGERS - ASSEMBLED (2007) (Digital) (Empire-DCP)'
         → 'AVENGERS - ASSEMBLED (2007)'  — drops scan-source tags
    """
    if not internal_name:
        return None
    s = internal_name
    # Drop trailing scanner/source tags: (digital), (c2c), (Empire-DCP), etc.
    # Heuristic: parens whose content is ALL CAPS or contains "-" or known noise words.
    NOISE = re.compile(
        r"\s*\((?:"
        r"digital|c2c|webrip|scan|complete|cbr|cbz|"
        r"[A-Z0-9][A-Z0-9\- ]*-[A-Z0-9\- ]*[A-Z0-9]|"  # release groups like "Empire-DCP"
        r"DCP|TPB|HD|HC|SC"
        r")\)\s*",
        re.IGNORECASE,
    )
    prev = None
    while prev != s:
        prev = s
        s = NOISE.sub(" ", s).strip()
    s = re.sub(r"\s+", " ", s).strip(" -_")
    return s or internal_name
