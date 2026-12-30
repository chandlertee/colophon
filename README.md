# colophon

*A colophon is the page where a book records its own publication details —
publisher, edition, ISBN. This tool curates exactly that, across an entire
Calibre library.*

AI-assisted metadata cleanup for a Calibre library. FastAPI UI plus a
background worker that grades every book on a confidence score, surfaces
low-confidence rows for one-click review, and writes accepted changes
back through `calibredb`.

It pairs with a `calibre-web` instance (the reader / OPDS UI): the two share
a Docker network and the books volume, so the reader and the cleanup workflow
can run and evolve independently.

## Topology

colophon pairs with a `calibre-web` stack over the external Docker network
`ai-net`, and reaches noetica over the host gateway:

```
  ┌───────────────────────┐     ┌───────────────────────┐
  │  reader stack         │     │  noetica              │
  │  calibre-web :8083    │     │  noetica-api :8001    │
  │  (reader / OPDS UI)   │     │  (Ollama-backed API)  │
  └──────────┬────────────┘     └──────────┬────────────┘
             │                              │
             │ shared volume + ai-net       │ host gateway :8001
             ▼                              ▼
        ┌─────────────────────────────────────────┐
        │  colophon                               │
        │  cleanup-app :8765                      │
        │  (this repo — FastAPI UI + worker)      │
        └─────────────────────────────────────────┘
```

`cleanup-app` mounts the same `BOOKS_VOLUME` as `calibre-web` at `/books`,
resolves `calibre-web` by container name over `ai-net`, and reaches the
noetica API over the host gateway at `host.docker.internal:8001`. See
[`cleanup/README.md`](cleanup/README.md) for the cleanup workflow itself —
worker passes, custom columns, the safety model.

## Quick start

```bash
# Clone the noetica sibling (the Ollama-backed AI API) next to this one
git clone https://github.com/chandlertee/noetica ../noetica

# Configure — set BOOKS_VOLUME to your Calibre library path (the same path
# your calibre-web instance serves).
cp .env.example .env
$EDITOR .env

# Bring noetica up first (it serves the AI API on :8001). You also need a
# calibre-web container on the `ai-net` network serving the same library —
# cleanup-app resolves it by name for its pre-write liveness check. Any
# calibre-web image works (e.g. linuxserver/calibre-web); join it to `ai-net`
# and point it at the same Calibre library.
( cd ../noetica && ./bin/up )

# Then this stack.
./bin/up

# First-time per-library setup — adds custom columns + initializes scoreboard
docker compose exec cleanup-app python -m cleanup.bootstrap --library /books

open http://localhost:8765/
```

The app has no login, so it only accepts connections from the machine it runs
on. To reach it from other devices on a network you trust, set
`CLEANUP_APP_BIND=0.0.0.0` in `.env`.

`./bin/down` stops just this stack; noetica and calibre-web keep running.

## Layout

```
.
├── README.md              you are here
├── docker-compose.yml     cleanup-app service
├── Dockerfile             cleanup-app image (Python + Calibre)
├── pyproject.toml
├── .env.example
├── bin/
│   ├── up                 ensure ai-net, warn if siblings absent, compose up
│   └── down               compose down
└── cleanup/
    ├── README.md          cleanup-app deep dive
    ├── app.py             FastAPI UI
    ├── worker.py          background passes (ingest → ai_metadata → … → sync)
    ├── bootstrap.py       one-time per-library setup
    ├── lib/
    │   └── ai/            book-domain prompts + schemas + noetica client
    ├── templates/         Jinja templates
    ├── static/            CSS + JS
    ├── tests/             pytest suite (≈250 tests, <10s without Calibre)
    └── legacy/            archived pre-AI CSV-pipeline scripts
```

## Tests

```bash
pip install -e '.[test]'
pytest cleanup/tests
```

The suite skips Calibre-dependent tests (`-m 'not needs_calibre'`) when
the `calibre-debug` binary isn't on PATH, so it runs cleanly on a host
without Calibre installed.
