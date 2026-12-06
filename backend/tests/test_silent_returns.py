"""Bộ quét điểm trả lỗi im lặng: tất định, 0 token LLM, trung lập giao thức."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from agents.code_reader.handler import LocationHandler
from agents.common import RBS_KEY
from helpers import REQ, t3
from rfcv.core.execution_loop import Investigation
from rfcv.core.ifc import TrustLabel
from rfcv.core.trace import TraceLog
from rfcv.domains.rfc_protocol import silent_returns
from rfcv.domains.rfc_protocol.payloads import Outcome
from rfcv.domains.rfc_protocol.silent_returns import find_silent_error_returns
from rfcv.domains.rfc_protocol.spec.rbs import parse_rbs
from rfcv.evidence.store import EvidenceStore
from rfcv.gates.code_gate import InMemoryCodeIndex, SymbolInfo

ADAPTER = Path(__file__).resolve().parent.parent / "adapters" / "tls13"


def _index(file: str, functions: dict[str, str]) -> InMemoryCodeIndex:
    lines: list[str] = []
    symbols: list[SymbolInfo] = []
    for name, body in functions.items():
        rows = body.strip("\n").split("\n")
        symbols.append(SymbolInfo(file, name, "function", len(lines) + 1, len(lines) + len(rows)))
        lines += [*rows, ""]
    return InMemoryCodeIndex(sources={file: lines}, symbols=symbols)


def _line_of(index: InMemoryCodeIndex, file: str, text: str) -> int:
    return next(i for i, row in enumerate(index.sources[file], 1) if text in row)


def test_find_silent_error_returns_catches_silent_error_label() -> None:
    index = _index(
        "src/negotiate.c",
        {
            "read_algo_list": """
static void read_algo_list(struct conn *c) {
    if (parse_algo(c) < 0) {
        goto error;
    }
    return;
error:
    (void)c;
    return;
}
""",
            "read_algo_names": """
static void read_algo_names(struct conn *c) {
    if (parse_algo(c) < 0) {
        goto error;
    }
    return;
error:
    exit_with_error("bad algo");
    return;
}
""",
        },
    )
    text, shown = find_silent_error_returns(index, ("algo",))
    headers = [row for row in text.splitlines() if "| symbol:" in row]
    assert len(headers) == 1 and "symbol: read_algo_list]" in headers[0]
    label = _line_of(index, "src/negotiate.c", "error:")
    assert {("src/negotiate.c", n) for n in range(label, label + 3)} <= shown
    # Mọi dòng khai là đã hiển thị đều thật sự nằm trong văn bản, đúng số dòng.
    for file, number in shown:
        assert f"{number:>6} {index.sources[file][number - 1]}" in text


def test_find_silent_error_returns_catches_bare_return_minus_one_in_handler() -> None:
    index = _index(
        "src/record.c",
        {
            "handle_record": """
int handle_record(struct conn *c, int type, int expected) {
    if (type != expected) {
        c->seen = type;
        return -1;
    }
    c->count++;
    c->count++;
    c->count++;
    c->count++;
    c->count++;
    c->count++;
    if (c->size > LIMIT) {
        send_alert(c, OVERFLOW);
        return -1;
    }
    return 0;
}
""",
            "pure_helper": """
int pure_helper(int type) {
    if (type < 0)
        return -1;
    return type;
}
""",
        },
    )
    text, shown = find_silent_error_returns(index, ("record",))
    silent = _line_of(index, "src/record.c", "return -1;")
    assert ("src/record.c", silent) in shown
    assert "symbol: handle_record]" in text and "pure_helper" not in text
    assert text.count("| symbol:") == 1  # nhánh có `send_alert` ngay trước không bị gắn cờ


def test_own_name_is_not_a_reaction_call_and_empty_inputs_are_safe() -> None:
    index = _index(
        "src/io.c",
        {
            "stream_close": """
int stream_close(int type) {
    if (type < 0)
        return -1;
    return 0;
}
""",
        },
    )
    assert find_silent_error_returns(index, ("stream",)) == ("", frozenset())
    assert find_silent_error_returns(index, ()) == ("", frozenset())
    assert find_silent_error_returns(object(), ("stream",)) == ("", frozenset())


def test_limit_and_overlap_are_respected() -> None:
    body = "int on_msg_%d(int type) {\n    if (type)\n        return -1;\n    if (!type)\n        return -1;\n"
    tail = "    a++;\n    a++;\n    a++;\n    a++;\n    a++;\n    a++;\n    send_alert(type);\n    return 0;\n}\n"
    index = _index("src/msg.c", {f"on_msg_{i}": body % i + tail for i in range(5)})
    text, _ = find_silent_error_returns(index, ("msg",), limit=3)
    names = re.findall(r"symbol: (\w+)\]", text)
    assert len(names) == 3 and len(set(names)) == 3  # hai `return -1;` gần nhau trong một hàm chỉ tính một


def test_one_function_gets_at_most_three_slots() -> None:
    block = "    if (type)\n        return -1;\n" + "    a++;\n" * 6
    tail = "    send_alert(type);\n    return 0;\n}\n"
    hog = "int on_msg_hog(int type) {\n" + block * 10 + tail
    other = "int on_msg_other(int type) {\n" + block + "    a++;\n" * 6 + tail
    index = _index("src/msg.c", {"on_msg_hog": hog, "on_msg_other": other})
    text, _ = find_silent_error_returns(index, ("msg",), limit=8)
    names = re.findall(r"symbol: (\w+)\]", text)
    assert names.count("on_msg_hog") == 3 and names.count("on_msg_other") == 1


def _guarded(name: str, note: str, gap: int) -> str:
    """Hàm có một `return -1;` im lặng, chú thích `note` nằm trên lệnh đó `gap + 2` dòng."""
    return (
        f"int {name}(int type) {{\n    /* {note} */\n"
        + "    a++;\n" * gap
        + "    if (type)\n        return -1;\n"
        + "    a++;\n" * 7
        + "    send_alert(type);\n}\n"
    )


@pytest.mark.parametrize(
    "prose", ["Alert", "UNEXPECTED", "invalid", "illegal", "shouldn't", "must not", "reject", "fatal", "error"]
)
def test_rejection_prose_above_silent_return_raises_rank(prose: str) -> None:
    # Hàm có từ khoá đứng sau trong tệp: chỉ điểm cộng mới đưa được nó lên đầu. Chú thích cách `return` đúng 10 dòng.
    index = _index(
        "src/msg.c",
        {"on_msg_a": _guarded("on_msg_a", "plain", 8), "on_msg_b": _guarded("on_msg_b", f"peer {prose} here", 8)},
    )
    text, _ = find_silent_error_returns(index, ("msg",), limit=1)
    assert "symbol: on_msg_b]" in text


def test_prose_further_than_ten_lines_adds_nothing() -> None:
    index = _index(
        "src/msg.c",
        {"on_msg_a": _guarded("on_msg_a", "plain", 9), "on_msg_b": _guarded("on_msg_b", "invalid", 9)},
    )
    text, _ = find_silent_error_returns(index, ("msg",), limit=1)
    assert "symbol: on_msg_a]" in text  # hoà điểm, xếp theo số dòng


def test_prose_bonus_applies_to_error_labels_but_not_from_the_label_itself() -> None:
    body = "void %s(int c) {\n    /* %s */\n    if (c)\n        goto fail;\n    return;\nerror:\n    return;\n}\n"
    plain = {"read_a": body % ("read_a", "plain"), "read_b": body % ("read_b", "plain")}
    text, _ = find_silent_error_returns(_index("src/algo.c", plain), ("read",), limit=1)
    assert "symbol: read_a]" in text
    noted = {**plain, "read_b": body % ("read_b", "reject it")}
    text, _ = find_silent_error_returns(_index("src/algo.c", noted), ("read",), limit=1)
    assert "symbol: read_b]" in text


async def test_enrich_adds_silent_returns_without_grep_tools(store: EvidenceStore, trace: TraceLog) -> None:
    for i in range(3):
        store.append(t3(f"random:record.length#{i}", Outcome.FAIL, variant_class="random", alert="none"))
    index = _index(
        "src/record.c",
        {
            "read_record": """
int read_record(struct conn *c) {
    if (c->length > LIMIT)
        goto err;
    return 0;
err:
    return -1;
}
""",
        },
    )
    rt = SimpleNamespace(store=store, trace=trace, run_id="run-test", providers=SimpleNamespace(code_index=index))
    handler = LocationHandler(rt, gate=None)  # type: ignore[arg-type]
    rbs = parse_rbs((ADAPTER / "examples" / "TLS13-0042.rbs").read_text(encoding="utf-8"))
    inv = Investigation(
        requirement=SimpleNamespace(requirement_id=REQ),  # type: ignore[arg-type]
        context={},
        vocabulary_terms=frozenset(),
        domain_state={RBS_KEY: rbs},
    )
    context, shown = await handler.enrich(inv, None)
    assert context["code.candidates"].label is TrustLabel.UNTRUSTED
    assert "symbol: read_record]" in str(context["code.candidates"].value)
    assert ("src/record.c", _line_of(index, "src/record.c", "err:")) in shown
    assert next(iter(trace.events("enriched")))["payload"]["silent_returns"] is True


def test_silent_returns_is_protocol_neutral() -> None:
    source = Path(silent_returns.__file__).read_text(encoding="utf-8").lower()
    names = (
        "openssl",
        "dropbear",
        "wolfssl",
        "mbedtls",
        "boringssl",
        "libssh",
        "openssh",
        "nghttp2",
        "ngtcp2",
        "ssl3_read_bytes",
        "read_kex_algos",
        "sslfatal",
        "dropbear_exit",
    )
    assert not [n for n in names if n in source]
    assert not re.findall(r"\b(?:tls|ssl|ssh|quic|http)\w*", source)
