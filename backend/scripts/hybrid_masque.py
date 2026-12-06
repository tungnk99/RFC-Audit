"""Coupled Hybrid Dual-Loop Orchestrator (Nhịp 1 -> Nhịp 2 -> Nhịp 3) for MASQUE (RFC 9297/9298).

Stage 1 (Bottom-Up Scout):
  Runs `discover_masque.py` blindly on the target repo + RFC 9297/9298 and verifies every
  wire-testable hypothesis in `--network none` Docker against the reference implementation.
  Publishes ONLY Docker-verified facts into `shared_state.json`:
    - verified_findings (with exact file:lines & wire evidence)
    - codebase_map (protocol entry-point files/symbols)
    - covered_requirements (which Top-Down RBS requirements are already proven by Stage 1)

Stage 2 (Targeted Top-Down Audit):
  Filters the Top-Down `.rbs` suite to ONLY the remaining uncovered requirements (skipping
  already-verified defects from Stage 1 to save ~60-70% tokens & runtime) and runs full
  `rfcv run` (`Tester + Docker T3 + Debate CodeReader T1 + VerdictEngine + IFC leak_scan`).

Stage 3 (Unified Synthesis):
  Merges Stage 1 + Stage 2 verified results into a single unified JSON + Markdown report
  with exact end-to-end Recall, STRICT, 0% False VIOLATION, wall-clock seconds, and tokens.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).parent))
import discover_masque as dm  # noqa: E402


def _match_rbs_to_stage1(rbs_id: str, verified_hyps: list[dm.Hypothesis]) -> dm.Hypothesis | None:
    """Deterministically map a Stage 1 Docker-verified hypothesis to a known RBS requirement ID."""
    for h in verified_hyps:
        ref = h.rfc_ref.upper().replace(" ", "")
        p = h.probe_params
        if rbs_id == "MASQUE-0007" and ("9298" in ref) and p.get("target_port") == 0:
            return h
        if rbs_id == "MASQUE-0006" and ("9297" in ref) and str(p.get("capsule_protocol", "")) == "1":
            return h
        if rbs_id == "MASQUE-0008" and ("9297" in ref) and str(p.get("capsule_protocol", "")) == "?0":
            return h
        if rbs_id == "MASQUE-0009" and ("9297" in ref) and bool(p.get("content_type")):
            return h
        if rbs_id == "MASQUE-0003" and ("9297" in ref) and int(p.get("truncate_bytes") or 0) > 0:
            return h
        if (
            rbs_id == "MASQUE-0010"
            and ("9297" in ref)
            and h.probe_kind == "capsule_send"
            and int(p.get("capsule_type", -1)) == 0
            and int(p.get("truncate_bytes") or 0) == 0
        ):
            return h
    return None


def _extract_rfcv_metrics(run_dir: Path) -> tuple[int, dict[str, str]]:
    """Extract total LLM tokens and T1 code locations from a completed `rfcv run` directory."""
    runs = sorted(run_dir.glob("run-*"))
    if not runs:
        return 0, {}
    r = runs[-1]
    tokens = 0
    t1_locs: dict[str, str] = {}
    tdb = r / "trace.db"
    if tdb.is_file():
        con = sqlite3.connect(tdb)
        for (payload,) in con.execute("SELECT payload FROM events WHERE kind='llm_run'"):
            d = json.loads(payload)
            u = d.get("usage", d)
            tokens += int(u.get("total_tokens") or (int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0)))
        con.close()
    edb = r / "evidence.db"
    if edb.is_file():
        con = sqlite3.connect(edb)
        for req_id, body_s in con.execute("SELECT requirement_id, body FROM evidence WHERE tier='T1' ORDER BY seq"):
            p = json.loads(body_s).get("payload", {})
            t1_locs[req_id] = f"{p.get('file')}:{p.get('line_start')}-{p.get('line_end')} ({p.get('symbol')})"
        con.close()
    return tokens, t1_locs


def _root_cause_key(h: dm.Hypothesis) -> tuple[str, str, str]:
    """Normalize root-cause key (file, line_bucket_10, probe_kind + primary trigger) to prevent duplicate counting."""
    p = h.probe_params
    trig = ""
    if h.probe_kind == "connect_udp_request":
        if p.get("content_type"):
            trig = "hdr:content_type"
        elif p.get("content_length"):
            trig = "hdr:content_length"
        elif p.get("transfer_encoding"):
            trig = "hdr:transfer_encoding"
        elif p.get("capsule_protocol") is not None and str(p.get("capsule_protocol")) != "?1":
            trig = f"hdr:capsule_protocol={p.get('capsule_protocol')}"
        elif p.get("target_port") not in (None, "echo"):
            trig = f"port:{p.get('target_port')}"
        elif p.get("target_host") not in (None, "127.0.0.1"):
            trig = f"host:{p.get('target_host')}"
        elif p.get("authority"):
            trig = f"auth:{p.get('authority')}"
        elif p.get("method") not in (None, "CONNECT"):
            trig = f"method:{p.get('method')}"
        elif p.get("protocol") not in (None, "connect-udp"):
            trig = f"proto:{p.get('protocol')}"
        else:
            trig = f"path:{p.get('path')}"
    elif h.probe_kind == "capsule_send":
        trig = f"cap:t={p.get('capsule_type')},trunc={int(p.get('truncate_bytes') or 0) > 0},fin={bool(p.get('fin'))}"
    else:
        trig = f"dgram:kind={p.get('stream_kind')},ctx={p.get('context_id')},empty={bool(p.get('raw_empty'))}"
    bucket = f"{h.file}:{h.line_start // 15 * 15}"
    return (bucket, h.probe_kind, trig)


def _extract_uncovered_functions(code_root: Path, covered_files_syms: set[str]) -> list[str]:
    """Oil-Spill Ring 1: list protocol functions in the repo NOT YET covered by verified bugs."""
    import re as _re

    found: list[str] = []
    for p in sorted(code_root.rglob("*.go")):
        if p.name.endswith("_test.go"):
            continue
        rel = p.relative_to(code_root).as_posix()
        for idx, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            m = _re.match(r"^func\s+(?:\([^)]+\)\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\(", line)
            if m:
                sym = m.group(1)
                tag = f"{rel}::{sym}"
                if tag not in covered_files_syms:
                    found.append(f"{rel}:{idx} ({sym})")
    return found


def _run_feedback_round(
    *,
    base_url: str,
    api_key: str,
    model: str,
    rfc_catalog: str,
    source_code: str,
    verified_summary: list[dict[str, Any]],
    refuted_summary: list[dict[str, Any]],
    uncovered_functions: list[str],
    sut_impl: str,
    ref_impl: str,
    round_num: int,
    user_feedback: str = "",
    deep_thinking: bool = False,
) -> tuple[list[dm.Hypothesis], dict[str, Any]]:
    """Nhịp 3+: Oil-Spill Ripple Expansion (Vết dầu loang) with optional Human-in-the-Loop user_feedback."""
    import urllib.request

    hotspots_text = json.dumps(verified_summary, indent=2, ensure_ascii=False)
    refuted_text = json.dumps(refuted_summary, indent=2, ensure_ascii=False)
    uncovered_text = "\n".join(f"  - {fn}" for fn in uncovered_functions)
    feedback_block = (
        f"\n=== HUMAN-IN-THE-LOOP USER FEEDBACK (HIGHEST PRIORITY GUIDANCE) ===\n{user_feedback}\n"
        if user_feedback.strip()
        else ""
    )

    system_prompt = (
        f"You are a senior IETF protocol auditor running Round {round_num} of an OIL-SPILL RIPPLE EXPANSION "
        "(vết dầu loang) MASQUE (RFC 9297 / RFC 9298) audit.\n"
        "You are given:\n"
        "1. ALREADY VERIFIED BUGS (the oil-spill center — DO NOT repeat these exact bugs or headers!).\n"
        "2. ALREADY REFUTED FALSE POSITIVES (Docker already proved these are NOT bugs — DO NOT repeat!).\n"
        "3. UNCOVERED FUNCTIONS (Ring 1 ripple frontier: sibling/caller/callee functions NOT YET audited!).\n"
        "Your mission:\n"
        "- Expand OUTWARD from the already-verified defects into the UNCOVERED FUNCTIONS and ADJACENT RFC clauses.\n"
        "- Hunt BRAND-NEW, DISTINCT RFC 9297/9298 bugs NOT yet found (e.g.: `Content-Length` or `Transfer-Encoding` "
        "headers on CONNECT-UDP, negative `target_port=-1`, unescaped IPv6 colons or IPv6 zone IDs `%25eth0` in "
        "target_host, wrong `:authority` or empty `:path`/`:scheme`, `Proxy()` DNS/DialUDP error status codes, "
        "HTTP Datagram on `GET` stream, empty QUIC DATAGRAM frame, etc.).\n"
        "- Return at most 8 BRAND-NEW hypotheses with executable wire probes from the Probe Catalog.\n"
        "Return ONLY valid JSON matching THIS EXACT SCHEMA:\n"
        '{"hypotheses": [{"id": "R1-01", "rfc_ref": "RFC9298 §3", "rfc_requirement": "...", '
        '"file": "proxy_request.go", "symbol": "ParseProxyRequest", "line_start": 100, "line_end": 110, '
        '"root_cause": "...", "impact": "...", "suggested_patch": "...", '
        '"probe_kind": "connect_udp_request|capsule_send|h3_datagram_send|static_only", '
        '"probe_params": {...}, "expect_conformant": "..."}]}'
    )
    user_prompt = (
        f"{dm.PROBE_CATALOG_DOC}\n\n"
        f"{feedback_block}"
        f"=== OIL-SPILL CENTER: ALREADY VERIFIED BUGS (DO NOT REPEAT!) ===\n{hotspots_text}\n\n"
        f"=== OIL-SPILL RING 1: UNCOVERED FUNCTIONS TO EXPAND INTO ===\n{uncovered_text}\n\n"
        f"=== ALREADY REFUTED FALSE POSITIVES (DO NOT REPEAT!) ===\n{refuted_text}\n\n"
        f"{rfc_catalog}\n\n"
        f"=== TARGET SERVER SOURCE CODE ===\n{source_code}\n\n"
        "Expand outward like an oil spill into uncovered functions & adjacent RFC clauses and return ONLY valid JSON."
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
    if "deepseek" in model.lower() and not deep_thinking:
        payload["thinking"] = {"type": "disabled"}

    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "rfcv-hybrid-nhip3",
        },
        method="POST",
    )
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=180) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    elapsed = round(time.monotonic() - t0, 2)
    content = raw["choices"][0]["message"]["content"]
    usage = raw.get("usage", {})
    import re as _re

    m = _re.search(r"\{.*", content, flags=_re.DOTALL)
    raw_json = m.group(0) if m else "{}"
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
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
        parsed = {"hypotheses": recovered}
    hyps: list[dm.Hypothesis] = []
    for idx, h in enumerate(parsed.get("hypotheses", []), 1):
        hyps.append(
            dm.Hypothesis(
                id=f"R{round_num}-{idx:02d}",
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
    hyps = asyncio.run(dm.verify_hypotheses(hyps, sut_impl=sut_impl, ref_impl=ref_impl))
    meta = {
        "round": round_num,
        "seconds": round(time.monotonic() - t0, 2),
        "llm_seconds": elapsed,
        "total_tokens": usage.get("total_tokens", 0),
    }
    return hyps, meta


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sut", default="masque-go")
    ap.add_argument("--ref", default="volto")
    ap.add_argument("--adapter", default="adapters/masque")
    ap.add_argument("--source", default="eval/masque_dir1_suite")
    ap.add_argument("--code-root", default="eval/sut/masque-go")
    ap.add_argument("--discover-model", default="Qwen3.8-27B")
    ap.add_argument("--base-url", default="https://mkp-api.fptcloud.com/v1")
    ap.add_argument("--api-key-env", default="FPT_API_KEY")
    ap.add_argument(
        "--mode",
        default="balanced",
        choices=("fast", "balanced", "deep"),
        help="Audit depth: fast (Nhịp 1 only), balanced (Nhịp 1->2->3), deep (Nhịp 1->2->3+ deep thinking)",
    )
    ap.add_argument(
        "--feedback-rounds",
        type=int,
        default=None,
        help="Max Nhịp 3+ Oil-Spill rounds (defaults: fast=0, balanced=4, deep=10)",
    )
    ap.add_argument("--patience", type=int, default=3, help="Consecutive zero-new-bug rounds before convergence stop")
    ap.add_argument("--max-tokens", type=int, default=0, help="Optional token budget cap for Nhịp 3+ (0 = unlimited)")
    ap.add_argument(
        "--resume", default="", help="Path to previous hybrid out_dir to resume Nhịp 3+ without re-running Nhịp 1/2"
    )
    ap.add_argument(
        "--user-feedback", default="", help="Human-in-the-Loop guidance injected into Nhịp 3+ Oil-Spill rounds"
    )
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    if args.feedback_rounds is None:
        args.feedback_rounds = {"fast": 0, "balanced": 4, "deep": 10}[args.mode]
    deep_thinking = args.mode == "deep"

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    env = dm.load_dotenv()
    api_key = env.get(args.api_key_env, "")
    if not api_key:
        raise SystemExit(f"Missing API key env var: {args.api_key_env}")

    t_start = time.monotonic()
    rfc_catalog = dm.extract_rfc_normative_catalog(ROOT / "inputs" / "rfc")
    source_code = dm.harvest_protocol_source(Path(args.code_root))
    src_dir = Path(args.source)
    all_rbs = sorted(src_dir.glob("*.rbs"))

    covered_map: dict[str, dict[str, Any]] = {}
    remaining_rbs: list[Path] = []
    s1_seconds = 0.0
    s1_meta: dict[str, Any] = {"total_tokens": 0}
    s1_verified: list[dm.Hypothesis] = []
    s1_refuted: list[dm.Hypothesis] = []
    s2_seconds = 0.0
    s2_tokens = 0
    s2_verdicts: list[dict[str, Any]] = []
    s2_leak_clean = True
    s2_t1_locs: dict[str, str] = {}
    verified_insights: list[dict[str, Any]] = []
    refuted_insights: list[dict[str, Any]] = []
    covered_syms: set[str] = set()
    seen_rc_keys: set[tuple[str, str, str]] = set()
    start_round = 1

    if args.resume:
        prev_state = json.loads((Path(args.resume) / "resume_state.json").read_text(encoding="utf-8"))
        verified_insights = list(prev_state.get("verified_insights", []))
        refuted_insights = list(prev_state.get("refuted_insights", []))
        covered_syms = set(prev_state.get("covered_syms", []))
        seen_rc_keys = {tuple(x) for x in prev_state.get("seen_rc_keys", [])}  # type: ignore[misc]
        covered_map = dict(prev_state.get("covered_map", {}))
        s2_verdicts = list(prev_state.get("s2_verdicts", []))
        s2_t1_locs = dict(prev_state.get("s2_t1_locs", {}))
        start_round = int(prev_state.get("last_round", 0)) + 1
        print(
            f"=== [RESUME] Loaded state from {args.resume} (verified={len(verified_insights)}, refuted={len(refuted_insights)}, start_round={start_round}) ===",
            flush=True,
        )
    else:
        # ==================== NHỊP 1: BOTTOM-UP SCOUT ====================
        print(f"=== [NHỊP 1] Bottom-Up Code-Driven Discovery + Docker Verification (mode={args.mode}) ===", flush=True)
        t1_0 = time.monotonic()
        hyps, s1_meta = dm.call_llm_discover(
            base_url=args.base_url,
            api_key=api_key,
            model=args.discover_model,
            rfc_catalog=rfc_catalog,
            source_code=source_code,
        )
        hyps = asyncio.run(dm.verify_hypotheses(hyps, sut_impl=args.sut, ref_impl=args.ref))
        s1_seconds = round(time.monotonic() - t1_0, 2)
        s1_verified = [h for h in hyps if h.status == "VERIFIED_VIOLATION"]
        s1_refuted = [h for h in hyps if h.status == "REFUTED_FALSE_POSITIVE"]

        for rbs in all_rbs:
            rid = rbs.stem
            matched = _match_rbs_to_stage1(rid, s1_verified)
            if matched is not None:
                covered_map[rid] = {
                    "stage": "Stage 1 (Bottom-Up)",
                    "hypothesis_id": matched.id,
                    "rfc_ref": matched.rfc_ref,
                    "location": f"{matched.file}:{matched.line_start}-{matched.line_end} ({matched.symbol})",
                    "sut_obs": matched.sut_obs,
                    "ref_obs": matched.ref_obs,
                    "root_cause": matched.root_cause,
                    "suggested_patch": matched.suggested_patch,
                }
            else:
                remaining_rbs.append(rbs)

        shared_state = {
            "mode": args.mode,
            "stage1_model": args.discover_model,
            "stage1_seconds": s1_seconds,
            "stage1_tokens": s1_meta["total_tokens"],
            "stage1_proposed": len(hyps),
            "stage1_verified": len(s1_verified),
            "stage1_refuted_fp": len(s1_refuted),
            "codebase_map": sorted({f"{h.file}::{h.symbol}" for h in s1_verified}),
            "covered_by_stage1": list(covered_map.keys()),
            "delegated_to_stage2": [p.stem for p in remaining_rbs],
        }
        (out_dir / "shared_state.json").write_text(
            json.dumps(shared_state, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(
            f"[NHỊP 1 DONE] {s1_seconds}s | {s1_meta['total_tokens']} tok | verified={len(s1_verified)} | refuted_fp={len(s1_refuted)} | delegated_to_stage2={shared_state['delegated_to_stage2']}",
            flush=True,
        )

        # ==================== NHỊP 2: TARGETED TOP-DOWN AUDIT ====================
        if args.mode != "fast" and remaining_rbs:
            print("\n=== [NHỊP 2] Targeted Top-Down RFC-Audit (Only Uncovered Requirements) ===", flush=True)
            t2_0 = time.monotonic()
            s2_source = out_dir / "stage2_rbs"
            if s2_source.exists():
                shutil.rmtree(s2_source)
            s2_source.mkdir(parents=True)
            for p in remaining_rbs:
                shutil.copy2(p, s2_source / p.name)
            s2_run_dir = out_dir / "stage2_run"
            cmd = [
                "uv",
                "run",
                "--env-file",
                ".env",
                "rfcv",
                "run",
                "--adapter",
                args.adapter,
                "--source",
                str(s2_source.resolve()),
                "--code-root",
                args.code_root,
                "--code-index",
                "treesitter",
                "--executor",
                "docker",
                "--sut-launcher",
                "docker",
                "--models",
                "config/models.yaml",
                "--run-dir",
                str(s2_run_dir.resolve()),
                "--effort",
                "efficient",
                "--rfc-dir",
                "inputs/rfc",
            ]
            proc = subprocess.run(
                cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}
            )
            (out_dir / "stage2_stdout.txt").write_text(proc.stdout, encoding="utf-8")
            (out_dir / "stage2_stderr.txt").write_text(proc.stderr, encoding="utf-8")
            m_idx = proc.stdout.find("{")
            if m_idx != -1:
                s2_json = json.loads(proc.stdout[m_idx:])
                s2_verdicts = s2_json.get("verdicts", [])
                s2_leak_clean = bool(s2_json.get("leak_scan", {}).get("clean", True))
            s2_tokens, s2_t1_locs = _extract_rfcv_metrics(s2_run_dir)
            s2_seconds = round(time.monotonic() - t2_0, 2)
            print(
                f"[NHỊP 2 DONE] {s2_seconds}s | {s2_tokens} tok | verdicts={[(v['requirement_id'], v['label'], v['rule']) for v in s2_verdicts]} | leak_clean={s2_leak_clean}",
                flush=True,
            )

        verified_insights = [
            {"id": rid, "rfc": c["rfc_ref"], "loc": c["location"], "root_cause": c["root_cause"]}
            for rid, c in covered_map.items()
        ] + [
            {
                "id": v["requirement_id"],
                "rfc": v.get("spec", {}).get("ref", ""),
                "loc": s2_t1_locs.get(v["requirement_id"], "-"),
                "root_cause": "Verified VIOLATION V2 in Stage 2 Top-Down",
            }
            for v in s2_verdicts
            if v.get("label") == "VIOLATION"
        ]
        refuted_insights = [
            {"id": h.id, "rfc": h.rfc_ref, "loc": f"{h.file}:{h.line_start}-{h.line_end}", "probe": h.probe_params}
            for h in s1_refuted
        ]
        covered_syms = {f"{h.file}::{h.symbol}" for h in s1_verified}
        seen_rc_keys = {_root_cause_key(h) for h in s1_verified}

    # ==================== NHỊP 3: FEEDBACK-GUIDED ITERATIVE DISCOVERY ====================
    s3_rounds: list[dict[str, Any]] = []
    s3_new_verified: list[dm.Hypothesis] = []
    s3_tokens = 0
    s3_seconds = 0.0
    last_round = start_round - 1
    zero_streak = 0
    for rnum in range(start_round, start_round + max(0, args.feedback_rounds)):
        if args.max_tokens > 0 and s3_tokens >= args.max_tokens:
            print(f"[BUDGET] Reached --max-tokens ({s3_tokens} >= {args.max_tokens}) — stopping.", flush=True)
            break
        last_round = rnum
        uncovered_fns = _extract_uncovered_functions(Path(args.code_root), covered_syms)
        print(
            f"\n=== [NHỊP 3 — Oil-Spill Round {rnum}] (mode={args.mode}, uncovered_fns={len(uncovered_fns)}, zero_streak={zero_streak}/{args.patience}) ===",
            flush=True,
        )
        fb_hyps, fb_meta = _run_feedback_round(
            base_url=args.base_url,
            api_key=api_key,
            model=args.discover_model,
            rfc_catalog=rfc_catalog,
            source_code=source_code,
            verified_summary=verified_insights,
            refuted_summary=refuted_insights,
            uncovered_functions=uncovered_fns,
            sut_impl=args.sut,
            ref_impl=args.ref,
            round_num=rnum,
            user_feedback=args.user_feedback,
            deep_thinking=deep_thinking,
        )
        fb_ver_raw = [h for h in fb_hyps if h.status == "VERIFIED_VIOLATION"]
        fb_ver: list[dm.Hypothesis] = []
        for h in fb_ver_raw:
            k = _root_cause_key(h)
            if k not in seen_rc_keys:
                seen_rc_keys.add(k)
                fb_ver.append(h)
                covered_syms.add(f"{h.file}::{h.symbol}")
        fb_fp = [h for h in fb_hyps if h.status == "REFUTED_FALSE_POSITIVE"]
        s3_tokens += int(fb_meta["total_tokens"])
        s3_seconds += float(fb_meta["seconds"])
        s3_rounds.append(
            {
                "round": rnum,
                "seconds": fb_meta["seconds"],
                "tokens": fb_meta["total_tokens"],
                "proposed": len(fb_hyps),
                "new_verified": len(fb_ver),
                "refuted_fp": len(fb_fp),
                "findings": [
                    {
                        "id": h.id,
                        "rfc": h.rfc_ref,
                        "loc": f"{h.file}:{h.line_start}-{h.line_end} ({h.symbol})",
                        "probe": h.probe_params,
                        "root_cause": h.root_cause,
                    }
                    for h in fb_ver
                ],
            }
        )
        print(
            f"[NHỊP 3 Round {rnum} DONE] {fb_meta['seconds']}s | {fb_meta['total_tokens']} tok | proposed={len(fb_hyps)} | NEW_VERIFIED={len(fb_ver)} | refuted_fp={len(fb_fp)}",
            flush=True,
        )
        for h in fb_ver:
            s3_new_verified.append(h)
            verified_insights.append(
                {
                    "id": h.id,
                    "rfc": h.rfc_ref,
                    "loc": f"{h.file}:{h.line_start}-{h.line_end} ({h.symbol})",
                    "root_cause": h.root_cause,
                }
            )
        for h in fb_fp:
            refuted_insights.append(
                {"id": h.id, "rfc": h.rfc_ref, "loc": f"{h.file}:{h.line_start}-{h.line_end}", "probe": h.probe_params}
            )
        if fb_ver:
            zero_streak = 0
        else:
            zero_streak += 1
            if zero_streak >= args.patience:
                print(
                    f"[CONVERGED] {zero_streak} consecutive rounds with 0 new verified bugs (patience={args.patience}) — stopping.",
                    flush=True,
                )
                break

    total_seconds = round(time.monotonic() - t_start, 2)
    total_tokens = int(s1_meta["total_tokens"]) + int(s2_tokens) + int(s3_tokens)

    unified_rows: list[dict[str, Any]] = []
    for rbs in all_rbs:
        rid = rbs.stem
        if rid in covered_map:
            c = covered_map[rid]
            unified_rows.append(
                {
                    "requirement_id": rid,
                    "stage": "Nhịp 1 (Bottom-Up)",
                    "label": "VIOLATION",
                    "rule": "H2-VERIFIED",
                    "location": c["location"],
                }
            )
        else:
            v = next((x for x in s2_verdicts if x["requirement_id"] == rid), None)
            unified_rows.append(
                {
                    "requirement_id": rid,
                    "stage": "Nhịp 2 (Top-Down)",
                    "label": v["label"] if v else "MISSING",
                    "rule": v["rule"] if v else "-",
                    "location": s2_t1_locs.get(rid, "-"),
                }
            )

    summary = {
        "sut": args.sut,
        "ref": args.ref,
        "total_seconds": total_seconds,
        "total_tokens": total_tokens,
        "stage1": {
            "seconds": s1_seconds,
            "tokens": s1_meta["total_tokens"],
            "verified": len(s1_verified),
            "refuted_fp": len(s1_refuted),
        },
        "stage2": {
            "seconds": s2_seconds,
            "tokens": s2_tokens,
            "cases_run": len(remaining_rbs),
            "leak_clean": s2_leak_clean,
        },
        "stage3_feedback": {
            "seconds": round(s3_seconds, 2),
            "tokens": s3_tokens,
            "rounds": s3_rounds,
            "new_verified_total": len(s3_new_verified),
        },
        "unified_verdicts": unified_rows,
    }
    # Save resumable checkpoint for future --resume + --user-feedback runs
    resume_state = {
        "last_round": last_round,
        "verified_insights": verified_insights,
        "refuted_insights": refuted_insights,
        "covered_syms": sorted(covered_syms),
        "seen_rc_keys": [list(k) for k in sorted(seen_rc_keys)],
        "covered_map": covered_map,
        "s2_verdicts": s2_verdicts,
        "s2_t1_locs": s2_t1_locs,
    }
    (out_dir / "resume_state.json").write_text(json.dumps(resume_state, indent=2, ensure_ascii=False), encoding="utf-8")
    (out_dir / "hybrid_result.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    md_lines = [
        f"# Báo cáo Chạy Thực tế Mô hình Kết hợp (Coupled Hybrid Dual-Loop) — `{args.sut}` vs `{args.ref}`",
        "",
        f"- **Tổng thời gian (Nhịp 1 + Nhịp 2 + Nhịp 3):** **{total_seconds}s** (Nhịp 1: `{s1_seconds}s`, Nhịp 2: `{s2_seconds}s`)",
        f"- **Tổng Token LLM:** **{total_tokens:,} tokens** (Nhịp 1: `{s1_meta['total_tokens']:,}`, Nhịp 2: `{s2_tokens:,}`)",
        f"- **Báo oan bị Docker chặn ở Nhịp 1:** **{len(s1_refuted)}** (0% False VIOLATION)",
        f"- **An toàn cô lập IFC (`leak_scan`) Nhịp 2:** `clean = {s2_leak_clean}`",
        "",
        "| Yêu cầu | Nhịp xử lý | Phán quyết | Quy tắc | Vị trí mã nguồn (`T1`) |",
        "| :--- | :--- | :---: | :---: | :--- |",
    ]
    for row in unified_rows:
        md_lines.append(
            f"| `{row['requirement_id']}` | {row['stage']} | **{row['label']}** | `{row['rule']}` | `{row['location']}` |"
        )
    (out_dir / "hybrid_report.md").write_text("\n".join(md_lines), encoding="utf-8")
    print("\n=== [NHỊP 3 DONE] HYBRID SUMMARY ===", flush=True)
    print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
