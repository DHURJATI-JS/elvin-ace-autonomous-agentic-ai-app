/*! Elvin Ace - /scheduled: actions the AI scheduled on paired devices ("run ipconfig on my PC in 5 minutes").
    Status filter, AJAX pagination (liveList) with rows updated in place from live sync, expandable details (steps,
    result, run log), Cancel / Run now (both confirmed first), Review & approve while a risky one waits.
    ?status=<filter> preselects a filter, ?task=<id> opens and highlights that action. */
import { api } from "../core/api.js";
import { $, $$, confirmDialog, dialog, el, toast, smooth } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { on, onSync } from "../core/realtime.js";
import { showApproval } from "../core/shell.js";
import { statusInfo } from "./scheduled_card.js";

const FILTERS = ["all", "pending_approval", "scheduled", "running", "done", "failed", "cancelled", "missed"];
const LEVEL = { info: "text-ink-muted", ok: "text-ok", warn: "text-warn", error: "text-bad" };
const EMPTY_ALL = "Nothing scheduled. Ask in a chat, e.g. 'run ipconfig on my PC in 5 minutes'.";
const query = new URLSearchParams(location.search);
const params = { status: FILTERS.includes(query.get("status")) ? query.get("status") : "all" };
let focusId = query.get("task");                                 // ?task=<id>: open + highlight once
const expanded = new Set(focusId ? [String(focusId)] : []);      // rows whose details are open - kept across updates

const taskUrl = (id, tail = "") => `/api/scheduled/${encodeURIComponent(id)}${tail}`;

function relative(iso) {
  const t = Date.parse(iso || "");
  if (Number.isNaN(t)) return "";
  const ms = t - Date.now();
  const m = Math.round(Math.abs(ms) / 60000);
  if (m < 1) return ms >= 0 ? "in under a minute" : "just now";
  const txt = m < 60 ? `${m} min` : m < 1440 ? `${Math.floor(m / 60)} h${m % 60 ? ` ${m % 60} min` : ""}` : `${Math.round(m / 1440)} d`;
  return ms >= 0 ? `in ${txt}` : `${txt} ago`;
}

function stamp(iso) {
  const d = new Date(iso || "");
  if (Number.isNaN(d.getTime())) return "";
  const time = { hour: "2-digit", minute: "2-digit", second: "2-digit" };
  return d.toDateString() === new Date().toDateString() ? d.toLocaleTimeString([], time)
    : d.toLocaleString([], { day: "numeric", month: "short", ...time });
}

const section = (title, body) => el("div", { class: "min-w-0" }, el("div", { class: "label mb-1", text: title }), body);
const muted = (text) => el("p", { class: "text-sm text-ink-muted", text });

function resultHint(t) {
  return {
    pending_approval: "No result yet - it is scheduled once you approve it.",
    scheduled: "No result yet - it runs at the set time.",
    running: "Running…",
    cancelled: "Cancelled - it did not run.",
    missed: "It could not run at its time.",
  }[t.status] || "No output.";
}

function logBox(log) {
  return el("div", { class: "max-h-60 overflow-auto rounded-xl border border-line bg-surface-2/60 p-2 font-mono text-[11.5px] leading-relaxed",
    tabindex: "0", "aria-label": "Run log", dataset: { schedLog: "1" } },
  log.map((l) => el("div", { class: "flex gap-2" },
    el("span", { class: "shrink-0 tabular-nums text-ink-faint", text: stamp(l.at) }),
    el("span", { class: `shrink-0 w-12 uppercase ${LEVEL[l.level] || LEVEL.info}`, text: l.level || "info" }),
    el("span", { class: "min-w-0 whitespace-pre-wrap break-words", text: l.text || "" }))));
}

function detailParts(t) {
  const steps = (t.steps || []).filter((s) => s && (s.label || s.tool));
  const log = t.log || [];
  return [
    section("Steps", steps.length
      ? el("ol", { class: "list-decimal pl-5 space-y-0.5 text-sm" }, steps.map((s) => el("li", { class: "break-words" }, s.label || s.tool,
        s.label && s.tool ? el("span", { class: "ml-1.5 font-mono text-[11px] text-ink-faint", text: s.tool }) : null)))
      : muted("No steps recorded.")),
    t.needs_approval ? el("p", { class: "text-xs text-ink-muted", text: t.status === "pending_approval"
      ? "Risky action: waiting for your approval - it is scheduled only once you approve it."
      : "Risky action: approval was asked when it was scheduled - it is not asked again at run time." }) : null,
    t.error ? el("div", { class: "alert alert-error text-xs whitespace-pre-wrap break-words", text: t.error }) : null,
    section("Result", t.result_text
      ? el("pre", { class: "max-h-72 overflow-auto rounded-xl bg-[#0b0d14] text-[#dfe3f0] p-3 font-mono text-xs whitespace-pre-wrap break-words",
        tabindex: "0", "aria-label": "Result", text: t.result_text })
      : muted(resultHint(t))),
    section(`Log (${log.length})`, log.length ? logBox(log) : muted("Nothing logged yet.")),
    el("p", { class: "text-[11px] text-ink-faint", text: [
      t.created_at ? `created ${stamp(t.created_at)}` : null, t.started_at ? `started ${stamp(t.started_at)}` : null,
      t.finished_at ? `finished ${stamp(t.finished_at)}` : null, t.attempts ? `${t.attempts} attempt${t.attempts === 1 ? "" : "s"}` : null,
      `#${t.id}`].filter(Boolean).join(" · ") }),
  ].filter(Boolean);
}

const scrollLogEnd = (root) => { const box = root.querySelector("[data-sched-log]"); if (box) box.scrollTop = box.scrollHeight; };

function row(t, fresh = true) {
  const id = String(t.id);
  const [label, tone] = statusInfo(t.status);
  const open = expanded.has(id);
  const details = el("div", { class: `mt-3 pt-3 border-t border-line space-y-3 ${open ? "" : "hidden"}`, id: `sched-details-${id}` }, ...detailParts(t));
  const toggle = el("button", { class: "btn-ghost btn-xs", type: "button", "aria-expanded": String(open), "aria-controls": details.id,
    title: "Show or hide the steps, the result and the run log of this action", text: open ? "Hide details" : "Details" });
  toggle.addEventListener("click", () => {
    const show = details.classList.contains("hidden");
    details.classList.toggle("hidden", !show);
    toggle.setAttribute("aria-expanded", String(show));
    toggle.textContent = show ? "Hide details" : "Details";
    if (show) { expanded.add(id); scrollLogEnd(details); } else expanded.delete(id);
  });
  const chatUrl = t.chat_url || (t.chat_id ? `/chat/${t.chat_id}` : null);
  const actions = el("div", { class: "flex flex-wrap items-center justify-end gap-1 shrink-0" },
    t.status === "pending_approval" && t.approval_id ? el("button", { class: "btn btn-primary btn-xs", type: "button", text: "Review & approve",
      title: "Open the approval request for this action - it is scheduled only after you approve it", onclick: (e) => review(t, e.currentTarget) }) : null,
    t.can_run_now ? el("button", { class: "btn btn-xs", type: "button", text: "Run now",
      title: "Run this action right away instead of waiting for its time", onclick: (e) => runNow(t, e.currentTarget) }) : null,
    t.can_cancel ? el("button", { class: "btn-ghost btn-xs text-bad", type: "button", text: "Cancel",
      title: "Cancel this scheduled action - it will not run", onclick: (e) => cancel(t, e.currentTarget) }) : null,
    toggle);
  const node = el("div", { class: `card px-3 py-2.5 ${fresh ? "animate-rise" : ""} ${t.status === "cancelled" ? "opacity-70" : ""}`, role: "listitem" },
    el("div", { class: "flex flex-wrap items-start gap-3" },
      el("div", { class: "min-w-0 flex-1 basis-60" },
        el("div", { class: "flex flex-wrap items-center gap-2" },
          el("span", { class: "font-medium break-words", text: t.title || "Scheduled action" }),
          el("span", { class: `badge ${tone}`, text: label })),
        el("div", { class: "mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-ink-muted" },
          el("span", { title: t.run_at ? `Runs at ${new Date(t.run_at).toLocaleString()} (this device's time)` : undefined, text: `🕒 ${t.when_text || "time not set"}` }),
          t.run_at ? el("span", { class: "tabular-nums", dataset: { rel: t.run_at }, text: relative(t.run_at) }) : null,
          t.device ? el("span", { class: "badge", title: "The paired device this action runs on", text: t.device }) : null,
          chatUrl ? el("a", { class: "text-brand-400 hover:underline", href: chatUrl, title: "Open the chat this action came from - its result is posted there", text: "Open chat" }) : null),
        t.error && !open ? el("div", { class: "mt-1 text-xs text-bad line-clamp-2 break-words", text: t.error }) : null),
      actions),
    details);
  if (open) requestAnimationFrame(() => scrollLogEnd(details));
  return node;
}

/* ------------------------------------------------------------------ actions */
function update(item) {
  if (!item || item.id === undefined) { list.reload(); return; }
  const entry = list.items.get(String(item.id));
  if (!entry) { reloadSoon(); return; }
  const node = row(item, false);
  node.dataset.key = String(item.id);
  entry.node.replaceWith(node);
  entry.node = node;
  entry.item = item;
}

function refreshRow(id) {
  api.get(taskUrl(id)).then(update).catch(() => list.reload());
}

async function cancel(t, btn) {
  const where = t.device ? ` on ${t.device}` : "";
  if (!(await confirmDialog("Cancel this scheduled action?", `“${t.title}” (${t.when_text || "no time"}${where}) will not run. Ask again in a chat to schedule it anew.`,
    { danger: true, okLabel: "Cancel action", cancelLabel: "Keep it" }))) return;
  btn.disabled = true;
  try {
    const item = await api.post(taskUrl(t.id, "/cancel"), {});
    update(item);
    toast(`“${item?.title || t.title}” will not run.`, { title: "Cancelled", level: "success", timeout: 3000 });
  } catch (e) {
    toast(e.message, { level: "error", title: "Not cancelled" });
    refreshRow(t.id);
  } finally {
    btn.disabled = false;
  }
}

async function runNow(t, btn) {
  const where = t.device ? ` on ${t.device}` : "";
  const msg = `“${t.title}” runs right away${where} instead of at ${t.when_text || "its time"}.`
    + `${t.needs_approval ? " It was approved when it was scheduled, so it is not asked again." : ""} The result is posted to the chat it came from.`;
  if (!(await confirmDialog("Run this action now?", msg, { okLabel: "Run now", cancelLabel: "Not now" }))) return;
  btn.disabled = true;
  try {
    const item = await api.post(taskUrl(t.id, "/run-now"), {});
    update(item);
    toast("The result will be posted to its chat.", { title: "Running now", level: "success", timeout: 3000 });
  } catch (e) {
    toast(e.message, { level: "error", title: "Not started" });
    refreshRow(t.id);
  } finally {
    btn.disabled = false;
  }
}

async function review(t, btn) {
  btn.disabled = true;
  try {
    const page = await api.get("/api/approvals?status=pending&limit=50");
    const a = (page.items || []).find((x) => x.id === t.approval_id);
    if (a) await showApproval(a);
    else { toast("This approval request is no longer pending.", { level: "info" }); refreshRow(t.id); }
  } catch (e) {
    toast(e.message, { level: "error" });
  } finally {
    btn.disabled = false;
  }
}

/* ------------------------------------------------------------------ list, filter, live updates */
function onLoaded(page) {
  const emptyEl = $("#scheduled-list > .empty");
  if (emptyEl) emptyEl.textContent = params.status === "all" ? EMPTY_ALL : `No ${statusInfo(params.status)[0]} actions.`;
  for (const [k, v] of Object.entries(page.counts || {})) {   // optional {status: count} from the API
    const c = $(`[data-count="${k}"]`);
    if (c) c.textContent = v ? `(${v})` : "";
  }
  if (!focusId) return;
  const id = focusId;
  focusId = null;
  const entry = list.items.get(String(id));
  if (entry) {
    entry.node.scrollIntoView({ block: "center", behavior: smooth() });
    entry.node.classList.add("ring-2", "ring-brand-500/50");
    setTimeout(() => entry.node.classList.remove("ring-2", "ring-brand-500/50"), 4000);
    return;
  }
  api.get(taskUrl(id)).then((t) => dialog({ title: t.title || "Scheduled action", wide: true,
    body: el("div", { class: "space-y-3" }, el("p", { class: "text-sm text-ink-muted", text: `${t.when_text || ""} · ${statusInfo(t.status)[0]}` }), ...detailParts(t)),
    actions: [{ label: "Close", value: true, kind: "primary" }] })).catch(() => toast("That scheduled action no longer exists.", { level: "info" }));
}

const list = liveList({
  container: $("#scheduled-list"), url: "/api/scheduled", render: (t) => row(t), params, limit: 20,
  entity: null,   // live sync is handled below: rows are updated in place (open details stay open)
  empty: EMPTY_ALL, onLoaded,
});
$("#scheduled-list > button")?.setAttribute("title", "Load older scheduled actions");

let reloadTimer = null;
function reloadSoon() { clearTimeout(reloadTimer); reloadTimer = setTimeout(() => list.reload(), 300); }

onSync("scheduled_task", ({ action, id, data }) => {
  const key = String(data?.id ?? id);
  const entry = list.items.get(key);
  if (action === "delete") {
    if (entry) { entry.node.remove(); list.items.delete(key); expanded.delete(key); if (!list.items.size) reloadSoon(); }
    return;
  }
  if (entry && data && data.id !== undefined && data.status) { update(data); return; }
  if (data?.status && params.status !== "all" && data.status !== params.status) return;  // not in this view
  reloadSoon();
});

let wasDown = false;  // after a lost connection, fetch what changed meanwhile
on("connection", ({ connected }) => {
  if (!connected) wasDown = true;
  else if (wasDown) { wasDown = false; reloadSoon(); }
});

function paintFilters() {
  $$("#sched-filter [data-sched-filter]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.schedFilter === params.status)));
}
$$("#sched-filter [data-sched-filter]").forEach((b) => b.addEventListener("click", () => {
  params.status = b.dataset.schedFilter;
  paintFilters();
  const u = new URL(location.href);
  if (params.status === "all") u.searchParams.delete("status"); else u.searchParams.set("status", params.status);
  u.searchParams.delete("task");
  history.replaceState(null, "", u);
  list.setParams(params);
}));
paintFilters();
$("#sched-refresh")?.addEventListener("click", () => list.reload());

setInterval(() => $$("#scheduled-list [data-rel]").forEach((n) => { n.textContent = relative(n.dataset.rel); }), 30000);  // keep "in 5 min" fresh
