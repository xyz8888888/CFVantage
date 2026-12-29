"""Environment checks, direct connectivity tests, failure classification and repair advice."""
from __future__ import annotations

import asyncio
import os
import socket
import time
from collections import Counter
from typing import Any

from .models import ProbeSample

ERROR_EXPLANATIONS = {
    "connect_failed": "连接超时或被拒绝",
    "connect_refused": "端口拒绝连接",
    "connect_timeout": "连接超时",
    "timeout": "请求超时",
    "tls_failed": "TLS 握手失败",
    "network_error": "网络错误",
    "no_route": "无可用路由",
    "connection_reset": "连接被重置",
    "delay_exceeded": "超过延迟阈值",
    "no_colo": "未获取到数据中心标识",
    "bad_status": "HTTP 状态码异常",
    "cancelled": "任务已取消",
    "http_error": "测速地址返回错误",
}

# Routed Cloudflare IPv6 edge addresses (DNS anycast ::1111 is unreachable on some IPv6
# networks even when general IPv6 and these routed /48 edge ranges work fine).
IPV6_PROBE_TARGETS = (("2400:cb00:2049::1", 443), ("2606:4700:3000::1", 443))
DIRECT_IPV4_TARGETS = ("1.1.1.1", "162.159.43.185")
DIRECT_IPV6_TARGETS = ("2400:cb00:2049::1", "2606:4700:3000::1")

COMMON_PROXY_PORTS = [
    (7897, "Clash Verge / Clash Meta / Karing 混合端口"),
    (7890, "Clash for Windows 混合端口"),
    (10809, "v2rayN / NekoRay HTTP 端口"),
    (10808, "v2rayN / NekoRay SOCKS 端口"),
    (1080, "通用 SOCKS5 代理"),
    (2080, "通用 HTTP 代理"),
    (6152, "Surge HTTP 端口"),
    (8888, "常见本地代理端口"),
]


def _windows_system_proxy() -> dict[str, Any]:
    """Read Windows WinINET proxy settings (used by Clash '系统代理', v2rayN, etc.)."""
    info = {"enabled": False, "server": "", "auto_config": ""}
    if os.name != "nt":
        return info
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        )

        def value(name: str):
            try:
                return winreg.QueryValueEx(key, name)[0]
            except OSError:
                return None

        info["enabled"] = bool(value("ProxyEnable"))
        info["server"] = str(value("ProxyServer") or "")
        info["auto_config"] = str(value("AutoConfigURL") or "")
        winreg.CloseKey(key)
    except Exception:
        pass
    return info


def detect_local_proxy_ports(timeout_s: float = 0.12) -> list[dict[str, Any]]:
    """Check well-known local proxy ports; works even when system proxy is off."""
    found: list[dict[str, Any]] = []
    for port, label in COMMON_PROXY_PORTS:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.settimeout(timeout_s)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                found.append({"port": port, "label": label, "address": f"127.0.0.1:{port}"})
        except OSError:
            pass
        finally:
            try:
                s.close()
            except OSError:
                pass
    return found


def detect_ipv6_egress(timeout_s: float = 0.8) -> bool:
    """True only when a real IPv6 TCP connection to a routed Cloudflare edge succeeds."""
    for host, port in IPV6_PROBE_TARGETS:
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
                s.settimeout(timeout_s)
                s.connect((host, port))
            return True
        except OSError:
            continue
    return False


async def probe_ipv6_targets(hosts: list[str], port: int = 443, timeout_s: float = 2.5) -> list[dict]:
    """Connect to candidate IPv6 targets concurrently and report per-target result."""
    async def one(host: str) -> dict:
        writer = None
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout_s)
            return {"host": host, "port": port, "ok": True, "error": ""}
        except Exception as exc:
            return {"host": host, "port": port, "ok": False,
                    "error": "timeout" if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else type(exc).__name__}
        finally:
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass

    unique = list(dict.fromkeys(h for h in hosts if h))
    if not unique:
        return []
    return list(await asyncio.gather(*(one(h) for h in unique)))


async def async_detect_ipv6_egress(timeout_s: float = 2.0) -> bool:
    hosts = [h for h, _ in IPV6_PROBE_TARGETS]
    results = await probe_ipv6_targets(hosts, 443, timeout_s)
    return any(r["ok"] for r in results)


def local_ipv6_addresses() -> list[str]:
    """Best-effort list of non-link-local IPv6 addresses assigned to this host."""
    addrs: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET6):
            ip = str(info[4][0]).split("%")[0]
            if ip and ip != "::1" and not ip.lower().startswith("fe80"):
                addrs.add(ip)
    except OSError:
        pass
    return sorted(addrs)


def detect_environment() -> dict[str, Any]:
    proxy_env = {
        k: v for k, v in os.environ.items()
        if k.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy") and v
    }
    system_proxy = _windows_system_proxy()
    local_proxies = detect_local_proxy_ports()
    ipv6_ok = detect_ipv6_egress()
    warnings: list[str] = []
    if system_proxy["enabled"]:
        warnings.append(f"检测到 Windows 系统代理已开启（{system_proxy['server'] or '已启用'}）；本程序扫描与测速使用直连套接字，不经过系统代理")
    elif local_proxies:
        ports = "、".join(f"{x['address']}({x['label']})" for x in local_proxies[:3])
        warnings.append(f"检测到本地代理端口监听（{ports}）；本程序扫描与测速使用直连套接字，不经过该代理")
    if proxy_env:
        warnings.append("检测到系统代理环境变量；扫描与测速保持直连，结果可能不代表代理线路体验")
    if not ipv6_ok:
        warnings.append("本机当前无法直连 Cloudflare IPv6 节点；IPv6 扫描可能全部失败，请改用 IPv4")
    return {
        "proxy_env": proxy_env,
        "system_proxy": system_proxy,
        "local_proxies": local_proxies,
        "ipv6_available": ipv6_ok,
        "ipv6_local": local_ipv6_addresses()[:3],
        "warnings": warnings,
        "platform": os.name,
    }


async def direct_connectivity_test(timeout_s: float = 2.5) -> dict[str, Any]:
    """Active direct TCP tests to Cloudflare IPv4/IPv6 edge addresses."""
    async def probe(host: str, port: int = 443) -> dict[str, Any]:
        start = time.perf_counter()
        writer = None
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout_s)
            return {"host": host, "port": port, "ok": True,
                    "ms": round((time.perf_counter() - start) * 1000.0, 1), "error": ""}
        except Exception as exc:
            return {"host": host, "port": port, "ok": False, "ms": 0.0,
                    "error": "timeout" if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else type(exc).__name__}
        finally:
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass

    v4 = list(await asyncio.gather(*(probe(h) for h in DIRECT_IPV4_TARGETS)))
    v6 = list(await asyncio.gather(*(probe(h) for h in DIRECT_IPV6_TARGETS)))

    def summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
        ok_items = [x for x in items if x["ok"]]
        return {
            "ok": bool(ok_items),
            "ms": min((x["ms"] for x in ok_items), default=0.0),
            "detail": items,
        }

    return {"ipv4": summarize(v4), "ipv6": summarize(v6)}


def classify_failures(samples: list[ProbeSample]) -> dict[str, Any]:
    counts = Counter(s.error_code for s in samples if not s.ok and s.error_code)
    items = [
        {"code": code, "label": ERROR_EXPLANATIONS.get(code, code), "count": n}
        for code, n in counts.most_common(8)
    ]
    return {"total": len(samples), "failures": sum(counts.values()), "breakdown": items}


def build_advice(
    hit_count: int, scanned: int, failures: dict[str, Any], proxy_detected: bool,
    speed_available: int, direct_ok: bool | None = None, ipv6_ok: bool | None = None,
) -> list[dict[str, str]]:
    advice: list[dict[str, str]] = []
    if scanned >= 20 and hit_count == 0:
        advice.append({
            "severity": "warning",
            "title": "未发现可用 IP",
            "advice": "可能原因：网络环境受限、端口被拦截、延迟阈值过低或 TUN/全局代理干扰。",
            "actions": "建议依次尝试：提高延迟阈值 → 切换端口（如 443 / 80 / 8443）→ 降低并发 → 关闭 TUN/虚拟网卡后重试",
        })
    if direct_ok is False:
        advice.append({
            "severity": "warning",
            "title": "直连 Cloudflare 测试失败",
            "advice": "本机当前无法直连 Cloudflare 边缘节点（IPv4 与 IPv6 均失败）。",
            "actions": "检查网络/防火墙；如使用 Clash 等工具，请确认其未阻断直连，或暂时关闭后重试",
        })
    if proxy_detected:
        advice.append({
            "severity": "info",
            "title": "检测到本机代理设置（扫描仍为直连）",
            "advice": "检测到 Windows 系统代理或本地代理端口（如 Clash Verge）。本程序的 IP 扫描与测速使用直连套接字，不经过系统代理；若代理工具开启了 TUN/虚拟网卡模式，则直连流量也会被接管，测速结果会反映代理线路。",
            "actions": "无需在程序内配置代理；若希望扫描完全绕开代理，请关闭 TUN/虚拟网卡并仅保留系统代理",
        })
    if scanned >= 50 and failures.get("failures", 0) / max(1, scanned) > 0.95:
        advice.append({
            "severity": "warning",
            "title": "失败率异常偏高",
            "advice": "可能触发了运营商或 CDN 的临时限流，也可能是本地防火墙拦截。",
            "actions": "建议将并发降至 30–50 后重试，或等待数分钟再测",
        })
    if speed_available == 0:
        advice.append({
            "severity": "warning",
            "title": "测速源均不可用",
            "advice": "内置测速地址当前无法访问，已回退官方地址；下载测速可能显示 0。",
            "actions": "可在「设置」中填写自定义测速地址，或稍后重新预检",
        })
    if ipv6_ok is False:
        advice.append({
            "severity": "info",
            "title": "IPv6 直连不可用",
            "advice": "本机当前无法直连 Cloudflare IPv6 节点，IPv6 扫描结果会为空（IPv4 不受影响）。",
            "actions": "如需 IPv6 扫描，请检查路由器/系统 IPv6 设置；否则使用 IPv4 即可",
        })
    return advice
