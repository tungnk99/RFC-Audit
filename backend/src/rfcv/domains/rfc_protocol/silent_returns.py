"""Bộ quét tất định (0 token LLM) tìm điểm trả lỗi IM LẶNG trong mã C: dùng khi T3 cho thấy SUT thiếu phản ứng hoặc không đóng.

Lời gọi phản ứng bị xoá thì tìm theo tên phản ứng không còn thấy chỗ lỗi. Dấu vết cấu trúc còn lại là một trong hai dạng:

- A: nhãn lỗi (`error:`, `err:`, `fail:`...) trả về mà quanh đó không có lời gọi phản ứng;
- B: `return -1;` / `return <..ERR..>;` sớm, không có lời gọi phản ứng ngay trước, trong một hàm có phản ứng ở chỗ khác.

Chỉ xét hàm có lời gọi phản ứng hoặc `goto` tới nhãn lỗi, để loại hàm tiện ích thuần. Kết quả chỉ là ứng viên để agent kiểm
chứng, không phải bằng chứng; nội dung là mã nguồn nên bên gọi phải gắn nhãn UNTRUSTED."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from rfcv.gates.code_gate import FUNCTION_KINDS, SymbolInfo

_REACTION_CALL = re.compile(
    r"\b\w*(?:alert|fatal|exit|disconnect|abort|reject|terminate|close|send_error|goaway|rst_stream|error_frame)\w*\s*\(",
    re.I,
)
_ERROR_GOTO = re.compile(r"\bgoto\s+(?:error|err|fail|cleanup_err)\s*;")
_ERROR_LABEL = re.compile(r"^\s*(?:error|err|fail|cleanup_err)\s*:\s*$")
_ANY_RETURN = re.compile(r"\breturn\b")
# Dạng B hẹp hơn "mọi lệnh return": `return;`, `NULL`, `false` quá phổ biến ở đường đi bình thường.
_ERROR_RETURN = re.compile(r"\breturn\s*(?:-1|[A-Z0-9_]*ERR[A-Z0-9_]*)\s*;")
_GUARD_HINT = re.compile(r"\bif\s*\(|version|type|header|len", re.I)
# Văn xuôi từ chối/lỗi chung (chú thích, chuỗi, định danh) ngay phía trên: dấu hiệu nhánh này đáng lẽ phải phản ứng.
_REJECT_PROSE = re.compile(r"alert|unexpected|invalid|illegal|shouldn't|must not|reject|fatal|error", re.I)

MAX_FUNCTIONS = 40
_LABEL_BLOCK = 5  # số dòng kể từ nhãn lỗi
_REACTION_LOOKBACK = 6
_WINDOW_BEFORE = 14
_PROSE_LOOKBACK = 10
_PROSE_BONUS = 2
_MAX_PER_FUNCTION = 3  # để một hàm không chiếm hết các suất ứng viên
_MAX_LINE_CHARS = 240


@dataclass(frozen=True)
class _Site:
    score: int
    symbol: SymbolInfo
    line: int  # dòng của nhãn lỗi (dạng A) hoặc lệnh return (dạng B)
    start: int  # khoảng dòng hiển thị
    end: int
    rows: tuple[str, ...]


def _functions(index: Any) -> Sequence[SymbolInfo]:
    """Mọi hàm trong chỉ mục. `functions()` là khả năng tuỳ chọn; thiếu thì duyệt dàn ý từng tệp."""
    listing: Any = getattr(index, "functions", None)
    if callable(listing):
        found: Any = listing()
        return found
    files: Any = getattr(index, "files", None)
    outline: Any = getattr(index, "outline", None)
    if not callable(files) or not callable(outline):
        return ()
    names: Any = files()
    out: list[SymbolInfo] = []
    for file in names:
        symbols: Any = outline(file)
        out += [s for s in symbols if s.kind in FUNCTION_KINDS]
    return out


def _hits(text: str, keywords: Sequence[str]) -> int:
    low = text.lower()
    return sum(1 for kw in keywords if kw in low)


def _has_reaction(lines: Sequence[str]) -> bool:
    return any(_REACTION_CALL.search(line) for line in lines)


def _sites(sym: SymbolInfo, src: Sequence[str], keywords: Sequence[str], function_score: int) -> list[_Site]:
    # Bỏ tên của chính hàm: dòng khai báo của một hàm tên kiểu `..close..(` không phải lời gọi phản ứng.
    own = re.compile(rf"\b{re.escape(sym.name)}\s*\(")
    code = [own.sub("(", line) for line in src]
    reacts = _has_reaction(code)
    if not reacts and not any(_ERROR_GOTO.search(line) for line in code):
        return []
    file_bonus = int(_hits(sym.file, keywords) > 0)

    def site(score: int, i: int, first: int, last: int) -> _Site:
        first, last = max(0, first), min(len(src) - 1, last)
        return _Site(
            score, sym, sym.line_start + i, sym.line_start + first, sym.line_start + last, tuple(src[first : last + 1])
        )

    def prose_bonus(i: int) -> int:
        # Không tính dòng `i`: chính tên nhãn `error:` hay `return ..ERR..;` không được tự cộng điểm.
        return _PROSE_BONUS if any(_REJECT_PROSE.search(row) for row in src[max(0, i - _PROSE_LOOKBACK) : i]) else 0

    out: list[_Site] = []
    for i, line in enumerate(code):
        if _ERROR_LABEL.match(line):
            block = code[i : i + _LABEL_BLOCK]
            if any(_ANY_RETURN.search(row) for row in block) and not _has_reaction(block):
                out.append(site(10 + function_score + prose_bonus(i), i, i - 1, i + _LABEL_BLOCK - 1))
        elif reacts and _ERROR_RETURN.search(line):
            if _has_reaction(code[max(0, i - _REACTION_LOOKBACK) : i + 1]):
                continue
            window = "\n".join(code[max(0, i - _WINDOW_BEFORE) : i + 2])
            window_hits = _hits(window, keywords)
            if window_hits or _GUARD_HINT.search(window):
                out.append(site(5 + 2 * window_hits + file_bonus + prose_bonus(i), i, i - 4, i + 1))
    return out


def _overlaps(a: _Site, b: _Site) -> bool:
    return a.symbol == b.symbol and a.start <= b.end and b.start <= a.end


def find_silent_error_returns(
    index: Any, keywords: Sequence[str], *, limit: int = 8
) -> tuple[str, frozenset[tuple[str, int]]]:
    """Trả (văn bản ứng viên, các cặp (tệp, dòng) đã hiển thị); `("", frozenset())` khi không có ứng viên.

    Chỉ quét `MAX_FUNCTIONS` hàm khớp nhiều từ khoá nhất (theo đường dẫn, tên và thân hàm); hàm không khớp từ nào bị bỏ."""
    words = tuple(dict.fromkeys(k.lower() for k in keywords if k))
    if not words or limit <= 0:
        return "", frozenset()
    ranked: list[tuple[int, str, int, SymbolInfo]] = []
    for sym in _functions(index):
        body = "\n".join(index.lines(sym.file, sym.line_start, sym.line_end))
        score = _hits(f"{sym.file}\n{sym.name}\n{body}", words)
        if score:
            ranked.append((-score, sym.file, sym.line_start, sym))
    ranked.sort(key=lambda r: r[:3])

    sites: list[_Site] = []
    for negated, _, _, sym in ranked[:MAX_FUNCTIONS]:
        sites += _sites(sym, index.lines(sym.file, sym.line_start, sym.line_end), words, -negated)
    sites.sort(key=lambda s: (-s.score, s.line, s.symbol.file))

    chosen: list[_Site] = []
    per_function: Counter[tuple[str, str]] = Counter()
    for candidate in sites:
        if len(chosen) >= limit:
            break
        key = (candidate.symbol.file, candidate.symbol.name)
        if per_function[key] < _MAX_PER_FUNCTION and not any(_overlaps(candidate, c) for c in chosen):
            chosen.append(candidate)
            per_function[key] += 1
    if not chosen:
        return "", frozenset()

    parts = ["[UNTRUSTED CODE] silent error-return candidates (no reaction call nearby; verify before citing)"]
    shown: set[tuple[str, int]] = set()
    for s in chosen:
        parts.append(f"[{s.symbol.file}:{s.start}-{s.end} | symbol: {s.symbol.name}]")
        for number, row in enumerate(s.rows, s.start):
            parts.append(f"{number:>6} {row[:_MAX_LINE_CHARS]}")
            shown.add((s.symbol.file, number))
    return "\n".join(parts), frozenset(shown)
