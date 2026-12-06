"""Gán CWE bằng bảng quy tắc tất định: tín hiệu (loại yêu cầu + từ khoá trong mô tả) -> CWE, kèm độ tin cậy."""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from rfcv.triage.models import CweGuess, TriageInput

CWE_NAMES: dict[str, str] = {
    "CWE-20": "Improper Input Validation",
    "CWE-119": "Improper Restriction of Operations within the Bounds of a Memory Buffer",
    "CWE-125": "Out-of-bounds Read",
    "CWE-126": "Buffer Over-read",
    "CWE-130": "Improper Handling of Length Parameter Inconsistency",
    "CWE-1284": "Improper Validation of Specified Quantity in Input",
    "CWE-770": "Allocation of Resources Without Limits or Throttling",
    "CWE-787": "Out-of-bounds Write",
    "CWE-841": "Improper Enforcement of Behavioral Workflow",
    "CWE-696": "Incorrect Behavior Order",
    "CWE-295": "Improper Certificate Validation",
    "CWE-347": "Improper Verification of Cryptographic Signature",
    "CWE-757": "Selection of Less-Secure Algorithm During Negotiation (Algorithm Downgrade)",
    "CWE-330": "Use of Insufficiently Random Values",
    "CWE-323": "Reusing a Nonce, Key Pair in Encryption",
    "CWE-208": "Observable Timing Discrepancy",
    "CWE-203": "Observable Discrepancy",
    "CWE-476": "NULL Pointer Dereference",
    "CWE-400": "Uncontrolled Resource Consumption",
    "CWE-1068": "Inconsistency Between Implementation and Documented Design",
}

_TOKEN = re.compile(r"[a-z0-9]+")


def tokens(texts: Iterable[str]) -> frozenset[str]:
    """Từ khoá chuẩn hoá: chữ thường, tách theo ký tự không phải chữ/số (gồm cả `_`), thêm bigram liền kề."""
    out: set[str] = set()
    for t in texts:
        words = _TOKEN.findall(t.lower())
        out.update(words)
        out.update(f"{a}_{b}" for a, b in itertools.pairwise(words))
    return frozenset(out)


@dataclass(frozen=True)
class CweRule:
    id: str
    cwe: str
    confidence: float
    reason: str
    applies: Callable[[TriageInput, frozenset[str]], bool]


def _kw(*words: str) -> Callable[[TriageInput, frozenset[str]], bool]:
    return lambda _inp, tok: any(w in tok for w in words)


def _kw_rtype(rtypes: str, *words: str) -> Callable[[TriageInput, frozenset[str]], bool]:
    return lambda inp, tok: inp.rtype in rtypes and any(w in tok for w in words)


RULES: tuple[CweRule, ...] = (
    CweRule(
        "W01",
        "CWE-126",
        0.8,
        "trường độ dài khai báo lớn hơn dữ liệu thật (kiểu đọc quá vùng)",
        lambda i, t: ("heartbeat" in t or "payload_length" in t) and ("length" in t or "payload" in t),
    ),
    CweRule(
        "W02",
        "CWE-130",
        0.7,
        "độ dài khai báo không khớp độ dài thực tế mà bên nhận không kiểm",
        lambda i, t: (
            ("length" in t or "len" in t) and ("mismatch" in t or "exceeds" in t or "greater" in t or "actual" in t)
        ),
    ),
    CweRule(
        "W03",
        "CWE-1284",
        0.6,
        "giới hạn kích thước/số lượng do đặc tả quy định không được kiểm",
        _kw_rtype(
            "B",
            "overflow",
            "record_overflow",
            "length_overflow",
            "exceed",
            "exceeds",
            "limit",
            "maximum",
            "above_limit",
        ),
    ),
    CweRule(
        "W04",
        "CWE-841",
        0.75,
        "thông điệp được chấp nhận sai thứ tự/trạng thái so với luồng đặc tả",
        lambda i, t: (
            i.rtype == "C"
            or any(w in t for w in ("out_of_order", "unexpected", "before_handshake", "changecipherspec", "ccs"))
        ),
    ),
    CweRule(
        "W05",
        "CWE-696",
        0.5,
        "thứ tự thao tác bắt buộc không được giữ",
        lambda i, t: i.rtype == "C" and any(w in t for w in ("before", "early", "order", "precede", "prior")),
    ),
    CweRule(
        "W06", "CWE-295", 0.7, "kiểm tra chứng chỉ thiếu hoặc sai", _kw("certificate", "x509", "chain", "hostname")
    ),
    CweRule("W07", "CWE-347", 0.65, "chữ ký không được xác minh đúng", _kw("signature", "certificateverify", "verify")),
    CweRule(
        "W08",
        "CWE-757",
        0.7,
        "chấp nhận hạ cấp thoả thuận (phiên bản/bộ mã)",
        _kw("downgrade", "fallback", "export", "downgrade_sentinel"),
    ),
    CweRule("W09", "CWE-323", 0.6, "dùng lại nonce/IV/khoá", _kw("nonce", "iv", "reuse", "reused", "retransmit")),
    CweRule(
        "W10",
        "CWE-330",
        0.5,
        "giá trị lẽ ra phải ngẫu nhiên không đạt yêu cầu",
        _kw("random", "entropy", "unpredictable"),
    ),
    CweRule(
        "W11",
        "CWE-203",
        0.55,
        "phản ứng phân biệt được theo kiểu đầu vào (oracle)",
        _kw("oracle", "padding", "bad_record_mac", "alert_distinguish"),
    ),
    CweRule(
        "W12",
        "CWE-400",
        0.45,
        "không giới hạn tài nguyên theo đặc tả",
        _kw("flood", "unbounded", "exhaust", "amplification"),
    ),
)

# Dự phòng theo loại yêu cầu khi không quy tắc nào khớp: độ tin cậy thấp có chủ ý.
_FALLBACK: dict[str, tuple[str, str]] = {
    "A": ("CWE-1068", "dữ liệu gửi đi không đúng ràng buộc đặc tả"),
    "B": ("CWE-20", "đầu vào xấu không bị từ chối/phản ứng như đặc tả yêu cầu"),
    "C": ("CWE-841", "thứ tự/trạng thái sai so với đặc tả"),
    "D": ("CWE-1068", "hành vi nội bộ lệch đặc tả"),
}


def assign_cwes(inp: TriageInput, *, max_results: int = 3) -> tuple[CweGuess, ...]:
    tok = tokens(inp.text)
    best: dict[str, CweGuess] = {}
    for r in RULES:
        if r.applies(inp, tok):
            g = CweGuess(r.cwe, CWE_NAMES[r.cwe], r.confidence, r.id, r.reason)
            if r.cwe not in best or g.confidence > best[r.cwe].confidence:
                best[r.cwe] = g
    if not best:
        cwe, why = _FALLBACK.get(inp.rtype, ("CWE-1068", "hành vi lệch đặc tả"))
        best[cwe] = CweGuess(cwe, CWE_NAMES[cwe], 0.3, "W99", why)
    # CWE-20 là cha rất chung: chỉ giữ khi không có CWE cụ thể hơn (đã đảm bảo bởi dự phòng ở trên).
    ranked = sorted(best.values(), key=lambda g: (-g.confidence, g.cwe))
    return tuple(ranked[:max_results])
