"""Independent RFC 9297 / RFC 9298 reference MASQUE (CONNECT-UDP) server using aioquic.

Used as a differential reference implementation (`masque-ref`) for RFC-Audit so real-world
MASQUE SUTs (quic-go/masque-go, Kotodian/masque-rs, vcarus/volto, etc.) can be verified
under VerdictEngine rule V2 (VIOLATION) with zero false positives.
"""

from __future__ import annotations

import asyncio
import re
import ssl
import struct
import sys
from typing import Any

from aioquic.asyncio import serve
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.h3.connection import H3Connection
from aioquic.h3.events import DataReceived, DatagramReceived, H3Event, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import QuicEvent

URI_RE = re.compile(r"^/\.well-known/masque/udp/([^/]+)/([^/]+)/?$")
H3_MESSAGE_ERROR = 0x10E


def encode_varint(val: int) -> bytes:
    if val < (1 << 6):
        return bytes([val])
    if val < (1 << 14):
        return struct.pack("!H", 0x4000 | val)
    if val < (1 << 30):
        return struct.pack("!I", 0x80000000 | val)
    return struct.pack("!Q", 0xC000000000000000 | val)


def decode_varint(data: bytes, offset: int = 0) -> tuple[int, int] | None:
    if offset >= len(data):
        return None
    first = data[offset]
    length = 1 << (first >> 6)
    if offset + length > len(data):
        return None
    val = first & 0x3F
    for b in data[offset + 1 : offset + length]:
        val = (val << 8) | b
    return val, offset + length


class TargetUdpClient(asyncio.DatagramProtocol):
    def __init__(self, proto: MasqueRefServerProtocol, stream_id: int) -> None:
        self.proto = proto
        self.stream_id = stream_id
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        qsid = self.stream_id // 4
        dgram = encode_varint(qsid) + encode_varint(0) + data
        self.proto._quic.send_datagram_frame(dgram)
        self.proto.transmit()


class MasqueRefServerProtocol(QuicConnectionProtocol):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.http = H3Connection(self._quic, enable_webtransport=True)
        self.tunnels: dict[int, tuple[asyncio.DatagramTransport, TargetUdpClient]] = {}
        self.capsule_bufs: dict[int, bytearray] = {}

    def quic_event_received(self, event: QuicEvent) -> None:
        for h3_event in self.http.handle_event(event):
            self._handle_h3(h3_event)

    def _send_status(self, stream_id: int, status: int, *, end_stream: bool, capsule: bool = False) -> None:
        hdrs = [(b":status", str(status).encode("ascii"))]
        if capsule and 200 <= status < 300:
            hdrs.append((b"capsule-protocol", b"?1"))
        self.http.send_headers(stream_id=stream_id, headers=hdrs, end_stream=end_stream)
        self.transmit()

    def _handle_h3(self, event: H3Event) -> None:
        if isinstance(event, HeadersReceived):
            hdrs = {k.lower().decode("latin1"): v.decode("latin1") for k, v in event.headers}
            method = hdrs.get(":method", "")
            proto = hdrs.get(":protocol", "")
            path = hdrs.get(":path", "")
            if method != "CONNECT" or proto != "connect-udp":
                self._send_status(event.stream_id, 400, end_stream=True)
                return
            # RFC 9297 §3.4: Capsule-Protocol must be Boolean; non-Boolean AND ?0 MUST be handled as if absent!
            # RFC 9297 §3.2: Capsule Protocol MUST NOT be used with Content-Length, Content-Type, or Transfer-Encoding.
            if any(h in hdrs for h in ("content-length", "content-type", "transfer-encoding")):
                self._send_status(event.stream_id, 400, end_stream=True)
                return
            m = URI_RE.match(path)
            if not m:
                self._send_status(event.stream_id, 400, end_stream=True)
                return
            host, port_s = m.group(1), m.group(2)
            try:
                port = int(port_s)
            except ValueError:
                self._send_status(event.stream_id, 400, end_stream=True)
                return
            # RFC 9298 §3: valid UDP port in [1..65535]
            if port < 1 or port > 65535:
                self._send_status(event.stream_id, 400, end_stream=True)
                return
            asyncio.ensure_future(self._open_tunnel(event.stream_id, host, port))
        elif isinstance(event, DataReceived):
            buf = self.capsule_bufs.setdefault(event.stream_id, bytearray())
            buf.extend(event.data)
            # Parse complete capsules (RFC 9297 §3.2)
            while buf:
                t_dec = decode_varint(bytes(buf), 0)
                if t_dec is None:
                    break
                _ctype, off = t_dec
                l_dec = decode_varint(bytes(buf), off)
                if l_dec is None:
                    break
                clen, off = l_dec
                if len(buf) < off + clen:
                    break
                cap_payload = bytes(buf[off : off + clen])
                del buf[: off + clen]
                # RFC 9297 §3.5: DATAGRAM (0x00) Capsule carries Context ID + UDP payload
                if _ctype == 0:
                    cdec = decode_varint(cap_payload, 0)
                    if cdec is not None and cdec[0] == 0:
                        pair = self.tunnels.get(event.stream_id)
                        if pair is not None:
                            pair[0].sendto(cap_payload[cdec[1] :])
            # RFC 9297 §3.3: truncated capsule on FIN MUST abort stream with H3_MESSAGE_ERROR
            if event.stream_ended:
                if len(buf) > 0:
                    self._quic.reset_stream(event.stream_id, H3_MESSAGE_ERROR)
                    self.transmit()
                self._close_tunnel(event.stream_id)
        elif isinstance(event, DatagramReceived):
            dec = decode_varint(event.data, 0)
            if dec is None:
                return
            ctx_id, off = dec
            # RFC 9298 §5: silently drop unknown non-zero Context IDs
            if ctx_id != 0:
                return
            pair = self.tunnels.get(event.stream_id)
            if pair is not None:
                pair[0].sendto(event.data[off:])

    async def _open_tunnel(self, stream_id: int, host: str, port: int) -> None:
        loop = asyncio.get_running_loop()
        try:
            transport, client = await loop.create_datagram_endpoint(
                lambda: TargetUdpClient(self, stream_id),
                remote_addr=(host, port),
            )
        except Exception:
            self._send_status(stream_id, 502, end_stream=True)
            return
        self.tunnels[stream_id] = (transport, client)
        self.capsule_bufs[stream_id] = bytearray()
        self._send_status(stream_id, 200, end_stream=False, capsule=True)

    def _close_tunnel(self, stream_id: int) -> None:
        pair = self.tunnels.pop(stream_id, None)
        if pair is not None:
            pair[0].close()
        self.capsule_bufs.pop(stream_id, None)


async def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 4433
    cert = sys.argv[2] if len(sys.argv) > 2 else "/sut/cert.pem"
    key = sys.argv[3] if len(sys.argv) > 3 else "/sut/key.pem"
    cfg = QuicConfiguration(
        is_client=False,
        alpn_protocols=["h3"],
        max_datagram_frame_size=65536,
    )
    cfg.load_cert_chain(cert, key)
    await serve("127.0.0.1", port, configuration=cfg, create_protocol=MasqueRefServerProtocol)
    await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
