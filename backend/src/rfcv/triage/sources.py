"""Nguồn CVE: danh mục ngoại tuyến (chạy được không cần mạng) và máy khách NVD tuỳ chọn.

Máy khách NVD chỉ dùng thư viện chuẩn và nhận hàm tải tiêm vào, để kiểm thử không cần mạng và để nơi gọi quyết định
đường mạng (proxy, giới hạn tốc độ: NVD cho 5 yêu cầu/30 giây khi không có khoá API).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from rfcv.triage.cwe import tokens
from rfcv.triage.models import CveEntry

DEFAULT_CATALOG = Path(__file__).parent / "data" / "cve_catalog.json"
NVD_URL = "https://services.nvd.nist.gov/rest/json/cves/2.0"


class CveSource(Protocol):
    def candidates(self, cwes: Sequence[str], keywords: Sequence[str]) -> list[CveEntry]: ...


class OfflineCatalog:
    def __init__(self, entries: Sequence[CveEntry]) -> None:
        self.entries = tuple(entries)

    @classmethod
    def load(cls, path: Path = DEFAULT_CATALOG) -> OfflineCatalog:
        raw: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            [
                CveEntry(
                    cve_id=r["cve_id"],
                    summary=r["summary"],
                    cwes=tuple(r["cwes"]),
                    tags=frozenset(r.get("tags", ())),
                    products=tuple(r.get("products", ())),
                    protocol=r.get("protocol", ""),
                    cvss_base=r.get("cvss_base"),
                    verified=bool(r.get("verified", False)),
                )
                for r in raw
            ]
        )

    def candidates(self, cwes: Sequence[str], keywords: Sequence[str]) -> list[CveEntry]:
        return list(self.entries)


def parse_nvd(payload: dict[str, Any]) -> list[CveEntry]:
    out: list[CveEntry] = []
    for item in payload.get("vulnerabilities", []):
        cve = item["cve"]
        summary = next((d["value"] for d in cve.get("descriptions", []) if d.get("lang") == "en"), "")
        cwes = tuple(
            sorted(
                {
                    d["value"]
                    for w in cve.get("weaknesses", [])
                    for d in w.get("description", [])
                    if str(d.get("value", "")).startswith("CWE-")
                }
            )
        )
        base: float | None = None
        for key in ("cvssMetricV31", "cvssMetricV30", "cvssMetricV2"):
            if cve.get("metrics", {}).get(key):
                base = float(cve["metrics"][key][0]["cvssData"]["baseScore"])
                break
        out.append(CveEntry(cve["id"], summary, cwes, tokens([summary]), (), "", base, verified=True))
    return out


class NvdClient:
    """Tra NVD 2.0 theo CWE. `fetch(url) -> dict` do nơi gọi cấp (urllib, requests, hoặc bản giả khi kiểm thử)."""

    def __init__(self, fetch: Callable[[str], dict[str, Any]], *, per_cwe_limit: int = 20) -> None:
        self._fetch = fetch
        self._limit = per_cwe_limit

    def candidates(self, cwes: Sequence[str], keywords: Sequence[str]) -> list[CveEntry]:
        seen: dict[str, CveEntry] = {}
        for cwe in cwes:
            url = f"{NVD_URL}?cweId={cwe}&resultsPerPage={self._limit}"
            for e in parse_nvd(self._fetch(url)):
                seen.setdefault(e.cve_id, e)
        return list(seen.values())


class ChainedSource:
    """Ghép nhiều nguồn; mục của nguồn đứng trước thắng khi trùng mã CVE (nên đặt NVD trước danh mục tuyển tay)."""

    def __init__(self, *sources: CveSource) -> None:
        self._sources = sources

    def candidates(self, cwes: Sequence[str], keywords: Sequence[str]) -> list[CveEntry]:
        seen: dict[str, CveEntry] = {}
        for s in self._sources:
            for e in s.candidates(cwes, keywords):
                seen.setdefault(e.cve_id, e)
        return list(seen.values())
