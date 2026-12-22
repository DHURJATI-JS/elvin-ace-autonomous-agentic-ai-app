/*! Elvin Ace - /results: Locust stress-test runs (list with AJAX pagination, live), KPIs, the feature coverage table
    (every built-in feature: requests, failures, p95, covered / skipped with the reason - paginated like every list),
    the UI check (pass / fail and load time of every page at phone, tablet and desktop width, when the run has one),
    throughput and latency over time (two charts - never a dual axis), a sortable per-endpoint table and the failure
    details. */
import { api } from "../core/api.js";
import { $, $$, confirmDialog, debounce, el, timeAgo, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";

const SERIES = { light: ["#257de0", "#f47230", "#00b894"], dark: ["#338ced", "#e76624", "#00a888"] };
const FAIL = { light: "#ec4647", dark: "#eb6263" };
const COLUMNS = [["method", "Method"], ["name", "Endpoint"], ["requests", "Requests"], ["failures", "Failures"], ["failure_pct", "Fail %"],
  ["median_ms", "Median"], ["p95", "p95"], ["p99", "p99"], ["max_ms", "Max"], ["rps", "Req/s"]];
const COLUMN_HELP = { median_ms: "half of the requests were answered faster than this", p95: "95 of 100 requests were answered faster than this",
  p99: "99 of 100 requests were answered faster than this", max_ms: "the slowest answer", rps: "requests answered per second", failure_pct: "the share of requests that failed" };
let current = null;
let sortKey = "requests";
let sortDir = -1;
let rpsChart = null;
let latChart = null;
let covList = null;
let covRunId = null;
let covFilter = "";
let uiList = null;
let uiRunId = null;
let uiFilter = "";
const UI_WIDTHS = [["phone", "Phone"], ["tablet", "Tablet"], ["desktop", "Desktop"]];
const EP_STEP = 25; // endpoint rows shown at first and added by "Show more" (a full run has ~250)
let epShown = EP_STEP;

const isDark = () => document.documentElement.classList.contains("dark");
const ms = (v) => (v === null || v === undefined ? "–" : v >= 10000 ? `${(v / 1000).toFixed(1)} s` : `${Math.round(v)} ms`);
const n = (v) => Number(v || 0).toLocaleString();
const durText = (s) => (s >= 60 ? `${Math.floor(s / 60)} min ${s % 60 ? `${s % 60} s` : ""}` : `${s} s`);

const covText = (c) => (c ? `${c.covered}/${c.features} features` : "");
const uiText = (u) => (u ? `UI ${u.passed}/${u.checked}` : "");

function runRow(r) {
  const tone = r.failure_pct >= 5 ? "badge badge-bad" : r.failure_pct > 0 ? "badge badge-warn" : "badge badge-ok";
  const b = el("button", { title: `Show the results of “${r.name}”`, type: "button", class: "w-full text-left rounded-xl px-3 py-2.5 transition hover:bg-surface-2 aria-[current=true]:bg-brand-500/12", "aria-current": String(current?.id === r.id) },
    el("div", { class: "flex items-center gap-2" }, el("span", { class: "min-w-0 font-medium text-sm truncate", text: r.name, title: r.name }),
      el("span", { class: `ml-auto shrink-0 whitespace-nowrap ${tone}`, text: `${r.failure_pct}% fail` })),
    el("div", { class: "mt-0.5 text-[11.5px] leading-snug text-ink-muted tabular-nums", text: [timeAgo(r.created_at), `${r.users} users`, durText(r.duration_s), `${n(r.requests)} req`, `${r.rps} req/s`, `p95 ${ms(r.p95_ms)}`, covText(r.coverage), uiText(r.ui)].filter(Boolean).join(" · ") }));
  b.dataset.runId = r.id;
  b.addEventListener("click", async () => {
    await openRun(r.id);
    if (matchMedia("(max-width: 1279px)").matches) $("#run-detail").scrollIntoView({ block: "start" }); // the list is above the details
  });
  return b;
}

function kpi(label, value, sub = "", title = undefined) {
  return el("div", { class: "card min-w-0 p-3", title }, el("div", { class: "label", text: label }), el("div", { class: "text-lg font-semibold tabular-nums break-words sm:text-xl", text: value }),
    sub ? el("div", { class: "text-[11.5px] leading-snug text-ink-muted", text: sub }) : null);
}

function chartOpts(t, yFormat) {
  return { responsive: true, maintainAspectRatio: false, animation: { duration: 250 }, interaction: { mode: "index", intersect: false },
    plugins: { legend: { position: "top", align: "start", labels: { color: t.text, usePointStyle: true, pointStyle: "circle", boxWidth: 8, boxHeight: 8 } },
      tooltip: { callbacks: { label: (ctx) => `${ctx.dataset.label}: ${yFormat(ctx.parsed.y)}` } } },
    scales: { x: { grid: { display: false }, border: { color: t.grid }, ticks: { color: t.text, maxTicksLimit: 8, maxRotation: 0 } },
      y: { beginAtZero: true, grid: { color: t.grid }, border: { display: false }, ticks: { color: t.text, maxTicksLimit: 6, callback: (v) => yFormat(v) } } } };
}

function renderCharts() {
  if (!current || typeof window.Chart !== "function") return;
  const cs = getComputedStyle(document.documentElement);
  const t = { text: cs.getPropertyValue("--ink-muted").trim(), grid: cs.getPropertyValue("--line").trim(), surface: cs.getPropertyValue("--s1").trim() };
  const mode = isDark() ? "dark" : "light";
  const h = current.history || [];
  const t0 = h.length ? h[0].t : 0;
  const labels = h.map((p) => `${p.t - t0} s`);
  const line = (label, data, color) => ({ label, data, borderColor: color, backgroundColor: color, borderWidth: 2, pointRadius: h.length > 40 ? 0 : 3, pointHoverRadius: 5, tension: 0.2 });
  if (rpsChart) rpsChart.destroy();
  rpsChart = new window.Chart($("#rps-chart"), { type: "line", data: { labels, datasets: [
    line("Requests/s", h.map((p) => p.rps), SERIES[mode][0]), line("Failures/s", h.map((p) => p.fps), FAIL[mode])] },
  options: chartOpts(t, (v) => `${Number(v).toFixed(1)}/s`) });
  if (latChart) latChart.destroy();
  latChart = new window.Chart($("#lat-chart"), { type: "line", data: { labels, datasets: [
    line("p50", h.map((p) => p.p50), SERIES[mode][0]), line("p95", h.map((p) => p.p95), SERIES[mode][1]), line("p99", h.map((p) => p.p99), SERIES[mode][2])] },
  options: chartOpts(t, ms) });
}

function endpointRows() {
  const q = $("#ep-filter").value.trim().toLowerCase();
  const words = q.split(/\s+/).filter(Boolean);
  return (current.endpoints || []).filter((e) => { const hay = `${e.method} ${e.name}`.toLowerCase(); return words.every((w) => hay.includes(w)); })
    .sort((a, b) => {
      const x = a[sortKey] ?? 0; const y = b[sortKey] ?? 0;
      return (typeof x === "string" ? x.localeCompare(y) : x - y) * sortDir;
    });
}

function renderEndpoints() {
  $("#ep-head").replaceChildren(...COLUMNS.map(([key, label]) => {
    const on = sortKey === key;
    const th = el("th", { class: `whitespace-nowrap pr-4 font-medium ${["method", "name"].includes(key) ? "" : "text-right"}`, "aria-sort": on ? (sortDir < 0 ? "descending" : "ascending") : undefined });
    const b = el("button", { title: `Sort by ${label}${COLUMN_HELP[key] ? ` - ${COLUMN_HELP[key]}` : ""}`, type: "button", class: `min-h-8 hover:text-ink ${on ? "text-ink" : ""}`, text: `${label}${on ? (sortDir < 0 ? " ↓" : " ↑") : ""}`, "aria-label": `Sort by ${label}` });
    b.addEventListener("click", () => { sortDir = sortKey === key ? -sortDir : -1; sortKey = key; renderEndpoints(); });
    th.append(b);
    return th;
  }));
  const rows = endpointRows();
  const total = (current.endpoints || []).length;
  const cell = (text, cls = "") => el("td", { class: `whitespace-nowrap py-1.5 pr-4 text-right tabular-nums ${cls}`, text });
  $("#ep-rows").replaceChildren(...rows.slice(0, epShown).map((e) => el("tr", {},
    el("td", { class: "py-1.5 pr-4 font-mono text-xs", text: e.method || "" }),
    el("td", { class: "min-w-60 py-1.5 pr-4 font-mono text-xs wrap-anywhere", text: e.name }),
    cell(n(e.requests)), cell(n(e.failures), e.failures ? "text-bad" : ""), cell(`${e.failure_pct ?? 0}%`), cell(ms(e.median_ms)),
    cell(ms(e.p95)), cell(ms(e.p99)), cell(ms(e.max_ms)), cell(Number(e.rps || 0).toFixed(2)))));
  const shown = Math.min(epShown, rows.length);
  $("#ep-more").classList.toggle("hidden", rows.length <= epShown);
  $("#ep-count").textContent = rows.length ? `${n(shown)} of ${n(rows.length)}${rows.length < total ? ` matching (${n(total)} in all)` : ""} endpoints` : "No endpoint matches the filter.";
}
$("#ep-filter").addEventListener("input", debounce(() => { if (current) { epShown = EP_STEP; renderEndpoints(); } }, 150));
$("#ep-more").addEventListener("click", () => { epShown += EP_STEP * 2; renderEndpoints(); });

function covRow(c) {
  const failed = Number(c.failures || 0);
  const tone = c.status !== "covered" ? "badge" : failed ? "badge badge-warn" : "badge badge-ok";
  const p95 = c.requests ? `p95 ${ms(c.p95_ms)}${c.exact ? "" : "*"}` : "p95 –";
  const p95Tip = c.exact ? "95th percentile of every request of this feature" : "p95 of the slowest endpoint of this feature";
  const num = (text, cls = "", title = undefined) => el("span", { class: `hidden whitespace-nowrap text-right tabular-nums md:block ${cls}`, text, title });
  return el("div", { class: "cov-grid items-baseline gap-y-0.5 border-b border-line py-2 text-sm", role: "listitem" },
    el("div", { class: "min-w-0" },
      el("div", { class: "font-medium break-words", text: c.label }),
      el("div", { class: "font-mono text-[11.5px] text-ink-faint", text: c.feature })),
    el("span", { class: "justify-self-end md:justify-self-start" }, el("span", { class: tone, text: c.status })),
    num(n(c.requests)), num(n(failed), failed ? "text-bad" : ""), num(p95.replace(/^p95 /, ""), "", p95Tip),
    el("span", { class: "col-span-full text-xs tabular-nums text-ink-muted md:hidden" }, `${n(c.requests)} requests · `, el("span", { class: failed ? "text-bad" : "", text: `${n(failed)} failed` }), ` · ${p95}`),
    el("span", { class: "col-span-full min-w-0 text-xs text-ink-muted break-words", text: c.reason || (c.what ? `Tested: ${c.what}` : "") }));
}

function covSummaryText(s) {
  if (!s || !s.features) return "No coverage table for this run (it was stored before feature coverage existed).";
  const parts = [`${s.covered} of ${s.features} features covered`, `${s.skipped} skipped`, `${s.failing} with failures`];
  return parts.join(" · ") + (s.stored ? "" : " · derived from the endpoint names");
}

function renderCoverage() {
  const r = current;
  $("#cov-summary").textContent = covSummaryText(r.coverage);
  $$("[data-cov-filter]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.covFilter === covFilter)));
  if (covList && covRunId === r.id) return;
  covList?.destroy();
  covRunId = r.id;
  covList = liveList({ container: $("#cov-rows"), url: `/api/results/${r.id}/coverage`, render: covRow, limit: 15,
    params: covFilter ? { status: covFilter } : {}, key: (c) => c.feature,
    empty: r.coverage ? "No feature matches this filter." : "No coverage table for this run." });
}

$$("[data-cov-filter]").forEach((b) => b.addEventListener("click", () => {
  covFilter = b.dataset.covFilter;
  $$("[data-cov-filter]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
  covList?.setParams(covFilter ? { status: covFilter } : { status: "" });
}));

/* ---------------------------------------------------------------- UI check */
function uiCell(view, label) {
  if (!view) return el("span", { class: "text-xs text-ink-faint", text: "–" });
  return el("div", { class: "flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5" },
    el("span", { class: "basis-full text-[11.5px] text-ink-faint md:hidden", text: label }),
    el("span", { class: `badge whitespace-nowrap ${view.ok ? "badge-ok" : "badge-bad"}`, text: view.ok ? "✓ pass" : `✕ ${n(view.errors)}`, title: view.ok ? `${label}: no problem found` : `${label}: ${n(view.errors)} problem(s)` }),
    view.load_ms ? el("span", { class: "whitespace-nowrap text-xs tabular-nums text-ink-muted", text: ms(view.load_ms), title: `${label}: until the page had loaded` }) : null);
}

function uiIssues(p) {
  const found = UI_WIDTHS.flatMap(([key, label]) => (p.views[key]?.issues || []).map((i) => ({ ...i, width: label })));
  if (!found.length) return null;
  const words = [p.errors ? `${n(p.errors)} problem(s)` : "", p.warnings ? `${n(p.warnings)} note(s)` : ""].filter(Boolean).join(" · ");
  return el("details", { class: "col-span-full min-w-0 text-xs text-ink-muted" },
    el("summary", { title: "Show what the check found on this page", class: "w-fit cursor-pointer py-1 hover:text-ink", text: words || "Details" }),
    el("ul", { class: "mt-1 space-y-1.5 pb-1" }, ...found.map((i) => el("li", { class: "flex items-start gap-2" },
      el("span", { class: `badge shrink-0 whitespace-nowrap ${i.severity === "error" ? "badge-bad" : "badge-warn"}`, text: `${i.width} · ${i.kind}` }),
      el("span", { class: "min-w-0 wrap-anywhere" }, el("span", { class: "text-ink", text: i.detail }), i.where ? ` (${i.where})` : "")))));
}

function uiRow(p) {
  return el("div", { class: "ui-grid items-start gap-y-1 border-b border-line py-2 text-sm", role: "listitem" },
    el("div", { class: "col-span-full min-w-0 md:col-span-1" },
      p.path ? el("a", { title: "Open this page", class: "font-medium hover:underline", href: p.path, text: p.label }) : el("span", { class: "font-medium", text: p.label }),
      el("div", { class: "font-mono text-[11.5px] text-ink-faint wrap-anywhere", text: p.path })),
    ...UI_WIDTHS.map(([key, label]) => uiCell(p.views[key], label)), uiIssues(p));
}

function renderUi() {
  const u = current.ui;
  ["#ui-filter", "#ui-rows", "#ui-hint"].forEach((id) => $(id).classList.toggle("hidden", !u));
  $("#ui-head").classList.toggle("md:grid", Boolean(u));
  $("#ui-summary").textContent = !u ? "Not part of this run - add --ui to the command above to check the pages at phone, tablet and desktop width."
    : [`${n(u.passed)} of ${n(u.checked)} page views passed`, `${n(u.errors)} problem(s)`, u.median_load_ms ? `median load ${ms(u.median_load_ms)}` : "",
      ...UI_WIDTHS.filter(([key]) => u.widths?.[key]?.checked).map(([key, label]) => `${label} ${u.widths[key].passed}/${u.widths[key].checked}`)].filter(Boolean).join(" · ");
  if (uiList && uiRunId === current.id) return;
  uiList?.destroy();
  uiList = null;
  uiRunId = current.id;
  if (!u) return;
  uiList = liveList({ container: $("#ui-rows"), url: `/api/results/${current.id}/ui`, render: uiRow, limit: 15, key: (p) => p.page,
    params: uiFilter ? { status: uiFilter } : {}, empty: uiFilter ? "No page with problems." : "Nothing was checked." });
}

$$("[data-ui-filter]").forEach((b) => b.addEventListener("click", () => {
  uiFilter = b.dataset.uiFilter;
  $$("[data-ui-filter]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
  uiList?.setParams({ status: uiFilter });
}));

function render() {
  const r = current;
  $("#run-empty").classList.add("hidden");
  $("#run-body").classList.remove("hidden");
  $("#run-name").textContent = r.name;
  $("#run-meta").textContent = `${new Date(r.created_at).toLocaleString()} · ${r.endpoint_count} endpoint(s) · ${(r.history || []).length} samples`;
  const cov = r.coverage;
  $("#run-kpis").replaceChildren(kpi("Users", n(r.users)), kpi("Duration", durText(r.duration_s)), kpi("Requests", n(r.requests)),
    kpi("Failures", n(r.failures), `${r.failure_pct}% of requests`), kpi("Throughput", `${r.rps}/s`),
    kpi("p50", ms(r.p50_ms), "", "Half of the requests were answered faster than this"), kpi("p95", ms(r.p95_ms), "", "95 of 100 requests were answered faster than this"),
    kpi("p99", ms(r.p99_ms), "", "99 of 100 requests were answered faster than this"), kpi("Max", ms(r.max_ms), "", "The slowest answer"),
    kpi("Features", cov ? `${cov.covered}/${cov.features}` : "–", cov ? `${cov.skipped} skipped · ${r.endpoint_count} endpoints` : `${n(r.endpoint_count)} endpoints`));
  renderCoverage();
  renderUi();
  renderCharts();
  epShown = EP_STEP;
  renderEndpoints();
  const fails = [...(r.failures_detail || [])].sort((x, y) => y.occurrences - x.occurrences);
  $("#fail-list").replaceChildren(fails.length
    ? el("ul", { class: "max-h-96 divide-y divide-line overflow-y-auto scrollbar-thin" }, ...fails.map((f) => el("li", { class: "flex items-start gap-3 py-2" },
      el("span", { class: "badge badge-bad mt-0.5 shrink-0 tabular-nums", text: `${n(f.occurrences)}×`, title: "How often it happened" }),
      el("div", { class: "min-w-0 flex-1" },
        el("div", { class: "font-mono text-xs wrap-anywhere", text: `${f.name.includes(f.method) ? "" : `${f.method} `}${f.name}` }),
        el("div", { class: "mt-0.5 text-xs text-bad wrap-anywhere", text: f.error })))))
    : el("p", { class: "text-ok", text: "● No failed requests in this run." }));
  $("#run-notes").textContent = r.notes || "";
  document.querySelectorAll("#run-list [data-run-id]").forEach((b) => b.setAttribute("aria-current", String(Number(b.dataset.runId) === r.id)));
}

async function openRun(id) {
  try {
    current = await api.get(`/api/results/${id}`);
    history.replaceState(null, "", `/results?run=${id}`);
    render();
  } catch (e) { toast(e.message, { level: "error" }); }
}

$("#run-delete").addEventListener("click", async () => {
  if (!current) return;
  if (!(await confirmDialog(`Delete “${current.name}”?`, "The run disappears from this page on every device. Its JSON file in data/results stays on disk.", { danger: true, okLabel: "Delete run" }))) return;
  try {
    await api.del(`/api/results/${current.id}`);
    current = null;
    covList?.destroy();
    covList = null;
    covRunId = null;
    uiList?.destroy();
    uiList = null;
    uiRunId = null;
    $("#run-body").classList.add("hidden");
    $("#run-empty").classList.remove("hidden");
    history.replaceState(null, "", "/results");
    toast("Run deleted.", { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); }
});
$("#run-download").addEventListener("click", async () => {
  if (!current) return;
  const all = async (part) => { try { return (await api.get(`/api/results/${current.id}/${part}?limit=100`)).items || []; } catch { return []; } };
  const coverage = await all("coverage");
  const data = { ...current, coverage_summary: current.coverage, coverage, ...(current.ui ? { ui: { summary: current.ui, pages: await all("ui") } } : {}) };
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
  const a = el("a", { href: url, download: `stress-run-${current.id}.json` });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});

const wanted = Number(new URLSearchParams(location.search).get("run")) || null;
liveList({ container: $("#run-list"), url: "/api/results", render: runRow, entity: "stress_run", limit: 20,
  empty: "No stress runs yet - run scripts/stress/run_stress.py.",
  onLoaded: (page) => {
    if (!current && (wanted || page.items[0])) openRun(wanted || page.items[0].id);
    else if (current) document.querySelectorAll("#run-list [data-run-id]").forEach((b) => b.setAttribute("aria-current", String(Number(b.dataset.runId) === current.id)));
  } });
new MutationObserver(renderCharts).observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
