/*! Elvin Ace - charts pages: the visualization library (/charts, live + paginated, spreadsheet analysis and
    chart-from-image jobs) and one visualization (/charts/<id>: charts, table view, insight, stored Ask-AI Q&A). */
import { api } from "../core/api.js";
import { $, confirmDialog, debounce, el, promptDialog, timeAgo, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { onSync } from "../core/realtime.js";
import { setMarkdown } from "../core/md.js";
import { toggleTerminal } from "../core/terminal.js";
import { renderSpec } from "../charts/render.js";
import { mountAsk } from "../charts/ask.js";
import { aiBusy, progressLine, watchJob } from "../charts/jobs.js";
import { pickFiles } from "../charts/files.js";

const KIND_LABEL = { excel: "Spreadsheet", product: "Product", montecarlo: "Monte Carlo", market: "Market", plan: "Plan",
  data: "Data", image: "From image", estimate: "Estimate", receipts: "Receipts" };
const SUGGESTIONS = {
  excel: ["What is this data about?", "Which category contributes most?", "Are there worrying outliers?"],
  montecarlo: ["How likely is a 10% loss?", "What does the 95% VaR mean here?", "How wide is the range of outcomes?"],
  market: ["Which symbol was the most volatile?", "Summarise the risks"],
  image: ["What trend does this chart show?", "Which value is the highest?"],
  plan: ["Where can I save money?", "Which day is the most expensive?"],
  estimate: ["Which component drives the cost?", "How could the cost be reduced?"],
  receipts: ["Where did I spend the most?", "Any unusual purchases?"],
};

/* ---------------------------------------------------------------- library page */
function card(v) {
  const pin = el("span", { class: v.pinned ? "badge badge-brand" : "hidden", text: "Pinned" });
  return el("a", { href: v.url, class: "card card-hover p-4 flex flex-col gap-2 animate-rise" },
    el("div", { class: "flex items-center gap-2" },
      el("span", { class: "badge", text: KIND_LABEL[v.source_kind] || v.source_kind }), pin,
      el("span", { class: "ml-auto text-[11px] text-ink-faint", text: timeAgo(v.created_at) })),
    el("h3", { class: "font-medium leading-snug line-clamp-2", text: v.title }),
    v.excerpt ? el("p", { class: "text-sm text-ink-muted line-clamp-3", text: v.excerpt }) : null,
    el("div", { class: "mt-auto flex items-center gap-3 text-[11.5px] text-ink-faint" },
      el("span", { text: `${v.charts} chart${v.charts === 1 ? "" : "s"} · ${(v.chart_types || []).join(", ")}` }),
      el("span", { class: "ml-auto", text: `${v.questions || 0} question${v.questions === 1 ? "" : "s"}` })));
}

async function runFileJob({ button, purpose, title, url, label, statusRoot }) {
  const files = await pickFiles({ purpose, title });
  if (!files) return;
  aiBusy(button, true, "Working…");
  const line = progressLine();
  statusRoot.replaceChildren(line.root);
  line.set(0.05, `${label}: ${files[0].name}`);
  try {
    const { job_id } = await api.post(url, { file_id: files[0].id });
    toggleTerminal(true);
    watchJob(job_id, {
      onProgress: (p, m) => line.set(p, m),
      onStep: (m) => line.set(undefined, m),
      onDone: (e) => {
        aiBusy(button, false);
        if (e.status !== "succeeded") { statusRoot.replaceChildren(el("div", { class: "alert alert-error", text: e.error || "The job failed." })); return; }
        const r = e.result || {};
        if (r.is_chart === false) {
          statusRoot.replaceChildren(el("div", { class: "alert alert-info", text: `No chart found in ${r.file}. ${r.reason || ""}` }));
          return;
        }
        statusRoot.replaceChildren(el("div", { class: "alert alert-success flex items-center gap-3" },
          el("span", { class: "flex-1", text: `Ready: ${r.file || "visualization"}${r.charts ? ` - ${r.charts} chart${r.charts === 1 ? "" : "s"}` : ""}.` }),
          el("a", { title: "Open the new chart", class: "btn btn-sm btn-primary", href: r.url, text: "Open" })));
      },
    });
  } catch (err) {
    aiBusy(button, false);
    statusRoot.replaceChildren(el("div", { class: "alert alert-error", text: err.message }));
  }
}

function initLibrary() {
  const filters = { q: "", kind: "", pinned: "" };
  const list = liveList({ container: $("#viz-list"), url: "/api/viz", render: card, entity: "viz", limit: 24,
    empty: "No visualizations yet - analyse a spreadsheet, run a Monte Carlo simulation or plan a trip." });
  const apply = () => list.setParams({ q: filters.q, kind: filters.kind, pinned: filters.pinned });
  $("#viz-search").addEventListener("input", debounce((e) => { filters.q = e.target.value.trim(); apply(); }, 300));
  $("#viz-kind").addEventListener("change", (e) => { filters.kind = e.target.value; apply(); });
  $("#viz-pinned").addEventListener("change", (e) => { filters.pinned = e.target.checked ? "true" : ""; apply(); });
  const status = $("#tool-status");
  $("#analyze-sheet").addEventListener("click", (e) => runFileJob({ button: e.currentTarget, purpose: "sheet",
    title: "Analyse a spreadsheet", url: "/api/data/analyze", label: "Analysing", statusRoot: status }));
  $("#chart-from-image").addEventListener("click", (e) => runFileJob({ button: e.currentTarget, purpose: "image",
    title: "Find a chart in an image or PDF", url: "/api/data/chart-from-image", label: "Reading", statusRoot: status }));
}

/* ---------------------------------------------------------------- one visualization */
function factsTable(data) {
  const rows = [];
  const skip = new Set(["table", "ocr", "percentiles", "column_profiles", "summary", "facts", "receipts", "items", "days",
    "budget", "trends", "breakdowns", "correlations", "quality", "extracted", "warnings", "other_sheets", "sheets", "final"]);
  for (const [k, v] of Object.entries(data || {})) {
    if (skip.has(k) || v === null || typeof v === "object") continue;
    rows.push(el("tr", {}, el("th", { class: "text-left font-medium text-ink-muted pr-4 py-1 align-top", text: k.replace(/_/g, " ") }),
      el("td", { class: "py-1 tabular-nums break-all", text: typeof v === "number" ? String(Math.round(v * 10000) / 10000) : String(v) })));
  }
  if (data?.table?.columns) {
    const t = data.table;
    return el("div", { class: "space-y-3" },
      rows.length ? el("table", { class: "text-sm" }, el("tbody", {}, ...rows)) : null,
      el("div", { class: "overflow-auto max-h-72 rounded-xl border border-line" },
        el("table", { class: "w-full text-[12.5px] tabular-nums" },
          el("thead", {}, el("tr", {}, ...t.columns.map((c) => el("th", { class: "px-2.5 py-1.5 text-left bg-surface-2 sticky top-0", text: c })))),
          el("tbody", {}, ...t.rows.slice(0, 300).map((r) => el("tr", { class: "border-b border-line" }, ...r.map((c) => el("td", { class: "px-2.5 py-1", text: c === null ? "–" : String(c) }))))))));
  }
  return rows.length ? el("table", { class: "text-sm" }, el("tbody", {}, ...rows)) : el("p", { class: "text-sm text-ink-faint", text: "No extra facts stored." });
}

async function initView(root) {
  const vizId = Number(root.dataset.vizId);
  let charts = null;
  let v = null;
  const titleEl = $("#viz-title");
  async function load() {
    try { v = await api.get(`/api/viz/${vizId}`); } catch (e) {
      $("#viz-charts").replaceChildren(el("div", { class: "alert alert-error", text: e.message }));
      return;
    }
    titleEl.textContent = v.title;
    document.title = `${v.title} · Elvin Ace`;
    $("#viz-kind").textContent = KIND_LABEL[v.source_kind] || v.source_kind;
    $("#viz-meta").textContent = `Created ${timeAgo(v.created_at)}${v.source_ref ? ` · ${v.source_ref}` : ""}`;
    $("#viz-pin").textContent = v.pinned ? "Unpin" : "Pin";
    $("#viz-disclaimer").textContent = v.disclaimer || "";
    charts?.destroy();
    charts = renderSpec($("#viz-charts"), v.chart, { height: v.source_kind === "montecarlo" ? "h-80" : "h-72" });
    setMarkdown($("#viz-insight"), v.insight || "_No insight stored._");
    $("#viz-facts").replaceChildren(factsTable(v.data));
  }
  await load();
  mountAsk({ root: $("#viz-ask"), vizId, limit: Number(root.dataset.limit || 200), suggestions: SUGGESTIONS[v?.source_kind] || [] });

  $("#viz-pin").addEventListener("click", async () => {
    try { await api.patch(`/api/viz/${vizId}`, { pinned: !v.pinned }); await load(); } catch (e) { toast(e.message, { level: "error" }); }
  });
  $("#viz-rename").addEventListener("click", async () => {
    const title = await promptDialog("Rename visualization", { label: "Title", value: v?.title || "" });
    if (!title) return;
    try { await api.patch(`/api/viz/${vizId}`, { title }); await load(); } catch (e) { toast(e.message, { level: "error" }); }
  });
  $("#viz-delete").addEventListener("click", async () => {
    const n = v?.questions || 0;
    if (!(await confirmDialog("Delete this visualization?", `The chart, its data and ${n} stored question${n === 1 ? "" : "s"} with answers are deleted on every device. This cannot be undone.`, { danger: true, okLabel: "Delete" }))) return;
    try { await api.del(`/api/viz/${vizId}`); toast("Visualization deleted", { level: "success" }); location.href = "/charts"; }
    catch (e) { toast(e.message, { level: "error" }); }
  });
  onSync("viz", ({ action, id }) => {
    if (id !== vizId) return;
    if (action === "delete") {
      toast("This visualization was deleted on another device.", { level: "warn" });
      setTimeout(() => { location.href = "/charts"; }, 1200);
    } else if (action === "update") load();
  });
}

const viewRoot = document.getElementById("viz-view");
if (viewRoot) initView(viewRoot); else if (document.getElementById("viz-list")) initLibrary();
