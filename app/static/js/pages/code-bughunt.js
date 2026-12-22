/*! Elvin Ace - code-bughunt.js: Bug Hunt page (start a hunt, runs list live on every device, findings with
    severity filter + search, CSV export, delete). Every value from the server is rendered as text. */
import { api } from "../core/api.js";
import { $, busy, confirmDialog, debounce, el, timeAgo, toast } from "../core/ui.js";
import { on, onSync } from "../core/realtime.js";
import { liveList } from "../core/list.js";
import { download, fmtTime, page, sevBadge, statusBadge, toastError } from "./code-common.js";

const { projectId } = page();
const SEVERITIES = ["critical", "high", "medium", "low", "info"];
const SOURCE_LABEL = { rule: "rule", ai: "AI", "rule+ai": "rule + AI" };
const PAGE_SIZE = 150;

const state = { id: null, hunt: null, sev: "", q: "", shown: PAGE_SIZE, progress: null, progressText: "" };

/* ---------------------------------------------------------------- runs list */
function countsText(h) {
  const c = h.counts || {};
  const parts = SEVERITIES.filter((s) => c[s]).map((s) => `${c[s]} ${s}`);
  if (parts.length) return parts.join(" · ");
  if (h.status === "done") return "no findings";
  if (h.status === "failed") return h.error || "failed";
  return h.status === "running" ? "scanning…" : "waiting for a worker…";
}

function runRow(h) {
  const node = el("button", {
    type: "button",
    class: "w-full text-left rounded-xl px-3 py-2 transition flex flex-col gap-1 hover:bg-surface-2",
    onclick: () => show(h.id),
  },
  el("div", { class: "flex items-center gap-2 min-w-0" },
    statusBadge(h.status),
    el("span", { class: "text-sm font-medium truncate", text: `Hunt #${h.id}` }),
    el("span", { class: "ml-auto shrink-0 text-[11px] text-ink-faint", text: timeAgo(h.created_at) })),
  el("div", { class: "text-xs text-ink-muted truncate", text: `${h.folder ? `${h.folder} · ` : ""}${countsText(h)}` }));
  if (h.id === state.id) node.classList.add("bg-surface-2", "ring-1", "ring-brand-500/40");
  return node;
}

function markSelected() {
  document.querySelectorAll("#hunt-runs [data-key]").forEach((n) => {
    const on_ = Number(n.dataset.key) === state.id;
    n.classList.toggle("bg-surface-2", on_);
    n.classList.toggle("ring-1", on_);
    n.classList.toggle("ring-brand-500/40", on_);
  });
}

const runs = liveList({
  container: $("#hunt-runs"),
  url: `/api/code/projects/${projectId}/bughunts`,
  entity: "code_bughunt",
  limit: 20,
  render: runRow,
  empty: "No bug hunts yet - start one above.",
  onLoaded: (pg) => {
    if (!state.id && pg.items?.length) show(pg.items[0].id, { replaceUrl: false });
    markSelected();
  },
});

/* ---------------------------------------------------------------- detail */
function setUrl(id) {
  const url = new URL(location.href);
  if (id) url.searchParams.set("hunt", String(id)); else url.searchParams.delete("hunt");
  history.replaceState(null, "", url);
}

async function show(id, { replaceUrl = true } = {}) {
  state.id = id;
  state.shown = PAGE_SIZE;
  if (replaceUrl) setUrl(id);
  markSelected();
  try {
    const h = await api.get(`/api/code/bughunts/${id}`);
    if (state.id !== id) return;
    state.hunt = h;
    render();
  } catch (e) {
    if (e.status === 404) { clearDetail("This bug hunt no longer exists."); return; }
    toastError(e, "Could not load the bug hunt");
  }
}

function clearDetail(message = "Pick a run or start a new bug hunt.") {
  state.id = null;
  state.hunt = null;
  setUrl(null);
  $("#hunt-detail").replaceChildren(el("div", { class: "empty", text: message }));
  markSelected();
}

function progressBlock(h) {
  if (h.status !== "queued" && h.status !== "running") return null;
  const bar = el("i", { class: "block h-full rounded-full bg-gradient-to-r from-brand-400 to-accent transition-all duration-500" });
  bar.style.width = `${Math.round((state.progress ?? (h.status === "queued" ? 0.03 : 0.1)) * 100)}%`;
  return el("div", { class: "rounded-xl border border-line bg-surface-2/50 p-3 space-y-2", id: "hunt-progress" },
    el("div", { class: "flex items-center gap-2 text-sm" },
      el("span", { class: "typing" }, el("span"), el("span"), el("span")),
      el("span", { id: "hunt-progress-text", text: state.progressText || (h.status === "queued" ? "Waiting for a free worker…" : "Scanning…") })),
    el("div", { class: "h-1.5 rounded-full bg-surface-3 overflow-hidden" }, bar));
}

function findingCard(f) {
  const where = `${f.file || "?"}${f.line ? `:${f.line}` : ""}`;
  const editorHref = f.file ? `/code/p/${projectId}/editor?path=${encodeURIComponent(f.file)}${f.line ? `&line=${f.line}` : ""}` : null;
  return el("article", { class: "rounded-xl border border-line p-3 space-y-1.5 animate-fade" },
    el("div", { class: "flex flex-wrap items-center gap-2" },
      sevBadge(f.severity),
      el("span", { class: "font-medium text-sm", text: f.title }),
      el("span", { class: `badge ${f.source === "rule" ? "" : "badge-brand"}`, text: SOURCE_LABEL[f.source] || f.source }),
      f.cwe ? el("span", { class: "badge", text: f.cwe }) : null,
      el("span", { class: "ml-auto text-[11px] text-ink-faint", text: f.id || "" })),
    editorHref
      ? el("a", { title: "Open this place in the editor", class: "block text-xs font-mono text-brand-400 hover:underline break-all", href: editorHref, text: where })
      : el("div", { class: "text-xs font-mono text-ink-muted break-all", text: where }),
    f.excerpt ? el("pre", { class: "rounded-lg bg-surface-2 px-2.5 py-1.5 text-[12px] overflow-x-auto whitespace-pre", text: f.excerpt }) : null,
    f.description ? el("p", { class: "text-[13px] text-ink-muted leading-snug", text: f.description }) : null,
    f.fix ? el("p", { class: "text-[13px] leading-snug" }, el("span", { class: "font-medium text-ok", text: "Fix: " }), f.fix) : null,
    f.ai_note ? el("p", { class: "text-[12px] text-ink-faint leading-snug", text: `AI confirms: ${f.ai_note}` }) : null);
}

function filtered(h) {
  const q = state.q.trim().toLowerCase();
  return (h.findings || []).filter((f) => {
    if (state.sev && f.severity !== state.sev) return false;
    if (!q) return true;
    return [f.title, f.file, f.description, f.rule, f.cwe].some((v) => String(v || "").toLowerCase().includes(q));
  });
}

function renderFindings() {
  const h = state.hunt;
  const box = $("#hunt-findings");
  if (!h || !box) return;
  const items = filtered(h);
  const nodes = items.slice(0, state.shown).map(findingCard);
  if (!items.length) {
    nodes.push(el("div", { class: "empty py-10", text: (h.findings || []).length ? "No finding matches the filter." : (h.status === "done" ? "No findings - nothing obvious was detected (that is not a guarantee)." : "Findings appear when the hunt finishes.") }));
  }
  if (items.length > state.shown) {
    nodes.push(el("button", { title: "Show more findings", type: "button", class: "btn btn-sm mx-auto block", onclick: () => { state.shown += PAGE_SIZE; renderFindings(); } },
      `Show more (${items.length - state.shown} left)`));
  }
  box.replaceChildren(...nodes);
  const label = $("#hunt-shown");
  if (label) label.textContent = `${items.length} of ${(h.findings || []).length}`;
}

function render() {
  const h = state.hunt;
  if (!h) return;
  const counts = h.counts || {};
  const actions = el("div", { class: "ml-auto flex items-center gap-1.5" },
    el("button", { title: "Download every finding as a CSV file", type: "button", class: "btn btn-sm", disabled: h.status !== "done" || undefined, onclick: () => download(`/api/code/bughunts/${h.id}/csv`) }, "Export CSV"),
    el("button", { title: "Delete this run and its findings", type: "button", class: "btn-ghost btn-xs text-bad", onclick: () => remove(h) }, "Delete"));
  const scope = h.use_llm ? `${h.files_scanned} file(s) scanned by the rules · ${h.llm_files} reviewed by the AI (${h.route_label})`
    : `${h.files_scanned} file(s) scanned by the rules · AI review off`;
  const chips = el("div", { class: "flex flex-wrap gap-1.5" },
    ...["", ...SEVERITIES].map((s) => {
      const n = s ? counts[s] || 0 : counts.total || (h.findings || []).length;
      const chip = el("button", { title: `Show only findings of this severity`, type: "button", class: `chip ${state.sev === s ? "border-brand-500/60 text-ink" : ""}`, onclick: () => { state.sev = s; state.shown = PAGE_SIZE; render(); } },
        s ? sevBadge(s) : el("span", { text: "all" }), el("span", { class: "tabular-nums", text: String(n) }));
      return chip;
    }));
  const search = el("input", { class: "input h-8 text-sm max-w-xs", type: "search", placeholder: "Search title, file, rule…", "aria-label": "Search findings", value: state.q });
  search.addEventListener("input", debounce(() => { state.q = search.value; state.shown = PAGE_SIZE; renderFindings(); }, 200));
  $("#hunt-detail").replaceChildren(
    el("div", { class: "flex flex-wrap items-center gap-2" },
      el("h3", { class: "font-semibold", text: `Bug hunt #${h.id}` }), statusBadge(h.status),
      el("span", { class: "text-xs text-ink-faint", text: fmtTime(h.created_at) }), actions),
    el("div", { class: "mt-2 text-[13px] text-ink-muted space-y-0.5" },
      el("div", { text: `${h.folder ? `Folder ${h.folder} · ` : "Whole project · "}${scope}` }),
      h.llm_note ? el("div", { text: h.llm_note }) : null,
      h.error ? el("div", { class: "text-bad", text: h.error }) : null),
    el("div", { class: "mt-3" }, progressBlock(h)),
    el("div", { class: "mt-3 flex flex-wrap items-center gap-2" }, chips,
      el("div", { class: "ml-auto flex items-center gap-2" }, el("span", { id: "hunt-shown", class: "text-[11px] text-ink-faint tabular-nums" }), search)),
    el("div", { id: "hunt-findings", class: "mt-3 space-y-2" }));
  renderFindings();
}

async function remove(h) {
  const ok = await confirmDialog(`Delete bug hunt #${h.id}?`, "The run and its findings are removed on every device. Your code is not touched.", { danger: true, okLabel: "Delete" });
  if (!ok) return;
  try {
    await api.del(`/api/code/bughunts/${h.id}`);
    toast("Bug hunt deleted", { level: "success" });
    if (state.id === h.id) clearDetail();
  } catch (e) { toastError(e, "Could not delete"); }
}

/* ---------------------------------------------------------------- start form */
const aiToggle = $("#hunt-ai");
const routeSelect = $("#hunt-route");
const consentBox = $("#hunt-cloud-consent");
const consentCheck = $("#hunt-cloud-ok");
const defaultRoute = routeSelect.value; // always a local model: cloud reviewers are never pre-selected

/** A cloud reviewer needs an explicit tick for this run (the code leaves the computer); never remembered. */
function cloudOption() {
  const opt = routeSelect.selectedOptions[0];
  return aiToggle.checked && opt?.dataset.cloud === "1" ? opt : null;
}
function syncConsent() {
  const opt = cloudOption();
  consentBox.classList.toggle("hidden", !opt);
  consentBox.classList.toggle("flex", Boolean(opt));
  if (opt) $("#hunt-cloud-host").textContent = `${opt.dataset.company} (${opt.dataset.host})`;
  else consentCheck.checked = false;
}
aiToggle.addEventListener("change", () => { routeSelect.disabled = !aiToggle.checked; syncConsent(); });
routeSelect.addEventListener("change", () => { consentCheck.checked = false; syncConsent(); });
syncConsent();

$("#hunt-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const cloud = cloudOption();
  if (cloud && !consentCheck.checked) {
    toast(`Tick the box to send the code to ${cloud.dataset.company} for this run - or pick a local model.`, { level: "warn" });
    consentCheck.focus();
    return;
  }
  const btn = $("#hunt-start");
  btn.dataset.localBusy = "1";
  busy(btn, true, "Starting…");
  try {
    const h = await api.post(`/api/code/projects/${projectId}/bughunts`, {
      folder: $("#hunt-folder").value.trim(), use_llm: aiToggle.checked, route: routeSelect.value,
      cloud_consent: Boolean(cloud && consentCheck.checked),
    });
    if (cloud) { routeSelect.value = defaultRoute; syncConsent(); } // the consent covers this run only
    toast("Bug hunt started - findings appear here when it finishes.", { level: "success" });
    state.progress = null;
    state.progressText = "";
    await show(h.id);
    runs.reload();
  } catch (err) {
    toastError(err, "Could not start the bug hunt");
  } finally {
    delete btn.dataset.localBusy;
    busy(btn, false);
  }
});

/* ---------------------------------------------------------------- live updates */
const refresh = debounce(() => { if (state.id) show(state.id, { replaceUrl: false }); }, 300);
onSync("code_bughunt", ({ action, id }) => {
  if (id !== state.id) return;
  if (action === "delete") { clearDetail("This bug hunt was deleted."); return; }
  refresh();
});
on("job.progress", (j) => {
  if (!state.hunt || j.job_id !== state.hunt.job_id) return;
  state.progress = j.progress;
  if (j.message) state.progressText = j.message;
  const bar = $("#hunt-progress .bg-gradient-to-r");
  if (bar) bar.style.width = `${Math.round((j.progress || 0) * 100)}%`;
  const text = $("#hunt-progress-text");
  if (text && j.message) text.textContent = j.message;
});
on("terminal", (line) => {
  if (!state.hunt || line.job_id !== state.hunt.job_id || line.level !== "step") return;
  state.progressText = line.message;
  const text = $("#hunt-progress-text");
  if (text) text.textContent = line.message;
});
on("job.done", (j) => { if (state.hunt && j.job_id === state.hunt.job_id) refresh(); });

const initial = Number(new URLSearchParams(location.search).get("hunt") || 0);
if (initial) show(initial, { replaceUrl: false });
