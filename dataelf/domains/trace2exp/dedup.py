"""Lightweight BulletpointAnalyzer for periodic Playbook deduplication (pure numpy, 0 extra deps)."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from .playbook import Bullet, EvidenceRef, Playbook, SectionName

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]")

_EN_STOPWORDS: frozenset[str] = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by",
    "can", "do", "does", "for", "from", "had", "has", "have", "if", "in",
    "into", "is", "it", "its", "may", "no", "not", "of", "on", "or", "other",
    "same", "so", "such", "than", "that", "the", "their", "them", "then",
    "there", "these", "they", "this", "to", "was", "were", "when", "where",
    "which", "while", "will", "with", "without", "you", "your",
})


class DedupReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    merged_pairs: list[tuple[str, str, float]] = Field(default_factory=list)
    active_before: int = 0
    active_after: int = 0


class PruneReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pruned_ids: list[str] = Field(default_factory=list)
    active_before: int = 0
    active_after: int = 0


def _tokenize(text: str) -> list[str]:
    raw_toks = _TOKEN_RE.findall(text.lower())
    toks = [t for t in raw_toks if t not in _EN_STOPWORDS and (len(t) > 1 or "\u4e00" <= t <= "\u9fff")]
    # Add character 2-grams for CJK robustness
    cjk_chars = [t for t in toks if len(t) == 1 and "\u4e00" <= t <= "\u9fff"]
    cjk_bigrams = [cjk_chars[i] + cjk_chars[i + 1] for i in range(max(0, len(cjk_chars) - 1))]
    return toks + cjk_bigrams


def wilson_lower_bound(helpful: int, harmful: int, z: float = 1.96) -> float:
    """95% Wilson score lower bound for a bullet's empirical helpfulness rate.

    Prevents high-traffic net-positive bullets (e.g. +859/-432, 66.5% helpful across
    1,291 trials -> WLB=0.639) from being unfairly ranked below untested +0/-0 bullets
    (WLB=0.0) or noisy +1/-0 bullets (WLB=0.207), while still penalizing low-rate
    or harmful rules cleanly.
    """
    n = max(0, helpful) + max(0, harmful)
    if n == 0:
        return 0.0
    p = max(0, helpful) / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    margin = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)
    return max(0.0, (center - margin) / denom)


def _tfidf_cosine_matrix(texts: list[str]) -> np.ndarray:
    n = len(texts)
    if n <= 1:
        return np.ones((n, n), dtype=np.float32)
    docs = [Counter(_tokenize(t)) for t in texts]
    df: Counter[str] = Counter()
    for d in docs:
        for tok in d:
            df[tok] += 1
    vocab = {tok: i for i, tok in enumerate(df.keys())}
    if not vocab:
        return np.eye(n, dtype=np.float32)
    mat = np.zeros((n, len(vocab)), dtype=np.float32)
    for r, d in enumerate(docs):
        total = sum(d.values()) or 1
        for tok, cnt in d.items():
            idf = math.log((1.0 + n) / (1.0 + df[tok])) + 1.0
            mat[r, vocab[tok]] = (cnt / total) * idf
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    mat /= norms
    return mat @ mat.T


def _merge_evidence(dst: list[EvidenceRef], src: list[EvidenceRef]) -> list[EvidenceRef]:
    by_rec: dict[str, EvidenceRef] = {
        e.record_id: EvidenceRef(record_id=e.record_id, pointers=list(e.pointers), quote=e.quote)
        for e in dst
    }
    for e in src:
        if e.record_id in by_rec:
            existing = by_rec[e.record_id]
            existing.pointers = list(dict.fromkeys(existing.pointers + e.pointers))
            if not existing.quote and e.quote:
                existing.quote = e.quote
        else:
            by_rec[e.record_id] = EvidenceRef(record_id=e.record_id, pointers=list(e.pointers), quote=e.quote)
    return list(by_rec.values())


def deduplicate_playbook(
    playbook: Playbook,
    *,
    cosine_threshold: float = 0.72,
    jaccard_threshold: float = 0.62,
) -> DedupReport:
    """Merge semantically redundant active bullets within each section."""
    active_before = len(playbook.active_bullets())
    by_section: dict[SectionName, list[Bullet]] = defaultdict(list)
    for b in playbook.active_bullets():
        by_section[b.section].append(b)

    merged_pairs: list[tuple[str, str, float]] = []
    mutated = False

    for _, bullets in by_section.items():
        if len(bullets) <= 1:
            continue
        # Rank higher-utility / richer bullets first so they survive as canonical anchors
        bullets.sort(
            key=lambda b: (
                round(wilson_lower_bound(b.helpful, b.harmful), 6),
                b.helpful - b.harmful,
                len(b.evidence),
                len(b.content),
            ),
            reverse=True,
        )
        sim_mat = _tfidf_cosine_matrix([b.content for b in bullets])
        tok_sets = [set(_tokenize(b.content)) for b in bullets]

        dropped_local: set[int] = set()
        for i in range(len(bullets)):
            if i in dropped_local:
                continue
            keeper = bullets[i]
            for j in range(i + 1, len(bullets)):
                if j in dropped_local:
                    continue
                cos = float(sim_mat[i, j])
                union = len(tok_sets[i] | tok_sets[j]) or 1
                jacc = len(tok_sets[i] & tok_sets[j]) / union
                if cos >= cosine_threshold or jacc >= jaccard_threshold:
                    dup = bullets[j]
                    keeper.helpful += dup.helpful
                    keeper.harmful += dup.harmful
                    keeper.evidence = _merge_evidence(keeper.evidence, dup.evidence)
                    dup.status = "deprecated"
                    dropped_local.add(j)
                    merged_pairs.append((keeper.bullet_id, dup.bullet_id, round(max(cos, jacc), 3)))
                    mutated = True

    if mutated:
        playbook.version += 1

    return DedupReport(
        merged_pairs=merged_pairs,
        active_before=active_before,
        active_after=len(playbook.active_bullets()),
    )


def enforce_capacity(
    playbook: Playbook,
    *,
    max_active_bullets: int = 60,
    max_bullets_per_section: int = 25,
    protected_ids: set[str] | None = None,
) -> PruneReport:
    """Enforce per-section and global active bullet limits by deprecating lowest-utility bullets.

    Ranking uses the 95% Wilson score lower bound on empirical helpfulness combined with
    log-scaled net positive volume, corroborated evidence count, and grace-period protection
    for newly added bullets in ``protected_ids``.
    """
    active_before = len(playbook.active_bullets())
    protected = protected_ids or set()
    pruned: list[str] = []

    def _utility_key(b: Bullet) -> tuple[int, float, float, int, int]:
        # Higher tuple = more valuable (kept first); lowest pruned first
        is_protected = 1 if b.bullet_id in protected else 0
        wlb = wilson_lower_bound(b.helpful, b.harmful)
        net_volume = math.log1p(max(0, b.helpful - b.harmful))
        seq_num = int(b.bullet_id.split("-")[1]) if "-" in b.bullet_id else 0
        return (is_protected, round(wlb, 6), round(net_volume, 4), len(b.evidence), seq_num)

    # 1. Always deprecate strongly net-harmful bullets (harmful >= 3 and harmful > helpful)
    for b in playbook.active_bullets():
        if b.bullet_id not in protected and b.harmful >= 3 and b.harmful > b.helpful:
            b.status = "deprecated"
            pruned.append(b.bullet_id)

    # 2. Enforce per-section cap
    by_sec: dict[str, list[Bullet]] = defaultdict(list)
    for b in playbook.active_bullets():
        by_sec[b.section].append(b)
    for _, sec_bullets in by_sec.items():
        if len(sec_bullets) <= max_bullets_per_section:
            continue
        sec_bullets.sort(key=_utility_key, reverse=True)
        for victim in sec_bullets[max_bullets_per_section:]:
            victim.status = "deprecated"
            pruned.append(victim.bullet_id)

    # 3. Enforce global max_active_bullets cap
    active_now = playbook.active_bullets()
    if len(active_now) > max_active_bullets:
        active_now.sort(key=_utility_key, reverse=True)
        for victim in active_now[max_active_bullets:]:
            victim.status = "deprecated"
            pruned.append(victim.bullet_id)

    if pruned:
        playbook.version += 1

    return PruneReport(
        pruned_ids=pruned,
        active_before=active_before,
        active_after=len(playbook.active_bullets()),
    )
