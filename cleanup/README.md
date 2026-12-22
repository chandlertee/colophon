# Calibre cleanup — AI-assisted

FastAPI web UI plus a background worker that grades every book in a Calibre
library on a confidence score, surfaces low-confidence rows for one-click
review, and writes accepted changes back through `calibredb`. All AI calls
go to a separate [noetica](https://github.com/chandlertee/noetica)
service (sibling repo), which fronts a local Ollama runtime.

State per library lives in `<library>/scoreboard.db` — a SQLite file the
worker owns and the app reads. Confidence and status are also mirrored to
six custom columns inside Calibre's own `metadata.db` so calibre-web users
see them.

## Architecture

```
                       ┌─────────────────────┐
   browser ────────────► cleanup-app  :8765  │   FastAPI UI
                       │  - inbox            │   - prioritized issues
                       │  - cluster grids    │   - one-click decisions
                       │  - cover triage     │
                       │  - categorize       │
                       │  - trash            │
                       └─────────┬───────────┘
                                 │
                       ┌─────────▼───────────┐
                       │  worker (in-proc)   │   background passes
                       │  ingest → extract → │
                       │  ai_metadata → ...  │
                       │  → sync (calibredb) │
                       └─────────┬───────────┘
                                 │
              ┌──────────────────┼──────────────────┐
              │                  │                  │
   ┌──────────▼────────┐ ┌───────▼─────────┐ ┌─────▼──────────┐
   │ Calibre library   │ │ scoreboard.db   │ │ noetica :8001  │
   │   metadata.db     │ │ (per-library    │ │  POST /v1/llm/ │
   │   book files      │ │  worker state)  │ │       structured│
   └───────────────────┘ └─────────────────┘ │  POST /v1/embed│
                                             └────────┬───────┘
                                                      │
                                             ┌────────▼───────┐
                                             │ Ollama :11434  │
                                             │ qwen2.5:7b     │
                                             │ qwen2.5vl:7b   │
                                             │ nomic-embed    │
                                             └────────────────┘
```

`noetica` is now domain-agnostic — it exposes only the generic
`/v1/llm/structured`, `/v1/embed`, and `/v1/health` primitives. All book-
specific prompts, JSON schemas, and post-processing live under
[`cleanup/lib/ai/`](lib/ai/) here.

## Prerequisites

- **Docker Desktop** (or Docker Engine + compose plugin on Linux).
- **The `noetica` repo** cloned as a sibling (`../noetica`) and running.
  Bring it up with its own `./bin/up`; the cleanup app reaches its API over
  the host gateway at `host.docker.internal:8001` (override with `NOETICA_URL`).
- **Ollama** for the AI side:
  - **Mac dev**: `brew install ollama` and run `ollama serve &` on the
    host. The `cpu` profile in noetica points containers at
    `host.docker.internal:11434`.
  - **Linux + NVIDIA**: Ollama runs in-container via noetica's `full`
    profile. Start it with `NOETICA_PROFILE=full ./bin/up` in the noetica repo.

## Quick start

```bash
# One-time
git clone https://github.com/chandlertee/noetica ../noetica
brew install ollama && ollama serve &
ollama pull qwen2.5:7b-instruct qwen2.5vl:7b nomic-embed-text

# Start the noetica API (serves the AI passes on :8001)
(cd ../noetica && ./bin/up)

cp .env.example .env
# Edit .env — set BOOKS_VOLUME to your Calibre library path.

# Bring up the cleanup app
./bin/up

# Bootstrap the library once (adds custom columns + initializes scoreboard.db)
docker compose exec cleanup-app python -m cleanup.bootstrap --library /books

# Open the UI
open http://localhost:8765/
```

The app auto-kicks a background worker pass on startup. Refresh the inbox
to watch confidence scores populate.

`./bin/down` to stop everything.

## UI pages

| Route | Purpose |
|---|---|
| `/` | Inbox — top of the priority queue. Books with `needs_attention` or low confidence sorted ascending. |
| `/cluster/{id}` | Cover-grid view of a duplicate cluster. Click a cover to pick the survivor, then Merge / Distinct / Defer. |
| `/clusters` | All open duplicate clusters. |
| `/book/{id}` | Single-book detail + AI proposal. Accept overwrites title/authors/ISBN via `calibredb`. |
| `/covers` | Cover triage — books missing or with obviously-wrong covers. |
| `/categorize` | BISAC + tag suggestions for confirmed books. |
| `/trash` | Junk candidates queued for deletion. One-click moves the whole book directory to `.cleanup-trash/`. |
| `/titles` | Title-recovery queue (filename-style titles, AI-proposed real titles). |

## Worker passes

Every pass is idempotent — it skips books whose relevant evidence block is
already fresh. Re-running is safe and cheap.

| Pass | What it does |
|---|---|
| `ingest` | Ensure every book in Calibre has a scoreboard row. |
| `extract` | Pull first-page text into a per-book cache. |
| `ai_metadata` | Call noetica for title / author / ISBN extraction. |
| `isbn_vision` | For books with no ISBN from text, render the copyright/indicia page and have the vision model read the ISBN off it (scanned PDFs, comics). |
| `isbn_fetch` | For every candidate ISBN (incl. ISBN-10/13 alternates), pull canonical metadata from `fetch-ebook-metadata`, picking the one whose title matches the extraction. When a book has no ISBN but a confident title, a title/author lookup recovers one. |
| `isbn_score` | Score each ISBN against accumulated evidence (text-match, fetched-data agreement). |
| `cluster` | Build duplicate clusters from signatures + embeddings. |
| `ai_confirm` | Triple-confirm each unconfirmed cluster — three parallel prompts must agree before `is_duplicate`. |
| `covers` | Flag missing or low-quality covers. |
| `junk_detect` | Classify suspect records — scrape artifacts, partial extractions, blank PDFs. |
| `categorize` | BISAC + AI tags for confirmed books. |
| `sync` | Write `#fix_confidence`, `#fix_status`, `#fix_reviewed`, `#fix_*` columns back into Calibre. |

Run individual passes from the CLI:

```bash
docker compose exec cleanup-app python -m cleanup.worker \
  --library /books --only ingest,extract,ai_metadata
```

AI passes degrade gracefully when noetica is unreachable — the worker
logs a warning and keeps going with the mechanical passes.

## Custom columns

`bootstrap.py` adds seven columns to Calibre's own metadata.db so the
scores are visible from calibre-web's regular table view too:

| Column | Type | Meaning |
|---|---|---|
| `#fix_confidence` | float (0–1) | Overall confidence in this row's metadata |
| `#fix_status` | enum | `untouched`, `needs_attention`, `confirmed`, `low_signal`, `junk_candidate`, `cluster_member` |
| `#fix_isbn_confidence` | float (0–1) | ISBN trust score (separate from overall) |
| `#fix_bisac` | text | Comma-separated BISAC subject codes |
| `#fix_ai_tags` | text | Comma-separated AI-generated tags |
| `#fix_notes` | comments | Human-readable evidence summary |
| `#fix_reviewed` | bool | **Human signoff** — a person verified this row is clean. Distinct from `#fix_status=confirmed`, which is the *machine's* confidence score. Set via `python -m cleanup.review --mark`, mirrored on the next `sync`. |

## Triage scan & batch cleanup

Before bringing up the AI worker, you can triage a library cheaply and carve
off a batch to practice on. None of this needs Docker, noetica, or Ollama.

```bash
# 1. Read-only scan — rank the worst metadata offenders (junk titles, file
#    paths in titles, placeholder authors, missing ISBN/covers). Safe to run
#    while calibre-web / Calibre.app are open.
python -m cleanup.scan --library "$LIB" --top 100 --csv worst100.csv --ids

# 2. Build a throwaway practice library from that batch (faithful copy —
#    same ids and metadata, rebuilt from each book's metadata.opf).
#    Calibre.app must be QUIT (it holds a global lock).
python -m cleanup.make_subset --library "$LIB" --dest /tmp/subset --ids-from worst100.csv

# 3. Bootstrap + run the full worker against the subset (see Quick start).
python -m cleanup.bootstrap --library /tmp/subset
python -m cleanup.worker    --library /tmp/subset

# 4. After you've eyeballed a book and it's good, record human signoff.
#    This is separate from the machine's #fix_status=confirmed.
python -m cleanup.review --library /tmp/subset --mark 1,2,476,1002
python -m cleanup.worker --library /tmp/subset --only sync   # push #fix_reviewed into Calibre
```

`scan` skips already-reviewed books by default (pass `--include-reviewed` to
see everything), so re-running it shows a shrinking worklist as you clean.

## Safety model

- **Writer-check**: every `calibredb`-style write goes through
  `safe_write_context()` which refuses to run if calibre-web is reachable
  at `$CALIBRE_WEB_URL` (concurrent SQLite writers risk corruption). In
  the dockerized stack this URL points at the `calibre-web` container by
  name; the cleanup app will refuse to write while calibre-web is up.
  Stop calibre-web first if you need an `--apply` batch:
  `docker compose stop calibre-web`.
- **Backups**: every write takes a WAL-aware SQLite backup into
  `cleanup/backups/<slug>/metadata-YYYYMMDD-HHMMSS.db`. The 10 most recent
  snapshots are kept; older ones are pruned. A permanent
  `metadata-baseline.db` is taken on first run and never overwritten.
- **Trash**: duplicate merges and junk-deletes never `rm` files. The
  loser's directory is moved to `<library>/.cleanup-trash/<ts>-<id>-<slug>/`
  on the same filesystem (atomic) with a `manifest.csv` recording every
  move. Empty the trash explicitly when you've verified results.

## Tests

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[test]"
.venv/bin/pytest cleanup/tests/
```

The fixture library under `cleanup/tests/fixtures/library/` is a tiny
synthetic Calibre install — most tests run in <5s without Calibre on PATH.
Tests marked `@pytest.mark.needs_calibre` exercise `calibre-debug` against
the fixture and auto-skip when the binary is missing.

## Legacy

The pre-AI pipeline (mechanical fix scripts + CSV review surface + the
`serve.py` dashboard) is preserved under `cleanup/legacy/` for reference
and one-off recovery. See [legacy/README.md](legacy/README.md). It is not
part of the active flow.
