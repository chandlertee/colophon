"""Build a throwaway Calibre library from a subset of book ids.

The cleanup workflow runs against a whole library. To practice on a batch
(e.g. the worst 100 from `cleanup.scan`) without touching the real thing,
this copies the chosen books' folders into a fresh library directory and
rebuilds its `metadata.db` from the per-book `metadata.opf` files via
`calibredb restore_database`.

Because it rebuilds from the OPFs, the subset preserves the exact metadata
(including book ids and all the junk you want to clean) — so ids printed by
`cleanup.scan` still line up in the subset.

Requirements:
  - `calibredb` on PATH (Calibre installed).
  - Every selected book folder must contain a `metadata.opf` (Calibre writes
    these when "Save metadata in OPF" is on; this library has them for all books).

Usage:
    # ids inline
    python -m cleanup.make_subset \
        --library "/path/to/Calibre Library" \
        --dest    "/tmp/influence-subset" \
        --ids 1002,230,907,394,476

    # ids from a scan artifact (.csv / .json / .txt)
    python -m cleanup.make_subset \
        --library "/path/to/Calibre Library" \
        --dest    "/tmp/influence-subset" \
        --ids-from /tmp/worst100.csv
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path


def load_ids(inline: str | None, from_file: Path | None) -> list[int]:
    ids: list[int] = []
    if inline:
        ids += [int(x) for x in inline.replace(",", " ").split() if x.strip()]
    if from_file:
        text = from_file.read_text(encoding="utf-8")
        suffix = from_file.suffix.lower()
        if suffix == ".json":
            data = json.loads(text)
            for item in data:
                if isinstance(item, dict) and "id" in item:
                    ids.append(int(item["id"]))
                else:
                    ids.append(int(item))
        elif suffix == ".csv":
            import csv as _csv
            reader = _csv.reader(text.splitlines())
            for i, row in enumerate(reader):
                if not row:
                    continue
                cell = row[0].strip()
                if i == 0 and not cell.isdigit():  # header
                    continue
                if cell.isdigit():
                    ids.append(int(cell))
        else:  # plain text: comma/space/newline separated
            ids += [int(x) for x in text.replace(",", " ").split() if x.strip().isdigit()]
    # de-dup, preserve order
    seen: set[int] = set()
    out: list[int] = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


def copy_dir_verified(src_dir: Path, dst_dir: Path, retries: int = 4) -> list[str]:
    """Copy every file under `src_dir` into `dst_dir`, verifying each file's
    byte count matches the source and retrying on a short copy.

    This exists because a plain `shutil.copytree` off a flaky external drive
    can silently produce truncated files: a premature EOF on read isn't an
    error, so `copyfile` writes fewer bytes and returns happily. We re-read the
    destination size and retry until it matches (or give up after `retries`).

    macOS AppleDouble resource-fork stubs (`._name`) are skipped — Calibre
    doesn't need them and they only clutter the subset.

    Returns the list of relative paths that could NOT be copied intact.
    """
    failures: list[str] = []
    for src in sorted(src_dir.rglob("*")):
        rel = src.relative_to(src_dir)
        if src.is_dir():
            (dst_dir / rel).mkdir(parents=True, exist_ok=True)
            continue
        if src.name.startswith("._"):
            continue
        want = src.stat().st_size
        dst = dst_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        ok = False
        for _ in range(retries):
            try:
                shutil.copyfile(src, dst)
            except OSError:
                continue
            if dst.stat().st_size == want:
                ok = True
                break
        if not ok:
            failures.append(str(rel))
    return failures


def book_paths(library: Path, ids: list[int]) -> dict[int, str]:
    db = library / "metadata.db"
    if not db.exists():
        raise FileNotFoundError(f"metadata.db not found at {db}")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        qmarks = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT id, path FROM books WHERE id IN ({qmarks})", ids
        ).fetchall()
        return {int(r[0]): r[1] for r in rows}
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--library", required=True, type=Path, help="Source Calibre library")
    p.add_argument("--dest", required=True, type=Path, help="Destination dir for the new subset library")
    p.add_argument("--ids", default=None, help="Comma/space separated book ids")
    p.add_argument("--ids-from", type=Path, default=None, help="File of ids (.csv/.json/.txt)")
    p.add_argument("--force", action="store_true", help="Allow a non-empty --dest (merge into it)")
    args = p.parse_args(argv)

    calibredb = shutil.which("calibredb")
    if not calibredb:
        print("✗ calibredb not on PATH — install Calibre or add it to PATH.", file=sys.stderr)
        return 1

    library: Path = args.library.expanduser()
    dest: Path = args.dest.expanduser()

    ids = load_ids(args.ids, args.ids_from)
    if not ids:
        print("✗ no ids given (use --ids or --ids-from).", file=sys.stderr)
        return 1

    if dest.exists() and any(dest.iterdir()) and not args.force:
        print(f"✗ {dest} exists and is not empty (use --force to merge into it).", file=sys.stderr)
        return 1

    try:
        paths = book_paths(library, ids)
    except FileNotFoundError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1

    missing_ids = [i for i in ids if i not in paths]
    if missing_ids:
        print(f"⚠ {len(missing_ids)} id(s) not found in library and skipped: {missing_ids[:20]}")

    dest.mkdir(parents=True, exist_ok=True)

    # Library-level scaffolding restore_database expects to be present (Calibre
    # 5+ keeps a notes store and a trash store beside metadata.db, and a prefs
    # backup it rebuilds prefs/custom-column defs from). Carry them over so the
    # rebuild doesn't crash and the subset matches the source's column config.
    for name in (".calnotes", ".caltrash"):
        src_side = library / name
        dst_side = dest / name
        if src_side.is_dir() and not dst_side.exists():
            shutil.copytree(src_side, dst_side)
    prefs = library / "metadata_db_prefs_backup.json"
    if prefs.is_file() and not (dest / prefs.name).exists():
        shutil.copy2(prefs, dest / prefs.name)

    copied = 0
    no_opf: list[int] = []
    copy_failures: list[str] = []
    for bid in ids:
        rel = paths.get(bid)
        if not rel:
            continue
        src_dir = library / rel
        if not (src_dir / "metadata.opf").exists():
            no_opf.append(bid)
            continue
        dst_dir = dest / rel
        dst_dir.parent.mkdir(parents=True, exist_ok=True)
        if dst_dir.exists():
            shutil.rmtree(dst_dir)
        fails = copy_dir_verified(src_dir, dst_dir)
        if fails:
            copy_failures.extend(f"[{bid}] {f}" for f in fails)
        copied += 1

    if no_opf:
        print(f"⚠ {len(no_opf)} book(s) had no metadata.opf and were skipped: {no_opf[:20]}")
    print(f"✓ copied {copied} book folder(s) into {dest}")

    if copy_failures:
        # Refuse to build a metadata.db over truncated files — that's exactly
        # the silent-corruption failure mode this tool used to have.
        print(
            f"✗ {len(copy_failures)} file(s) could not be copied intact (size mismatch "
            f"after retries — often a flaky external drive). Aborting before the rebuild.\n"
            "  Re-run the command (the verified copy retries from scratch); if it keeps "
            "failing, check the source drive. Affected files:",
            file=sys.stderr,
        )
        for f in copy_failures[:20]:
            print(f"    {f}", file=sys.stderr)
        return 1

    print("→ rebuilding metadata.db from OPFs (calibredb restore_database)…")
    proc = subprocess.run(
        [calibredb, "--with-library", str(dest), "restore_database", "--really-do-it"],
        capture_output=True, text=True,
    )
    # restore_database prints progress to stdout; surface the tail.
    tail = (proc.stdout or "").strip().splitlines()[-5:]
    for line in tail:
        print("   " + line)
    if proc.returncode != 0:
        err = proc.stderr.strip()
        if "Another calibre program" in err or "running" in err.lower():
            print(
                "✗ restore_database is blocked: the Calibre desktop app (or a "
                "Calibre server) is running and holds a global lock.\n"
                "  The book folders are already copied into --dest. Quit Calibre, "
                "then re-run this command with --force to finish the rebuild:\n"
                f'    python -m cleanup.make_subset --library "{library}" '
                f'--dest "{dest}" --ids-from <same ids> --force',
                file=sys.stderr,
            )
        else:
            print(f"✗ restore_database failed: {err}", file=sys.stderr)
        return 1

    if not (dest / "metadata.db").exists():
        print("✗ restore_database ran but metadata.db is missing — check Calibre version.", file=sys.stderr)
        return 1

    print(f"\n✓ subset library ready: {dest}")
    print("Next:")
    print(f'  python -m cleanup.bootstrap --library "{dest}"')
    print(f'  python -m cleanup.scan      --library "{dest}" --top 100')
    print("  (then bring up the worker against this library — see README)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
