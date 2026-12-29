"use strict";
const TOKEN = new URLSearchParams(location.search).get("token") || "";
const $ = (id) => document.getElementById(id);
const state = {
  ws: null, nextId: 1, pending: new Map(),
  config: {}, snapshot: {}, records: new Map(), dcList: [],
  viewSpec: { filters: {}, sort_by: "loss_rate", sort_desc: false, page: 1, page_size: 200 },
  speedStatus: [], page: 1, pageSize: 200, renderQueued: false,
  selectedKeys: new Set(), selectedDCs: new Set(),
  nsbGroups: [], nsbTotal: 0, selectedNsbGroups: new Set(),
};

const CSV_FIELDS = [
  ["rank", "排名"], ["ip", "IP地址"], ["port", "端口"], ["colo", "数据中心"],
  ["country_zh", "国家/地区"], ["city_zh", "城市"], ["avg_latency_ms", "平均延迟(ms)"],
  ["loss_rate_pct", "丢包率(%)"], ["download_mbps", "下载速度(MB/s)"],
  ["mode", "测试模式"], ["reverify_status", "链路复验"], ["tls_version", "TLS版本"],
];
const DEFAULT_FIELDS = ["rank", "ip", "port", "colo", "country_zh", "city_zh",
  "avg_latency_ms", "loss_rate_pct", "download_mbps"];

function toast(msg, kind = "", duration = 5000) {
  const el = $("toast");
  el.textContent = msg;
  el.className = "toast " + kind;
  el.style.display = "block";
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (el.style.display = "none"), Math.max(5000, Number(duration) || 5000));
}
function log(msg, level = "info") {
  const box = $("logBox");
  const line = document.createElement("div");
  line.className = level;
  line.textContent = `[${new Date().toLocaleTimeString()}] ${msg}`;
  box.appendChild(line);
  while (box.children.length > 400) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}
function setStatus(text, kind = "") {
  const el = $("statusBar");
  el.textContent = text;
  el.className = "status-bar " + kind;
}
function call(command, params = {}) {
  return new Promise((resolve, reject) => {
    if (!state.ws || state.ws.readyState !== 1) return reject(new Error("本地服务未连接"));
    const id = state.nextId++;
    state.pending.set(id, { resolve, reject });
    state.ws.send(JSON.stringify({ id, command, params }));
    setTimeout(() => {
      if (state.pending.has(id)) { state.pending.delete(id); reject(new Error("请求超时")); }
    }, 120000);
  });
}
function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function latTag(ms) {
  if (ms == null || ms === "") return '<span class="tag muted">未测</span>';
  const v = Number(ms);
  return `<span class="tag ${v < 100 ? "good" : v < 250 ? "mid" : "bad"}">${v.toFixed(0)} ms</span>`;
}
function speedTag(mbps) {
  if (mbps == null) return '<span class="tag muted">未测速</span>';
  const v = Number(mbps);
  return `<span class="tag ${v >= 10 ? "good" : v >= 3 ? "mid" : "bad"}">${v.toFixed(2)} MB/s</span>`;
}
function lossTag(rate) {
  const p = (Number(rate || 0) * 100).toFixed(0);
  return `<span class="tag ${p == 0 ? "good" : p <= 20 ? "mid" : "bad"}">${p}%</span>`;
}
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); }
  catch (_) {
    const ta = document.createElement("textarea");
    ta.value = text; document.body.appendChild(ta); ta.select();
    document.execCommand("copy"); ta.remove();
  }
  toast("已复制：" + text.slice(0, 60), "ok");
}

function connect() {
  const ws = new WebSocket(`ws://${location.host}/ws?token=${encodeURIComponent(TOKEN)}`);
  state.ws = ws;
  ws.onopen = () => { $("connPill").className = "pill ok"; $("connPill").innerHTML = '<span class="dot"></span>已连接'; };
  ws.onclose = () => {
    $("connPill").className = "pill bad";
    $("connPill").innerHTML = '<span class="dot"></span>连接断开，3 秒后重连';
    setTimeout(connect, 3000);
  };
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.id && state.pending.has(msg.id)) {
      const p = state.pending.get(msg.id); state.pending.delete(msg.id);
      msg.ok ? p.resolve(msg.result) : p.reject(new Error(msg.error || "请求失败"));
      return;
    }
    handleEvent(msg.type, msg.data);
  };
}
function handleEvent(type, data) {
  switch (type) {
    case "bootstrap":
      state.config = data.config || {};
      state.snapshot = data.snapshot || {};
      state.speedStatus = data.speed_status || [];
      (data.results || []).forEach(upsertRecord);
      $("versionPill").textContent = "v" + (data.version || "1.0.0");
      hydrateForm(); renderSpeedStatus(); queueRender();
      if (data.recovery_note) { toast(data.recovery_note, "err"); log(data.recovery_note, "warn"); }
      setStatus("本地服务已就绪，点击「开始扫描与测试」即可开始");
      log("本地服务已就绪");
      break;
    case "stage_reset":
      state.records.clear(); state.selectedKeys.clear();
      (data?.records || []).forEach(upsertRecord);
      queueRender();
      break;
    case "state_changed": state.snapshot = data || {}; renderState(); break;
    case "progress": renderProgress(data); break;
    case "result_batch": (data || []).forEach(upsertRecord); queueRender(); break;
    case "dc_summary": state.dcList = data || []; renderDC(); break;
    case "nsb_dc_summary": {
      state.nsbGroups = (data && data.groups) || [];
      state.nsbTotal = (data && data.total) || 0;
      const valid = new Set(state.nsbGroups.map(g => g.key));
      Array.from(state.selectedNsbGroups).forEach(k => { if (!valid.has(k)) state.selectedNsbGroups.delete(k); });
      renderNsbDC();
      break;
    }
    case "test_complete": (data || []).forEach(upsertRecord); queueRender(); break;
    case "speed_result": {
      const rec = state.records.get(data.ip + "|" + (data.port || ""));
      if (rec) {
        rec.download_mbps = data.download_mbps; rec.speed_tested = true; rec.speed_qualified = data.qualified;
        if (data.colo) rec.colo = data.colo;
        if (data.country_zh) rec.country_zh = data.country_zh;
        if (data.city_zh) rec.city_zh = data.city_zh;
      } else {
        state.records.set(data.ip + "|" + (data.port || ""), {
          ip: data.ip, port: data.port, colo: data.colo || "", city_zh: data.city_zh || "", country_zh: data.country_zh || "", region_zh: "",
          avg_latency_ms: 0, min_latency_ms: 0, max_latency_ms: 0, loss_rate: 0,
          download_mbps: data.download_mbps, speed_tested: true, speed_qualified: data.qualified,
        });
      }
      queueRender();
      log(`测速 ${data.ip}: ${data.download_mbps} MB/s`);
      break;
    }
    case "log": log(data.message, data.level); break;
    case "diagnostic": (data || []).forEach(d => {
      log(d.title + "：" + d.advice, "warn");
      // Diagnostic notices (e.g. local proxy explanation) stay visible for 60 seconds.
      toast(d.title + "：" + d.actions, d.severity === "warning" ? "err" : "", 60000);
    }); break;
    case "speed_status": state.speedStatus = data || []; renderSpeedStatus(); break;
    case "parse_stats":
      $("parseStats").textContent = `识别 ${data.accepted} 条，忽略 ${data.ignored} 条，重复 ${data.duplicates} 条` +
        (data.detected ? `（自动识别：${data.detected}）` : "") +
        (data.samples && data.samples.length ? `；示例：${data.samples.slice(0, 3).join(", ")}` : "");
      break;
    case "error": toast(data, "err"); log(data, "error"); break;
  }
}
function upsertRecord(rec) {
  const key = rec.ip + "|" + (rec.port || "");
  const old = state.records.get(key);
  if (old && rec.speed_tested === false && old.speed_tested) {
    rec.download_mbps = old.download_mbps; rec.speed_tested = true; rec.speed_qualified = old.speed_qualified;
  }
  state.records.set(key, rec);
}
function renderState() {
  const s = state.snapshot;
  const busy = !!s.can_cancel;
  $("btnStop").disabled = !busy;
  $("btnStartOfficial").disabled = busy;
  $("btnStartNsb").disabled = busy;
  $("btnStopResults").disabled = !busy;
  $("btnStopNsb").disabled = !busy;
  if ($("btnNsbSpeedSelected")) updateNsbSelection();
  const hits = state.records.size || (s.counts && s.counts.hits) || 0;
  if (["Idle", "Completed", "Cancelled", "Failed"].includes(s.state)) {
    $("progressBox").style.display = "none";
    if (s.state === "Completed") setStatus(`任务完成：${s.phase}，命中 ${hits} 个 IP`);
    if (s.state === "Cancelled") setStatus("任务已停止，已获得的结果仍可筛选与导出", "warn");
    if (s.state === "Failed") setStatus("任务失败：" + (s.error || "未知错误"), "err");
  } else {
    $("progressBox").style.display = "block";
    setStatus(`运行中：${s.phase} · 已扫描 ${s.progress?.current || 0}/${s.progress?.total || 0} · 命中 ${hits} · 预计剩余 ${s.progress?.eta_s || 0} 秒`);
  }
  if (s.data_source) $("dataSource").textContent = "数据来源：" + ({ builtin: "内置离线 IP 段", online: "在线最新 IP 段", cache: "本地缓存" }[s.data_source] || s.data_source);
}
function renderProgress(p) {
  $("progressBox").style.display = "block";
  const bar = $("progressBar");
  bar.style.width = (p.percent || 0) + "%";
  bar.textContent = `${p.percent || 0}% (${p.current}/${p.total})`;
  const hits = state.records.size || p.hits || 0;
  setStatus(`运行中：${state.snapshot.phase || "扫描中"} · 已扫描 ${p.current}/${p.total} · 命中 ${hits} · 预计剩余 ${p.eta_s || 0} 秒`);
}
function renderSpeedStatus() {
  const ok = state.speedStatus.filter(s => s.available).length;
  $("speedPill").textContent = `测速源：${ok}/${state.speedStatus.length} 可用`;
  $("speedPill").className = "pill " + (ok ? "ok" : "bad");
  const list = $("speedSourceList");
  if (list) list.innerHTML = (state.speedStatus || []).map(s =>
    `<div>${esc(s.label)}：<span class="tag ${s.available ? "good" : "bad"}">${s.available ? "可用" : "不可用"}</span> <span class="muted">${esc(s.url)}</span></div>`
  ).join("");
  renderSpeedSelect();
}
function renderSpeedSelect() {
  const sel = $("sSpeedSelect");
  if (!sel) return;
  const sources = (state.config.speed && state.config.speed.sources) || [];
  const selected = (state.config.speed && state.config.speed.url) || "auto";
  const statusMap = {};
  (state.speedStatus || []).forEach(s => { statusMap[s.url] = s; });
  const options = [`<option value="auto" ${selected === "auto" ? "selected" : ""}>自动选择（优先可用测速源）</option>`];
  sources.forEach(u => {
    const st = statusMap[u];
    const label = st ? st.label : u;
    const mark = st ? (st.available ? "可用" : "不可用") : "未测";
    options.push(`<option value="${esc(u)}" ${selected === u ? "selected" : ""}>[${mark}] ${esc(label)} — ${esc(u)}</option>`);
  });
  sel.innerHTML = options.join("");
}
function queueRender() {
  if (state.renderQueued) return;
  state.renderQueued = true;
  requestAnimationFrame(() => { state.renderQueued = false; renderTables(); });
}
function renderDC() {
  $("dcCard").style.display = state.dcList.length ? "block" : "none";
  $("dcCount").textContent = state.dcList.length;
  const validCodes = new Set(state.dcList.map(d => d.colo));
  Array.from(state.selectedDCs).forEach(c => { if (!validCodes.has(c)) state.selectedDCs.delete(c); });
  $("dcBody").innerHTML = state.dcList.slice(0, 300).map(d => `<tr>
    <td><input type="checkbox" class="dc-check" value="${esc(d.colo)}" ${state.selectedDCs.has(d.colo) ? "checked" : ""} onchange="toggleDC(this.value, this.checked)"/></td>
    <td><b>${esc(d.colo)}</b></td><td>${esc(d.country_zh)}</td><td>${esc(d.city_zh)}</td>
    <td>${d.ip_count}</td><td>${latTag(d.avg_latency_ms)}</td>
    <td><button class="btn mini primary" onclick="selectDC('${esc(d.colo)}')">选择测试</button></td></tr>`).join("");
  updateDCSelection();
}
function updateDCSelection() {
  $("dcSelCount").textContent = state.selectedDCs.size;
  $("btnTestSelectedDC").disabled = !state.selectedDCs.size;
  $("selectAllDC").checked = state.dcList.length > 0 && state.dcList.every(d => state.selectedDCs.has(d.colo));
}
window.toggleDC = function (colo, checked) {
  if (checked) state.selectedDCs.add(colo); else state.selectedDCs.delete(colo);
  updateDCSelection();
};
window.selectDC = async function (colo) {
  try {
    await call("select_datacenter", { colos: [colo], port: Number($("offPort").value),
      scan_mode: $("detailMode").value, delay_ms: Number($("offDelay").value) });
    switchTab("results");
  } catch (e) { toast(e.message, "err"); }
};
function nsbSelection() {
  const selected = state.nsbGroups.filter(g => state.selectedNsbGroups.has(g.key));
  if (!selected.length) return { colos: [], countries: [], count: 0 };
  const colos = [], countries = [];
  let count = 0;
  selected.forEach(g => {
    count += g.ip_count || 0;
    if (g.key === "unknown") colos.push("__UNKNOWN__");
    else countries.push(g.country_zh);
  });
  return { colos, countries, count };
}
function renderNsbDC() {
  const card = $("nsbDcCard");
  if (!card) return;
  const has = state.nsbGroups.length > 0 || state.nsbTotal > 0;
  card.style.display = has ? "block" : "none";
  $("nsbDcCount").textContent = state.nsbGroups.length;
  $("nsbAllCount").textContent = state.nsbTotal;
  $("nsbDcBody").innerHTML = state.nsbGroups.map(g => `<tr>
    <td><input type="checkbox" class="dc-check" value="${esc(g.key)}" ${state.selectedNsbGroups.has(g.key) ? "checked" : ""} onchange="toggleNsbGroup(this.value, this.checked)"/></td>
    <td><b>${esc(g.country_zh)}</b></td>
    <td>${esc(g.colo || "—")}</td>
    <td>${g.ip_count}</td><td>${latTag(g.avg_latency_ms)}</td>
    <td>${g.tested_count || 0}</td><td>${g.qualified_count || 0}</td>
    <td><button class="btn mini primary" onclick="speedNsbGroup('${esc(g.key)}')">测速该国家/地区</button></td></tr>`).join("");
  updateNsbSelection();
}
function updateNsbSelection() {
  if (!$("btnNsbSpeedSelected")) return;
  const sel = nsbSelection();
  const busy = !!(state.snapshot && state.snapshot.can_cancel);
  $("nsbDcSelCount").textContent = sel.count;
  $("btnNsbSpeedSelected").disabled = busy || !sel.count;
  $("btnNsbSpeedAll").disabled = busy || !state.nsbTotal;
  $("selectAllNsbDC").checked = state.nsbGroups.length > 0 && state.nsbGroups.every(g => state.selectedNsbGroups.has(g.key));
}
window.toggleNsbGroup = function (key, checked) {
  if (checked) state.selectedNsbGroups.add(key); else state.selectedNsbGroups.delete(key);
  updateNsbSelection();
};
async function runNsbSpeed(selection) {
  try {
    await call("nsb_speed", {
      colos: selection.colos || [], countries: selection.countries || [], all: !!selection.all,
      speed_threads: Number($("nsbSpeedThreads").value) || 1,
      speed_min_mbps: Number($("nsbSpeedMin").value) || 0,
      result_limit: Number($("nsbLimit").value) || 0,
    });
    toast("已开始非标测速", "ok");
  } catch (e) { toast(e.message, "err"); }
}
window.speedNsbGroup = async function (key) {
  const g = state.nsbGroups.find(x => x.key === key);
  if (!g) return;
  if (key === "unknown") await runNsbSpeed({ colos: ["__UNKNOWN__"], countries: [] });
  else await runNsbSpeed({ colos: [], countries: [g.country_zh] });
};
function filteredRecords() {
  const f = state.viewSpec.filters || {};
  let list = Array.from(state.records.values());
  if (f.latency_max_ms !== "" && f.latency_max_ms != null) {
    const lim = Number(f.latency_max_ms);
    if (!Number.isNaN(lim)) list = list.filter(r => Number(r.avg_latency_ms || 0) <= lim);
  }
  if (f.loss_max !== "" && f.loss_max != null) {
    const lim = Number(f.loss_max) / 100;
    if (!Number.isNaN(lim)) list = list.filter(r => Number(r.loss_rate || 0) <= lim);
  }
  if (f.speed_min_mbps !== "" && f.speed_min_mbps != null) {
    const lim = Number(f.speed_min_mbps);
    if (!Number.isNaN(lim)) list = list.filter(r => r.download_mbps != null && Number(r.download_mbps) >= lim);
  }
  if (f.colo) list = list.filter(r => (r.colo || "UNKNOWN").toUpperCase() === String(f.colo).toUpperCase());
  if (f.ip_family === "4") list = list.filter(r => !r.ip.includes(":"));
  if (f.ip_family === "6") list = list.filter(r => r.ip.includes(":"));
  if (f.only_speed_tested) list = list.filter(r => r.speed_tested);
  if (f.only_qualified) list = list.filter(r => r.speed_qualified);
  if (f.keyword) {
    const k = String(f.keyword).toLowerCase();
    list = list.filter(r => (r.ip + (r.colo || "") + (r.city_zh || "") + (r.country_zh || "")).toLowerCase().includes(k));
  }
  const key = state.viewSpec.sort_by || "loss_rate";
  const desc = !!state.viewSpec.sort_desc;
  if (key === "loss_rate") {
    list.sort((a, b) => (a.loss_rate - b.loss_rate) || (a.avg_latency_ms - b.avg_latency_ms) || a.ip.localeCompare(b.ip));
  } else {
    list.sort((a, b) => {
      const av = a[key] == null ? -1 : a[key], bv = b[key] == null ? -1 : b[key];
      const c = typeof av === "string" ? av.localeCompare(bv) : av - bv;
      return (desc ? -c : c) || a.ip.localeCompare(b.ip);
    });
  }
  return list;
}
function dcText(v) {
  const s = String(v || "").trim().toUpperCase();
  return (s && s !== "UNKNOWN") ? esc(s) : '<span class="muted" title="该 IP 可连接，但未返回数据中心标识">—</span>';
}
function countryText(v) {
  const s = String(v || "");
  return (s && s !== "未知国家") ? esc(s) : '<span class="muted">—</span>';
}
function cityText(v) {
  const s = String(v || "");
  return (s && s !== "未知城市") ? esc(s) : '<span class="muted">—</span>';
}
function reverifyTag(status) {
  if (!status || status === "pending") return '<span class="tag muted">待复验</span>';
  return status === "passed" ? '<span class="tag good">通过</span>' : `<span class="tag bad">${esc(status)}</span>`;
}
function renderTables() {
  const all = filteredRecords();
  const scan = all.slice(0, 150);
  $("scanCount").textContent = all.length;
  $("nsbCount").textContent = all.length;
  $("resCount").textContent = all.length;
  $("scanBody").innerHTML = scan.map(r => `<tr>
    <td><span class="copy" onclick="copyText('${esc(r.ip)}')">${esc(r.ip)}</span></td>
    <td>${r.port || ""}</td><td>${dcText(r.colo)}</td>
    <td>${countryText(r.country_zh)}</td><td>${cityText(r.city_zh)}</td>
    <td>${latTag(r.avg_latency_ms)}</td>
    <td><button class="btn mini" onclick="speedOne('${esc(r.ip)}', ${r.port || 0})">测速</button></td></tr>`).join("");
  $("nsbBody").innerHTML = scan.map(r => `<tr>
    <td><span class="copy" onclick="copyText('${esc(r.ip)}')">${esc(r.ip)}</span></td>
    <td>${r.port || ""}</td><td>${dcText(r.colo)}</td>
    <td>${countryText(r.country_zh)}</td><td>${cityText(r.city_zh)}</td>
    <td>${latTag(r.avg_latency_ms)}</td><td>${reverifyTag(r.reverify_status)}</td>
    <td>${speedTag(r.download_mbps)}</td></tr>`).join("");
  const maxPage = Math.max(1, Math.ceil(all.length / state.pageSize));
  if (state.page > maxPage) state.page = maxPage;
  const slice = all.slice((state.page - 1) * state.pageSize, state.page * state.pageSize);
  $("resBody").innerHTML = slice.map(r => `<tr>
    <td><input type="checkbox" class="row-check" value="${esc(r.ip + "|" + r.port)}" ${state.selectedKeys.has(r.ip + "|" + r.port) ? "checked" : ""} onchange="toggleRow(this.value, this.checked)"/></td>
    <td><span class="copy" onclick="copyText('${esc(r.ip)}')">${esc(r.ip)}</span></td>
    <td>${r.port || ""}</td><td>${dcText(r.colo)}</td>
    <td>${countryText(r.country_zh)}</td><td>${cityText(r.city_zh)}</td>
    <td>${lossTag(r.loss_rate)}</td><td>${latTag(r.avg_latency_ms)}</td>
    <td>${speedTag(r.download_mbps)}</td>
    <td><button class="btn mini" onclick="speedOne('${esc(r.ip)}', ${r.port || 0})">测速</button></td></tr>`).join("");
  $("pageInfo").textContent = `第 ${state.page}/${maxPage} 页 · 共 ${all.length} 条`;
  const activeFilters = Object.entries(state.viewSpec.filters || {}).filter(([, v]) => v !== "" && v != null && v !== false).length;
  $("filterSummary").textContent = `筛选条件 ${activeFilters} 项 · 排序 ${state.viewSpec.sort_by}`;
  $("selCount").textContent = state.selectedKeys.size;
  const visibleKeys = all.map(r => r.ip + "|" + r.port);
  $("selectAllRows").checked = visibleKeys.length > 0 && visibleKeys.every(k => state.selectedKeys.has(k));
}
window.toggleRow = function (key, checked) {
  if (checked) state.selectedKeys.add(key); else state.selectedKeys.delete(key);
  $("selCount").textContent = state.selectedKeys.size;
  const all = filteredRecords();
  $("selectAllRows").checked = all.length > 0 && all.every(r => state.selectedKeys.has(r.ip + "|" + r.port));
};
window.speedOne = async function (ip, port) {
  try {
    const params = { ip };
    if (port) params.port = Number(port);
    await call("run_speed_single", params);
    toast("已开始测速：" + ip + (port ? ":" + port : ""));
  } catch (e) { toast(e.message, "err"); }
};
function switchTab(name) {
  document.querySelectorAll(".tab").forEach(t => t.classList.toggle("active", t.dataset.tab === name));
  document.querySelectorAll(".panel").forEach(p => p.classList.toggle("active", p.id === "panel-" + name));
}
function hydrateForm() {
  const c = state.config, o = c.official || {}, n = c.nsb || {}, s = c.speed || {};
  $("offFamily").value = o.ip_family || 4;
  $("offPort").value = o.port || 443;
  $("offMode").value = o.scan_mode || "httping";
  $("detailMode").value = o.detail_mode || "httping";
  $("offThreads").value = o.threads || 100;
  $("offDelay").value = o.delay_ms ?? 500;
  $("offScale").value = o.sample_scale || "balanced";
  $("offOnline").checked = o.online_update !== false;
  $("nsbPort").value = n.fallback_port || 443;
  $("nsbTls").checked = !!n.tls;
  $("nsbMode").value = n.scan_mode || "httping";
  $("nsbThreads").value = n.threads ?? 100;
  $("nsbDelay").value = n.delay_ms ?? 500;
  $("nsbLimit").value = n.result_limit ?? 1000;
  $("nsbSpeedThreads").value = n.speed_threads ?? 1;
  $("nsbSpeedMin").value = n.speed_min_mbps ?? 1;
  $("nsbReverify").checked = n.reverify !== false;
  const allowedSkins = ["dark", "emerald", "sunset", "violet"];
  let skin = (c.ui && c.ui.skin) || "dark";
  if (!allowedSkins.includes(skin)) skin = "dark";
  document.body.dataset.skin = skin;
  $("skinSelect").value = skin;
  $("eSavePath").value = (c.ui && c.ui.export_dir) || "";
  renderSpeedSelect();
}
function currentViewSpec() { return JSON.parse(JSON.stringify(state.viewSpec)); }
function currentExportSpec() {
  return {
    format: $("eFormat").value, encoding: $("eEncoding").value,
    fields: Array.from(document.querySelectorAll("#eFields input:checked")).map(x => x.value),
    save_path: $("eSavePath").value.trim(),
    keys: filteredRecords().map(r => r.ip + "|" + r.port),
    view_spec: currentViewSpec(),
  };
}
function updateTxtHint() {
  const fields = Array.from(document.querySelectorAll("#eFields input:checked")).map(x => x.value);
  const parts = [];
  if (fields.includes("ip")) parts.push("IP地址" + (fields.includes("port") ? ":端口" : ""));
  if (fields.includes("country_zh") || fields.includes("rank")) parts.push("#国家/地区" + (fields.includes("rank") ? "排名(两位)" : ""));
  if (fields.includes("avg_latency_ms")) parts.push("-平均延迟ms");
  if (fields.includes("loss_rate_pct")) parts.push("-丢包率%");
  if (fields.includes("download_mbps")) parts.push("-下载速度MB/s");
  $("eTxtHint").textContent = "TXT 拼接格式：" + (parts.join("") || "（请先选择字段）") +
    "；示例：104.18.37.153:443#新加坡01-20.47MB/s";
}

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".tab").forEach(t => t.onclick = () => switchTab(t.dataset.tab));
  $("selectAllDC").onchange = (e) => {
    if (e.target.checked) state.dcList.forEach(d => state.selectedDCs.add(d.colo));
    else state.selectedDCs.clear();
    renderDC();
  };
  $("btnTestSelectedDC").onclick = async () => {
    const colos = Array.from(state.selectedDCs);
    if (!colos.length) return toast("请先勾选需要测速的数据中心", "err");
    try {
      await call("select_datacenter", {
        colos, port: Number($("offPort").value),
        scan_mode: $("detailMode").value, delay_ms: Number($("offDelay").value),
      });
      switchTab("results");
      toast(`已开始详细测试 ${colos.length} 个数据中心`, "ok");
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnStartOfficial").onclick = async () => {
    try {
      await call("start_official", {
        ip_family: Number($("offFamily").value), port: Number($("offPort").value),
        scan_mode: $("offMode").value, threads: Number($("offThreads").value),
        delay_ms: Number($("offDelay").value), sample_scale: $("offScale").value,
        online_update: $("offOnline").checked,
      });
      state.records.clear(); state.dcList = []; state.selectedDCs.clear(); $("dcCard").style.display = "none";
      state.nsbGroups = []; state.nsbTotal = 0; state.selectedNsbGroups.clear();
      renderNsbDC(); queueRender(); toast("已开始官方优选扫描", "ok");
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnStartNsb").onclick = async () => {
    const content = $("nsbText").value.trim();
    if (!content) return toast("请先导入或粘贴本地 TXT / CSV 清单", "err");
    try {
      await call("start_nsb", {
        content, fallback_port: Number($("nsbPort").value),
        tls: $("nsbTls").checked, scan_mode: $("nsbMode").value,
        threads: Number($("nsbThreads").value), delay_ms: Number($("nsbDelay").value),
        reverify: $("nsbReverify").checked,
      });
      state.records.clear(); state.nsbGroups = []; state.nsbTotal = 0;
      state.selectedNsbGroups.clear(); renderNsbDC(); queueRender();
      toast("已开始非标延迟扫描", "ok");
    } catch (e) { toast(e.message, "err"); }
  };
  if ($("selectAllNsbDC")) {
    $("selectAllNsbDC").onchange = (e) => {
      if (e.target.checked) state.nsbGroups.forEach(g => state.selectedNsbGroups.add(g.key));
      else state.selectedNsbGroups.clear();
      renderNsbDC();
    };
    $("btnNsbSpeedSelected").onclick = async () => {
      const sel = nsbSelection();
      if (!sel.count) return toast("请先勾选需要测速的国家/地区", "err");
      await runNsbSpeed(sel);
    };
    $("btnNsbSpeedAll").onclick = async () => { await runNsbSpeed({ all: true }); };
  }
  $("btnStop").onclick = async () => { try { await call("cancel_task"); toast("正在停止任务"); } catch (e) { toast(e.message, "err"); } };
  $("btnStopNsb").onclick = async () => { try { await call("cancel_task"); toast("正在停止任务"); } catch (e) { toast(e.message, "err"); } };
  $("skinSelect").onchange = async (e) => {
    const skin = e.target.value;
    document.body.dataset.skin = skin;
    try { state.config = await call("update_config", { ui: { skin } }); toast("皮肤已切换", "ok"); }
    catch (err) { toast(err.message, "err"); }
  };
  $("dropzone").onclick = () => $("fileInput").click();
  $("dropzone").ondragover = (e) => { e.preventDefault(); $("dropzone").classList.add("over"); };
  $("dropzone").ondragleave = () => $("dropzone").classList.remove("over");
  $("dropzone").ondrop = (e) => {
    e.preventDefault(); $("dropzone").classList.remove("over");
    if (e.dataTransfer.files[0]) readFile(e.dataTransfer.files[0]);
  };
  $("fileInput").onchange = (e) => { if (e.target.files[0]) readFile(e.target.files[0]); };
  function readFile(file) {
    const reader = new FileReader();
    reader.onload = () => {
      let text = String(reader.result || "");
      if (text.includes("\ufffd")) {
        const gbReader = new FileReader();
        gbReader.onload = () => { $("nsbText").value = String(gbReader.result || ""); refreshParseStats(); };
        gbReader.readAsText(file, "gbk");
      } else {
        $("nsbText").value = text;
        refreshParseStats();
      }
    };
    reader.readAsText(file, "utf-8");
  }
  let parseTimer = null;
  function refreshParseStats() {
    clearTimeout(parseTimer);
    parseTimer = setTimeout(async () => {
      const content = $("nsbText").value.trim();
      if (!content) { $("parseStats").textContent = "导入后自动显示识别结果"; return; }
      try {
        const r = await call("parse_nsb_preview", {
          content, fallback_port: Number($("nsbPort").value), tls: $("nsbTls").checked,
        });
        $("parseStats").textContent = `识别 ${r.accepted} 条，忽略 ${r.ignored} 条，重复 ${r.duplicates} 条` +
          (r.detected ? `（自动识别：${r.detected}）` : "") +
          (r.samples && r.samples.length ? `；示例：${r.samples.slice(0, 3).join(", ")}` : "");
      } catch (_) {}
    }, 250);
  }
  $("nsbText").oninput = refreshParseStats;

  // Filter modal
  $("btnFilter").onclick = () => {
    const f = state.viewSpec.filters || {};
    $("fLatency").value = f.latency_max_ms ?? ""; $("fLoss").value = f.loss_max ?? "";
    $("fSpeed").value = f.speed_min_mbps ?? ""; $("fColo").value = f.colo ?? "";
    $("fFamily").value = f.ip_family ?? ""; $("fSort").value = state.viewSpec.sort_by || "loss_rate";
    $("fOnlyTested").checked = !!f.only_speed_tested; $("fOnlyQualified").checked = !!f.only_qualified;
    $("fDesc").checked = !!state.viewSpec.sort_desc;
    $("filterModal").classList.add("show");
  };
  $("btnCancelFilter").onclick = () => $("filterModal").classList.remove("show");
  $("btnClearFilter").onclick = () => { state.viewSpec = { filters: {}, sort_by: "loss_rate", sort_desc: false, page: 1, page_size: 200 }; state.page = 1; queueRender(); $("filterModal").classList.remove("show"); };
  $("btnApplyFilter").onclick = () => {
    state.viewSpec = {
      filters: {
        latency_max_ms: $("fLatency").value, loss_max: $("fLoss").value,
        speed_min_mbps: $("fSpeed").value, colo: $("fColo").value,
        ip_family: $("fFamily").value, only_speed_tested: $("fOnlyTested").checked,
        only_qualified: $("fOnlyQualified").checked,
      },
      sort_by: $("fSort").value, sort_desc: $("fDesc").checked, page: 1, page_size: 200,
    };
    state.page = 1; queueRender(); $("filterModal").classList.remove("show");
  };
  document.querySelectorAll("th[data-sort]").forEach(th => th.onclick = () => {
    state.viewSpec.sort_by = th.dataset.sort;
    state.viewSpec.sort_desc = !state.viewSpec.sort_desc;
    queueRender();
  });
  $("prevPage").onclick = () => { if (state.page > 1) { state.page--; queueRender(); } };
  $("nextPage").onclick = () => { state.page++; queueRender(); };

  // Export modal
  $("eFields").innerHTML = CSV_FIELDS.map(([k, label]) =>
    `<label class="check"><input type="checkbox" value="${k}" ${DEFAULT_FIELDS.includes(k) ? "checked" : ""}/> ${label}</label>`).join("");
  document.querySelectorAll("#eFields input").forEach(el => el.onchange = updateTxtHint);
  $("eFormat").onchange = () => {
    const fmt = $("eFormat").value;
    if (state.config.ui) state.config.ui.last_export_format = fmt;
    updateTxtHint();
  };
  $("btnExport").onclick = () => {
    $("ePreview").value = filteredRecords().length + " 条";
    updateTxtHint();
    $("exportModal").classList.add("show");
  };
  $("btnCancelExport").onclick = () => $("exportModal").classList.remove("show");
  $("btnChoosePath").onclick = async () => {
    try {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.choose_export_path) {
        const p = await window.pywebview.api.choose_export_path();
        if (p) $("eSavePath").value = p;
      } else {
        toast("当前浏览器模式不支持文件选择框，请直接输入完整保存路径", "err");
      }
    } catch (e) { toast("选择位置失败：" + e.message, "err"); }
  };
  $("btnConfirmExport").onclick = async () => {
    try {
      const spec = currentExportSpec();
      const res = await call("export_results", { export_spec: spec });
      if (spec.save_path) {
        state.config = await call("update_config", { ui: { export_dir: spec.save_path } });
      }
      $("exportModal").classList.remove("show");
      toast(`已导出 ${res.count} 条到：${res.path}`, "ok");
      log(`导出完成：${res.path}（${res.count} 条，${res.bytes} 字节）`);
    } catch (e) { toast("导出失败：" + e.message, "err"); }
  };
  $("btnCopyTop").onclick = async () => {
    const list = filteredRecords().slice(0, 10);
    if (!list.length) return toast("没有可复制的结果", "err");
    await copyText(list.map(r => r.ip).join("\n"));
  };
  $("selectAllRows").onchange = (e) => {
    const all = filteredRecords();
    if (e.target.checked) all.forEach(r => state.selectedKeys.add(r.ip + "|" + r.port));
    else all.forEach(r => state.selectedKeys.delete(r.ip + "|" + r.port));
    queueRender();
  };
  $("btnBatchSpeed").onclick = async () => {
    const list = filteredRecords();
    if (!list.length) return toast("没有可测速的结果", "err");
    try {
      await call("run_speed_batch", {
        ips: list.map(r => r.ip + "|" + r.port),
        count: list.length,
      });
      toast(`已开始批量测速：全部当前结果 ${list.length} 个 IP`, "ok");
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnSpeedSelected").onclick = async () => {
    const keys = Array.from(state.selectedKeys);
    if (!keys.length) return toast("请先勾选需要测速的 IP（可跨数据中心勾选）", "err");
    try {
      await call("run_speed_batch", { ips: keys, count: keys.length });
      toast(`已开始测速已勾选的 ${keys.length} 个 IP`, "ok");
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnStopResults").onclick = async () => {
    try { await call("cancel_task"); toast("正在停止任务"); }
    catch (e) { toast(e.message, "err"); }
  };
  $("btnReverify").onclick = async () => {
    try { await call("reverify", {}); toast("已开始链路复验", "ok"); }
    catch (e) { toast(e.message, "err"); }
  };

  // Settings
  $("btnSettings").onclick = () => { renderSpeedSelect(); $("settingsModal").classList.add("show"); };
  $("btnCancelSettings").onclick = () => $("settingsModal").classList.remove("show");
  $("btnSaveSettings").onclick = async () => {
    try {
      state.config = await call("update_config", {
        official: { ip_family: Number($("offFamily").value), port: Number($("offPort").value),
          scan_mode: $("offMode").value, detail_mode: $("detailMode").value,
          threads: Number($("offThreads").value), delay_ms: Number($("offDelay").value),
          sample_scale: $("offScale").value, online_update: $("offOnline").checked },
        nsb: { fallback_port: Number($("nsbPort").value), tls: $("nsbTls").checked,
          scan_mode: $("nsbMode").value,
          threads: Number($("nsbThreads").value), delay_ms: Number($("nsbDelay").value),
          result_limit: Number($("nsbLimit").value), speed_threads: Number($("nsbSpeedThreads").value),
          speed_min_mbps: Number($("nsbSpeedMin").value), reverify: $("nsbReverify").checked },
        speed: { url: $("sSpeedSelect").value || "auto" },
        ui: { export_dir: $("eSavePath").value.trim() },
      });
      $("settingsModal").classList.remove("show"); toast("设置已保存", "ok");
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnResetConfig").onclick = async () => {
    if (!confirm("确定恢复全部默认设置？原配置会备份为 config.json.bak")) return;
    try {
      state.config = await call("reset_config");
      state.speedStatus = await call("get_speed_status");
      hydrateForm(); renderSpeedStatus(); toast("已恢复默认设置", "ok");
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnRefreshSources").onclick = async () => {
    try { state.speedStatus = await call("get_speed_status"); renderSpeedStatus(); $("speedManageResult").textContent = "预检完成"; }
    catch (e) { toast(e.message, "err"); }
  };
  $("btnAddSpeed").onclick = async () => {
    const url = $("sNewSpeed").value.trim();
    $("speedManageResult").textContent = "正在验证可用性...";
    try {
      const r = await call("add_speed_source", { url });
      $("speedManageResult").textContent = r.message;
      toast(r.message, r.ok ? "ok" : "err");
      if (r.ok) { state.config = await call("get_config"); state.speedStatus = r.speed_status || state.speedStatus; renderSpeedStatus(); $("sNewSpeed").value = ""; }
    } catch (e) { $("speedManageResult").textContent = e.message; toast(e.message, "err"); }
  };
  $("btnDeleteSpeed").onclick = async () => {
    const url = $("sSpeedSelect").value;
    if (!url || url === "auto") return toast("请先在下拉菜单中选择要删除的测速地址", "err");
    if (!confirm("确定删除该测速地址？\n" + url)) return;
    try {
      const r = await call("remove_speed_source", { url });
      $("speedManageResult").textContent = r.message;
      toast(r.message, r.ok ? "ok" : "err");
      if (r.ok) { state.config = await call("get_config"); state.speedStatus = r.speed_status || state.speedStatus; renderSpeedStatus(); }
    } catch (e) { toast(e.message, "err"); }
  };

  // Diagnostics
  $("btnDiag").onclick = async () => {
    try {
      const d = await call("run_diagnostics");
      const env = d.env || {}, sp = env.system_proxy || {}, direct = d.direct || {};
      const last = d.last_task || {};
      const localProxies = (env.local_proxies || []).map(x => `${esc(x.address)}（${esc(x.label)}）`).join("；") || "未检测到";
      const envProxy = Object.keys(env.proxy_env || {}).length ? "已检测到" : "未检测到";
      const fmtDirect = (x) => (x && x.ok) ? `可用（${x.ms} ms）` : "失败";
      const sources = d.speed_status || [];
      const okSources = sources.filter(x => x.available).length;
      let html = `<h4>环境与直连检测</h4>
        <div class="proxy-help" style="line-height:2">
          <b>IPv6 支持</b>：${env.ipv6_available ? "可用" : "不可用"}${(env.ipv6_local || []).length ? "（本机地址：" + esc((env.ipv6_local || []).join(", ")) + "）" : ""}<br/>
          <b>Windows 系统代理</b>：${sp.enabled ? "已开启 — " + esc(sp.server || "已启用") : "未开启"}<br/>
          <b>本地代理端口</b>：${localProxies}<br/>
          <b>代理环境变量</b>：${envProxy}<br/>
          <b>直连 Cloudflare IPv4</b>：${fmtDirect(direct.ipv4)}<br/>
          <b>直连 Cloudflare IPv6</b>：${fmtDirect(direct.ipv6)}
        </div>
        <p class="muted" style="font-size:12px;margin:6px 0 0">扫描与测速始终直连，不经过系统代理；若 Clash 等工具启用了 TUN/虚拟网卡模式，直连流量也会被接管。</p>
        <h4>内置离线数据与测速源</h4>
        <div style="font-size:13px">IPv4 网段 <b>${d.data?.ipv4_cidrs || 0}</b> 条（/24） · IPv6 网段 <b>${d.data?.ipv6_cidrs || 0}</b> 条（/48） · 地区码 <b>${d.data?.locations || 0}</b> 条 · 测速源 <b>${okSources}/${sources.length}</b> 可用</div>
        <h4>最近任务</h4>
        <div style="font-size:13px">状态 ${esc(last.state || "Idle")} · 目标 ${last.targets || 0} · 命中 ${last.hits || 0} · 失败 ${d.failures?.failures || 0}</div>`;
      html += !(d.advice || []).length
        ? `<p class="tag good" style="display:inline-block;margin-top:12px">未发现明显异常，当前网络环境适合直接扫描。</p>`
        : `<div style="margin-top:12px">` + d.advice.map(a => `<div class="advice ${a.severity}"><b>${esc(a.title)}</b>${esc(a.advice)}<br/><span>${esc(a.actions)}</span></div>`).join("") + `</div>`;
      if ((d.failures?.breakdown || []).length) {
        html += "<h4>最近失败原因分布</h4>" + d.failures.breakdown.map(x =>
          `<div style="font-size:13px">${esc(x.label)}：${x.count} 次</div>`).join("");
      }
      $("diagContent").innerHTML = html;
      $("diagModal").classList.add("show");
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnCloseDiag").onclick = () => $("diagModal").classList.remove("show");
  connect();
});
