"""Structured post-apply audit log for fix_*.py scripts.

Each --apply run can capture what it did into a JSON file under
`cleanup/logs/`. The intent is cheap, structured reversibility audit:
a record of what changed, in case something needs forensic review or
manual rollback later. The backup snapshot in `safe_write_context`
covers DB-level recovery; this log answers "which book changed and how."

Usage:
    log = AuditLog(script="fix_covers", library=library, paths=paths,
                   args=vars(args))
    try:
        db.set_metadata(bid, fields)
        log.record(bid, "set_metadata", fields=fields)
    except Exception as e:
        log.error(bid, str(e))
    log.write()  # writes the JSON and returns the path

Schema (per file):
    {
      "script": "fix_covers",
      "library": "...",
      "library_slug": "calibre-library",
      "args": { ... CLI flags ... },
      "started_at": "2026-05-17T10:00:00",
      "finished_at": "...",
      "applied": 3,
      "failed": 1,
      "changes": [{"book_id": 1987, "action": "set_metadata", ...}, ...],
      "errors":  [{"book_id": 1997, "error": "..."}, ...]
    }
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .paths import LibraryPaths


LOGS_DIR = Path("cleanup/logs")


@dataclass
class AuditLog:
    script: str
    library: Path
    paths: LibraryPaths
    args: dict[str, Any] = field(default_factory=dict)
    started_at: datetime = field(default_factory=datetime.now)
    changes: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)

    def record(self, book_id: int, action: str, **details: Any) -> None:
        """Log a successful change. `action` is a short label like
        'set_metadata', 'add_format', 'remove', 'set_cover'."""
        self.changes.append({"book_id": int(book_id), "action": action, **details})

    def error(self, book_id: int | None, message: str, **details: Any) -> None:
        """Log a failure. book_id may be None for whole-cluster errors."""
        self.errors.append({"book_id": book_id, "error": message, **details})

    def write(self, logs_dir: Path = LOGS_DIR) -> Path:
        """Flush to JSON. Filename: <script>-<slug>-<timestamp>.json."""
        logs_dir.mkdir(parents=True, exist_ok=True)
        ts = self.started_at.strftime("%Y%m%d-%H%M%S")
        out_path = logs_dir / f"{self.script}-{self.paths.slug}-{ts}.json"
        payload = {
            "script": self.script,
            "library": str(self.library),
            "library_slug": self.paths.slug,
            "args": _sanitize(self.args),
            "started_at": self.started_at.isoformat(timespec="seconds"),
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "applied": len(self.changes),
            "failed": len(self.errors),
            "changes": self.changes,
            "errors": self.errors,
        }
        out_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        return out_path


def _sanitize(d: dict[str, Any]) -> dict[str, Any]:
    """argparse Namespaces and Paths don't JSON-serialize cleanly. Coerce."""
    out: dict[str, Any] = {}
    for k, v in d.items():
        if isinstance(v, Path):
            out[k] = str(v)
        elif isinstance(v, (str, int, float, bool, type(None))):
            out[k] = v
        elif isinstance(v, (list, tuple)):
            out[k] = [str(x) if isinstance(x, Path) else x for x in v]
        else:
            out[k] = str(v)
    return out
