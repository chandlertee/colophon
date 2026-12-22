# Legacy cleanup pipeline

Pre-AI scripts and the CSV/dashboard flow that preceded `cleanup/app.py` +
`cleanup/worker.py`. Kept here for reference and one-off recovery; not part
of the active pipeline.

## Why these still exist

A few of these are useful as standalone tools even with the new flow in place:

- `backup_metadata.py` — force-regenerate every book's `metadata.opf` (only
  needed after direct-SQL writes; the new worker doesn't do those).
- `undo.py` — restore a `metadata.db` snapshot from `cleanup/backups/<slug>/`.

The mechanical fixers (`fix_pipes.py`, `fix_year_suffix.py`, `fix_isbns.py`,
`fix_duplicates.py`, etc.) and the CSV review surface (`serve.py`,
`apply_decisions.py`, `report.py`) are superseded by the worker passes
(`ai_metadata`, `isbn_score`, `cluster`, `ai_confirm`, `sync`) and the
FastAPI UI in `cleanup/app.py`.

## Running

Each script's `--help` still works. From the repo root:

```
python3 -m cleanup.legacy.undo --library "$LIB"
python3 -m cleanup.legacy.backup_metadata --library "$LIB" --apply
```

## History

These files have full git history under their old paths (`cleanup/<name>.py`).
See `git log --follow cleanup/legacy/<name>.py` for the move + prior commits.
