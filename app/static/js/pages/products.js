/*! Elvin Ace - products.js: price tracking. Product cards (live across devices), per-product price-history chart
    with the target as a dashed reference line, a cross-product comparison chart (indexed to the first check so
    different price levels / currencies compare on one axis), table views, and "Ask AI about this chart" (stored Q&A).
    Colours: the validated categorical palette in fixed slot order; a product keeps its slot while it is compared. */
import { api, qs } from "../core/api.js";
import { $, $$, el, confirmDialog, promptDialog, toast, timeAgo, debounce, svgIcon, smooth } from "../core/ui.js";
import { on, onSync } from "../core/realtime.js";
import { liveList } from "../core/list.js";
import { setMarkdown } from "../core/md.js";

const PALETTE = {
  light: ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"],
  dark: ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"],
};
const CHROME = { light: { grid: "#e7e7e7", axis: "#c2c2c2" }, dark: { grid: "#303030", axis: "#474747" } };
const MAX_COMPARE = 8;
const ICONS = {
  open: "M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5",
  check: "M12 7v5l3 2M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z",
  edit: "M4 20h4L19 9l-4-4L4 16z",
  pause: "M8 5v14M16 5v14",
  play: "m7 5 12 7-12 7z",
  trash: "M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13",
  down: "M12 5v14M6 13l6 6 6-6",
  up: "M12 19V5M6 11l6-6 6 6",
};
const state = { selected: new Set(), slots: new Map(), detailId: null, detailChart: null, compareChart: null, compareIds: [], jobs: new Map(), detail: null, compare: null };

const dark = () => document.documentElement.classList.contains("dark");
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const ink = () => ({ primary: css("--ink") || "#14161f", muted: css("--ink-muted") || "#545b70", faint: css("--ink-faint") || "#8a90a3", surface: css("--s1") || "#ffffff" });
const palette = () => PALETTE[dark() ? "dark" : "light"];
const chrome = () => CHROME[dark() ? "dark" : "light"];
function money(v, cur = "") {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  const n = Number(v).toLocaleString(undefined, { minimumFractionDigits: v % 1 ? 2 : 0, maximumFractionDigits: 2 });
  return cur ? `${n} ${cur}` : n;
}
const shortDate = (iso) => { const d = new Date(iso); return Number.isNaN(d) ? "" : d.toLocaleDateString(undefined, { month: "short", day: "numeric" }); };
const dateTime = (iso) => { const d = new Date(iso); return Number.isNaN(d) ? "" : d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }); };
async function call(fn, okMsg) {
  try { const r = await fn(); if (okMsg) toast(okMsg, { level: "success" }); return r; }
  catch (e) { toast(e.message, { level: "error", title: "Products" }); return null; }
}

/* ------------------------------------------------------------------ colour slots (follow the product, never its rank) */
function slotOf(id) {
  if (state.slots.has(id)) return state.slots.get(id);
  const used = new Set(state.slots.values());
  for (let i = 0; i < MAX_COMPARE; i += 1) if (!used.has(i)) { state.slots.set(id, i); return i; }
  return 0;
}
function releaseSlot(id) { state.slots.delete(id); }

/* ------------------------------------------------------------------ sparkline (de-emphasis ink, accent end-dot) */
function sparkline(values) {
  const c = el("canvas", { class: "h-8 w-full", "aria-hidden": "true" });
  requestAnimationFrame(() => {
    const w = c.clientWidth || 160;
    const h = c.clientHeight || 32;
    const dpr = window.devicePixelRatio || 1;
    c.width = w * dpr; c.height = h * dpr;
    const g = c.getContext("2d");
    g.scale(dpr, dpr);
    if (!values || values.length < 2) {
      g.strokeStyle = ink().faint; g.setLineDash([3, 3]); g.beginPath(); g.moveTo(2, h / 2); g.lineTo(w - 2, h / 2); g.stroke();
      return;
    }
    const min = Math.min(...values); const max = Math.max(...values);
    const span = max - min || 1;
    const x = (i) => 4 + (i * (w - 10)) / (values.length - 1);
    const y = (v) => h - 5 - ((v - min) / span) * (h - 10);
    g.lineWidth = 1.5; g.lineJoin = "round"; g.lineCap = "round"; g.strokeStyle = ink().faint;
    g.beginPath(); values.forEach((v, i) => (i ? g.lineTo(x(i), y(v)) : g.moveTo(x(i), y(v)))); g.stroke();
    const lx = x(values.length - 1); const ly = y(values[values.length - 1]);
    g.fillStyle = ink().surface; g.beginPath(); g.arc(lx, ly, 5, 0, Math.PI * 2); g.fill();
    g.fillStyle = palette()[0]; g.beginPath(); g.arc(lx, ly, 3.5, 0, Math.PI * 2); g.fill();
  });
  return c;
}

/* ------------------------------------------------------------------ product cards */
function changeBadge(p) {
  if (p.change_pct === null || p.change_pct === undefined) return null;
  const down = p.change_pct < 0;
  const flat = p.change_pct === 0;
  return el("span", { class: `badge ${flat ? "" : down ? "badge-ok" : "badge-bad"}`, title: "Since the first check" },
    flat ? null : svgIcon(down ? ICONS.down : ICONS.up, "size-3"), `${p.change_pct > 0 ? "+" : ""}${p.change_pct}%`);
}
function iconBtn(path, label, fn, cls = "") {
  const b = el("button", { class: `btn-icon size-8 ${cls}`, type: "button", title: label, "aria-label": label }, svgIcon(path, "size-4"));
  b.addEventListener("click", (e) => { e.stopPropagation(); fn(); });
  return b;
}
function card(p) {
  const pick = el("input", { type: "checkbox", class: "accent-brand-500", "aria-label": `Compare ${p.title}`, title: "Select for comparison" });
  pick.checked = state.selected.has(p.id);
  pick.addEventListener("click", (e) => e.stopPropagation());
  pick.addEventListener("change", () => toggleSelect(p.id, pick.checked, node));
  const status = p.status === "no_price" ? el("span", { class: "badge badge-warn", title: p.error || "", text: "no price found" })
    : p.status === "pending" ? el("span", { class: "badge", text: "checking…" }) : null;
  const method = p.method ? el("span", { class: "badge", title: `read via ${p.method}${p.confidence ? `, confidence ${p.confidence}` : ""}`, text: p.method }) : null;
  const node = el("article", { class: `card card-hover flex cursor-pointer flex-col gap-2.5 p-4 animate-rise ${state.selected.has(p.id) ? "pr-sel" : ""} ${p.active ? "" : "pr-dim"}`, tabindex: "0", "aria-label": p.title },
    el("div", { class: "flex items-start gap-2.5" }, pick,
      el("div", { class: "min-w-0 flex-1" },
        el("h3", { class: "line-clamp-2 text-[14px] font-medium leading-snug", text: p.title || p.url }),
        el("p", { class: "mt-0.5 truncate text-[11.5px] text-ink-faint", text: `${p.store || ""}${p.last_checked_at ? ` · checked ${timeAgo(p.last_checked_at)}` : ""}` }))),
    el("div", { class: "flex items-end gap-2" },
      el("div", { class: "text-2xl font-semibold leading-none", text: money(p.current_price, p.currency) }),
      changeBadge(p), p.below_target ? el("span", { class: "badge badge-ok", text: "at target ✓" }) : null),
    sparkline(p.spark),
    el("div", { class: "flex flex-wrap items-center gap-1.5 text-[11.5px] text-ink-muted" },
      p.target_price ? el("span", { class: "badge", text: `target ${money(p.target_price, p.currency)}` }) : null, method, status,
      p.active ? null : el("span", { class: "badge", text: "paused" })),
    el("div", { class: "-mb-1 -mr-1 mt-auto flex justify-end gap-0.5" },
      iconBtn(ICONS.open, "Open in the built-in browser", () => { location.href = `/browser?url=${encodeURIComponent(p.url)}`; }),
      iconBtn(ICONS.check, "Check the price now", () => checkNow(p.id)),
      iconBtn(ICONS.edit, "Set the target price", () => editTarget(p)),
      iconBtn(p.active ? ICONS.pause : ICONS.play, p.active ? "Pause daily checks" : "Resume daily checks", () => call(() => api.patch(`/api/products/${p.id}`, { active: !p.active }))),
      iconBtn(ICONS.trash, "Stop tracking", () => remove(p), "hover:text-bad")));
  node.addEventListener("click", () => openDetail(p.id));
  node.addEventListener("keydown", (e) => { if (e.key === "Enter") openDetail(p.id); });
  return node;
}

const list = liveList({
  container: $("#pr-list"), url: "/api/products", entity: "product", limit: 30,
  empty: "No products tracked yet - paste a product link above.",
  render: card,
  onLoaded: (pg, items) => { $("#pr-count").textContent = `${pg.total ?? items.size} / ${$("#pr-root").dataset.limit}`; },
});
$("#pr-search").addEventListener("input", debounce((e) => list.setParams({ q: e.target.value.trim(), active: $("#pr-filter").value }), 300));
$("#pr-filter").addEventListener("change", () => list.setParams({ q: $("#pr-search").value.trim(), active: $("#pr-filter").value }));

function toggleSelect(id, checked, node) {
  if (checked) {
    if (state.selected.size >= MAX_COMPARE) { toast(`Compare up to ${MAX_COMPARE} products at once.`, { level: "warn" }); node?.querySelector("input[type=checkbox]")?.click(); return; }
    state.selected.add(id); slotOf(id);
  } else { state.selected.delete(id); releaseSlot(id); }
  node?.classList.toggle("pr-sel", checked);
  $("#pr-sel-n").textContent = String(state.selected.size);
  $("#pr-compare-btn").disabled = state.selected.size < 2;
  if (!$("#pr-compare").classList.contains("hidden")) openCompare([...state.selected]);
}

/* ------------------------------------------------------------------ actions */
$("#pr-add").addEventListener("submit", async (e) => {
  e.preventDefault();
  const url = $("#pr-url").value.trim();
  const target = $("#pr-target").value ? Number($("#pr-target").value) : null;
  if (!url) return;
  const btn = e.submitter;
  if (btn) btn.dataset.localBusy = "1";
  const res = await call(() => api.post("/api/products", { url, target_price: target }), "Tracking started - reading the price in the built-in browser…");
  if (btn) delete btn.dataset.localBusy;
  if (res) { $("#pr-url").value = ""; $("#pr-target").value = ""; }
});
async function checkNow(id) { await call(() => api.post(`/api/products/${id}/check`, {}), "Checking the price…"); }
$("#pr-check-all").addEventListener("click", async () => {
  const page = await call(() => api.get("/api/products?limit=100&active=true"));
  if (!page) return;
  const due = page.items.filter((p) => !p.last_checked_at || Date.now() - Date.parse(p.last_checked_at) > 23 * 3600 * 1000);
  if (!due.length) { toast("Every active product was checked within the last day.", { level: "info" }); return; }
  for (const p of due.slice(0, 20)) await call(() => api.post(`/api/products/${p.id}/check`, {}));
  toast(`Checking ${Math.min(due.length, 20)} product(s)…`, { level: "success" });
});
async function editTarget(p) {
  const value = await promptDialog("Target price", { label: `Alert me when ${p.title.slice(0, 60)} costs this much or less (${p.currency || "shop currency"}). Leave empty to remove.`, value: p.target_price ?? "", type: "number", okLabel: "Save" });
  if (value === null) return;
  const body = String(value).trim() === "" ? { clear_target: true } : { target_price: Number(value) };
  if (body.target_price !== undefined && !(body.target_price > 0)) { toast("Enter a positive price.", { level: "warn" }); return; }
  await call(() => api.patch(`/api/products/${p.id}`, body), "Target saved.");
}
async function remove(p) {
  if (!(await confirmDialog("Stop tracking this product?", `${p.title}\n\nIts price history and the AI questions about its chart are deleted too.`, { danger: true, okLabel: "Stop tracking" }))) return;
  if (await call(() => api.del(`/api/products/${p.id}`), "Stopped tracking.")) {
    state.selected.delete(p.id); releaseSlot(p.id);
    if (state.detailId === p.id) closeDetail();
  }
}

/* ------------------------------------------------------------------ chart helpers */
function targetLinePlugin(target, label) {
  return {
    id: "targetLine",
    afterDatasetsDraw(chart) {
      if (target === null || target === undefined) return;
      const { ctx, chartArea: a, scales: { y } } = chart;
      const yy = y.getPixelForValue(target);
      if (yy < a.top || yy > a.bottom) return;
      ctx.save();
      ctx.strokeStyle = ink().muted; ctx.lineWidth = 1.5; ctx.setLineDash([6, 4]);
      ctx.beginPath(); ctx.moveTo(a.left, yy); ctx.lineTo(a.right, yy); ctx.stroke();
      ctx.setLineDash([]); ctx.fillStyle = ink().muted; ctx.font = "11px system-ui, 'Segoe UI', sans-serif"; ctx.textAlign = "right";
      ctx.fillText(label, a.right - 4, yy - 5);
      ctx.restore();
    },
  };
}
function baseOptions(yTitle) {
  const c = chrome();
  const t = ink();
  return {
    responsive: true, maintainAspectRatio: false, animation: { duration: 350 },
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { display: false },
      tooltip: { backgroundColor: dark() ? "#0b0d14" : "#ffffff", titleColor: t.muted, bodyColor: t.primary, borderColor: c.axis, borderWidth: 1, padding: 10, boxWidth: 14, boxHeight: 2, usePointStyle: false },
    },
    scales: {
      x: { grid: { display: false }, border: { color: c.axis }, ticks: { color: t.muted, maxRotation: 0, autoSkip: true, maxTicksLimit: 8, font: { size: 11 } } },
      y: { grid: { color: c.grid, lineWidth: 1 }, border: { display: false }, ticks: { color: t.muted, font: { size: 11 }, maxTicksLimit: 6 }, title: { display: !!yTitle, text: yTitle, color: t.muted, font: { size: 11 } } },
    },
  };
}
function table(headers, rows) {
  return el("table", { class: "w-full border-collapse text-[12.5px]" },
    el("thead", { class: "sticky top-0 bg-surface-2" }, el("tr", {}, ...headers.map((h) => el("th", { class: "border-b border-line px-3 py-1.5 text-left font-medium text-ink-muted", text: h })))),
    el("tbody", {}, ...rows.map((r) => el("tr", { class: "hover:bg-surface-2/60" }, ...r.map((c, i) => el("td", { class: `border-b border-line/60 px-3 py-1 ${i ? "tabular-nums" : ""}`, text: c }))))));
}
function qaList(container, items) {
  container.replaceChildren(...(items || []).map((qa) => {
    const a = el("div", { class: "prose-chat text-[13px] text-ink-muted" });
    setMarkdown(a, qa.a || "");
    return el("div", { class: "rounded-xl border border-line p-3 animate-fade" },
      el("div", { class: "mb-1 flex items-center gap-2" }, el("span", { class: "text-[13px] font-medium", text: qa.q }), el("span", { class: "ml-auto text-[11px] text-ink-faint", text: timeAgo(qa.t) })), a);
  }));
  if (!items?.length) container.replaceChildren(el("p", { class: "text-xs text-ink-faint", text: "No questions yet. Answers are stored with the chart until you stop tracking the product." }));
}
function tile(label, value, sub = "") {
  return el("div", { class: "rounded-xl border border-line bg-surface-0/50 p-3" },
    el("div", { class: "text-[11.5px] text-ink-muted", text: label }), el("div", { class: "mt-0.5 text-lg font-semibold", text: value }),
    sub ? el("div", { class: "text-[11px] text-ink-faint", text: sub }) : null);
}

/* ------------------------------------------------------------------ one product */
async function openDetail(id) {
  state.detailId = id;
  const d = await call(() => api.get(`/api/products/${id}`));
  if (!d) return;
  state.detail = d;
  $("#pr-detail").classList.remove("hidden");
  $("#pr-d-title").textContent = d.title;
  $("#pr-d-meta").replaceChildren(el("a", { title: "Open the shop's page in a new tab", href: d.url, target: "_blank", rel: "noopener noreferrer nofollow", class: "underline", text: d.store || d.url }),
    ` · ${d.method ? `read via ${d.method}` : "not read yet"}${d.confidence ? ` (confidence ${d.confidence})` : ""}${d.availability ? ` · ${d.availability}` : ""}`);
  $("#pr-d-open").href = `/browser?url=${encodeURIComponent(d.url)}`;
  const st = d.stats || {};
  $("#pr-d-tiles").replaceChildren(
    tile("Current", money(d.current_price, d.currency), d.target_price ? `target ${money(d.target_price, d.currency)}` : "no target"),
    tile("Lowest", money(st.min, d.currency), `${st.count || 0} checks`),
    tile("Highest", money(st.max, d.currency), st.avg ? `average ${money(st.avg, d.currency)}` : ""),
    tile("Since first check", st.change_pct === null || st.change_pct === undefined ? "—" : `${st.change_pct > 0 ? "+" : ""}${st.change_pct}%`, d.first_price ? `from ${money(d.first_price, d.currency)}` : ""));
  renderDetailChart();
  const specs = Object.entries(d.specs || {});
  $("#pr-d-specs").replaceChildren(...(specs.length ? [el("h4", { class: "mb-1.5 text-sm font-semibold", text: "Specs read from the page" }),
    el("div", { class: "overflow-hidden rounded-xl border border-line" }, table(["Spec", "Value"], specs.slice(0, 40).map(([k, v]) => [k, String(v)])))] : []));
  qaList($("#pr-d-qa"), d.qa);
  $("#pr-detail").scrollIntoView({ behavior: smooth(), block: "start" });
}
function renderDetailChart() {
  const d = state.detail;
  if (!d || typeof window.Chart !== "function") return;
  const pts = d.history || [];
  if (state.detailChart) state.detailChart.destroy();
  const color = palette()[0];
  const many = pts.length > 40;
  $("#pr-d-caption").textContent = `${d.currency || "Price"} at each check${d.target_price ? " - dashed line: your target" : ""}`;
  state.detailChart = new window.Chart($("#pr-d-chart"), {
    type: "line",
    data: { labels: pts.map((p) => dateTime(p.t)), datasets: [{
      label: d.title, data: pts.map((p) => p.price), borderColor: color, backgroundColor: color, borderWidth: 2, tension: 0,
      pointRadius: (c) => (c.dataIndex === pts.length - 1 ? 4.5 : many ? 0 : 3), pointHoverRadius: 5.5,
      pointBackgroundColor: color, pointBorderColor: ink().surface, pointBorderWidth: 2, borderJoinStyle: "round", borderCapStyle: "round",
    }] },
    options: { ...baseOptions(d.currency), plugins: { ...baseOptions().plugins, tooltip: { ...baseOptions().plugins.tooltip,
      callbacks: { label: (c) => ` ${money(c.parsed.y, d.currency)}  ·  read via ${pts[c.dataIndex]?.method || "?"}` } } } },
    plugins: [targetLinePlugin(d.target_price, d.target_price ? `Target ${money(d.target_price, d.currency)}` : "")],
  });
  $("#pr-d-table").replaceChildren(table(["Checked", `Price (${d.currency || "?"})`, "Read via"], [...pts].reverse().map((p) => [dateTime(p.t), money(p.price), p.method])));
}
function closeDetail() { state.detailId = null; state.detail = null; $("#pr-detail").classList.add("hidden"); if (state.detailChart) { state.detailChart.destroy(); state.detailChart = null; } }
$("#pr-d-close").addEventListener("click", closeDetail);
$("#pr-d-check").addEventListener("click", () => state.detailId && checkNow(state.detailId));
$("#pr-d-table-btn").addEventListener("click", (e) => {
  const on = $("#pr-d-table").classList.toggle("hidden") === false;
  e.currentTarget.setAttribute("aria-pressed", on ? "true" : "false");
  e.currentTarget.textContent = on ? "Chart view" : "Table view";
});

/* ------------------------------------------------------------------ comparison */
function bucketOf(iso, byDay) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  const day = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  return byDay ? day : `${day}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
function alignByDay(series, normalize) {
  // one point per local day; when the history is shorter than 3 days, one point per check (minute) instead
  const allDays = new Set(series.flatMap((s) => s.points.map((p) => bucketOf(p.t, true))));
  const byDay = allDays.size >= 3;
  const days = [...new Set(series.flatMap((s) => s.points.map((p) => bucketOf(p.t, byDay))))].filter(Boolean).sort();
  return {
    days, byDay,
    rows: series.map((s) => {
      const last = new Map();
      for (const p of s.points) last.set(bucketOf(p.t, byDay), p.price);
      const first = s.points.length ? s.points[0].price : null;
      return days.map((d) => {
        const v = last.has(d) ? last.get(d) : null;
        if (v === null) return null;
        return normalize && first ? Math.round((v / first) * 1000) / 10 : v;
      });
    }),
  };
}
async function openCompare(ids) {
  if (ids.length < 2) { $("#pr-compare").classList.add("hidden"); return; }
  const data = await call(() => api.get(`/api/products/compare${qs({ ids: ids.join(",") })}`));
  if (!data) return;
  state.compare = data;
  state.compareIds = data.ids;
  data.series.forEach((s) => slotOf(s.id));
  $("#pr-compare").classList.remove("hidden");
  const norm = $("#pr-c-norm");
  if (data.mixed_currencies) {
    norm.checked = true; norm.disabled = true;
    $("#pr-c-note").textContent = `Different currencies (${data.currencies.join(", ")}): prices are shown as an index (first check = 100) so they share one axis.`;
    $("#pr-c-note").classList.remove("hidden");
  } else { norm.disabled = false; $("#pr-c-note").classList.add("hidden"); }
  renderCompare();
  qaList($("#pr-c-qa"), data.qa);
  $("#pr-compare").scrollIntoView({ behavior: smooth(), block: "start" });
}
function renderCompare() {
  const data = state.compare;
  if (!data || typeof window.Chart !== "function") return;
  const normalize = $("#pr-c-norm").checked;
  const { days, rows, byDay } = alignByDay(data.series, normalize);
  const label = (b) => (byDay ? shortDate(`${b}T12:00:00`) : dateTime(`${b}:00`));
  const colors = palette();
  if (state.compareChart) state.compareChart.destroy();
  const unit = normalize ? "index" : (data.currencies[0] || "");
  state.compareChart = new window.Chart($("#pr-c-chart"), {
    type: "line",
    data: { labels: days.map(label), datasets: data.series.map((s, i) => {
      const color = colors[slotOf(s.id)];
      const lastIdx = rows[i].reduce((acc, v, j) => (v === null ? acc : j), -1);
      return { label: s.title, data: rows[i], borderColor: color, backgroundColor: color, borderWidth: 2, tension: 0, spanGaps: true,
        pointRadius: (c) => (c.dataIndex === lastIdx ? 4.5 : 0), pointHoverRadius: 5, pointBackgroundColor: color, pointBorderColor: ink().surface, pointBorderWidth: 2 };
    }) },
    options: { ...baseOptions(normalize ? "Index (first check = 100)" : unit), plugins: { ...baseOptions().plugins, tooltip: { ...baseOptions().plugins.tooltip,
      itemSort: (a, b) => (b.parsed.y ?? -Infinity) - (a.parsed.y ?? -Infinity),
      callbacks: { label: (c) => (c.parsed.y === null ? null : ` ${normalize ? c.parsed.y.toFixed(1) : money(c.parsed.y, data.series[c.datasetIndex].currency)}   ${data.series[c.datasetIndex].title.slice(0, 40)}`) } } } },
  });
  $("#pr-c-legend").replaceChildren(...data.series.map((s) => el("span", { class: "inline-flex items-center gap-1.5" },
    (() => { const k = el("i", { class: "pr-key" }); k.style.color = colors[slotOf(s.id)]; return k; })(),
    el("span", { class: "max-w-[18rem] truncate text-ink", text: s.title }),
    el("span", { class: "text-ink-faint", text: s.stats.change_pct === null || s.stats.change_pct === undefined ? "" : `${s.stats.change_pct > 0 ? "+" : ""}${s.stats.change_pct}%` }))));
  $("#pr-c-table").replaceChildren(table([byDay ? "Day" : "Checked", ...data.series.map((s) => `${s.title.slice(0, 24)}${normalize ? " (index)" : ` (${s.currency || "?"})`}`)],
    days.map((d, j) => [label(d), ...rows.map((r) => (r[j] === null ? "—" : normalize ? r[j].toFixed(1) : money(r[j])))])));
}
$("#pr-compare-btn").addEventListener("click", () => openCompare([...state.selected]));
$("#pr-c-norm").addEventListener("change", renderCompare);
$("#pr-c-close").addEventListener("click", () => { $("#pr-compare").classList.add("hidden"); if (state.compareChart) { state.compareChart.destroy(); state.compareChart = null; } state.compare = null; });
$("#pr-c-table-btn").addEventListener("click", (e) => {
  const on = $("#pr-c-table").classList.toggle("hidden") === false;
  e.currentTarget.setAttribute("aria-pressed", on ? "true" : "false");
  e.currentTarget.textContent = on ? "Chart view" : "Table view";
});

/* ------------------------------------------------------------------ ask AI about the chart */
async function ask(scope, ids, input, liveBox, liveText) {
  const question = input.value.trim();
  if (question.length < 2) return;
  const res = await call(() => api.post("/api/products/ask", { product_ids: ids, question, scope }));
  if (!res) return;
  input.value = "";
  state.jobs.set(res.job_id, { scope, text: "", liveBox, liveText, question });
  liveBox.classList.remove("hidden");
  liveText.replaceChildren(el("div", { class: "mb-1 text-[13px] font-medium text-ink", text: question }), el("span", { class: "typing" }, el("span"), el("span"), el("span")));
}
$("#pr-d-ask").addEventListener("submit", (e) => { e.preventDefault(); if (state.detailId) ask("product", [state.detailId], $("#pr-d-q"), $("#pr-d-live"), $("#pr-d-live-text")); });
$("#pr-c-ask").addEventListener("submit", (e) => { e.preventDefault(); if (state.compareIds.length > 1) ask("compare", state.compareIds, $("#pr-c-q"), $("#pr-c-live"), $("#pr-c-live-text")); });
on("job.delta", (d) => {
  const job = d && state.jobs.get(d.job_id);
  if (!job) return;
  job.text += d.delta;
  const box = el("div", { class: "prose-chat text-[13px]" });
  setMarkdown(box, job.text);
  job.liveText.replaceChildren(el("div", { class: "mb-1 text-[13px] font-medium text-ink", text: job.question }), box);
});
on("job.done", (d) => {
  const job = d && state.jobs.get(d.job_id);
  if (!job) return;
  state.jobs.delete(d.job_id);
  job.liveBox.classList.add("hidden");
  if (d.status !== "succeeded") { toast(d.error || `The question ${d.status}.`, { level: "error" }); return; }
  if (job.scope === "product" && state.detailId) openDetail(state.detailId);
  if (job.scope === "compare" && state.compareIds.length > 1) openCompare(state.compareIds);
});

/* ------------------------------------------------------------------ live updates, theme, deep links */
const refreshDetail = debounce(() => { if (state.detailId) openDetail(state.detailId); }, 600);
onSync("product", ({ action, id }) => {
  if (action === "delete" && id === state.detailId) { closeDetail(); return; }
  if (id === state.detailId || id === null) refreshDetail();
});
new MutationObserver(() => { renderDetailChart(); renderCompare(); }).observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
const params = new URLSearchParams(location.search);
if (params.get("id")) openDetail(Number(params.get("id")));
if (params.get("compare")) {
  const ids = params.get("compare").split(",").map(Number).filter(Boolean).slice(0, MAX_COMPARE);
  ids.forEach((i) => { state.selected.add(i); slotOf(i); });
  $("#pr-sel-n").textContent = String(state.selected.size);
  $("#pr-compare-btn").disabled = state.selected.size < 2;
  openCompare(ids);
}
$$("[data-ai-send]").forEach((b) => { b.dataset.title = b.dataset.title || b.title || ""; });
