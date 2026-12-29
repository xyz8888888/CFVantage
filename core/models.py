"""Core data models. All timestamps are ISO-8601 UTC strings; latency in ms; speed in MB/s."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
import json
import uuid


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


class StrEnum(str, Enum):
    def __str__(self) -> str:
        return self.value


class TaskState(StrEnum):
    IDLE = "Idle"
    PREPARING = "Preparing"
    SAMPLING = "Sampling"
    SCANNING = "Scanning"
    AGGREGATING = "Aggregating"
    DETAILED = "DetailedTesting"
    SPEED = "SpeedTesting"
    VERIFYING = "Verifying"
    COMPLETED = "Completed"
    CANCELLED = "Cancelled"
    FAILED = "Failed"


class TaskKind(StrEnum):
    OFFICIAL = "official"
    NSB = "nsb"
    DC_TEST = "dc_test"
    SPEED_SINGLE = "speed_single"
    SPEED_BATCH = "speed_batch"
    REVERIFY = "reverify"
    DIAGNOSTIC = "diagnostic"


class ScanMode(StrEnum):
    TCPING = "tcping"
    HTTPING = "httping"


class ExportFormat(StrEnum):
    CSV = "csv"
    TXT = "txt"
    CM = "cm"


@dataclass
class ProbeTarget:
    ip: str
    port: int
    scheme: str = "https"
    source: str = "builtin"
    original_input: str = ""
    hostname: str = ""
    scheme_explicit: bool = False


@dataclass
class ProbeSample:
    target_id: str
    mode: str
    latency_ms: float = 0.0
    ttfb_ms: float | None = None
    ok: bool = False
    error_code: str = ""
    colo: str = ""
    ts: str = field(default_factory=utc_now)


@dataclass
class EndpointRecord:
    id: str
    ip: str
    port: int
    mode: str
    colo: str = ""
    country_zh: str = ""
    city_zh: str = ""
    region_zh: str = ""
    samples: list[ProbeSample] = field(default_factory=list)
    min_latency_ms: float = 0.0
    avg_latency_ms: float = 0.0
    max_latency_ms: float = 0.0
    loss_rate: float = 0.0
    download_mbps: float | None = None
    speed_tested: bool = False
    speed_qualified: bool = False
    reverify_status: str = "pending"
    asn_org: str = ""
    tls_version: str = ""
    http_version: str = ""
    source_batch: str = ""
    explicit_scheme: str = ""
    created_at: str = field(default_factory=utc_now)

    def latency_for_sort(self) -> float:
        return round(self.avg_latency_ms, 2)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DataCenterSummary:
    colo: str
    country_zh: str
    city_zh: str
    ip_count: int
    min_latency_ms: float
    avg_latency_ms: float

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TaskSnapshot:
    task_id: str = ""
    kind: str = "official"
    state: str = TaskState.IDLE.value
    phase: str = "就绪"
    progress: dict = field(default_factory=lambda: {"current": 0, "total": 0, "percent": 0, "eta_s": 0})
    counts: dict = field(default_factory=lambda: {"targets": 0, "hits": 0, "speeded": 0, "qualified": 0, "failures": 0})
    started_at: str = ""
    elapsed_s: float = 0.0
    can_cancel: bool = False
    can_export: bool = False
    data_source: str = "builtin"
    warnings: list[str] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ViewSpec:
    filters: dict = field(default_factory=dict)
    sort_by: str = "loss_rate"
    sort_desc: bool = False
    page: int = 1
    page_size: int = 500

    @classmethod
    def from_dict(cls, data: dict | None) -> "ViewSpec":
        if not isinstance(data, dict):
            return cls()
        return cls(
            filters=data.get("filters") or {},
            sort_by=str(data.get("sort_by") or "loss_rate"),
            sort_desc=bool(data.get("sort_desc", False)),
            page=max(1, int(data.get("page", 1))),
            page_size=max(1, min(5000, int(data.get("page_size", 500)))),
        )


@dataclass
class ExportSpec:
    format: str = "csv"
    fields: list[str] = field(default_factory=list)
    encoding: str = "utf8bom"
    save_path: str = ""
    keys: list[str] = field(default_factory=list)
    view_spec: ViewSpec = field(default_factory=ViewSpec)

    @classmethod
    def from_dict(cls, data: dict | None) -> "ExportSpec":
        if not isinstance(data, dict):
            return cls()
        return cls(
            format=str(data.get("format") or "csv"),
            fields=list(data.get("fields") or []),
            encoding=str(data.get("encoding") or "utf8bom"),
            save_path=str(data.get("save_path") or ""),
            keys=list(data.get("keys") or []),
            view_spec=ViewSpec.from_dict(data.get("view_spec")),
        )


def to_json(obj) -> str:
    if hasattr(obj, "to_dict"):
        obj = obj.to_dict()
    elif isinstance(obj, list):
        obj = [x.to_dict() if hasattr(x, "to_dict") else x for x in obj]
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
