"""Book-domain AI logic for the cleanup app.

noetica provides only generic primitives (`/v1/llm/structured`, `/v1/embed`,
`/v1/health`). All book-specific prompts, JSON schemas, and post-processing
live in this package and run client-side. Adding a new domain (movies,
music) means a sibling package, not a new noetica route.

Public surface:
    AIClient                — context-managed sync client
    AIServiceError          — base exception
    AIServiceUnavailable    — network / 503 / timeout
    AIServiceUnauthorized   — missing or wrong API key (401)
    AISchemaError           — noetica returned something we couldn't validate
"""
from cleanup.lib.ai.client import (
    AIClient,
    AISchemaError,
    AIServiceError,
    AIServiceUnauthorized,
    AIServiceUnavailable,
)

__all__ = [
    "AIClient",
    "AIServiceError",
    "AIServiceUnavailable",
    "AIServiceUnauthorized",
    "AISchemaError",
]
