"""Mức độ ưu tiên: tác động tiềm tàng của CWE x khả năng khai thác suy từ tầng bằng chứng.

Đây là thứ tự ưu tiên cho người phân loại, không phải điểm CVSS: không đủ dữ kiện (tiền điều kiện, phạm vi, cấu hình)
để tính CVSS từ một nhãn tuân thủ.
"""

from __future__ import annotations

from rfcv.triage.models import CweGuess, Exploitability, Severity

# Tác động tiềm tàng theo CWE: 3 = lộ/ghi bộ nhớ hoặc phá xác thực, 2 = phá luồng/giảm an toàn, 1 = từ chối dịch vụ/lệch đặc tả.
IMPACT: dict[str, int] = {
    "CWE-119": 3,
    "CWE-125": 3,
    "CWE-126": 3,
    "CWE-787": 3,
    "CWE-295": 3,
    "CWE-347": 3,
    "CWE-841": 2,
    "CWE-696": 2,
    "CWE-757": 2,
    "CWE-323": 2,
    "CWE-330": 2,
    "CWE-203": 2,
    "CWE-208": 2,
    "CWE-130": 2,
    "CWE-1284": 2,
    "CWE-770": 1,
    "CWE-400": 1,
    "CWE-476": 1,
    "CWE-20": 1,
    "CWE-1068": 1,
}


def exploitability_of(tiers: frozenset[str]) -> Exploitability:
    if "T3" in tiers:
        return Exploitability.DEMONSTRATED
    if "T2" in tiers:
        return Exploitability.PLAUSIBLE
    return Exploitability.THEORETICAL


def rate(cwes: tuple[CweGuess, ...], tiers: frozenset[str]) -> tuple[Severity, Exploitability, str]:
    exp = exploitability_of(tiers)
    # Lấy CWE tác động lớn nhất trong số CWE đủ tin cậy; CWE độ tin cậy thấp chỉ tính khi không còn gì khác.
    credible = [c for c in cwes if c.confidence >= 0.5] or list(cwes)
    top = max(credible, key=lambda c: (IMPACT.get(c.cwe, 1), c.confidence))
    impact = IMPACT.get(top.cwe, 1)
    score = impact + {Exploitability.DEMONSTRATED: 1, Exploitability.PLAUSIBLE: 0, Exploitability.THEORETICAL: -1}[exp]
    if impact == 3 and exp is Exploitability.DEMONSTRATED:
        sev = Severity.CRITICAL
    elif score >= 3:
        sev = Severity.HIGH
    elif score == 2:
        sev = Severity.MEDIUM
    elif score == 1:
        sev = Severity.LOW
    else:
        sev = Severity.INFO
    return (
        sev,
        exp,
        f"tác động tiềm tàng {impact}/3 từ {top.cwe}; khả năng khai thác {exp.value} (tầng {','.join(sorted(tiers)) or '-'})",
    )
