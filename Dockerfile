# Cleanup app image — FastAPI UI + background worker that talks to noetica.
#
# Bundles Calibre (calibredb, ebook-meta, ebook-convert, fetch-ebook-metadata)
# because every worker pass that writes to the library shells out to it.
# Image is hefty (~1.5 GB after calibre) — that's the cost of having the
# tools available in-container instead of running the app on the host.

FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    NOETICA_URL=http://host.docker.internal:8001 \
    CALIBRE_WEB_URL=http://calibre-web:8083/

RUN apt-get update && apt-get install -y --no-install-recommends \
        calibre \
        poppler-utils \
        ca-certificates \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python deps first so editable-install layer doesn't bust on every code edit.
COPY pyproject.toml ./
RUN pip install --no-cache-dir .

COPY cleanup/ ./cleanup/

EXPOSE 8765

# The library path is provided at runtime via volume mount → /books.
# --no-browser because there's no graphical session inside the container.
CMD ["python", "-m", "cleanup.app", "--library", "/books", \
     "--host", "0.0.0.0", "--port", "8765", "--no-browser"]
