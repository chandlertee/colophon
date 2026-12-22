"""Prompt template loader.

Templates live as `.md` files in the sibling `prompts/` directory. Uses
str.format_map with a safe-dict so a missing placeholder leaves the
literal `{name}` intact rather than raising KeyError — easier to debug
prompt-template authoring mistakes.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

_PROMPTS_DIR = Path(__file__).parent / "prompts"


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


@lru_cache(maxsize=64)
def load(name: str) -> str:
    path = _PROMPTS_DIR / f"{name}.md"
    if not path.exists():
        raise FileNotFoundError(f"prompt template not found: {path}")
    return path.read_text(encoding="utf-8")


def render(name: str, **kwargs: object) -> str:
    return load(name).format_map(_SafeDict(kwargs))
