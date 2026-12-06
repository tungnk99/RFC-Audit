"""Cầu nối miền -> tầng triage: dựng TriageInput từ nhãn cuối và bằng chứng nó dẫn tới."""

from __future__ import annotations

from collections.abc import Sequence

from rfcv.domains.rfc_protocol.payloads import T1Payload, T2StaticPayload, T2SuspiciousPayload, T3Payload
from rfcv.evidence.models import Evidence
from rfcv.evidence.verdict_engine import RequirementView, VerdictRecord
from rfcv.triage.models import TriageInput


def triage_input(
    req: RequirementView,
    verdict: VerdictRecord,
    evidence: Sequence[Evidence],
    *,
    protocol: str = "",
    rfc: str = "",
    extra_text: Sequence[str] = (),
) -> TriageInput:
    cited = [e for e in evidence if e.evidence_id in set(verdict.evidence_ids)]
    text: list[str] = [*extra_text, req.spec_ref]
    for e in cited:
        p = e.payload
        if isinstance(p, T3Payload):
            text += [p.scenario, p.oracle, p.variant, *(str(v) for v in p.observed.values())]
        elif isinstance(p, T1Payload):
            text += [p.symbol, *(a.aspect.value for a in p.aspects)]
        elif isinstance(p, T2SuspiciousPayload):
            text.append(p.rule_id)
        elif isinstance(p, T2StaticPayload):
            text.append("static_query")
    return TriageInput(
        requirement_id=verdict.requirement_id,
        rtype=req.rtype,
        modal=verdict.modal,
        label=verdict.label.value,
        tiers=frozenset(str(e.tier) for e in cited),
        text=tuple(t for t in text if t),
        protocol=protocol,
        rfc=rfc,
        evidence_ids=tuple(verdict.evidence_ids),
        verdict_rule=verdict.rule,
    )
