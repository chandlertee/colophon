"""Tests for `worker.pass_ai_confirm` — the triple-confirm aggregator.

For each pending cluster, we call `ai.confirm_duplicate(anchor, other)` once
per non-anchor member. The cluster's final verdict is:

  - relationship  ← last pair's relationship (good enough; pairs tend to agree
                    when they all derive from anchor)
  - ai_confidence ← min across pairs (most conservative)
  - ai_agreed     ← True iff every pair's `is_duplicate` was True
  - reasonings    ← concatenated across pairs
  - differences   ← concatenated across pairs

We mock `ai.confirm_duplicate` and `_book_fingerprint` (the latter reads
metadata.db, which we don't want to set up for these unit tests) at the
boundary.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from cleanup import worker  # noqa: E402
from cleanup.lib import scoreboard  # noqa: E402
from cleanup.lib.ai import AIServiceError, AIServiceUnavailable  # noqa: E402


# ----- fixtures -----

@pytest.fixture
def sb_path(tmp_path: Path) -> Path:
    p = tmp_path / "scoreboard.db"
    scoreboard.init_db(p)
    return p


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """A fake library path. We mock `_book_fingerprint` to bypass the
    metadata.db read, so this just needs to exist."""
    lib = tmp_path / "lib"
    lib.mkdir()
    return lib


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _seed_cluster(
    sb_path: Path,
    cluster_id: int,
    signature: str,
    member_ids: list[int],
    *,
    decision: str = "pending",
) -> None:
    """Create a cluster row + members directly."""
    with scoreboard.connect(sb_path) as conn:
        scoreboard.upsert_cluster(
            conn,
            signature=signature,
            member_book_ids=member_ids,
            now_iso=_now(),
        )
        if decision != "pending":
            # set_cluster_decision uses the row's own auto-assigned ID — pull it.
            row = conn.execute(
                "SELECT cluster_id FROM cluster WHERE signature=?", (signature,)
            ).fetchone()
            scoreboard.set_cluster_decision(conn, int(row["cluster_id"]),
                                            decision, None, _now())


def _read_cluster(sb_path: Path, signature: str) -> dict:
    with scoreboard.connect(sb_path) as conn:
        row = conn.execute(
            "SELECT * FROM cluster WHERE signature=?", (signature,)
        ).fetchone()
    return dict(row)


def _read_member_evidence(sb_path: Path, book_id: int) -> dict:
    with scoreboard.connect(sb_path) as conn:
        row = scoreboard.get_book(conn, book_id)
    if not row:
        return {}
    return json.loads(row["evidence_json"]) if row["evidence_json"] else {}


def _verdict(**overrides):
    base = {
        "is_duplicate": True,
        "confidence": 0.95,
        "relationship": "identical",
        "reasonings": ["pair reasoning"],
        "differences": [],
        "agreed": True,
    }
    base.update(overrides)
    return base


@pytest.fixture
def patched_fingerprint(monkeypatch):
    """Stand in for `_book_fingerprint` — returns a minimal dict per id."""
    monkeypatch.setattr(
        worker, "_book_fingerprint",
        lambda conn, lib, bid: {"id": bid, "title": f"Book {bid}", "sample_text": ""},
    )


# ----- tests -----

def test_two_book_cluster_calls_ai_once(sb_path, library, patched_fingerprint):
    """Cluster of size 2 → one AI call (anchor vs 1 other)."""
    _seed_cluster(sb_path, 1, "sig|2", [1, 2])
    ai = MagicMock()
    ai.confirm_duplicate.return_value = _verdict()

    counters = worker.WorkerCounters(pass_name="ai_confirm", started_at=_now())
    worker.pass_ai_confirm(sb_path, library, ai, counters)

    assert ai.confirm_duplicate.call_count == 1
    assert counters.processed == 1


def test_n_book_cluster_calls_ai_n_minus_one_times(sb_path, library, patched_fingerprint):
    """Cluster of size 4 → 3 AI calls."""
    _seed_cluster(sb_path, 1, "sig|4", [10, 11, 12, 13])
    ai = MagicMock()
    ai.confirm_duplicate.return_value = _verdict()

    counters = worker.WorkerCounters(pass_name="ai_confirm", started_at=_now())
    worker.pass_ai_confirm(sb_path, library, ai, counters)

    assert ai.confirm_duplicate.call_count == 3
    assert counters.ai_calls == 3


def test_singleton_cluster_is_skipped(sb_path, library, patched_fingerprint):
    _seed_cluster(sb_path, 1, "sig|1", [42])
    ai = MagicMock()
    counters = worker.WorkerCounters(pass_name="ai_confirm", started_at=_now())
    worker.pass_ai_confirm(sb_path, library, ai, counters)
    ai.confirm_duplicate.assert_not_called()
    assert counters.skipped == 1


def test_agreed_all_when_every_pair_is_duplicate(sb_path, library, patched_fingerprint):
    _seed_cluster(sb_path, 1, "sig", [1, 2, 3])
    ai = MagicMock()
    ai.confirm_duplicate.return_value = _verdict(is_duplicate=True, confidence=0.92)

    worker.pass_ai_confirm(sb_path, library, ai,
                           worker.WorkerCounters(pass_name="x", started_at=_now()))

    cluster = _read_cluster(sb_path, "sig")
    assert cluster["ai_agreed"] == 1


def test_agreed_false_when_any_pair_dissents(sb_path, library, patched_fingerprint):
    _seed_cluster(sb_path, 1, "sig", [1, 2, 3])
    ai = MagicMock()
    ai.confirm_duplicate.side_effect = [
        _verdict(is_duplicate=True),
        _verdict(is_duplicate=False, confidence=0.4, relationship="different-works"),
    ]
    worker.pass_ai_confirm(sb_path, library, ai,
                           worker.WorkerCounters(pass_name="x", started_at=_now()))
    cluster = _read_cluster(sb_path, "sig")
    assert cluster["ai_agreed"] == 0


def test_ai_confidence_is_min_across_pairs(sb_path, library, patched_fingerprint):
    """The cluster's reported confidence must be the *minimum* of the
    per-pair confidences — most-conservative aggregator."""
    _seed_cluster(sb_path, 1, "sig", [1, 2, 3, 4])
    ai = MagicMock()
    ai.confirm_duplicate.side_effect = [
        _verdict(confidence=0.95),
        _verdict(confidence=0.71),  # ← min
        _verdict(confidence=0.88),
    ]
    worker.pass_ai_confirm(sb_path, library, ai,
                           worker.WorkerCounters(pass_name="x", started_at=_now()))
    cluster = _read_cluster(sb_path, "sig")
    assert cluster["ai_confidence"] == 0.71


def test_reasonings_and_differences_concatenated(sb_path, library, patched_fingerprint):
    _seed_cluster(sb_path, 1, "sig", [1, 2, 3])
    ai = MagicMock()
    ai.confirm_duplicate.side_effect = [
        _verdict(reasonings=["A-vs-B identity"], differences=["diff1"]),
        _verdict(reasonings=["A-vs-C identity"], differences=["diff2", "diff3"]),
    ]
    worker.pass_ai_confirm(sb_path, library, ai,
                           worker.WorkerCounters(pass_name="x", started_at=_now()))
    cluster = _read_cluster(sb_path, "sig")
    reasonings = json.loads(cluster["ai_reasonings_json"])
    diffs = json.loads(cluster["differences_json"])
    assert reasonings == ["A-vs-B identity", "A-vs-C identity"]
    assert diffs == ["diff1", "diff2", "diff3"]


def test_per_member_evidence_records_cluster_membership(sb_path, library, patched_fingerprint):
    """Every cluster member gets `evidence.cluster` so derive_score can use it."""
    _seed_cluster(sb_path, 1, "sig", [10, 11])
    ai = MagicMock()
    ai.confirm_duplicate.return_value = _verdict(confidence=0.91, relationship="identical")

    worker.pass_ai_confirm(sb_path, library, ai,
                           worker.WorkerCounters(pass_name="x", started_at=_now()))
    for bid in (10, 11):
        ev = _read_member_evidence(sb_path, bid)
        assert ev["cluster"]["ai_confidence"] == 0.91
        assert ev["cluster"]["relationship"] == "identical"
        assert ev["cluster"]["agreed"] is True
        assert ev["cluster"]["decision"] == "pending"


def test_per_pair_error_does_not_abort_cluster(sb_path, library, patched_fingerprint):
    """A single 5xx on one pair should not destroy the whole cluster verdict
    — record the error and keep going. (Triple-confirm tolerates noise.)"""
    _seed_cluster(sb_path, 1, "sig", [1, 2, 3])
    ai = MagicMock()
    ai.confirm_duplicate.side_effect = [
        _verdict(confidence=0.9),
        AIServiceError("ollama 500"),
    ]
    counters = worker.WorkerCounters(pass_name="x", started_at=_now())
    worker.pass_ai_confirm(sb_path, library, ai, counters)

    cluster = _read_cluster(sb_path, "sig")
    assert counters.errors == 1
    # Cluster still recorded with the verdict from the successful pair.
    assert cluster["ai_confidence"] == 0.9


def test_unavailable_aborts_entire_pass(sb_path, library, patched_fingerprint):
    """Connection failure → return immediately, leave remaining clusters
    pending for the next run."""
    _seed_cluster(sb_path, 1, "cluster-a", [1, 2])
    _seed_cluster(sb_path, 2, "cluster-b", [3, 4])
    ai = MagicMock()
    ai.confirm_duplicate.side_effect = AIServiceUnavailable("connect failed")

    counters = worker.WorkerCounters(pass_name="x", started_at=_now())
    worker.pass_ai_confirm(sb_path, library, ai, counters)

    # Only the first cluster's first pair attempted.
    assert ai.confirm_duplicate.call_count == 1
    assert counters.errors == 1


def test_does_not_reprocess_already_decided_clusters(sb_path, library, patched_fingerprint):
    """Only clusters with decision='pending' should be sent to the AI.
    Accepted/rejected/deferred clusters are skipped (the user already chose)."""
    _seed_cluster(sb_path, 1, "decided-cluster", [1, 2], decision="accepted")
    _seed_cluster(sb_path, 2, "pending-cluster", [3, 4])  # pending
    ai = MagicMock()
    ai.confirm_duplicate.return_value = _verdict()

    worker.pass_ai_confirm(sb_path, library, ai,
                           worker.WorkerCounters(pass_name="x", started_at=_now()))
    # Only the pending cluster's single pair.
    assert ai.confirm_duplicate.call_count == 1
