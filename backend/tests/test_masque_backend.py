"""Unit tests for the MASQUE (RFC 9298 / RFC 9297) protocol adapter and MasqueBackend."""

from __future__ import annotations

from pathlib import Path

from rfcv.adapters.checker import check_adapter, passed
from rfcv.backends.masque import MasqueBackend
from rfcv.domains.rfc_protocol.schemas import ScenarioProposal
from rfcv.plugins import current_registry

ADAPTER_DIR = Path(__file__).resolve().parents[1] / "adapters" / "masque"


def test_masque_adapter_passes_checker() -> None:
    results = check_adapter(ADAPTER_DIR, registry=current_registry())
    assert passed(results), [(r.check, r.status, r.detail) for r in results]


def test_masque_backend_translate_and_events() -> None:
    backend = MasqueBackend()
    sc = ScenarioProposal.model_validate(
        {
            "requirement_id": "MASQUE-0004",
            "reach_state": "tunnel_open",
            "steps": [
                {"op": "connect", "args": {"alpn": "h3"}},
                {"op": "complete_handshake", "args": {"protocol": "connect-udp"}},
                {
                    "op": "send_msg",
                    "args": {
                        "type": "h3_datagram",
                        "stream_kind": "tunnel",
                        "context_id": "$datagram.context_id",
                        "payload": "rfcv-bad-ctx",
                        "probe_echo": True,
                    },
                },
                {"op": "expect", "args": {"within_ms": 2000}},
            ],
            "bindings": {"datagram.context_id": "from_variant"},
        }
    )
    assert backend.validate(sc).ok
    req = backend.translate(sc, {"datagram.context_id": 2}, port=4433)
    assert req["open_tunnel_first"] is True
    assert req["action"] == "h3_datagram"
    assert req["context_id"] == 2
    assert req["probe_echo"] is True

    ev_ok = backend.events(
        {"t_ms": 42, "status_class": "2xx", "h3_error": "none", "udp_forwarded": False, "tunnel_alive_after": True}
    )
    assert any(e.name == "tunnel_alive" for e in ev_ok)
    assert not any(e.name == "forward_udp" for e in ev_ok)

    ev_bug = backend.events(
        {"t_ms": 55, "status_class": "2xx", "h3_error": "none", "udp_forwarded": True, "tunnel_alive_after": True}
    )
    assert any(e.name == "forward_udp" for e in ev_bug)
