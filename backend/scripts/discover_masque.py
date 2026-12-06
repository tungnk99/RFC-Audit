"""Dual-Loop RFC Non-Conformance Discovery & Verification Pipeline for MASQUE (RFC 9297 / RFC 9298).

Phase 1 (Bottom-Up Code-Driven Discovery):
  Reads protocol source files of ANY target repo (Go/Rust/C) alongside the full normative
  MUST/SHALL catalog extracted from RFC 9297 & RFC 9298, and asks the configured LLM to
  identify EVERY potential RFC non-conformance defect (file, symbol, lines, root cause,
  impact, patch, and executable wire probe specification).

Phase 2 (Evidence-Based Docker Verification):
  Every wire-testable LLM hypothesis is automatically executed in `--network none` Docker
  against BOTH the target SUT and an independent reference implementation (`volto` or
  `masque-ref`). Hypotheses that fail on SUT and pass on Reference are promoted to
  `VERIFIED_VIOLATION`; hypotheses where SUT actually behaves conformantly are automatically
  filtered as `REFUTED_FALSE_POSITIVE` (0% hallucinated violations).

Usage:
  uv run --env-file .env python scripts/discover_masque.py --sut masque-go --ref volto --code-root eval/sut/masque-go --model DeepSeek-V4-Flash --out runs/real/discover_masque_go_deepseek
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from rfcv.backends.docker_launcher import DockerSutLauncher, default_specs
from rfcv.backends.masque import MasqueBackend
from rfcv.domains.rfc_protocol.schemas import ScenarioProposal

ROOT = Path(__file__).resolve().parents[1]

PROBE_CATALOG_DOC = """\
Supported executable wire probes (choose `probe_kind` ONLY from this list if wire-testable, else `static_only`):
1. `connect_udp_request`: sends an HTTP/3 Extended CONNECT request.
   Params:
     - `method`: string (default "CONNECT", e.g. "GET")
     - `protocol`: string (default "connect-udp", e.g. "connect-foo" or "")
     - `scheme`: string (default "https")
     - `path`: string optional (use `{echo_port}` for valid UDP echo target port, e.g. "/.well-known/masque/udp/127.0.0.1/{echo_port}/")
     - `target_host`: string (default "127.0.0.1")
     - `target_port`: int or "echo" (e.g. 0, 65536, -1, "echo")
     - `capsule_protocol`: string or null (default "?1"; e.g. "1", "?0", "?1;foo=bar", null)
     - `content_type`: string or null (e.g. "text/plain")
     - `content_length`: string/int or null (e.g. "5")
     - `transfer_encoding`: string or null (e.g. "chunked")
   `expect_conformant`: one of:
     - "reject_4xx_or_h3_error" (conformant server rejects with 4xx/5xx or H3 error, NOT 2xx)
     - "accept_2xx" (conformant server accepts with 2xx, NOT 4xx)
     - "no_forbidden_response_header" (2xx must not have content-length/transfer-encoding; non-2xx must not have capsule-protocol)
2. `capsule_send`: opens a valid CONNECT-UDP tunnel, then sends a Capsule in HTTP/3 DATA frame.
   Params:
     - `capsule_type`: int (e.g. 0 for DATAGRAM capsule, 23 for unknown GREASE 0x17)
     - `context_id`: int (default 0, used when capsule_type==0 and truncate_bytes==0)
     - `payload`: string (default "rfcv-capsule")
     - `truncate_bytes`: int (default 0; >0 truncates payload by N bytes)
     - `fin`: bool (default false; true sends FIN on stream)
     - `probe_echo`: bool (default false; true probes UDP echo afterwards to check tunnel_alive_after)
   `expect_conformant`: one of:
     - "h3_message_error" (conformant server aborts stream with H3_MESSAGE_ERROR)
     - "tunnel_alive" (conformant server silently skips unknown capsule and keeps tunnel alive)
     - "forward_udp" (conformant server forwards DATAGRAM capsule payload to UDP target)
3. `h3_datagram_send`: sends an HTTP/3 Datagram (QUIC DATAGRAM frame).
   Params:
     - `stream_kind`: "tunnel" or "get_stream"
     - `context_id`: int (e.g. 0, 2)
     - `payload`: string (default "rfcv-dgram")
     - `raw_empty`: bool (default false; true sends 0-byte QUIC DATAGRAM)
     - `probe_echo`: bool (default true for tunnel)
   `expect_conformant`: one of:
     - "drop_and_keep_alive" (must NOT forward UDP and tunnel must stay alive)
     - "h3_datagram_error" (must abort stream/connection with H3_DATAGRAM_ERROR)
4. `static_only`: requirement cannot be tested by the HTTP/3 wire probes above (e.g. OS-level IPv4 DF bit `IP_MTU_DISCOVER`, ECN Not-ECT marking, 2-minute idle timeout, or HTTP/1.1).
"""


@dataclass
class Hypothesis:
    id: str
    rfc_ref: str
    rfc_requirement: str
    file: str
    symbol: str
    line_start: int
    line_end: int
    root_cause: str
    impact: str
    suggested_patch: str
    probe_kind: str
    probe_params: dict[str, Any] = field(default_factory=dict)
    expect_conformant: str = ""
    # Filled in Phase 2 (Verification):
    status: str = "PENDING"  # VERIFIED_VIOLATION | REFUTED_FALSE_POSITIVE | INCONCLUSIVE_REF_DISAGREE | STATIC_ONLY
    sut_obs: dict[str, Any] = field(default_factory=dict)
    ref_obs: dict[str, Any] = field(default_factory=dict)
    sut_pass: bool | None = None
    ref_pass: bool | None = None


def load_dotenv() -> dict[str, str]:
    env = dict(os.environ)
    env_file = ROOT / ".env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            s = raw.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                v = v.strip().strip('"').strip("'")
                if v:
                    env.setdefault(k.strip(), v)
    return env


def extract_rfc_normative_catalog(rfc_dir: Path) -> str:
    """Extract all server-relevant MUST/MUST NOT/SHALL sentences from RFC 9297 and RFC 9298."""
    out_lines: list[str] = []
    for rfc in ("rfc9297", "rfc9298"):
        p = rfc_dir / f"{rfc}.txt"
        if not p.is_file():
            continue
        raw = p.read_text(encoding="utf-8", errors="replace")
        lines = [
            ln
            for ln in raw.splitlines()
            if not re.match(r"^\s*(RFC \d+|Schinazi|Kuehlewind|Standards Track|\[Page \d+\])", ln)
        ]
        clean = "\n".join(lines)
        sec = "0"
        out_lines.append(f"=== {rfc.upper()} NORMATIVE REQUIREMENTS ===")
        for para in re.split(r"\n\s*\n", clean):
            s = para.strip()
            m = re.match(r"^(\d+(?:\.\d+)*)\.\s+([^\n]+)", s)
            if m:
                sec = f"{m.group(1)} {m.group(2).strip()}"
                continue
            if "http/1.1" in sec.lower() or sec.startswith("1.1 ") or "iana" in sec.lower():
                continue
            flat = " ".join(s.split())
            for sent in re.split(r"(?<=[.!?])\s+", flat):
                if re.search(r"\b(MUST NOT|MUST|SHALL NOT|SHALL)\b", sent):
                    out_lines.append(f"[{rfc.upper()} §{sec}] {sent}")
    return "\n".join(out_lines)


def harvest_protocol_source(code_root: Path, max_chars: int = 36000) -> str:
    """Harvest non-test protocol source files (Go/Rust/C) with 1-based line numbers."""
    exts = {".go", ".rs", ".c", ".h"}
    skip_dirs = {"tests", "test", "fuzz", "docs", "doc", "target", "vendor", ".git", "script"}
    candidates: list[tuple[int, Path]] = []
    priority_names = ("proxy", "request", "capsule", "datagram", "conn", "uri", "h3", "udp", "server")

    for p in sorted(code_root.rglob("*")):
        if not p.is_file() or p.suffix not in exts:
            continue
        rel = p.relative_to(code_root)
        if any(part.lower() in skip_dirs for part in rel.parts[:-1]):
            continue
        if p.name.endswith("_test.go") or p.name.startswith("test_"):
            continue
        score = sum(1 for k in priority_names if k in rel.as_posix().lower())
        candidates.append((-score, p))

    candidates.sort(key=lambda t: (t[0], t[1].as_posix()))
    chunks: list[str] = []
    total = 0
    for _neg_score, p in candidates:
        rel = p.relative_to(code_root).as_posix()
        numbered = "\n".join(
            f"{i:4d}: {ln}" for i, ln in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1)
        )
        block = f"\n--- FILE: {rel} ---\n{numbered}\n"
        if total + len(block) > max_chars:
            if total == 0:
                chunks.append(block[:max_chars])
            continue
        chunks.append(block)
        total += len(block)
    return "".join(chunks)


def call_llm_discover(
    *,
    base_url: str,
    api_key: str,
    model: str,
    rfc_catalog: str,
    source_code: str,
) -> tuple[list[Hypothesis], dict[str, Any]]:
    system_prompt = (
        "You are a senior IETF protocol security auditor specializing in MASQUE (RFC 9297 HTTP Datagrams & "
        "Capsule Protocol, RFC 9298 CONNECT-UDP over HTTP/3).\n"
        "Your job is to perform a thorough, EXHAUSTIVE bottom-up audit of the provided server source code "
        "against the normative MUST/MUST NOT/SHALL requirements of RFC 9297 and RFC 9298.\n"
        "Find the most important concrete non-conformance defects in the code (up to 15 highest-confidence "
        "defects: request/header/URI validation bugs, Capsule framing/truncation/DATAGRAM-capsule bugs, "
        "Context-ID/datagram bugs, and OS-level bugs like IPv4 DF bit or ECN). Keep each text field concise (1-2 sentences).\n"
        "Be precise: cite exact file paths, function/symbol names, and 1-based line numbers from the provided code.\n"
        "For each defect, specify an executable wire probe from the Probe Catalog whenever possible, or `static_only` "
        "if it cannot be observed via HTTP/3 wire probes.\n"
        "Return ONLY valid JSON matching this schema:\n"
        '{"hypotheses": [{"id": "H-01", "rfc_ref": "RFC9297 §3.4", "rfc_requirement": "...", '
        '"file": "...", "symbol": "...", "line_start": 10, "line_end": 20, "root_cause": "...", '
        '"impact": "...", "suggested_patch": "...", "probe_kind": "connect_udp_request|capsule_send|h3_datagram_send|static_only", '
        '"probe_params": {...}, "expect_conformant": "..."}]}'
    )
    user_prompt = (
        f"{PROBE_CATALOG_DOC}\n\n"
        f"{rfc_catalog}\n\n"
        f"=== TARGET SERVER SOURCE CODE ===\n{source_code}\n\n"
        "Audit the source code above thoroughly and return the JSON object with ALL suspected RFC 9297 / RFC 9298 "
        "non-conformance defects."
    )
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0,
        "max_tokens": 8192,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if "deepseek" in model.lower():
        payload["thinking"] = {"type": "disabled"}

    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "rfcv-discover",
        },
        method="POST",
    )
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=180) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    elapsed = round(time.monotonic() - t0, 2)
    content = raw["choices"][0]["message"]["content"]
    usage = raw.get("usage", {})

    # Extract JSON block (handles ```json ... ``` fences and truncated arrays)
    m = re.search(r"\{.*", content, flags=re.DOTALL)
    if not m:
        raise ValueError(f"LLM did not return JSON: {content[:300]}")
    raw_json = m.group(0)
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        # Recover complete hypothesis objects before truncation point
        dec = json.JSONDecoder()
        arr_idx = raw_json.find("[")
        recovered: list[dict[str, Any]] = []
        if arr_idx != -1:
            pos = arr_idx + 1
            while pos < len(raw_json):
                while pos < len(raw_json) and raw_json[pos] in " \t\r\n,":
                    pos += 1
                if pos >= len(raw_json) or raw_json[pos] != "{":
                    break
                try:
                    obj, end = dec.raw_decode(raw_json, pos)
                    if isinstance(obj, dict):
                        recovered.append(obj)
                    pos = end
                except json.JSONDecodeError:
                    break
        if not recovered:
            raise
        parsed = {"hypotheses": recovered}
    hyps: list[Hypothesis] = []
    for idx, h in enumerate(parsed.get("hypotheses", []), 1):
        hyps.append(
            Hypothesis(
                id=str(h.get("id") or f"H-{idx:02d}"),
                rfc_ref=str(h.get("rfc_ref") or ""),
                rfc_requirement=str(h.get("rfc_requirement") or ""),
                file=str(h.get("file") or ""),
                symbol=str(h.get("symbol") or ""),
                line_start=int(h.get("line_start") or 0),
                line_end=int(h.get("line_end") or 0),
                root_cause=str(h.get("root_cause") or ""),
                impact=str(h.get("impact") or ""),
                suggested_patch=str(h.get("suggested_patch") or ""),
                probe_kind=str(h.get("probe_kind") or "static_only"),
                probe_params=dict(h.get("probe_params") or {}),
                expect_conformant=str(h.get("expect_conformant") or ""),
            )
        )
    meta = {
        "model": model,
        "llm_seconds": elapsed,
        "prompt_tokens": usage.get("prompt_tokens", 0),
        "completion_tokens": usage.get("completion_tokens", 0),
        "total_tokens": usage.get("total_tokens", 0),
    }
    return hyps, meta


def _build_scenario(h: Hypothesis) -> ScenarioProposal | None:
    p = h.probe_params
    if h.probe_kind == "connect_udp_request":
        args: dict[str, Any] = {"type": "connect_udp"}
        for k in (
            "method",
            "protocol",
            "scheme",
            "authority",
            "path",
            "target_host",
            "target_port",
            "capsule_protocol",
            "content_type",
            "content_length",
            "transfer_encoding",
        ):
            if k in p and p[k] is not None:
                args[k] = p[k]
        steps = [
            {"op": "connect", "args": {"alpn": "h3"}},
            {"op": "send_msg", "args": args},
            {"op": "expect", "args": {"within_ms": 2000}},
        ]
    elif h.probe_kind == "capsule_send":
        args = {"type": "capsule"}
        for k in ("capsule_type", "context_id", "payload", "truncate_bytes", "fin", "probe_echo"):
            if k in p and p[k] is not None:
                args[k] = p[k]
        steps = [
            {"op": "connect", "args": {"alpn": "h3"}},
            {"op": "complete_handshake", "args": {"protocol": "connect-udp"}},
            {"op": "send_msg", "args": args},
            {"op": "expect", "args": {"within_ms": 2000}},
        ]
    elif h.probe_kind == "h3_datagram_send":
        args = {"type": "h3_datagram"}
        for k in ("stream_kind", "context_id", "payload", "raw_empty", "probe_echo"):
            if k in p and p[k] is not None:
                args[k] = p[k]
        steps = [{"op": "connect", "args": {"alpn": "h3"}}]
        if args.get("stream_kind", "tunnel") == "tunnel":
            steps.append({"op": "complete_handshake", "args": {"protocol": "connect-udp"}})
        steps.append({"op": "send_msg", "args": args})
        steps.append({"op": "expect", "args": {"within_ms": 2000}})
    else:
        return None
    return ScenarioProposal.model_validate(
        {"requirement_id": h.id, "reach_state": "connected", "steps": steps, "bindings": {}}
    )


def _eval_conformant(expect: str, obs: dict[str, Any]) -> bool:
    st = int(obs.get("status_code") or 0)
    alert = str(obs.get("alert") or "none")
    if expect == "reject_4xx_or_h3_error":
        return (400 <= st < 600) or (alert != "none" and not (200 <= st < 300))
    if expect == "accept_2xx":
        return 200 <= st < 300
    if expect == "no_forbidden_response_header":
        return str(obs.get("forbidden_header") or "none") == "none"
    if expect == "h3_message_error":
        return alert == "h3_message_error"
    if expect == "tunnel_alive":
        return bool(obs.get("tunnel_alive_after")) and not bool(obs.get("closed"))
    if expect == "forward_udp":
        return bool(obs.get("udp_forwarded"))
    if expect == "drop_and_keep_alive":
        return (not bool(obs.get("udp_forwarded"))) and bool(obs.get("tunnel_alive_after"))
    if expect == "h3_datagram_error":
        return alert == "h3_datagram_error"
    return False


async def verify_hypotheses(
    hyps: list[Hypothesis],
    *,
    sut_impl: str,
    ref_impl: str,
) -> list[Hypothesis]:
    launcher = DockerSutLauncher(default_specs(sut_impl=sut_impl))
    backend = MasqueBackend()

    for h in hyps:
        sc = _build_scenario(h)
        if sc is None or not backend.validate(sc).ok:
            h.status = "STATIC_ONLY"
            continue
        async with launcher.start(sut_impl, coverage=False, environment=0) as ep_sut:
            tr_sut = await backend.run(sc, {}, ep_sut, seed=1)
        async with launcher.start(ref_impl, coverage=False, environment=0) as ep_ref:
            tr_ref = await backend.run(sc, {}, ep_ref, seed=1)

        h.sut_obs = dict(tr_sut.observation)
        h.ref_obs = dict(tr_ref.observation)
        if not tr_sut.trigger_reached or not tr_ref.trigger_reached:
            h.status = "INCONCLUSIVE_PROBE_ERROR"
            continue

        h.sut_pass = _eval_conformant(h.expect_conformant, h.sut_obs)
        h.ref_pass = _eval_conformant(h.expect_conformant, h.ref_obs)

        if (not h.sut_pass) and h.ref_pass:
            h.status = "VERIFIED_VIOLATION"
        elif h.sut_pass:
            h.status = "REFUTED_FALSE_POSITIVE"
        else:
            h.status = "INCONCLUSIVE_REF_DISAGREE"
    return hyps


def write_markdown_report(out_md: Path, sut: str, ref: str, meta: dict[str, Any], hyps: list[Hypothesis]) -> None:
    verified = [h for h in hyps if h.status == "VERIFIED_VIOLATION"]
    refuted = [h for h in hyps if h.status == "REFUTED_FALSE_POSITIVE"]
    static = [h for h in hyps if h.status == "STATIC_ONLY"]
    inconclusive = [h for h in hyps if h.status.startswith("INCONCLUSIVE")]

    lines = [
        f"# Báo cáo Khám phá & Kiểm chứng Tự động (Dual-Loop) — `{sut}` vs `{ref}`",
        "",
        f"- **Mô hình LLM:** `{meta['model']}` (`{meta['total_tokens']}` tokens, `{meta['llm_seconds']}s`)",
        f"- **Tổng nghi vấn LLM đề xuất (Pha 1):** **{len(hyps)}**",
        f"- **Lỗi thật đã kiểm chứng (`VERIFIED_VIOLATION`):** **{len(verified)}**",
        f"- **Ảo giác / Báo oan LLM đã tự động lọc bỏ (`REFUTED_FALSE_POSITIVE`):** **{len(refuted)}**",
        f"- **Chỉ kiểm toán tĩnh (`STATIC_ONLY` — tầng OS/Kernel):** **{len(static)}**",
        f"- **Chưa kết luận (`INCONCLUSIVE`):** **{len(inconclusive)}**",
        "",
        "## Bảng tổng hợp kết quả kiểm chứng",
        "",
        "| ID | RFC | Vị trí mã nguồn | Trạng thái | SUT obs | Ref obs |",
        "| :--- | :--- | :--- | :---: | :--- | :--- |",
    ]
    for h in hyps:
        loc = f"`{h.file}:{h.line_start}-{h.line_end}` (`{h.symbol}`)"
        s_obs = (
            f"status={h.sut_obs.get('status_code')}, alert={h.sut_obs.get('alert')}, fwd={h.sut_obs.get('udp_forwarded')}"
            if h.sut_obs
            else "-"
        )
        r_obs = (
            f"status={h.ref_obs.get('status_code')}, alert={h.ref_obs.get('alert')}, fwd={h.ref_obs.get('udp_forwarded')}"
            if h.ref_obs
            else "-"
        )
        lines.append(f"| {h.id} | {h.rfc_ref} | {loc} | **{h.status}** | {s_obs} | {r_obs} |")

    if verified:
        lines.extend(["", "## Phân tích chuyên sâu các lỗi thật đã kiểm chứng (`VERIFIED_VIOLATION`)", ""])
        for h in verified:
            lines.extend(
                [
                    f"### {h.id}: {h.rfc_ref} — `{h.file}:{h.line_start}-{h.line_end}` (`{h.symbol}`)",
                    f"- **Yêu cầu RFC:** {h.rfc_requirement}",
                    f"- **Nguyên nhân gốc trong mã nguồn:** {h.root_cause}",
                    f"- **Bằng chứng thực thi Docker (`T3`):** SUT (`{sut}`) = `{h.sut_obs}` (**FAIL**) vs. Reference (`{ref}`) = `{h.ref_obs}` (**PASS**).",
                    f"- **Tác động thực tế:** {h.impact}",
                    f"- **Đề xuất bản vá:** {h.suggested_patch}",
                    "",
                ]
            )

    out_md.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sut", required=True, help="SUT impl name in docker_launcher (e.g. masque-go, volto)")
    ap.add_argument("--ref", required=True, help="Reference impl name (e.g. volto, masque-ref)")
    ap.add_argument("--code-root", required=True, help="Path to target repo source code")
    ap.add_argument("--model", default="DeepSeek-V4-Flash")
    ap.add_argument("--base-url", default="https://mkp-api.fptcloud.com/v1")
    ap.add_argument("--api-key-env", default="FPT_API_KEY")
    ap.add_argument("--out", required=True, help="Output directory")
    args = ap.parse_args()

    env = load_dotenv()
    api_key = env.get(args.api_key_env, "")
    if not api_key:
        raise SystemExit(f"Missing API key env var: {args.api_key_env}")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    rfc_catalog = extract_rfc_normative_catalog(ROOT / "inputs" / "rfc")
    source_code = harvest_protocol_source(Path(args.code_root))
    print(
        f"[Phase 1] Running blind Code-Driven Discovery with {args.model} on {args.sut} ({len(source_code)} chars source)...",
        flush=True,
    )
    hyps, meta = call_llm_discover(
        base_url=args.base_url,
        api_key=api_key,
        model=args.model,
        rfc_catalog=rfc_catalog,
        source_code=source_code,
    )
    print(
        f"[Phase 1] Proposed {len(hyps)} hypotheses in {meta['llm_seconds']}s ({meta['total_tokens']} tokens).",
        flush=True,
    )

    print(
        f"[Phase 2] Verifying wire-testable hypotheses in --network none Docker ({args.sut} vs {args.ref})...",
        flush=True,
    )
    hyps = asyncio.run(verify_hypotheses(hyps, sut_impl=args.sut, ref_impl=args.ref))

    summary = {
        "sut": args.sut,
        "ref": args.ref,
        "meta": meta,
        "counts": {
            "total_proposed": len(hyps),
            "verified_violation": sum(1 for h in hyps if h.status == "VERIFIED_VIOLATION"),
            "refuted_false_positive": sum(1 for h in hyps if h.status == "REFUTED_FALSE_POSITIVE"),
            "static_only": sum(1 for h in hyps if h.status == "STATIC_ONLY"),
            "inconclusive": sum(1 for h in hyps if h.status.startswith("INCONCLUSIVE")),
        },
        "hypotheses": [asdict(h) for h in hyps],
    }
    (out_dir / "discover_result.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    write_markdown_report(out_dir / "discover_report.md", args.sut, args.ref, meta, hyps)
    print(json.dumps(summary["counts"], indent=2), flush=True)


if __name__ == "__main__":
    main()
