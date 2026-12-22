"""Triple-confirm duplicate detection.

Three independent prompts must all agree before we say "is_duplicate":

  1. Identity:     "are these the same work?" → same_work: bool
  2. Differences:  "list concrete differences" → any_substantive: bool
  3. Relationship: classify into 4 buckets

Aggregator rule:
  is_duplicate = identity.same_work
                 AND NOT differences.any_substantive
                 AND relationship != different-works
  confidence   = min(identity.confidence, relationship.confidence,
                     1 - differences-penalty)
  agreed       = all three internally consistent

The three sub-calls run in parallel — independent and the wall-clock saving
is meaningful on local hardware.
"""
from __future__ import annotations

from cleanup.lib.ai.client import parallel_calls
from cleanup.lib.ai.models import (
    BookFingerprint,
    DifferencesResp,
    DuplicateRelationship,
    IdentityResp,
    RelationshipResp,
    TripleConfirmResult,
)
from cleanup.lib.ai.prompts import render


def _fmt(book: dict, label: str) -> dict[str, str]:
    fp = BookFingerprint.model_validate(book)
    return {
        f"{label}_title": fp.title or "(none)",
        f"{label}_authors": ", ".join(fp.authors) if fp.authors else "(none)",
        f"{label}_isbn": fp.isbn or "(none)",
        f"{label}_publisher": fp.publisher or "(none)",
        f"{label}_year": str(fp.year) if fp.year else "(none)",
        f"{label}_language": fp.language or "(none)",
        f"{label}_format": fp.file_format or "(none)",
        f"{label}_size": (
            f"{fp.file_size_bytes / 1024 / 1024:.1f}MB" if fp.file_size_bytes else "(none)"
        ),
        f"{label}_sample": (fp.sample_text or "(none)")[:3000],
    }


def confirm_duplicate(client, book_a: dict, book_b: dict) -> dict:
    fmt = {**_fmt(book_a, "a"), **_fmt(book_b, "b")}
    common_opts = {"temperature": 0.0, "num_ctx": 8192}

    def _identity():
        prompt = render("confirm_duplicate_identity", **fmt)
        data = client.structured(prompt, IdentityResp.model_json_schema(), options=common_opts)
        return IdentityResp.model_validate(data)

    def _differences():
        prompt = render("confirm_duplicate_differences", **fmt)
        data = client.structured(prompt, DifferencesResp.model_json_schema(), options=common_opts)
        return DifferencesResp.model_validate(data)

    def _relationship():
        prompt = render("confirm_duplicate_relationship", **fmt)
        data = client.structured(prompt, RelationshipResp.model_json_schema(), options=common_opts)
        return RelationshipResp.model_validate(data)

    ident, diff, rel = parallel_calls([_identity, _differences, _relationship])

    signals = [
        ident.same_work,
        not diff.any_substantive,
        rel.relationship != DuplicateRelationship.different_works,
    ]
    agreed = all(signals) or not any(signals)
    is_duplicate = all(signals)

    diff_penalty = 0.10 * sum(1 for _ in diff.differences) if diff.any_substantive else 0.0
    confidence = max(0.0, min(ident.confidence, rel.confidence, 1.0 - diff_penalty))
    if not agreed:
        confidence = min(confidence, 0.5)

    return TripleConfirmResult(
        is_duplicate=is_duplicate,
        confidence=round(confidence, 3),
        relationship=rel.relationship,
        reasonings=[
            ident.reasoning,
            "; ".join(diff.differences) or "(no differences)",
            rel.reasoning,
        ],
        differences=diff.differences,
        agreed=agreed,
    ).model_dump(mode="json")
