"""Tầng CVE triage: chạy sau Verdict engine, nhận VIOLATION đã kiểm chứng, xuất CWE, mức độ và CVE tương tự.

Tầng này tất định và không dùng LLM: LLM không được phép gán CWE hay mức độ (cùng nguyên tắc với nhãn). Kết quả là
gợi ý để người phân loại quyết định, không đổi nhãn và không thay cho đánh giá CVSS chính thức.
"""

from rfcv.triage.models import CveEntry, CweGuess, SimilarCve, TriageInput, TriageRecord
from rfcv.triage.pipeline import TriageConfig, triage

__all__ = ["CveEntry", "CweGuess", "SimilarCve", "TriageConfig", "TriageInput", "TriageRecord", "triage"]
