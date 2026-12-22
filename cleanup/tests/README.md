# Cleanup test suite

Pytest-based tests for the cleanup pipeline. Most tests are pure-Python
and run in <1s. The tests that exercise the calibre-debug bridges
(`@pytest.mark.needs_calibre`) auto-skip if Calibre isn't installed.

## Running

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/pytest cleanup/tests/
```

Or, if you already have pytest available globally / in a venv:

```bash
pytest cleanup/tests/
```

Common scopes:

```bash
pytest cleanup/tests/test_trash.py        # one file
pytest cleanup/tests/ -k "fix_formats"    # by name
pytest cleanup/tests/ -m "not needs_calibre"   # skip Calibre-bound tests
pytest cleanup/tests/ -v                  # verbose
```

## The fixture library

Tests that need a Calibre library use `cleanup/tests/fixtures/library/`,
a tiny synthetic library built by `build_fixture.py`. The `fixture_library`
pytest fixture (in `conftest.py`) copies it into a per-test `tmp_path` so
mutations don't leak between runs.

Books in the fixture:

| id | title                       | formats          | notes                              |
|----|-----------------------------|------------------|------------------------------------|
| 1  | Format Prune Target         | EPUB, MOBI       | fix_formats target — drop MOBI     |
| 2  | Multi-format Heavy          | EPUB, AZW3, PDF  | fix_formats target — drop AZW3     |
| 3  | MOBI-Only Survivor          | MOBI             | safety — must NOT be flagged       |
| 4  | tmp7f3a92a4 garbage scrape  | EPUB             | audit/fix_covers garbage detection |
| 5  | Dup Source                  | EPUB             | fix_duplicates — ISBN 9780000000001|
| 6  | Dup Twin                    | EPUB             | fix_duplicates — same ISBN as #5   |

The format files are minimal but valid (real EPUB ZIPs, real PDF magic
bytes, real PDB headers for MOBI/AZW3). Calibre's metadata.db is
genuine; tests read it via direct SQLite for assertion convenience.

### Rebuilding the fixture

If you change the shape (add a book, add a format), rebuild:

```bash
python3 cleanup/tests/fixtures/build_fixture.py --rebuild
git add cleanup/tests/fixtures/
```

Requires Calibre installed locally (`calibredb` on PATH or in the
standard macOS install location). The builder uses real `calibredb add`
calls so the resulting metadata.db has correct schema + triggers.

## Markers

- `@pytest.mark.needs_calibre` — invokes `calibre-debug` against the
  fixture. Auto-skipped when Calibre is missing (`conftest.py` runs the
  check once per session). Use this for any test that spawns Calibre's
  Python interpreter, e.g. the bridges in `lib/calibre_api.py`.
- `@pytest.mark.slow` — takes more than a couple of seconds. Currently
  unused; reserved for future end-to-end tests.

## What the tests cover

| File                                       | Surface                                    |
|--------------------------------------------|--------------------------------------------|
| `test_paths.py`                            | slug derivation + per-library path resolution |
| `test_trash.py`                            | `Trash.move_book_dir`, `Trash.move_files`, manifest correctness (one row per book) |
| `test_fix_formats_detection.py`            | `fix_formats.load_targets` — MOBI-only safety, kept/prunable correctness |
| `test_trash_records_validation.py`         | `trash_records` CSV id parsing + validation refusal paths |
| `test_bridges.py` (`needs_calibre`)        | `prune_formats`, `remove_books` bridges + full `fix_formats --apply` round-trip |

## Notes

- The test suite runs against `tmp_path` copies — no test ever touches a
  real user library. The `safe_write_context` calibre-web guard is
  bypassed in tests via `--skip-check` since we own the temp library.
- pytest is the only third-party dependency. The cleanup scripts
  themselves remain stdlib-only.
