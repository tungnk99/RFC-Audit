"""Backend MASQUE (RFC 9298 CONNECT-UDP + RFC 9297 HTTP Datagrams & Capsule Protocol).

Chạy `runner.py` (dùng `aioquic` cài sẵn trong container SUT) qua `docker exec`, kèm một UDP echo
server nội bộ trên `127.0.0.1` (hoạt động hoàn toàn dưới `--network none`) để quan sát chính xác
phản ứng HTTP/3, Capsule và chuyển tiếp UDP của proxy.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rfcv.backends.base import BODIES, EXPECT_ARGS, MUTATIONS, DslBackend
from rfcv.backends.docker_cli import DockerCli, DockerError
from rfcv.backends.docker_launcher import SERVER_EXIT, SERVER_LOG
from rfcv.domains.rfc_protocol.sandbox.backend import Endpoint, EventTrace, ValidationResult
from rfcv.domains.rfc_protocol.sandbox.dsl import DslSpec
from rfcv.domains.rfc_protocol.schemas import ScenarioProposal
from rfcv.domains.rfc_protocol.spec.oracle_compiler import ObservedEvent

DSL = DslSpec(
    ops={
        "connect": frozenset({"alpn", "h3_datagram"}),
        "complete_handshake": frozenset({"protocol", "target_host", "target_port"}),
        "send_msg": frozenset(
            {
                "type",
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
                "capsule_type",
                "context_id",
                "payload",
                "truncate_bytes",
                "fin",
                "stream_kind",
                "raw_empty",
                "probe_echo",
            }
        ),
        "send_raw_record": frozenset({"type", "length", "body", "capsule_type", "context_id", "fin"}),
        "mutate": frozenset({"field", "op", "value"}),
        "expect": EXPECT_ARGS,
    },
    values={
        "type": frozenset({"connect_udp", "capsule", "h3_datagram", "get_request"}),
        "stream_kind": frozenset({"tunnel", "get_stream"}),
        "body": BODIES,
        "op": MUTATIONS,
    },
    notes={
        "connect": "mở kết nối QUIC+HTTP/3 (alpn=h3); h3_datagram đặt giá trị SETTINGS_H3_DATAGRAM (0x33)",
        "complete_handshake": "mở đường hầm CONNECT-UDP hợp lệ tới mục tiêu UDP echo nội bộ trước bước kích hoạt",
        "send_msg": "CHỈ dùng tham số `type` (KHÔNG dùng `msg`): type thuộc {connect_udp, capsule, h3_datagram, get_request}; với capsule dùng capsule_type, payload, truncate_bytes, fin, probe_echo",
    },
)

SUPPORTED = frozenset({"connect", "complete_handshake", "send_msg", "send_raw_record", "mutate", "expect"})
RUNNER_SOURCE = Path(__file__).with_name("runner.py")
PYTHON_IN_IMAGE = "python3"
RESULT_PREFIX = "RFCV_RESULT "
DEFAULT_WITHIN_MS = 2000
CRASH_EXIT = 128


def runner_source() -> bytes:
    return RUNNER_SOURCE.read_bytes().replace(b"\r\n", b"\n")


class MasqueBackend(DslBackend):
    name = "masque"
    dsl = DSL
    runner = "MASQUE HTTP/3 + QUIC runner (aioquic)"

    def __init__(self, cli: DockerCli | None = None) -> None:
        self._cli = cli or DockerCli()

    def validate(self, scenario: ScenarioProposal) -> ValidationResult:
        base = super().validate(scenario)
        errors = list(base.errors)
        for step in scenario.steps:
            if step.op not in SUPPORTED:
                errors.append(f"bước `{step.op}` chưa được hỗ trợ bởi MASQUE runner")
        return ValidationResult(ok=not errors, errors=tuple(errors))

    async def sanity(self, endpoint: Endpoint) -> bool:
        res = await self._exec(endpoint, {"mode": "sanity", "port": endpoint.port, "within_ms": 3000}, timeout=10.0)
        return bool(res.get("ok"))

    async def run(
        self, scenario: ScenarioProposal, params: dict[str, int | str], endpoint: Endpoint, seed: int
    ) -> EventTrace:
        req = self.translate(scenario, params, endpoint.port)
        timeout = 10.0 + int(req.get("within_ms", DEFAULT_WITHIN_MS)) / 1000.0
        res = await self._exec(endpoint, req, timeout=timeout)
        h3_err = str(res.get("h3_error") or "none")
        st_cls = str(res.get("status_class") or "none")
        alert = h3_err if h3_err != "none" else (f"http_{st_cls}" if st_cls in ("4xx", "5xx") else "none")
        obs: dict[str, str | bool | int] = {
            "alert": alert,
            "closed": bool(res.get("stream_closed") or res.get("connection_closed")),
            "status_code": int(res.get("status_code") or 0),
            "udp_forwarded": bool(res.get("udp_forwarded", False)),
            "echo_received": bool(res.get("echo_received", False)),
            "forbidden_header": str(res.get("forbidden_header") or "none"),
            "tunnel_alive_after": bool(res.get("tunnel_alive_after", False)),
        }
        return EventTrace(
            events=self.events(res),
            trigger_reached=bool(res.get("trigger_reached", False)),
            sut_alive_after=await self._alive(endpoint),
            observation=obs,
            raw_log=await self._server_log(endpoint),
        )

    @staticmethod
    def translate(scenario: ScenarioProposal, params: dict[str, int | str], port: int) -> dict[str, Any]:
        def value(raw: Any) -> Any:
            return params[raw[1:]] if isinstance(raw, str) and raw.startswith("$") else raw

        req: dict[str, Any] = {"mode": "run", "port": port, "within_ms": DEFAULT_WITHIN_MS, "action": "connect_udp"}
        for step in scenario.steps:
            args = {k: value(v) for k, v in step.args.items()}
            if step.op == "connect":
                if "h3_datagram" in args:
                    req["h3_datagram"] = int(args["h3_datagram"])
            elif step.op == "complete_handshake":
                req["open_tunnel_first"] = True
            elif step.op == "send_msg":
                msg_type = str(args.get("type", "connect_udp"))
                req["action"] = msg_type
                for key in (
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
                    "capsule_type",
                    "context_id",
                    "payload",
                    "truncate_bytes",
                    "fin",
                    "stream_kind",
                    "raw_empty",
                    "probe_echo",
                ):
                    if key in args:
                        req[key] = args[key]
            elif step.op == "send_raw_record":
                msg_type = str(args.get("type", "capsule"))
                req["action"] = msg_type
                if "capsule_type" in args:
                    req["capsule_type"] = int(args["capsule_type"])
                if "context_id" in args:
                    req["context_id"] = int(args["context_id"])
                if "fin" in args:
                    req["fin"] = bool(args["fin"])
            elif step.op == "mutate":
                field = str(args.get("field", ""))
                val = args.get("value")
                if field == "target.port" and val is not None:
                    req["target_port"] = int(val)
                elif field == "capsule.type" and val is not None:
                    req["capsule_type"] = int(val)
                elif field == "datagram.context_id" and val is not None:
                    req["context_id"] = int(val)
                elif field == "settings.h3_datagram" and val is not None:
                    req["h3_datagram"] = int(val)
            elif step.op == "expect":
                req["within_ms"] = int(args.get("within_ms", args.get("timeout_ms", DEFAULT_WITHIN_MS)))
        return req

    @staticmethod
    def events(res: dict[str, Any]) -> tuple[ObservedEvent, ...]:
        t = int(res.get("t_ms") or 0)
        out: list[ObservedEvent] = []
        st_cls = str(res.get("status_class") or "none")
        if st_cls in ("2xx", "4xx", "5xx"):
            out.append(ObservedEvent(name="send_response", args=(f"status_{st_cls}",), t_ms=t))
        h3_err = str(res.get("h3_error") or "none")
        if h3_err != "none":
            out.append(ObservedEvent(name="send_h3_error", args=(h3_err,), t_ms=t))
        if res.get("forbidden_header") and res.get("forbidden_header") != "none":
            out.append(ObservedEvent(name="forbidden_header", args=(str(res["forbidden_header"]),), t_ms=t))
        if res.get("udp_forwarded"):
            out.append(ObservedEvent(name="forward_udp", t_ms=t))
        if res.get("tunnel_alive_after") or res.get("echo_received"):
            out.append(ObservedEvent(name="tunnel_alive", t_ms=t))
        if res.get("stream_closed") or res.get("connection_closed"):
            out.append(ObservedEvent(name="close", t_ms=t))
        if not out:
            out.append(ObservedEvent(name="discard", t_ms=t))
        return tuple(out)

    async def _exec(self, endpoint: Endpoint, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        try:
            res = await self._cli(
                "exec", "-i", endpoint.host, PYTHON_IN_IMAGE, "-", json.dumps(request),
                stdin=runner_source(), timeout=timeout + 5,
            )  # fmt: skip
        except DockerError as exc:
            return {"ok": False, "trigger_reached": False, "reason": f"docker: {exc}"[:200]}
        for line in reversed(res.text().splitlines()):
            if line.startswith(RESULT_PREFIX):
                parsed: dict[str, Any] = json.loads(line[len(RESULT_PREFIX) :])
                return parsed
        tail = (res.stdout + res.stderr).decode("utf-8", "replace").strip()[-200:]
        return {"ok": False, "trigger_reached": False, "reason": f"runner không trả kết quả: {tail}"}

    async def _alive(self, endpoint: Endpoint) -> bool:
        try:
            res = await self._cli("exec", endpoint.host, "cat", SERVER_EXIT, timeout=15)
        except DockerError:
            return True
        code = res.text().strip()
        if not res.ok or not code.isdigit():
            return True
        return not (int(code) >= CRASH_EXIT and int(code) not in (137, 143))

    async def _server_log(self, endpoint: Endpoint) -> bytes:
        try:
            res = await self._cli("exec", endpoint.host, "tail", "-c", "65536", SERVER_LOG, timeout=15)
        except DockerError:
            return b""
        return res.stdout if res.ok else b""
