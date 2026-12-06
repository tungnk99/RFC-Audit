"""Tìm CVE tương tự: xếp hạng tất định theo CWE chung và từ khoá chung."""

from __future__ import annotations

from collections.abc import Iterable

from rfcv.triage.models import CveEntry, CweGuess, SimilarCve

W_CWE, W_TAGS, W_PROTO = 0.55, 0.35, 0.10


def rank_similar(
    cwes: tuple[CweGuess, ...],
    tags: frozenset[str],
    protocol: str,
    catalog: Iterable[CveEntry],
    *,
    top_k: int = 5,
    min_score: float = 0.2,
    exclude: frozenset[str] = frozenset(),
) -> tuple[SimilarCve, ...]:
    mine = {c.cwe for c in cwes}
    weights = {c.cwe: c.confidence for c in cwes}
    out: list[SimilarCve] = []
    for e in catalog:
        if e.cve_id in exclude:
            continue
        shared_cwes = tuple(sorted(mine & set(e.cwes)))
        cwe_part = max((weights[c] for c in shared_cwes), default=0.0)
        shared_tags = tuple(sorted(tags & e.tags))
        union = tags | e.tags
        tag_part = len(shared_tags) / len(union) if union else 0.0
        proto_part = 1.0 if protocol and e.protocol and protocol.lower() == e.protocol.lower() else 0.0
        score = W_CWE * cwe_part + W_TAGS * min(1.0, tag_part * 3) + W_PROTO * proto_part
        # Chỉ trùng giao thức thì không đủ để gọi là tương tự.
        if not shared_cwes and not shared_tags:
            continue
        if score >= min_score:
            out.append(
                SimilarCve(e.cve_id, round(score, 3), e.summary, shared_cwes, shared_tags, e.cvss_base, e.verified)
            )
    out.sort(key=lambda s: (-s.score, s.cve_id))
    return tuple(out[:top_k])
