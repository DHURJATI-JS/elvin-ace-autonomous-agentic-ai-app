/*! Elvin Ace - Insights page: News / Scams / Market tabs. Feeds are paginated + searchable and refresh live on
    every device when an update stores new items; "Update now" runs a background job with progress in the terminal.
    Market: watchlist, price + volume charts, Monte Carlo simulations and AI suggestions (never financial advice).
    Local / Global: each feed has a Local section (the user's country / city from Settings) next to Global; the
    Market tab shows the local market (main index + local currency vs USD) and converted prices ("≈ EUR 1,234
    (USD 1,342.10)") in the price currency chosen here or in Settings. */
import { api, qs } from "../core/api.js";
import { $, $$, confirmDialog, debounce, el, timeAgo, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { onSync } from "../core/realtime.js";
import { setMarkdown } from "../core/md.js";
import { toggleTerminal } from "../core/terminal.js";
import { STATUS, fmt, renderSpec, sparkline } from "../charts/render.js";
import { aiBusy, progressLine, watchJob } from "../charts/jobs.js";
import { askElvin, contextMenu, copyText } from "../menus.js";
import { saving } from "../core/saving.js";

const root = $("#insights-root");
const TAB_CATEGORY = { news: "news", scams: "scam", market: "market" };
const ACTIVE = ["border-brand-500", "text-ink", "font-medium"];
const IDLE = ["border-transparent", "text-ink-muted", "hover:text-ink"];
const lists = {};
let current = root.dataset.tab || "news";
const locationKnown = root.dataset.locationKnown === "true";
const regionOf = { news: locationKnown ? "local" : "global", scam: locationKnown ? "local" : "global", market: locationKnown ? "local" : "global" };

/* ---------------------------------------------------------------- feeds */
const shown = new Map(); // "news:<id>" / "tech:<id>" -> item of a rendered card (right-click menus)

function newsCard(item) {
  shown.set(`news:${item.id}`, item);
  const tags = (item.tags || []).slice(0, 3).map((t) => el("span", { class: "chip", text: t }));
  if (item.region) tags.unshift(el("span", { class: "badge badge-brand", text: "Local", title: `Local item (${item.region})` }));
  return el("article", { class: "card card-hover p-4 flex flex-col gap-2 animate-rise" },
    el("div", { class: "flex items-center gap-2 text-[11.5px] text-ink-faint" },
      el("span", { class: "truncate", text: item.feed }), el("span", { text: "·" }),
      el("time", { datetime: item.published_at || item.fetched_at || "", text: timeAgo(item.published_at || item.fetched_at) })),
    el("h3", { class: "font-medium leading-snug" },
      el("a", { href: item.url, target: "_blank", rel: "noopener noreferrer nofollow", class: "hover:text-brand-400", text: item.title })),
    item.summary ? el("p", { class: "text-sm text-ink-muted line-clamp-3", text: item.summary }) : null,
    el("div", { class: "mt-auto flex flex-wrap items-center gap-1.5 pt-1" }, ...tags,
      el("span", { class: "ml-auto text-[11px] text-ink-faint", text: item.host })));
}

const EMPTY = {
  local: "No local items yet - press Update now to fetch the local feeds for your location.",
  global: "Nothing here yet - press Update now to fetch the feeds.",
};

function ensureFeed(category) {
  if (lists[category]) return;
  const container = $(`[data-list="${category}"]`);
  if (!container) return;
  const search = $(`[data-search="${category}"]`);
  const params = () => ({ category, region: regionOf[category], q: search?.value.trim() || "" });
  lists[category] = liveList({ container, url: "/api/insights/items", params: params(), render: newsCard, entity: "news",
    limit: 20, empty: EMPTY[regionOf[category]] || EMPTY.global });
  search?.addEventListener("input", debounce(() => lists[category].setParams(params()), 350));
  const sw = $(`[data-region-switch="${category}"]`);
  sw?.querySelectorAll("[data-region]").forEach((b) => b.addEventListener("click", () => {
    regionOf[category] = b.dataset.region;
    sw.querySelectorAll("[data-region]").forEach((x) => x.setAttribute("aria-checked", String(x === b)));
    lists[category].setParams(params());
  }));
}

/* ---------------------------------------------------------------- tabs */
function setTab(name, push = true) {
  current = name;
  for (const tab of Object.keys(TAB_CATEGORY)) {
    const a = $(`#tab-${tab}`);
    const on = tab === name;
    a.classList.remove(...(on ? IDLE : ACTIVE));
    a.classList.add(...(on ? ACTIVE : IDLE));
    a.setAttribute("aria-selected", String(on));
    $(`#panel-${tab}`).classList.toggle("hidden", !on);
  }
  if (push) history.replaceState(null, "", `/insights/${name}`);
  document.title = `${name[0].toUpperCase()}${name.slice(1)} · Elvin Ace`;
  ensureFeed(TAB_CATEGORY[name]);
  if (name === "scams") initScams();
  if (name === "market") initMarket();
}
$$('[role="tab"]').forEach((a) => a.addEventListener("click", (e) => { e.preventDefault(); setTab(a.dataset.tab); }));

/* ---------------------------------------------------------------- update now + status */
const statusEl = $("#update-status");
const progressBox = $("#update-progress");
let watching = null;

function follow(jobId) {
  if (watching === jobId) return;
  watching = jobId;
  const line = progressLine();
  progressBox.replaceChildren(line.root);
  progressBox.classList.remove("hidden");
  line.set(0.03, "Update queued…");
  aiBusy($("#update-now"), true, "Updating…");
  watchJob(jobId, {
    onProgress: (p, m) => line.set(p, m),
    onStep: (m) => line.set(undefined, m),
    onDone: (e) => {
      watching = null;
      aiBusy($("#update-now"), false);
      progressBox.classList.add("hidden");
      if (e.status === "succeeded") {
        const cats = e.result?.feeds?.categories || {};
        const n = Object.values(cats).reduce((s, c) => s + (c.new || 0), 0);
        const learned = e.result?.knowledge?.learned || 0;
        toast(`${n} new item${n === 1 ? "" : "s"}${learned ? `, ${learned} scam technique${learned === 1 ? "" : "s"} learned` : ""}.`, { level: "success", title: "Update finished" });
      } else toast(e.error || "The update failed.", { level: "error", title: "Update failed" });
      refreshStatus();
    },
  });
}

async function refreshStatus() {
  try {
    const s = await api.get("/api/insights/status");
    const next = s.next_run ? new Date(s.next_run) : null;
    const parts = [];
    parts.push(s.last_ok ? `Updated ${timeAgo(s.last_ok)}` : "Not updated yet");
    if (next) parts.push(`next ${next.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" })}`);
    const c = s.counts || {};
    statusEl.textContent = `${parts.join(" · ")} · ${c.news || 0} news, ${c.scam || 0} scam, ${c.market || 0} market items`;
    if (s.running_job) follow(s.running_job.id);
  } catch { statusEl.textContent = ""; }
}

$("#update-now").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  aiBusy(btn, true, "Starting…");
  try {
    const r = await api.post("/api/insights/update", { categories: ["news", "scam", "market"], market: true });
    toggleTerminal(true);
    if (!r.created) toast("An update is already running - following it.", { level: "info" });
    follow(r.job_id);
  } catch (err) { aiBusy(btn, false); toast(err.message, { level: "error" }); }
});
onSync("insights_status", () => refreshStatus());
onSync("news", ({ data }) => {
  if (data?.new > 0 && !watching) toast(`${data.new} new ${data.category} item${data.new === 1 ? "" : "s"}`, { level: "info", timeout: 3500 });
});

/* ---------------------------------------------------------------- scams */
let scamsReady = false;
const VERDICT = {
  scam: { label: "Likely a scam", color: STATUS.critical, cls: "border-bad/40 bg-bad/10", icon: "⚠" },
  suspicious: { label: "Suspicious", color: STATUS.warning, cls: "border-warn/40 bg-warn/10", icon: "!" },
  safe: { label: "No scam signals found", color: STATUS.good, cls: "border-ok/40 bg-ok/10", icon: "✓" },
};

function verdictCard(r) {
  const v = VERDICT[r.verdict] || VERDICT.suspicious;
  const meter = el("div", { class: "h-2 rounded-full bg-surface-3 overflow-hidden" }, el("div", { class: "h-full rounded-full" }));
  const fill = meter.firstChild;
  fill.style.width = `${Math.max(3, r.score)}%`;
  fill.style.background = v.color;
  const badge = el("span", { class: "size-9 rounded-full grid place-items-center font-bold", "aria-hidden": "true", text: v.icon });
  badge.style.background = v.color;
  badge.style.color = r.verdict === "suspicious" ? "#0b0b0b" : "#ffffff";
  return el("div", { class: `rounded-2xl border p-4 space-y-3 animate-pop ${v.cls}` },
    el("div", { class: "flex items-center gap-3" },
      badge,
      el("div", { class: "flex-1" }, el("div", { class: "font-semibold text-ink", text: v.label }), el("div", { class: "text-xs text-ink-muted", text: `Risk score ${r.score}/100` }))),
    meter,
    r.reasons?.length ? el("ul", { class: "list-disc pl-5 text-sm space-y-1" }, ...r.reasons.slice(0, 8).map((x) => el("li", { text: x }))) : null,
    r.knowledge_matches?.length ? el("p", { class: "text-xs text-ink-muted", text: `Known techniques: ${r.knowledge_matches.map((m) => m.title).join("; ")}` }) : null,
    el("p", { class: "text-sm" }, el("strong", { text: "What to do: " }), r.advice || ""),
    r.llm_error ? el("p", { class: "text-[11px] text-ink-faint", text: r.llm_error }) : null,
    r.learned_pending ? el("p", { class: "text-[11px] text-ink-faint", text: "A new technique was noted for review on the Knowledge page." }) : null);
}

function techniqueCard(k) {
  shown.set(`tech:${k.id}`, k);
  const phrases = (k.indicators?.phrases || []).slice(0, 3);
  let host = "";
  try { host = k.source_ref ? new URL(k.source_ref).hostname.replace(/^www\./, "") : ""; } catch { host = ""; }
  const sev = { high: "badge-bad", medium: "badge-warn", low: "badge" }[k.severity] || "badge";
  return el("article", { class: "rounded-xl border border-line bg-surface-0/40 p-3 space-y-1.5 animate-rise" },
    el("div", { class: "flex items-center gap-2" },
      el("span", { class: `badge ${sev}`, text: k.severity }),
      k.status !== "active" ? el("span", { class: "badge", text: k.status }) : null,
      el("span", { class: "ml-auto text-[11px] text-ink-faint", text: timeAgo(k.created_at) })),
    el("h4", { class: "text-sm font-medium leading-snug", text: k.title }),
    el("p", { class: "text-xs text-ink-muted line-clamp-3", text: k.description }),
    phrases.length ? el("div", { class: "flex flex-wrap gap-1" }, ...phrases.map((p) => el("span", { class: "chip", text: `“${p}”` }))) : null,
    host ? el("a", { title: "Read where this comes from in a new tab", class: "text-[11px] text-brand-400", href: k.source_ref, target: "_blank", rel: "noopener noreferrer nofollow", text: `source: ${host}` }) : null);
}

function initScams() {
  if (scamsReady) return;
  scamsReady = true;
  liveList({ container: $("#techniques"), url: "/api/insights/techniques", render: techniqueCard, entity: "knowledge", limit: 12,
    empty: "No techniques learned yet - they arrive with the next scam-feed update." });
  const form = $("#scam-form");
  const out = $("#scam-result");
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    e.stopPropagation();
    const text = $("#scam-text").value.trim();
    if (text.length < 3) { $("#scam-text").focus(); return; }
    const btn = $("#scam-check");
    aiBusy(btn, true, "Checking…");
    const line = progressLine();
    out.replaceChildren(line.root);
    line.set(0.1, "Checking rules, learned techniques and asking the AI…");
    try {
      const { job_id } = await api.post("/api/insights/scam-check", { text });
      watchJob(job_id, {
        onStep: (m) => line.set(undefined, m),
        onDone: (ev) => {
          aiBusy(btn, false);
          out.replaceChildren(ev.status === "succeeded" ? verdictCard(ev.result) : el("div", { class: "alert alert-error", text: ev.error || "The check failed." }));
        },
      });
    } catch (err) { aiBusy(btn, false); out.replaceChildren(el("div", { class: "alert alert-error", text: err.message })); }
  });
}

/* ---------------------------------------------------------------- market */
let marketReady = false;
let selected = null;
let range = 365;
let detailCharts = null;
let mcCharts = null;
const sparks = [];

function delta(value) {
  if (value === null || value === undefined) return el("span", { class: "text-ink-faint", text: "–" });
  const up = value >= 0;
  return el("span", { class: up ? "text-[#006c10] dark:text-[#53c556]" : "text-[#c0392b] dark:text-[#eb6263]", text: `${up ? "▲" : "▼"} ${Math.abs(value).toFixed(2)}%` });
}

function tile(label, value, extra = null) {
  return el("div", { class: "rounded-xl border border-line bg-surface-0/50 px-3 py-2 min-w-0" },
    el("div", { class: "text-[11px] text-ink-faint truncate", text: label }),
    el("div", { class: "text-[15px] font-semibold truncate" }, value instanceof Node ? value : String(value ?? "–")), extra);
}

function convertedLine(s) {
  if (!s.converted) return null;
  return el("div", { class: "text-[11px] text-ink-muted truncate tabular-nums", title: `${s.converted.text} - daily reference rate, illustrative only`, text: s.converted.text });
}

function watchCard(s) {
  const canvas = el("canvas", { "aria-hidden": "true" });
  const remove = el("button", { title: `Remove ${s.display} from your watchlist`, class: "btn-icon size-7 absolute top-1.5 right-1.5", type: "button", "aria-label": `Remove ${s.display}`, text: "×" });
  const node = el("div", { class: `card card-hover relative p-3 cursor-pointer space-y-1 ring-brand-500/60 ${selected === s.symbol ? "ring-2" : ""}`, role: "button", tabindex: "0", "aria-label": `Show ${s.display}`, dataset: { symbol: s.symbol } },
    remove,
    el("div", { class: "pr-6" }, el("div", { class: "font-semibold text-sm", text: s.display }), el("div", { class: "text-[11px] text-ink-faint truncate", text: s.name })),
    el("div", { class: "text-[15px] font-semibold tabular-nums", text: s.last_price === null ? "–" : `${s.currency && s.currency !== "GBX" ? `${s.currency} ` : ""}${fmt(s.last_price, { decimals: s.last_price < 10 ? 4 : 2 })}${s.currency === "GBX" ? " p" : ""}` }),
    convertedLine(s),
    el("div", { class: "text-xs" }, delta(s.change_pct)),
    el("div", { class: "relative h-9 overflow-hidden" }, s.spark?.length > 1 ? canvas : null)); // an empty canvas is 300 px wide
  node.addEventListener("click", (e) => { if (!e.target.closest("button")) selectSymbol(s.symbol); });
  node.addEventListener("keydown", (e) => { if (e.key === "Enter") selectSymbol(s.symbol); });
  remove.addEventListener("click", async () => {
    if (!(await confirmDialog(`Remove ${s.display}?`, "It disappears from the watchlist on every device and its cached prices are deleted.", { danger: true, okLabel: "Remove" }))) return;
    try { await api.del(`/api/market/watchlist/${s.id}`); } catch (err) { toast(err.message, { level: "error" }); }
  });
  if (s.spark?.length > 1) requestAnimationFrame(() => sparks.push(sparkline(canvas, s.spark, { up: s.spark[s.spark.length - 1] >= s.spark[0] })));
  return node;
}

/* ---------------------------------------------------------------- local market + price currency */
const localSparks = [];

function localTile(item) {
  const canvas = el("canvas", { "aria-hidden": "true" });
  const value = item.last_price === null ? "–" : fmt(item.last_price, { decimals: item.role === "fx" || item.last_price < 10 ? 4 : 2 });
  const node = el("div", { class: "rounded-xl border border-line bg-surface-0/50 p-3 space-y-1 min-w-0", title: item.role === "fx" ? `${item.name}: local currency units per 1 US dollar` : `${item.name}: main stock index (points)` },
    el("div", { class: "text-[11px] text-ink-faint truncate", text: item.role === "fx" ? "Currency vs US dollar" : "Main index" }),
    el("div", { class: "font-semibold text-sm truncate", text: item.role === "fx" ? item.name : `${item.name} (${item.display})` }),
    el("div", { class: "text-[15px] font-semibold tabular-nums", text: value }),
    el("div", { class: "text-xs flex items-center gap-2" }, delta(item.change_pct), item.as_of ? el("span", { class: "text-ink-faint", text: item.as_of }) : null),
    el("div", { class: "relative h-9 overflow-hidden" }, item.spark?.length > 1 ? canvas : null));
  if (item.spark?.length > 1) requestAnimationFrame(() => localSparks.push(sparkline(canvas, item.spark, { up: item.spark[item.spark.length - 1] >= item.spark[0] })));
  return node;
}

async function loadLocalMarket() {
  const box = $("#local-market-tiles");
  if (!box || !locationKnown) return;
  try {
    const d = await api.get("/api/market/local");
    localSparks.splice(0).forEach((s) => s?.destroy());
    const tiles = (d.items || []).map(localTile);
    if (!d.has_index) tiles.push(el("p", { class: "text-xs text-ink-faint self-center", text: `No main stock index is configured for ${d.country_name || "your country"} yet.` }));
    if (d.missing?.length) tiles.push(el("p", { class: "text-xs text-ink-faint self-center", text: "Downloading local prices - this updates by itself." }));
    box.replaceChildren(...tiles);
  } catch (e) { box.replaceChildren(el("div", { class: "alert alert-error col-span-full", text: e.message })); }
}

async function initCurrencySelect(current) {
  const sel = $("#price-currency");
  if (!sel || sel.dataset.ready) { if (sel && current) sel.value = current.mode === "auto" ? "auto" : current.code; return; }
  sel.dataset.ready = "1";
  let codes = [];
  try { codes = (await api.get("/api/settings/location/options")).currencies || []; } catch { codes = current ? [current.code] : []; }
  sel.replaceChildren(el("option", { value: "auto", text: current?.mode === "auto" ? `Auto (${current.code})` : "Auto (from location)" }),
    ...codes.map((c) => el("option", { value: c, text: c })));
  if (current) sel.value = current.mode === "auto" ? "auto" : current.code;
  let shownCode = sel.value;
  sel.addEventListener("change", async () => {
    const { ok, value: r } = await saving(sel, () => api.put("/api/settings/currency", { code: sel.value }), { undo: () => { sel.value = shownCode; } });
    if (!ok) return;
    shownCode = sel.value;
    sel.options[0].textContent = r.currency.mode === "auto" ? `Auto (${r.currency.code})` : "Auto (from location)";
    loadWatchlist();
  });
}

async function loadWatchlist() {
  const box = $("#watchlist");
  try {
    const page = await api.get("/api/market/watchlist");
    initCurrencySelect(page.price_currency);
    const note = $("#fx-note");
    if (note && page.fx) note.textContent = `${page.fx.disclaimer}${page.fx.as_of ? ` Rates as of ${page.fx.as_of}${page.fx.stale ? " (cached - offline)" : ""}` : " No exchange rates downloaded yet."}${page.fx.sources?.length ? ` · ${page.fx.sources.map((x) => x.name).join(", ")}` : ""}`;
    sparks.splice(0).forEach((s) => s?.destroy());
    box.replaceChildren(...page.items.map(watchCard));
    if (!page.items.length) box.replaceChildren(el("p", { class: "empty col-span-full", text: "Your watchlist is empty - add a symbol." }));
    if (!selected && page.items.length) selectSymbol(page.items[0].symbol);
  } catch (e) { box.replaceChildren(el("div", { class: "alert alert-error col-span-full", text: e.message })); }
}

async function loadDetail() {
  if (!selected) return;
  const card = $("#symbol-detail");
  card.classList.remove("hidden");
  $$("[data-range]").forEach((b) => b.classList.toggle("text-brand-400", Number(b.dataset.range) === range));
  try {
    const h = await api.get(`/api/market/history${qs({ symbol: selected, days: range })}`);
    $("#detail-title").textContent = `${h.display} · ${h.name}`;
    $("#detail-sub").textContent = h.updated_at ? `Prices updated ${timeAgo(h.updated_at)} · ${h.points} daily closes` : "No prices cached yet - refreshing…";
    const s = h.stats || {};
    $("#detail-stats").replaceChildren(
      tile("Last close", s.last !== undefined ? fmt(s.last) : "–"), tile("1 day", delta(s.change_1d)), tile("1 month", delta(s.change_1m)),
      tile("1 year", delta(s.change_1y)), tile("Year to date", delta(s.change_ytd)),
      tile("Volatility (1y)", s.volatility_1y !== undefined && s.volatility_1y !== null ? `${s.volatility_1y.toFixed(1)}%` : "–"),
      tile("Max drawdown (1y)", s.max_drawdown_1y !== undefined && s.max_drawdown_1y !== null ? `${s.max_drawdown_1y.toFixed(1)}%` : "–"));
    detailCharts?.destroy();
    if (h.spec) detailCharts = renderSpec($("#detail-charts"), h.spec, { height: "h-64" });
    else {
      $("#detail-charts").replaceChildren(el("p", { class: "empty", text: "No price history yet. It is being downloaded - this view updates by itself." }));
      api.post("/api/market/refresh", { symbols: [selected] }).catch(() => {});
    }
  } catch (e) { $("#detail-charts").replaceChildren(el("div", { class: "alert alert-error", text: e.message })); }
}

function selectSymbol(symbol) {
  selected = symbol;
  $("#mc-symbol").value = symbol.replace(/\.us$/, "").toUpperCase();
  $$("#watchlist .card").forEach((c) => c.classList.toggle("ring-2", c.dataset.symbol === symbol));
  loadDetail();
  loadLatestMc(symbol);
}

function mcTiles(d) {
  return el("div", { class: "grid gap-2 grid-cols-2 sm:grid-cols-4" },
    tile("Probability of loss", `${(d.prob_loss * 100).toFixed(1)}%`),
    tile("Median outcome", `${d.median_return >= 0 ? "+" : ""}${(d.median_return * 100).toFixed(1)}%`),
    tile("95% VaR", `${(d.var95 * 100).toFixed(1)}%`),
    tile("95% CVaR", `${(d.cvar95 * 100).toFixed(1)}%`));
}

function showMc(viz) {
  const box = $("#mc-result");
  mcCharts?.destroy();
  if (!viz) { box.replaceChildren(); return; }
  const charts = el("div", { class: "space-y-6" });
  box.replaceChildren(
    el("div", { class: "flex items-center gap-2 text-xs text-ink-faint" }, el("span", { text: `${viz.title} · ${timeAgo(viz.created_at)}` }),
      el("a", { title: "Open the simulation as a chart and ask questions about it", class: "ml-auto text-brand-400 underline underline-offset-2", href: viz.url, text: "Ask AI about it" })),
    mcTiles(viz.data), charts);
  mcCharts = renderSpec(charts, viz.chart, { height: "h-72" });
}

async function loadLatestMc(symbol) {
  try { const r = await api.get(`/api/market/montecarlo/latest${qs({ symbol })}`); showMc(r.viz); } catch { showMc(null); }
}

async function loadLatestAdvice() {
  try {
    const r = await api.get("/api/market/advice/latest");
    if (r.viz) {
      setMarkdown($("#advice-output"), r.viz.insight);
      const link = $("#advice-link");
      link.href = r.viz.url;
      link.classList.remove("hidden");
    } else setMarkdown($("#advice-output"), "_No suggestions yet - generate them from your watchlist._");
  } catch { /* ignore */ }
}

function initMarket() {
  if (marketReady) return;
  marketReady = true;
  loadWatchlist();
  loadLocalMarket();
  loadLatestAdvice();
  const reload = debounce(() => { loadWatchlist(); loadLocalMarket(); if (selected) loadDetail(); }, 600);
  onSync("market", reload);
  onSync("viz", ({ action, data }) => { if (action === "create" && data?.source_kind === "montecarlo" && selected) loadLatestMc(selected); });
  $$("[data-range]").forEach((b) => b.addEventListener("click", () => { range = Number(b.dataset.range); loadDetail(); }));
  $("#add-symbol").addEventListener("submit", async (e) => {
    e.preventDefault();
    e.stopPropagation();
    const input = $("#symbol-input");
    const symbol = input.value.trim();
    if (!symbol) return;
    try {
      const s = await api.post("/api/market/watchlist", { symbol });
      input.value = "";
      toast(`${s.display} added - downloading prices…`, { level: "success" });
      selected = s.symbol;
      loadWatchlist();
    } catch (err) { toast(err.message, { level: "error" }); }
  });
  $("#refresh-market").addEventListener("click", async () => {
    try { await api.post("/api/market/refresh", { symbols: [] }); toast("Refreshing prices - progress in the terminal.", { level: "info" }); toggleTerminal(true); }
    catch (err) { toast(err.message, { level: "error" }); }
  });
  $("#mc-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    e.stopPropagation();
    const btn = $("#mc-run");
    const seedRaw = $("#mc-seed").value.trim();
    const body = { symbol: $("#mc-symbol").value.trim(), days: Number($("#mc-days").value), paths: Number($("#mc-paths").value) };
    if (seedRaw) {
      if (!/^\d{1,9}$/.test(seedRaw)) { toast("The seed must be a whole number.", { level: "warn" }); return; }
      body.seed = Number(seedRaw);
    }
    if (!body.symbol) { $("#mc-symbol").focus(); return; }
    aiBusy(btn, true, "Simulating…");
    const line = progressLine();
    $("#mc-status").replaceChildren(line.root);
    line.set(0.05, "Queued");
    try {
      const { job_id } = await api.post("/api/market/montecarlo", body);
      watchJob(job_id, {
        onProgress: (p, m) => line.set(p, m), onStep: (m) => line.set(undefined, m),
        onDone: async (ev) => {
          aiBusy(btn, false);
          if (ev.status !== "succeeded") { $("#mc-status").replaceChildren(el("div", { class: "alert alert-error", text: ev.error || "The simulation failed." })); return; }
          $("#mc-status").replaceChildren();
          try { showMc(await api.get(`/api/viz/${ev.result.viz_id}`)); } catch (err) { toast(err.message, { level: "error" }); }
        },
      });
    } catch (err) { aiBusy(btn, false); $("#mc-status").replaceChildren(el("div", { class: "alert alert-error", text: err.message })); }
  });
  $("#advice-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    e.stopPropagation();
    const btn = $("#advice-run");
    aiBusy(btn, true, "Thinking…");
    const out = $("#advice-output");
    const status = $("#advice-status");
    const line = progressLine();
    status.replaceChildren(line.root);
    line.set(0.05, "Collecting watchlist statistics…");
    let text = "";
    try {
      const { job_id } = await api.post("/api/market/advice", { risk: $("#advice-risk").value, horizon: $("#advice-horizon").value });
      watchJob(job_id, {
        onDelta: (d) => { text += d; setMarkdown(out, text); },
        onStep: (m) => line.set(undefined, m), onProgress: (p, m) => line.set(p, m),
        onDone: (ev) => {
          aiBusy(btn, false);
          status.replaceChildren();
          if (ev.status !== "succeeded") { status.replaceChildren(el("div", { class: "alert alert-error", text: ev.error || "No suggestions could be generated." })); return; }
          setMarkdown(out, ev.result.text);
          const link = $("#advice-link");
          link.href = ev.result.url;
          link.classList.remove("hidden");
        },
      });
    } catch (err) { aiBusy(btn, false); status.replaceChildren(el("div", { class: "alert alert-error", text: err.message })); }
  });
}

/* ---------------------------------------------------------------- right-click menus (menus.js) */
const webLink = (url) => (/^https?:\/\//i.test(url || "") ? url : null);

function askAboutItem(title, about, url) {
  return askElvin({ title: `About: ${title}`.slice(0, 200), context: url ? `Source: ${url}` : "",
    question: `${about}\n\n“${title}”${url ? `\nSource: ${url}` : ""}` }).catch((e) => toast(e.message, { level: "error", title: "No chat started" }));
}

function newsItems(item) {
  const url = webLink(item.url);
  return [
    url ? { label: "Open the source", icon: "open", href: url, newTab: true } : null,
    url ? { label: "Copy link", icon: "link", action: () => copyText(url, "Link") } : null,
    { label: "Ask Elvin about it…", icon: "sparkles", action: () => askAboutItem(item.title, `Tell me more about this ${item.category === "scam" ? "scam report" : item.category === "market" ? "market news" : "news item"} and why it matters to me.${item.summary ? `\n\nSummary: ${item.summary}` : ""}`, url) },
    "-",
    { label: "Copy title", icon: "copy", action: () => copyText(item.title, "Title") },
  ];
}

function techniqueItems(k) {
  const url = webLink(k.source_ref);
  return [
    url ? { label: "Open the source", icon: "open", href: url, newTab: true } : null,
    { label: "Ask Elvin about it…", icon: "sparkles", action: () => askAboutItem(k.title, `How does this scam technique work, and how do I recognise and avoid it?\n\n${k.description || ""}`, url) },
    { label: "Open on the Knowledge page", icon: "shield", href: "/knowledge" },
    "-",
    { label: "Copy text", icon: "copy", action: () => copyText([k.title, k.description].filter(Boolean).join("\n"), "Text") },
  ];
}

contextMenu(root, "[data-list] [data-key]", (node) => {
  const item = shown.get(`news:${node.dataset.key}`);
  return item ? newsItems(item) : null;
}, { title: (node) => shown.get(`news:${node.dataset.key}`)?.feed || "News" });
contextMenu(root, "#techniques [data-key]", (node) => {
  const k = shown.get(`tech:${node.dataset.key}`);
  return k ? techniqueItems(k) : null;
}, { title: "Scam technique" });
contextMenu(root, "#watchlist [data-symbol]", (node) => {
  const symbol = node.dataset.symbol;
  const name = node.querySelector(".font-semibold")?.textContent || symbol;
  return [
    { label: "Show the chart", icon: "eye", action: () => selectSymbol(symbol) },
    { label: "Ask Elvin about it…", icon: "sparkles", action: () => askAboutItem(name, "What is happening with this market symbol lately? Explain the recent moves and the main risks (not financial advice).", null) },
    "-",
    { label: "Remove from the watchlist…", icon: "trash", danger: true, action: () => node.querySelector("button[aria-label^='Remove']")?.click() },
  ];
}, { title: (node) => node.dataset.symbol || "Symbol" });

/* ---------------------------------------------------------------- boot */
// The location changed (here or on another device): the Local sections are rendered for the old place -> reload.
onSync("location", ({ data }) => {
  const country = data?.location?.country || "";
  if (country !== (root.dataset.locationCountry || "")) window.location.reload();
  else if (marketReady) loadWatchlist();
});
setTab(current, false);
refreshStatus();
