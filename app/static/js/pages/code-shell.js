/*! Elvin Ace - code-shell.js: shared parts of the code pages.
    - "A slower model is answering" banner: shown while a coding task is answered by a CPU model in Docker instead
      of the GPU / gateway model (job.provider events + the task's stored provider; hidden when the task ends).
    - AI usage & cost panel: calls, tokens, latency and estimated cost per provider with recommendations
      (loaded when the panel is opened). */
import { api, qs } from "../core/api.js";
import { $, dialog, el, toast } from "../core/ui.js";
import { on, onSync } from "../core/realtime.js";
import { fmtMs } from "./code-common.js";

const root = document.getElementById("code-page");
const projectId = Number(root?.dataset.projectId || 0);
const ACTIVE = new Set(["queued", "planning", "writing", "awaiting", "applying", "testing", "fixing"]);
const banner = $("#slow-model-banner");
let bannerTask = null;

/* ------------------------------------------------------------------ slower-model banner */
function showBanner(p) {
  if (!banner) return;
  if (!p || !p.slow) {
    banner.classList.add("hidden");
    bannerTask = null;
    return;
  }
  bannerTask = p.task_id || null;
  const why = p.fallback ? "the GPU / gateway model is unavailable or busy" : "it is the model this effort level uses";
  const what = p.role === "plan" ? "planning" : "writing the code";
  banner.className = "alert alert-warn flex flex-wrap items-center gap-x-3 gap-y-1 animate-fade";
  banner.replaceChildren(
    el("span", { class: "font-medium", text: "A slower model is answering" }),
    el("span", { class: "text-[13px] text-ink-muted min-w-0", text: `${p.label || p.provider} is ${what} on the CPU (${why})${p.effort_capped ? " - effort is capped at medium" : ""}. Answers take longer than usual.` }),
    el("a", { title: "See which models answer and how fast", href: "/system", class: "ml-auto text-xs text-brand-400 underline underline-offset-2", text: "System status" }));
}

async function initialBanner() {
  if (!banner || !projectId) return;
  try {
    const page = await api.get(`/api/code/projects/${projectId}/tasks${qs({ limit: 1 })}`);
    const t = page.items?.[0];
    if (t && ACTIVE.has(t.status) && t.provider?.slow) showBanner(t.provider);
  } catch { /* the banner is optional */ }
}

on("job.provider", (d) => {
  if (!d || d.task_id === undefined) return; // chat answers carry no task
  if (projectId && d.project_id !== projectId) return;
  showBanner(d.slow ? d : null);
});
onSync("code_task", ({ id, data }) => {
  if (!data || (projectId && data.project_id !== projectId)) return;
  if (id === bannerTask && !ACTIVE.has(data.status)) showBanner(null);
  else if (ACTIVE.has(data.status) && data.provider && data.provider.task_id === id) showBanner(data.provider.slow ? data.provider : null);
});

/* ------------------------------------------------------------------ AI usage & cost */
const usage = $("#code-usage");
const fmtInt = (n) => Number(n || 0).toLocaleString();
function money(v) {
  if (v === null || v === undefined) return "n/a";
  if (v === 0) return "$0 (local)";
  return v >= 0.01 ? `$${v.toFixed(2)}` : `$${v.toFixed(4)}`;
}
/** An amount in the user's price currency (the server converts), or "n/a". */
function amount(c, usd) {
  if (!c) return money(usd);
  if (c.amount === 0) return "0 (local)";
  return new Intl.NumberFormat(undefined, { style: "currency", currency: c.currency, maximumFractionDigits: c.amount < 1 ? 4 : 2 }).format(c.amount);
}

const numberField = (label, value, hint) => {
  const input = el("input", { title: "The price in US dollars for one million tokens", class: "input w-full", type: "number", min: "0", step: "any", value: value ?? "", inputmode: "decimal" });
  return { input, node: el("label", { class: "block space-y-1 text-sm" }, el("span", { class: "text-ink-muted", text: label }), input, el("span", { class: "text-[11px] text-ink-faint", text: hint })) };
};

/** The pencil: the user's own price of one model, and the electricity rate used for local models without a price. */
async function editCost(p, data) {
  const cur = data.currency || "USD";
  const inp = numberField(`Input price per 1M tokens (${cur})`, p.price?.input, "What one million tokens you send cost. 0 = free.");
  const out = numberField(`Output price per 1M tokens (${cur})`, p.price?.output, "What one million generated tokens cost.");
  const kwh = numberField(`Electricity per kWh (${cur})`, data.electricity?.per_kwh, "Used for local models without their own price.");
  const watts = numberField("Power while answering (watts)", data.electricity?.watts, "E.g. 250 for a PC with a busy graphics card.");
  const form = el("div", { class: "space-y-3" },
    el("p", { class: "text-sm text-ink-muted", text: p.label }), inp.node, out.node,
    p.local ? el("div", { class: "space-y-3 border-t border-line pt-3" }, el("p", { class: "text-sm font-medium", text: "Or count electricity (local models)" }), kwh.node, watts.node) : null);
  const choice = await dialog({ title: "Set cost", body: form, actions: [
    { label: "Cancel", value: false, kind: "ghost" },
    ...(p.price ? [{ label: "Use default", value: "reset", kind: "ghost" }] : []),
    { label: "Save", value: "save", kind: "primary" }] });
  if (!choice) return;
  const body = { key: p.key };
  const hasPrice = inp.input.value !== "" || out.input.value !== "";
  if (choice === "save" && hasPrice) body.cost = { input: Number(inp.input.value || 0), output: Number(out.input.value || 0), currency: cur };
  if (p.local && choice === "save" && kwh.input.value !== "" && watts.input.value !== "") body.electricity = { per_kwh: Number(kwh.input.value), watts: Number(watts.input.value), currency: cur };
  try { await api.put("/api/code/usage/costs", body); toast("Cost saved", "ok"); loadUsage(); } catch (e) { toast(e.message, "error"); }
}

function costCell(p, data) {
  const edit = el("button", { type: "button", class: "btn-ghost btn-xs ml-1", title: `Set the cost of ${p.label} (per million tokens, or electricity)`, "aria-label": `Set the cost of ${p.label}`, text: "✎" });
  edit.addEventListener("click", () => editCost(p, data));
  return el("td", { class: "py-1.5 text-right tabular-nums whitespace-nowrap" },
    el("span", { title: p.cost_source ? `From ${p.cost_source}` : "", text: amount(p.cost, p.cost_usd) }), edit);
}

function usageTable(data) {
  const head = el("tr", { class: "text-left text-[11px] uppercase tracking-wide text-ink-faint" },
    ...["Model", "Calls", "Failed", "Tokens in", "Tokens out", "Avg time", "Est. cost"].map((h, i) => el("th", { class: `py-1.5 pr-3 font-medium ${i ? "text-right" : ""}`, text: h })));
  const rows = data.providers.map((p) => el("tr", { class: "border-t border-line" },
    el("td", { class: "py-1.5 pr-3" },
      el("div", { class: "font-medium", text: p.label }),
      el("div", { class: "text-[11px] text-ink-faint font-mono break-all", text: `${p.model || ""}${p.cpu ? " · CPU" : ""}${p.local ? " · local" : " · cloud"}` })),
    el("td", { class: "py-1.5 pr-3 text-right tabular-nums", text: fmtInt(p.calls) }),
    el("td", { class: `py-1.5 pr-3 text-right tabular-nums ${p.failed ? "text-bad" : "text-ink-faint"}`, text: fmtInt(p.failed) }),
    el("td", { class: "py-1.5 pr-3 text-right tabular-nums", text: fmtInt(p.tokens_in) }),
    el("td", { class: "py-1.5 pr-3 text-right tabular-nums", text: fmtInt(p.tokens_out) }),
    el("td", { class: "py-1.5 pr-3 text-right tabular-nums", text: p.avg_latency_ms ? fmtMs(p.avg_latency_ms) : "–" }),
    costCell(p, data)));
  const t = data.total;
  const total = el("tr", { class: "border-t-2 border-line font-medium" },
    el("td", { class: "py-1.5 pr-3", text: "Total" }),
    el("td", { class: "py-1.5 pr-3 text-right tabular-nums", text: fmtInt(t.calls) }),
    el("td", { class: "py-1.5 pr-3 text-right tabular-nums", text: fmtInt(t.calls - t.ok) }),
    el("td", { class: "py-1.5 pr-3 text-right tabular-nums", text: fmtInt(t.tokens_in) }),
    el("td", { class: "py-1.5 pr-3 text-right tabular-nums", text: fmtInt(t.tokens_out) }),
    el("td", { class: "py-1.5 pr-3" }),
    el("td", { class: "py-1.5 text-right tabular-nums", text: `${amount(data.total_cost, t.cost_usd)}${t.cost_unknown ? " + n/a" : ""}` }));
  return el("div", { class: "overflow-x-auto" }, el("table", { class: "w-full text-[13px]" }, el("thead", {}, head), el("tbody", {}, ...rows, total)));
}

function effortChips(tasks) {
  const chips = Object.entries(tasks.by_effort || {}).filter(([, v]) => v.total).map(([effort, v]) =>
    el("span", { class: "chip", text: `${effort}: ${v.done} done · ${v.failed} failed${v.stopped ? ` · ${v.stopped} stopped` : ""}` }));
  if (!chips.length) return null;
  return el("div", { class: "flex flex-wrap items-center gap-1.5 text-xs" }, el("span", { class: "text-ink-faint", text: "Coding tasks by effort:" }), ...chips);
}

async function loadUsage() {
  const body = $("#usage-body");
  if (!body) return;
  try {
    const data = await api.get(`/api/code/usage${qs({ days: $("#usage-days").value, scope: $("#usage-scope").value })}`);
    const tips = (data.recommendations || []).map((r) => el("li", { class: "flex gap-2" }, el("span", { class: "text-brand-400", text: "•" }), el("span", { text: r })));
    body.replaceChildren(
      data.providers.length ? usageTable(data) : el("div", { class: "empty py-6", text: "No AI calls in this period." }),
      effortChips(data.tasks || {}) || "",
      tips.length ? el("div", { class: "space-y-1" }, el("div", { class: "font-medium text-[13px]", text: "Recommendations" }), el("ul", { class: "space-y-1 text-[13px] text-ink-muted" }, ...tips)) : "",
      el("p", { class: "text-[11px] text-ink-faint", text: `${data.pricing?.note || ""} Health checks are not counted.` }));
  } catch (e) {
    body.replaceChildren(el("div", { class: "alert alert-error", text: `Usage unavailable: ${e.message}` }));
  }
}

if (usage) {
  usage.addEventListener("toggle", () => { if (usage.open) loadUsage(); });
  ["#usage-days", "#usage-scope"].forEach((s) => $(s)?.addEventListener("change", loadUsage));
  $("#usage-refresh")?.addEventListener("click", loadUsage);
}

initialBanner();
