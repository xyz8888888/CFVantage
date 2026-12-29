"""Speed source availability pre-check and EWMA direct-IP download measurement."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import ssl
import time
from urllib.parse import urlparse
from typing import Callable

import aiohttp

from .probe import HTTP_PORTS, is_tls_port, resolve_tls

DEFAULT_CF_SOURCE = "speed.cloudflare.com/__down?bytes=99999999"
SLICE_S = 0.1
ALPHA = 0.3


@dataclass
class SpeedSource:
    url: str
    host: str
    port: int
    path: str
    use_tls: bool
    label: str
    available: bool | None = None


def parse_speed_url(raw: str, default_port: int = 443, tls_hint: bool | None = None) -> SpeedSource | None:
    value = (raw or "").strip()
    if not value:
        return None
    explicit_scheme = "://" in value
    if not explicit_scheme:
        value = ("https://" if (tls_hint is None or tls_hint) else "http://") + value
    try:
        p = urlparse(value)
    except ValueError:
        return None
    host = p.hostname or ""
    if not host:
        return None
    scheme_https = p.scheme.lower() == "https"
    port = p.port or (443 if scheme_https else 80)
    # An explicit http:// or https:// in the URL wins over the global TLS hint;
    # known plain-HTTP ports always stay plain.
    use_tls = resolve_tls(port, scheme_https if explicit_scheme else tls_hint)
    path = (p.path or "/") + (("?" + p.query) if p.query else "")
    labels = {
        "speed.cloudflare.com/__down?bytes=99999999": "Cloudflare 官方",
        "speed.cloudflare.com/__down?bytes=50000000": "Cloudflare 50MB",
        "speed.cloudflare.com/__down?bytes=20000000": "Cloudflare 20MB",
        "speed.cloudflare.com/__down?bytes=10000000": "Cloudflare 10MB",
        "speed.okl.abrdns.com": "备用测速源 (100MB)",
    }
    label = labels.get(raw.strip()) or labels.get(host) or "自定义"
    return SpeedSource(url=raw, host=host, port=port, path=path,
                       use_tls=use_tls, label=label)


async def check_source_availability(source: SpeedSource, timeout_s: float = 5.0) -> bool:
    """Small-stream GET against the real source host to verify reachability."""
    probe_url = source.url
    if "bytes=" in probe_url:
        import re
        probe_url = re.sub(r"bytes=\d+", "bytes=1024", probe_url)
    if "://" not in probe_url:
        probe_url = ("https://" if source.use_tls else "http://") + probe_url
    try:
        timeout = aiohttp.ClientTimeout(total=timeout_s)
        connector = aiohttp.TCPConnector(ssl=False)
        async with aiohttp.ClientSession(timeout=timeout, connector=connector, trust_env=False) as session:
            async with session.get(probe_url) as resp:
                if resp.status >= 400:
                    return False
                data = await resp.content.read(256)
                return bool(data)
    except Exception:
        return False


async def check_all_sources(urls: list[str], timeout_s: float = 5.0) -> list[dict]:
    sources = [parse_speed_url(u) for u in urls]
    sources = [s for s in sources if s]
    results = await asyncio.gather(*(check_source_availability(s, timeout_s) for s in sources))
    return [{"url": s.url, "label": s.label, "available": ok, "tested": True}
            for s, ok in zip(sources, results)]


def pick_auto_source(statuses: list[dict], fallback: str = DEFAULT_CF_SOURCE) -> str:
    for item in statuses:
        if item.get("available"):
            return item["url"]
    return fallback


async def _ssl_ctx() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def measure_download(
    ip: str, port: int, source: SpeedSource, duration_s: float = 3.0,
    timeout_s: float = 5.0, canceled: Callable[[], bool] | None = None,
) -> tuple[float, str]:
    """Measure download throughput (MB/s) by streaming from a fixed IP with EWMA smoothing."""
    if canceled and canceled():
        return 0.0, "cancelled"
    reader = writer = None
    try:
        kwargs = {"ssl": await _ssl_ctx(), "server_hostname": source.host} if source.use_tls else {}
        reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port, **kwargs), timeout_s)
        req = (
            f"GET {source.path} HTTP/1.1\r\n"
            f"Host: {source.host}\r\n"
            "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64)\r\n"
            "Accept: */*\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii", errors="ignore")
        writer.write(req)
        await asyncio.wait_for(writer.drain(), timeout_s)
        header_bytes = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout_s)
        status_line = header_bytes.split(b"\r\n", 1)[0].decode("latin-1", errors="ignore")
        parts = status_line.split()
        status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        if status != 200:
            return 0.0, f"http_{status}"

        start = time.perf_counter()
        deadline = start + max(0.5, duration_s)
        hard_deadline = start + max(duration_s + 1.0, timeout_s)
        last_t = start
        last_bytes = 0
        total = 0
        ewma = 0.0
        buf = bytearray()
        while time.perf_counter() < deadline:
            if canceled and canceled():
                return 0.0, "cancelled"
            read_timeout = max(0.05, min(0.5, hard_deadline - time.perf_counter()))
            try:
                chunk = await asyncio.wait_for(reader.read(16384), read_timeout)
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            total += len(chunk)
            now = time.perf_counter()
            if now - last_t >= SLICE_S:
                rate = (total - last_bytes) / (now - last_t) / 1048576.0
                ewma = rate if ewma == 0.0 else ALPHA * rate + (1 - ALPHA) * ewma
                last_t, last_bytes = now, total
        if ewma == 0.0 and total > 0:
            elapsed = max(0.05, time.perf_counter() - start)
            ewma = total / elapsed / 1048576.0
        return round(max(0.0, ewma), 2), ""
    except asyncio.CancelledError:
        return 0.0, "cancelled"
    except asyncio.TimeoutError:
        return 0.0, "timeout"
    except ssl.SSLError:
        return 0.0, "tls_failed"
    except OSError:
        return 0.0, "network_error"
    finally:
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 0.3)
            except Exception:
                pass
