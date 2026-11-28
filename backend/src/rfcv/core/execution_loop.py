"""Execution loop: hub điều phối vòng điều tra cho một yêu cầu (thiết kế chính, Hình 4; tài liệu phối hợp agent).

Hub này không biết miền: kiểu nhiệm vụ, đích, vai trò Planner, quy ước phản biện và bộ quy tắc kết luận đều lấy từ
registry (domain pack) hoặc được truyền vào lúc dựng.

Bất biến:
- không tự sinh nhiệm vụ: chỉ chuyển nhiệm vụ Planner chọn từ danh mục đã đăng ký;
- ghi Trace log trước khi chuyển; agent không gọi nhau, mọi giao việc đi qua đây;
- không agent nào ghi bằng chứng: TaskHandler (thành phần tất định) đưa đầu ra qua cổng rồi mới ghi;
- quyết định "đủ chưa" đến từ Verdict engine; nhãn tạm thuộc `critique_before` (mặc định COMPLIANT) phải qua một lần
  phản biện sạch;
- dừng khi hết ngân sách (BUDGET) hoặc cùng nhiệm vụ lặp lần thứ ba không có bằng chứng mới (LOOP).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import time
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, cast

from pydantic import BaseModel

from rfcv.agents.schemas import Critique, Explanation, PlanAction, TaskSpec
from rfcv.core.advisor import adherence, advise, situation_from_context
from rfcv.core.blackboard import HypothesisBoard
from rfcv.core.budget import BudgetTracker, LoopDetector, RequirementBudget
from rfcv.core.context_builder import ContextBuilder, summarize_evidence, to_jsonable
from rfcv.core.envelope import Envelope, EnvelopeFactory, MessageKind
from rfcv.core.episodic_memory import EpisodicMemory
from rfcv.core.ifc import Labeled, TrustLabel
from rfcv.core.policy import PolicyStore
from rfcv.core.reflexion import FailureKind, ReflexionMemory
from rfcv.core.runner import RoleOutcome, RoleRunner
from rfcv.evidence.models import Evidence
from rfcv.evidence.repository import EvidenceRepository, TraceSink
from rfcv.evidence.verdict_engine import (
    RequirementView,
    RuleSet,
    StopReason,
    SufficiencyReport,
    VerdictRecord,
    assess,
    decide,
)
from rfcv.gates.output_gate import check_explanation
from rfcv.gates.tool_gateway import ToolSession
from rfcv.plugins import current_registry
from rfcv.spi import LoopPolicy, TaskDefinition

HUB = "execution_loop"
MAX_LOGGED_OUTPUT_CHARS = 6000
PRIOR_FINDINGS = 2  # số bằng chứng gần nhất cấp cho `task.prior_findings`
CONSENSUS_LINE_SLACK = 5  # hai khoảng dòng cách nhau không quá chừng này vẫn coi là cùng một vị trí


def _clip(value: Any) -> Any:
    """Đầu ra agent đưa vào trace; cắt nếu quá dài (trường `note` tự do có thể rất dài)."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= MAX_LOGGED_OUTPUT_CHARS:
        return value
    return {"truncated": True, "chars": len(text), "head": text[:MAX_LOGGED_OUTPUT_CHARS]}


def _evidence_count(_report: SufficiencyReport, count: int) -> Hashable:
    return count


def _same_site(a: BaseModel | None, b: BaseModel | None) -> bool:
    """Tiêu chí đồng thuận trung lập miền: cùng `file` và hai khoảng `line_start..line_end` chồng hoặc gần nhau."""
    file_a: Any = getattr(a, "file", None)
    if not file_a or file_a != getattr(b, "file", None):
        return False
    start_a: Any = getattr(a, "line_start", None)
    end_a: Any = getattr(a, "line_end", None)
    start_b: Any = getattr(b, "line_start", None)
    end_b: Any = getattr(b, "line_end", None)
    if not all(isinstance(n, int) for n in (start_a, end_a, start_b, end_b)):
        return False
    return start_a <= end_b + CONSENSUS_LINE_SLACK and start_b <= end_a + CONSENSUS_LINE_SLACK


def _audit_row(summary: Mapping[str, Any], index: int) -> Mapping[str, Any]:
    """Hàng kiểm toán thứ `index` trong `summary["branches"]` của trọng tài; rỗng nếu miền không cấp."""
    rows: Any = summary.get("branches")
    if not isinstance(rows, list) or index >= len(cast("list[Any]", rows)):
        return {}
    row = cast("list[Any]", rows)[index]
    return cast("Mapping[str, Any]", row) if isinstance(row, Mapping) else {}


def _degrades(challenger: Mapping[str, Any], incumbent: Mapping[str, Any]) -> bool:
    """Thay `incumbent` (đã qua cổng) bằng `challenger` có làm kết quả kém đi không: bị bác, hoặc mang cờ xấu mà
    `incumbent` không có. `incumbent` chưa qua cổng thì không có gì để bảo vệ. Cờ vắng mặt nghĩa là miền không đo."""
    if incumbent.get("accepted") is not True:
        return False
    if challenger.get("accepted") is False:
        return True
    bad = (("wrong_dir", True), ("wrong_stage", True), ("executed_in_fail", False), ("has_mismatch", False))
    return any(challenger.get(flag) is value and incumbent.get(flag) is not value for flag, value in bad)


@dataclass
class Investigation:
    requirement: RequirementView
    # Trường ngữ cảnh đã gắn nhãn (requirement.structured, rfc.sentence, adapter.vocabulary…)
    context: dict[str, Labeled[Any]]
    vocabulary_terms: frozenset[str] = frozenset()
    # Adapter có mẫu kiểm thử / truy vấn phù hợp không (Verdict engine: feasible)
    feasible: dict[str, bool] = field(default_factory=lambda: {"T1": True, "T2": True, "T3": True})
    # Trạng thái riêng của miền cho handler (ví dụ oracle đã biên dịch); lõi không đọc.
    domain_state: dict[str, Any] = field(default_factory=dict[str, Any])
    # War-room (gen-47): giả thuyết có cấu trúc các handler chia sẻ trong phạm vi yêu cầu này; không phải bằng chứng.
    blackboard: HypothesisBoard = field(default_factory=HypothesisBoard)


class TaskHandler(Protocol):
    """Biến đầu ra của agent thành bằng chứng qua cổng tất định; trả số bằng chứng mới."""

    async def handle(
        self, inv: Investigation, task: TaskSpec, output: BaseModel | None, session: ToolSession, msg_id: str
    ) -> int: ...


def report_json(report: SufficiencyReport, feasible: Mapping[str, bool] | None = None) -> dict[str, Any]:
    """Báo cáo độ đủ dạng JSON (tài liệu phối hợp agent, mục 8). `feasible`: adapter có làm được từng loại bằng chứng
    không; Planner chỉ được dừng INFEASIBLE khi mọi mục còn thiếu đều không làm được."""
    data: dict[str, Any] = {
        "provisional": report.provisional,
        "decisive": report.decisive,
        "missing": report.missing,
        "conflicts": report.conflicts,
    }
    if feasible is not None:
        data["feasible"] = dict(feasible)
    return to_jsonable(data)


def missing_json(report: SufficiencyReport, feasible: Mapping[str, bool]) -> list[dict[str, Any]]:
    """Chỉ phần còn thiếu của báo cáo độ đủ, kèm làm được hay không: cho vai trò cần biết thiếu gì nhưng không được thấy
    bằng chứng đã có hay nhãn tạm (ví dụ Test không được thấy T1, Bảng 11)."""
    return [
        {"need": m.need, "variant": m.variant, "reason": m.reason, "feasible": feasible.get(m.need, True)}
        for m in report.missing
    ]


class _PlanGate:
    """Chặn Planner trả `action='dispatch'` với `tasks=[]` (đo: model cỡ nhỏ/nhanh có thể trả dispatch rỗng rồi lặp tới hết ngân sách)."""

    def precheck(self, inv: Investigation, output: Any, session: Any) -> Sequence[str]:
        if not isinstance(output, PlanAction):
            return ()
        if output.action == "dispatch" and not output.tasks:
            return (
                "EMPTY_DISPATCH_TASKS: action='dispatch' bắt buộc phải điền mảng `tasks` (1–2 phần tử), "
                'mỗi phần tử gồm `{"task_type": ..., "target_role": ..., "params": {...}}`',
            )
        if output.action == "stop" and output.tasks:
            return ("STOP_WITH_TASKS: action='stop' phải để tasks=[]",)
        return ()

    async def handle(
        self, inv: Investigation, task: TaskSpec, output: BaseModel | None, session: ToolSession, msg_id: str
    ) -> int:
        return 0


class _ExplanationGate:
    """Cho `_run_role` dùng Output gate như cổng của handler: kiểm đầu ra khi agent vừa trả để agent làm lại trong ngân sách."""

    def __init__(self, verdict: VerdictRecord, evidence: Sequence[Evidence]) -> None:
        self._verdict = verdict
        self._evidence = evidence

    def precheck(self, inv: Investigation, output: Any, session: Any) -> Sequence[str]:
        if not isinstance(output, Explanation):
            return ()
        errors = list(check_explanation(output, self._verdict, self._evidence))
        errors.extend(self._check_reaction_consistency(inv, output))
        return errors

    def _check_reaction_consistency(self, inv: Investigation, output: Explanation) -> list[str]:
        """gen-36 (L3 ADD_STEP): Kiểm chứng tất định chiều mã phản ứng trong Explanation khi VIOLATION do sai mã (chặn lỗi đảo ngược R9)."""
        if self._verdict.label.value != "VIOLATION":
            return []
        rbs_lbl = inv.context.get("requirement.rbs")
        rbs_val = rbs_lbl.value if rbs_lbl is not None else None
        expected: str | None = None
        if isinstance(rbs_val, Mapping):
            rbs_map = cast("Mapping[str, Any]", rbs_val)
            for call in cast("Sequence[Any]", rbs_map.get("expect") or ()):
                if isinstance(call, Mapping):
                    call_map = cast("Mapping[str, Any]", call)
                    cname = str(call_map.get("name", ""))
                    cargs = cast("Sequence[Any]", call_map.get("args") or ())
                    if cargs and cname.startswith(("send_", "respond")):
                        expected = str(cargs[0]).strip().lower()
                        break
        if not expected:
            return []
        non_err = {"", "none", "noerror", "no_error"}
        observed: set[str] = set()
        for ev in self._evidence:
            if str(ev.tier) != "T3":
                continue
            p: Any = ev.payload
            if isinstance(p, Mapping):
                pmap = cast("Mapping[str, Any]", p)
                side: Any = pmap.get("side")
                outcome: Any = pmap.get("outcome")
                obs_map: Any = pmap.get("observed")
            else:
                side = getattr(p, "side", None)
                outcome = getattr(p, "outcome", None)
                obs_map = getattr(p, "observed", None)
            outcome_val: Any = getattr(outcome, "value", outcome)
            if str(side) == "trigger" and str(outcome_val) == "FAIL" and isinstance(obs_map, Mapping):
                obs_dict = cast("Mapping[str, Any]", obs_map)
                code = str(obs_dict.get("alert", "")).strip().lower()
                if code not in non_err and code != expected:
                    observed.add(code)
        if not observed:
            return []
        text_low = output.text.lower()
        obs_sorted = sorted(observed)
        errs: list[str] = []
        if expected not in text_low or not any(o in text_low for o in obs_sorted):
            errs.append(
                f"ALERT_PAIR_MISSING: giải thích VIOLATION sai mã phản ứng phải nêu rõ cả mã yêu cầu `{expected}` "
                f"lẫn mã SUT thực sự phát (`{', '.join(obs_sorted)}`)."
            )
            return errs
        import re

        for obs in obs_sorted:
            inv_pat = re.compile(
                rf"(?:^|[\s,:(])(?:yêu cầu|đòi hỏi|phải gửi|expects?|must send|should send)\b"
                rf"(?:(?!(?:nhưng|tuy nhiên|còn|thay vì|\bbut\b|instead))[^{{.;\n}}]){{0,45}}\b{re.escape(obs)}\b"
            )
            for m in inv_pat.finditer(text_low):
                if expected not in m.group(0):
                    errs.append(
                        f"ALERT_DIRECTION_INVERTED: giải thích đang đảo ngược chiều mã phản ứng — "
                        f"RFC yêu cầu `{expected}`, còn SUT thực tế phát `{obs}`."
                    )
                    break
        return errs

    async def handle(self, inv: Investigation, task: Any, output: Any, session: Any, msg_id: str) -> int:
        return 0  # giải thích không ghi bằng chứng; `_run_role` chỉ gọi khi có nhiệm vụ, mà bước này không có


class ExecutionLoop:
    def __init__(
        self,
        *,
        run_id: str,
        runner: RoleRunner,
        policy: PolicyStore,
        store: EvidenceRepository,
        trace: TraceSink,
        handlers: Mapping[str, TaskHandler],
        budget: RequirementBudget | None = None,
        tasks: Mapping[str, TaskDefinition] | None = None,
        loop: LoopPolicy | None = None,
        rules: RuleSet | None = None,
        loop_detector: Callable[[], LoopDetector] | None = None,
        progress_of: Callable[[SufficiencyReport, int], Hashable] | None = None,
        extra_shared_context: Callable[
            [SufficiencyReport, Sequence[Evidence], Investigation], Mapping[str, Labeled[Any]]
        ]
        | None = None,
        scripted_plans: bool = False,
        audit_skips_critique: bool = False,
        planner_llm_fallback: bool = False,
    ) -> None:
        reg = current_registry()
        self._scripted_plans = scripted_plans
        self._audit_skips_critique = audit_skips_critique
        self._planner_llm_fallback = planner_llm_fallback
        self.run_id = run_id
        self._runner = runner
        self._policy = policy
        self._ctx = ContextBuilder(policy)
        self._store = store
        self._trace = trace
        self._handlers = handlers
        self._budget = budget or RequirementBudget()
        self._envelopes = EnvelopeFactory(run_id)
        self._unresolved: dict[str, list[dict[str, Any]]] = {}
        self._tasks = tasks if tasks is not None else reg.tasks
        self._loop = loop if loop is not None else reg.loop_policy()
        self._rules = rules if rules is not None else reg.default_rule_set()
        self._new_loop_detector = loop_detector or LoopDetector
        self._progress_of: Callable[[SufficiencyReport, int], Hashable] = progress_of or _evidence_count
        self._extra_shared_context = extra_shared_context
        self.reflexion = ReflexionMemory()
        # Khác reflexion: sống qua nhiều yêu cầu của cùng lần chạy; chỉ nối qua nhiều lần chạy khi đặt biến môi trường.
        self.episodic_memory = EpisodicMemory()
        memory_path = os.environ.get("RFCV_EPISODIC_MEMORY_PATH")
        self._episodic_memory_path = Path(memory_path) if memory_path else None
        if self._episodic_memory_path is not None:
            self.episodic_memory.load(self._episodic_memory_path)

    async def investigate(self, inv: Investigation) -> VerdictRecord:
        req = inv.requirement
        inv.domain_state["_episodic_memory"] = self.episodic_memory  # handler ghi mốc mà không cần biết hub
        tracker = BudgetTracker(self._budget)
        loops = self._new_loop_detector()
        history: list[dict[str, Any]] = []
        critique: Critique | None = None
        critiqued_clean = False
        post_critique_rounds = 0  # số vòng đã chạy sau lần phản biện đầu tiên
        located = False  # đã giao nhiệm vụ định vị mã chưa
        conflict_attempts = 0  # số vòng đã giao việc để xử lý mâu thuẫn
        unresolved: list[dict[str, Any]] = []
        stop: StopReason
        stop_detail: dict[str, Any] = {}

        self._log(
            "requirement_start",
            {
                "rtype": req.rtype,
                "modal": req.modal,
                "spec_ref": req.spec_ref,
                "budget": dataclasses.asdict(self._budget),
                "feasible": dict(inv.feasible),
                "rules_version": self._rules.version,
                "playbook_version": current_registry().playbook_version,
            },
            req.requirement_id,
            round=0,
        )

        while True:
            evidence = self._store.for_requirement(req.requirement_id)
            report = assess(req, evidence, self._rules)
            self._log("sufficiency", report_json(report), req.requirement_id, round=tracker.rounds)

            needs_critique = (
                report.provisional is not None
                and self._loop.critique_task is not None
                and report.provisional.label.value in self._loop.critique_before
            )
            # Nhãn tạm thuộc `locate_before` mà chưa có T1 và chưa thử định vị: chưa dừng, cần vị trí mã (đọc mã có hướng, sau khi T3 đã
            # cho biết lỗi kiểu gì) để giải thích. Chỉ thử một lần: Code Reader hỏng thì vẫn dừng với nhãn đã có.
            needs_locate = (
                report.provisional is not None
                and self._loop.locate_task is not None
                and not located
                and report.provisional.label.value in self._loop.locate_before
                and not any(str(e.tier) == "T1" for e in evidence)
            )
            # Mâu thuẫn bằng chứng (T1 nói phản ứng chạy, T3 không thấy) chưa được xử lý: một vòng xem lại có chẩn đoán trước khi dừng.
            needs_resolve = (
                report.provisional is not None
                and bool(report.conflicts)
                and conflict_attempts < self._loop.conflict_rounds
            )
            needs_locate = needs_locate or needs_resolve
            if (
                needs_critique
                and not critiqued_clean
                and not needs_locate
                and self._audit_skips_critique
                and self._rules.audit is not None
            ):
                gaps = self._rules.audit(req, self._rules.prepare(req, evidence))
                if not gaps:  # kiểm toán tất định sạch: không cần gọi LLM phản biện
                    critiqued_clean = True
                    self._log("critique_skipped", {"reason": "audit_clean"}, req.requirement_id, round=tracker.rounds)
                else:
                    self._log("audit_gaps", {"gaps": list(gaps)}, req.requirement_id, round=tracker.rounds)
            if report.provisional is not None and not needs_locate and (not needs_critique or critiqued_clean):
                stop = StopReason.SUFFICIENT
                stop_detail = {
                    "label": report.provisional.label.value,
                    "rule": report.provisional.rule,
                    "critiqued_clean": needs_critique and critiqued_clean,
                }
                break
            if (
                report.provisional is not None
                and needs_critique
                and not needs_locate
                and critique is not None
                and post_critique_rounds >= self._loop.critique_followups
            ):
                # Đã đuổi theo phản biện đủ số vòng cho phép: nhãn vẫn do engine quyết định, vấn đề còn ngỏ được ghi lại.
                stop = StopReason.SUFFICIENT
                stop_detail = {
                    "label": report.provisional.label.value,
                    "rule": report.provisional.rule,
                    "critique_unresolved": unresolved,
                }
                self._unresolved[req.requirement_id] = unresolved
                break
            if tracker.exhausted():
                stop = StopReason.BUDGET
                stop_detail = {"exhausted_by": tracker.exhausted_by()}
                break
            tracker.charge_round()
            if critique is not None:
                post_critique_rounds += 1
            self._log(
                "round_start",
                {"used": tracker.used(), "left": tracker.remaining()},
                req.requirement_id,
                round=tracker.rounds,
            )

            plan = await self._plan(
                inv, report, evidence_count=len(evidence), critique=critique, history=history, tracker=tracker
            )
            if plan is None:
                continue
            if plan.action == "stop":
                if report.missing and all(not inv.feasible.get(m.need, True) for m in report.missing):
                    stop = StopReason.INFEASIBLE
                    stop_detail = {"missing": [{"need": m.need, "variant": m.variant} for m in report.missing]}
                    break
                self._log(
                    "stop_rejected", {"rationale": str(plan.rationale_code)}, req.requirement_id, round=tracker.rounds
                )
                continue

            tasks = [t for t in plan.tasks if self._task_valid(t, req.requirement_id, tracker.rounds)]
            if self._loop.locate_task is not None and any(t.task_type == self._loop.locate_task for t in tasks):
                located = True
            if needs_resolve and tasks:
                conflict_attempts += 1
            looped_tasks: list[dict[str, Any]] = []
            for t in tasks:
                params = t.params.model_dump(mode="json")
                key = loops.key(t.task_type, t.target_role, params)
                if loops.observe(key, self._progress_of(report, len(evidence))):
                    looped_tasks.append({"task_type": t.task_type, "target": t.target_role, "params": params})
            if looped_tasks:
                stop = StopReason.LOOP
                stop_detail = {"repeated": looped_tasks, "evidence_count": len(evidence)}
                break

            # Lịch sử nhiệm vụ cấp cho mọi vai trò có khai báo (Verifier cần nó để biết vấn đề nào đã được xử lý).
            shared = {
                **self._shared_context(report, evidence, inv),
                "tasks.history": Labeled(to_jsonable(history), TrustLabel.DERIVED),
            }
            results = await asyncio.gather(*(self._dispatch(inv, t, tracker, shared) for t in tasks))
            for t, (outcome, new_evidence) in zip(tasks, results, strict=True):
                history.append(
                    {
                        "round": tracker.rounds,
                        "task_type": t.task_type,
                        "target": t.target_role,
                        "ok": outcome is None or outcome.output is not None,
                        # Việc đã cho ra gì: số bằng chứng mới và mã lỗi (nếu hỏng), để Planner và Verifier biết lần trước thất bại ra sao
                        # thay vì chỉ thấy "đã giao".
                        "new_evidence": new_evidence,
                        "failure": outcome.failure if outcome is not None and outcome.failure else None,
                    }
                )
                if (
                    t.task_type == self._loop.critique_task
                    and outcome is not None
                    and outcome.failure is None
                    and isinstance(outcome.output, Critique)
                ):
                    critique = outcome.output
                    raw_issues = critique.issues
                    # Vấn đề trỏ vào bằng chứng mà quy tắc đã loại khỏi kết luận (ca phía hợp lệ bị miễn) không đáng đuổi theo.
                    ignored = self._rules.ignored_for_critique(req, self._rules.prepare(req, evidence))
                    issues = [i for i in raw_issues if not (i.evidence_id and i.evidence_id in ignored)]
                    critique = critique.model_copy(update={"issues": issues})  # Planner chỉ thấy vấn đề đáng đuổi theo
                    unresolved = [{"kind": str(i.kind), "evidence_id": i.evidence_id} for i in issues]
                    if issues:
                        self.reflexion.record(
                            req.requirement_id,
                            round=tracker.rounds,
                            role=t.target_role,
                            task_type=t.task_type,
                            kind=FailureKind.CRITIQUE_ISSUE,
                            codes=tuple(str(i.kind) for i in issues),
                        )
                    if needs_critique and not issues:
                        critiqued_clean = True
                    # Verifier chỉ được dẫn bằng chứng có thật (VF-6): mã không có trong kho là bịa, ghi lại để đo.
                    known_ids = {e.evidence_id for e in evidence}
                    self._log(
                        "critique_result",
                        {
                            "issues": [i.model_dump(mode="json") for i in raw_issues],
                            "ignored_issues": len(raw_issues) - len(issues),
                            "unknown_evidence_ids": sorted(
                                {i.evidence_id for i in raw_issues if i.evidence_id and i.evidence_id not in known_ids}
                            ),
                            "clean": not issues,
                            "gating": needs_critique,
                            "accepted_as_clean": critiqued_clean,
                        },
                        req.requirement_id,
                        round=tracker.rounds,
                    )

        self._log(
            "stop",
            {"reason": stop.value, "used": tracker.used(), **stop_detail},
            req.requirement_id,
            round=tracker.rounds,
        )
        final = decide(req, self._store.for_requirement(req.requirement_id), stop, self._rules)
        self._store.record_verdict(req.requirement_id, final.to_json())
        self._log("verdict", final.to_json(), req.requirement_id, round=tracker.rounds)
        if self._episodic_memory_path is not None:
            try:
                self.episodic_memory.save(self._episodic_memory_path)
            except OSError as exc:  # bộ nhớ chỉ là gợi ý: lỗi ghi không được làm mất kết luận đã chốt
                self._log(
                    "episodic_memory_save_failed",
                    {"error": type(exc).__name__},
                    req.requirement_id,
                    round=tracker.rounds,
                )
        return final

    async def explain(self, inv: Investigation, verdict: VerdictRecord) -> Explanation | None:
        """Report agent viết lời giải thích cho kết luận đã có; Output gate kiểm trước khi xuất.

        Không đổi và không đọc ngược vào nhãn: `verdict` là bản ghi bất biến đã chốt. Giải thích không qua cổng (kể cả sau
        các lần làm lại) bị bỏ, kết luận vẫn có hiệu lực. Chạy sau `investigate`, nên không tính vào ngân sách điều tra.
        """
        role = self._loop.report_role
        if role is None or role not in self._policy.roles:
            return None
        req_id = inv.requirement.requirement_id
        evidence = self._store.for_requirement(req_id)
        # Căn cứ của nhãn, cộng bằng chứng mới nhất của mỗi tầng còn lại: Output gate đòi giải thích trích mọi tầng yêu cầu có.
        basis = [e for e in evidence if e.evidence_id in set(verdict.evidence_ids)]
        for tier in sorted({str(e.tier) for e in evidence} - {str(e.tier) for e in basis}):
            basis.append(next(e for e in reversed(evidence) if str(e.tier) == tier))
        available: dict[str, Labeled[Any]] = {
            **{name: value for name, value in inv.context.items() if name.startswith("rfc.")},
            "verdict.record": Labeled(verdict.to_json(), TrustLabel.DERIVED),
            "critique.unresolved": Labeled(self._unresolved.get(req_id, []), TrustLabel.DERIVED),
            # Gộp các T3 PASS thường để giảm mạnh token Report (~34k → ~4k) mà vẫn giữ đủ evidence_ids đại diện cho Output gate.
            "evidence.cited": summarize_evidence(basis, inv.vocabulary_terms, max_folded_items=3),
        }
        gate = _ExplanationGate(verdict, evidence)
        outcome, _ = await self._run_role(
            role, inv, {"explain": verdict.label.value}, available, BudgetTracker(self._budget), handler=gate
        )
        explanation = outcome.output
        errors = gate.precheck(inv, explanation, None) if isinstance(explanation, Explanation) else ["NO_OUTPUT"]
        if errors or not isinstance(explanation, Explanation):
            self._log("explanation_rejected", {"errors": errors, "failure": outcome.failure}, req_id, round=0)
            return None
        self._log(
            "explanation",
            {"label": verdict.label.value, **explanation.model_dump(mode="json")},
            req_id,
            round=0,
        )
        return explanation

    async def analyze_spec(
        self,
        inv: Investigation,
        body: dict[str, Any],
        available: Mapping[str, Labeled[Any]],
        *,
        model_key: str | None = None,
    ) -> RoleOutcome | None:
        """Vai trò dịch đặc tả chạy MỘT lần cho một yêu cầu, trước vòng điều tra. Hub chỉ giao việc, giữ ngân sách riêng và
        ghi vết; việc kiểm đầu ra và đối chiếu với bản đã duyệt do miền làm. Không đổi gì trong vòng điều tra sau đó."""
        role = self._loop.spec_role
        if role is None or role not in self._policy.roles:
            return None
        outcome, _ = await self._run_role(role, inv, body, available, BudgetTracker(self._budget), model_key=model_key)
        return outcome

    def log_event(self, kind: str, payload: dict[str, Any], requirement_id: str) -> None:
        """Cho miền ghi sự kiện của bước chạy trước vòng điều tra (vòng 0), cùng khuôn với mọi sự kiện của hub."""
        self._log(kind, payload, requirement_id, round=0)

    # ------------------------------------------------------------------

    async def _plan(
        self,
        inv: Investigation,
        report: SufficiencyReport,
        *,
        evidence_count: int,
        critique: Critique | None,
        history: list[dict[str, Any]],
        tracker: BudgetTracker,
    ) -> PlanAction | None:
        req = inv.requirement
        evidence = self._store.for_requirement(req.requirement_id)
        available: dict[str, Labeled[Any]] = {
            **inv.context,
            **self._shared_context(report, evidence, inv),
            "requirement.rtype": Labeled(req.rtype, TrustLabel.TRUSTED),
            "tasks.history": Labeled(to_jsonable(history), TrustLabel.DERIVED),
            "budget.left": Labeled(tracker.remaining(), TrustLabel.TRUSTED),
        }
        if critique is not None:
            available["critique.latest"] = Labeled(critique.model_dump(mode="json"), TrustLabel.DERIVED)
        scripted = self._scripted_plan(available, history)
        if scripted is not None:
            self._log(
                "plan",
                {**scripted.model_dump(mode="json"), "source": "playbook"},
                req.requirement_id,
                round=tracker.rounds,
            )
            self._log_plan_context(available, scripted, req.requirement_id, round=tracker.rounds)
            return scripted
        if self._scripted_plans and not self._planner_llm_fallback and any(h.get("failure") for h in history):
            # gen-34 (L4 REMOVE_AGENT): Planner LLM là gen lặn (100% output=null trên held-out sau lỗi tác vụ).
            # Khi một tác vụ đã hỏng trong chế độ sổ tay, dừng sạch thay vì đốt ngân sách gọi Planner LLM.
            stop_plan = PlanAction(action="stop", tasks=[], rationale_code="playbook_no_further_rule")
            self._log(
                "plan",
                {**stop_plan.model_dump(mode="json"), "source": "playbook_stop", "planner_llm_skipped": True},
                req.requirement_id,
                round=tracker.rounds,
            )
            return stop_plan
        outcome, _ = await self._run_role(
            self._loop.planner_role,
            inv,
            {"evidence_count": evidence_count},
            available,
            tracker,
            handler=_PlanGate(),
        )
        if outcome.output is None or not isinstance(outcome.output, PlanAction):
            return None
        self._log("plan", outcome.output.model_dump(mode="json"), req.requirement_id, round=tracker.rounds)
        self._log_plan_context(available, outcome.output, req.requirement_id, round=tracker.rounds)
        return outcome.output

    def _scripted_plan(self, available: Mapping[str, Labeled[Any]], history: list[dict[str, Any]]) -> PlanAction | None:
        """Kế hoạch dựng thẳng từ sổ tay khi luật khớp là luật tất định và tình huống sạch; None: cần Planner LLM phán đoán.

        Sạch nghĩa là: không nhiệm vụ nào trước đó hỏng, không mâu thuẫn. Mọi trường hợp khác (hỏng, mâu thuẫn, phản biện nêu
        vấn đề) vẫn do Planner quyết định, vì đó là lúc cần phán đoán chứ không phải làm theo luật."""
        if not self._scripted_plans or any(h.get("failure") for h in history):
            return None
        try:
            sit = situation_from_context(self._ctx.build(self._loop.planner_role, available), self._loop.critique_task)
            advice = advise(sit, current_registry().playbook, self._tasks, frozenset(self._handlers))
        except (KeyError, TypeError, ValueError):
            return None
        if advice is None or advice.stop or not advice.deterministic or sit.conflicts or not advice.tasks:
            return None
        return PlanAction(action="dispatch", tasks=list(advice.tasks), rationale_code=advice.rationale_code)

    def _log_plan_context(
        self, available: Mapping[str, Labeled[Any]], plan: PlanAction, requirement_id: str, *, round: int
    ) -> None:
        """Tình huống Planner thấy, lời khuyên của sổ tay ở đúng tình huống đó, và Planner đi theo hay chệch.

        Chỉ để quan sát: lỗi dựng tình huống không được làm hỏng vòng điều tra.
        """
        try:
            sit = situation_from_context(self._ctx.build(self._loop.planner_role, available), self._loop.critique_task)
            advice = advise(sit, current_registry().playbook, self._tasks, frozenset(self._handlers))
        except (KeyError, TypeError, ValueError) as exc:
            self._log("plan_context_error", {"error": type(exc).__name__}, requirement_id, round=round)
            return
        rationale = str(plan.rationale_code)
        self._log(
            "plan_context",
            {
                "situation": sit.signature(),
                "rtype": sit.rtype,
                "provisional": sit.provisional,
                "needs": sorted(sit.needs),
                "conflicts": [list(c) for c in sit.conflicts],
                "critique": sit.critique,
                "critique_kinds": list(sit.critique_kinds),
                "rounds_so_far": sit.rounds,
                "action": plan.action,
                "planned": [t.task_type for t in plan.tasks],
                "rationale": rationale,
                "advice": None
                if advice is None
                else {
                    "rule": advice.rule_id,
                    "stop": advice.stop,
                    "tasks": [t.task_type for t in advice.tasks],
                    "rationale": advice.rationale_code,
                },
                "adherence": adherence(advice, plan.action, plan.tasks, rationale, self._loop.deviation_code or ""),
            },
            requirement_id,
            round=round,
        )

    def _shared_context(
        self, report: SufficiencyReport, evidence: Sequence[Evidence], inv: Investigation
    ) -> dict[str, Labeled[Any]]:
        """Trạng thái điều tra hub cấp; mỗi vai trò chỉ nhận trường nó khai báo trong role.yaml.

        evidence.summary     bằng chứng đã có, đã tóm tắt an toàn (Planner, Verifier);
        verdict.sufficiency  báo cáo độ đủ đầy đủ, kèm feasible (Planner, Verifier);
        verdict.missing      chỉ phần còn thiếu, không lộ bằng chứng hay nhãn tạm (Test);
        warroom.blackboard   giả thuyết có cấu trúc đã làm sạch; DERIVED vì bảng không chở mã nguồn hay văn xuôi;
        memory.codebase_map  mốc mã đã qua cổng ở các yêu cầu trước, chỉ token định danh và số dòng (Code Reader).
        """
        # Bằng chứng được nhãn tạm hay xung đột trích dẫn giữ hàng riêng; phần còn lại có thể được gộp (BL-12).
        cited = {i for c in report.conflicts for i in c.evidence_ids}
        if report.provisional is not None:
            cited |= set(report.provisional.evidence_ids)
        out: dict[str, Labeled[Any]] = {
            "evidence.summary": summarize_evidence(evidence, inv.vocabulary_terms, cited),
            "verdict.sufficiency": Labeled(report_json(report, inv.feasible), TrustLabel.DERIVED),
            "verdict.missing": Labeled(missing_json(report, inv.feasible), TrustLabel.DERIVED),
            "warroom.blackboard": Labeled(inv.blackboard.snapshot(), TrustLabel.DERIVED),
            "memory.codebase_map": Labeled(
                self.episodic_memory.snapshot(rtype=inv.requirement.rtype), TrustLabel.DERIVED
            ),
        }
        if self._extra_shared_context is not None:
            out.update(self._extra_shared_context(report, evidence, inv))
        return out

    def _task_valid(self, task: TaskSpec, requirement_id: str, round: int) -> bool:
        definition = self._tasks.get(task.task_type)
        ok = definition is not None and definition.target_role == task.target_role and task.task_type in self._handlers
        if not ok:
            self._log("task_rejected", task.model_dump(mode="json"), requirement_id, round=round)
        return ok

    async def _dispatch(
        self, inv: Investigation, task: TaskSpec, tracker: BudgetTracker, shared: Mapping[str, Labeled[Any]]
    ) -> tuple[RoleOutcome | None, int]:
        role = task.target_role
        handler = self._handlers[task.task_type]
        body = task.model_dump(mode="json")
        if self._tasks[task.task_type].deterministic:  # thành phần tất định, không gọi LLM
            env = self._envelope(inv, role, body, tracker)
            session = ToolSession(self.run_id, role, inv.requirement.requirement_id, max_tool_calls=0)
            self._trace_envelope(env)
            new = await handler.handle(inv, task, None, session, env.msg_id)
            self._log_task_result(inv, task, new, round=tracker.rounds, msg_id=env.msg_id)
            return None, new

        synth: Any = getattr(handler, "synthesize", None)
        if synth is not None and (made := synth(inv, task)) is not None:
            # Hình dạng yêu cầu khớp một mẫu của adapter: dựng kịch bản bằng luật, không gọi LLM (tiết kiệm token và bỏ phương sai).
            env = self._envelope(inv, role, body, tracker)
            session = ToolSession(self.run_id, role, inv.requirement.requirement_id, max_tool_calls=0)
            self._trace_envelope(env)
            self._log(
                "synthesized",
                {"task_type": task.task_type, "example_id": getattr(made, "example_id", None), "msg_id": env.msg_id},
                inv.requirement.requirement_id,
                round=tracker.rounds,
            )
            new = await handler.handle(inv, task, made, session, env.msg_id)
            self._log_task_result(inv, task, new, round=tracker.rounds, msg_id=env.msg_id)
            return RoleOutcome(made, 0), new

        available = {
            **inv.context,
            **shared,
            "task.focus": Labeled(to_jsonable(task.params), TrustLabel.DERIVED),
        }
        # Nhiệm vụ trỏ vào một bằng chứng cụ thể (RECHECK theo phản biện): cấp bản tóm tắt của đúng bằng chứng đó, để agent
        # biết phải xem lại vị trí nào thay vì tìm lại từ đầu.
        stored = self._store.for_requirement(inv.requirement.requirement_id)
        cited_id = getattr(task.params, "evidence_id", None)
        if cited_id:
            cited = [e for e in stored if e.evidence_id == cited_id]
            if cited:
                row = summarize_evidence(cited, inv.vocabulary_terms, {cited_id}).value[0]
                available["task.recheck_location"] = Labeled(row, TrustLabel.DERIVED)
        # Kết quả trước của cùng loại (`prior_kinds`): tóm tắt các bằng chứng gần nhất để làm tiếp, không làm lại.
        prior_kinds = self._tasks[task.task_type].prior_kinds
        if prior_kinds:
            prior = [e for e in stored if str(getattr(e.payload, "kind", "")) in prior_kinds][-PRIOR_FINDINGS:]
            if prior:
                rows = summarize_evidence(prior, inv.vocabulary_terms, {e.evidence_id for e in prior}).value
                available["task.prior_findings"] = Labeled(rows, TrustLabel.DERIVED)
        # Handler có thể chuẩn bị ngữ cảnh bằng luật (tất định, không tốn token): chẩn đoán từ hành vi chạy thật, gói ứng viên mã.
        enrich: Any = getattr(handler, "enrich", None)
        seed_shown: frozenset[tuple[str, int]] = frozenset()
        if enrich is not None:
            extra, seed_shown = await enrich(inv, task)
            available = {**available, **extra}
        # Handler có thể kích hoạt mô hình Chiến lược gia (1–3 mũi chọn theo tình huống + mũi kết liễu khi cần),
        # Tranh biện (hai điều tra viên độc lập + trọng tài mù khi bất đồng),
        # Phản biện ngang hàng (Peer Review: Investigator -> Skeptic Reviewer)
        # hoặc Giải đấu đa giả thuyết song song (Tournament: Best-of-K).
        strategist_fn: Any = getattr(handler, "strategist_config", None)
        debate_fn: Any = getattr(handler, "debate_config", None)
        peer_review_fn: Any = getattr(handler, "peer_review_config", None)
        branches_fn: Any = getattr(handler, "branches", None)
        select_fn: Any = getattr(handler, "select_branch", None)
        strategist_cfg: Mapping[str, Any] | None = (
            strategist_fn(inv, task) if strategist_fn is not None else None
        )
        if strategist_cfg is not None and select_fn is not None:
            return await self._run_strategist(
                role,
                inv,
                body,
                available,
                tracker,
                handler=handler,
                task=task,
                seed_shown=seed_shown,
                strategist_cfg=strategist_cfg,
                select_fn=select_fn,
            )
        debate_cfg: Mapping[str, Any] | None = debate_fn(inv, task) if debate_fn is not None else None
        if debate_cfg is not None and select_fn is not None:
            return await self._run_debate(
                role,
                inv,
                body,
                available,
                tracker,
                handler=handler,
                task=task,
                seed_shown=seed_shown,
                debate_cfg=debate_cfg,
                select_fn=select_fn,
            )
        peer_cfg: Mapping[str, Any] | None = peer_review_fn(inv, task) if peer_review_fn is not None else None
        if peer_cfg is not None and select_fn is not None:
            return await self._run_peer_review(
                role,
                inv,
                body,
                available,
                tracker,
                handler=handler,
                task=task,
                seed_shown=seed_shown,
                peer_cfg=peer_cfg,
                select_fn=select_fn,
            )
        branch_specs: list[Mapping[str, Any]] = list(branches_fn(inv, task)) if branches_fn is not None else []
        if len(branch_specs) >= 2 and select_fn is not None:
            return await self._run_tournament(
                role,
                inv,
                body,
                available,
                tracker,
                handler=handler,
                task=task,
                seed_shown=seed_shown,
                branch_specs=branch_specs,
                select_fn=select_fn,
            )
        outcome, new = await self._run_role(
            role, inv, body, available, tracker, handler=handler, task=task, seed_shown=seed_shown
        )
        return outcome, new

    async def _run_branch_spec(
        self,
        role: str,
        inv: Investigation,
        body: dict[str, Any],
        available: Mapping[str, Labeled[Any]],
        tracker: BudgetTracker,
        *,
        handler: TaskHandler,
        seed_shown: frozenset[tuple[str, int]],
        spec: Mapping[str, Any],
    ) -> tuple[str, RoleOutcome, ToolSession, str]:
        bname = str(spec.get("name", "branch"))
        extra_focus = spec.get("extra_focus")
        bbody: dict[str, Any] = {
            **body,
            "strategy": bname,
            "strategy_instruction": str(spec.get("instruction", "")),
        }
        if isinstance(extra_focus, Mapping):
            bbody.update(cast("Mapping[str, Any]", extra_focus))
        bavail = dict(available)
        bavail["task.focus"] = Labeled(bbody, TrustLabel.DERIVED)
        env = self._envelope(inv, role, bbody, tracker)
        self._trace_envelope(env)
        context = self._ctx.build(role, bavail)
        profile = self._policy.profile(role)
        max_tools = int(spec.get("max_tool_calls") or profile.budget_per_task.tool_calls)
        max_toks = int(spec.get("max_tokens") or profile.budget_per_task.tokens)
        session = ToolSession(self.run_id, role, inv.requirement.requirement_id, max_tool_calls=max_tools)
        session.max_tokens = max_toks
        session.shown_lines |= seed_shown
        precheck: Any = getattr(handler, "precheck", None)
        # Đội hình có thể gắn thêm cổng kiểm tra riêng cho một nhánh; lỗi của nó được nối sau lỗi của `precheck`.
        extra_check = cast("Callable[[BaseModel], Sequence[str]] | None", spec.get("output_check_extra"))
        if precheck is not None and extra_check is not None:
            session.output_check = lambda out: [*precheck(inv, out, session), *extra_check(out)]
        elif precheck is not None:
            session.output_check = lambda out: precheck(inv, out, session)
        elif extra_check is not None:
            session.output_check = extra_check
        started = time.monotonic()
        outcome = await self._runner.run(env, context, session)
        duration_ms = int((time.monotonic() - started) * 1000)
        tracker.charge_tokens(outcome.tokens)
        tracker.charge_tool_calls(session.tool_calls)
        output = outcome.output
        self._log(
            "role_run",
            {
                "msg_id": env.msg_id,
                "role": role,
                "branch": bname,
                "task_type": body.get("task_type"),
                "duration_ms": duration_ms,
                "tokens": outcome.tokens,
                "tool_calls": session.tool_calls,
                "output_retries": session.output_rejections,
                "ok": output is not None,
                "failure": outcome.failure,
                "schema": type(output).__name__ if output is not None else None,
                "output": _clip(output.model_dump(mode="json")) if output is not None else None,
            },
            inv.requirement.requirement_id,
            round=tracker.rounds,
        )
        if outcome.failure is not None or outcome.output is None:
            self._log_role_failure(inv, role, outcome, env.msg_id, round=tracker.rounds)
        return bname, outcome, session, env.msg_id

    async def _run_peer_review(
        self,
        role: str,
        inv: Investigation,
        body: dict[str, Any],
        available: Mapping[str, Labeled[Any]],
        tracker: BudgetTracker,
        *,
        handler: TaskHandler,
        task: TaskSpec,
        seed_shown: frozenset[tuple[str, int]],
        peer_cfg: Mapping[str, Any],
        select_fn: Any,
    ) -> tuple[RoleOutcome, int]:
        """Mô hình tổ chức Phản biện ngang hàng (gen-46 / L5 ADD_ORG_PATTERN): Investigator -> Skeptic Reviewer -> Chọn."""
        inv_spec = cast("Mapping[str, Any]", peer_cfg["investigator"])
        build_reviewer = peer_cfg["build_reviewer"]

        inv_res = await self._run_branch_spec(
            role, inv, body, available, tracker, handler=handler, seed_shown=seed_shown, spec=inv_spec
        )
        inv_name, inv_out, inv_sess, _ = inv_res
        _, inv_audit_raw = select_fn(inv, task, [(inv_name, inv_out.output, inv_sess)])
        inv_audit: dict[str, Any] = (
            dict(cast("Mapping[str, Any]", inv_audit_raw)) if isinstance(inv_audit_raw, Mapping) else {}
        )
        rev_spec = cast("Mapping[str, Any]", build_reviewer(inv, task, inv_out.output, inv_audit))
        rev_res = await self._run_branch_spec(
            role, inv, body, available, tracker, handler=handler, seed_shown=seed_shown, spec=rev_spec
        )
        results = [inv_res, rev_res]
        raw_idx, raw_summary = select_fn(inv, task, [(n, o.output, s) for n, o, s, _ in results])
        win_idx = int(raw_idx)
        summary: dict[str, Any] = (
            dict(cast("Mapping[str, Any]", raw_summary)) if isinstance(raw_summary, Mapping) else {}
        )
        inv_site = (
            f"{getattr(inv_out.output, 'file', '')}:{getattr(inv_out.output, 'line_start', 0)}-{getattr(inv_out.output, 'line_end', 0)}"
            if inv_out.output is not None
            else None
        )
        rev_out = rev_res[1]
        rev_site = (
            f"{getattr(rev_out.output, 'file', '')}:{getattr(rev_out.output, 'line_start', 0)}-{getattr(rev_out.output, 'line_end', 0)}"
            if rev_out.output is not None
            else None
        )
        revised = bool(win_idx == 1 and rev_site is not None and rev_site != inv_site)
        self._log(
            "peer_review",
            {
                "role": role,
                "task_type": body.get("task_type"),
                "winner_index": win_idx,
                "investigator_site": inv_site,
                "reviewer_site": rev_site,
                "revised": revised,
                **summary,
            },
            inv.requirement.requirement_id,
            round=tracker.rounds,
        )
        _, win_outcome, win_session, win_msg_id = results[win_idx]
        new = await handler.handle(inv, task, win_outcome.output, win_session, win_msg_id)
        self._log_task_result(inv, task, new, round=tracker.rounds, msg_id=win_msg_id)
        return win_outcome, new

    async def _run_debate(
        self,
        role: str,
        inv: Investigation,
        body: dict[str, Any],
        available: Mapping[str, Labeled[Any]],
        tracker: BudgetTracker,
        *,
        handler: TaskHandler,
        task: TaskSpec,
        seed_shown: frozenset[tuple[str, int]],
        debate_cfg: Mapping[str, Any],
        select_fn: Any,
    ) -> tuple[RoleOutcome, int]:
        """Mô hình tổ chức Tranh biện (gen-49 / L5 ADD_ORG_PATTERN): hai điều tra viên song song, không thấy nhau;
        đồng thuận sạch thì dừng sớm; bất đồng, hoặc đồng thuận bị kiểm toán gắn cờ (gen-55), thì thêm một trọng tài soi cả
        hai. Trọng tài tất định `select_fn` chọn cuối cùng."""
        specs = cast("Sequence[Mapping[str, Any]]", debate_cfg["investigators"])
        agree_fn = cast(
            "Callable[[BaseModel | None, BaseModel | None], bool]", debate_cfg.get("claims_agree") or _same_site
        )

        async def _run_one(spec: Mapping[str, Any]) -> tuple[str, RoleOutcome, ToolSession, str]:
            return await self._run_branch_spec(
                role, inv, body, available, tracker, handler=handler, seed_shown=seed_shown, spec=spec
            )

        def _judge(rows: Sequence[tuple[str, RoleOutcome, ToolSession, str]]) -> tuple[int, dict[str, Any]]:
            raw_idx, raw_summary = select_fn(inv, task, [(n, o.output, s) for n, o, s, _ in rows])
            summary: dict[str, Any] = (
                dict(cast("Mapping[str, Any]", raw_summary)) if isinstance(raw_summary, Mapping) else {}
            )
            return int(raw_idx), summary

        results: list[tuple[str, RoleOutcome, ToolSession, str]] = list(
            await asyncio.gather(*(_run_one(s) for s in specs[:2]))
        )
        win_idx, summary = _judge(results)
        # Đồng thuận chỉ tính giữa hai đầu ra hợp lệ: hai nhánh giống nhau nhưng bị cổng bác thì vẫn cần trọng tài.
        raw_branches = summary.get("branches")
        pair_rows: list[Mapping[str, Any]] = (
            [
                cast("Mapping[str, Any]", b)
                for b in cast("Sequence[Any]", raw_branches)
                if isinstance(b, Mapping)
            ]
            if isinstance(raw_branches, Sequence)
            else []
        )
        rejected = any(r.get("accepted") is False for r in pair_rows)
        first, second = results[0][1], results[1][1]
        same_claim = (
            not rejected
            and first.output is not None
            and second.output is not None
            and agree_fn(first.output, second.output)
        )
        # gen-55: hai nhánh cùng sai một chỗ không phải đồng thuận. Một nhánh bị cờ chiều/giai đoạn, hoặc cả hai được đo
        # là không chạy trong ca FAIL, thì vẫn gọi trọng tài. Cờ vắng mặt nghĩa là miền không đo, không chặn.
        vetoed = same_claim and (
            any(r.get("wrong_dir") is True or r.get("wrong_stage") is True for r in pair_rows)
            or (len(pair_rows) == 2 and all(r.get("executed_in_fail") is False for r in pair_rows))
        )
        agreed = same_claim and not vetoed
        if not agreed:
            adj_spec = cast(
                "Mapping[str, Any]",
                debate_cfg["build_adjudicator"](
                    inv, task, [(n, o.output) for n, o, _, _ in results], {**summary, "consensus_vetoed": vetoed}
                ),
            )
            results.append(await _run_one(adj_spec))
            win_idx, summary = _judge(results)
        self._log(
            "debate",
            {
                "role": role,
                "task_type": body.get("task_type"),
                "consensus": agreed,
                "consensus_vetoed": vetoed,
                "adjudicated": not agreed,
                "adjudicator_won": not agreed and win_idx == 2,
                "winner_index": win_idx,
                **summary,
            },
            inv.requirement.requirement_id,
            round=tracker.rounds,
        )
        _, win_outcome, win_session, win_msg_id = results[win_idx]
        new = await handler.handle(inv, task, win_outcome.output, win_session, win_msg_id)
        self._log_task_result(inv, task, new, round=tracker.rounds, msg_id=win_msg_id)
        return win_outcome, new

    async def _run_strategist(
        self,
        role: str,
        inv: Investigation,
        body: dict[str, Any],
        available: Mapping[str, Labeled[Any]],
        tracker: BudgetTracker,
        *,
        handler: TaskHandler,
        task: TaskSpec,
        seed_shown: frozenset[tuple[str, int]],
        strategist_cfg: Mapping[str, Any],
        select_fn: Any,
    ) -> tuple[RoleOutcome, int]:
        """Mô hình tổ chức Chiến lược gia (gen-56 / L5 ADD_ORG_PATTERN): đợt 1 chạy song song 1–3 mũi do handler chọn;
        chỉ khi `should_launch_finisher` báo chưa có kết quả dứt điểm mới tung thêm một mũi kết liễu. Trọng tài tất định
        `select_fn` chọn trên toàn bộ ứng viên của cả hai đợt; mũi đợt 2 không được thay một ứng viên đợt 1 đã qua cổng
        bằng kết quả kém hơn."""
        fronts = cast("Sequence[Mapping[str, Any]]", strategist_cfg["fronts"])[:3]

        async def _run_one(spec: Mapping[str, Any]) -> tuple[str, RoleOutcome, ToolSession, str]:
            return await self._run_branch_spec(
                role, inv, body, available, tracker, handler=handler, seed_shown=seed_shown, spec=spec
            )

        def _judge(rows: Sequence[tuple[str, RoleOutcome, ToolSession, str]]) -> tuple[int, dict[str, Any]]:
            raw_idx, raw_summary = select_fn(inv, task, [(n, o.output, s) for n, o, s, _ in rows])
            summary: dict[str, Any] = (
                dict(cast("Mapping[str, Any]", raw_summary)) if isinstance(raw_summary, Mapping) else {}
            )
            return int(raw_idx), summary

        results: list[tuple[str, RoleOutcome, ToolSession, str]] = list(
            await asyncio.gather(*(_run_one(s) for s in fronts))
        )
        wave1_count = len(results)
        wave1_idx, summary = _judge(results)
        win_idx = wave1_idx
        escalate = bool(strategist_cfg["should_launch_finisher"](summary))
        forbidden: Any = []
        if escalate:
            finisher = cast(
                "Mapping[str, Any]",
                strategist_cfg["build_finisher"](inv, task, [(n, o.output) for n, o, _, _ in results], summary),
            )
            focus = finisher.get("extra_focus")
            if isinstance(focus, Mapping):
                forbidden = cast("Mapping[str, Any]", focus).get("forbidden_failed_sites", [])
            results.append(await _run_one(finisher))
            win_idx, summary = _judge(results)
            if win_idx >= wave1_count and _degrades(_audit_row(summary, win_idx), _audit_row(summary, wave1_idx)):
                win_idx = wave1_idx
                summary["winner"] = results[win_idx][0]
        self._log(
            "strategist",
            {
                "role": role,
                "task_type": body.get("task_type"),
                "formation": strategist_cfg.get("formation"),
                "wave1_count": wave1_count,
                "wave2_triggered": escalate,
                "finisher_won": win_idx >= wave1_count,
                "forbidden_failed_sites": forbidden,
                "winner_index": win_idx,
                **summary,
            },
            inv.requirement.requirement_id,
            round=tracker.rounds,
        )
        _, win_outcome, win_session, win_msg_id = results[win_idx]
        new = await handler.handle(inv, task, win_outcome.output, win_session, win_msg_id)
        self._log_task_result(inv, task, new, round=tracker.rounds, msg_id=win_msg_id)
        return win_outcome, new

    async def _run_tournament(
        self,
        role: str,
        inv: Investigation,
        body: dict[str, Any],
        available: Mapping[str, Labeled[Any]],
        tracker: BudgetTracker,
        *,
        handler: TaskHandler,
        task: TaskSpec,
        seed_shown: frozenset[tuple[str, int]],
        branch_specs: Sequence[Mapping[str, Any]],
        select_fn: Any,
    ) -> tuple[RoleOutcome, int]:
        """Chạy song song k nhánh AI Agent độc lập (Best-of-K), chấm tất định và chỉ ghi bằng chứng của nhánh thắng."""

        async def _run_one(spec: Mapping[str, Any]) -> tuple[str, RoleOutcome, ToolSession, str]:
            return await self._run_branch_spec(
                role, inv, body, available, tracker, handler=handler, seed_shown=seed_shown, spec=spec
            )

        results: list[tuple[str, RoleOutcome, ToolSession, str]] = list(
            await asyncio.gather(*(_run_one(s) for s in branch_specs))
        )
        # Cứu hộ thích nghi (Adaptive Rescue): chỉ kích hoạt khi KHÔNG có nhánh nào hợp lệ qua trọng tài ban đầu
        # và có nhánh chuyên gia bị NO_OUTPUT — tránh lãng phí token trên các ca nhánh còn lại đã thành công.
        _, pre_summary = select_fn(inv, task, [(n, o.output, s) for n, o, s, _ in results])
        pre_map: dict[str, Any] = (
            dict(cast("Mapping[str, Any]", pre_summary)) if isinstance(pre_summary, Mapping) else {}
        )
        raw_branches = pre_map.get("branches")
        pre_branches: list[Any] = (
            list(cast("Sequence[Any]", raw_branches)) if isinstance(raw_branches, Sequence) else []
        )
        any_clean = any(
            isinstance(b, Mapping)
            and bool(cast("Mapping[str, Any]", b).get("accepted"))
            and bool(cast("Mapping[str, Any]", b).get("has_mismatch"))
            and not bool(cast("Mapping[str, Any]", b).get("wrong_dir"))
            and not bool(cast("Mapping[str, Any]", b).get("wrong_stage"))
            for b in pre_branches
        )
        if not any_clean:
            for idx, (spec, (bname, outcome, _, _)) in enumerate(zip(branch_specs, results, strict=True)):
                if (outcome.output is None or outcome.failure is not None) and bname in (
                    "bottom_up_alert_hunter",
                    "error_to_alert_mapper",
                    "early_check_ifdef_hunter",
                ):
                    rescue_spec = {
                        **spec,
                        "name": f"{bname}_rescue",
                        "max_tool_calls": max(13, int(spec.get("max_tool_calls") or 11) + 2),
                        "max_tokens": max(145_000, int(spec.get("max_tokens") or 110_000) + 35_000),
                    }
                    results[idx] = await _run_one(rescue_spec)
        raw_idx, raw_summary = select_fn(inv, task, [(n, o.output, s) for n, o, s, _ in results])
        win_idx = int(raw_idx)
        summary: dict[str, Any] = (
            dict(cast("Mapping[str, Any]", raw_summary)) if isinstance(raw_summary, Mapping) else {}
        )
        self._log(
            "tournament",
            {"role": role, "task_type": body.get("task_type"), "winner_index": win_idx, **summary},
            inv.requirement.requirement_id,
            round=tracker.rounds,
        )
        _, win_outcome, win_session, win_msg_id = results[win_idx]
        new = await handler.handle(inv, task, win_outcome.output, win_session, win_msg_id)
        self._log_task_result(inv, task, new, round=tracker.rounds, msg_id=win_msg_id)
        return win_outcome, new

    async def _run_role(
        self,
        role: str,
        inv: Investigation,
        body: dict[str, Any],
        available: Mapping[str, Labeled[Any]],
        tracker: BudgetTracker,
        *,
        handler: TaskHandler | None = None,
        task: TaskSpec | None = None,
        seed_shown: frozenset[tuple[str, int]] = frozenset(),
        model_key: str | None = None,
    ) -> tuple[RoleOutcome, int]:
        env = self._envelope(inv, role, body, tracker)
        self._trace_envelope(env)
        context = self._ctx.build(role, available)
        profile = self._policy.profile(role)
        session = ToolSession(
            self.run_id, role, inv.requirement.requirement_id, max_tool_calls=profile.budget_per_task.tool_calls
        )
        session.model_key = model_key
        session.shown_lines |= (
            seed_shown  # dòng mã đã nằm trong ngữ cảnh chuẩn bị sẵn: agent được phép dẫn như khi tự đọc
        )
        precheck: Any = getattr(handler, "precheck", None)
        if precheck is not None:
            # Handler có cổng kiểm tra thuần (không ghi): runtime agent dùng để cho agent làm lại trước khi trả kết quả.
            session.output_check = lambda out: precheck(inv, out, session)
        started = time.monotonic()
        outcome = await self._runner.run(env, context, session)
        duration_ms = int((time.monotonic() - started) * 1000)
        tracker.charge_tokens(outcome.tokens)
        tracker.charge_tool_calls(session.tool_calls)
        output = outcome.output
        self._log(
            "role_run",
            {
                "msg_id": env.msg_id,
                "role": role,
                "task_type": body.get("task_type"),
                "duration_ms": duration_ms,
                "tokens": outcome.tokens,
                "tool_calls": session.tool_calls,
                "output_retries": session.output_rejections,
                "ok": output is not None,
                "failure": outcome.failure,
                "schema": type(output).__name__ if output is not None else None,
                # Kế hoạch đã có sự kiện `plan`; vai trò khác thì lưu đầu ra có cấu trúc để phân tích sau.
                "output": _clip(output.model_dump(mode="json"))
                if output is not None and role != self._loop.planner_role
                else None,
            },
            inv.requirement.requirement_id,
            round=tracker.rounds,
        )
        if outcome.failure is not None or outcome.output is None:
            self._log_role_failure(inv, role, outcome, env.msg_id, round=tracker.rounds)
        new = 0
        if handler is not None and task is not None:
            new = await handler.handle(inv, task, outcome.output, session, env.msg_id)
            self._log_task_result(inv, task, new, round=tracker.rounds, msg_id=env.msg_id)
        return outcome, new

    def _log_role_failure(
        self, inv: Investigation, role: str, outcome: RoleOutcome, msg_id: str, *, round: int
    ) -> None:
        """Vai trò không trả đầu ra dùng được (lỗi mô hình, hết lượt thử, sai schema): để lại dấu vết, không đổi luồng."""
        self._log(
            "role_failure",
            {"role": role, "msg_id": msg_id, "failure": outcome.failure or "NO_OUTPUT"},
            inv.requirement.requirement_id,
            round=round,
        )

    def _log_task_result(self, inv: Investigation, task: TaskSpec, new: int, *, round: int, msg_id: str) -> None:
        self._log(
            "task_result",
            {"task_type": task.task_type, "target": task.target_role, "msg_id": msg_id, "new_evidence": new},
            inv.requirement.requirement_id,
            round=round,
        )

    def _envelope(self, inv: Investigation, to_role: str, body: dict[str, Any], tracker: BudgetTracker) -> Envelope:
        return self._envelopes.make(
            requirement_id=inv.requirement.requirement_id,
            from_role=HUB,
            to_role=to_role,
            kind=MessageKind.DISPATCH,
            round=tracker.rounds,
            body=body,
            budget_left=tracker.remaining(),
        )

    def _trace_envelope(self, env: Envelope) -> None:
        self._trace.append(
            self.run_id, "message", env.model_dump(mode="json"), role=env.to_role, requirement_id=env.requirement_id
        )

    def _log(self, kind: str, payload: dict[str, Any], requirement_id: str, *, round: int) -> None:
        self._trace.append(self.run_id, kind, {"round": round, **payload}, role=HUB, requirement_id=requirement_id)
