"""ISBN -> canonical metadata fetcher with disk-backed cache.

Wraps `fetch-ebook-metadata` (from Calibre) and persists results to a JSON
file so re-runs are free. Used by verify_authors.py and (later) by the
OCR/metadata pipeline for the needs_lookup pile.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

DEFAULT_CACHE = Path("cleanup/cache/isbn_metadata.json")

OPF_NS = {
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
}

CANDIDATE_FETCH_PATHS = [
    "/Applications/calibre.app/Contents/MacOS/fetch-ebook-metadata",
    "/opt/homebrew/bin/fetch-ebook-metadata",
    "/usr/local/bin/fetch-ebook-metadata",
]


def find_fetcher() -> str:
    """Locate the `fetch-ebook-metadata` binary."""
    p = shutil.which("fetch-ebook-metadata")
    if p:
        return p
    for c in CANDIDATE_FETCH_PATHS:
        if Path(c).exists():
            return c
    raise FileNotFoundError(
        "fetch-ebook-metadata not found in PATH or standard macOS locations. "
        "Install Calibre.app from calibre-ebook.com or `brew install --cask calibre`."
    )


def parse_opf(opf_text: str) -> dict:
    """Parse an OPF document into a dict of relevant fields.

    Returns:
        {title, authors (list), pubdate, publisher, isbn, language,
         tags (list), series, series_index, description}.
        Missing fields are None or empty list.

    The richer fields (language/tags/series/description) are exactly the
    data `fetch-ebook-metadata` already returns in the OPF but that the
    one-click "apply ISBN metadata" flow used to throw away. Capturing them
    lets a single apply also set series, genre tags, language, and the
    blurb — the same record Calibre would have produced from a manual fetch.
    """
    result: dict = {
        "title": None,
        "authors": [],
        "pubdate": None,
        "publisher": None,
        "isbn": None,
        "language": None,
        "tags": [],
        "series": None,
        "series_index": None,
        "description": None,
    }
    if not opf_text or not opf_text.strip():
        return result
    try:
        root = ET.fromstring(opf_text)
    except ET.ParseError:
        return result

    # Locate <metadata> — could be namespaced or not.
    # IMPORTANT: don't use `or` for Element fallbacks — Elements with no
    # children evaluate to False, so a real leaf element gets treated as
    # missing. Check `is None` explicitly.
    metadata = root.find("opf:metadata", OPF_NS)
    if metadata is None:
        metadata = root.find("metadata")
    if metadata is None:
        return result

    # Title
    title_elem = metadata.find("dc:title", OPF_NS)
    if title_elem is None:
        title_elem = metadata.find("title")
    if title_elem is not None and title_elem.text:
        result["title"] = title_elem.text.strip()

    # Authors — dc:creator with role="aut" (or missing role)
    creators = metadata.findall("dc:creator", OPF_NS)
    if not creators:
        creators = metadata.findall("creator")
    for creator in creators:
        role = creator.get(f"{{{OPF_NS['opf']}}}role") or creator.get("role") or "aut"
        if role.lower() == "aut" and creator.text and creator.text.strip():
            result["authors"].append(creator.text.strip())

    # Pubdate
    date_elem = metadata.find("dc:date", OPF_NS)
    if date_elem is None:
        date_elem = metadata.find("date")
    if date_elem is not None and date_elem.text:
        result["pubdate"] = date_elem.text.strip()

    # Publisher
    pub_elem = metadata.find("dc:publisher", OPF_NS)
    if pub_elem is None:
        pub_elem = metadata.find("publisher")
    if pub_elem is not None and pub_elem.text:
        result["publisher"] = pub_elem.text.strip()

    # ISBN identifier
    identifiers = metadata.findall("dc:identifier", OPF_NS)
    if not identifiers:
        identifiers = metadata.findall("identifier")
    for ident in identifiers:
        scheme = (
            ident.get(f"{{{OPF_NS['opf']}}}scheme")
            or ident.get("scheme")
            or ""
        )
        if scheme.upper() == "ISBN" and ident.text:
            result["isbn"] = ident.text.strip()
            break

    # Language (dc:language) — first non-empty wins. Calibre returns ISO
    # codes ("eng"), which calibredb set_metadata accepts directly.
    lang_elem = metadata.find("dc:language", OPF_NS)
    if lang_elem is None:
        lang_elem = metadata.find("language")
    if lang_elem is not None and lang_elem.text and lang_elem.text.strip():
        result["language"] = lang_elem.text.strip()

    # Description / blurb (dc:description).
    desc_elem = metadata.find("dc:description", OPF_NS)
    if desc_elem is None:
        desc_elem = metadata.find("description")
    if desc_elem is not None and desc_elem.text and desc_elem.text.strip():
        result["description"] = desc_elem.text.strip()

    # Subject tags (dc:subject) — genre / topic strings, one element each.
    subjects = metadata.findall("dc:subject", OPF_NS)
    if not subjects:
        subjects = metadata.findall("subject")
    for subj in subjects:
        if subj.text and subj.text.strip():
            result["tags"].append(subj.text.strip())

    # Series + index live in OPF as Calibre <meta> hints, not dublin-core.
    #   <meta name="calibre:series" content="The Foundation Saga"/>
    #   <meta name="calibre:series_index" content="2"/>
    for meta_el in metadata.findall("opf:meta", OPF_NS) or metadata.findall("meta"):
        name = (meta_el.get("name") or "").strip().lower()
        content = (meta_el.get("content") or "").strip()
        if not content:
            continue
        if name == "calibre:series":
            result["series"] = content
        elif name == "calibre:series_index":
            try:
                result["series_index"] = float(content)
            except ValueError:
                pass

    return result


def fetch_metadata(isbn: str, fetcher_bin: str, timeout: int = 120) -> dict:
    """Call `fetch-ebook-metadata --isbn=XXX --opf`; return parsed result dict.

    The `--opf` flag is critical: without it, fetch-ebook-metadata prints a
    human-readable summary that we can't parse. With it, we get OPF XML on
    stdout which our parse_opf handles.

    Result keys:
      - status: "ok" | "no_results" | "error"
      - on "ok": title, authors, pubdate, publisher, isbn (canonical)
      - on "no_results" or "error": error (message)
    """
    try:
        proc = subprocess.run(
            [fetcher_bin, f"--isbn={isbn}", "--opf", f"--timeout={min(timeout - 10, 60)}"],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": f"timeout after {timeout}s"}
    except Exception as e:
        return {"status": "error", "error": str(e)[:200]}

    if proc.returncode != 0:
        return {
            "status": "no_results",
            "error": (proc.stderr or "").strip()[:200],
        }

    parsed = parse_opf(proc.stdout)
    if not parsed["title"] and not parsed["authors"]:
        return {
            "status": "no_results",
            "error": "fetch returned empty metadata (OPF parse yielded nothing)",
        }

    return {"status": "ok", **parsed}


def fetch_by_title(
    title: str,
    authors: list[str] | None,
    fetcher_bin: str,
    timeout: int = 120,
) -> dict:
    """Look up canonical metadata by title (+ optional authors), no ISBN.

    This is the recovery path for books that have a confident extracted
    title but no ISBN anywhere: a title/author query against the same
    providers usually *returns* the ISBN, promoting the book from the
    eyeball queue to the one-click ISBN queue.

    Result keys mirror `fetch_metadata`: status ("ok"|"no_results"|"error")
    plus the parsed OPF fields (including `isbn`) on success.
    """
    if not title or not title.strip():
        return {"status": "no_results", "error": "no title to query"}
    args = [fetcher_bin, f"--title={title}", "--opf", f"--timeout={min(timeout - 10, 60)}"]
    author_str = ", ".join(a for a in (authors or []) if a)
    if author_str:
        args.append(f"--authors={author_str}")
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": f"timeout after {timeout}s"}
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "error": str(e)[:200]}

    if proc.returncode != 0:
        return {"status": "no_results", "error": (proc.stderr or "").strip()[:200]}

    parsed = parse_opf(proc.stdout)
    if not parsed["title"] and not parsed["authors"]:
        return {"status": "no_results", "error": "title lookup returned empty metadata"}
    return {"status": "ok", **parsed}


def _title_cache_key(title: str, authors: list[str] | None) -> str:
    """Stable cache key for a title/author query (distinct from ISBN keys)."""
    author_str = ",".join(sorted(a.strip().lower() for a in (authors or []) if a))
    return f"title::{title.strip().lower()}::{author_str}"


def get_or_fetch_by_title(
    title: str,
    authors: list[str] | None,
    fetcher_bin: str,
    cache: dict,
    refresh: bool = False,
    cache_path: Path = DEFAULT_CACHE,
) -> dict:
    """Title/author lookup with the same disk-cache contract as get_or_fetch."""
    key = _title_cache_key(title, authors)
    if not refresh and key in cache:
        return cache[key]
    result = fetch_by_title(title, authors, fetcher_bin)
    result["fetched_at"] = datetime.now().isoformat(timespec="seconds")
    cache[key] = result
    save_cache(cache, cache_path)
    return result


def fetch_cover(
    isbn: str,
    fetcher_bin: str,
    dest_path: Path,
    timeout: int = 60,
) -> Path | None:
    """Download the publisher cover for `isbn` to `dest_path`.

    Used by the web UI to show the canonical cover beside the book's own
    cover — visual confirmation that an ISBN is the right one is far more
    convincing than a title-string match. Returns the path on success (a
    non-empty file was written), else None.
    """
    canonical = isbn  # caller normalizes
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            [
                fetcher_bin,
                f"--isbn={canonical}",
                f"--cover={dest_path}",
                f"--timeout={min(timeout - 10, 45)}",
            ],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, Exception):
        return None
    # fetch-ebook-metadata exits 0 and writes the file when a cover is found;
    # on no-cover it may still exit 0 but leave no (or an empty) file.
    if proc.returncode != 0:
        return None
    if dest_path.exists() and dest_path.stat().st_size > 0:
        return dest_path
    return None


def load_cache(cache_path: Path = DEFAULT_CACHE) -> dict:
    if not cache_path.exists():
        return {}
    try:
        return json.loads(cache_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def save_cache(cache: dict, cache_path: Path = DEFAULT_CACHE) -> None:
    """Atomic write: tmp file + rename so we never leave a partial cache."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_suffix(cache_path.suffix + ".tmp")
    tmp.write_text(json.dumps(cache, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(cache_path)


def get_or_fetch(
    isbn: str,
    fetcher_bin: str,
    cache: dict,
    refresh: bool = False,
    cache_path: Path = DEFAULT_CACHE,
) -> dict:
    """Lookup-with-cache. Updates cache on disk on every new fetch."""
    if not refresh and isbn in cache:
        return cache[isbn]

    result = fetch_metadata(isbn, fetcher_bin)
    result["fetched_at"] = datetime.now().isoformat(timespec="seconds")
    cache[isbn] = result
    save_cache(cache, cache_path)
    return result
