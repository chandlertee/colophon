"""String and content similarity utilities for clustering.

Pure-Python first: rapidfuzz/imagehash are imported lazily so the rest of the
project keeps working if they aren't installed yet (e.g. mechanical-only
passes on a fresh checkout).

The clustering strategy:

  1. Normalize title + author surname. Same normalized signature → candidate
     cluster.
  2. For candidates, refine with content embedding cosine similarity (≥ 0.92
     stays in cluster). Falls back to first-page text similarity if no
     embeddings.
  3. Cover perceptual hash similarity can pull books into a cluster even when
     titles disagree (translated reprints).
  4. ISBN is a weak tiebreaker — used only if both sides have isbn confidence
     ≥ SUSPECT_THRESHOLD.

Anything that survives this passes into the AI triple-confirm.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# ----- text normalization -----

_STOPWORDS_LEAD = {"the", "a", "an"}
_APOSTROPHE_RE = re.compile(r"['’ʼ`]")          # strip apostrophes IN PLACE (don't → dont)
_PUNCT_RE = re.compile(r"[^\w\s]+", re.UNICODE)  # other punctuation → space
_WS_RE = re.compile(r"\s+")
_PAREN_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")


def normalize_title(s: str | None) -> str:
    """Lowercase, strip accents, drop punctuation, leading articles, parentheticals."""
    if not s:
        return ""
    s = _PAREN_RE.sub(" ", s)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower()
    # Apostrophes are stripped (don't → dont) so contractions match unbroken forms.
    s = _APOSTROPHE_RE.sub("", s)
    s = _PUNCT_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()
    parts = s.split()
    if parts and parts[0] in _STOPWORDS_LEAD:
        parts = parts[1:]
    return " ".join(parts)


def normalize_author(s: str | None) -> str:
    """For matching: take the surname (last whitespace-separated token)."""
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().strip()
    s = _PUNCT_RE.sub(" ", s)
    tokens = s.split()
    return tokens[-1] if tokens else ""


def signature(title: str | None, authors: list[str]) -> str:
    """A normalized title|author-surname signature used as cluster key.

    Author component is the *sorted* set of surnames so co-authored books
    map together regardless of name order.
    """
    t = normalize_title(title)
    surnames = sorted({normalize_author(a) for a in (authors or []) if a})
    return f"{t}|{','.join(surnames)}"


def titles_match(a: str | None, b: str | None) -> bool:
    """Decide whether two title strings refer to the same work.

    More forgiving than `ratio(...) >= 0.85` alone — also matches the case
    where one title is a *prefix* of the other (the common "X" vs "X: A Long
    Subtitle" pattern that fetch-ebook-metadata returns from external
    sources). Requires at least 2 shared tokens so single-word coincidences
    ("Avengers", "Batman", "Dune") don't slip through.

    Returns False on empty input — keeps the call site simple (no need to
    null-check before comparing).
    """
    if not a or not b:
        return False
    na = normalize_title(a)
    nb = normalize_title(b)
    if not na or not nb:
        return False
    # Fast path: very similar by token-set ratio.
    if ratio(na, nb) >= 0.85:
        return True
    # Prefix containment: the shorter title's tokens are the leading run of
    # the longer title's tokens. Real example: "Beyond Palomar" / "Beyond
    # Palomar: A Love and Rockets Book". Require >=2 tokens in the shorter
    # title to filter out series-name-only matches ("Avengers", "Batman").
    sa = na.split()
    sb = nb.split()
    if not sa or not sb:
        return False
    shorter, longer = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    if len(shorter) >= 2 and longer[:len(shorter)] == shorter:
        return True
    return False


def ratio(a: str, b: str) -> float:
    """Token-level Jaccard. Cheap fallback when rapidfuzz isn't available."""
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    try:
        from rapidfuzz.fuzz import token_set_ratio  # type: ignore

        return token_set_ratio(a, b) / 100.0
    except ImportError:
        ta, tb = set(a.split()), set(b.split())
        return len(ta & tb) / len(ta | tb) if (ta | tb) else 0.0


# ----- embedding similarity -----

def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# ----- cover hashing -----

def perceptual_hash(image_path: str) -> str | None:
    """64-bit pHash as a hex string, or None if imagehash isn't installed
    or the image can't be read."""
    try:
        from PIL import Image  # type: ignore
        import imagehash  # type: ignore
    except ImportError:
        return None
    try:
        with Image.open(image_path) as im:
            return str(imagehash.phash(im))
    except Exception:
        return None


def phash_distance(a: str | None, b: str | None) -> int | None:
    """Hamming distance between two hex pHash strings. None on missing input."""
    if not a or not b:
        return None
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except ValueError:
        return None


PHASH_SAME_THRESHOLD = 6   # ≤6 bits different → covers very likely the same image
PHASH_SIMILAR_THRESHOLD = 12  # ≤12 → similar enough to be the same edition


# ----- cluster builder -----

@dataclass
class ClusterCandidate:
    book_id: int
    title: str
    authors: list[str]
    isbn_canonical: str | None
    isbn_confidence: float
    sample_text: str = ""
    embedding: list[float] | None = None
    cover_phash: str | None = None
    extra: dict = field(default_factory=dict)

    def signature(self) -> str:
        return signature(self.title, self.authors)


EMBED_THRESHOLD = 0.92


def build_clusters(
    candidates: list[ClusterCandidate],
    *,
    embedding_threshold: float = EMBED_THRESHOLD,
    isbn_trust_threshold: float = 0.70,
) -> list[list[int]]:
    """Group candidates into clusters using title/author signature as the primary
    bucket, then refining by embedding or cover similarity.

    Returns: list of clusters, each a list of book_ids. Singletons are dropped.
    """
    # Bucket by signature first.
    by_sig: dict[str, list[ClusterCandidate]] = {}
    for c in candidates:
        sig = c.signature()
        if not sig.strip("|,"):
            continue  # nothing to match on
        by_sig.setdefault(sig, []).append(c)

    clusters: list[list[int]] = []

    for sig, group in by_sig.items():
        if len(group) < 2:
            continue
        # Within a bucket, all members already share normalized title+author.
        # If embeddings are present, drop any member whose cosine to the bucket
        # centroid is below threshold — that filters out same-title-different-book.
        if all(c.embedding for c in group):
            centroid = _centroid([c.embedding for c in group if c.embedding])
            kept = [c for c in group if cosine(c.embedding or [], centroid) >= embedding_threshold]
        else:
            # No embeddings yet — fall back to text Jaccard against the longest sample.
            longest = max(group, key=lambda c: len(c.sample_text or ""))
            kept = [
                c for c in group
                if not c.sample_text
                or not longest.sample_text
                or ratio(c.sample_text[:2000], longest.sample_text[:2000]) >= 0.40
            ]
        if len(kept) < 2:
            continue
        clusters.append([c.book_id for c in kept])

    # Second pass: cover-hash clustering for items with covers but no signature match.
    # (Useful for translated reprints whose titles differ but covers are the same image.)
    cover_clusters = _cluster_by_phash(candidates)
    for cc in cover_clusters:
        if len(cc) < 2:
            continue
        # Avoid duplicating an existing cluster: if all members are already covered, skip.
        already = set(b for cluster in clusters for b in cluster)
        new_members = [b for b in cc if b not in already]
        if len(new_members) >= 2:
            clusters.append(new_members)

    return clusters


def _centroid(vecs: list[list[float]]) -> list[float]:
    if not vecs:
        return []
    dim = len(vecs[0])
    out = [0.0] * dim
    for v in vecs:
        for i, x in enumerate(v):
            out[i] += x
    return [x / len(vecs) for x in out]


def _cluster_by_phash(candidates: list[ClusterCandidate]) -> list[list[int]]:
    """Group by pHash within PHASH_SAME_THRESHOLD bits."""
    with_phash = [c for c in candidates if c.cover_phash]
    if len(with_phash) < 2:
        return []

    # Greedy linkage: O(n²) but n is small (covers only).
    clusters: list[list[ClusterCandidate]] = []
    for c in with_phash:
        placed = False
        for cl in clusters:
            d = phash_distance(c.cover_phash, cl[0].cover_phash)
            if d is not None and d <= PHASH_SAME_THRESHOLD:
                cl.append(c)
                placed = True
                break
        if not placed:
            clusters.append([c])

    return [[m.book_id for m in cl] for cl in clusters if len(cl) >= 2]
