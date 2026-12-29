"""Direct-connect TCPing / HTTPing probe, colo extraction and link re-verification."""
from __future__ import annotations

import asyncio
import re
import ssl
import time
from typing import Callable

from .models import ProbeSample

TLS_PORTS = {443, 2053, 2083, 2087, 2096, 8443}
HTTP_PORTS = {80, 8080, 8880, 2052, 2082, 2086, 2095}
_COLO_FROM_RAY = re.compile(r"-([A-Z]{3})\s*$")
_HTTP_STATUS = re.compile(r"^HTTP/\S+\s+(\d{3})")


def is_tls_port(port: int, https_hint: bool = False) -> bool:
    return https_hint or port in TLS_PORTS


def resolve_tls(port: int, explicit_tls: bool | None = None) -> bool:
    """Decide TLS usage from an explicit flag and the port.

    Known Cloudflare plain-HTTP ports (80/8080/8880/2052/2082/2086/2095) must never
    be wrapped in TLS, even though the Host header is speed.cloudflare.com. Unknown
    custom ports follow the explicit flag (defaulting to TLS).
    """
    if port in HTTP_PORTS:
        return False
    if explicit_tls is not None:
        return bool(explicit_tls)
    return True


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _classify_error(exc: BaseException) -> str:
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout"
    if isinstance(exc, ssl.SSLError):
        return "tls_failed"
    if isinstance(exc, OSError):
        text = str(exc).lower()
        if "refused" in text:
            return "connect_refused"
        if "unreachable" in text or "no route" in text:
            return "no_route"
        if "reset" in text:
            return "connection_reset"
        return "network_error"
    return "unknown_error"


async def tcp_ping(ip: str, port: int, timeout_s: float = 1.5) -> float | None:
    start = time.perf_counter()
    writer = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout_s)
        latency = (time.perf_counter() - start) * 1000.0
        return round(latency, 2)
    except (OSError, asyncio.TimeoutError):
        return None
    finally:
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 0.5)
            except Exception:
                pass


async def http_trace(
    ip: str, port: int, host: str, path: str = "/cdn-cgi/trace",
    use_tls: bool = True, timeout_s: float = 3.0,
) -> dict:
    """One raw HTTP request bound to a specific IP, returning TTFB, colo and metadata."""
    start = time.perf_counter()
    reader = None
    writer = None
    try:
        kwargs = {"ssl": _ssl_context(), "server_hostname": host} if use_tls else {}
        conn_coro = asyncio.open_connection(ip, port, **kwargs)
        reader, writer = await asyncio.wait_for(conn_coro, timeout_s)
        tls_version = ""
        if use_tls and writer.transport and writer.transport.get_extra_info("ssl_object"):
            tls_version = writer.transport.get_extra_info("ssl_object").version() or ""
        req = (
            f"GET {path or '/'} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64)\r\n"
            "Accept: */*\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii", errors="ignore")
        writer.write(req)
        await asyncio.wait_for(writer.drain(), timeout_s)
        sent_at = time.perf_counter()

        header_bytes = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout_s)
        ttfb_ms = round((time.perf_counter() - sent_at) * 1000.0, 2)
        header_text = header_bytes.decode("latin-1", errors="ignore")
        lines = header_text.split("\r\n")
        status = 0
        for line in lines[:1]:
            m = _HTTP_STATUS.match(line)
            if m:
                status = int(m.group(1))
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        body_bytes = b""
        try:
            body_bytes = await asyncio.wait_for(reader.read(4096), max(0.2, timeout_s / 3))
        except (asyncio.TimeoutError, OSError):
            pass
        body = body_bytes.decode("utf-8", errors="ignore")
        trace = {}
        for line in body.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                trace[k.strip().lower()] = v.strip()

        colo = trace.get("colo", "").upper()
        if not colo and headers.get("cf-ray"):
            m = _COLO_FROM_RAY.search(headers["cf-ray"].upper())
            if m:
                colo = m.group(1)
        total_ms = round((time.perf_counter() - start) * 1000.0, 2)
        http_version = lines[0].split(" ")[0] if lines else ""
        return {
            "ok": status in (200, 301, 302) and bool(colo),
            "status_ok": status in (200, 301, 302),
            "latency_ms": ttfb_ms,
            "ttfb_ms": ttfb_ms,
            "total_ms": total_ms,
            "colo": colo,
            "status_code": status,
            "tls_version": tls_version,
            "http_version": http_version,
            "warp": trace.get("warp", ""),
            "error_code": "" if status in (200, 301, 302) and colo else ("no_colo" if status == 200 else "bad_status"),
            "error_detail": "",
        }
    except BaseException as exc:
        return {
            "ok": False,
            "status_ok": False,
            "latency_ms": 0.0,
            "ttfb_ms": None,
            "total_ms": round((time.perf_counter() - start) * 1000.0, 2),
            "colo": "",
            "status_code": 0,
            "tls_version": "",
            "http_version": "",
            "warp": "",
            "error_code": _classify_error(exc),
            "error_detail": str(exc)[:200],
        }
    finally:
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 0.3)
            except Exception:
                pass


async def probe_target(
    target_id: str, ip: str, port: int, mode: str, host: str, path: str,
    delay_ms: int, timeout_s: float = 3.0, canceled: Callable[[], bool] | None = None,
    require_colo: bool = True, use_tls: bool | None = None,
) -> tuple[ProbeSample, dict]:
    """Single-target coarse scan: TCPing (fast) or HTTPing (TTFB)."""
    if canceled and canceled():
        return ProbeSample(target_id=target_id, mode=mode, error_code="cancelled"), {}
    tls_on = resolve_tls(port, use_tls)
    meta: dict = {}
    if mode == "httping":
        res = await http_trace(ip, port, host, path, tls_on, timeout_s)
        http_ok = res["status_ok"] and (not require_colo or bool(res["colo"]))
        delay_ok = delay_ms <= 0 or (res["ttfb_ms"] is not None and res["ttfb_ms"] <= delay_ms)
        sample = ProbeSample(
            target_id=target_id, mode=mode,
            latency_ms=res["ttfb_ms"] or 0.0,
            ttfb_ms=res["ttfb_ms"],
            ok=http_ok and delay_ok,
            error_code=res["error_code"] if not http_ok else ("delay_exceeded" if not delay_ok else ""),
            colo=res["colo"],
        )
        meta = {k: res[k] for k in ("tls_version", "http_version", "warp", "status_code", "error_detail")}
        return sample, meta

    lat = await tcp_ping(ip, port, min(timeout_s, 1.5))
    if lat is None:
        return ProbeSample(target_id=target_id, mode=mode, ok=False, error_code="connect_failed"), {}
    if delay_ms > 0 and lat > delay_ms:
        return ProbeSample(target_id=target_id, mode=mode, latency_ms=lat, ok=False, error_code="delay_exceeded"), {}
    # Trace to obtain colo, with limited fallbacks for IPs that reset the first request.
    res = await http_trace(ip, port, host, path, tls_on, timeout_s)
    if not res["colo"] and not (canceled and canceled()):
        alt = await http_trace(ip, port, "www.cloudflare.com", "/cdn-cgi/trace", tls_on, min(timeout_s, 2.0))
        if alt["colo"]:
            res = alt
    if not res["colo"] and port != 80 and not (canceled and canceled()):
        alt = await http_trace(ip, 80, "speed.cloudflare.com", "/cdn-cgi/trace", False, 2.0)
        if alt["colo"]:
            res = alt
    sample = ProbeSample(
        target_id=target_id, mode=mode, latency_ms=lat, ok=True,
        colo=res["colo"], error_code="",
    )
    meta = {k: res[k] for k in ("tls_version", "http_version", "warp", "status_code")}
    return sample, meta


def scheme_https(port: int, host: str = "") -> bool:
    """Port-driven TLS decision; the host name must not force TLS on plain HTTP ports."""
    return resolve_tls(port)


async def multi_probe(
    target_id: str, ip: str, port: int, mode: str, host: str, path: str,
    attempts: int, delay_ms: int, timeout_s: float = 3.0,
    canceled: Callable[[], bool] | None = None, colo_hint: str = "",
    use_tls: bool | None = None,
) -> tuple[ProbeSample, dict]:
    """Detailed test: repeated measurements with loss rate and min/avg/max latency."""
    lats: list[float] = []
    errors: list[str] = []
    colo = colo_hint
    meta: dict = {}
    tls_on = resolve_tls(port, use_tls)
    for i in range(max(1, attempts)):
        if canceled and canceled():
            errors.append("cancelled")
            break
        if mode == "httping":
            res = await http_trace(ip, port, host, path, tls_on, timeout_s)
            if res["ok"] and (delay_ms <= 0 or res["ttfb_ms"] <= delay_ms):
                lats.append(res["ttfb_ms"])
                colo = colo or res["colo"]
                meta = {"tls_version": res["tls_version"], "http_version": res["http_version"]}
            else:
                errors.append(res["error_code"] or "delay_exceeded")
        else:
            lat = await tcp_ping(ip, port, min(timeout_s, 1.5))
            if lat is None:
                errors.append("connect_failed")
            elif delay_ms > 0 and lat > delay_ms:
                errors.append("delay_exceeded")
            else:
                lats.append(lat)
                if not colo and i == 0:
                    res = await http_trace(ip, port, host, path, tls_on, timeout_s)
                    colo = res["colo"]
                    meta = {"tls_version": res["tls_version"], "http_version": res["http_version"]}
    total = attempts
    if not lats:
        return ProbeSample(target_id=target_id, mode=mode, ok=False, error_code=errors[0] if errors else "failed"), meta
    sample = ProbeSample(
        target_id=target_id, mode=mode, ok=True,
        latency_ms=round(sum(lats) / len(lats), 2),
        ttfb_ms=round(sum(lats) / len(lats), 2) if mode == "httping" else None,
        colo=colo,
    )
    return sample, {"min": round(min(lats), 2), "max": round(max(lats), 2),
                    "avg": round(sum(lats) / len(lats), 2), "loss": (total - len(lats)) / total, **meta}


async def reverify_link(
    ip: str, port: int, host: str, path: str, tls: bool | None, timeout_s: float = 3.0,
    canceled: Callable[[], bool] | None = None, require_colo: bool = True,
) -> tuple[bool, str, str]:
    """Real TCP + TLS + HTTP probe to eliminate false-positive candidates."""
    if canceled and canceled():
        return False, "cancelled", ""
    res = await http_trace(ip, port, host, path, resolve_tls(port, tls), timeout_s)
    ok = res["status_ok"] and (not require_colo or bool(res["colo"]))
    if ok:
        return True, "", res["colo"]
    return False, res["error_code"] or "invalid_response", res["colo"]
