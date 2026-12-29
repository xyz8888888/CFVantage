"""Task state machine, bounded concurrency scheduling, cancellation and event emission."""
from __future__ import annotations

import asyncio
import time
from dataclasses import replace as dc_replace
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import ConfigManager
from .diagnostics import (build_advice, classify_failures, detect_environment, direct_connectivity_test,
                          local_ipv6_addresses, probe_ipv6_targets)
from .geo import GeoIndex, aggregate_datacenters
from .ip_source import (fetch_online_cidrs, load_builtin_cidrs, load_cached_cidrs, parse_user_list,
                        refine_sampling_cidrs, targets_from_cidrs)
from .models import EndpointRecord, ExportSpec, ProbeSample, TaskKind, TaskSnapshot, TaskState, ViewSpec, new_id, utc_now
from .probe import multi_probe, probe_target, resolve_tls, reverify_link
from .results import ResultStore, save_export
from .speed import DEFAULT_CF_SOURCE, check_all_sources, check_source_availability, measure_download, parse_speed_url, pick_auto_source
from .storage import Storage

SAMPLE_SCALE = {"fast": 600, "balanced": 1500, "thorough": 3000}
MAX_ACTIVE_TASKS = 1


class EventBus:
    def __init__(self):
        self._subscribers: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=600)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    async def emit(self, event_type: str, data: Any) -> None:
        payload = {"type": event_type, "data": data}
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except Exception:
                    pass


class Orchestrator:
    def __init__(self, data_dir: Path, cache_dir: Path, config: ConfigManager, storage: Storage):
        self.data_dir = Path(data_dir)
        self.cache_dir = Path(cache_dir)
        self.config = config
        self.storage = storage
        self.geo = GeoIndex(data_dir, cache_dir)
        self.store = ResultStore(config.data["general"]["max_results"])
        self.events = EventBus()
        self.speed_statuses: list[dict] = []
        self.env = detect_environment()
        self.cancel_event = asyncio.Event()
        self.snapshot = TaskSnapshot()
        self.current_task: asyncio.Task | None = None
        self._last_progress_emit = 0.0
        self._last_result_emit = 0.0
        self._pending_results: list[EndpointRecord] = []
        self._all_samples: list[ProbeSample] = []
        self._nsb_master: list[EndpointRecord] = []
        self._nsb_results: list[EndpointRecord] = []

    # ---------------- event helpers ----------------

    async def _log(self, message: str, level: str = "info") -> None:
        await self.events.emit("log", {"level": level, "message": message, "ts": utc_now()})

    async def _emit(self, event_type: str, data: Any) -> None:
        await self.events.emit(event_type, data)

    async def _state(self, state: str, phase: str, **kwargs) -> None:
        self.snapshot.state = state
        self.snapshot.phase = phase
        for k, v in kwargs.items():
            if hasattr(self.snapshot, k):
                setattr(self.snapshot, k, v)
        self.snapshot.can_cancel = state not in (TaskState.IDLE.value, TaskState.COMPLETED.value,
                                                 TaskState.CANCELLED.value, TaskState.FAILED.value)
        self.snapshot.can_export = bool(self.store.all_records())
        await self._emit("state_changed", self.snapshot.to_dict())

    async def _progress(self, current: int, total: int, hits: int = 0) -> None:
        now = time.perf_counter()
        if now - self._last_progress_emit < 0.2 and current < total:
            return
        self._last_progress_emit = now
        elapsed = max(0.1, time.perf_counter() - self._started_at)
        rate = current / elapsed if elapsed > 0 else 0
        eta = round((total - current) / rate) if rate > 0.01 else 0
        self.snapshot.progress = {
            "current": current, "total": total,
            "percent": round(100 * current / max(1, total), 1), "eta_s": eta,
        }
        self.snapshot.counts["hits"] = max(self.snapshot.counts["hits"], hits)
        self.snapshot.elapsed_s = round(elapsed, 1)
        await self._emit("progress", dict(self.snapshot.progress) | {"hits": self.snapshot.counts["hits"]})

    async def _queue_result(self, rec: EndpointRecord) -> None:
        self._pending_results.append(rec)
        now = time.perf_counter()
        if now - self._last_result_emit >= 0.1 or len(self._pending_results) >= 50:
            await self._flush_results()

    async def _flush_results(self) -> None:
        if not self._pending_results:
            return
        batch = self._pending_results[:200]
        self._pending_results = self._pending_results[200:]
        self._last_result_emit = time.perf_counter()
        await self._emit("result_batch", [r.to_dict() for r in batch])

    # ---------------- task lifecycle ----------------

    def _is_busy(self) -> bool:
        return self.current_task is not None and not self.current_task.done()

    async def _start(self, kind: TaskKind, runner: Callable[[], Awaitable[None]], phase: str = "准备中",
                     initial_counts: dict | None = None) -> str:
        if self._is_busy():
            raise RuntimeError("已有任务正在运行，请先停止或等待其完成")
        self.cancel_event = asyncio.Event()
        counts = {"targets": 0, "hits": 0, "speeded": 0, "qualified": 0, "failures": 0}
        if initial_counts:
            counts.update(initial_counts)
        self.snapshot = TaskSnapshot(
            task_id=new_id(), kind=kind.value if hasattr(kind, "value") else str(kind),
            state=TaskState.PREPARING.value,
            phase=phase, started_at=utc_now(), can_cancel=True, counts=counts,
        )
        self._all_samples = []
        self._pending_results = []
        self._started_at = time.perf_counter()
        self._last_progress_emit = 0.0
        self._last_result_emit = 0.0

        async def wrapper():
            try:
                await runner()
                if self.cancel_event.is_set():
                    await self._state(TaskState.CANCELLED.value, "已停止")
                    await self._log("任务已停止，已获得的结果仍可筛选与导出", "warning")
                else:
                    await self._state(TaskState.COMPLETED.value, "已完成")
                    await self._log("任务完成")
            except asyncio.CancelledError:
                await self._state(TaskState.CANCELLED.value, "已停止")
                await self._log("任务已取消", "warning")
            except Exception as exc:
                self.snapshot.error = f"{type(exc).__name__}: {exc}"
                await self._state(TaskState.FAILED.value, "执行失败")
                await self._log(f"任务失败：{self.snapshot.error}", "error")
            finally:
                await self._flush_results()
                self.snapshot.elapsed_s = round(time.perf_counter() - self._started_at, 1)
                self.snapshot.can_cancel = False
                self.snapshot.can_export = bool(self.store.all_records())
                await self._emit("state_changed", self.snapshot.to_dict())
                try:
                    self.storage.save_task(self.snapshot.to_dict(), [r.to_dict() for r in self.store.all_records()])
                except Exception as exc:
                    await self._log(f"保存历史失败：{exc}", "error")
                self.current_task = None

        self.current_task = asyncio.create_task(wrapper())
        return self.snapshot.task_id

    def cancel(self) -> bool:
        if not self._is_busy():
            return False
        self.cancel_event.set()
        return True

    async def _bounded(self, total: int, concurrency: int, handler: Callable[[int], Awaitable[None]]) -> None:
        sem = asyncio.Semaphore(max(1, concurrency))
        done = 0

        async def worker(idx: int):
            nonlocal done
            async with sem:
                if not self.cancel_event.is_set():
                    try:
                        await handler(idx)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        await self._log(f"单目标处理异常：{type(exc).__name__}: {exc}", "debug")
            done += 1
            await self._progress(done, total, self.snapshot.counts["hits"])

        await asyncio.gather(*(worker(i) for i in range(total)), return_exceptions=True)

    async def refresh_speed_sources(self) -> list[dict]:
        urls = list(self.config.data["speed"]["sources"])
        custom = str(self.config.data["speed"]["url"] or "").strip()
        if custom and custom.lower() != "auto" and custom not in urls:
            urls.append(custom)
        self.speed_statuses = await check_all_sources(urls, timeout_s=4.0)
        await self._emit("speed_status", self.speed_statuses)
        return self.speed_statuses

    def _resolve_speed_source(self, explicit: str = "") -> Any:
        url = (explicit or "").strip()
        if not url or url.lower() == "auto":
            url = pick_auto_source(self.speed_statuses, DEFAULT_CF_SOURCE)
        return parse_speed_url(url, default_port=self.config.data["general"]["port"],
                               tls_hint=self.config.data["nsb"]["tls"])

    # ---------------- official flow ----------------

    async def start_official(self, params: dict | None = None) -> str:
        p = params or {}
        cfg = self.config.data
        off = cfg["official"]
        family = int(p.get("ip_family", cfg["general"]["ip_family"]))
        port = int(p.get("port", off["port"]))
        mode = str(p.get("scan_mode", off["scan_mode"]))
        threads = max(1, min(300, int(p.get("threads", off["threads"]))))
        delay_ms = max(0, int(p.get("delay_ms", off["delay_ms"])))
        scale = str(p.get("sample_scale", off["sample_scale"]))
        count = int(p.get("count") or SAMPLE_SCALE.get(scale, 1500))
        online_update = bool(p.get("online_update", off.get("online_update", True)))
        trace_host = cfg["speed"]["trace_host"]
        trace_path = cfg["speed"]["trace_path"]
        self.store.clear()
        self.snapshot.counts = {"targets": count, "hits": 0, "speeded": 0, "qualified": 0, "failures": 0}

        async def runner():
            await self._emit("stage_reset", {"records": []})
            self._nsb_master = []
            self._nsb_results = []
            cidrs: list[str] = []
            source = "builtin"
            if online_update:
                online, label = await fetch_online_cidrs(family, self.cache_dir, timeout_s=6.0)
                if online:
                    cidrs, source = online, label
            if not cidrs:
                cached = load_cached_cidrs(self.cache_dir, family)
                cidrs = cached or load_builtin_cidrs(self.data_dir, family)
                source = "cache" if cached else "builtin"
            if family == 6:
                builtin_v6 = load_builtin_cidrs(self.data_dir, 6)
                detailed = refine_sampling_cidrs(cidrs, 6, builtin_v6)
                if detailed:
                    cidrs = detailed
            self.snapshot.data_source = source
            await self._state(TaskState.SAMPLING.value, "生成采样 IP", data_source=source)
            if source == "builtin" and online_update:
                await self._log("在线更新 IP 段失败，已自动使用内置离线数据", "warning")
            await self._log(f"数据来源：{source}，IP 段 {len(cidrs)} 条")
            targets = targets_from_cidrs(cidrs, family, count, port, tls=(port not in (80, 8080, 8880, 2052, 2082, 2086, 2095)), source=source)
            total = len(targets)
            self.snapshot.counts["targets"] = total
            if family == 6:
                # Preflight with a few actual sampled /48 targets on the selected port.
                # A failed preflight is only a warning: scanning continues so partial hits can still be found.
                probe_hosts = [t.ip for t in targets[:4]]
                results = await probe_ipv6_targets(probe_hosts, port, timeout_s=2.5)
                if results and not any(r["ok"] for r in results):
                    local = local_ipv6_addresses()
                    local_desc = (f"本机有 IPv6 地址（{', '.join(local[:2])}）" if local else "本机无公网 IPv6 地址")
                    await self._log(f"IPv6 预检：{local_desc}，{len(results)} 个抽样目标连接均失败，继续尝试完整扫描。", "warning")
                    await self._emit("diagnostic", [{
                        "severity": "warning", "title": "IPv6 抽样目标暂不可达",
                        "advice": f"{local_desc}；{len(results)} 个抽样目标超时，可能本地网络 IPv6 出站受限或目标不可达。",
                        "actions": "若最终命中为 0，请检查路由器/运营商 IPv6 设置，或改用 IPv4 扫描",
                    }])
            await self._state(TaskState.SCANNING.value, f"扫描 {total} 个目标")
            await self._log(f"开始扫描 {total} 个 IPv{family} 目标（端口 {port}，模式 {mode}，并发 {threads}，延迟阈值 {delay_ms or '不限'} ms）")

            async def handle(idx: int):
                t = targets[idx]
                sample, meta = await probe_target(t.ip, t.ip, t.port, mode, trace_host, trace_path,
                                                  delay_ms, 3.0, self.cancel_event.is_set)
                self._all_samples.append(sample)
                if not sample.ok:
                    self.snapshot.counts["failures"] += 1
                    if meta.get("error_detail"):
                        await self._log(f"探测失败 {t.ip}:{t.port}（{sample.error_code}）：{meta['error_detail']}", "debug")
                    return
                country, city, region = self.geo.lookup(sample.colo)
                rec = EndpointRecord(
                    id=t.ip, ip=t.ip, port=t.port, mode=mode, colo=sample.colo,
                    country_zh=country, city_zh=city, region_zh=region,
                    samples=[sample], min_latency_ms=sample.latency_ms,
                    avg_latency_ms=sample.latency_ms, max_latency_ms=sample.latency_ms,
                    loss_rate=0.0, source_batch=self.snapshot.task_id,
                    tls_version=meta.get("tls_version", ""), http_version=meta.get("http_version", ""),
                )
                self.snapshot.counts["hits"] += 1
                self.store.append_stage("scan", [rec])
                await self._queue_result(rec)

            await self._bounded(total, threads, handle)
            await self._flush_results()
            records = self.store.get_stage("scan")
            if self.cancel_event.is_set():
                return
            await self._state(TaskState.AGGREGATING.value, "汇总数据中心")
            dcs = aggregate_datacenters(records)
            await self._emit("dc_summary", [d.to_dict() for d in dcs])
            await self._log(f"扫描完成，命中 {len(records)} 个 IP，覆盖 {len(dcs)} 个数据中心")
            failure_summary = classify_failures(self._all_samples)
            if failure_summary["failures"]:
                detail = "，".join(f"{x['label']} {x['count']} 次" for x in failure_summary["breakdown"])
                await self._log(f"失败原因统计：{detail}")
            proxy_detected = bool(
                self.env.get("proxy_env") or self.env.get("system_proxy", {}).get("enabled")
                or self.env.get("local_proxies")
            )
            advice = build_advice(len(records), total, failure_summary, proxy_detected,
                                  sum(1 for s in self.speed_statuses if s["available"]),
                                  ipv6_ok=self.env.get("ipv6_available"))
            if advice:
                await self._emit("diagnostic", advice)

        return await self._start(TaskKind.OFFICIAL, runner, initial_counts={"targets": count})

    async def select_datacenter(self, params: dict | None = None) -> str:
        p = params or {}
        cfg = self.config.data
        colos_raw = p.get("colos") or ([p["colo"]] if p.get("colo") else ["ALL"])
        colos = {str(c).upper().strip() for c in colos_raw if str(c).upper().strip()}
        if not colos or "ALL" in colos:
            colos = {"ALL"}
        label = "ALL" if colos == {"ALL"} else ",".join(sorted(colos))
        port = int(p.get("port", cfg["general"]["port"]))
        mode = str(p.get("scan_mode", cfg["general"]["scan_mode"]))
        delay_ms = int(p.get("delay_ms", cfg["general"]["delay_ms"]))
        source = self.store.get_stage("scan") or self.store.get_stage("nsb") or self.store.get_stage("detail")
        if "ALL" in colos:
            new_targets = list(source)
        else:
            new_targets = [r for r in source if (r.colo or "").upper() in colos]
        if not new_targets:
            raise ValueError("所选数据中心没有可测试的 IP")
        # Accumulate: keep previously tested data centers, merge new ones, dedupe by ip:port.
        previous = self.store.get_stage("detail")
        by_key = {f"{r.ip}|{r.port}": r for r in previous}
        for t in new_targets:
            by_key[f"{t.ip}|{t.port}"] = t
        targets = list(by_key.values())
        self.store.set_stage("detail", targets)
        total = len(new_targets)
        attempts = 3 if mode == "httping" else 10
        self.snapshot.counts = {"targets": total, "hits": 0, "speeded": 0, "qualified": 0, "failures": 0}

        async def runner():
            await self._emit("stage_reset", {"records": [r.to_dict() for r in targets]})
            await self._state(TaskState.DETAILED.value, f"详细测试 {label} · {total} 个 IP（累计 {len(targets)} 个）")
            await self._log(f"开始详细测试：{label}，本次 {total} 个 IP，累计 {len(targets)} 个，每 IP {attempts} 次探测")
            async def handle(idx: int):
                rec = new_targets[idx]
                sample, meta = await multi_probe(
                    rec.id, rec.ip, rec.port, mode, cfg["speed"]["trace_host"], cfg["speed"]["trace_path"],
                    attempts, delay_ms, 3.0, self.cancel_event.is_set, colo_hint=rec.colo,
                )
                self._all_samples.append(sample)
                if not sample.ok:
                    self.snapshot.counts["failures"] += 1
                    return
                rec.min_latency_ms = meta["min"]
                rec.max_latency_ms = meta["max"]
                rec.avg_latency_ms = meta["avg"]
                rec.loss_rate = meta["loss"]
                rec.colo = sample.colo or rec.colo
                if meta.get("tls_version"):
                    rec.tls_version = meta["tls_version"]
                if meta.get("http_version"):
                    rec.http_version = meta["http_version"]
                self.snapshot.counts["hits"] += 1
                await self._queue_result(rec)

            await self._bounded(total, 50, handle)
            await self._flush_results()
            from .results import filter_and_sort
            ordered = filter_and_sort(self.store.get_stage("detail"), ViewSpec(sort_by="loss_rate"))
            await self._emit("test_complete", [r.to_dict() for r in ordered])
            failure_summary = classify_failures(self._all_samples)
            if failure_summary["failures"]:
                detail = "，".join(f"{x['label']} {x['count']} 次" for x in failure_summary["breakdown"])
                await self._log(f"详细测试失败原因统计：{detail}", "debug")
            await self._log(f"详细测试完成，有效 {len(ordered)} 个 IP")

        return await self._start(TaskKind.DC_TEST, runner, f"准备测试 {label}", initial_counts={"targets": total})

    # ---------------- speed test ----------------

    async def _execute_speed(self, p: dict) -> None:
        cfg = self.config.data
        explicit_ip = str(p.get("ip") or "").strip()
        count = int(p.get("count", cfg["speed"]["count"]))
        duration_s = float(p.get("duration_s", cfg["speed"]["duration_s"]))
        speed_min = float(p.get("speed_min_mbps", cfg["speed"]["speed_min_mbps"]))
        port = int(p.get("port", cfg["general"]["port"]))
        has_explicit_port = p.get("port") not in (None, "")
        skip_tested = bool(p.get("skip_tested", False))
        source = self._resolve_speed_source(str(p.get("url") or ""))
        if source is None:
            raise ValueError("测速地址无效")
        from .results import filter_and_sort
        keys = p.get("ips") or p.get("keys") or []
        if explicit_ip:
            matched = [r for r in self.store.all_records()
                       if r.ip == explicit_ip and (not has_explicit_port or r.port == port)]
            candidates = matched or [
                EndpointRecord(id=explicit_ip, ip=explicit_ip, port=port,
                               mode=cfg["general"]["scan_mode"], colo="UNKNOWN",
                               country_zh="未知国家", city_zh="未知城市", region_zh="未知地区")
            ]
        elif keys:
            wanted = set(str(k) for k in keys)
            candidates = [r for r in self.store.all_records() if f"{r.ip}|{r.port}" in wanted]
            # Preserve the caller's order (mixed data centers / arbitrary selection).
            by_key = {f"{r.ip}|{r.port}": r for r in candidates}
            candidates = [by_key[k] for k in keys if k in by_key]
        else:
            candidates = filter_and_sort(self.store.get_stage(self.store.current_stage),
                                         ViewSpec(sort_by="avg_latency_ms"))
            if count > 0:
                candidates = candidates[:count]
        if skip_tested:
            candidates = [r for r in candidates if not r.speed_tested]
        if not candidates:
            await self._log("没有需要测速的 IP", "warning")
            return
        target_ports = {r.port for r in candidates}
        target_port = int(p.get("target_port") or (next(iter(target_ports)) if len(target_ports) == 1 else port))
        total = len(candidates)
        self.snapshot.counts = {"targets": total, "hits": len(self.store.all_records()),
                                "speeded": 0, "qualified": 0, "failures": 0}
        concurrency = max(1, min(20, int(p.get("concurrency", 1))))
        qualified_limit = max(0, int(p.get("qualified_limit", 0)))
        await self._state(TaskState.SPEED.value, f"下载测速 {total} 个 IP")
        await self._log(f"开始测速：{total} 个 IP，测速源 {source.host}，并发 {concurrency}，单 IP 最长 {duration_s} 秒")
        sem = asyncio.Semaphore(concurrency)
        done = 0

        async def one(rec: EndpointRecord):
            nonlocal done
            async with sem:
                if self.cancel_event.is_set():
                    return
                if qualified_limit > 0 and self.snapshot.counts["qualified"] >= qualified_limit:
                    return
                # Explicit URL scheme wins; otherwise HTTP ports use plain HTTP and TLS ports keep source scheme.
                if rec.explicit_scheme == "http":
                    source_tls = False
                elif rec.explicit_scheme == "https":
                    source_tls = True
                else:
                    source_tls = resolve_tls(rec.port, source.use_tls)
                eff_source = source if source_tls == source.use_tls else dc_replace(source, use_tls=source_tls)
                speed, err = await measure_download(
                    rec.ip, rec.port if not p.get("target_port") else target_port,
                    eff_source, duration_s, cfg["speed"]["timeout_s"], self.cancel_event.is_set
                )
                rec.download_mbps = speed
                rec.speed_tested = True
                rec.speed_qualified = speed >= speed_min
                self.snapshot.counts["speeded"] += 1
                if rec.speed_qualified:
                    self.snapshot.counts["qualified"] += 1
                done += 1
                await self._emit("speed_result", {
                        "ip": rec.ip, "port": rec.port, "download_mbps": speed,
                        "qualified": rec.speed_qualified, "error": err, "index": done, "total": total,
                        "colo": rec.colo, "country_zh": rec.country_zh, "city_zh": rec.city_zh,
                    })
                await self._progress(done, total, self.snapshot.counts["hits"])

        await asyncio.gather(*(one(rec) for rec in candidates), return_exceptions=True)
        if qualified_limit > 0 and self.snapshot.counts["qualified"] >= qualified_limit:
            await self._log(f"已达到结果上限 {qualified_limit}，提前结束后续测速")
        await self._flush_results()

    async def run_speed(self, params: dict | None = None) -> str:
        p = params or {}
        kind = TaskKind.SPEED_SINGLE if str(p.get("ip") or "").strip() else TaskKind.SPEED_BATCH
        return await self._start(kind, lambda: self._execute_speed(p), "准备测速")

    # ---------------- non-standard flow ----------------

    def _build_nsb_summary(self) -> dict:
        """Group non-standard records by country (same-country data centers merged)."""
        master = list(self._nsb_master)
        buckets: dict[str, dict] = {}
        for r in master:
            country = r.country_zh if r.country_zh and r.country_zh != "未知国家" else ""
            key = ("country:" + country) if country else "unknown"
            b = buckets.setdefault(key, {
                "key": key, "country_zh": country or "未识别", "colos": set(),
                "lats": [], "records": [],
            })
            if r.colo:
                b["colos"].add(r.colo.upper())
            b["lats"].append(r.avg_latency_ms or 0.0)
            b["records"].append(r)
        groups = []
        for b in buckets.values():
            recs = b["records"]
            lats = b["lats"]
            colos = sorted(b["colos"])
            groups.append({
                "key": b["key"],
                "country_zh": b["country_zh"],
                "colos": colos,
                "colo": "/".join(colos) if colos else "—",
                "ip_count": len(recs),
                "min_latency_ms": round(min(lats), 1),
                "avg_latency_ms": round(sum(lats) / len(lats), 1),
                "tested_count": sum(1 for r in recs if r.speed_tested),
                "qualified_count": sum(1 for r in recs if r.speed_qualified),
            })
        groups.sort(key=lambda g: (g["min_latency_ms"], g["avg_latency_ms"], g["country_zh"]))
        return {"groups": groups, "total": len(master)}

    async def start_nsb(self, params: dict | None = None) -> str:
        p = params or {}
        cfg = self.config.data
        nsb = cfg["nsb"]
        fallback_port = int(p.get("fallback_port", nsb["fallback_port"]))
        tls = bool(p.get("tls", nsb["tls"]))
        mode = str(p.get("scan_mode", nsb.get("scan_mode", cfg["general"]["scan_mode"])))
        threads = max(1, min(300, int(p.get("threads", nsb["threads"]))))
        delay_ms = max(0, int(p.get("delay_ms", nsb["delay_ms"])))
        self.store.clear()
        self._nsb_master = []
        self._nsb_results = []
        self.store.current_stage = "nsb"
        self.snapshot.counts = {"targets": 0, "hits": 0, "speeded": 0, "qualified": 0, "failures": 0}

        async def runner():
            await self._emit("stage_reset", {"records": []})
            await self._emit("nsb_dc_summary", {"groups": [], "total": 0})
            content_text = str(p.get("content") or "").strip()
            targets, stats = parse_user_list(content_text, fallback_port, tls)
            if not targets:
                raise ValueError("未解析出有效的 IP 或域名，请检查输入格式")
            await self._emit("parse_stats", stats)
            await self._log(f"非标清单解析：识别 {stats['accepted']} 条，忽略 {stats['ignored']} 条，重复 {stats['duplicates']} 条")
            # 阶段 1：对全部导入目标做延迟探测，结果上限不截断输入清单。
            total = len(targets)
            self.snapshot.counts["targets"] = total
            await self._state(TaskState.SCANNING.value, f"延迟探测全部 {total} 个目标（{mode}）")
            records: list[EndpointRecord] = []
            trace_host = cfg["speed"]["trace_host"]
            trace_path = cfg["speed"]["trace_path"]

            async def handle(idx: int):
                t = targets[idx]
                # Explicit URL scheme in a CSV cell (http:// or https://) overrides the global TLS checkbox.
                target_tls = (t.scheme == "https") if getattr(t, "scheme_explicit", False) else tls
                # Non-standard targets may not be Cloudflare: HTTP status is the validity criterion,
                # colo is optional and resolved best-effort.
                sample, meta = await probe_target(
                    f"{t.ip}:{t.port}", t.ip, t.port, mode, t.hostname or trace_host, trace_path,
                    delay_ms, 3.0, self.cancel_event.is_set, require_colo=False, use_tls=target_tls,
                )
                self._all_samples.append(sample)
                if not sample.ok:
                    self.snapshot.counts["failures"] += 1
                    if meta.get("error_detail"):
                        await self._log(f"探测失败 {t.ip}:{t.port}（{sample.error_code}）：{meta['error_detail']}", "debug")
                    return
                country, city, region = self.geo.lookup(sample.colo)
                rec = EndpointRecord(
                    id=f"{t.ip}:{t.port}", ip=t.ip, port=t.port, mode=mode, colo=sample.colo,
                    country_zh=country, city_zh=city, region_zh=region,
                    samples=[sample], min_latency_ms=sample.latency_ms,
                    avg_latency_ms=sample.latency_ms, max_latency_ms=sample.latency_ms,
                    source_batch=self.snapshot.task_id, tls_version=meta.get("tls_version", ""),
                    http_version=meta.get("http_version", ""),
                    explicit_scheme=t.scheme if getattr(t, "scheme_explicit", False) else "",
                )
                records.append(rec)
                self.snapshot.counts["hits"] += 1
                self.store.append_stage("nsb", [rec])
                await self._queue_result(rec)

            await self._bounded(total, threads, handle)
            await self._flush_results()
            # 延迟阈值筛选：未达标者从后端与界面结果集中同时移除。
            self.store.set_stage("nsb", records)
            await self._emit("stage_reset", {"records": [r.to_dict() for r in records]})
            await self._log(f"延迟筛选（≤{delay_ms or '不限'} ms）：保留 {len(records)}/{total} 个，其余已剔除")
            failure_summary = classify_failures(self._all_samples)
            if failure_summary["failures"]:
                detail = "，".join(f"{x['label']} {x['count']} 次" for x in failure_summary["breakdown"])
                await self._log(f"延迟探测失败原因统计：{detail}")
            if self.cancel_event.is_set():
                self._nsb_master = list(records)
                await self._emit("nsb_dc_summary", self._build_nsb_summary())
                return
            candidates = list(records)
            # 阶段 2：链路复验（可选），剔除握手异常的候选。
            if bool(p.get("reverify", nsb["reverify"])) and candidates:
                await self._state(TaskState.VERIFYING.value, f"链路复验 {len(candidates)} 个候选")
                host = str(p.get("reverify_host") or nsb["reverify_host"] or trace_host)
                verified = []

                async def verify(rec: EndpointRecord):
                    if self.cancel_event.is_set():
                        return
                    rec_tls = ((rec.explicit_scheme == "https") if rec.explicit_scheme in ("http", "https") else tls)
                    ok, err, colo = await reverify_link(
                        rec.ip, rec.port, host, "/cdn-cgi/trace", rec_tls, 3.0,
                        self.cancel_event.is_set, require_colo=False,
                    )
                    rec.reverify_status = "passed" if ok else "failed:" + err
                    if ok:
                        if colo:
                            country, city, region = self.geo.lookup(colo)
                            rec.colo = colo
                            rec.country_zh, rec.city_zh, rec.region_zh = country, city, region
                        verified.append(rec)

                await self._bounded(len(candidates), min(50, threads), lambda i: verify(candidates[i]))
                self.store.set_stage("nsb", verified)
                await self._emit("stage_reset", {"records": [v.to_dict() for v in verified]})
                await self._log(f"链路复验完成，通过 {len(verified)}/{len(candidates)} 个")
                candidates = verified
            self._nsb_master = list(candidates)
            self.store.set_stage("nsb", candidates)
            await self._emit("nsb_dc_summary", self._build_nsb_summary())
            await self._log(f"延迟达标 IP 共 {len(candidates)} 个，可在「非标数据中心汇总」中按数据中心或国家/地区选择后测速")
            if self.cancel_event.is_set():
                return

        return await self._start(TaskKind.NSB, runner, "准备非标扫描", initial_counts={"targets": 0})

    async def nsb_speed(self, params: dict | None = None) -> str:
        """Speed-test selected non-standard records (by country group / colo / unknown / all).

        Qualified results accumulate across selections, matching the official flow where
        selecting another data center appends to the detailed result table instead of replacing it.
        """
        p = params or {}
        cfg = self.config.data
        nsb = cfg["nsb"]
        master = list(self._nsb_master) or self.store.get_stage("nsb")
        if not master:
            raise ValueError("没有可测速的非标结果，请先完成非标扫描")
        colos = {str(c).upper().strip() for c in (p.get("colos") or []) if str(c).strip()}
        countries = {str(c).strip() for c in (p.get("countries") or []) if str(c).strip()}
        all_flag = bool(p.get("all"))

        def matches(rec: EndpointRecord) -> bool:
            code = (rec.colo or "").upper().strip()
            if "__UNKNOWN__" in colos and not code:
                return True
            if code and code in colos:
                return True
            return bool(rec.country_zh and rec.country_zh not in ("未知国家",) and rec.country_zh in countries)

        selected_all = all_flag or (not colos and not countries)
        targets = list(master) if selected_all else [r for r in master if matches(r)]
        if not targets:
            raise ValueError("所选国家/数据中心没有可测速的 IP")
        speed_threads = max(1, min(20, int(p.get("speed_threads", nsb["speed_threads"]) or 1)))
        speed_min = float(p.get("speed_min_mbps", nsb["speed_min_mbps"]))
        result_limit = max(0, int(p.get("result_limit", nsb["result_limit"])))
        url = str(p.get("url") or "")
        desc = "全部达标 IP" if selected_all else (
            ("国家/地区 " + ",".join(sorted(countries)) if countries else "") +
            ("数据中心 " + ",".join(sorted(c or "未识别" for c in colos)) if colos else ""))
        target_keys = {f"{r.ip}|{r.port}" for r in targets}
        self.store.set_stage("nsb", master)

        async def runner():
            await self._state(TaskState.SPEED.value, f"非标测速 {desc} · {len(targets)} 个 IP")
            await self._log(f"开始非标测速：{desc}，共 {len(targets)} 个 IP，并发 {speed_threads}，"
                            f"速度阈值 ≥{speed_min} MB/s" + (f"，结果上限 {result_limit}" if result_limit else ""))
            # Keep previously qualified results from other selections visible while this selection runs.
            prior = [r for r in self._nsb_results if f"{r.ip}|{r.port}" not in target_keys]
            shown_keys = {f"{r.ip}|{r.port}" for r in prior}
            shown = prior + [r for r in targets if f"{r.ip}|{r.port}" not in shown_keys]
            await self._emit("stage_reset", {"records": [r.to_dict() for r in shown]})
            await self._execute_speed({
                "ips": [f"{r.ip}|{r.port}" for r in targets],
                "concurrency": speed_threads,
                "speed_min_mbps": speed_min,
                "qualified_limit": result_limit if (speed_min > 0 and result_limit > 0) else 0,
                "url": url,
            })
            if self.cancel_event.is_set():
                fresh = [r for r in targets if r.speed_tested and
                         (speed_min <= 0 or (r.download_mbps is not None and r.download_mbps >= speed_min))]
            else:
                fresh = [r for r in targets if r.speed_tested]
                if speed_min > 0:
                    fresh = [r for r in fresh if r.download_mbps is not None and r.download_mbps >= speed_min]
                if result_limit > 0:
                    fresh = fresh[:result_limit]
            # Merge: newly qualified records replace same IP:port entries; other selections stay intact.
            merged = {f"{r.ip}|{r.port}": r for r in prior}
            for r in fresh:
                merged[f"{r.ip}|{r.port}"] = r
            self._nsb_results = list(merged.values())
            self.store.set_stage("nsb", self._nsb_results)
            await self._emit("stage_reset", {"records": [r.to_dict() for r in self._nsb_results]})
            await self._emit("nsb_dc_summary", self._build_nsb_summary())
            if self.cancel_event.is_set():
                await self._log(f"非标测速已停止：已获得 {len(self._nsb_results)} 个合格结果")
            else:
                await self._log(f"非标测速完成：本次合格 {len(fresh)}/{len(targets)} 个，累计保留 {len(self._nsb_results)} 个")

        return await self._start(TaskKind.SPEED_BATCH, runner, f"非标测速 {desc}")

    async def reverify(self, params: dict | None = None) -> str:
        p = params or {}
        records = self.store.all_records()
        if not records:
            raise ValueError("没有可复验的结果")
        host = str(p.get("reverify_host") or self.config.data["nsb"]["reverify_host"])
        tls = bool(p.get("tls", self.config.data["nsb"]["tls"]))
        total = len(records)
        self.snapshot.counts = {"targets": total, "hits": 0, "speeded": 0, "qualified": 0, "failures": 0}

        async def runner():
            await self._emit("stage_reset", {"records": [r.to_dict() for r in records]})
            await self._state(TaskState.VERIFYING.value, f"复验 {total} 个候选")
            passed = []

            async def one(rec: EndpointRecord):
                if self.cancel_event.is_set():
                    return
                rec_tls = ((rec.explicit_scheme == "https") if rec.explicit_scheme in ("http", "https") else tls)
                ok, err, colo = await reverify_link(rec.ip, rec.port, host, "/cdn-cgi/trace", rec_tls, 3.0,
                                                    self.cancel_event.is_set, require_colo=False)
                rec.reverify_status = "passed" if ok else "failed:" + err
                if ok:
                    if colo:
                        country, city, region = self.geo.lookup(colo)
                        rec.colo = colo
                        rec.country_zh, rec.city_zh, rec.region_zh = country, city, region
                    passed.append(rec)
                    self.snapshot.counts["hits"] += 1

            await self._bounded(total, 40, lambda i: one(records[i]))
            self.store.set_stage("reverify", passed)
            await self._emit("result_batch", [p.to_dict() for p in passed])
            await self._log(f"复验完成，通过 {len(passed)}/{total} 个")

        return await self._start(TaskKind.REVERIFY, runner, initial_counts={"targets": total})

    # ---------------- read / export / integration ----------------

    def get_snapshot(self) -> dict:
        return self.snapshot.to_dict()

    def get_results(self, view_spec: dict | None = None, stage: str | None = None) -> list[dict]:
        spec = ViewSpec.from_dict(view_spec)
        return [r.to_dict() for r in self.store.view(spec, stage)]

    def export_results(self, spec_dict: dict | None = None, default_dir: Path | None = None) -> dict:
        spec = ExportSpec.from_dict(spec_dict)
        if not spec.view_spec.filters and not spec.view_spec.sort_by:
            spec.view_spec = ViewSpec(sort_by="loss_rate")
        records = self.store.view(spec.view_spec, keys=spec.keys)
        return save_export(records, spec, spec.save_path, default_dir)

    # ---------------- speed source management ----------------

    async def verify_speed_source(self, url: str) -> tuple[bool, str]:
        raw = (url or "").strip()
        if not raw:
            return False, "测速地址不能为空"
        parsed = parse_speed_url(raw, tls_hint=None)
        if parsed is None:
            return False, "地址格式无效，请输入 http/https 地址或 host/path"
        if parsed.url.lower() != "auto" and parsed.url in self.config.data["speed"]["sources"]:
            return False, "该测速地址已在列表中"
        ok = await check_source_availability(parsed, timeout_s=5.0)
        return (True, f"验证通过：{parsed.label}（{parsed.host}）") if ok else (False, "地址不可用，未添加")

    async def add_speed_source(self, url: str) -> tuple[bool, str]:
        raw = (url or "").strip()
        if not raw or raw.lower() == "auto":
            return False, "请输入有效的自定义测速地址"
        ok, msg = await self.verify_speed_source(raw)
        if not ok:
            return False, msg
        sources = list(self.config.data["speed"]["sources"])
        if raw not in sources:
            sources.append(raw)
            self.config.update({"speed": {"sources": sources}})
        await self.refresh_speed_sources()
        return True, f"已添加并验证可用：{raw}"

    async def remove_speed_source(self, url: str) -> tuple[bool, str]:
        raw = (url or "").strip()
        sources = list(self.config.data["speed"]["sources"])
        if raw not in sources:
            return False, "该地址不在列表中"
        if len(sources) <= 1:
            return False, "至少保留一个测速地址"
        sources.remove(raw)
        patch = {"speed": {"sources": sources}}
        if self.config.data["speed"].get("url") == raw:
            patch["speed"]["url"] = "auto"
        self.config.update(patch)
        await self.refresh_speed_sources()
        return True, "已删除测速地址：" + raw

    async def diagnostics(self) -> dict:
        env = detect_environment()
        self.env = env
        await self.refresh_speed_sources()
        direct = await direct_connectivity_test()
        failures = classify_failures(self._all_samples)
        hits = len(self.store.all_records())
        scanned = int(self.snapshot.counts.get("targets", 0) or 0)
        proxy_detected = bool(
            env.get("proxy_env") or env.get("system_proxy", {}).get("enabled") or env.get("local_proxies")
        )
        available_sources = sum(1 for s in self.speed_statuses if s["available"])
        advice = build_advice(
            hits, scanned, failures, proxy_detected, available_sources,
            direct_ok=bool(direct["ipv4"]["ok"] or direct["ipv6"]["ok"]),
            ipv6_ok=bool(env.get("ipv6_available")),
        )
        try:
            builtin = {
                "ipv4_cidrs": len(load_builtin_cidrs(self.data_dir, 4)),
                "ipv6_cidrs": len(load_builtin_cidrs(self.data_dir, 6)),
                "locations": len(self.geo.locations),
            }
        except Exception:
            builtin = {"ipv4_cidrs": 0, "ipv6_cidrs": 0, "locations": 0}
        last_task = {
            "state": self.snapshot.state,
            "kind": self.snapshot.kind,
            "targets": scanned,
            "hits": hits,
        }
        return {
            "env": env,
            "direct": direct,
            "data": builtin,
            "last_task": last_task,
            "speed_status": self.speed_statuses,
            "advice": advice,
            "failures": failures,
        }
