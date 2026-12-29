"""Built-in IATA location mapping and data center aggregation."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import DataCenterSummary, EndpointRecord


class GeoIndex:
    def __init__(self, data_dir: Path, cache_dir: Path | None = None):
        self.data_dir = Path(data_dir)
        self.cache_dir = cache_dir
        self.locations: dict[str, list[str]] = {}
        raw = json.loads((self.data_dir / "locations.json").read_text(encoding="utf-8"))
        for code, val in raw.get("locations", {}).items():
            self.locations[code.upper()] = list(val)
        self.source = "builtin"
        if cache_dir and cache_dir.exists():
            cached = cache_dir / "locations.json"
            if cached.exists():
                try:
                    data = json.loads(cached.read_text(encoding="utf-8"))
                    for item in data:
                        code = str(item.get("iata") or "").upper()
                        if not code:
                            continue
                        self.locations[code] = [
                            str(item.get("country") or item.get("country_zh") or "未知国家"),
                            str(item.get("city_zh") or item.get("city") or "未知城市"),
                            str(item.get("region_zh") or item.get("region") or "未知地区"),
                        ]
                    self.source = "online"
                except Exception:
                    pass

    def lookup(self, colo: str) -> tuple[str, str, str]:
        code = (colo or "").upper().strip()
        entry = self.locations.get(code)
        if entry:
            return entry[0], entry[1], entry[2]
        return "未知国家", "未知城市", "未知地区"

    def update_from_json(self, data: Any) -> int:
        items = data if isinstance(data, list) else data.get("locations", [])
        count = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            code = str(item.get("iata") or "").upper().strip()
            if not code:
                continue
            self.locations[code] = [
                str(item.get("country") or item.get("country_zh") or "未知国家"),
                str(item.get("city_zh") or item.get("city") or "未知城市"),
                str(item.get("region_zh") or item.get("region") or "未知地区"),
            ]
            count += 1
        if count and self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            (self.cache_dir / "locations.json").write_text(
                json.dumps(list(self.locations.items()), ensure_ascii=False), encoding="utf-8"
            )
            self.source = "online"
        return count


def aggregate_datacenters(records: list[EndpointRecord]) -> list[DataCenterSummary]:
    """Aggregate only data centers whose IATA code could be identified.

    A small fraction of reachable IPs reset TLS/HTTP before returning /cdn-cgi/trace;
    those IPs have no verifiable colo and must not be shown as a fake 'UNKNOWN' data center.
    """
    groups: dict[str, list[float]] = {}
    for rec in records:
        code = (rec.colo or "").upper().strip()
        if not code or code == "UNKNOWN":
            continue
        groups.setdefault(code, []).append(rec.avg_latency_ms or rec.min_latency_ms or 0.0)
    result: list[DataCenterSummary] = []
    for code, lats in groups.items():
        country, city = "未知国家", "未知城市"
        for rec in records:
            if (rec.colo or "").upper().strip() == code:
                country, city = rec.country_zh, rec.city_zh
                break
        result.append(
            DataCenterSummary(
                colo=code,
                country_zh=country,
                city_zh=city,
                ip_count=len(lats),
                min_latency_ms=round(min(lats), 1),
                avg_latency_ms=round(sum(lats) / len(lats), 1),
            )
        )
    result.sort(key=lambda x: (x.min_latency_ms, x.avg_latency_ms, x.colo))
    return result
