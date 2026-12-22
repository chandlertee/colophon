"""Tests for cleanup/lib/ai/client.py.

We don't run a real noetica service for these — the test stands up a tiny
in-process FastAPI app that captures incoming headers, asserts on them, and
returns canned JSON. That gives us a real httpx round-trip while staying
fully hermetic.
"""
from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI, Header, HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from cleanup.lib.ai import AIClient, AIServiceUnauthorized  # noqa: E402


# ----- in-process fake noetica -----

class _FakeServer:
    """Minimal FastAPI + uvicorn running in a background thread.

    Yields a base URL like "http://127.0.0.1:<port>". Each test gets its
    own port so concurrent runs don't collide.
    """

    def __init__(self, require_key: str | None = None):
        self.require_key = require_key
        self.app = FastAPI()
        self.received_headers: list[dict[str, str]] = []
        self.received_bodies: list[dict] = []

        self.health_payload: dict = {
            "ok": True, "ollama_reachable": True, "models_present": {},
        }

        @self.app.get("/v1/health")
        async def health(x_api_key: str | None = Header(default=None),
                         authorization: str | None = Header(default=None)):
            self.received_headers.append({
                "x-api-key": x_api_key or "",
                "authorization": authorization or "",
            })
            return self.health_payload

        @self.app.post("/v1/llm/structured")
        async def structured(payload: dict,
                             x_api_key: str | None = Header(default=None)):
            self.received_headers.append({"x-api-key": x_api_key or ""})
            self.received_bodies.append(payload)
            if self.require_key and x_api_key != self.require_key:
                raise HTTPException(status_code=401, detail="missing or wrong key")
            return {
                "data": {
                    "title": "Dune", "authors": ["Frank Herbert"],
                    "isbn": "9780441172719", "language": "en",
                    "publisher": None, "year": 1965,
                    "confidence": 0.9, "evidence": "test", "source": "text",
                },
                "model": payload.get("model") or "default-text-model",
                "cached": False,
            }

        @self.app.post("/v1/embed")
        async def embed(payload: dict,
                        x_api_key: str | None = Header(default=None)):
            self.received_headers.append({"x-api-key": x_api_key or ""})
            return {
                "embeddings": [[0.1] * 4 for _ in payload.get("texts", [])],
                "model": payload.get("model") or "default-embed-model",
                "dim": 4,
            }

        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def __enter__(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()

        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port,
                                log_level="error", access_log=False)
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()

        for _ in range(50):
            if self._server.started:
                break
            time.sleep(0.05)
        return self

    def __exit__(self, *exc):
        if self._server:
            self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout=5)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


# ----- tests -----

def test_no_api_key_no_header_sent():
    with _FakeServer() as server:
        with AIClient(base_url=server.url, api_key="") as client:
            client.health()
    assert server.received_headers[-1]["x-api-key"] == ""


def test_api_key_is_injected_on_every_request():
    with _FakeServer() as server:
        with AIClient(base_url=server.url, api_key="my-secret") as client:
            client.health()
            client.extract_metadata(text="DUNE...")
    assert all(h["x-api-key"] == "my-secret" for h in server.received_headers)


def test_unauthorized_raises_dedicated_exception():
    with _FakeServer(require_key="correct-key") as server:
        with AIClient(base_url=server.url, api_key="wrong-key") as client:
            with pytest.raises(AIServiceUnauthorized) as exc_info:
                client.extract_metadata(text="x")
    assert "NOETICA_API_KEY" in str(exc_info.value)


def test_no_key_against_protected_server_raises_unauthorized():
    with _FakeServer(require_key="correct-key") as server:
        with AIClient(base_url=server.url, api_key="") as client:
            with pytest.raises(AIServiceUnauthorized):
                client.extract_metadata(text="x")


def test_correct_key_succeeds_against_protected_server():
    with _FakeServer(require_key="correct-key") as server:
        with AIClient(base_url=server.url, api_key="correct-key") as client:
            result = client.extract_metadata(text="x")
    assert result["title"] == "Dune"


def test_extract_metadata_sends_schema_and_prompt_to_structured():
    """The domain method renders a prompt + schema and hands them to the
    generic /v1/llm/structured primitive — noetica never sees a books-
    specific endpoint anymore."""
    with _FakeServer() as server:
        with AIClient(base_url=server.url) as client:
            client.extract_metadata(text="DUNE by Frank Herbert", embedded_isbn="9780441172719")
    body = server.received_bodies[-1]
    assert "prompt" in body and "DUNE" in body["prompt"]
    assert "response_schema" in body
    # ExtractedMetadata has these fields in its schema.
    props = body["response_schema"].get("properties", {})
    for f in ("title", "authors", "isbn", "year", "confidence"):
        assert f in props, f"expected '{f}' in response_schema properties"


def test_embed_passthrough():
    with _FakeServer() as server:
        with AIClient(base_url=server.url) as client:
            result = client.embed(["hello", "world"])
    assert result["dim"] == 4
    assert len(result["embeddings"]) == 2


def test_is_healthy_true_when_ollama_reachable_even_if_optional_model_missing():
    with _FakeServer() as server:
        server.health_payload = {
            "ok": False,
            "ollama_reachable": True,
            "models_present": {
                "llama3.1:latest": True,
                "qwen2-vl:7b": False,
                "nomic-embed-text": True,
            },
            "detail": "one or more expected models are not pulled",
        }
        with AIClient(base_url=server.url) as client:
            assert client.is_healthy() is True


def test_is_healthy_false_when_ollama_unreachable():
    with _FakeServer() as server:
        server.health_payload = {
            "ok": False, "ollama_reachable": False, "models_present": {},
            "detail": "connect failed",
        }
        with AIClient(base_url=server.url) as client:
            assert client.is_healthy() is False


def test_env_var_default(monkeypatch):
    monkeypatch.setenv("NOETICA_API_KEY", "from-env")
    import importlib

    from cleanup.lib.ai import client as client_mod

    importlib.reload(client_mod)
    try:
        assert client_mod.DEFAULT_API_KEY == "from-env"
        c = client_mod.AIClient()
        assert c.api_key == "from-env"
    finally:
        monkeypatch.delenv("NOETICA_API_KEY", raising=False)
        importlib.reload(client_mod)
