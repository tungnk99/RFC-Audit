"""MASQUE (RFC 9298 CONNECT-UDP + RFC 9297 HTTP Datagrams & Capsule Protocol) HTTP/3 runner.

Executed inside the SUT Docker container via `docker exec python3 - <json_req>` using `aioquic`.
Starts an in-process loopback UDP echo target on `127.0.0.1:0` (works under `--network none`)
so the runner can deterministically verify both tunnel forwarding and RFC 9297/9298 violations.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import ssl
import struct
import sys
import time
from typing import Any

from aioquic.asyncio.client import connect
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.h3.connection import H3Connection
from aioquic.h3.events import (
    DatagramReceived,
    DataReceived,
    H3Event,
    HeadersReceived,
    PushPromiseReceived,
)
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import (
    ConnectionTerminated,
    DatagramFrameReceived,
    QuicEvent,
    StreamReset,
)

PREFIX = "RFCV_RESULT "

H3_ERROR_NAMES: dict[int, str] = {
    0x100: "h3_no_error",
    0x101: "h3_general_protocol_error",
    0x102: "h3_internal_error",
    0x103: "h3_stream_creation_error",
    0x104: "h3_closed_critical_stream",
    0x105: "h3_frame_unexpected",
    0x106: "h3_frame_error",
    0x107: "h3_excessive_load",
    0x108: "h3_id_error",
    0x109: "h3_settings_error",
    0x10A: "h3_missing_settings",
    0x10B: "h3_request_rejected",
    0x10C: "h3_request_cancelled",
    0x10D: "h3_request_incomplete",
    0x10E: "h3_message_error",
    0x10F: "h3_connect_error",
    0x110: "h3_version_fallback",
    0x33: "h3_datagram_error",
}


def encode_varint(val: int) -> bytes:
    if val < 0:
        raise ValueError("varint must be non-negative")
    if val < (1 << 6):
        return bytes([val])
    if val < (1 << 14):
        return struct.pack("!H", 0x4000 | val)
    if val < (1 << 30):
        return struct.pack("!I", 0x80000000 | val)
    return struct.pack("!Q", 0xC000000000000000 | val)


def decode_varint(data: bytes, offset: int = 0) -> tuple[int, int]:
    if offset >= len(data):
        raise ValueError("empty varint")
    first = data[offset]
    prefix = first >> 6
    length = 1 << prefix
    if offset + length > len(data):
        raise ValueError("truncated varint")
    val = first & 0x3F
    for b in data[offset + 1 : offset + length]:
        val = (val << 8) | b
    return val, offset + length


def map_h3_error(code: int | None) -> str:
    if code is None:
        return "none"
    return H3_ERROR_NAMES.get(code, "other_error")


def status_class(code: int | None) -> str:
    if code is None:
        return "none"
    if 200 <= code < 300:
        return "2xx"
    if 400 <= code < 500:
        return "4xx"
    if 500 <= code < 600:
        return "5xx"
    return "other"


class LocalUdpEchoProtocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self.received: list[bytes] = []

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.received.append(data)
        if self.transport is not None:
            self.transport.sendto(data, addr)


class MasqueClientProtocol(QuicConnectionProtocol):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.http = H3Connection(self._quic, enable_webtransport=True)
        self.headers_by_stream: dict[int, list[tuple[bytes, bytes]]] = {}
        self.data_by_stream: dict[int, bytearray] = {}
        self.h3_datagrams: list[tuple[int, bytes]] = []
        self.raw_datagrams: list[bytes] = []
        self.stream_resets: dict[int, int] = {}
        self.stream_ended: set[int] = set()
        self.conn_terminated: tuple[int, str] | None = None
        self.event_notify = asyncio.Event()

    def quic_event_received(self, event: QuicEvent) -> None:
        if isinstance(event, ConnectionTerminated):
            self.conn_terminated = (event.error_code, event.reason_phrase or "")
            self.event_notify.set()
        elif isinstance(event, StreamReset):
            self.stream_resets[event.stream_id] = event.error_code
            self.event_notify.set()
        elif isinstance(event, DatagramFrameReceived):
            self.raw_datagrams.append(event.data)
            self.event_notify.set()

        for h3_event in self.http.handle_event(event):
            self._handle_h3_event(h3_event)

    def _handle_h3_event(self, event: H3Event) -> None:
        if isinstance(event, HeadersReceived):
            self.headers_by_stream[event.stream_id] = list(event.headers)
            if event.stream_ended:
                self.stream_ended.add(event.stream_id)
            self.event_notify.set()
        elif isinstance(event, DataReceived):
            buf = self.data_by_stream.setdefault(event.stream_id, bytearray())
            buf.extend(event.data)
            if event.stream_ended:
                self.stream_ended.add(event.stream_id)
            self.event_notify.set()
        elif isinstance(event, DatagramReceived):
            self.h3_datagrams.append((event.stream_id, event.data))
            self.event_notify.set()
        elif isinstance(event, PushPromiseReceived):
            self.event_notify.set()


def _check_forbidden_headers(status: int | None, headers: list[tuple[bytes, bytes]]) -> str:
    names = {k.lower().decode("latin1"): v.decode("latin1") for k, v in headers}
    if status is not None and 200 <= status < 300:
        if "content-length" in names:
            return "content-length"
        if "transfer-encoding" in names:
            return "transfer-encoding"
    elif status is not None and status != 101:
        if "capsule-protocol" in names:
            return "capsule-protocol"
    return "none"


def _extract_status(headers: list[tuple[bytes, bytes]]) -> int | None:
    for k, v in headers:
        if k == b":status":
            try:
                return int(v.decode("ascii"))
            except ValueError:
                return None
    return None


def _send_raw_h3_settings(proto: MasqueClientProtocol, settings: dict[int, int]) -> None:
    """Send a raw HTTP/3 SETTINGS frame on the client's unidirectional control stream."""
    # Control stream type = 0x00, Frame type SETTINGS = 0x04
    payload = b"".join(encode_varint(k) + encode_varint(v) for k, v in settings.items())
    frame = encode_varint(0x04) + encode_varint(len(payload)) + payload
    ctrl_id = proto.http._local_control_stream_id  # type: ignore[attr-defined]
    if ctrl_id is None:
        ctrl_id = proto._quic.get_next_available_stream_id(is_unidirectional=True)
        proto._quic.send_stream_data(ctrl_id, encode_varint(0x00) + frame, end_stream=False)
    else:
        proto._quic.send_stream_data(ctrl_id, frame, end_stream=False)
    proto.transmit()


async def _wait_for_condition(proto: MasqueClientProtocol, predicate: Any, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        proto.event_notify.clear()
        rem = max(0.01, deadline - time.monotonic())
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proto.event_notify.wait(), timeout=min(rem, 0.15))
    return bool(predicate())


async def _open_connect_udp(
    proto: MasqueClientProtocol,
    *,
    port: int,
    echo_port: int,
    method: str = "CONNECT",
    protocol_hdr: str | None = "connect-udp",
    scheme: str = "https",
    authority: str | None = None,
    path: str | None = None,
    target_host: str = "127.0.0.1",
    target_port: str | int = "echo",
    capsule_protocol: str | None = "?1",
    content_type: str | None = None,
    content_length: str | int | None = None,
    transfer_encoding: str | None = None,
    timeout_s: float = 2.0,
) -> tuple[int, int | None, str]:
    actual_port = str(echo_port) if str(target_port) == "echo" else str(target_port)
    if path is None:
        resolved_path = f"/.well-known/masque/udp/{target_host}/{actual_port}/"
    else:
        resolved_path = (
            path.replace("{echo_port}", str(echo_port))
            .replace("{target_host}", str(target_host))
            .replace("{target_port}", actual_port)
        )
    auth = authority if authority is not None else f"127.0.0.1:{port}"

    headers: list[tuple[bytes, bytes]] = [
        (b":method", method.encode("ascii")),
        (b":scheme", scheme.encode("ascii")),
        (b":authority", auth.encode("ascii")),
        (b":path", resolved_path.encode("ascii")),
    ]
    if protocol_hdr is not None and str(protocol_hdr) != "":
        headers.append((b":protocol", str(protocol_hdr).encode("ascii")))
    if capsule_protocol is not None and str(capsule_protocol) != "":
        headers.append((b"capsule-protocol", str(capsule_protocol).encode("ascii")))
    if content_type is not None and str(content_type) != "":
        headers.append((b"content-type", str(content_type).encode("ascii")))
    if content_length is not None and str(content_length) != "":
        headers.append((b"content-length", str(content_length).encode("ascii")))
    if transfer_encoding is not None and str(transfer_encoding) != "":
        headers.append((b"transfer-encoding", str(transfer_encoding).encode("ascii")))

    stream_id = proto._quic.get_next_available_stream_id(is_unidirectional=False)
    proto.http.send_headers(stream_id=stream_id, headers=headers, end_stream=False)
    proto.transmit()

    await _wait_for_condition(
        proto,
        lambda: (
            stream_id in proto.headers_by_stream
            or stream_id in proto.stream_resets
            or proto.conn_terminated is not None
        ),
        timeout_s,
    )
    resp_headers = proto.headers_by_stream.get(stream_id, [])
    st = _extract_status(resp_headers)
    forb = _check_forbidden_headers(st, resp_headers)
    return stream_id, st, forb


async def _send_udp_probe(
    proto: MasqueClientProtocol,
    stream_id: int,
    payload: bytes,
    timeout_s: float = 1.0,
) -> bool:
    before = len(proto.h3_datagrams)
    qsid = stream_id // 4
    dgram = encode_varint(qsid) + encode_varint(0) + payload
    proto._quic.send_datagram_frame(dgram)
    proto.transmit()

    def _got_echo() -> bool:
        for sid, data in proto.h3_datagrams[before:]:
            if sid == stream_id and len(data) >= 1:
                try:
                    ctx_id, off = decode_varint(data, 0)
                    if ctx_id == 0 and data[off:] == payload:
                        return True
                except ValueError:
                    pass
        return any(payload in raw for raw in proto.raw_datagrams)

    return await _wait_for_condition(proto, _got_echo, timeout_s)


async def _run_async(req: dict[str, Any]) -> dict[str, Any]:
    port = int(req["port"])
    within_ms = int(req.get("within_ms", 2000))
    timeout_s = max(0.4, within_ms / 1000.0)
    mode = str(req.get("mode", "run"))
    t0 = time.monotonic()

    loop = asyncio.get_running_loop()
    udp_transport, udp_proto = await loop.create_datagram_endpoint(LocalUdpEchoProtocol, local_addr=("127.0.0.1", 0))
    echo_port = udp_transport.get_extra_info("sockname")[1]

    config = QuicConfiguration(
        is_client=True,
        alpn_protocols=["h3"],
        verify_mode=ssl.CERT_NONE,
        max_datagram_frame_size=65536,
    )

    try:
        async with connect(
            "127.0.0.1",
            port,
            configuration=config,
            create_protocol=MasqueClientProtocol,
        ) as client:
            proto: MasqueClientProtocol = client  # type: ignore[assignment]
            await asyncio.sleep(0.05)

            if mode == "sanity":
                sid, st, _ = await _open_connect_udp(
                    proto, port=port, echo_port=echo_port, timeout_s=min(2.5, timeout_s)
                )
                if st is None or not (200 <= st < 300):
                    return {
                        "ok": False,
                        "trigger_reached": False,
                        "reason": f"sanity CONNECT-UDP failed: status={st}, reset={proto.stream_resets.get(sid)}, conn={proto.conn_terminated}",
                    }
                echoed = await _send_udp_probe(proto, sid, b"rfcv-sanity", timeout_s=1.5)
                return {
                    "ok": echoed,
                    "trigger_reached": True,
                    "status_code": st,
                    "echo_received": echoed,
                    "reason": "" if echoed else "sanity UDP echo not received",
                }

            # Mode == 'run'
            h3_dgram_setting = req.get("h3_datagram")
            if h3_dgram_setting is not None and int(h3_dgram_setting) not in (0, 1):
                _send_raw_h3_settings(proto, {0x33: int(h3_dgram_setting)})
                await _wait_for_condition(proto, lambda: proto.conn_terminated is not None, timeout_s)
                elapsed = int((time.monotonic() - t0) * 1000)
                err_code = proto.conn_terminated[0] if proto.conn_terminated else None
                return {
                    "ok": True,
                    "trigger_reached": True,
                    "status_code": 0,
                    "status_class": "none",
                    "h3_error": map_h3_error(err_code),
                    "stream_closed": False,
                    "connection_closed": proto.conn_terminated is not None,
                    "udp_forwarded": False,
                    "echo_received": False,
                    "forbidden_header": "none",
                    "tunnel_alive_after": proto.conn_terminated is None,
                    "t_ms": elapsed,
                }

            stream_id: int | None = None
            status: int | None = None
            forbidden = "none"
            trigger_reached = False
            udp_forwarded = False
            echo_received = False
            tunnel_alive_after = False

            if req.get("open_tunnel_first", False):
                stream_id, status, forbidden = await _open_connect_udp(
                    proto, port=port, echo_port=echo_port, timeout_s=min(2.0, timeout_s)
                )
                if status is None or not (200 <= status < 300):
                    return {
                        "ok": False,
                        "trigger_reached": False,
                        "reason": f"setup CONNECT-UDP tunnel failed: status={status}",
                    }

            action = str(req.get("action", "connect_udp"))
            if action == "connect_udp":
                stream_id, status, forbidden = await _open_connect_udp(
                    proto,
                    port=port,
                    echo_port=echo_port,
                    method=str(req.get("method", "CONNECT")),
                    protocol_hdr=req.get("protocol", "connect-udp"),
                    scheme=str(req.get("scheme", "https")),
                    authority=req.get("authority"),
                    path=req.get("path"),
                    target_host=str(req.get("target_host", "127.0.0.1")),
                    target_port=req.get("target_port", "echo"),
                    capsule_protocol=req.get("capsule_protocol", "?1"),
                    content_type=req.get("content_type"),
                    content_length=req.get("content_length"),
                    transfer_encoding=req.get("transfer_encoding"),
                    timeout_s=timeout_s,
                )
                trigger_reached = True
            elif action == "capsule":
                assert stream_id is not None
                before_udp = len(udp_proto.received)
                ctype = int(req.get("capsule_type", 0x17))
                raw_payload = str(req.get("payload", "rfcv-capsule")).encode("utf-8")
                truncate_bytes = int(req.get("truncate_bytes", 0))
                fin = bool(req.get("fin", truncate_bytes > 0))
                if ctype == 0 and truncate_bytes == 0 and not fin:
                    # RFC 9297 §3.5 DATAGRAM Capsule: payload starts with Context ID varint (0) + UDP payload
                    cap_value = encode_varint(int(req.get("context_id", 0))) + raw_payload
                    capsule_bytes = encode_varint(0) + encode_varint(len(cap_value)) + cap_value
                else:
                    declared_len = len(raw_payload)
                    actual_payload = raw_payload[: max(0, len(raw_payload) - truncate_bytes)]
                    capsule_bytes = encode_varint(ctype) + encode_varint(declared_len) + actual_payload
                proto.http.send_data(stream_id=stream_id, data=capsule_bytes, end_stream=fin)
                proto.transmit()
                trigger_reached = True
                await _wait_for_condition(
                    proto,
                    lambda: (
                        len(udp_proto.received) > before_udp
                        or stream_id in proto.stream_resets
                        or stream_id in proto.stream_ended
                        or proto.conn_terminated is not None
                    ),
                    min(timeout_s, 1.0),
                )
                udp_forwarded = len(udp_proto.received) > before_udp
                if (
                    req.get("probe_echo", False)
                    and proto.conn_terminated is None
                    and stream_id not in proto.stream_resets
                ):
                    tunnel_alive_after = await _send_udp_probe(proto, stream_id, b"rfcv-after-cap", timeout_s=1.0)
                    echo_received = tunnel_alive_after
            elif action == "h3_datagram":
                stream_kind = str(req.get("stream_kind", "tunnel"))
                if stream_kind == "get_stream":
                    get_sid = proto._quic.get_next_available_stream_id(is_unidirectional=False)
                    proto.http.send_headers(
                        stream_id=get_sid,
                        headers=[
                            (b":method", b"GET"),
                            (b":scheme", b"https"),
                            (b":authority", f"127.0.0.1:{port}".encode("ascii")),
                            (b":path", b"/"),
                        ],
                        end_stream=False,
                    )
                    proto.transmit()
                    target_sid = get_sid
                else:
                    assert stream_id is not None
                    target_sid = stream_id

                before_udp = len(udp_proto.received)
                ctx_id = int(req.get("context_id", 2))
                raw_payload = str(req.get("payload", "rfcv-ctx")).encode("utf-8")
                if req.get("raw_empty", False):
                    dgram = b""
                else:
                    dgram = encode_varint(target_sid // 4) + encode_varint(ctx_id) + raw_payload
                proto._quic.send_datagram_frame(dgram)
                proto.transmit()
                trigger_reached = True
                await _wait_for_condition(
                    proto,
                    lambda: (
                        len(udp_proto.received) > before_udp
                        or target_sid in proto.stream_resets
                        or proto.conn_terminated is not None
                    ),
                    min(timeout_s, 0.8),
                )
                udp_forwarded = len(udp_proto.received) > before_udp
                if (
                    req.get("probe_echo", False)
                    and stream_id is not None
                    and proto.conn_terminated is None
                    and stream_id not in proto.stream_resets
                ):
                    tunnel_alive_after = await _send_udp_probe(proto, stream_id, b"rfcv-after-ctx", timeout_s=1.0)
                    echo_received = tunnel_alive_after

            elapsed = int((time.monotonic() - t0) * 1000)
            reset_code = proto.stream_resets.get(stream_id) if stream_id is not None else None
            conn_code = proto.conn_terminated[0] if proto.conn_terminated is not None else None
            err_code = reset_code if reset_code is not None else conn_code
            return {
                "ok": True,
                "trigger_reached": trigger_reached,
                "status_code": status or 0,
                "status_class": status_class(status),
                "h3_error": map_h3_error(err_code),
                "stream_closed": bool(
                    stream_id is not None and (stream_id in proto.stream_resets or stream_id in proto.stream_ended)
                ),
                "connection_closed": proto.conn_terminated is not None,
                "udp_forwarded": udp_forwarded,
                "echo_received": echo_received,
                "forbidden_header": forbidden,
                "tunnel_alive_after": tunnel_alive_after,
                "t_ms": elapsed,
            }
    except Exception as exc:
        return {"ok": False, "trigger_reached": False, "reason": f"{type(exc).__name__}: {exc}"}
    finally:
        udp_transport.close()


def main() -> None:
    req = json.loads(sys.argv[1])
    res = asyncio.run(_run_async(req))
    print(PREFIX + json.dumps(res), flush=True)


if __name__ == "__main__":
    main()
