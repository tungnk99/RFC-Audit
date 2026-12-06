"""Kiểu dữ liệu của tầng triage (thuần dữ liệu, không I/O)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class Severity(StrEnum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    INFO = "INFO"


class Exploitability(StrEnum):
    DEMONSTRATED = "DEMONSTRATED"  # T3: đã chạy thật trên bản triển khai, có nhân chứng
    PLAUSIBLE = "PLAUSIBLE"  # T2 đã kiểm định: phân tích tĩnh thấy đường vi phạm
    THEORETICAL = "THEORETICAL"  # chỉ T1 hoặc không rõ


@dataclass(frozen=True)
class TriageInput:
    """Mọi thứ triage cần về một VIOLATION đã kiểm chứng. Miền dựng cái này từ nhãn và bằng chứng (domain bridge).

    `text` là các chuỗi mô tả hành vi bị vi phạm (câu RFC, tên kịch bản, biến thể, ký hiệu hàm); triage tách từ khoá từ đó.
    """

    requirement_id: str
    rtype: str  # A: ràng buộc dữ liệu gửi đi, B: phản ứng với đầu vào xấu, C: thứ tự/trạng thái, D: hành vi nội bộ
    modal: str
    label: str
    tiers: frozenset[str]  # tầng của bằng chứng dẫn tới nhãn
    text: tuple[str, ...] = ()
    protocol: str = ""
    rfc: str = ""  # ví dụ "RFC8446"
    evidence_ids: tuple[str, ...] = ()
    verdict_rule: str = ""


@dataclass(frozen=True)
class CweGuess:
    cwe: str  # "CWE-841"
    name: str
    confidence: float  # 0..1, theo bảng quy tắc, không phải xác suất đã hiệu chỉnh
    rule: str
    reason: str


@dataclass(frozen=True)
class CveEntry:
    cve_id: str
    summary: str
    cwes: tuple[str, ...]
    tags: frozenset[str] = frozenset()
    products: tuple[str, ...] = ()
    protocol: str = ""
    cvss_base: float | None = None
    # Mục tuyển tay hay đã đối chiếu với NVD. Mục chưa đối chiếu vẫn dùng được nhưng báo cáo ghi rõ.
    verified: bool = False


@dataclass(frozen=True)
class SimilarCve:
    cve_id: str
    score: float
    summary: str
    shared_cwes: tuple[str, ...]
    shared_tags: tuple[str, ...]
    cvss_base: float | None
    verified: bool


@dataclass(frozen=True)
class TriageRecord:
    requirement_id: str
    cwes: tuple[CweGuess, ...]
    severity: Severity
    exploitability: Exploitability
    severity_reason: str
    similar_cves: tuple[SimilarCve, ...]
    evidence_ids: tuple[str, ...] = ()
    triage_version: str = ""
    notes: tuple[str, ...] = field(default=())

    def to_json(self) -> dict[str, object]:
        return {
            "requirement_id": self.requirement_id,
            "cwes": [
                {"cwe": c.cwe, "name": c.name, "confidence": c.confidence, "rule": c.rule, "reason": c.reason}
                for c in self.cwes
            ],
            "severity": self.severity.value,
            "exploitability": self.exploitability.value,
            "severity_reason": self.severity_reason,
            "similar_cves": [
                {
                    "cve_id": s.cve_id,
                    "score": s.score,
                    "summary": s.summary,
                    "shared_cwes": list(s.shared_cwes),
                    "shared_tags": list(s.shared_tags),
                    "cvss_base": s.cvss_base,
                    "verified": s.verified,
                }
                for s in self.similar_cves
            ],
            "evidence_ids": list(self.evidence_ids),
            "triage_version": self.triage_version,
            "notes": list(self.notes),
        }
