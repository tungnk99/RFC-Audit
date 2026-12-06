"""Điểm vào của tầng triage."""

from __future__ import annotations

from dataclasses import dataclass

from rfcv.common.hashing import content_hash
from rfcv.triage.cwe import RULES, assign_cwes, tokens
from rfcv.triage.models import TriageInput, TriageRecord
from rfcv.triage.severity import IMPACT, rate
from rfcv.triage.similar import rank_similar
from rfcv.triage.sources import CveSource, OfflineCatalog

TRIAGE_VERSION = content_hash({"cwe_rules": [[r.id, r.cwe, r.confidence] for r in RULES], "impact": IMPACT})


@dataclass(frozen=True)
class TriageConfig:
    source: CveSource | None = None  # mặc định: danh mục ngoại tuyến đi kèm
    top_k: int = 5
    min_score: float = 0.2
    # Mã CVE bị loại khỏi tra cứu: kiểm chứng ngược cần giấu chính CVE đang kiểm để khỏi rò đáp án.
    exclude: frozenset[str] = frozenset()


def triage(inp: TriageInput, config: TriageConfig | None = None) -> TriageRecord | None:
    """None khi đầu vào không phải VIOLATION: triage không bao giờ chạy trên nhãn chưa kiểm chứng."""
    cfg = config or TriageConfig()
    if inp.label != "VIOLATION" or not inp.evidence_ids:
        return None
    cwes = assign_cwes(inp)
    severity, exp, why = rate(cwes, inp.tiers)
    source = cfg.source or OfflineCatalog.load()
    tags = tokens(inp.text)
    cands = source.candidates([c.cwe for c in cwes], sorted(tags))
    similar = rank_similar(
        cwes, tags, inp.protocol, cands, top_k=cfg.top_k, min_score=cfg.min_score, exclude=cfg.exclude
    )
    notes: list[str] = []
    if cwes[0].rule == "W99":
        notes.append("CWE chỉ suy từ loại yêu cầu (độ tin cậy thấp): không quy tắc từ khoá nào khớp")
    if any(not s.verified for s in similar):
        notes.append("có CVE lấy từ danh mục tuyển tay chưa đối chiếu NVD (verified=false)")
    return TriageRecord(
        inp.requirement_id, cwes, severity, exp, why, similar, inp.evidence_ids, TRIAGE_VERSION, tuple(notes)
    )
