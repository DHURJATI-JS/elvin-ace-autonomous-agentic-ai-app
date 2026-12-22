/*! Elvin Ace - code-loadtest.js: Locust load tests - endpoints form, presets, start/stop, live Chart.js charts
    (throughput, response time, users), per-endpoint results, failures and the runs history (live across devices). */
import { api } from "../core/api.js";
import { $, busy, confirmDialog, dialog, el, promptDialog, timeAgo, toast, smooth } from "../core/ui.js";
import { on, onSync } from "../core/realtime.js";
import { liveList } from "../core/list.js";
import { download, fmtTime, page, statusBadge, toastError } from "./code-common.js";

const P = page();
const root = $("#lt-root");
const LIM = {
  users: Number(root.dataset.maxUsers || 500), rate: Number(root.dataset.maxRate || 100),
  minDur: Number(root.dataset.minDuration || 5), maxDur: Number(root.dataset.maxDuration || 1800),
  endpoints: Number(root.dataset.maxEndpoints || 30), weight: Number(root.dataset.maxWeight || 100),
};
const METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"];
const BODY_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
const ACTIVE = new Set(["queued", "running"]);

let current = null; // the run shown on the right
let points = []; // its time series
let presets = [];
const rowApi = new WeakMap();

/* ------------------------------------------------------------------ endpoints form */
const epBox = $("#lt-endpoints");

function endpointRow(ep = {}) {
  const method = el("select", { title: "GET reads, POST sends data", class: "input h-8 text-xs w-[5.6rem] shrink-0 px-2", "aria-label": "HTTP method" },
    METHODS.map((m) => el("option", { value: m, text: m })));
  method.value = METHODS.includes(ep.method) ? ep.method : "GET";
  const path = el("input", { title: "The address on the server, starting with /", class: "input h-8 text-xs font-mono flex-1 min-w-0", placeholder: "/path", maxlength: "500", "aria-label": "Path", spellcheck: "false" });
  path.value = ep.path || "/";
  const weight = el("input", { class: "input h-8 text-xs w-16 shrink-0 tabular-nums px-2", type: "number", min: "1", max: String(LIM.weight), step: "1", "aria-label": "Weight", title: `Weight (1-${LIM.weight})` });
  weight.value = String(ep.weight || 1);
  const share = el("span", { class: "text-[11px] text-ink-faint w-9 text-right shrink-0 tabular-nums", title: "Share of the requests" });
  const remove = el("button", { class: "btn-icon size-8 shrink-0", type: "button", "aria-label": "Remove endpoint", title: "Remove" }, "✕");
  const name = el("input", { title: "How this address is called in the results", class: "input h-8 text-xs flex-1 min-w-0", placeholder: "Name in the results (optional)", maxlength: "80", "aria-label": "Endpoint name" });
  name.value = ep.name || "";
  const bodyToggle = el("button", { title: "Add the data that is sent with the request", class: "btn-ghost btn-xs shrink-0", type: "button", "aria-expanded": "false" }, "JSON body");
  const body = el("textarea", { title: "The data sent with the request, as JSON", class: "input text-xs font-mono hidden", rows: "3", placeholder: '{"name": "test"}', "aria-label": "JSON request body", spellcheck: "false" });
  if (ep.body !== undefined && ep.body !== null && ep.body !== "") {
    body.value = typeof ep.body === "string" ? ep.body : JSON.stringify(ep.body, null, 2);
    body.classList.remove("hidden");
    bodyToggle.setAttribute("aria-expanded", "true");
  }
  const row = el("div", { class: "rounded-xl border border-line p-2 space-y-1.5 bg-surface-0/40 animate-fade" },
    el("div", { class: "flex items-center gap-1.5" }, method, path, weight, share, remove),
    el("div", { class: "flex items-center gap-1.5" }, name, bodyToggle),
    body);
  const syncBody = () => {
    const can = BODY_METHODS.has(method.value);
    bodyToggle.classList.toggle("hidden", !can);
    if (!can) body.classList.add("hidden");
  };
  method.addEventListener("change", syncBody);
  bodyToggle.addEventListener("click", () => {
    body.classList.toggle("hidden");
    bodyToggle.setAttribute("aria-expanded", body.classList.contains("hidden") ? "false" : "true");
    if (!body.classList.contains("hidden")) body.focus();
  });
  remove.addEventListener("click", () => { row.remove(); updateEndpointsUi(); });
  weight.addEventListener("input", updateShares);
  syncBody();
  rowApi.set(row, {
    share, weight, path,
    get: () => ({
      method: method.value, path: path.value.trim(), weight: Number(weight.value || 1), name: name.value.trim(),
      body: BODY_METHODS.has(method.value) && body.value.trim() ? body.value.trim() : null,
    }),
  });
  return row;
}

function rows() { return [...epBox.children].filter((r) => rowApi.has(r)); }

function updateShares() {
  const list = rows();
  const total = list.reduce((sum, r) => sum + Math.max(0, Number(rowApi.get(r).weight.value) || 0), 0);
  for (const r of list) {
    const w = Math.max(0, Number(rowApi.get(r).weight.value) || 0);
    rowApi.get(r).share.textContent = total ? `${Math.round((w / total) * 100)}%` : "";
  }
}

function updateEndpointsUi() {
  const list = rows();
  $("#lt-add-ep").disabled = list.length >= LIM.endpoints;
  list.forEach((r) => { r.querySelector("button[aria-label='Remove endpoint']").classList.toggle("invisible", list.length <= 1); });
  updateShares();
}

function setEndpoints(list) {
  epBox.replaceChildren(...(list?.length ? list : [{ method: "GET", path: "/", weight: 1 }]).map(endpointRow));
  updateEndpointsUi();
}

$("#lt-add-ep").addEventListener("click", () => {
  if (rows().length >= LIM.endpoints) return;
  const row = endpointRow({ method: "GET", path: "/", weight: 1 });
  epBox.append(row);
  updateEndpointsUi();
  rowApi.get(row).path.focus();
});

function readForm() {
  return {
    target: $("#lt-target").value.trim(), name: $("#lt-name").value.trim(),
    users: Number($("#lt-users").value), spawn_rate: Number($("#lt-rate").value),
    duration_s: Number($("#lt-duration").value), wait: $("#lt-wait").value, verify_tls: $("#lt-verify").checked,
    endpoints: rows().map((r) => rowApi.get(r).get()),
  };
}

function fillForm(cfg = {}, target = "", name = "") {
  $("#lt-target").value = target || "";
  $("#lt-name").value = name || "";
  $("#lt-users").value = String(cfg.users ?? 10);
  $("#lt-rate").value = String(cfg.spawn_rate ?? 5);
  $("#lt-duration").value = String(cfg.duration_s ?? 60);
  $("#lt-wait").value = cfg.wait || "short";
  $("#lt-verify").checked = cfg.verify_tls !== false;
  setEndpoints(cfg.endpoints);
}

function clientProblem(body) {
  if (!body.target) return ["Enter the target address, e.g. http://127.0.0.1:8000", "#lt-target"];
  if (!/^https?:\/\//i.test(body.target)) return ["The target must start with http:// or https://", "#lt-target"];
  if (!Number.isInteger(body.users) || body.users < 1 || body.users > LIM.users) return [`Users must be between 1 and ${LIM.users}.`, "#lt-users"];
  const maxRate = Math.min(body.users, LIM.rate);
  if (!(body.spawn_rate > 0) || body.spawn_rate > maxRate) return [`Spawn rate must be above 0 and at most ${maxRate} per second.`, "#lt-rate"];
  if (!Number.isInteger(body.duration_s) || body.duration_s < LIM.minDur || body.duration_s > LIM.maxDur) return [`Duration must be between ${LIM.minDur} and ${LIM.maxDur} seconds.`, "#lt-duration"];
  for (const [i, ep] of body.endpoints.entries()) {
    if (!ep.path.startsWith("/") || ep.path.startsWith("//")) return [`Endpoint ${i + 1}: the path must start with /`, null];
    if (!Number.isInteger(ep.weight) || ep.weight < 1 || ep.weight > LIM.weight) return [`Endpoint ${i + 1}: weight must be between 1 and ${LIM.weight}.`, null];
    if (ep.body) { try { JSON.parse(ep.body); } catch { return [`Endpoint ${i + 1}: the body is not valid JSON.`, null]; } }
  }
  return null;
}

/* ------------------------------------------------------------------ start / stop */
$("#lt-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = readForm();
  const problem = clientProblem(body);
  if (problem) {
    toast(problem[0], { level: "warn" });
    if (problem[1]) $(problem[1])?.focus();
    return;
  }
  const cb = el("input", { title: "Needed before the test can start", type: "checkbox", class: "size-4 mt-0.5 shrink-0 accent-brand-500", id: "lt-authorised" });
  const summary = el("div", { class: "space-y-3 text-sm" },
    el("ul", { class: "list-disc pl-5 text-ink space-y-0.5" },
      [`Target: ${body.target}`, `${body.users} users, ${body.spawn_rate} new per second`, `Duration: ${body.duration_s} s`,
        `${body.endpoints.length} endpoint(s): ${body.endpoints.slice(0, 4).map((x) => `${x.method} ${x.path}`).join(", ")}${body.endpoints.length > 4 ? "…" : ""}`]
        .map((t) => el("li", { text: t }))),
    el("label", { class: "flex items-start gap-2 text-ink cursor-pointer", for: "lt-authorised" }, cb,
      el("span", { text: "I own this system or am explicitly authorised to load-test it, and I accept that the test may slow it down or make it fail while it runs." })));
  const pending = dialog({ title: "Start the load test?", body: summary, tone: "warn",
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Start load test", value: true, kind: "danger" }] });
  const startBtn = cb.closest(".dialog")?.querySelector(".dialog-foot .btn-danger");
  if (startBtn) {
    startBtn.disabled = true;
    cb.addEventListener("change", () => { startBtn.disabled = !cb.checked; });
  }
  const ok = await pending;
  if (ok !== true || !cb.checked) return;
  const btn = $("#lt-start");
  busy(btn, true, "Starting…");
  try {
    const test = await api.post(`/api/code/projects/${P.projectId}/loadtests`, { ...body, authorised: true });
    show(test);
    toast("Load test queued - live charts start in a few seconds.", { level: "success" });
  } catch (err) {
    toastError(err, "Could not start the load test");
  } finally {
    busy(btn, false);
    setButtons();
  }
});

$("#lt-stop").addEventListener("click", async () => {
  if (!current) return;
  try {
    await api.post(`/api/code/loadtests/${current.id}/stop`, {});
    toast("Stopping the load test - partial results are kept.", { level: "info" });
  } catch (err) { toastError(err, "Could not stop"); }
});

function setButtons() {
  const active = current && ACTIVE.has(current.status);
  $("#lt-stop").classList.toggle("hidden", !active);
  $("#lt-start").disabled = !!active;
}

/* ------------------------------------------------------------------ charts */
const PALETTE = {
  light: { s1: "#257de0", s2: "#f47230", bad: "#dc3c3d", grid: "#e3e5ef", text: "#545b70", guide: "#8a90a3", surface: "#ffffff" },
  dark: { s1: "#338ced", s2: "#e76624", bad: "#dc3c3d", grid: "#232838", text: "#a1a7bb", guide: "#6b7189", surface: "#0f1118" },
};
const tone = () => (document.documentElement.classList.contains("dark") ? PALETTE.dark : PALETTE.light);
const charts = {};
const fmtSec = (s) => (s >= 60 ? `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, "0")}` : `${Math.round(s)}s`);
const fmtNum = (v, digits = 1) => (v === null || v === undefined || Number.isNaN(v) ? "-" : Number(v).toLocaleString(undefined, { maximumFractionDigits: digits }));

const crosshair = {
  id: "ltCrosshair",
  afterDatasetsDraw(chart) {
    const active = chart.tooltip?.getActiveElements?.() || [];
    if (!active.length) return;
    const { ctx, chartArea } = chart;
    ctx.save();
    ctx.strokeStyle = tone().guide;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(active[0].element.x, chartArea.top);
    ctx.lineTo(active[0].element.x, chartArea.bottom);
    ctx.stroke();
    ctx.restore();
  },
};

const SPECS = {
  rps: { canvas: "#lt-chart-rps", legend: true, unit: "/s", series: [
    { key: "rps", label: "Requests/s", color: "s1" }, { key: "fail_s", label: "Failures/s", color: "bad" }] },
  rt: { canvas: "#lt-chart-rt", legend: true, unit: " ms", series: [
    { key: "p50", label: "Median (p50)", color: "s1" }, { key: "p95", label: "p95", color: "s2" }] },
  users: { canvas: "#lt-chart-users", legend: false, unit: " users", integer: true, series: [
    { key: "users", label: "Users", color: "s1" }] },
};

function buildCharts() {
  if (typeof window.Chart !== "function") return;
  const c = tone();
  for (const [name, spec] of Object.entries(SPECS)) {
    charts[name]?.destroy();
    const canvas = $(spec.canvas);
    if (!canvas) continue;
    charts[name] = new window.Chart(canvas, {
      type: "line",
      data: { datasets: spec.series.map((s) => ({
        label: s.label, data: [], borderColor: c[s.color], backgroundColor: c[s.color], borderWidth: 2,
        pointRadius: 0, pointHoverRadius: 4, pointHoverBorderWidth: 2, pointHoverBorderColor: c.surface,
        borderCapStyle: "round", borderJoinStyle: "round", tension: 0.2, spanGaps: true,
      })) },
      options: {
        responsive: true, maintainAspectRatio: false, animation: false, parsing: false, normalized: true,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: { display: spec.legend, position: "top", align: "end",
            labels: { color: c.text, usePointStyle: true, pointStyle: "line", boxWidth: 18, font: { size: 11 } } },
          tooltip: { callbacks: {
            title: (items) => (items.length ? `at ${fmtSec(items[0].parsed.x)}` : ""),
            label: (item) => ` ${item.dataset.label}: ${fmtNum(item.parsed.y, spec.integer ? 0 : 1)}${spec.unit}`,
          } },
        },
        scales: {
          x: { type: "linear", min: 0, grid: { color: c.grid, lineWidth: 1 }, border: { display: false },
            ticks: { color: c.text, font: { size: 11 }, maxTicksLimit: 8, precision: 0, callback: (v) => fmtSec(v) } },
          y: { beginAtZero: true, grid: { color: c.grid, lineWidth: 1 }, border: { display: false },
            ticks: { color: c.text, font: { size: 11 }, maxTicksLimit: 5, precision: spec.integer ? 0 : undefined,
              callback: (v) => fmtNum(v, spec.integer ? 0 : 1) } },
        },
      },
      plugins: [crosshair],
    });
  }
  drawCharts();
}

let drawPending = false;
function drawCharts() {
  if (drawPending) return;
  drawPending = true;
  requestAnimationFrame(() => {
    drawPending = false;
    for (const [name, spec] of Object.entries(SPECS)) {
      const chart = charts[name];
      if (!chart) continue;
      spec.series.forEach((s, i) => {
        chart.data.datasets[i].data = points.map((p) => ({ x: p.t, y: p[s.key] ?? null }));
      });
      chart.update("none");
    }
  });
}

new MutationObserver(() => buildCharts()).observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });

/* ------------------------------------------------------------------ current run */
function kpi(label, value, note = null) {
  return el("div", { class: "rounded-xl border border-line bg-surface-0/40 px-3 py-2 min-w-0" },
    el("dt", { class: "text-[11px] text-ink-faint truncate", text: label }),
    el("dd", { class: "text-lg font-semibold tabular-nums truncate", text: value, title: value }),
    note ? el("dd", { class: "mt-0.5" }, note) : null);
}

function renderKpis() {
  const box = $("#lt-kpis");
  if (!current) { box.replaceChildren(); return; }
  const final = !ACTIVE.has(current.status) && current.stats && Object.keys(current.stats).length;
  const last = points[points.length - 1] || {};
  const s = current.stats || {};
  const requests = final ? s.requests : last.requests;
  const failures = final ? s.failures : last.failures;
  const ratio = requests ? (failures || 0) / requests : 0;
  const failBadge = failures ? el("span", { class: "badge badge-bad text-[10.5px]", text: `⚠ ${(ratio * 100).toFixed(ratio < 0.01 ? 2 : 1)}%` }) : null;
  box.replaceChildren(
    kpi("Requests", fmtNum(requests, 0)),
    kpi("Failures", fmtNum(failures, 0), failBadge),
    kpi(final ? "Req/s (avg)" : "Req/s (now)", fmtNum(final ? s.rps : last.rps, 1)),
    kpi("Median", (final ? s.p50 ?? s.median_ms : last.p50) == null ? "-" : `${fmtNum(final ? s.p50 ?? s.median_ms : last.p50, 0)} ms`),
    kpi("p95", (final ? s.p95 : last.p95) == null ? "-" : `${fmtNum(final ? s.p95 : last.p95, 0)} ms`),
    kpi(final ? "Peak users" : "Users", fmtNum(final ? current.config?.users : last.users, 0)));
}

function renderProgress() {
  const bar = $("#lt-progress-bar");
  const duration = Number(current?.config?.duration_s || 0);
  const last = points[points.length - 1];
  let pct = 0;
  if (current && !ACTIVE.has(current.status)) pct = current.status === "done" ? 100 : Math.min(100, ((last?.t || 0) / (duration || 1)) * 100);
  else if (last && duration) pct = Math.min(99, (last.t / duration) * 100);
  bar.style.width = `${pct}%`;
  $("#lt-progress").setAttribute("aria-valuenow", String(Math.round(pct)));
  let text = "";
  if (current && ACTIVE.has(current.status)) {
    text = last ? `${fmtSec(last.t)} of ${fmtSec(duration)}` : current.status === "queued" ? "waiting for a worker…" : "starting Locust…";
  } else if (current?.status === "done") text = `completed · ${fmtSec(duration)} run`;
  else if (current?.status === "stopped") text = last ? `stopped after ${fmtSec(last.t)}` : "stopped";
  else if (current?.status === "failed") text = "failed";
  $("#lt-elapsed").textContent = text;
}

function renderEndpoints() {
  const body = $("#lt-endpoint-rows");
  const list = current?.endpoints || [];
  if (!list.length) {
    body.replaceChildren(el("tr", {}, el("td", { class: "px-2.5 py-3 text-ink-faint", colspan: "9",
      text: current && ACTIVE.has(current.status) ? "Per-endpoint statistics appear when the test ends." : "No results yet." })));
    return;
  }
  const cell = (v, right = true) => el("td", { class: `px-2.5 py-1.5 ${right ? "text-right" : ""}`, text: v });
  const ms = (v) => (v === null || v === undefined ? "-" : `${fmtNum(v, 0)} ms`);
  body.replaceChildren(...list.map((e) => el("tr", {},
    cell(e.method || "-", false), el("td", { class: "cell-text px-2.5 py-1.5 font-mono", text: e.name }),
    cell(fmtNum(e.requests, 0)),
    el("td", { class: `px-2.5 py-1.5 text-right ${e.failures ? "text-bad font-medium" : ""}`, text: e.failures ? `${fmtNum(e.failures, 0)} (${(e.fail_ratio * 100).toFixed(1)}%)` : "0" }),
    cell(ms(e.median_ms)), cell(ms(e.p95)), cell(ms(e.p99)), cell(ms(e.max_ms)), cell(fmtNum(e.rps, 1)))));
}

function renderFailures() {
  const list = current?.failures || [];
  $("#lt-failures").classList.toggle("hidden", !list.length);
  $("#lt-failure-rows").replaceChildren(...list.slice(0, 50).map((f) => el("li", { class: "rounded-lg border border-bad/25 bg-bad/5 px-2.5 py-1.5" },
    el("span", { class: "font-medium tabular-nums", text: `${f.occurrences}× ` }),
    el("span", { class: "font-mono", text: `${f.method} ${f.name}` }),
    el("div", { class: "text-ink-muted break-all", text: f.error }))));
}

function show(test) {
  current = test;
  points = (test.history || []).slice();
  $("#lt-cur-title").textContent = test.name || `Load test #${test.id}`;
  $("#lt-cur-status").replaceChildren(statusBadge(test.status));
  $("#lt-cur-target").textContent = test.target || "";
  const err = $("#lt-cur-error");
  err.textContent = test.error || "";
  err.classList.toggle("hidden", !test.error);
  err.classList.toggle("alert-error", test.status === "failed");
  err.classList.toggle("alert-warn", test.status !== "failed");
  const cfg = test.config || {};
  $("#lt-config-line").textContent = cfg.users ? `${cfg.users} users · ${cfg.spawn_rate}/s · ${cfg.duration_s} s · ${(cfg.endpoints || []).length} endpoint(s)${test.finished_at ? ` · ended ${fmtTime(test.finished_at)}` : ""}` : "";
  const final = !ACTIVE.has(test.status);
  $("#lt-cur-csv").classList.toggle("hidden", !(final && test.endpoints?.length));
  $("#lt-cur-hcsv").classList.toggle("hidden", !(final && test.history?.length));
  setButtons();
  renderKpis();
  renderProgress();
  renderEndpoints();
  renderFailures();
  drawCharts();
  const url = new URL(location.href);
  if (url.searchParams.get("test") !== String(test.id)) {
    url.searchParams.set("test", String(test.id));
    history.replaceState(null, "", url);
  }
}

function clearCurrent() {
  current = null;
  points = [];
  $("#lt-cur-title").textContent = "No load test selected";
  $("#lt-cur-status").replaceChildren();
  $("#lt-cur-target").textContent = "";
  $("#lt-cur-error").classList.add("hidden");
  $("#lt-config-line").textContent = "";
  $("#lt-cur-csv").classList.add("hidden");
  $("#lt-cur-hcsv").classList.add("hidden");
  setButtons();
  renderKpis();
  renderProgress();
  renderEndpoints();
  renderFailures();
  drawCharts();
}

async function loadTest(id) {
  try { show(await api.get(`/api/code/loadtests/${id}`)); } catch (err) { toastError(err, "Could not load the run"); }
}

let refreshTimer = null;
function refreshCurrent() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => { if (current) loadTest(current.id); }, 300);
}

$("#lt-cur-csv").addEventListener("click", () => current && download(`/api/code/loadtests/${current.id}/csv`));
$("#lt-cur-hcsv").addEventListener("click", () => current && download(`/api/code/loadtests/${current.id}/csv?kind=history`));

on("code.loadtest.point", (p) => {
  if (!current || p.test_id !== current.id) return;
  if (points.length && p.t <= points[points.length - 1].t) return;
  points.push(p);
  if (points.length > 4000) points.shift();
  if (current.status === "queued") { current.status = "running"; $("#lt-cur-status").replaceChildren(statusBadge("running")); setButtons(); }
  renderKpis();
  renderProgress();
  drawCharts();
});
onSync("code_loadtest", ({ action, id }) => {
  if (!current || id !== current.id) return;
  if (action === "delete") clearCurrent();
  else refreshCurrent();
});

/* ------------------------------------------------------------------ runs history */
function runRow(t) {
  const s = t.stats || {};
  const final = !ACTIVE.has(t.status);
  const line = s.requests
    ? `${fmtNum(s.requests, 0)} requests · ${fmtNum(s.failures, 0)} failures · ${fmtNum(s.rps, 1)} req/s · p95 ${s.p95 == null ? "-" : `${fmtNum(s.p95, 0)} ms`}`
    : (t.error || (final ? "no requests recorded" : "in progress…"));
  const view = el("button", { title: "Show the results of this run", class: "btn-ghost btn-xs", type: "button" }, "View");
  view.addEventListener("click", () => { loadTest(t.id); $("#lt-current").scrollIntoView({ behavior: smooth(), block: "start" }); });
  const actions = el("div", { class: "flex items-center gap-1" }, view);
  if (final && s.requests) {
    const csvBtn = el("button", { title: "Download this run's numbers as a CSV file", class: "btn-ghost btn-xs", type: "button" }, "CSV");
    csvBtn.addEventListener("click", () => download(`/api/code/loadtests/${t.id}/csv`));
    actions.append(csvBtn);
  }
  if (!final) {
    const stop = el("button", { title: "Stop this run", class: "btn-ghost btn-xs text-bad", type: "button" }, "Stop");
    stop.addEventListener("click", async () => {
      try { await api.post(`/api/code/loadtests/${t.id}/stop`, {}); toast("Stopping…"); } catch (err) { toastError(err); }
    });
    actions.append(stop);
  } else {
    const del = el("button", { title: "Delete this run and its numbers", class: "btn-ghost btn-xs text-bad", type: "button", "aria-label": `Delete run ${t.name}` }, "Delete");
    del.addEventListener("click", async () => {
      if (!(await confirmDialog("Delete this load-test run?", `“${t.name}” and its results will be removed on every device. The target is not touched.`, { danger: true, okLabel: "Delete run" }))) return;
      try { await api.del(`/api/code/loadtests/${t.id}`); toast("Run deleted", { level: "success" }); } catch (err) { toastError(err); }
    });
    actions.append(del);
  }
  return el("div", { class: `py-2.5 flex flex-wrap items-center gap-x-3 gap-y-1 ${current?.id === t.id ? "bg-brand-500/5 -mx-2 px-2 rounded-lg" : ""}` },
    el("div", { class: "min-w-0 flex-1" },
      el("div", { class: "flex items-center gap-2 min-w-0" }, el("span", { class: "font-medium truncate", text: t.name || `Run #${t.id}` }), statusBadge(t.status)),
      el("div", { class: "text-[11.5px] text-ink-faint truncate font-mono", text: `${t.target} · ${timeAgo(t.created_at)}` }),
      el("div", { class: `text-[12px] ${t.status === "failed" ? "text-bad" : "text-ink-muted"} truncate`, text: line })),
    actions);
}

const initialTest = Number(new URL(location.href).searchParams.get("test") || 0);
liveList({
  container: $("#lt-runs"), url: `/api/code/projects/${P.projectId}/loadtests`, entity: "code_loadtest", limit: 15,
  empty: "No load tests yet - configure one on the left.", render: runRow,
  onLoaded: (pg) => { if (!current && !initialTest && pg.items?.length) loadTest(pg.items[0].id); },
});

/* ------------------------------------------------------------------ presets */
async function loadPresets() {
  try {
    const res = await api.get(`/api/code/projects/${P.projectId}/loadtest-presets?limit=50`);
    presets = res.items || [];
  } catch { presets = []; }
  const sel = $("#lt-preset");
  const keep = sel.value;
  sel.replaceChildren(el("option", { value: "", text: presets.length ? "Saved presets…" : "No presets yet" }),
    ...presets.map((p) => el("option", { value: String(p.id), text: p.name })));
  sel.value = presets.some((p) => String(p.id) === keep) ? keep : "";
  $("#lt-del-preset").classList.toggle("hidden", !sel.value);
}

$("#lt-preset").addEventListener("change", (e) => {
  const preset = presets.find((p) => String(p.id) === e.target.value);
  $("#lt-del-preset").classList.toggle("hidden", !preset);
  if (preset) { fillForm(preset.config, preset.target, preset.name); toast(`Preset “${preset.name}” loaded`); }
});

$("#lt-save-preset").addEventListener("click", async () => {
  const body = readForm();
  const problem = clientProblem(body);
  if (problem) { toast(problem[0], { level: "warn" }); return; }
  const selected = presets.find((p) => String(p.id) === $("#lt-preset").value);
  const name = await promptDialog("Save as preset", { label: "Preset name", value: selected?.name || body.name || "", placeholder: "e.g. Checkout flow", okLabel: "Save preset", message: "Saving with an existing name updates that preset." });
  if (!name) return;
  try {
    const saved = await api.post(`/api/code/projects/${P.projectId}/loadtest-presets`, { ...body, name: name.trim().slice(0, 120) });
    await loadPresets();
    $("#lt-preset").value = String(saved.id);
    $("#lt-del-preset").classList.remove("hidden");
    toast("Preset saved", { level: "success" });
  } catch (err) { toastError(err, "Could not save the preset"); }
});

$("#lt-del-preset").addEventListener("click", async () => {
  const preset = presets.find((p) => String(p.id) === $("#lt-preset").value);
  if (!preset) return;
  if (!(await confirmDialog("Delete this preset?", `The saved configuration “${preset.name}” will be removed. Past runs are kept.`, { danger: true, okLabel: "Delete preset" }))) return;
  try { await api.del(`/api/code/loadtest-presets/${preset.id}`); await loadPresets(); toast("Preset deleted"); } catch (err) { toastError(err); }
});
onSync("code_loadtest_preset", () => loadPresets());

/* ------------------------------------------------------------------ init */
fillForm({ users: 10, spawn_rate: 5, duration_s: 60, wait: "short", verify_tls: true, endpoints: [{ method: "GET", path: "/", weight: 1 }] });
buildCharts();
clearCurrent();
loadPresets();
if (initialTest) loadTest(initialTest);
