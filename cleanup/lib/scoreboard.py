"""SQLite-backed scoreboard for the cleanup pipeline.

One row per Calibre book; one row per duplicate cluster. All transient
state — proposed metadata, AI verdicts, evidence — lives here so we can
re-run the worker without losing partial progress and without scribbling
into Calibre until the user confirms a change.

The score is the canonical state. It is derived from the evidence JSON
by `derive_score()`. The same function drives:
  · what gets written into Calibre's `#fix_confidence` custom column
  · what the web app's inbox sorts by
  · what auto-apply gates on

Schema is intentionally narrow. Anything that's not a primary key, foreign
key, or used for sorting/filtering is stored inside the `evidence` JSON
blob to keep migrations cheap.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


SCHEMA = """
CREATE TABLE IF NOT EXISTS book (
    book_id            INTEGER PRIMARY KEY,
    score              REAL    NOT NULL DEFAULT 0.0,
    isbn_score         REAL    NOT NULL DEFAULT 0.0,
    status             TEXT    NOT NULL DEFAULT 'untouched',
    evidence_json      TEXT    NOT NULL DEFAULT '{}',
    proposed_json      TEXT    NOT NULL DEFAULT '{}',
    last_seen_at       TEXT    NOT NULL,    -- ISO timestamp
    updated_at         TEXT    NOT NULL,
    decision           TEXT    NOT NULL DEFAULT 'pending',  -- pending|accepted|rejected|deferred
    reviewed_at        TEXT    DEFAULT NULL  -- human signoff: set when a person verified this row clean; NULL = not yet
);

CREATE INDEX IF NOT EXISTS idx_book_status ON book(status);
CREATE INDEX IF NOT EXISTS idx_book_score  ON book(score);

CREATE TABLE IF NOT EXISTS cluster (
    cluster_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    signature          TEXT    NOT NULL UNIQUE,  -- normalized (title|author) key
    relationship       TEXT    NOT NULL DEFAULT 'unsure',
    ai_confidence      REAL    NOT NULL DEFAULT 0.0,
    ai_agreed          INTEGER NOT NULL DEFAULT 0,
    ai_reasonings_json TEXT    NOT NULL DEFAULT '[]',
    differences_json   TEXT    NOT NULL DEFAULT '[]',
    decision           TEXT    NOT NULL DEFAULT 'pending',
    winner_book_id     INTEGER,
    created_at         TEXT    NOT NULL,
    updated_at         TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS cluster_member (
    cluster_id INTEGER NOT NULL,
    book_id    INTEGER NOT NULL,
    score      REAL    NOT NULL DEFAULT 0.0,
    PRIMARY KEY (cluster_id, book_id),
    FOREIGN KEY (cluster_id) REFERENCES cluster(cluster_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_cluster_member_book ON cluster_member(book_id);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def init_db(path: Path) -> None:
    """Create or upgrade the scoreboard schema."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()


def _migrate(conn: sqlite3.Connection) -> None:
    """Additive, idempotent migrations for scoreboards created before a column
    existed. `CREATE TABLE IF NOT EXISTS` won't alter an existing table, so any
    column added to SCHEMA after first release needs a matching ALTER here."""
    book_cols = {r[1] for r in conn.execute("PRAGMA table_info(book)")}
    if "reviewed_at" not in book_cols:
        conn.execute("ALTER TABLE book ADD COLUMN reviewed_at TEXT DEFAULT NULL")


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    """Open a connection with sane defaults (foreign keys on, row factory)."""
    conn = sqlite3.connect(str(path), isolation_level=None)  # autocommit
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
    finally:
        conn.close()


# ----- scoring -----

# Status thresholds.
STATUS_CONFIRMED = "confirmed"
STATUS_NEEDS_ATTENTION = "needs_attention"
STATUS_LOW_SIGNAL = "low_signal"
STATUS_JUNK_CANDIDATE = "junk_candidate"
STATUS_CLUSTER_MEMBER = "cluster_member"
STATUS_UNTOUCHED = "untouched"

CONFIRMED_THRESHOLD = 0.90
NEEDS_ATTENTION_THRESHOLD = 0.50


def derive_score(evidence: dict[str, Any]) -> float:
    """Compute the overall 0-1 confidence from accumulated evidence.

    The mental model: each piece of evidence pushes the score up if it agrees
    with the others, down if it contradicts. We start at a neutral 0.4 — a
    book with no signal isn't 0 (it might be perfectly fine, we just don't
    know yet); it's "needs investigation".

    Inputs are nested under stable keys, e.g.:
        evidence = {
            "embedded": {"title": str, "authors": [...], "isbn": str|None},
            "ai":       {"title": str, "authors": [...], "isbn": str, "confidence": float},
            "fetched":  {"title": str, "authors": [...]},     # via fetch-ebook-metadata
            "isbn":     {"confidence": 0.85},
            "cover":    {"present": bool},
            "file":     {"ok": bool, "reason": str},   # structural integrity of the format file
            "junk":     {"verdict": "book|junk|uncertain", "confidence": float},
            "cluster":  {"relationship": str, "decision": str},
            "category": {"bisac": [...], "tags": [...]}
        }

    Anything missing is treated as 'no signal' (neutral).
    """
    score = 0.40
    bumps: list[float] = []

    embedded = evidence.get("embedded") or {}
    ai = evidence.get("ai") or {}
    # New evidence key: `isbn_fetched` is the canonical metadata from
    # fetch-ebook-metadata. Old `fetched` key is kept for backward compat
    # — fall through if either exists, prefer the new one.
    fetched = evidence.get("isbn_fetched") or evidence.get("fetched") or {}
    isbn = evidence.get("isbn") or {}
    cover = evidence.get("cover") or {}
    junk = evidence.get("junk") or {}
    cluster = evidence.get("cluster") or {}
    category = evidence.get("category") or {}

    # 1) AI extraction confidence — the primary signal of the whole pipeline.
    if ai:
        ai_title = (ai.get("title") or "").strip()
        ai_conf = float(ai.get("confidence", 0.0))

        # Treat empty title as a failed extraction regardless of the model's
        # self-reported confidence. Real-world: small vision models sometimes
        # return `{title: "", confidence: 0.85}` — we shouldn't let that
        # bump the score off the model's own (incorrect) optimism.
        if not ai_title:
            effective_conf = min(ai_conf, 0.20)
            bumps.append(0.30 * effective_conf)
        else:
            bumps.append(0.30 * ai_conf)

            # Successful high-confidence extraction (non-empty title +
            # conf >= 0.80) earns an extra bump. AI is the most authoritative
            # signal we have when it succeeds; the base + conf bump alone
            # caps too low to ever cross the "confirmed" threshold.
            if ai_conf >= 0.80:
                bumps.append(0.15)

            # Agreement / disagreement handling has THREE cases, not two:
            #
            #  a. AI agrees with embedded → corroboration → +0.10
            #  b. AI disagrees and is highly confident → that's a CORRECTION,
            #     which is exactly what we asked it to do. Neutral, no penalty.
            #  c. AI disagrees and is uncertain → both signals weak → -0.10
            #
            # Without this nuance, every successful AI-driven title correction
            # gets dragged below the "confirmed" threshold even though the
            # cleanup pipeline is doing its job.
            if embedded.get("title"):
                titles_match = _titles_match(embedded["title"], ai_title)
                if titles_match:
                    bumps.append(0.10)
                elif ai_conf >= 0.80:
                    pass  # confident correction — no penalty
                else:
                    bumps.append(-0.10)

    # 2) ISBN confidence (capped contribution because ISBN can be wrong)
    if isbn:
        bumps.append(0.15 * float(isbn.get("confidence", 0.0)))

    # 3) ISBN-fetched canonical metadata agreement.
    #
    # When we've successfully fetched book data BY THE ISBN and the title at
    # that ISBN matches what we extracted, that's the strongest possible
    # corroboration — an external authority confirms which book this is.
    # Mismatch is the strongest possible warning: the ISBN we have points to
    # a DIFFERENT book, so the ISBN itself is probably wrong (mined from the
    # wrong page, OCR error, or filename mix-up).
    if fetched and fetched.get("title") and ai.get("title"):
        if _titles_match(fetched["title"], ai["title"]):
            bumps.append(0.15)
        elif _titles_match(fetched["title"], embedded.get("title") or ""):
            bumps.append(0.10)
        else:
            bumps.append(-0.10)

    # 4) Cover present
    if cover.get("present"):
        bumps.append(0.05)
    elif "present" in cover:
        bumps.append(-0.05)

    # 5) Junk classifier
    if junk:
        v = junk.get("verdict")
        if v == "book":
            bumps.append(0.10 * float(junk.get("confidence", 0.0)))
        elif v == "junk":
            bumps.append(-0.40 * float(junk.get("confidence", 0.0)))
        # uncertain: no effect

    # 6) Cluster decisions
    if cluster:
        if cluster.get("decision") == "accepted":
            bumps.append(0.10)
        elif cluster.get("decision") == "rejected":
            bumps.append(0.05)
        elif cluster.get("decision") == "pending":
            bumps.append(-0.05)

    # 7) Categorized → small positive (proves we processed it cleanly)
    if category.get("bisac"):
        bumps.append(0.05)

    score = max(0.0, min(1.0, score + sum(bumps)))

    # File integrity is a hard gate, applied AFTER the metadata math: a book
    # whose format file won't open is not usable no matter how confidently we
    # identified it (truncated copy, placeholder, corrupt container). Cap the
    # score so it can never read as "confirmed" on metadata identity alone.
    file_ev = evidence.get("file") or {}
    if file_ev.get("ok") is False:
        score = min(score, 0.35)

    return round(score, 3)


def derive_status(score: float, evidence: dict[str, Any]) -> str:
    """Map score + evidence to a status enum."""
    junk = evidence.get("junk") or {}
    cluster = evidence.get("cluster") or {}

    if junk.get("verdict") == "junk":
        return STATUS_JUNK_CANDIDATE
    if cluster.get("decision") == "pending" and cluster.get("relationship") not in (
        None,
        "different-works",
    ):
        return STATUS_CLUSTER_MEMBER
    if score >= CONFIRMED_THRESHOLD:
        return STATUS_CONFIRMED
    if score >= NEEDS_ATTENTION_THRESHOLD:
        return STATUS_NEEDS_ATTENTION
    return STATUS_LOW_SIGNAL


def _titles_match(a: str, b: str, threshold: float = 0.85) -> bool:
    """Loose title equivalence — delegates to the shared `titles_match`
    helper so prefix-with-subtitle matches ("Beyond Palomar" /
    "Beyond Palomar: A Love and Rockets Book") count as the same work.
    """
    from .similarity import titles_match

    return titles_match(a, b)


# ----- accessors -----

def upsert_book(
    conn: sqlite3.Connection,
    *,
    book_id: int,
    score: float,
    isbn_score: float,
    status: str,
    evidence: dict[str, Any],
    proposed: dict[str, Any],
    now_iso: str,
) -> None:
    conn.execute(
        """
        INSERT INTO book (book_id, score, isbn_score, status, evidence_json, proposed_json,
                          last_seen_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(book_id) DO UPDATE SET
            score = excluded.score,
            isbn_score = excluded.isbn_score,
            status = excluded.status,
            evidence_json = excluded.evidence_json,
            proposed_json = excluded.proposed_json,
            last_seen_at = excluded.last_seen_at,
            updated_at = excluded.updated_at
        """,
        (
            book_id,
            score,
            isbn_score,
            status,
            json.dumps(evidence, ensure_ascii=False),
            json.dumps(proposed, ensure_ascii=False),
            now_iso,
            now_iso,
        ),
    )


def get_book(conn: sqlite3.Connection, book_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM book WHERE book_id = ?", (book_id,)).fetchone()


def merge_book_evidence(
    conn: sqlite3.Connection,
    book_id: int,
    new_evidence: dict[str, Any],
    now_iso: str,
) -> dict[str, Any]:
    """Read existing evidence, merge new keys in, write back, return the merged dict.

    Top-level keys are replaced wholesale (so an updated "ai" block replaces
    the old one). Sub-fields aren't deep-merged — that's a feature: each pass
    owns its evidence block.
    """
    row = get_book(conn, book_id)
    if row:
        merged = json.loads(row["evidence_json"] or "{}")
    else:
        merged = {}
    merged.update(new_evidence)

    score = derive_score(merged)
    status = derive_status(score, merged)
    isbn_score = float((merged.get("isbn") or {}).get("confidence", 0.0))

    proposed = json.loads(row["proposed_json"]) if row else {}

    upsert_book(
        conn,
        book_id=book_id,
        score=score,
        isbn_score=isbn_score,
        status=status,
        evidence=merged,
        proposed=proposed,
        now_iso=now_iso,
    )
    return merged


def set_proposal(
    conn: sqlite3.Connection,
    book_id: int,
    proposed: dict[str, Any],
    now_iso: str,
) -> None:
    conn.execute(
        "UPDATE book SET proposed_json = ?, updated_at = ? WHERE book_id = ?",
        (json.dumps(proposed, ensure_ascii=False), now_iso, book_id),
    )


def set_decision(
    conn: sqlite3.Connection,
    book_id: int,
    decision: str,
    now_iso: str,
) -> None:
    conn.execute(
        "UPDATE book SET decision = ?, updated_at = ? WHERE book_id = ?",
        (decision, now_iso, book_id),
    )


def set_reviewed(
    conn: sqlite3.Connection,
    book_id: int,
    reviewed: bool,
    now_iso: str,
) -> None:
    """Record (or clear) human signoff that this row is verified clean.

    `reviewed_at` is the timestamp of the signoff, or NULL when un-reviewed.
    Distinct from `status`/`score`, which are the machine's confidence — this
    is a person vouching for the row. The next `sync` pass mirrors it to the
    `#fix_reviewed` Calibre column. Upserts a minimal row if the book hasn't
    been ingested yet, so marking never silently no-ops.
    """
    row = get_book(conn, book_id)
    value = now_iso if reviewed else None
    if row is None:
        conn.execute(
            "INSERT INTO book (book_id, last_seen_at, updated_at, reviewed_at) "
            "VALUES (?, ?, ?, ?)",
            (book_id, now_iso, now_iso, value),
        )
    else:
        conn.execute(
            "UPDATE book SET reviewed_at = ?, updated_at = ? WHERE book_id = ?",
            (value, now_iso, book_id),
        )


def list_by_status(
    conn: sqlite3.Connection,
    status: str | None = None,
    limit: int = 500,
) -> list[sqlite3.Row]:
    if status:
        return conn.execute(
            "SELECT * FROM book WHERE status = ? ORDER BY score ASC LIMIT ?",
            (status, limit),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM book ORDER BY score ASC LIMIT ?",
        (limit,),
    ).fetchall()


# ----- clusters -----

def upsert_cluster(
    conn: sqlite3.Connection,
    *,
    signature: str,
    member_book_ids: list[int],
    relationship: str = "unsure",
    ai_confidence: float = 0.0,
    ai_agreed: bool = False,
    ai_reasonings: list[str] | None = None,
    differences: list[str] | None = None,
    now_iso: str,
) -> int:
    """Insert or update a cluster; returns its cluster_id."""
    row = conn.execute(
        "SELECT cluster_id FROM cluster WHERE signature = ?", (signature,)
    ).fetchone()
    if row:
        cluster_id = int(row["cluster_id"])
        conn.execute(
            """
            UPDATE cluster
            SET relationship = ?, ai_confidence = ?, ai_agreed = ?,
                ai_reasonings_json = ?, differences_json = ?, updated_at = ?
            WHERE cluster_id = ?
            """,
            (
                relationship,
                ai_confidence,
                1 if ai_agreed else 0,
                json.dumps(ai_reasonings or []),
                json.dumps(differences or []),
                now_iso,
                cluster_id,
            ),
        )
    else:
        cur = conn.execute(
            """
            INSERT INTO cluster (signature, relationship, ai_confidence, ai_agreed,
                                 ai_reasonings_json, differences_json,
                                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                signature,
                relationship,
                ai_confidence,
                1 if ai_agreed else 0,
                json.dumps(ai_reasonings or []),
                json.dumps(differences or []),
                now_iso,
                now_iso,
            ),
        )
        cluster_id = int(cur.lastrowid)

    # Rewrite membership.
    conn.execute("DELETE FROM cluster_member WHERE cluster_id = ?", (cluster_id,))
    for bid in member_book_ids:
        conn.execute(
            "INSERT INTO cluster_member (cluster_id, book_id) VALUES (?, ?)",
            (cluster_id, bid),
        )
    return cluster_id


def list_clusters(conn: sqlite3.Connection, decision: str | None = None) -> list[sqlite3.Row]:
    if decision:
        return conn.execute(
            "SELECT * FROM cluster WHERE decision = ? ORDER BY ai_confidence DESC", (decision,)
        ).fetchall()
    return conn.execute(
        "SELECT * FROM cluster ORDER BY ai_confidence DESC"
    ).fetchall()


def cluster_members(conn: sqlite3.Connection, cluster_id: int) -> list[int]:
    return [
        int(r["book_id"])
        for r in conn.execute(
            "SELECT book_id FROM cluster_member WHERE cluster_id = ?", (cluster_id,)
        ).fetchall()
    ]


def set_cluster_decision(
    conn: sqlite3.Connection,
    cluster_id: int,
    decision: str,
    winner_book_id: int | None,
    now_iso: str,
) -> None:
    conn.execute(
        """
        UPDATE cluster
        SET decision = ?, winner_book_id = ?, updated_at = ?
        WHERE cluster_id = ?
        """,
        (decision, winner_book_id, now_iso, cluster_id),
    )


# ----- meta -----

def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default
