"""Configuration schema, defaults, validation, atomic persistence and migration."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
from typing import Any

CONFIG_VERSION = 4

DEFAULT_CONFIG: dict[str, Any] = {
    "version": CONFIG_VERSION,
    "general": {
        "ip_family": 4,
        "port": 443,
        "scan_mode": "httping",
        "threads": 100,
        "delay_ms": 500,
        "sample_scale": "balanced",
        "max_results": 50000,
    },
    "official": {
        "threads": 100,
        "delay_ms": 500,
        "port": 443,
        "scan_mode": "httping",
        "detail_mode": "httping",
        "sample_scale": "balanced",
        "online_update": True,
        "ip_family": 4,
    },
    "nsb": {
        "fallback_port": 443,
        "tls": True,
        "scan_mode": "httping",
        "threads": 100,
        "delay_ms": 500,
        "result_limit": 1000,
        "speed_threads": 1,
        "speed_min_mbps": 1.0,
        "speed_limit": 50,
        "reverify": True,
        "reverify_host": "speed.cloudflare.com",
    },
    "speed": {
        "url": "auto",
        "duration_s": 3,
        "timeout_s": 5,
        "count": 10,
        "speed_min_mbps": 0.1,
        "sources": [
            "speed.cloudflare.com/__down?bytes=99999999",
            "speed.cloudflare.com/__down?bytes=50000000",
            "speed.cloudflare.com/__down?bytes=20000000",
            "speed.okl.abrdns.com",
        ],
        "trace_host": "speed.cloudflare.com",
        "trace_path": "/cdn-cgi/trace",
    },
    "ui": {
        "window_width": 1200,
        "window_height": 820,
        "theme": "system",
        "skin": "dark",
        "last_export_format": "csv",
        "last_encoding": "utf8bom",
        "export_dir": "",
    },
}

_BOOL_FIELDS = {
    "online_update", "tls", "reverify", "enabled", "remember_credentials", "upload"
}
_INT_RANGES = {
    "ip_family": (4, 6), "port": (1, 65535), "threads": (1, 300),
    "delay_ms": (0, 10000), "fallback_port": (1, 65535),
    "result_limit": (0, 50000), "speed_threads": (0, 20),
    "speed_limit": (0, 5000), "duration_s": (1, 20),
    "timeout_s": (1, 30), "count": (1, 200), "max_results": (100, 200000),
    "window_width": (700, 3000), "window_height": (500, 3000),
}
_FLOAT_RANGES = {
    "speed_min_mbps": (0.0, 10000.0),
}
_ENUM_FIELDS = {
    "scan_mode": ("tcping", "httping"),
    "detail_mode": ("tcping", "httping"),
    "sample_scale": ("fast", "balanced", "thorough"),
    "theme": ("system", "light", "dark"),
    "skin": ("dark", "emerald", "sunset", "violet"),
}


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _validate_section(section: str, data: dict) -> None:
    for key, value in list(data.items()):
        if key in _BOOL_FIELDS:
            data[key] = bool(value)
        elif key in _INT_RANGES:
            lo, hi = _INT_RANGES[key]
            try:
                n = int(value)
            except (TypeError, ValueError):
                n = DEFAULT_CONFIG.get(section, {}).get(key, lo)
            data[key] = max(lo, min(hi, n))
        elif key in _FLOAT_RANGES:
            lo, hi = _FLOAT_RANGES[key]
            try:
                f = float(value)
            except (TypeError, ValueError):
                f = lo
            data[key] = max(lo, min(hi, f))
        elif key in _ENUM_FIELDS:
            allowed = _ENUM_FIELDS[key]
            if value not in allowed:
                data[key] = DEFAULT_CONFIG.get(section, {}).get(key, allowed[0])
        elif isinstance(value, dict):
            _validate_section(key, value)


def validate_config(cfg: dict) -> dict:
    raw_version = 0
    if isinstance(cfg, dict):
        try:
            raw_version = int(cfg.get("version", 0))
        except (TypeError, ValueError):
            raw_version = 0
    merged = _deep_merge(DEFAULT_CONFIG, cfg or {})
    for deprecated in ("integration", "schedule", "proxy"):
        merged.pop(deprecated, None)
    merged["version"] = CONFIG_VERSION
    for section, value in merged.items():
        if isinstance(value, dict):
            _validate_section(section, value)
    deprecated_urls = {"cf.090227.xyz/__down?bytes=99999999"}
    sources = merged["speed"].get("sources")
    if not isinstance(sources, list):
        sources = []
    defaults = list(DEFAULT_CONFIG["speed"]["sources"])
    cleaned = list(defaults)
    for item in sources:
        if not isinstance(item, str):
            continue
        url = item.strip()
        if not url or url in deprecated_urls or url in cleaned:
            continue
        cleaned.append(url)
    merged["speed"]["sources"] = cleaned
    if merged["speed"].get("url") in deprecated_urls:
        merged["speed"]["url"] = "auto"
    # Legacy default port 2053 is migrated to 443 so existing configs do not keep
    # showing an unintended default.
    for section in ("general", "official"):
        if isinstance(merged.get(section), dict) and merged[section].get("port") == 2053:
            merged[section]["port"] = 443
    # v3: default scan mode is HTTP for both modules; old persisted defaults were TCP.
    if raw_version < 3:
        for section in ("general", "official", "nsb"):
            if isinstance(merged.get(section), dict) and merged[section].get("scan_mode") == "tcping":
                merged[section]["scan_mode"] = "httping"
        if isinstance(merged.get("official"), dict):
            merged["official"]["detail_mode"] = "httping"
    if merged.get("official", {}).get("detail_mode") not in ("tcping", "httping"):
        merged["official"]["detail_mode"] = "httping"
    # v4: non-standard defaults changed: threads 50->100, delay 0->500, limit 2000->1000, speed_min 0->1.
    # Only migrate values that still equal the old defaults so custom user settings are preserved.
    if raw_version < 4 and isinstance(merged.get("nsb"), dict):
        nsb = merged["nsb"]
        legacy_defaults = {
            "threads": (50, 100),
            "delay_ms": (0, 500),
            "result_limit": (2000, 1000),
            "speed_min_mbps": (0.0, 1.0),
        }
        for key, (old_val, new_val) in legacy_defaults.items():
            try:
                if float(nsb.get(key)) == float(old_val):
                    nsb[key] = new_val
            except (TypeError, ValueError):
                pass
    if merged.get("ui", {}).get("skin") not in ("dark", "emerald", "sunset", "violet"):
        merged["ui"]["skin"] = "dark"
    return merged


class ConfigManager:
    def __init__(self, app_dir: Path):
        self.app_dir = Path(app_dir)
        self.app_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.app_dir / "config.json"
        self.backup_path = self.app_dir / "config.json.bak"
        self.recovery_note = ""
        self.data = validate_config({})

    def load(self) -> dict:
        if not self.path.exists():
            self.save()
            return self.data
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("config root is not an object")
            old_version = raw.get("version", 0)
            self.data = validate_config(raw)
            if old_version != CONFIG_VERSION:
                shutil.copy2(self.path, self.backup_path)
                self.recovery_note = f"配置已从版本 {old_version} 迁移至 {CONFIG_VERSION}，原文件已备份"
                self.save()
            else:
                self.save()
        except Exception as exc:
            try:
                shutil.copy2(self.path, self.backup_path)
            except OSError:
                pass
            self.data = validate_config({})
            self.recovery_note = f"配置文件损坏（{exc}），已重置为默认值，原文件备份为 config.json.bak"
            self.save()
        return self.data

    def update(self, patch: dict) -> dict:
        self.data = validate_config(_deep_merge(self.data, patch or {}))
        self.save()
        return self.data

    def reset(self) -> dict:
        if self.path.exists():
            shutil.copy2(self.path, self.backup_path)
        self.data = validate_config({})
        self.save()
        self.recovery_note = "已恢复全部默认配置"
        return self.data

    def save(self) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)
