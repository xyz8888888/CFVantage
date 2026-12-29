"""Unit and integration tests for CFVantage core engine and RPC bridge."""
from __future__ import annotations

import asyncio
import ipaddress
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.config import ConfigManager, DEFAULT_CONFIG, validate_config
from core.geo import GeoIndex, aggregate_datacenters
from core.ip_source import (layered_sample, load_builtin_cidrs, parse_user_list,
                            refine_sampling_cidrs, targets_from_cidrs)
from core.models import EndpointRecord, ExportSpec, ViewSpec, ProbeSample
from core.results import ResultStore, build_export_text, encode_export, filter_and_sort, save_export
from core.speed import parse_speed_url, pick_auto_source
from core.diagnostics import build_advice, classify_failures
from core.orchestrator import Orchestrator
from core.storage import Storage
from core.bridge import Bridge
from aiohttp.test_utils import TestClient, TestServer


def make_record(ip="1.2.3.4", **kwargs) -> EndpointRecord:
    base = dict(id=ip, ip=ip, port=443, mode="tcping", colo="HKG",
                country_zh="中国香港", city_zh="香港", region_zh="中国香港",
                min_latency_ms=40.0, avg_latency_ms=50.0, max_latency_ms=60.0,
                loss_rate=0.0)
    base.update(kwargs)
    return EndpointRecord(**base)


class TestConfig(unittest.TestCase):
    def test_defaults_and_validation(self):
        with tempfile.TemporaryDirectory() as d:
            cm = ConfigManager(Path(d))
            cfg = cm.load()
            self.assertEqual(cfg["version"], 4)
            self.assertEqual(cfg["nsb"]["threads"], 100)
            self.assertEqual(cfg["nsb"]["delay_ms"], 500)
            self.assertEqual(cfg["nsb"]["result_limit"], 1000)
            self.assertEqual(cfg["nsb"]["speed_min_mbps"], 1.0)
            self.assertEqual(cfg["official"]["port"], 443)
            self.assertEqual(cfg["official"]["scan_mode"], "httping")
            self.assertEqual(cfg["official"]["detail_mode"], "httping")
            self.assertEqual(cfg["nsb"]["scan_mode"], "httping")
            self.assertEqual(cfg["ui"]["skin"], "dark")
            self.assertNotIn("proxy", cfg)
            self.assertNotIn("integration", cfg)
            self.assertNotIn("schedule", cfg)
            self.assertNotIn("cf.090227.xyz", " ".join(cfg["speed"]["sources"]))
            self.assertEqual(len(cfg["speed"]["sources"]), 4)
            self.assertEqual(cm.recovery_note, "")
            patched = cm.update({"official": {"threads": 9999, "scan_mode": "invalid"}})
            self.assertEqual(patched["official"]["threads"], 300)
            self.assertEqual(patched["official"]["scan_mode"], "httping")

    def test_corruption_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text("{broken json", encoding="utf-8")
            cm = ConfigManager(Path(d))
            cm.load()
            self.assertEqual(cm.data["official"]["port"], 443)
            self.assertTrue(cm.backup_path.exists())
            self.assertIn("损坏", cm.recovery_note)

    def test_migration_removes_legacy_sections(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text(json.dumps({"version": 0, "official": {"port": 8443},
                                     "integration": {"github": {"token": "x"}},
                                     "schedule": {"enabled": True}}), encoding="utf-8")
            cm = ConfigManager(Path(d))
            cfg = cm.load()
            self.assertEqual(cfg["official"]["port"], 8443)
            self.assertNotIn("integration", cfg)
            self.assertNotIn("schedule", cfg)
            self.assertNotIn("cf.090227.xyz", " ".join(cfg["speed"]["sources"]))
            self.assertIn("speed.cloudflare.com/__down?bytes=50000000", cfg["speed"]["sources"])
            self.assertTrue(cm.backup_path.exists())

    def test_legacy_default_port_migrated_to_443(self):
        cfg = validate_config({"version": 1, "general": {"port": 2053}, "official": {"port": 2053}})
        self.assertEqual(cfg["general"]["port"], 443)
        self.assertEqual(cfg["official"]["port"], 443)
        custom = validate_config({"version": 2, "official": {"port": 8443}})
        self.assertEqual(custom["official"]["port"], 8443)

    def test_v3_nsb_defaults_migrated_but_custom_preserved(self):
        migrated = validate_config({"version": 3, "nsb": {
            "threads": 50, "delay_ms": 0, "result_limit": 2000, "speed_min_mbps": 0.0}})
        self.assertEqual(migrated["nsb"]["threads"], 100)
        self.assertEqual(migrated["nsb"]["delay_ms"], 500)
        self.assertEqual(migrated["nsb"]["result_limit"], 1000)
        self.assertEqual(migrated["nsb"]["speed_min_mbps"], 1.0)
        custom = validate_config({"version": 3, "nsb": {
            "threads": 30, "delay_ms": 120, "result_limit": 500, "speed_min_mbps": 2.5}})
        self.assertEqual(custom["nsb"]["threads"], 30)
        self.assertEqual(custom["nsb"]["delay_ms"], 120)
        self.assertEqual(custom["nsb"]["result_limit"], 500)
        self.assertEqual(custom["nsb"]["speed_min_mbps"], 2.5)
        # Explicit v4 values stay untouched.
        v4 = validate_config({"version": 4, "nsb": {"threads": 50, "delay_ms": 0}})
        self.assertEqual(v4["nsb"]["threads"], 50)
        self.assertEqual(v4["nsb"]["delay_ms"], 0)

    def test_v2_config_migrates_skin_and_http_default(self):
        cfg = validate_config({"version": 2, "ui": {"skin": "default"},
                               "general": {"scan_mode": "tcping"},
                               "official": {"scan_mode": "tcping"},
                               "nsb": {"scan_mode": "tcping"}})
        self.assertEqual(cfg["ui"]["skin"], "dark")
        self.assertEqual(cfg["official"]["scan_mode"], "httping")
        self.assertEqual(cfg["official"]["detail_mode"], "httping")
        self.assertEqual(cfg["general"]["scan_mode"], "httping")
        self.assertEqual(cfg["nsb"]["scan_mode"], "httping")
        # Explicit v3 choice is preserved.
        keep = validate_config({"version": 3, "ui": {"skin": "emerald"}, "official": {"scan_mode": "tcping"}})
        self.assertEqual(keep["ui"]["skin"], "emerald")
        self.assertEqual(keep["official"]["scan_mode"], "tcping")


class TestIPSource(unittest.TestCase):
    def test_builtin_cidrs_valid(self):
        v4 = load_builtin_cidrs(ROOT / "data", 4)
        v6 = load_builtin_cidrs(ROOT / "data", 6)
        self.assertGreater(len(v4), 5000)  # expanded offline fallback (/24 list)
        self.assertGreater(len(v6), 500)   # routed /48 list
        for fam, cidrs in ((4, v4), (6, v6)):
            for c in cidrs[:50]:
                net = ipaddress.ip_network(c, strict=False)
                self.assertEqual(net.version, fam)
            for c in cidrs:
                self.assertEqual(ipaddress.ip_network(c, strict=False).version, fam)

    def test_layered_sample_v4(self):
        cidrs = load_builtin_cidrs(ROOT / "data", 4)
        ips = layered_sample(cidrs, 4, 500)
        self.assertEqual(len(ips), 500)
        self.assertEqual(len(set(ips)), 500)
        for ip in ips:
            self.assertEqual(ipaddress.ip_address(ip).version, 4)

    def test_layered_sample_v6(self):
        cidrs = load_builtin_cidrs(ROOT / "data", 6)
        ips = layered_sample(cidrs, 6, 120)
        self.assertEqual(len(ips), 120)
        self.assertEqual(len(set(ips)), 120)
        for ip in ips:
            self.assertEqual(ipaddress.ip_address(ip).version, 6)

    def test_refine_sampling_cidrs_ipv6_drops_supernets(self):
        """IPv6 sampling must use routed /48 subnets, not broad /32 prefixes whose random host bits are unrouted."""
        refined = refine_sampling_cidrs(["2606:4700::/32", "2803:f800::/32"], 6,
                                        ["2606:4700:3000::/48", "2400:cb00:2049::/48"])
        self.assertEqual(set(refined), {"2606:4700:3000::/48", "2400:cb00:2049::/48"})
        builtin = load_builtin_cidrs(ROOT / "data", 6)
        self.assertTrue(all(ipaddress.ip_network(c).prefixlen >= 48 for c in builtin))
        self.assertGreater(len(builtin), 100)

    def test_layered_sample_v6_small_count_terminates(self):
        """Regression: IPv6 sampling used to loop forever when count < number of CIDRs."""
        cidrs = load_builtin_cidrs(ROOT / "data", 6)
        import random
        ips = layered_sample(cidrs, 6, 3, random.Random(1))
        self.assertEqual(len(ips), 3)
        self.assertEqual(len(set(ips)), 3)

    def test_probe_tls_resolution_for_http_ports(self):
        from core.probe import resolve_tls
        self.assertFalse(resolve_tls(2086, True))
        self.assertFalse(resolve_tls(2082, None))
        self.assertFalse(resolve_tls(8080, True))
        self.assertTrue(resolve_tls(443, None))
        self.assertTrue(resolve_tls(8443, True))
        self.assertFalse(resolve_tls(8443, False))

    def test_parse_user_list(self):
        text = """# comment
1.2.3.4 443
5.6.7.8:8443
[2606:4700::1111]:2053
example.com
1.2.3.4 443
invalid_line
"""
        targets, stats = parse_user_list(text, 443, True)
        self.assertEqual(stats["accepted"], 4)
        self.assertEqual(stats["duplicates"], 1)
        self.assertEqual(stats["ignored"], 1)
        self.assertEqual(targets[0].port, 443)
        self.assertEqual(targets[1].port, 8443)
        self.assertEqual(targets[2].ip, "2606:4700::1111")
        self.assertEqual(targets[2].port, 2053)
        self.assertEqual(targets[3].hostname, "example.com")
        self.assertEqual(targets[0].hostname, "")  # IPv4 must not be used as TLS SNI
        self.assertEqual(targets[2].hostname, "")  # IPv6 must not be used as TLS SNI

    def test_parse_csv_auto_formats(self):
        """Heterogeneous CSV: host/ip/port with https:// URLs + plain endpoints, Chinese headers, exported CSV."""
        text = ("host,ip,port\n"
                "https://111.252.183.137:9443,111.252.183.137,9443\n"
                "61.223.241.16:18246,61.223.241.16,18246\n"
                "https://tw01.efan.men:55554,tw01.efan.men,55554\n")
        targets, stats = parse_user_list(text, 443, True)
        self.assertEqual(stats["accepted"], 3)
        self.assertEqual(stats["ignored"], 0)
        self.assertEqual(stats["duplicates"], 0)
        self.assertIn("CSV", stats["detected"])
        self.assertEqual((targets[0].ip, targets[0].port, targets[0].scheme, targets[0].scheme_explicit),
                         ("111.252.183.137", 9443, "https", True))
        self.assertEqual((targets[1].ip, targets[1].port, targets[1].scheme_explicit),
                         ("61.223.241.16", 18246, False))
        self.assertEqual((targets[2].ip, targets[2].port, targets[2].hostname),
                         ("tw01.efan.men", 55554, "tw01.efan.men"))

        cn = "地址,端口,协议\n1.2.3.4,8443,https\n5.6.7.8,8080,http\n"
        t2, s2 = parse_user_list(cn, 443, True)
        self.assertEqual(s2["accepted"], 2)
        self.assertEqual([(x.ip, x.port, x.scheme_explicit) for x in t2],
                         [("1.2.3.4", 8443, True), ("5.6.7.8", 8080, True)])

        exported = "排名,IP地址,端口,国家/地区\n1,104.18.37.153,443,新加坡\n2,104.18.37.154,8443,新加坡\n"
        t3, s3 = parse_user_list(exported, 443, True)
        self.assertEqual(s3["accepted"], 2)
        self.assertEqual([(x.ip, x.port) for x in t3], [("104.18.37.153", 443), ("104.18.37.154", 8443)])

        single = "url\nhttps://1.2.3.4:9443\nhttp://5.6.7.8:8080/path\n"
        t4, s4 = parse_user_list(single, 443, True)
        self.assertEqual(s4["accepted"], 2)
        self.assertEqual(s4["ignored"], 0)
        self.assertEqual([(x.scheme, x.scheme_explicit) for x in t4], [("https", True), ("http", True)])

    def test_parse_user_list_bom_and_comments(self):
        text = "\ufeff# header\n1.2.3.4 443 # comment\n1.2.3.5:8443\n1.2.3.4:443\n"
        targets, stats = parse_user_list(text, 443, True)
        self.assertEqual(stats["accepted"], 2)
        self.assertEqual(stats["duplicates"], 1)
        self.assertEqual(targets[0].port, 443)
        self.assertEqual(targets[1].port, 8443)

    def test_targets_from_cidrs(self):
        cidrs = load_builtin_cidrs(ROOT / "data", 4)
        targets = targets_from_cidrs(cidrs, 4, 30, 443, True, seed=42)
        self.assertEqual(len(targets), 30)
        self.assertTrue(all(t.port == 443 and t.scheme == "https" for t in targets))


class TestGeoAndResults(unittest.TestCase):
    def test_geo(self):
        geo = GeoIndex(ROOT / "data")
        self.assertEqual(geo.lookup("hkg")[1], "香港")
        self.assertEqual(geo.lookup("LYS")[0], "法国")
        self.assertEqual(geo.lookup("LYS")[1], "里昂")
        self.assertEqual(geo.lookup("ZZZ")[1], "未知城市")
        records = [make_record("1.1.1.1", colo="HKG", avg_latency_ms=30),
                   make_record("1.1.1.2", colo="HKG", avg_latency_ms=60),
                   make_record("1.1.1.3", colo="NRT", avg_latency_ms=90)]
        dcs = aggregate_datacenters(records)
        self.assertEqual(len(dcs), 2)
        self.assertEqual(dcs[0].colo, "HKG")
        self.assertEqual(dcs[0].min_latency_ms, 30)
        unknown = aggregate_datacenters([make_record("1.1.1.9", colo="UNKNOWN"),
                                         make_record("1.1.1.10", colo="")])
        self.assertEqual(unknown, [])

    def test_filter_sort_csv(self):
        records = [
            make_record("1.1.1.1", avg_latency_ms=40, loss_rate=0.0, download_mbps=25.0, speed_tested=True, speed_qualified=True),
            make_record("1.1.1.2", avg_latency_ms=120, loss_rate=0.2, download_mbps=3.0, speed_tested=True, speed_qualified=False),
            make_record("2606:4700::1", avg_latency_ms=200, loss_rate=0.0, download_mbps=None),
        ]
        view = ViewSpec.from_dict({"filters": {"latency_max_ms": 150, "ip_family": "4"},
                                   "sort_by": "loss_rate", "sort_desc": False})
        out = filter_and_sort(records, view)
        self.assertEqual([r.ip for r in out], ["1.1.1.1", "1.1.1.2"])
        csv_text, fn = build_export_text(out, ExportSpec(format="csv", encoding="utf8bom", view_spec=view))
        self.assertEqual(fn, "cfvantage_results.csv")
        self.assertIn("平均延迟(ms)", csv_text)
        self.assertNotIn("最小延迟", csv_text)
        self.assertNotIn("最大延迟", csv_text)
        self.assertEqual(encode_export(csv_text, "utf8bom")[:3], b"\xef\xbb\xbf")

    def test_txt_selected_fields_exact_format(self):
        rec = make_record("104.18.37.153", port=443, country_zh="新加坡", city_zh="新加坡",
                          download_mbps=20.47, speed_tested=True, avg_latency_ms=70)
        spec = ExportSpec(format="txt", fields=["rank", "ip", "port", "country_zh", "download_mbps"])
        out, fn = build_export_text([rec], spec)
        self.assertEqual(fn, "cfvantage_results.txt")
        self.assertEqual(out.strip(), "104.18.37.153:443#新加坡01-20.47MB/s")

    def test_txt_other_field_selection(self):
        rec = make_record("104.18.37.153", port=8443, country_zh="新加坡", avg_latency_ms=80, loss_rate=0.1)
        spec = ExportSpec(format="txt", fields=["ip", "port", "col", "avg_latency_ms", "loss_rate_pct"])
        out, _ = build_export_text([rec], spec)
        self.assertEqual(out.strip(), "104.18.37.153:8443-80ms-10%")

    def test_csv_injection_guard(self):
        rec = make_record("=cmd|'/C calc'!A0")
        text, _ = build_export_text([rec], ExportSpec(format="csv", encoding="utf8"))
        self.assertIn("'=cmd", text)

    def test_save_export_to_custom_and_root(self):
        rec = make_record("104.18.37.153", port=443, country_zh="新加坡", download_mbps=20.47)
        spec = ExportSpec(format="txt", fields=["rank", "ip", "port", "country_zh", "download_mbps"])
        with tempfile.TemporaryDirectory() as d:
            custom = Path(d) / "out" / "my_results.txt"
            info = save_export([rec], spec, str(custom))
            self.assertEqual(Path(info["path"]), custom)
            self.assertEqual(custom.read_text(encoding="utf-8-sig").strip(), "104.18.37.153:443#新加坡01-20.47MB/s")
            info2 = save_export([rec], spec, "", default_dir=Path(d))
            self.assertTrue(Path(info2["path"]).exists())
            self.assertEqual(Path(info2["path"]).parent, Path(d))

    def test_result_store(self):
        store = ResultStore(100)
        store.append_stage("scan", [make_record("1.1.1.1"), make_record("1.1.1.1")])
        self.assertEqual(len(store.all_records()), 1)


class TestSpeedAndDiagnostics(unittest.TestCase):
    def test_parse_speed_url(self):
        s = parse_speed_url("speed.cloudflare.com/__down?bytes=99999999")
        self.assertEqual(s.host, "speed.cloudflare.com")
        self.assertEqual(s.port, 443)
        self.assertTrue(s.use_tls)
        self.assertEqual(s.label, "Cloudflare 官方")
        self.assertEqual(parse_speed_url("speed.okl.abrdns.com").label, "备用测速源 (100MB)")
        s2 = parse_speed_url("http://1.2.3.4:8080/file.bin")
        self.assertEqual(s2.port, 8080)
        self.assertFalse(s2.use_tls)

    def test_pick_auto_source(self):
        statuses = [{"url": "a", "available": False}, {"url": "b", "available": True}]
        self.assertEqual(pick_auto_source(statuses, "fallback"), "b")
        self.assertEqual(pick_auto_source([{"url": "a", "available": False}], "fallback"), "fallback")

    def test_environment_detects_system_and_local_proxy(self):
        from core.diagnostics import detect_environment, detect_local_proxy_ports, _windows_system_proxy
        env = detect_environment()
        self.assertIn("system_proxy", env)
        self.assertIn("local_proxies", env)
        self.assertIn("ipv6_available", env)
        self.assertIsInstance(detect_local_proxy_ports(), list)
        sp = _windows_system_proxy()
        self.assertIn("enabled", sp)
        self.assertIn("server", sp)

    def test_diagnostics_advice(self):
        samples = [ProbeSample("1", "tcping", ok=False, error_code="connect_failed") for _ in range(60)]
        summary = classify_failures(samples)
        self.assertEqual(summary["failures"], 60)
        advice = build_advice(0, 60, summary, True, 0)
        titles = [a["title"] for a in advice]
        self.assertIn("未发现可用 IP", titles)
        self.assertIn("测速源均不可用", titles)
        self.assertIn("检测到本机代理设置（扫描仍为直连）", titles)


class TestOrchestratorAndBridge(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.config = ConfigManager(base)
        self.config.load()
        self.storage = Storage(base)
        self.orch = Orchestrator(ROOT / "data", base / "cache", self.config, self.storage)
        self.bridge = Bridge(self.orch, ROOT / "ui", default_export_dir=base)
        self.server = TestServer(self.bridge.app)
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.storage.close()
        self.tmp.cleanup()

    async def test_rpc_bootstrap_and_config(self):
        resp = await self.client.get("/?token=" + self.bridge.token)
        self.assertEqual(resp.status, 200)
        self.assertIn("CFVantage 优选工作台", await resp.text())
        resp403 = await self.client.get("/")
        self.assertEqual(resp403.status, 403)

        async with self.client.ws_connect("/ws?token=" + self.bridge.token) as ws:
            boot = await ws.receive_json()
            self.assertEqual(boot["type"], "bootstrap")
            self.assertNotIn("integration", boot["data"]["config"])
            await ws.send_json({"id": 1, "command": "get_config"})
            msg = await ws.receive_json()
            self.assertTrue(msg["ok"])
            self.assertEqual(msg["result"]["official"]["port"], 443)
            await ws.send_json({"id": 2, "command": "update_config", "params": {"official": {"threads": 42}}})
            msg2 = await ws.receive_json()
            self.assertTrue(msg2["ok"])
            self.assertEqual(msg2["result"]["official"]["threads"], 42)
            await ws.send_json({"id": 3, "command": "unknown_cmd"})
            msg3 = await ws.receive_json()
            self.assertFalse(msg3["ok"])
            for removed in ("upload_github", "upload_subscription", "install_schedule",
                            "uninstall_schedule", "get_history", "get_history_results",
                            "test_proxy", "detect_local_proxies"):
                await ws.send_json({"id": 90, "command": removed})
                self.assertFalse((await ws.receive_json())["ok"])

    async def test_cancel_state_machine(self):
        async def dummy():
            await asyncio.sleep(10)
        tid = await self.orch._start("official", dummy)
        self.assertTrue(self.orch.cancel())
        await asyncio.wait_for(self.orch.current_task, timeout=3)
        self.assertEqual(self.orch.get_snapshot()["state"], "Cancelled")
        self.assertEqual(self.orch.get_snapshot()["task_id"], tid)

    async def test_export_keys_match_filtered_view(self):
        """Regression: export must return all filtered records even when UI/backend stages differ."""
        records = [make_record(f"1.1.1.{i}", avg_latency_ms=i * 10,
                               download_mbps=float(i), speed_tested=True) for i in range(1, 21)]
        self.orch.store.set_stage("scan", records)
        self.orch.store.set_stage("detail", records[:10])  # different stage than UI view
        keys = [f"1.1.1.{i}|443" for i in range(1, 21)]
        info = self.orch.export_results({
            "format": "txt",
            "fields": ["rank", "ip", "port", "country_zh", "download_mbps"],
            "keys": keys,
            "view_spec": {"filters": {"only_speed_tested": True}, "sort_by": "download_mbps", "sort_desc": True},
        }, default_dir=Path(self.tmp.name))
        lines = Path(info["path"]).read_text(encoding="utf-8-sig").strip().splitlines()
        self.assertEqual(info["count"], 20)
        self.assertEqual(len(lines), 20)
        self.assertTrue(lines[0].startswith("1.1.1.20:443#"))
        self.assertTrue(lines[-1].startswith("1.1.1.1:443#"))

    async def test_batch_speed_all_selected_ips(self):
        """Regression: batch speed with explicit ips must measure every selected IP, not just 10."""
        from core import orchestrator as orch_mod
        records = [make_record(f"1.2.3.{i}", colo="SIN" if i <= 12 else "AMS") for i in range(1, 16)]
        self.orch.store.set_stage("detail", records)
        called = []

        async def fake_measure(ip, port, source, duration_s, timeout_s, canceled=None):
            called.append(ip)
            return 12.34, ""

        orig = orch_mod.measure_download
        orch_mod.measure_download = fake_measure
        try:
            await self.orch.run_speed({"ips": [f"1.2.3.{i}|443" for i in range(1, 16)]})
            await asyncio.wait_for(self.orch.current_task, timeout=10)
        finally:
            orch_mod.measure_download = orig
        self.assertEqual(len(called), 15)
        self.assertEqual(self.orch.get_snapshot()["counts"]["speeded"], 15)
        self.assertTrue(all(r.speed_tested for r in self.orch.store.get_stage("detail")))

    async def test_select_datacenter_accumulates(self):
        from core import orchestrator as orch_mod
        records = [make_record("1.1.1.1", colo="SIN"), make_record("1.1.1.2", colo="SIN"),
                   make_record("2.2.2.1", colo="LAX"), make_record("3.3.3.1", colo="FRA")]
        self.orch.store.set_stage("scan", records)
        async def fake_multi(*args, **kwargs):
            return ProbeSample("x", "tcping", ok=True, latency_ms=50.0), {"min": 50.0, "max": 50.0, "avg": 50.0, "loss": 0.0}
        orig = orch_mod.multi_probe
        orch_mod.multi_probe = fake_multi
        try:
            await self.orch.select_datacenter({"colos": ["SIN"]})
            await asyncio.wait_for(self.orch.current_task, timeout=10)
            self.assertEqual(len(self.orch.store.get_stage("detail")), 2)
            await self.orch.select_datacenter({"colos": ["LAX"]})
            await asyncio.wait_for(self.orch.current_task, timeout=10)
            self.assertEqual(len(self.orch.store.get_stage("detail")), 3)
            await self.orch.select_datacenter({"colos": ["SIN", "FRA"]})
            await asyncio.wait_for(self.orch.current_task, timeout=10)
            self.assertEqual(len(self.orch.store.get_stage("detail")), 4)
        finally:
            orch_mod.multi_probe = orig

    async def test_nsb_http_mode_thresholds_and_speed_filter(self):
        """HTTPing NSB: delay filter -> summary -> manual speed -> speed filter."""
        from core import orchestrator as orch_mod
        async def fake_target(*args, **kwargs):
            return ProbeSample("t", "httping", ok=True, latency_ms=60.0, ttfb_ms=60.0, colo="SIN"), {}
        async def fake_reverify(*args, **kwargs):
            return True, "", "SIN"
        speeds = iter([1.0, 5.0, 8.0])
        async def fake_measure(*args, **kwargs):
            return next(speeds, 20.0), ""
        orig = (orch_mod.probe_target, orch_mod.reverify_link, orch_mod.measure_download)
        orch_mod.probe_target, orch_mod.reverify_link, orch_mod.measure_download = fake_target, fake_reverify, fake_measure
        try:
            await self.orch.start_nsb({
                "content": "1.1.1.1 443\n1.1.1.2 443\n1.1.1.3 443\n",
                "scan_mode": "httping", "delay_ms": 100, "reverify": True,
            })
            await asyncio.wait_for(self.orch.current_task, timeout=15)
            summary = self.orch._build_nsb_summary()
            self.assertEqual(summary["total"], 3)
            self.assertEqual(summary["groups"][0]["country_zh"], "新加坡")
            self.assertIn("SIN", summary["groups"][0]["colos"])
            await self.orch.nsb_speed({"colos": ["SIN"], "speed_threads": 1,
                                       "speed_min_mbps": 3.0, "result_limit": 10})
            await asyncio.wait_for(self.orch.current_task, timeout=15)
        finally:
            orch_mod.probe_target, orch_mod.reverify_link, orch_mod.measure_download = orig
        final = self.orch.store.get_stage("nsb")
        self.assertEqual(len(final), 2)
        self.assertTrue(all(r.speed_tested and r.download_mbps >= 3.0 and r.reverify_status == "passed" for r in final))

    async def test_nsb_staged_delay_then_speed_filters(self):
        """All imported IPs are probed first; delay-failed are dropped before speed test; speed-failed dropped last."""
        from core import orchestrator as orch_mod
        probed, speeded = [], []
        async def fake_target(target_id, ip, port, mode, host, path, delay_ms, *args, **kwargs):
            probed.append(ip)
            lat = 40.0 if int(ip.split(".")[-1]) % 2 else 300.0
            return ProbeSample(target_id, mode, ok=lat <= delay_ms, latency_ms=lat,
                               ttfb_ms=lat, error_code="" if lat <= delay_ms else "delay_exceeded"), {}
        async def fake_reverify(*args, **kwargs):
            return True, "", ""
        async def fake_measure(ip, *args, **kwargs):
            speeded.append(ip)
            return (9.0 if ip.endswith(".1") else 1.0), ""
        orig = (orch_mod.probe_target, orch_mod.reverify_link, orch_mod.measure_download)
        orch_mod.probe_target, orch_mod.reverify_link, orch_mod.measure_download = fake_target, fake_reverify, fake_measure
        try:
            await self.orch.start_nsb({
                "content": "\n".join(f"1.1.1.{i} 443" for i in range(1, 9)),
                "scan_mode": "httping", "delay_ms": 100, "result_limit": 10, "reverify": False,
            })
            await asyncio.wait_for(self.orch.current_task, timeout=15)
            self.assertEqual(len(self.orch.store.get_stage("nsb")), 4)
            self.assertEqual(speeded, [])  # scan must not auto-speed
            await self.orch.nsb_speed({"all": True, "speed_threads": 1,
                                       "speed_min_mbps": 3.0, "result_limit": 10})
            await asyncio.wait_for(self.orch.current_task, timeout=15)
        finally:
            orch_mod.probe_target, orch_mod.reverify_link, orch_mod.measure_download = orig
        self.assertEqual(len(probed), 8)  # result_limit must not truncate input
        self.assertEqual(sorted(speeded), ["1.1.1.1", "1.1.1.3", "1.1.1.5", "1.1.1.7"])
        final = self.orch.store.get_stage("nsb")
        self.assertEqual([r.ip for r in final], ["1.1.1.1"])
        self.assertEqual(final[0].download_mbps, 9.0)

    async def test_nsb_csv_explicit_scheme_overrides_global_tls(self):
        from core import orchestrator as orch_mod
        seen = []
        async def fake_probe(target_id, ip, port, mode, host, path, delay_ms, *args, **kwargs):
            seen.append((ip, port, kwargs.get("use_tls")))
            return ProbeSample(target_id, mode, ok=True, latency_ms=50.0, colo="SIN"), {"tls_version": "", "http_version": ""}
        orig = orch_mod.probe_target
        orch_mod.probe_target = fake_probe
        try:
            content = "host,ip,port\nhttps://1.1.1.1:9443,1.1.1.1,9443\nhttp://2.2.2.2:443,2.2.2.2,443\n"
            await self.orch.start_nsb({"content": content, "scan_mode": "httping", "delay_ms": 100,
                                       "reverify": False, "tls": False})
            await asyncio.wait_for(self.orch.current_task, timeout=15)
        finally:
            orch_mod.probe_target = orig
        self.assertEqual(sorted(seen), [("1.1.1.1", 9443, True), ("2.2.2.2", 443, False)])

    async def test_nsb_speed_filter_by_country(self):
        """Country selection speeds only that country and applies speed threshold."""
        from core import orchestrator as orch_mod
        from core.models import EndpointRecord
        recs = [
            EndpointRecord(id="1", ip="1.1.1.1", port=443, mode="httping", colo="SIN",
                           country_zh="新加坡", city_zh="新加坡", avg_latency_ms=30),
            EndpointRecord(id="2", ip="2.2.2.2", port=443, mode="httping", colo="LAX",
                           country_zh="美国", city_zh="洛杉矶", avg_latency_ms=50),
        ]
        self.orch._nsb_master = recs
        self.orch.store.set_stage("nsb", recs)
        async def fake_measure(ip, *args, **kwargs):
            return (5.0 if ip == "1.1.1.1" else 0.5), ""
        orig = orch_mod.measure_download
        orch_mod.measure_download = fake_measure
        try:
            await self.orch.nsb_speed({"countries": ["美国"], "speed_threads": 1,
                                       "speed_min_mbps": 1.0, "result_limit": 10})
            await asyncio.wait_for(self.orch.current_task, timeout=15)
        finally:
            orch_mod.measure_download = orig
        final = self.orch.store.get_stage("nsb")
        self.assertEqual(final, [])
        self.assertFalse(recs[0].speed_tested)
        self.assertTrue(recs[1].speed_tested)

    async def test_nsb_speed_accumulates_across_country_selections(self):
        """Speed-testing a second country must keep previously qualified results."""
        from core import orchestrator as orch_mod
        from core.models import EndpointRecord
        recs = [
            EndpointRecord(id="1", ip="1.1.1.1", port=443, mode="httping", colo="SIN",
                           country_zh="新加坡", city_zh="新加坡", avg_latency_ms=30),
            EndpointRecord(id="2", ip="2.2.2.2", port=443, mode="httping", colo="NRT",
                           country_zh="日本", city_zh="东京", avg_latency_ms=60),
            EndpointRecord(id="3", ip="3.3.3.3", port=443, mode="httping", colo="KIX",
                           country_zh="日本", city_zh="大阪", avg_latency_ms=70),
        ]
        self.orch._nsb_master = recs
        self.orch._nsb_results = []
        self.orch.store.set_stage("nsb", recs)
        async def fake_measure(ip, *args, **kwargs):
            return 5.0, ""
        orig = orch_mod.measure_download
        orch_mod.measure_download = fake_measure
        try:
            await self.orch.nsb_speed({"countries": ["新加坡"], "speed_threads": 1,
                                       "speed_min_mbps": 1.0, "result_limit": 10})
            await asyncio.wait_for(self.orch.current_task, timeout=15)
            mid = [r.ip for r in self.orch.store.get_stage("nsb")]
            self.assertEqual(mid, ["1.1.1.1"])
            # Japan group merges NRT + KIX into one country row
            summary = self.orch._build_nsb_summary()
            jp = [g for g in summary["groups"] if g["country_zh"] == "日本"][0]
            self.assertEqual(jp["ip_count"], 2)
            self.assertEqual(jp["colos"], ["KIX", "NRT"])
            await self.orch.nsb_speed({"countries": ["日本"], "speed_threads": 1,
                                       "speed_min_mbps": 1.0, "result_limit": 10})
            await asyncio.wait_for(self.orch.current_task, timeout=15)
        finally:
            orch_mod.measure_download = orig
        final = sorted(r.ip for r in self.orch.store.get_stage("nsb"))
        self.assertEqual(final, ["1.1.1.1", "2.2.2.2", "3.3.3.3"])

    async def test_delay_threshold_applied_without_multiplier(self):
        """Official scan/detail must use the configured delay_ms verbatim (no hidden x4 multiplier)."""
        from core import orchestrator as orch_mod
        seen = {}
        async def fake_probe(target_id, ip, port, mode, host, path, delay_ms, *args, **kwargs):
            seen["scan_delay"] = delay_ms
            return ProbeSample(target_id, mode, ok=True, latency_ms=50.0, colo="SIN"), {"tls_version": "", "http_version": ""}
        async def fake_multi(target_id, ip, port, mode, host, path, attempts, delay_ms, *args, **kwargs):
            seen["detail_delay"] = delay_ms
            return ProbeSample(target_id, mode, ok=True, latency_ms=50.0, colo="SIN"), {
                "min": 50.0, "max": 50.0, "avg": 50.0, "loss": 0.0, "tls_version": "", "http_version": ""}
        orig = (orch_mod.probe_target, orch_mod.multi_probe)
        orch_mod.probe_target, orch_mod.multi_probe = fake_probe, fake_multi
        try:
            await self.orch.start_official({"ip_family": 4, "port": 443, "scan_mode": "httping",
                                            "delay_ms": 100, "count": 3, "online_update": False})
            await asyncio.wait_for(self.orch.current_task, timeout=15)
            await self.orch.select_datacenter({"colos": ["SIN"], "scan_mode": "httping", "delay_ms": 100})
            await asyncio.wait_for(self.orch.current_task, timeout=15)
        finally:
            orch_mod.probe_target, orch_mod.multi_probe = orig
        self.assertEqual(seen["scan_delay"], 100)
        self.assertEqual(seen["detail_delay"], 100)

    async def test_online_update_param_and_offline_builtin_fallback(self):
        """online_update=False skips fetch; failed fetch falls back to expanded builtin data."""
        from core import orchestrator as orch_mod
        calls = []
        async def fake_fetch(*args, **kwargs):
            calls.append(1)
            return [], "failed"
        async def fake_probe(target_id, ip, port, mode, host, path, delay_ms, *args, **kwargs):
            return ProbeSample(target_id, mode, ok=True, latency_ms=50.0, colo="SIN"), {"tls_version": "", "http_version": ""}
        orig = (orch_mod.fetch_online_cidrs, orch_mod.probe_target)
        orch_mod.fetch_online_cidrs, orch_mod.probe_target = fake_fetch, fake_probe
        try:
            await self.orch.start_official({"ip_family": 4, "port": 443, "scan_mode": "httping",
                                            "delay_ms": 100, "count": 5, "online_update": True})
            await asyncio.wait_for(self.orch.current_task, timeout=15)
            self.assertEqual(self.orch.get_snapshot()["data_source"], "builtin")
            self.assertEqual(len(calls), 1)
            calls.clear()
            await self.orch.start_official({"ip_family": 4, "port": 443, "scan_mode": "httping",
                                            "delay_ms": 100, "count": 5, "online_update": False})
            await asyncio.wait_for(self.orch.current_task, timeout=15)
            self.assertEqual(len(calls), 0)
            self.assertEqual(self.orch.get_snapshot()["data_source"], "builtin")
        finally:
            orch_mod.fetch_online_cidrs, orch_mod.probe_target = orig

    async def test_parse_nsb_preview_rpc(self):
        async with self.client.ws_connect("/ws?token=" + self.bridge.token) as ws:
            await ws.receive_json()
            await ws.send_json({"id": 77, "command": "parse_nsb_preview",
                                "params": {"content": "1.2.3.4 443\n1.2.3.5:8443\ninvalid\n"}})
            msg = await ws.receive_json()
            self.assertTrue(msg["ok"])
            self.assertEqual(msg["result"]["accepted"], 2)
            self.assertEqual(msg["result"]["ignored"], 1)
            self.assertEqual(msg["result"]["samples"], ["1.2.3.4:443", "1.2.3.5:8443"])

    async def test_export_via_rpc_writes_file(self):
        self.orch.store.set_stage("scan", [make_record("104.18.37.153", country_zh="新加坡", download_mbps=20.47)])
        target = Path(self.tmp.name) / "rpc_out.txt"
        async with self.client.ws_connect("/ws?token=" + self.bridge.token) as ws:
            await ws.receive_json()
            await ws.send_json({"id": 10, "command": "export_results", "params": {
                "export_spec": {"format": "txt", "fields": ["rank", "ip", "port", "country_zh", "download_mbps"],
                                "save_path": str(target)}}})
            msg = await ws.receive_json()
            self.assertTrue(msg["ok"])
            self.assertEqual(msg["result"]["path"], str(target))
            self.assertEqual(target.read_text(encoding="utf-8-sig").strip(), "104.18.37.153:443#新加坡01-20.47MB/s")


if __name__ == "__main__":
    unittest.main(verbosity=2)
