"""Calibre Python API bridge via `calibre-debug -c`.

`calibredb` (the CLI) refuses to write when Calibre.app is open, AND it
takes one subprocess per command. For multi-step operations like a
cluster merge (add_format × N, set_field × M, remove_books) we run a
single in-process Python script through `calibre-debug` instead:

  - One subprocess for the whole merge transaction (faster).
  - Calls calibre.library.db's `new_api` directly, the same API the
    desktop GUI uses for Edit Metadata → Merge Books.
  - No CLI-side "another calibre is running" check (the desktop check
    still applies, so callers MUST gate this with the safety pre-check
    in `lib/safety.py`).

The bridge is intentionally narrow: one function, `merge_cluster`,
that does exactly what fix_duplicates needs. Adding more operations
should follow the same JSON-in / JSON-out shape.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from pathlib import Path
from typing import Any


CANDIDATE_PATHS = [
    "/Applications/calibre.app/Contents/MacOS/calibre-debug",
    "/opt/homebrew/bin/calibre-debug",
    "/usr/local/bin/calibre-debug",
]


class CalibreAPIError(Exception):
    """calibre-debug invocation failed."""


def find_calibre_debug() -> str:
    onpath = shutil.which("calibre-debug")
    if onpath:
        return onpath
    for candidate in CANDIDATE_PATHS:
        if Path(candidate).exists():
            return candidate
    raise FileNotFoundError(
        "calibre-debug not found in PATH or standard macOS locations. "
        "Install Calibre.app from calibre-ebook.com or `brew install --cask calibre`."
    )


# Python script run inside calibre-debug. Reads a JSON payload from
# stdin, performs the merge, and prints a single JSON result line.
# Kept as a string (not a .py file) so it travels with the bridge.
_MERGE_SCRIPT = textwrap.dedent("""
    import json, sys, traceback
    from pathlib import Path
    from calibre.library import db as _open_db

    payload = json.loads(sys.stdin.read())
    library     = payload["library"]
    survivor_id = int(payload["survivor_id"])
    loser_ids   = [int(x) for x in payload["loser_ids"]]
    field_fills = payload.get("field_fills") or {}     # {name: value}
    formats_add = payload.get("formats_to_add") or []  # [{"fmt":..., "path":...}]

    result = {
        "ok": False, "formats_added": 0, "fields_set": [],
        "losers_removed": [], "warnings": [], "error": None,
    }
    try:
        lib = _open_db(library).new_api
        # ---- field fills (survivor only) ----
        for name, value in field_fills.items():
            try:
                lib.set_field(name, {survivor_id: value})
                result["fields_set"].append(name)
            except Exception as e:
                result["warnings"].append(f"set_field {name!r}: {e!s}")
        # ---- add formats ----
        survivor_have = set(lib.formats(survivor_id, verify_formats=False) or ())
        for entry in formats_add:
            fmt = entry["fmt"]
            path = entry["path"]
            if fmt in survivor_have:
                continue
            try:
                with open(path, "rb") as fh:
                    lib.add_format(survivor_id, fmt, fh, replace=False)
                survivor_have.add(fmt)
                result["formats_added"] += 1
            except Exception as e:
                result["warnings"].append(
                    f"add_format {fmt} from {path}: {e!s}"
                )
        # ---- remove losers ----
        # permanent=True: caller has already moved each loser's book
        # directory into our .cleanup-trash, so Calibre's own .caltrash
        # would be redundant. remove_books tolerates missing files.
        present = [bid for bid in loser_ids if lib.has_id(bid)]
        already_gone = [bid for bid in loser_ids if not lib.has_id(bid)]
        if present:
            lib.remove_books(set(present), permanent=True)
        result["losers_removed"] = present
        if already_gone:
            result["warnings"].append(
                f"loser ids not in DB (already removed?): {already_gone}"
            )
        result["ok"] = True
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        result["traceback"] = traceback.format_exc()

    sys.stdout.write("\\n__MERGE_RESULT__" + json.dumps(result) + "__END__\\n")
""").strip()


def merge_cluster(
    *,
    library: Path,
    survivor_id: int,
    loser_ids: list[int],
    field_fills: dict[str, str] | None = None,
    formats_to_add: list[dict[str, str]] | None = None,
    calibre_debug_bin: str | None = None,
) -> dict[str, Any]:
    """Run the merge inside calibre-debug.

    Returns the result dict from the in-process script. Always includes
    `ok`, `formats_added`, `fields_set`, `losers_removed`, `warnings`,
    `error`.

    Raises CalibreAPIError if calibre-debug itself failed to launch or
    didn't return a recognisable result block.
    """
    bin_path = calibre_debug_bin or find_calibre_debug()
    payload = {
        "library": str(library),
        "survivor_id": survivor_id,
        "loser_ids": loser_ids,
        "field_fills": field_fills or {},
        "formats_to_add": formats_to_add or [],
    }
    proc = subprocess.run(
        [bin_path, "-c", _MERGE_SCRIPT],
        input=json.dumps(payload),
        capture_output=True, text=True, timeout=600,
    )
    # The script wraps its JSON between sentinels so any Calibre warnings
    # on stdout don't break parsing.
    out = proc.stdout
    start = out.find("__MERGE_RESULT__")
    end = out.find("__END__", start)
    if start < 0 or end < 0:
        raise CalibreAPIError(
            f"calibre-debug returned no result block. "
            f"exit={proc.returncode} stderr={proc.stderr[-500:]!r} "
            f"stdout={out[-500:]!r}"
        )
    body = out[start + len("__MERGE_RESULT__") : end]
    return json.loads(body)


# Bulk format removal. `calibredb remove_format` only takes one book per
# subprocess call, which scales badly when pruning MOBI/AZW3 across
# hundreds of books. This bridge calls db.new_api.remove_formats once
# for the whole plan.
_PRUNE_FORMATS_SCRIPT = textwrap.dedent("""
    import json, sys, traceback
    from calibre.library import db as _open_db

    payload = json.loads(sys.stdin.read())
    library = payload["library"]
    plan    = payload["plan"]  # {book_id: [FMT, FMT, ...]} — uppercase formats

    result = {"ok": False, "removed": {}, "warnings": [], "error": None}
    try:
        lib = _open_db(library).new_api
        # new_api.remove_formats wants {book_id: set(fmts_uppercase)}.
        # It returns the removal map of what it actually removed.
        normalized = {int(bid): set(fmts) for bid, fmts in plan.items() if fmts}
        if not normalized:
            result["ok"] = True
        else:
            removed = lib.remove_formats(normalized)
            # `removed` is {book_id: set(fmts)} of what got removed.
            for bid, fmts in (removed or {}).items():
                result["removed"][str(bid)] = sorted(fmts)
            # Surface any requested books that the API silently skipped
            # (e.g., the book id no longer exists, or the format wasn't
            # actually attached).
            for bid, fmts in normalized.items():
                got = set(result["removed"].get(str(bid), ()))
                missed = sorted(fmts - got)
                if missed:
                    result["warnings"].append(
                        f"book {bid}: requested {sorted(fmts)} but removed {sorted(got)}"
                    )
            result["ok"] = True
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        result["traceback"] = traceback.format_exc()

    sys.stdout.write("\\n__PRUNE_RESULT__" + json.dumps(result) + "__END__\\n")
""").strip()


# Drop one or more book records from the library. Files on disk should
# already be relocated by the caller (Trash.move_book_dir for garbage
# cleanup; merge_cluster does its own dir trashing for duplicate losers).
# remove_books(permanent=True) does not try to re-trash anything itself.
_REMOVE_BOOKS_SCRIPT = textwrap.dedent("""
    import json, sys, traceback
    from calibre.library import db as _open_db

    payload = json.loads(sys.stdin.read())
    library   = payload["library"]
    book_ids  = [int(x) for x in payload["book_ids"]]

    result = {"ok": False, "removed": [], "skipped": [], "warnings": [], "error": None}
    try:
        lib = _open_db(library).new_api
        present = [bid for bid in book_ids if lib.has_id(bid)]
        skipped = [bid for bid in book_ids if not lib.has_id(bid)]
        if present:
            lib.remove_books(set(present), permanent=True)
        result["removed"] = present
        result["skipped"] = skipped
        if skipped:
            result["warnings"].append(
                f"book ids not in DB (already removed?): {skipped}"
            )
        result["ok"] = True
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        result["traceback"] = traceback.format_exc()

    sys.stdout.write("\\n__REMOVE_RESULT__" + json.dumps(result) + "__END__\\n")
""").strip()


def remove_books(
    *,
    library: Path,
    book_ids: list[int],
    calibre_debug_bin: str | None = None,
) -> dict[str, Any]:
    """Remove the given book records from the DB in one calibre-debug call.

    Assumes the caller has already relocated any files worth keeping
    (the typical pattern: move <library>/<path>/ into .cleanup-trash/
    BEFORE calling this so the DB and disk state stay coupled).

    Returns {ok, removed, skipped, warnings, error}.
    """
    bin_path = calibre_debug_bin or find_calibre_debug()
    payload = {"library": str(library), "book_ids": list(book_ids)}
    proc = subprocess.run(
        [bin_path, "-c", _REMOVE_BOOKS_SCRIPT],
        input=json.dumps(payload),
        capture_output=True, text=True, timeout=600,
    )
    out = proc.stdout
    start = out.find("__REMOVE_RESULT__")
    end = out.find("__END__", start)
    if start < 0 or end < 0:
        raise CalibreAPIError(
            f"calibre-debug returned no result block. "
            f"exit={proc.returncode} stderr={proc.stderr[-500:]!r} "
            f"stdout={out[-500:]!r}"
        )
    body = out[start + len("__REMOVE_RESULT__") : end]
    return json.loads(body)


# Bulk metadata write. calibredb set_metadata is one subprocess per book;
# for a 700-row recover_titles apply that's 10+ minutes of spawn overhead.
# This bridge collects all field writes into one in-process transaction.
#
# `plan` is `{book_id: {field_name: string_value}}`. The bridge handles
# per-field translation from string form (calibredb-compatible) to the
# Python types new_api.set_field expects:
#
#   title       str  -> str
#   authors     "A & B"  -> ("A", "B")  (tuple of author names)
#   pubdate     ISO str  -> datetime
#   publisher   str  -> str
#   identifiers "isbn:9780...,asin:B0..."  -> {"isbn": "9780...", "asin": "B0..."}
#
# Any other field is passed through as-is. set_field is synchronous in
# calibre's new_api so no explicit commit is needed.
_SET_METADATA_BULK_SCRIPT = textwrap.dedent("""
    import json, sys, traceback
    from collections import defaultdict
    from calibre.library import db as _open_db

    payload = json.loads(sys.stdin.read())
    library = payload["library"]
    plan    = payload["plan"]   # {book_id_str: {field: string_value}}

    result = {"ok": False, "applied": [], "fields_written": {},
              "warnings": [], "errors": [], "error": None}

    def _parse_identifiers(s):
        out = {}
        for chunk in (s or "").split(","):
            chunk = chunk.strip()
            if not chunk or ":" not in chunk:
                continue
            k, v = chunk.split(":", 1)
            k = k.strip().lower()
            v = v.strip()
            if k and v:
                out[k] = v
        return out

    def _parse_authors(s):
        parts = [a.strip() for a in (s or "").split("&")]
        return tuple(p for p in parts if p)

    def _parse_pubdate(s):
        if not s:
            return None
        try:
            from calibre.utils.date import parse_date
            return parse_date(s)
        except Exception:
            return None  # caller will surface as a warning

    try:
        lib = _open_db(library).new_api
        present = set(lib.all_book_ids())

        # Pivot plan to {field_name: {book_id: typed_value}}.
        # Skip book ids that aren't in the library (caller's source CSV
        # may be stale).
        by_field = defaultdict(dict)
        skipped_books = []
        for bid_str, fields in plan.items():
            bid = int(bid_str)
            if bid not in present:
                skipped_books.append(bid)
                continue
            for field_name, raw_value in fields.items():
                if field_name == "authors":
                    value = _parse_authors(raw_value)
                    if not value:
                        result["warnings"].append(
                            f"book {bid}: empty authors after parse, skipping"
                        )
                        continue
                elif field_name == "identifiers":
                    value = _parse_identifiers(raw_value)
                    if not value:
                        result["warnings"].append(
                            f"book {bid}: empty identifiers after parse, skipping"
                        )
                        continue
                elif field_name == "pubdate":
                    parsed = _parse_pubdate(raw_value)
                    if parsed is None:
                        result["warnings"].append(
                            f"book {bid}: pubdate {raw_value!r} not parseable, skipping"
                        )
                        continue
                    value = parsed
                else:
                    value = raw_value
                by_field[field_name][bid] = value

        if skipped_books:
            result["warnings"].append(
                f"book ids not in DB (stale CSV?): {sorted(skipped_books)}"
            )

        # One set_field call per field, with the {book_id: value} map.
        # set_field returns the set of books actually changed.
        changed_books = set()
        for field_name, book_id_map in by_field.items():
            if not book_id_map:
                continue
            try:
                changed = lib.set_field(field_name, book_id_map)
                # set_field returns affected book_ids set (may include
                # extras: e.g. setting author triggers author_sort updates).
                # We only count the ones we asked for.
                requested = set(book_id_map)
                actually = requested & set(changed or ())
                changed_books |= requested  # caller cares about WHAT they asked for
                result["fields_written"][field_name] = sorted(requested)
                # Surface no-ops (e.g., requested value equals current value).
                noop = requested - set(changed or ())
                if noop:
                    result["warnings"].append(
                        f"set_field {field_name!r}: noop for book ids {sorted(noop)} "
                        f"(value matched existing)"
                    )
            except Exception as e:
                result["errors"].append(
                    f"set_field {field_name!r}: {type(e).__name__}: {e}"
                )

        result["applied"] = sorted(changed_books)
        result["ok"] = not result["errors"]
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        result["traceback"] = traceback.format_exc()

    sys.stdout.write("\\n__BULK_META_RESULT__" + json.dumps(result) + "__END__\\n")
""").strip()


def set_metadata_bulk(
    *,
    library: Path,
    plan: dict[int, dict[str, str]],
    calibre_debug_bin: str | None = None,
) -> dict[str, Any]:
    """Write metadata for many books in one calibre-debug subprocess.

    `plan` shape: ``{book_id: {field_name: string_value}}``.
    String values use calibredb CLI conventions (authors joined with
    ' & ', identifiers as 'type:value,type:value'); the bridge handles
    translation to new_api types.

    Returns ``{ok, applied, fields_written, warnings, errors, error}``.
    Raises CalibreAPIError if calibre-debug itself failed to launch or
    didn't return a recognisable result block.
    """
    bin_path = calibre_debug_bin or find_calibre_debug()
    payload = {
        "library": str(library),
        "plan": {str(bid): fields for bid, fields in plan.items()},
    }
    proc = subprocess.run(
        [bin_path, "-c", _SET_METADATA_BULK_SCRIPT],
        input=json.dumps(payload),
        capture_output=True, text=True, timeout=600,
    )
    out = proc.stdout
    start = out.find("__BULK_META_RESULT__")
    end = out.find("__END__", start)
    if start < 0 or end < 0:
        raise CalibreAPIError(
            f"calibre-debug returned no result block. "
            f"exit={proc.returncode} stderr={proc.stderr[-500:]!r} "
            f"stdout={out[-500:]!r}"
        )
    body = out[start + len("__BULK_META_RESULT__") : end]
    return json.loads(body)


# Cover removal for the cover-review reject flow. Trashing cover.jpg
# alone isn't enough — calibre tracks books.has_cover separately, so
# the DB stays stale until we explicitly clear it via new_api.set_cover.
_REMOVE_COVERS_SCRIPT = textwrap.dedent("""
    import json, sys, traceback
    from calibre.library import db as _open_db

    payload = json.loads(sys.stdin.read())
    library  = payload["library"]
    book_ids = [int(x) for x in payload["book_ids"]]

    result = {"ok": False, "removed": [], "skipped": [],
              "warnings": [], "error": None}
    try:
        lib = _open_db(library).new_api
        present = [bid for bid in book_ids if lib.has_id(bid)]
        skipped = [bid for bid in book_ids if not lib.has_id(bid)]
        if present:
            # set_cover({bid: None}) clears the cover and flips has_cover.
            # Calibre also removes the cover.jpg file on disk as a side
            # effect — that's fine because the caller already trashed
            # any copy worth keeping.
            lib.set_cover({bid: None for bid in present})
        result["removed"] = present
        result["skipped"] = skipped
        if skipped:
            result["warnings"].append(
                f"book ids not in DB (stale call?): {skipped}"
            )
        result["ok"] = True
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        result["traceback"] = traceback.format_exc()

    sys.stdout.write("\\n__REMOVE_COVERS_RESULT__" + json.dumps(result) + "__END__\\n")
""").strip()


def remove_covers(
    *,
    library: Path,
    book_ids: list[int],
    calibre_debug_bin: str | None = None,
) -> dict[str, Any]:
    """Clear covers for the listed books (has_cover→0, cover.jpg removed).

    Used by the /api/reject_cover endpoint. Caller is expected to have
    already trashed cover.jpg into .cleanup-trash/ if a recovery copy
    is wanted; new_api.set_cover(None) removes calibre's working copy.

    Returns {ok, removed, skipped, warnings, error}.
    """
    bin_path = calibre_debug_bin or find_calibre_debug()
    payload = {"library": str(library), "book_ids": list(book_ids)}
    proc = subprocess.run(
        [bin_path, "-c", _REMOVE_COVERS_SCRIPT],
        input=json.dumps(payload),
        capture_output=True, text=True, timeout=600,
    )
    out = proc.stdout
    start = out.find("__REMOVE_COVERS_RESULT__")
    end = out.find("__END__", start)
    if start < 0 or end < 0:
        raise CalibreAPIError(
            f"calibre-debug returned no result block. "
            f"exit={proc.returncode} stderr={proc.stderr[-500:]!r} "
            f"stdout={out[-500:]!r}"
        )
    body = out[start + len("__REMOVE_COVERS_RESULT__") : end]
    return json.loads(body)


def prune_formats(
    *,
    library: Path,
    plan: dict[int, list[str]],
    calibre_debug_bin: str | None = None,
) -> dict[str, Any]:
    """Remove the listed formats from each book in a single in-process call.

    `plan` is `{book_id: [FMT, FMT, ...]}` with format names uppercase
    (e.g. "MOBI", "AZW3"). Calibre's `remove_formats` deletes both the DB
    entry and the on-disk file; the caller is responsible for trash/backup
    of the file BEFORE calling this if a recovery path is wanted.

    Returns the result dict with keys: `ok`, `removed` ({book_id: [fmts]}),
    `warnings`, `error`. Raises CalibreAPIError if calibre-debug itself
    failed to launch or didn't return a recognisable result block.
    """
    bin_path = calibre_debug_bin or find_calibre_debug()
    payload = {
        "library": str(library),
        "plan": {str(bid): list(fmts) for bid, fmts in plan.items()},
    }
    proc = subprocess.run(
        [bin_path, "-c", _PRUNE_FORMATS_SCRIPT],
        input=json.dumps(payload),
        capture_output=True, text=True, timeout=600,
    )
    out = proc.stdout
    start = out.find("__PRUNE_RESULT__")
    end = out.find("__END__", start)
    if start < 0 or end < 0:
        raise CalibreAPIError(
            f"calibre-debug returned no result block. "
            f"exit={proc.returncode} stderr={proc.stderr[-500:]!r} "
            f"stdout={out[-500:]!r}"
        )
    body = out[start + len("__PRUNE_RESULT__") : end]
    return json.loads(body)
