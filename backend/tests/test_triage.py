"""Kiểm thử tầng CVE triage: quy tắc CWE, mức độ, xếp hạng CVE tương tự, cổng nhãn, và kiểm chứng ngược trên CVE cũ."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from rfcv.triage import TriageConfig, TriageInput, triage
from rfcv.triage.models import Exploitability, Severity
from rfcv.triage.sources import ChainedSource, NvdClient, OfflineCatalog, parse_nvd

KNOWN = Path(__file__).parents[1] / "adapters" / "tls13" / "validation" / "known_cves.yaml"
ORDER = [Severity.INFO, Severity.LOW, Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL]


def inp(rtype: str, text: list[str], *, label: str = "VIOLATION", tiers: set[str] | None = None) -> TriageInput:
    return TriageInput(
        "R-1", rtype, "MUST", label, frozenset(tiers or {"T3"}), tuple(text), protocol="tls", evidence_ids=("ev1",)
    )


@pytest.mark.parametrize("label", ["COMPLIANT", "NEEDS_REVIEW", "UNVERIFIABLE"])
def test_only_violation_is_triaged(label: str) -> None:
    assert triage(inp("B", ["x"], label=label)) is None


def test_violation_without_evidence_is_not_triaged() -> None:
    bare = TriageInput("R", "B", "MUST", "VIOLATION", frozenset({"T3"}))
    assert triage(bare) is None


def test_fallback_is_low_confidence_and_noted() -> None:
    rec = triage(inp("D", ["nothing recognisable"]))
    assert rec is not None
    assert rec.cwes[0].rule == "W99" and rec.cwes[0].confidence < 0.5
    assert any("độ tin cậy thấp" in n for n in rec.notes)


def test_exploitability_follows_tier() -> None:
    base = ["heartbeat payload length greater than actual"]
    assert triage(inp("B", base, tiers={"T3"})).exploitability is Exploitability.DEMONSTRATED  # type: ignore[union-attr]
    assert triage(inp("B", base, tiers={"T2"})).exploitability is Exploitability.PLAUSIBLE  # type: ignore[union-attr]
    assert triage(inp("B", base, tiers={"T1"})).exploitability is Exploitability.THEORETICAL  # type: ignore[union-attr]


def test_memory_disclosure_demonstrated_is_critical_but_theoretical_is_lower() -> None:
    base = ["heartbeat payload length greater than actual"]
    hi = triage(inp("B", base, tiers={"T3"}))
    lo = triage(inp("B", base, tiers={"T1"}))
    assert hi is not None and lo is not None
    assert hi.severity is Severity.CRITICAL
    assert ORDER.index(lo.severity) < ORDER.index(hi.severity)


def test_deterministic_and_versioned() -> None:
    a, b = triage(inp("C", ["ccs early"])), triage(inp("C", ["ccs early"]))
    assert a == b and a is not None and a.triage_version.startswith("sha256:")
    assert a.to_json()["requirement_id"] == "R-1"


def test_exclude_hides_cve() -> None:
    i = inp("C", ["changecipherspec out of order early before handshake"])
    assert "CVE-2014-0224" in {s.cve_id for s in triage(i).similar_cves}  # type: ignore[union-attr]
    hidden = triage(i, TriageConfig(exclude=frozenset({"CVE-2014-0224"})))
    assert hidden is not None and "CVE-2014-0224" not in {s.cve_id for s in hidden.similar_cves}


NVD_FAKE: dict[str, Any] = {
    "vulnerabilities": [
        {
            "cve": {
                "id": "CVE-2099-0001",
                "descriptions": [{"lang": "en", "value": "ChangeCipherSpec accepted early"}],
                "weaknesses": [
                    {"description": [{"lang": "en", "value": "CWE-841"}, {"lang": "en", "value": "NVD-CWE-Other"}]}
                ],
                "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 7.4}}]},
            }
        }
    ]
}


def test_nvd_parse_and_chain_prefers_first_source() -> None:
    entries = parse_nvd(NVD_FAKE)
    assert entries[0].cwes == ("CWE-841",) and entries[0].cvss_base == 7.4 and entries[0].verified
    urls: list[str] = []

    def fetch(url: str) -> dict[str, Any]:
        urls.append(url)
        return NVD_FAKE

    src = ChainedSource(NvdClient(fetch), OfflineCatalog.load())
    rec = triage(inp("C", ["ccs early out of order"]), TriageConfig(source=src))
    assert rec is not None and "CVE-2099-0001" in {s.cve_id for s in rec.similar_cves}
    assert all("cweId=CWE-" in u for u in urls)


def _cases() -> list[dict[str, Any]]:
    return yaml.safe_load(KNOWN.read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["id"])
def test_backtest_known_cves(case: dict[str, Any]) -> None:
    """CWE dự đoán phải giao với CWE công khai; CVE đích phải đứng đầu khi có trong danh mục (kiểm tra thu hồi) và khi bị
    giấu (rò rỉ đáp án) triage vẫn chạy được và không trả chính nó."""
    i = TriageInput(
        case["id"],
        case["rtype"],
        "MUST",
        "VIOLATION",
        frozenset({"T3"}),
        tuple(case["text"]),
        protocol="tls",
        rfc=case["rfc"],
        evidence_ids=("ev1",),
    )
    rec = triage(i)
    assert rec is not None
    assert {c.cwe for c in rec.cwes} & set(case["expect_cwes"]), [c.cwe for c in rec.cwes]
    assert ORDER.index(rec.severity) >= ORDER.index(Severity(case["expect_severity_at_least"]))
    assert rec.similar_cves[0].cve_id == case["cve"]
    blind = triage(i, TriageConfig(exclude=frozenset({case["cve"]})))
    assert blind is not None and case["cve"] not in {s.cve_id for s in blind.similar_cves}


def test_domain_bridge_builds_input_from_real_verdict() -> None:
    from helpers import REQ, as_evidence, t3
    from rfcv.domains.rfc_protocol.payloads import Outcome
    from rfcv.domains.rfc_protocol.rules import ProtocolRequirement
    from rfcv.domains.rfc_protocol.triage_input import triage_input
    from rfcv.evidence.verdict_engine import Label, StopReason, decide

    req = ProtocolRequirement(REQ, "B", "MUST", required_variants=frozenset({"boundary:record.length=16641"}))
    ev = [as_evidence(t3(outcome=Outcome.FAIL, refs=(Outcome.PASS,)))]
    verdict = decide(req, ev, StopReason.SUFFICIENT)
    assert verdict.label is Label.VIOLATION
    rec = triage(triage_input(req, verdict, ev, protocol="tls", rfc="RFC8446"))
    assert (
        rec is not None
        and rec.exploitability is Exploitability.DEMONSTRATED
        and rec.evidence_ids == verdict.evidence_ids
    )
