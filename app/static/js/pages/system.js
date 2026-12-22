/*! Elvin Ace - System page: latency per AI provider (Chart.js), LLM gateway, tasks, models, skills, services,
    devices and live activity. Live over Socket.IO: system.metrics, queue, job.*, terminal, presence, sync. */
import { api, qs } from "../core/api.js";
import { $, $$, confirmDialog, debounce, el, fmtBytes, timeAgo, toast } from "../core/ui.js";
import { isConnected, on, onSync } from "../core/realtime.js";
import { liveList } from "../core/list.js";

const root = $("#system-root");
const PROVIDERS = ["gateway", "docker_gemma", "docker_qwen", "gpu_qwen", "claude"];
// Validated categorical slots (light / dark), assigned by provider - never by rank.
const SERIES = {
  light: ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"],
  dark: ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"],
};
const extraProviders = [];
const state = { overview: null, latency: null, metrics: null, lastUpdate: 0 };
let latChart = null;
let callsChart = null;

/* ------------------------------------------------------------------ helpers */
const isDark = () => document.documentElement.classList.contains("dark");
function colorFor(name) {
  let i = PROVIDERS.indexOf(name);
  if (i < 0) {
    if (!extraProviders.includes(name)) extraProviders.push(name);
    i = PROVIDERS.length + extraProviders.indexOf(name);
  }
  return (isDark() ? SERIES.dark : SERIES.light)[Math.min(i, 7)];
}
function theme() {
  const cs = getComputedStyle(document.documentElement);
  return { text: cs.getPropertyValue("--ink-muted").trim() || "#8a90a3", grid: cs.getPropertyValue("--line").trim() || "#232838",
    surface: cs.getPropertyValue("--s1").trim() || "#0f1118" };
}
const fmtMs = (v) => (v === null || v === undefined ? "–" : v >= 10000 ? `${(v / 1000).toFixed(1)} s` : `${Math.round(v)} ms`);
const pct = (v) => (v === null || v === undefined ? "–" : `${(v * 100).toFixed(v === 1 ? 0 : 1)}%`);
const num = (v) => (v === null || v === undefined ? "–" : Number(v).toLocaleString());
function dur(s) {
  s = Math.max(0, Math.round(s || 0));
  const d = Math.floor(s / 86400); const h = Math.floor((s % 86400) / 3600); const m = Math.floor((s % 3600) / 60);
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : m ? `${m}m ${s % 60}s` : `${s}s`;
}
function statusBadge(kind, label) {
  const cls = { ok: "badge badge-ok", bad: "badge badge-bad", warn: "badge badge-warn", off: "badge", brand: "badge badge-brand" }[kind] || "badge";
  const mark = { ok: "●", bad: "✕", warn: "▲", off: "○", brand: "◆" }[kind] || "○";
  return el("span", { class: cls, text: `${mark} ${label}` });
}
function setText(sel, text) { const n = $(sel); if (n) n.textContent = text; }

/* ------------------------------------------------------------------ live indicator */
function markLive() {
  state.lastUpdate = Date.now();
  const dot = $("#live-state .pulse-dot");
  if (dot) dot.dataset.state = isConnected() ? "busy" : "down";
}
function updateLive() {
  const dot = $("#live-state .pulse-dot");
  if (!isConnected()) { setText("#live-text", "offline - reconnecting"); if (dot) dot.dataset.state = "down"; return; }
  if (dot) dot.dataset.state = state.lastUpdate && Date.now() - state.lastUpdate < 30000 ? "idle" : "busy";
  setText("#live-text", state.lastUpdate ? `live · updated ${timeAgo(state.lastUpdate / 1000)}` : "live");
}
setInterval(updateLive, 3000);

/* ------------------------------------------------------------------ KPIs */
function renderQueue(q) {
  if (!q) return;
  setText("#kpi-queue", `${q.running} running`);
  setText("#kpi-queue-sub", `${q.queued} queued · send slots ${q.inflight}/${q.limit} · ${q.accepting ? "accepting" : "FULL"}${q.redis ? "" : " · no Redis"}`);
  setText("#tasks-stats", `workers ${q.workers} · interactive ${q.interactive_running}+${q.interactive_queued} · background ${q.background_running}+${q.background_queued}`);
}
function renderGpu(owner, released) {
  setText("#kpi-gpu", owner ? owner : "Gemma (gateway)");
  setText("#kpi-gpu-sub", released ? "GPU handed over by the gateway" : "gateway keeps the GPU");
}
function renderHost(h) {
  if (!h) return;
  const parts = [];
  if (h.cpu_percent !== undefined) parts.push(`CPU ${Math.round(h.cpu_percent)}%`);
  if (h.ram_percent !== undefined) parts.push(`RAM ${Math.round(h.ram_percent)}%`);
  setText("#kpi-host", parts.join(" · ") || "–");
  const disk = h.disk_free !== undefined ? ` · disk free ${fmtBytes(h.disk_free)}` : "";
  setText("#kpi-host-sub", `Elvin up ${dur(h.uptime_s)}${h.proc_rss ? ` · ${fmtBytes(h.proc_rss)} used` : ""}${disk}`);
}
function renderSkillKpi(c) {
  if (!c) return;
  setText("#kpi-skills", `${c.loaded}/${c.total}`);
  setText("#kpi-skills-sub", `loaded · ${c.unloaded} unloaded · ${c.invalid} invalid${c.pending ? ` · ${c.pending} pending` : ""}`);
}
function renderDeviceKpi(browsers, agents) {
  setText("#kpi-devices", String((browsers || 0) + (agents || 0)));
  setText("#kpi-devices-sub", `${browsers || 0} browser(s) · ${agents ?? 0} agent(s)`);
}

/* ------------------------------------------------------------------ ask about this PC + self-healing */
/** The answer's sentences as text that wraps, its measured rows ("  Load   CPU 12%") as a table that can scroll. */
function answerBlocks(lines) {
  const blocks = [];
  let rows = [];
  const flush = () => {
    if (rows.length) blocks.push(el("pre", { class: "overflow-x-auto text-xs font-mono", tabindex: "0", text: rows.join("\n") }));
    rows = [];
  };
  lines.forEach((line) => {
    if (line.startsWith("  ")) { rows.push(line.slice(2)); return; }
    flush();
    if (line) blocks.push(el("p", { class: "text-sm", text: line }));
  });
  flush();
  return blocks;
}
let asking = false;
async function askSystem(question) {
  if (asking) return;
  asking = true;
  const out = $("#ask-output");
  const controls = $$("#ask-chips button, #ask-form button");
  controls.forEach((b) => { b.disabled = true; });
  out.classList.remove("hidden");
  out.textContent = "Measuring… this takes a few seconds.";
  try {
    const r = await api.post("/api/system/ask", { question });
    out.replaceChildren(...answerBlocks(r.lines));
  } catch (e) { out.textContent = e.message; } finally {
    asking = false;
    controls.forEach((b) => { b.disabled = false; });
  }
}
$$("#ask-chips [data-ask]").forEach((b) => b.addEventListener("click", () => askSystem(b.dataset.ask)));
$("#ask-form").addEventListener("submit", (e) => { e.preventDefault(); askSystem($("#ask-input").value.trim()); });

function renderHealing(h) {
  if (!h) return;
  const down = h.incidents.filter((i) => i.state !== "offline").length;
  const [tone, label] = !h.enabled ? ["off", "self-healing is off"] : down ? ["warn", `repairing ${down}`] : ["ok", "self-healing is on"];
  $("#heal-badge").replaceWith(Object.assign(statusBadge(tone, label), { id: "heal-badge" }));
  const rows = h.incidents.map((i) => el("li", { class: "py-2" },
    el("div", { class: "flex flex-wrap items-center gap-2" },
      statusBadge(...({ gave_up: ["bad", "needs you"], offline: ["off", "offline"] }[i.state] || ["warn", `attempt ${i.attempts} of ${i.max_attempts}`])),
      el("span", { class: "font-medium", text: i.name }), el("span", { class: "ml-auto text-xs text-ink-faint", text: timeAgo(i.since) })),
    el("div", { class: "text-xs text-ink-muted break-words", text: `${i.reason}${i.hint ? ` - ${i.hint}` : ""}` })));
  const log = h.history.slice(0, 5).map((line) => el("li", { class: "py-2 flex items-start gap-3" },
    el("span", { class: `min-w-0 flex-1 text-xs break-words ${line.level === "ok" ? "text-ok" : line.level === "error" ? "text-bad" : "text-ink-muted"}`, text: line.message }),
    el("span", { class: "text-xs text-ink-faint", text: timeAgo(line.t) })));
  $("#heal-list").replaceChildren(...(rows.length + log.length ? [...rows, ...log]
    : [el("li", { class: "py-2 text-xs text-ink-muted", text: `Nothing to repair. Elvin looks every ${h.every_s} s at: ${h.watching.join(", ")}.` })]));
}
async function loadHealing() {
  try { renderHealing(await api.get("/api/system/self-heal")); } catch { /* offline: the live badge says so */ }
}
onSync("self_heal", ({ data }) => renderHealing(data));

/* ------------------------------------------------------------------ gemma source */
function renderSource(source) {
  $$("#gemma-switch [data-source]").forEach((b) => b.setAttribute("aria-checked", String(b.dataset.source === source)));
}
$$("#gemma-switch [data-source]").forEach((b) => b.addEventListener("click", async () => {
  const source = b.dataset.source;
  if (b.getAttribute("aria-checked") === "true") return;
  try {
    const r = await api.post("/api/system/gemma-source", { source });
    renderSource(r.gemma_source);
    toast(source === "auto" ? "Gateway Gemma first, Docker as fallback." : "Docker only - the gateway is skipped.", { level: "success", title: "Gemma source" });
  } catch (e) { toast(e.message, { level: "error" }); }
}));

/* ------------------------------------------------------------------ providers + latency */
function liveStatus(p) {
  if (!p) return statusBadge("off", "unknown");
  if (!p.enabled) return statusBadge("off", "off");
  if (p.probe && p.probe.ok === null && p.probe.detail && p.managed) return statusBadge("off", "idle");
  if (!p.available) return statusBadge("bad", p.open_for_s ? `down · retry ${p.open_for_s}s` : "down");
  if (p.probe && p.probe.ok === false) return statusBadge("warn", "probe failed");
  if (!p.last_ok && !(p.probe && p.probe.ok)) return statusBadge("off", "not checked yet");
  return statusBadge("ok", "up");
}
function renderProviders() {
  const body = $("#provider-rows");
  if (!body) return;
  const live = new Map((state.metrics?.providers || state.overview?.providers || []).map((p) => [p.name, p]));
  const stats = state.latency?.providers || {};
  const names = [...new Set([...PROVIDERS.filter((n) => live.has(n) || stats[n]), ...Object.keys(stats)])];
  body.replaceChildren(...names.map((name) => {
    const p = live.get(name);
    const s = stats[name] || {};
    const swatch = el("span", { class: "inline-block size-2.5 rounded-full shrink-0", "aria-hidden": "true" });
    swatch.style.background = colorFor(name);
    const probe = p?.probe || {};
    const probeText = probe.latency_ms !== null && probe.latency_ms !== undefined ? `${fmtMs(probe.latency_ms)} · ${timeAgo(probe.t)}`
      : (probe.detail ? probe.detail.slice(0, 40) : "–");
    const problem = (s.last_error || p?.last_error || "").slice(0, 120);
    return el("tr", {},
      el("td", { class: "py-2 pr-3" }, el("div", { class: "flex items-center gap-2" }, swatch,
        el("div", { class: "min-w-0" }, el("div", { class: "font-medium truncate", text: p?.label || s.label || name }),
          el("div", { class: "text-[11px] text-ink-faint truncate", text: `${name}${p?.model ? " · " + p.model : ""}${p?.cpu ? " · CPU" : ""}` })))),
      el("td", { class: "py-2 pr-3" }, liveStatus(p)),
      el("td", { class: "py-2 pr-3 text-right tabular-nums text-xs", text: probeText, title: probe.detail || "" }),
      el("td", { class: "py-2 pr-3 text-right tabular-nums", text: fmtMs(s.p50_ms) }),
      el("td", { class: "py-2 pr-3 text-right tabular-nums", text: fmtMs(s.p95_ms) }),
      el("td", { class: "py-2 pr-3 text-right tabular-nums", text: pct(s.success_rate) }),
      el("td", { class: "py-2 pr-3 text-right tabular-nums", text: num(s.count) }),
      el("td", { class: "py-2 pr-3 text-right tabular-nums text-xs", text: s.count ? `${num(s.tokens_in)} / ${num(s.tokens_out)}` : "–" }),
      el("td", { class: "py-2 text-xs text-ink-muted max-w-[18rem] truncate", text: problem || "–", title: problem }));
  }));
}

function bucketLabel(iso, hours) {
  const d = new Date(iso);
  return hours > 24 ? d.toLocaleDateString(undefined, { weekday: "short", hour: "2-digit" }) : d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

function baseOptions(t, { stacked = false } = {}) {
  return {
    responsive: true, maintainAspectRatio: false, animation: { duration: 250 },
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { display: true, position: "top", align: "start", labels: { color: t.text, boxWidth: 8, boxHeight: 8, usePointStyle: true, pointStyle: "circle", padding: 14 } },
      tooltip: { backgroundColor: "rgba(8,9,14,.92)", titleColor: "#e9ebf3", bodyColor: "#c9d1e6", padding: 10, cornerRadius: 8, boxPadding: 4, usePointStyle: true },
    },
    scales: {
      x: { stacked, grid: { display: false }, border: { color: t.grid }, ticks: { color: t.text, maxRotation: 0, autoSkip: true, maxTicksLimit: 8 } },
      y: { stacked, beginAtZero: true, grid: { color: t.grid }, border: { display: false }, ticks: { color: t.text, maxTicksLimit: 6 } },
    },
  };
}

function emptyChart(canvasSel, show, message) {
  const canvas = $(canvasSel);
  const holder = canvas.parentElement;
  let note = holder.querySelector(".chart-empty");
  if (!note) {
    note = el("div", { class: "chart-empty absolute inset-0 grid place-items-center text-center text-sm text-ink-muted px-6" });
    holder.append(note);
  }
  note.textContent = message;
  note.classList.toggle("hidden", !show);
  canvas.classList.toggle("invisible", show);
}

function renderCharts() {
  const data = state.latency;
  if (!data || typeof window.Chart !== "function") return;
  const t = theme();
  const metric = $("#lat-metric").value;
  const labels = data.labels.map((iso) => bucketLabel(iso, data.hours));
  const names = Object.keys(data.providers).filter((n) => data.providers[n].count > 0);
  const none = names.length === 0;
  const emptyText = data.kind === "chat" ? "No AI calls in this range yet - switch “Calls” to health probes." : "No data in this range yet.";
  emptyChart("#lat-chart", none, emptyText);
  emptyChart("#calls-chart", none, emptyText);
  const latSets = names.map((n) => {
    const series = data.providers[n].series[metric];
    const filled = series.filter((v) => v !== null).length;
    return { label: data.providers[n].label, data: series, borderColor: colorFor(n), backgroundColor: colorFor(n), borderWidth: 2,
      pointRadius: filled > series.length * 0.6 ? 0 : 4, pointHoverRadius: 5, pointBorderColor: t.surface, pointBorderWidth: 2, tension: 0.25, spanGaps: false };
  });
  const latOpts = baseOptions(t);
  latOpts.plugins.legend.display = latSets.length > 1;
  latOpts.plugins.tooltip.callbacks = { label: (ctx) => `${ctx.dataset.label}: ${ctx.parsed.y === null ? "no calls" : fmtMs(ctx.parsed.y)}` };
  latOpts.scales.y.ticks.callback = (v) => fmtMs(v);
  setText("#lat-chart-title", `${metric === "p95" ? "p95" : "Median (p50)"} latency over time - successful calls only`);
  if (latChart) latChart.destroy();
  latChart = new window.Chart($("#lat-chart"), { type: "line", data: { labels, datasets: latSets }, options: latOpts });

  const callSets = names.map((n) => ({ label: data.providers[n].label, data: data.providers[n].series.count, backgroundColor: colorFor(n),
    borderColor: t.surface, borderWidth: { top: 2 }, borderSkipped: false, borderRadius: 0, maxBarThickness: 18, _success: data.providers[n].series.success }));
  const callOpts = baseOptions(t, { stacked: true });
  callOpts.plugins.legend.display = callSets.length > 1;
  callOpts.plugins.tooltip.callbacks = {
    label: (ctx) => {
      const ok = ctx.dataset._success?.[ctx.dataIndex];
      return `${ctx.dataset.label}: ${ctx.parsed.y} call(s)${ctx.parsed.y ? ` · success ${pct(ok)}` : ""}`;
    },
  };
  callOpts.scales.y.ticks.precision = 0;
  if (callsChart) callsChart.destroy();
  callsChart = new window.Chart($("#calls-chart"), { type: "bar", data: { labels, datasets: callSets }, options: callOpts });

  const kindLabel = { chat: "real AI calls", probe: "health probes", api: "API calls", all: "calls" }[data.kind];
  setText("#lat-note", names.length
    ? `${num(data.total.count)} ${kindLabel} in the last ${data.hours} h · overall success ${pct(data.total.success_rate)} · p50 ${fmtMs(data.total.p50_ms)} · p95 ${fmtMs(data.total.p95_ms)}${data.truncated ? " · (newest rows only)" : ""}`
    : `No ${kindLabel} in the last ${data.hours} h${data.kind === "chat" ? " - switch to health probes to see the provider latency measured every minute." : "."}`);
}

async function loadLatency() {
  const params = { hours: $("#lat-hours").value, kind: $("#lat-kind").value, buckets: Number($("#lat-hours").value) > 24 ? 28 : 24 };
  try {
    state.latency = await api.get(`/api/system/latency${qs(params)}`);
    renderProviders();
    renderCharts();
  } catch (e) { setText("#lat-note", `Could not load latency: ${e.message}`); }
}
["#lat-hours", "#lat-kind"].forEach((s) => $(s).addEventListener("change", loadLatency));
$("#lat-metric").addEventListener("change", renderCharts);

/* ------------------------------------------------------------------ gateway */
async function loadGateway() {
  try {
    const g = await api.get("/api/system/gateway");
    const badge = $("#gw-badge");
    if (!g.reachable) {
      badge.replaceWith(Object.assign(statusBadge("bad", "unreachable"), { id: "gw-badge" }));
      setText("#gw-pcs", "–"); setText("#gw-slots", "–"); setText("#gw-handover", "–");
      $("#gw-backends").replaceChildren(el("li", { class: "py-2 text-ink-muted", text: `The gateway control endpoint (${g.control_url}/status) does not answer. Docker Gemma takes over in auto mode.` }));
      return;
    }
    badge.replaceWith(Object.assign(statusBadge("ok", "reachable"), { id: "gw-badge" }));
    setText("#gw-pcs", `${g.pcs_online}/${g.pcs_total}`);
    setText("#gw-slots", g.slots_total ? `${g.slots_busy}/${g.slots_total}` : "–");
    setText("#gw-handover", `${g.gpu_handover.state}${g.gpu_handover.by ? ` · ${g.gpu_handover.by}` : ""}`);
    $("#gw-backends").replaceChildren(...g.backends.map((b) => el("li", { class: "py-2 flex flex-wrap items-center gap-2" },
      statusBadge(b.online ? "ok" : "off", b.online ? "online" : "offline"),
      el("span", { class: "font-medium", text: b.name }),
      el("span", { class: "text-xs text-ink-faint", text: b.url }),
      el("span", { class: "ml-auto text-xs tabular-nums text-ink-muted", text: `slots ${b.busy_slots}` }),
      b.overloaded ? statusBadge("warn", "overloaded") : null,
      b.handed_over ? statusBadge("brand", "GPU handed over") : null)));
    if (g.cpu_percent !== undefined && g.cpu_percent !== null) $("#gw-backends").append(el("li", { class: "py-2 text-xs text-ink-muted", text: `Gateway computer CPU ${Math.round(g.cpu_percent)}%` }));
  } catch (e) { $("#gw-backends").replaceChildren(el("li", { class: "py-2 text-bad", text: e.message })); }
}

/* ------------------------------------------------------------------ services + disk */
async function loadServices(refresh = false) {
  try {
    const s = await api.get(`/api/system/services${refresh ? "?refresh=true" : ""}`);
    $("#svc-list").replaceChildren(...s.services.map((x) => el("li", { class: "py-2 flex items-start gap-3" },
      x.ok === null ? statusBadge("off", "off") : x.ok ? statusBadge("ok", "ok") : statusBadge("bad", "down"),
      el("div", { class: "min-w-0 flex-1" }, el("div", { class: "font-medium", text: x.name }), el("div", { class: "text-xs text-ink-muted break-words", text: x.detail || "" })),
      el("span", { class: "text-xs tabular-nums text-ink-faint", text: x.latency_ms !== null && x.latency_ms !== undefined ? `${x.latency_ms} ms` : "" }))));
    const d = s.disk || {};
    setText("#disk-title", `Disk usage of data/ - ${fmtBytes(d.bytes || 0)}${d.disk ? ` · drive ${fmtBytes(d.disk.free)} free of ${fmtBytes(d.disk.total)}` : ""}`);
    const max = Math.max(1, ...(d.folders || []).map((f) => f.bytes));
    $("#disk-list").replaceChildren(...(d.folders || []).slice(0, 10).map((f) => {
      const bar = el("i", { class: "block h-full rounded-full bg-brand-500" });
      bar.style.width = `${Math.max(2, Math.round((f.bytes / max) * 100))}%`;
      return el("div", { class: "grid grid-cols-[8rem_1fr_6rem] items-center gap-2" },
        el("span", { class: "truncate", text: f.name }),
        el("span", { class: "h-1.5 rounded-full bg-surface-3 overflow-hidden" }, bar),
        el("span", { class: "text-right tabular-nums text-ink-muted", text: `${fmtBytes(f.bytes)}${f.capped ? "+" : ""}` }));
    }));
  } catch (e) { $("#svc-list").replaceChildren(el("li", { class: "py-2 text-bad", text: e.message })); }
}
$("#svc-refresh").addEventListener("click", () => loadServices(true));

/* ------------------------------------------------------------------ models / runtimes */
function runtimeRow(r) {
  const tone = { running: "ok", starting: "brand", stopping: "warn", error: "bad" }[r.state] || "off";
  return el("li", { class: "py-2 flex flex-wrap items-center gap-2" },
    statusBadge(tone, r.state),
    el("span", { class: "font-medium", text: r.label }),
    el("span", { class: "text-[11px] text-ink-faint", text: `${r.feature} · GPU ${r.gpu}${["embed", "rerank"].includes(r.name) && r.state === "running" ? ` · on the ${r.device.toUpperCase()}` : ""}${r.inflight ? ` · ${r.inflight} in use` : ""}${r.state === "running" && r.uptime_s ? ` · up ${dur(r.uptime_s)}` : ""}${r.last_used_ago_s !== null && r.last_used_ago_s !== undefined ? ` · used ${dur(r.last_used_ago_s)} ago` : ""}` }),
    !r.configured ? el("span", { class: "basis-full text-xs text-ink-muted", text: `Unavailable: ${r.reason}` }) : null,
    r.last_error ? el("span", { class: "basis-full text-xs text-bad", text: r.last_error }) : null);
}
function renderRuntimes(list) { if (list) $("#runtime-list").replaceChildren(...list.map(runtimeRow)); }
async function loadModels(refresh = false) {
  try {
    const m = await api.get(`/api/system/models${refresh ? "?refresh=true" : ""}`);
    renderRuntimes(m.runtimes);
    renderGpu(m.gpu_owner, m.gpu_released);
    $("#dmr-list").replaceChildren(...(m.dmr.length ? m.dmr.map((r) => el("li", { class: "flex gap-2" }, statusBadge("ok", "loaded"), el("span", { class: "font-mono", text: r.model }), el("span", { class: "text-ink-faint", text: r.detail })))
      : [el("li", { class: "text-ink-muted", text: "No model loaded in Docker Model Runner (models load on first use and unload when idle), or Docker is not reachable." })]));
    const gpus = m.gpu.devices;
    const mem = m.gpu.memory;
    const gb = (mb) => (mb / 1024).toFixed(1);
    $("#gpu-list").replaceChildren(...[
      el("li", { text: `Owner: ${m.gpu.owner}${m.gpu.released ? " (handed over by the gateway)" : ""}` }),
      mem ? el("li", { class: "tabular-nums", text: `Memory: ${gb(mem.used_mb)}${mem.total_mb ? ` / ${gb(mem.total_mb)}` : ""} GB used · ${gb(mem.shared_mb)} GB in system RAM${mem.free_mb !== null ? ` · ${gb(Math.max(0, mem.free_mb))} GB free` : ""}` }) : null,
      ...(gpus === null ? (mem ? [] : [el("li", { class: "text-ink-muted", text: "No GPU details on this computer (nvidia-smi or the Windows GPU counters)." })])
        : gpus.map((g) => el("li", { class: "tabular-nums", text: `${g.name} · ${Math.round(g.util_percent ?? 0)}% busy · ${Math.round(g.mem_used_mb ?? 0)} / ${Math.round(g.mem_total_mb ?? 0)} MB · ${Math.round(g.temp_c ?? 0)} °C · ${Math.round(g.power_w ?? 0)} W` })))].filter(Boolean));
    $("#model-events").replaceChildren(...(m.events.length ? m.events.map((ev) => el("li", { text: `${new Date(ev.t * 1000).toLocaleTimeString()}  ${ev.message}` }))
      : [el("li", { class: "text-ink-muted", text: "No load/unload events since the app started." })]));
  } catch (e) { $("#runtime-list").replaceChildren(el("li", { class: "py-2 text-bad", text: e.message })); }
}
$("#models-refresh").addEventListener("click", () => loadModels(true));

/* ------------------------------------------------------------------ tasks */
const jobBars = new Map();
function jobRow(j) {
  const active = ["queued", "running", "waiting"].includes(j.status);
  const tone = { running: "brand", queued: "off", waiting: "warn", succeeded: "ok", failed: "bad", dead: "bad", cancelled: "off" }[j.status] || "off";
  const bar = el("i", { class: "block h-full rounded-full bg-gradient-to-r from-brand-400 to-accent transition-all duration-500" });
  bar.style.width = `${Math.round((j.progress || 0) * 100)}%`;
  jobBars.set(j.id, bar);
  const cancel = active ? el("button", { title: "Stop this task", class: "btn-ghost btn-xs text-bad", type: "button", text: "Cancel" }) : null;
  cancel?.addEventListener("click", async () => {
    if (!(await confirmDialog("Stop this job?", `“${j.title}” will be cancelled on every device. Work already done is kept.`, { danger: true, okLabel: "Stop job" }))) return;
    try { await api.post(`/api/jobs/${j.id}/cancel`, {}); toast("Cancel requested.", { level: "info" }); } catch (e) { toast(e.message, { level: "error" }); }
  });
  const when = j.finished_at || j.started_at || j.created_at;
  return el("div", { class: "py-2.5 flex flex-col gap-1.5" },
    el("div", { class: "flex flex-wrap items-center gap-2" },
      statusBadge(tone, j.status),
      el("span", { class: "font-medium truncate max-w-[26rem]", text: j.title || j.kind }),
      el("span", { class: "text-[11px] text-ink-faint font-mono", text: `${j.kind} · ${j.id.slice(0, 8)}${j.attempts > 1 ? ` · try ${j.attempts}/${j.max_attempts}` : ""}` }),
      el("span", { class: "ml-auto text-[11px] text-ink-faint", text: timeAgo(when) }), cancel),
    active ? el("div", { class: "h-1.5 rounded-full bg-surface-3 overflow-hidden" }, bar) : null,
    j.error && !active ? el("div", { class: "text-xs text-bad break-words", text: j.error.slice(0, 300) }) : null);
}
const jobs = liveList({ container: $("#job-list"), url: "/api/jobs", params: { status: "queued,running,waiting" }, render: jobRow, limit: 15,
  empty: "No jobs here - the queue is idle." });
const reloadJobs = debounce(() => jobs.reload(), 500);
$$("#job-filter [data-status]").forEach((b) => b.addEventListener("click", () => {
  $$("#job-filter [data-status]").forEach((x) => x.setAttribute("aria-selected", String(x === b)));
  jobs.setParams({ status: b.dataset.status });
}));
on("job.start", reloadJobs);
on("job.done", reloadJobs);
on("job.progress", (j) => { const bar = jobBars.get(j.job_id); if (bar) bar.style.width = `${Math.round((j.progress || 0) * 100)}%`; });

/* ------------------------------------------------------------------ skills */
function renderSkillCounts(c) {
  if (!c) return;
  renderSkillKpi(c);
  const tile = (label, value, tone) => el("div", { class: "rounded-xl bg-surface-2/60 p-2" }, el("div", { class: `text-lg font-semibold tabular-nums ${tone}`, text: String(value) }), el("div", { class: "text-[11px] text-ink-muted", text: label }));
  $("#skill-counts").replaceChildren(tile("loaded", c.loaded, "text-ok"), tile("unloaded", c.unloaded, ""), tile("invalid", c.invalid, c.invalid ? "text-bad" : ""), tile("pending", c.pending, c.pending ? "text-warn" : ""));
}
function skillRow(s) {
  const tone = { loaded: "ok", unloaded: "off", invalid: "bad", tampered: "bad", pending: "warn" }[s.status] || "off";
  return el("div", { class: "py-2 flex flex-wrap items-center gap-2 text-sm" },
    statusBadge(tone, s.status),
    el("span", { class: "font-medium", text: s.title || s.name }),
    el("span", { class: "text-[11px] text-ink-faint font-mono", text: `${s.name} v${s.version}${s.builtin ? " · built-in" : ""}` }),
    el("span", { class: "ml-auto text-[11px] text-ink-faint", text: s.usage_count ? `used ${s.usage_count}× · ${timeAgo(s.last_used_at)}` : "never used" }),
    s.verify_error ? el("div", { class: "basis-full text-xs text-bad", text: s.verify_error }) : null);
}
const skills = liveList({ container: $("#skill-list"), url: "/api/system/skills", render: skillRow, entity: "skill", limit: 30,
  empty: "No skills registered yet.", onLoaded: (page) => renderSkillCounts(page.counts) });
$("#skill-status").addEventListener("change", (e) => skills.setParams({ status: e.target.value }));

/* ------------------------------------------------------------------ devices */
function renderDevices(d) {
  if (!d) return;
  renderDeviceKpi(d.browsers_online, d.agents_online);
  $("#browser-list").replaceChildren(...(d.browsers.length ? d.browsers.map((b) => el("li", { class: "py-2 flex items-center gap-2" },
    statusBadge("ok", "online"), el("span", { class: "font-medium", text: b.label }), el("span", { class: "text-xs text-ink-faint", text: b.ip }),
    el("span", { class: "ml-auto text-xs text-ink-muted", text: `${b.tabs} tab(s) · since ${timeAgo(b.since)}` })))
    : [el("li", { class: "py-2 text-ink-muted", text: "No live browser connection." })]));
  $("#agent-list").replaceChildren(...(d.agents.length ? d.agents.map((a) => el("li", { class: "py-2 flex items-center gap-2" },
    a.blocked ? statusBadge("bad", "blocked") : a.online ? statusBadge("ok", "online") : statusBadge("off", "offline"),
    el("span", { class: "font-medium", text: a.name }), el("span", { class: "text-xs text-ink-faint", text: `${a.kind} · ${a.os || "?"}${a.hostname ? " · " + a.hostname : ""}` }),
    el("span", { class: "ml-auto text-xs text-ink-muted", text: a.last_seen_at ? `seen ${timeAgo(a.last_seen_at)}` : "never seen" })))
    : [el("li", { class: "py-2 text-ink-muted", text: "No device agent paired yet (up to 10 devices)." })]));
}
const reloadDevices = debounce(async () => { try { renderDevices(await api.get("/api/system/devices")); } catch { /* offline */ } }, 600);

/* ------------------------------------------------------------------ activity feed */
const feed = { next: null, oldest: Infinity, keep: 200 }; // paging of the older lines
function addActivity(line, older = false) {
  const box = $("#activity");
  if (!box) return;
  const tone = { step: "text-[#8be9fd]", warn: "text-[#f5c26b]", error: "text-[#ff7b7b]", ok: "text-[#7ee2a8]" }[line.level] || "";
  const stick = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  box[older ? "prepend" : "append"](el("div", { class: "flex gap-2 leading-5" },
    el("span", { class: "text-[#7d849c] shrink-0", text: new Date((line.t || Date.now() / 1000) * 1000).toTimeString().slice(0, 8) }),
    el("span", { class: "text-[#7c8bff] shrink-0", text: `[${(line.source || "sys").slice(0, 12)}]` }),
    el("span", { class: `break-all ${tone}`, text: line.message })));
  while (!older && box.childElementCount > feed.keep) box.firstElementChild.remove();
  if (stick && !older) box.scrollTop = box.scrollHeight;
}
async function loadActivity() {
  try {
    const page = await api.get("/api/terminal?limit=40");
    $("#activity").replaceChildren();
    page.items.slice().reverse().forEach((l) => addActivity(l));
    Object.assign(feed, { next: page.next_offset, oldest: Math.min(...page.items.map((l) => l.id)), keep: 200 });
    $("#activity-older").classList.toggle("hidden", feed.next === null);
  } catch { /* ignore */ }
}
$("#activity-older").addEventListener("click", async (e) => {
  e.target.disabled = true;
  try {
    const box = $("#activity");
    const page = await api.get(`/api/terminal?limit=100&offset=${feed.next}`);
    const height = box.scrollHeight;
    const fresh = page.items.filter((l) => l.id < feed.oldest); // new lines moved the pages meanwhile
    fresh.forEach((l) => addActivity(l, true));
    Object.assign(feed, { next: page.next_offset, oldest: Math.min(feed.oldest, ...fresh.map((l) => l.id)), keep: feed.keep + fresh.length });
    box.scrollTop += box.scrollHeight - height;
    e.target.classList.toggle("hidden", feed.next === null);
  } catch (err) { toast(err.message, { level: "error" }); }
  e.target.disabled = false;
});

/* ------------------------------------------------------------------ overview + live metrics */
async function loadOverview() {
  try {
    const o = await api.get("/api/system/overview");
    state.overview = o;
    renderQueue(o.queue);
    renderGpu(o.gpu_owner, o.gpu_released);
    renderHost(o.host);
    renderSkillKpi(o.skills);
    renderSource(o.gemma_source);
    renderDevices(o.devices);
    renderRuntimes(o.runtimes);
    renderProviders();
    markLive();
  } catch (e) { toast(`System overview: ${e.message}`, { level: "error" }); }
}
on("system.metrics", (m) => {
  state.metrics = m;
  if (m.queue) renderQueue(m.queue);
  renderGpu(m.gpu_owner, m.gpu_released);
  renderHost(m.host);
  renderSource(m.gemma_source);
  renderDeviceKpi(m.browsers_online, m.agents_online);
  if (state.overview && m.runtimes) {
    const byName = new Map(m.runtimes.map((r) => [r.name, r]));
    state.overview.runtimes = state.overview.runtimes.map((r) => ({ ...r, ...(byName.get(r.name) || {}) }));
    renderRuntimes(state.overview.runtimes);
  }
  renderProviders();
  markLive();
});
on("queue", (q) => { renderQueue(q); markLive(); });
on("terminal", (line) => {
  addActivity(line);
  if (line.source === "models") loadModels();
});
on("presence", reloadDevices);
on("connection", ({ connected }) => { updateLive(); if (connected) { loadOverview(); reloadJobs(); } });
onSync("system", (msg) => { if (msg.data?.gemma_source) renderSource(msg.data.gemma_source); });

$("#probe-now").addEventListener("click", async (e) => {
  const b = e.currentTarget;
  b.disabled = true;
  try {
    const r = await api.post("/api/system/probe", {});
    const up = r.results.filter((x) => x.ok === true).length;
    const probed = r.results.filter((x) => x.ok !== null).length;
    toast(`${up}/${probed} providers answered (the others are off or not loaded).`, { level: up === probed ? "success" : "warn", title: "Probe" });
    await loadOverview();
    await loadLatency();
  } catch (err) { toast(err.message, { level: "error" }); } finally { b.disabled = false; }
});
$("#refresh-all").addEventListener("click", () => refreshAll(true));

function refreshAll(force = false) {
  loadOverview(); loadLatency(); loadGateway(); loadServices(force); loadModels(force); loadHealing(); jobs.reload(); skills.reload();
}

// Charts follow the light/dark theme (their colours are selected per mode, not flipped).
new MutationObserver(() => renderCharts()).observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });

const every = (ms, fn) => setInterval(() => { if (document.visibilityState === "visible") fn(); }, ms);
every(Number(root?.dataset.probeS || 60) * 1000, loadLatency);
every(15000, loadGateway);
every(30000, () => loadServices(false));
every(30000, () => loadModels(false));

refreshAll();
loadActivity();
