"""Synchronous HTTP client for noetica's generic primitives.

noetica is now domain-agnostic — it exposes only `POST /v1/llm/structured`,
`POST /v1/embed`, and `GET /v1/health`. Book-domain prompts, schemas, and
post-processing live in this package (see `extract.py`, `duplicates.py`,
`junk.py`, `categorize.py`).

The worker is synchronous (it shells out to calibredb, hashes files), so we
use `httpx.Client` rather than `AsyncClient`. Parallelism within a single
domain call (e.g. triple-confirm's three prompts) uses a small thread pool.
"""
from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)


DEFAULT_URL = os.environ.get("NOETICA_URL", "http://127.0.0.1:8001")
# Must exceed noetica's OLLAMA_TIMEOUT_SECONDS; 700 covers a 600s Ollama
# timeout plus overhead.
DEFAULT_TIMEOUT = float(os.environ.get("NOETICA_TIMEOUT", "700"))
DEFAULT_API_KEY = os.environ.get("NOETICA_API_KEY", "")


class AIServiceError(Exception):
    """Base for AI service errors."""


class AIServiceUnavailable(AIServiceError):
    """Could not reach noetica at all (network, 503)."""


class AIServiceUnauthorized(AIServiceError):
    """noetica rejected our request — usually a missing or wrong API key."""


class AISchemaError(AIServiceError):
    """noetica returned a response we couldn't validate."""


@dataclass
class AIClient:
    base_url: str = DEFAULT_URL
    timeout: float = DEFAULT_TIMEOUT
    retries: int = 1
    api_key: str = DEFAULT_API_KEY
    _client: httpx.Client | None = None

    def __enter__(self) -> AIClient:
        headers: dict[str, str] = {}
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        self._client = httpx.Client(
            base_url=self.base_url.rstrip("/"),
            timeout=httpx.Timeout(self.timeout, connect=5.0),
            headers=headers,
        )
        return self

    def __exit__(self, *exc):
        if self._client:
            self._client.close()
            self._client = None

    @property
    def http(self) -> httpx.Client:
        if self._client is None:
            raise RuntimeError("AIClient must be used as a context manager")
        return self._client

    # ----- generic transport -----

    def _call(self, method: str, path: str, **kwargs) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                resp = self.http.request(method, path, **kwargs)
            except httpx.ConnectError as e:
                last_exc = AIServiceUnavailable(f"{self.base_url}{path}: {e}")
                if attempt < self.retries:
                    time.sleep(1.0 * (2**attempt))
                    continue
                raise last_exc from e
            except httpx.TimeoutException as e:
                last_exc = AIServiceUnavailable(f"timeout: {self.base_url}{path}")
                if attempt < self.retries:
                    time.sleep(1.0 * (2**attempt))
                    continue
                raise last_exc from e

            if resp.status_code == 401:
                raise AIServiceUnauthorized(
                    f"{path} → 401 (set NOETICA_API_KEY to match noetica's): "
                    f"{resp.text[:200]}"
                )
            if resp.status_code == 503:
                try:
                    detail = resp.json().get("detail", resp.text)
                except Exception:
                    detail = resp.text
                raise AIServiceUnavailable(detail)
            if resp.status_code >= 500:
                raise AIServiceError(f"{path} → {resp.status_code}: {resp.text[:300]}")
            if resp.status_code >= 400:
                raise AIServiceError(f"{path} → {resp.status_code}: {resp.text[:300]}")
            try:
                return resp.json()
            except Exception as e:
                raise AISchemaError(f"non-JSON response from {path}: {e}") from e
        assert last_exc is not None
        raise last_exc

    # ----- public primitives -----

    def health(self) -> dict[str, Any]:
        return self._call("GET", "/v1/health")

    def is_healthy(self) -> bool:
        try:
            return bool(self.health().get("ollama_reachable"))
        except AIServiceError:
            return False

    def structured(
        self,
        prompt: str,
        response_schema: dict,
        *,
        model: str | None = None,
        images: list[str] | None = None,
        options: dict | None = None,
        max_attempts: int = 2,
        cache: bool = True,
    ) -> dict[str, Any]:
        """Call /v1/llm/structured and return the validated `data` payload."""
        body: dict[str, Any] = {
            "prompt": prompt,
            "response_schema": response_schema,
            "options": options or {"temperature": 0.0},
            "max_attempts": max_attempts,
            "cache": cache,
        }
        if model:
            body["model"] = model
        if images:
            body["images"] = images
        resp = self._call("POST", "/v1/llm/structured", json=body)
        if "data" not in resp:
            raise AISchemaError(f"/v1/llm/structured missing 'data': {resp}")
        return resp["data"]

    def embed(
        self,
        texts: list[str],
        *,
        model: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"texts": texts}
        if model:
            body["model"] = model
        return self._call("POST", "/v1/embed", json=body)

    # ----- domain methods (delegate to per-domain modules) -----
    #
    # These are thin pass-throughs so the worker keeps its existing
    # `ai.extract_metadata(...)` / `ai.confirm_duplicate(...)` API. The
    # real logic lives in extract.py, duplicates.py, junk.py, categorize.py.

    def extract_metadata(self, **kwargs) -> dict[str, Any]:
        from cleanup.lib.ai.extract import extract_metadata
        return extract_metadata(self, **kwargs)

    def confirm_duplicate(self, book_a: dict, book_b: dict) -> dict[str, Any]:
        from cleanup.lib.ai.duplicates import confirm_duplicate
        return confirm_duplicate(self, book_a, book_b)

    def scan_isbn(self, **kwargs) -> dict[str, Any]:
        from cleanup.lib.ai.isbn_scan import scan_isbn
        return scan_isbn(self, **kwargs)

    def classify_junk(self, **kwargs) -> dict[str, Any]:
        from cleanup.lib.ai.junk import classify_junk
        return classify_junk(self, **kwargs)

    def categorize(self, **kwargs) -> dict[str, Any]:
        from cleanup.lib.ai.categorize import categorize
        return categorize(self, **kwargs)


# ----- helpers for domain modules -----

def parallel_calls(funcs: list, max_workers: int = 3) -> list:
    """Run a list of zero-arg callables in parallel and return results in order.

    Used by triple-confirm to fire the three independent prompts at once.
    Errors propagate to the caller — noetica unavailability on any one
    sub-call should abort the whole multi-prompt operation.
    """
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = [ex.submit(f) for f in funcs]
        return [f.result() for f in futures]
