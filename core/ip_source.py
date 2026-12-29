"""Built-in/online IP ranges, layered quota sampling, and user list parsing."""
from __future__ import annotations

import asyncio
import csv
import ipaddress
import json
import random
import re
from pathlib import Path
from typing import Any

from .models import ProbeTarget
from .probe import HTTP_PORTS

OFFICIAL_URLS = {
    4: ["https://www.cloudflare.com/ips-v4", "https://www.baipiao.eu.org/cloudflare/ips-v4"],
    # For IPv6 the official list only contains broad /32-/29 prefixes; random addresses inside
    # those are not routed, so prefer the routed /48 subnet list first and fall back to official.
    6: ["https://www.baipiao.eu.org/cloudflare/ips-v6", "https://www.cloudflare.com/ips-v6"],
}


def refine_sampling_cidrs(cidrs: list[str], family: int, fallback: list[str] | None = None) -> list[str]:
    """Keep only the most specific CIDRs so IPv6 sampling never picks unrouted /32 host bits.

    Broad supernets that contain another listed (more specific) subnet are dropped. If the
    supplied list contains no specific IPv6 subnets (/48 or longer), the fallback builtin
    list is merged in before refining.
    """
    def parse(items: list[str]) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        nets = []
        for text in items:
            try:
                net = ipaddress.ip_network(text, strict=False)
            except ValueError:
                continue
            if net.version == family:
                nets.append(net)
        return nets

    nets = parse(cidrs)
    if family == 6:
        if not any(n.prefixlen >= 48 for n in nets) and fallback:
            nets = parse(list(cidrs) + list(fallback))
        if not nets:
            return []
        if any(n.prefixlen >= 48 for n in nets):
            # Only sampled /48-or-longer prefixes are routed by Cloudflare; broader /32-/29
            # prefixes contain mostly unrouted host space and must not be sampled.
            nets = [n for n in nets if n.prefixlen >= 48]
        specific = [n for n in nets if not any(o is not n and o.prefixlen > n.prefixlen and o.subnet_of(n) for o in nets)]
        nets = specific or nets
    # Dedupe while preserving order.
    out: list[str] = []
    seen: set[str] = set()
    for n in nets:
        text = str(n)
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out

_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_DOMAIN_RE = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_LINE_SPLIT = re.compile(r"[\s,;\t]+")


def load_builtin_cidrs(data_dir: Path, family: int) -> list[str]:
    name = "cidrs_v4.json" if family == 4 else "cidrs_v6.json"
    payload = json.loads((Path(data_dir) / name).read_text(encoding="utf-8"))
    return list(payload.get("cidrs", []))


def load_cached_cidrs(cache_dir: Path, family: int, max_age_hours: int = 72) -> list[str]:
    path = Path(cache_dir) / f"ips-v{family}.txt"
    if not path.exists():
        return []
    import time
    if time.time() - path.stat().st_mtime > max_age_hours * 3600:
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if _valid_cidr(line.strip(), family)]


def _valid_cidr(text: str, family: int) -> bool:
    try:
        net = ipaddress.ip_network(text, strict=False)
        return net.version == family
    except ValueError:
        return False


def save_cached_cidrs(cache_dir: Path, family: int, cidrs: list[str]) -> None:
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / f"ips-v{family}.txt").write_text("\n".join(cidrs) + "\n", encoding="utf-8")


async def fetch_online_cidrs(
    family: int, cache_dir: Path, timeout_s: float = 8.0
) -> tuple[list[str], str]:
    """Fetch latest IP ranges directly (no system/env proxy); fall back to cache then built-in."""
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=timeout_s)
    connector = aiohttp.TCPConnector(ssl=False)
    try:
        async with aiohttp.ClientSession(timeout=timeout, connector=connector, trust_env=False) as session:
            for url in OFFICIAL_URLS[family]:
                try:
                    async with session.get(url) as resp:
                        if resp.status != 200:
                            continue
                        text = (await resp.text()).strip()
                        cidrs = [ln.strip() for ln in text.splitlines() if _valid_cidr(ln.strip(), family)]
                        if cidrs:
                            save_cached_cidrs(cache_dir, family, cidrs)
                            return cidrs, "online"
                except Exception:
                    continue
    except Exception:
        pass
    cached = load_cached_cidrs(cache_dir, family)
    if cached:
        return cached, "cache"
    return [], "failed"


def _random_host(net: ipaddress.IPv4Network | ipaddress.IPv6Network, rng: random.Random) -> str:
    start = int(net.network_address)
    end = int(net.broadcast_address)
    if end <= start:
        return str(net.network_address)
    # For IPv4 /24 and larger, avoid network and broadcast addresses.
    offset = rng.randint(1, end - start) if (end - start) >= 2 else rng.randint(0, end - start)
    addr = start + offset
    if net.version == 4 and offset == end - start:
        addr = start + max(1, end - start - 1)
    return str(ipaddress.IPv4Address(addr) if net.version == 4 else ipaddress.IPv6Address(addr))


def _ipv4_subnets(cidrs: list[str]) -> list[ipaddress.IPv4Network]:
    out: list[ipaddress.IPv4Network] = []
    for text in cidrs:
        try:
            net = ipaddress.IPv4Network(text, strict=False)
        except ValueError:
            continue
        if net.prefixlen <= 24:
            out.extend(net.subnets(new_prefix=24))
        else:
            out.append(net)
    return out


def layered_sample(
    cidrs: list[str], family: int, count: int, rng: random.Random | None = None
) -> list[str]:
    """Layered quota sampling: uniform /24 coverage for IPv4, span-weighted for IPv6."""
    rng = rng or random.Random()
    count = max(1, int(count))
    seen: set[str] = set()
    result: list[str] = []

    if family == 4:
        subnets = _ipv4_subnets(cidrs)
        if not subnets:
            return []
        if count <= len(subnets):
            chosen = rng.sample(subnets, count)
            for net in chosen:
                ip = _random_host(net, rng)
                if ip not in seen:
                    seen.add(ip)
                    result.append(ip)
            return result
        per_subnet = count // len(subnets)
        extra = count % len(subnets)
        for idx, net in enumerate(subnets):
            quota = min(8, per_subnet + (1 if idx < extra else 0))
            for _ in range(quota):
                ip = _random_host(net, rng)
                if ip not in seen:
                    seen.add(ip)
                    result.append(ip)
        return result[:count]

    nets: list[ipaddress.IPv6Network] = []
    for text in refine_sampling_cidrs(cidrs, 6):
        try:
            nets.append(ipaddress.IPv6Network(text, strict=False))
        except ValueError:
            continue
    if not nets:
        return []
    if count <= len(nets):
        for net in rng.sample(nets, count):
            ip = _random_host(net, rng)
            if ip not in seen:
                seen.add(ip)
                result.append(ip)
        return result
    weights = [2 ** (128 - n.prefixlen) for n in nets]
    total_w = sum(weights)
    quotas = [max(1, int(count * w / total_w)) for w in weights]
    # Deterministic, always-terminating quota adjustment (never loop forever when count < len(nets)).
    guard = 0
    while sum(quotas) > count and guard < count * len(nets) + count:
        idx = min(range(len(quotas)), key=lambda i: (-quotas[i], quotas[i]))
        if quotas[idx] <= 1:
            break
        quotas[idx] -= 1
        guard += 1
    while sum(quotas) < count and guard < count * len(nets) + count:
        idx = max(range(len(quotas)), key=lambda i: weights[i] / max(1, quotas[i]))
        if quotas[idx] >= max(1, count // 2):
            break
        quotas[idx] += 1
        guard += 1
    for net, quota in zip(nets, quotas):
        for _ in range(quota):
            ip = _random_host(net, rng)
            if ip not in seen:
                seen.add(ip)
                result.append(ip)
            if len(result) >= count:
                break
        if len(result) >= count:
            break
    return result[:count]


def _norm_header(cell: str) -> str:
    text = (cell or "").strip().strip('"').strip("'").lstrip("\ufeff").lower()
    return re.sub(r"[\s_\-]+", "", text)


_PORT_HEADER_KEYS = {"port", "端口", "端口号", "proxyport", "serverport"}
_SCHEME_HEADER_KEYS = {"scheme", "protocol", "type", "协议", "类型", "协议类型"}
_ALL_HEADER_KEYS = {
    "host", "hostname", "ip", "ipv4", "ipv6", "address", "addr", "server", "domain", "url", "link",
    "ip地址", "地址", "主机", "域名", "服务器", "节点", "链接", "端口", "端口号", "port",
    "scheme", "protocol", "type", "协议", "类型", "排名", "rank", "数据中心", "colo", "国家",
    "国家/地区", "城市", "平均延迟", "平均延迟(ms)", "下载速度", "下载速度(mb/s)", "丢包率",
}


def _host_header_priority(h: str) -> int:
    if h in {"host", "hostname", "url", "link", "server", "domain", "节点", "链接", "主机", "服务器", "域名", "地址"}:
        return 0
    if any(k in h for k in ("host", "url", "domain", "link", "域名", "主机", "链接")):
        return 1
    if h in {"ip", "ipv4", "ipv6", "ip地址", "addr", "address"}:
        return 2
    if "ip" in h or "addr" in h or "地址" in h:
        return 3
    return 9


def _canonical_host(host: str) -> tuple[str, bool] | tuple[None, bool]:
    value = (host or "").strip().strip("[]")
    if not value:
        return None, False
    try:
        return str(ipaddress.ip_address(value)), True
    except ValueError:
        pass
    value = value.rstrip(".").lower()
    if _DOMAIN_RE.match(value):
        return value, False
    return None, False


def _parse_endpoint_cell(token: str, fallback_port: int, tls: bool) -> tuple[str, int, str, bool] | None:
    """Parse one cell into (host, port, scheme, scheme_explicit).

    Supports URLs (https://IP:port), bare IP/domain, IP:port, [IPv6]:port and IPv6.
    Non-http(s) share schemes are rejected. Explicit http/https in the cell overrides
    the global TLS checkbox for that target.
    """
    raw = (token or "").strip().strip('"').strip("'").strip()
    if not raw or raw.startswith("#"):
        return None
    scheme = ""
    explicit = False
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*)://(.*)$", raw)
    if m:
        sch = m.group(1).lower()
        if sch not in ("http", "https"):
            return None
        scheme = sch
        explicit = True
        raw = m.group(2).strip()
    # Strip path/query/fragment from URL-like values.
    raw = raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip()
    if "@" in raw:
        raw = raw.rsplit("@", 1)[1]
    if not raw:
        return None
    host = ""
    port: int | None = None
    if raw.startswith("["):
        m6 = re.match(r"^\[([0-9A-Fa-f:.]+)\](?::(\d+))?$", raw)
        if not m6:
            return None
        host = m6.group(1)
        if m6.group(2):
            port = int(m6.group(2))
    elif raw.count(":") == 1:
        h, p = raw.split(":", 1)
        if p.isdigit():
            host, port = h, int(p)
        else:
            return None
    elif raw.count(":") > 1:
        # Bare IPv6 address (possibly with zone id, which ipaddress rejects).
        try:
            ipaddress.IPv6Address(raw)
        except ValueError:
            return None
        host = raw
    else:
        host = raw
    canon, is_ip = _canonical_host(host)
    if not canon:
        return None
    if port is None:
        port = int(fallback_port)
    if not (1 <= port <= 65535):
        return None
    if explicit:
        eff_scheme = scheme
    elif port in HTTP_PORTS:
        eff_scheme = "http"
    else:
        eff_scheme = "https" if tls else "http"
    return canon, port, eff_scheme, explicit


def _detect_csv_delimiter(lines: list[str]) -> str | None:
    sample = [ln for ln in lines if ln.strip()][:20]
    if not sample:
        return None
    best: tuple[tuple, str] | None = None
    for order, delim in enumerate((",", "\t", ";", "|")):
        counts = [ln.count(delim) for ln in sample]
        positive = sum(1 for c in counts if c > 0)
        if positive == 0 or positive < max(1, len(sample) // 2):
            continue
        avg = sum(counts) / len(sample)
        score = (positive, avg, -order)
        if best is None or score > best[0]:
            best = (score, delim)
    return best[1] if best else None


def _is_csv_header_row(row: list[str], fallback_port: int, tls: bool) -> bool:
    cells = [c for c in row if c and c.strip()]
    if not cells:
        return False
    # If any cell already parses as a real endpoint, this is a data row, not a header.
    for c in cells:
        if _parse_endpoint_cell(c, fallback_port, tls) is not None:
            return False
    for c in cells:
        h = _norm_header(c)
        if not h:
            continue
        if h in _ALL_HEADER_KEYS:
            return True
        if any(k in h for k in ("port", "端口", "host", "地址", "域名", "链接", "节点", "server", "url")):
            return True
    return False


def _build_header_plan(header_row: list[str]) -> tuple[int | None, int | None, list[int], list[str]]:
    headers = [_norm_header(c) for c in header_row]
    port_idx = None
    for i, h in enumerate(headers):
        if h in _PORT_HEADER_KEYS or "端口" in h or h.endswith("port"):
            port_idx = i
            break
    scheme_idx = None
    for i, h in enumerate(headers):
        if i == port_idx:
            continue
        if h in _SCHEME_HEADER_KEYS or "scheme" in h or "protocol" in h or "协议" in h:
            scheme_idx = i
            break
    ranked = []
    for i, h in enumerate(headers):
        if i in (port_idx, scheme_idx):
            continue
        pr = _host_header_priority(h)
        if pr < 9:
            ranked.append((pr, i))
    ranked.sort()
    host_idxs = [i for _, i in ranked]
    if not host_idxs:
        host_idxs = [i for i in range(len(headers)) if i not in (port_idx, scheme_idx)]
    return port_idx, scheme_idx, host_idxs, [c.strip() for c in header_row]


def _apply_scheme_column(explicit: bool, scheme: str, scheme_value: str) -> tuple[str, bool]:
    if explicit:
        return scheme, True
    val = (scheme_value or "").strip().lower()
    if not val:
        return scheme, False
    if "https" in val or val in ("tls", "ssl") or "加密" in val:
        return "https", True
    if "http" in val or val in ("plain", "tcp") or "明文" in val:
        return "http", True
    return scheme, False


def parse_user_list(text: str, fallback_port: int = 443, tls: bool = True) -> tuple[list[ProbeTarget], dict]:
    """Parse txt/csv/pasted content into normalized probe targets.

    Handles heterogeneous CSV layouts automatically: comma/tab/semicolon/pipe delimiters,
    optional header row in Chinese or English with columns in any order (host/url/ip/address,
    port, scheme), URL cells like https://IP:port, plain IP:port, bare IPv4/IPv6/domain,
    and plain one-per-line text.
    """
    targets: list[ProbeTarget] = []
    seen: set[tuple[str, int]] = set()
    ignored = 0
    total_lines = 0
    detected = "文本清单"
    raw_text = (text or "").lstrip("\ufeff")
    raw_lines = raw_text.splitlines()

    def add_target(host: str, port: int, scheme: str, explicit: bool, original: str) -> None:
        nonlocal ignored
        key = (host.lower(), port)
        if key in seen:
            return
        seen.add(key)
        _, is_ip = _canonical_host(host)
        targets.append(ProbeTarget(
            ip=host,
            port=port,
            scheme=scheme,
            source="user",
            original_input=original[:200],
            hostname="" if is_ip else (host if _DOMAIN_RE.match(host) else ""),
            scheme_explicit=explicit,
        ))

    # Strip blank/comment lines but keep CSV content intact.
    clean_lines: list[str] = []
    for raw in raw_lines:
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        clean_lines.append(line)

    delimiter = _detect_csv_delimiter(clean_lines)
    if delimiter is not None:
        try:
            rows = list(csv.reader(clean_lines, delimiter=delimiter, skipinitialspace=True))
        except csv.Error:
            rows = []
        try:
            parsed_rows = True
            header_plan = None
            header_labels: list[str] = []
            data_start = 0
            if rows and _is_csv_header_row(rows[0], fallback_port, tls):
                port_idx, scheme_idx, host_idxs, header_labels = _build_header_plan(rows[0])
                header_plan = (port_idx, scheme_idx, host_idxs)
                data_start = 1
            for row in rows[data_start:]:
                total_lines += 1
                original = delimiter.join(c.strip() for c in row)
                parsed = None
                if header_plan is not None:
                    port_idx, scheme_idx, host_idxs = header_plan
                    cells = [(c or "").strip() for c in row]
                    row_port = None
                    if port_idx is not None and port_idx < len(cells):
                        pcell = cells[port_idx].strip().rstrip("号")
                        if pcell.isdigit() and 1 <= int(pcell) <= 65535:
                            row_port = int(pcell)
                    scheme_val = cells[scheme_idx] if (scheme_idx is not None and scheme_idx < len(cells)) else ""
                    for ci in host_idxs:
                        if ci >= len(cells):
                            continue
                        parsed = _parse_endpoint_cell(cells[ci], row_port or fallback_port, tls)
                        if parsed:
                            host, port, sch, explicit = parsed
                            sch, explicit = _apply_scheme_column(explicit, sch, scheme_val)
                            parsed = (host, port, sch, explicit)
                            break
                else:
                    cells = [(c or "").strip() for c in row if (c or "").strip()]
                    # Prefer a cell that carries its own scheme/port, then pair host with numeric port.
                    for c in cells:
                        if c.isdigit():
                            continue
                        if "://" in c or (":" in c and not c.startswith("[")):
                            cand = _parse_endpoint_cell(c, fallback_port, tls)
                            if cand and (cand[3] or "://" in c or cand[1] != fallback_port):
                                parsed = cand
                                break
                    if parsed is None:
                        numeric = [int(c) for c in cells if c.isdigit() and 1 <= int(c) <= 65535]
                        for c in cells:
                            if c.isdigit():
                                continue
                            for p in (reversed(numeric) if numeric else [fallback_port]):
                                cand = _parse_endpoint_cell(c, p, tls)
                                if cand:
                                    parsed = cand
                                    break
                            if parsed:
                                break
                if parsed is None:
                    ignored += 1
                    continue
                host, port, scheme, explicit = parsed
                if not (1 <= port <= 65535):
                    ignored += 1
                    continue
                add_target(host, port, scheme, explicit, original)
            if header_labels:
                detected = "CSV（列：" + ", ".join(header_labels) + "）"
            elif rows:
                detected = f"CSV（分隔符：{'Tab' if delimiter == '\t' else delimiter}）"
        except Exception:
            parsed_rows = False
        if parsed_rows:
            return targets, {
                "total_lines": total_lines, "accepted": len(targets), "ignored": ignored,
                "duplicates": max(0, total_lines - ignored - len(targets)), "detected": detected,
            }

    # Plain text fallback: one entry per line, whitespace-separated tokens.
    plain_header_skipped = False
    for raw_line in raw_lines:
        line = raw_line.strip()
        if "#" in line and not line.startswith("["):
            line = line.split("#", 1)[0].strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        simple = line.strip().strip('"').strip("'").lstrip("\ufeff").lower()
        if not plain_header_skipped and not any(ch in line for ch in " :/[]") and (
            simple in _ALL_HEADER_KEYS or simple in {"url", "link", "hostname", "server", "domain", "ip", "port"}
        ):
            # Single-column CSV / pasted table header (e.g. "url" or "host" on its own line).
            plain_header_skipped = True
            detected = f"CSV（单列：{line}）" if simple not in ("ip", "address", "ip地址", "host") else detected
            continue
        total_lines += 1
        parts = _LINE_SPLIT.split(line)
        if not parts:
            ignored += 1
            continue
        first = parts[0]
        if first.lower() in ("ip", "address", "ip地址", "host"):
            continue
        port = None
        if len(parts) >= 2 and parts[1].isdigit():
            port = int(parts[1])
        parsed = _parse_endpoint_cell(first, port or fallback_port, tls)
        if parsed is None:
            ignored += 1
            continue
        host, p, scheme, explicit = parsed
        if not (1 <= p <= 65535):
            ignored += 1
            continue
        add_target(host, p, scheme, explicit, line)
    return targets, {"total_lines": total_lines, "accepted": len(targets), "ignored": ignored,
                     "duplicates": max(0, total_lines - ignored - len(targets)),
                     "detected": detected if detected != "文本清单" else "文本清单"}


def targets_from_cidrs(cidrs: list[str], family: int, count: int, port: int, tls: bool,
                       source: str = "builtin", seed: int | None = None) -> list[ProbeTarget]:
    rng = random.Random(seed)
    ips = layered_sample(cidrs, family, count, rng)
    scheme = "https" if tls else "http"
    return [ProbeTarget(ip=ip, port=port, scheme=scheme, source=source) for ip in ips]
