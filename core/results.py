"""Immutable stage result sets, view filtering/sorting, CSV/TXT export and file writing."""
from __future__ import annotations

import csv
from datetime import datetime
import io
from pathlib import Path
from typing import Any

from .models import EndpointRecord, ExportFormat, ExportSpec, ViewSpec

CSV_COLUMNS = [
    ("rank", "排名"),
    ("ip", "IP地址"),
    ("port", "端口"),
    ("colo", "数据中心"),
    ("country_zh", "国家/地区"),
    ("city_zh", "城市"),
    ("avg_latency_ms", "平均延迟(ms)"),
    ("loss_rate_pct", "丢包率(%)"),
    ("download_mbps", "下载速度(MB/s)"),
    ("mode", "测试模式"),
    ("reverify_status", "链路复验"),
    ("tls_version", "TLS版本"),
]
DEFAULT_EXPORT_FIELDS = ["rank", "ip", "port", "colo", "country_zh", "city_zh",
                         "avg_latency_ms", "loss_rate_pct", "download_mbps"]
FIELD_LABEL = dict(CSV_COLUMNS)
ORDER = [k for k, _ in CSV_COLUMNS]


def _csv_safe(value: Any) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _row_value(rec: EndpointRecord, key: str, rank: int) -> Any:
    if key == "rank":
        return rank
    if key == "loss_rate_pct":
        return round(rec.loss_rate * 100, 1)
    if key == "download_mbps":
        return "" if rec.download_mbps is None else f"{rec.download_mbps:.2f}"
    if key == "avg_latency_ms":
        return "" if rec.avg_latency_ms is None else f"{rec.avg_latency_ms:.2f}"
    val = getattr(rec, key, "")
    if isinstance(val, float):
        return f"{val:.2f}"
    return val


def _format_ip_port(ip: str, port: int) -> str:
    return f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"


def _txt_line(rec: EndpointRecord, rank: int, fields: list[str]) -> str:
    """Compose one TXT line from the selected fields.

    Canonical composition:
      <ip>[:<port>]#<国家/地区或城市><两位排名>[-<平均延迟>ms][-<丢包率>%][-<下载速度>MB/s]
    Additional selected fields are appended as |标签=值.
    Example (rank, ip, port, country_zh, download_mbps):
      104.18.37.153:443#新加坡01-20.47MB/s
    """
    chosen = [f for f in ORDER if f in fields]
    core = rec.ip or ""
    if "port" in chosen and rec.port:
        core = _format_ip_port(core, rec.port)

    region_parts = []
    if "country_zh" in chosen and rec.country_zh and rec.country_zh != "未知国家":
        region_parts.append(rec.country_zh)
    elif "city_zh" in chosen and rec.city_zh and rec.city_zh != "未知城市":
        region_parts.append(rec.city_zh)
    region = "".join(region_parts)
    rank_part = f"{rank:02d}" if "rank" in chosen else ""
    if region or rank_part:
        core += "#" + region + rank_part

    if "avg_latency_ms" in chosen:
        core += f"-{rec.avg_latency_ms:.0f}ms"
    if "loss_rate_pct" in chosen:
        core += f"-{rec.loss_rate * 100:.0f}%"
    if "download_mbps" in chosen:
        speed = f"{rec.download_mbps:.2f}" if rec.download_mbps is not None else "未测"
        core += f"-{speed}MB/s"

    extras = []
    for key in ("colo", "mode", "reverify_status", "tls_version", "city_zh"):
        if key in chosen and key != "city_zh":
            val = _row_value(rec, key, rank)
            if val not in ("", None):
                extras.append(f"{FIELD_LABEL[key]}={val}")
    if "city_zh" in chosen and "country_zh" in chosen and rec.city_zh and rec.city_zh != "未知城市":
        extras.append(f"城市={rec.city_zh}")
    if extras:
        core += "|" + "|".join(extras)
    return core


def filter_and_sort(records: list[EndpointRecord], spec: ViewSpec | None) -> list[EndpointRecord]:
    spec = spec or ViewSpec()
    f = spec.filters or {}
    out = list(records)

    def as_float(k: str) -> float | None:
        v = f.get(k)
        if v is None or v == "":
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    lat_max = as_float("latency_max_ms")
    loss_max = as_float("loss_max")
    speed_min = as_float("speed_min_mbps")
    colo = str(f.get("colo") or "").strip().upper()
    ip_family = f.get("ip_family")
    only_tested = bool(f.get("only_speed_tested"))
    only_qualified = bool(f.get("only_qualified"))
    keyword = str(f.get("keyword") or "").strip().lower()

    filtered = []
    for rec in out:
        if lat_max is not None and (rec.avg_latency_ms or 0) > lat_max:
            continue
        if loss_max is not None and rec.loss_rate > loss_max:
            continue
        if speed_min is not None:
            if rec.download_mbps is None or rec.download_mbps < speed_min:
                continue
        if colo and (rec.colo or "UNKNOWN").upper() != colo:
            continue
        if ip_family in (4, "4") and ":" in rec.ip:
            continue
        if ip_family in (6, "6") and ":" not in rec.ip:
            continue
        if only_tested and not rec.speed_tested:
            continue
        if only_qualified and not rec.speed_qualified:
            continue
        if keyword and keyword not in (rec.ip + rec.colo + rec.city_zh + rec.country_zh).lower():
            continue
        filtered.append(rec)

    key = spec.sort_by or "loss_rate"
    reverse = bool(spec.sort_desc)

    def primary(rec: EndpointRecord):
        if key == "ip":
            return rec.ip
        if key == "colo":
            return rec.colo or ""
        if key == "download_mbps":
            return rec.download_mbps if rec.download_mbps is not None else -1.0
        return getattr(rec, key, 0.0) or 0.0

    if key == "loss_rate":
        filtered.sort(key=lambda r: (r.loss_rate, r.avg_latency_ms, r.ip))
    else:
        filtered.sort(key=lambda r: (primary(r), r.ip), reverse=reverse)
    return filtered


def dedupe_records(records: list[EndpointRecord]) -> list[EndpointRecord]:
    best: dict[tuple[str, int], EndpointRecord] = {}
    for rec in records:
        k = (rec.ip.lower(), rec.port)
        prev = best.get(k)
        if prev is None:
            best[k] = rec
            continue
        if (rec.loss_rate, rec.avg_latency_ms) < (prev.loss_rate, prev.avg_latency_ms):
            if prev.speed_tested and not rec.speed_tested:
                rec.download_mbps = prev.download_mbps
                rec.speed_tested = True
                rec.speed_qualified = prev.speed_qualified
            best[k] = rec
        elif prev.speed_tested and not rec.speed_tested:
            prev.download_mbps = rec.download_mbps
            prev.speed_tested = rec.speed_tested
            prev.speed_qualified = rec.speed_qualified
    return list(best.values())


def build_export_text(records: list[EndpointRecord], spec: ExportSpec) -> tuple[str, str]:
    """Return (text, suggested_filename). Both CSV and TXT obey the same selected fields."""
    fields = [f for f in ORDER if f in (spec.fields or [])] or DEFAULT_EXPORT_FIELDS
    fmt = spec.format
    if fmt == ExportFormat.TXT.value:
        lines = [_txt_line(rec, idx, fields) for idx, rec in enumerate(records, 1)]
        return "\n".join(lines) + ("\n" if lines else ""), "cfvantage_results.txt"

    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow([_csv_safe(FIELD_LABEL[f]) for f in fields])
    for idx, rec in enumerate(records, 1):
        writer.writerow([_csv_safe(_row_value(rec, f, idx)) for f in fields])
    return buf.getvalue(), "cfvantage_results.csv"


def encode_export(text: str, encoding: str) -> bytes:
    enc = {"utf8": "utf-8", "utf8bom": "utf-8-sig", "gbk": "gbk"}.get(encoding, "utf-8-sig")
    return text.encode(enc, errors="replace")


def save_export(records: list[EndpointRecord], spec: ExportSpec, save_path: str = "",
                default_dir: Path | None = None) -> dict[str, Any]:
    """Write export result to disk at a custom path or the default root directory."""
    text, filename = build_export_text(records, spec)
    raw = encode_export(text, spec.encoding)
    target = Path(save_path).expanduser() if (save_path or "").strip() else None
    if target is None:
        base = Path(default_dir) if default_dir else Path.cwd()
        base.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        stem, ext = filename.rsplit(".", 1)
        target = base / f"{stem}_{stamp}.{ext}"
    else:
        if target.is_dir() or not target.suffix:
            target.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            stem, ext = filename.rsplit(".", 1)
            target = target / f"{stem}_{stamp}.{ext}"
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return {"path": str(target), "filename": target.name, "bytes": len(raw), "count": len(records)}


class ResultStore:
    def __init__(self, max_records: int = 50000):
        self.max_records = max_records
        self._stages: dict[str, list[EndpointRecord]] = {}
        self.current_stage = "scan"

    def set_stage(self, name: str, records: list[EndpointRecord]) -> None:
        self._stages[name] = dedupe_records(records)[: self.max_records]
        self.current_stage = name

    def append_stage(self, name: str, records: list[EndpointRecord]) -> None:
        existing = self._stages.setdefault(name, [])
        existing.extend(records)
        if len(existing) > self.max_records:
            self._stages[name] = dedupe_records(existing)[: self.max_records]

    def get_stage(self, name: str | None = None) -> list[EndpointRecord]:
        return list(self._stages.get(name or self.current_stage, []))

    def all_records(self) -> list[EndpointRecord]:
        merged: list[EndpointRecord] = []
        for name in ("scan", "detail", "nsb", "speed", "reverify"):
            merged.extend(self._stages.get(name, []))
        return dedupe_records(merged)[: self.max_records]

    def view(self, spec: ViewSpec | None = None, stage: str | None = None,
             keys: list[str] | None = None) -> list[EndpointRecord]:
        if keys:
            wanted = set(keys)
            source = [r for r in self.all_records() if f"{r.ip}|{r.port}" in wanted]
        else:
            source = self.get_stage(stage)
        return filter_and_sort(source, spec)

    def clear(self) -> None:
        self._stages.clear()
