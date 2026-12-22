/*! Elvin Ace - code-project.js: the Elvin task page - composer, tasks, the task chat (plan, library checks, diffs,
    approvals with per-file ticks, sandbox output, summary), Stop/Retry, sandbox runs and project memory.
    Everything updates live on every device (Socket.IO sync). */
import { api } from "../core/api.js";
import { $, confirmDialog, el, timeAgo, toast, smooth } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { on, onSync } from "../core/realtime.js";
import { setMarkdown } from "../core/md.js";
import { askPassword, fmtMs, integrityBanner, page, renderDiff, runHistory, statusBadge, toastError } from "./code-common.js";

const P = page();
const ACTIVE = new Set(["queued", "planning", "writing", "awaiting", "applying", "testing", "fixing"]);
const RETRYABLE = new Set(["failed", "stopped", "interrupted", "declined", "expired"]);
const state = { taskId: null, task: null, lastEventId: 0, seen: new Set(), image: null, runId: null, loading: false };

/* ------------------------------------------------------------------ composer */
const form = $("#task-form");
const prompt = $("#task-prompt");
const tray = $("#task-image-tray");

$("#task-attach").addEventListener("click", () => $("#task-image").click());
$("#task-image").addEventListener("change", (e) => {
  const file = e.target.files?.[0];
  e.target.value = "";
  if (!file) return;
  if (file.size > 8 * 1024 * 1024) { toast("The screenshot must be smaller than 8 MB.", { level: "warn" }); return; }
  const reader = new FileReader();
  reader.onload = () => {
    state.image = reader.result;
    const img = el("img", { src: state.image, alt: "Design screenshot", class: "h-12 rounded-lg border border-line" });
    tray.replaceChildren(img, el("span", { text: `${file.name} - Elvin will build it and compare screenshots` }),
      el("button", { title: "Remove the attached picture", type: "button", class: "btn-ghost btn-xs", onclick: () => { state.image = null; tray.classList.add("hidden"); tray.classList.remove("flex"); } }, "Remove"));
    tray.classList.remove("hidden");
    tray.classList.add("flex");
  };
  reader.readAsDataURL(file);
});

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = prompt.value.trim();
  if (!text) return;
  const btn = $("#task-send");
  btn.dataset.localBusy = "1";
  btn.disabled = true;
  try {
    const res = await api.post(`/api/code/projects/${P.projectId}/tasks`, { prompt: text, effort: $("#task-effort").value, image: state.image || undefined });
    prompt.value = "";
    if (res.memory) {
      toast(res.message, { level: "success", title: res.created ? "Remembered" : "Already remembered" });
      return;
    }
    state.image = null;
    tray.classList.add("hidden");
    tray.classList.remove("flex");
    toast("Elvin is planning - nothing is written until you approve the diff.", { level: "info" });
    selectTask(res.id);
  } catch (err) { toastError(err, "Could not start the task"); } finally {
    btn.dataset.localBusy = "0";
    btn.disabled = false;
  }
});
prompt.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); form.requestSubmit(); } });

/* ------------------------------------------------------------------ task list */
function taskRow(t) {
  const row = el("button", { type: "button", class: "w-full text-left rounded-xl px-2.5 py-2 hover:bg-surface-2 transition flex items-start gap-2", role: "listitem" },
    el("div", { class: "min-w-0 flex-1" },
      el("div", { class: "text-sm truncate", text: t.prompt }),
      el("div", { class: "text-[11px] text-ink-faint", text: `#${t.id} · ${t.effort} · ${timeAgo(t.created_at)}` })),
    statusBadge(t.status));
  if (t.id === state.taskId) row.classList.add("bg-surface-2");
  row.addEventListener("click", () => selectTask(t.id));
  return row;
}
const tasks = liveList({ container: $("#task-list"), url: `/api/code/projects/${P.projectId}/tasks`, render: taskRow,
  entity: "code_task", limit: 20, empty: "No tasks yet.",
  onLoaded: (pageData) => { if (!state.taskId && pageData.items?.length && !new URLSearchParams(location.search).get("task")) selectTask(pageData.items[0].id); } });

/* ------------------------------------------------------------------ task head */
function renderHead(t) {
  const head = $("#task-head");
  const actions = el("div", { class: "ml-auto flex items-center gap-1.5" });
  if (ACTIVE.has(t.status)) {
    actions.append(el("button", { type: "button", class: "btn btn-sm", onclick: stopTask, title: "Stop and put every file back where the task began" }, "Stop"));
  }
  if (RETRYABLE.has(t.status)) {
    actions.append(el("button", { type: "button", class: "btn btn-sm", onclick: retryTask, title: "Recreate the task from the same starting point" }, "Retry"));
  }
  actions.append(el("a", { title: "See and restore earlier versions", class: "btn-ghost btn-xs", href: `/code/p/${P.projectId}/history` }, "History"));
  head.replaceChildren(
    el("div", { class: "min-w-0 flex-1" },
      el("div", { class: "font-medium truncate", text: `#${t.id} · ${t.prompt}` }),
      el("div", { class: "text-[11px] text-ink-faint", text: `effort ${t.effort} · step ${t.step || 0}/${t.max_steps || "?"} · started ${timeAgo(t.created_at)}${t.retry_of ? ` · retry of #${t.retry_of}` : ""}` })),
    statusBadge(t.status), actions);
}

async function stopTask() {
  if (!state.taskId) return;
  if (!(await confirmDialog("Stop this task?", "Elvin stops and puts every file back where the task began. The partial work is saved in History first.", { okLabel: "Stop", danger: true }))) return;
  try { const t = await api.post(`/api/code/tasks/${state.taskId}/stop`, {}); applyTask(t); toast("Stopped - files are back at the starting point.", { level: "success" }); } catch (e) { toastError(e); }
}

async function retryTask() {
  if (!state.taskId) return;
  if (!(await confirmDialog("Retry this task?", "The project goes back to where this task began (the current state is saved in History) and Elvin starts again with the same instruction."))) return;
  try { const t = await api.post(`/api/code/tasks/${state.taskId}/retry`, {}); toast(`Retrying as task #${t.id}`, { level: "info" }); selectTask(t.id); } catch (e) { toastError(e); }
}

function applyTask(t) {
  if (!t || t.id !== state.taskId) return;
  state.task = { ...(state.task || {}), ...t };
  renderHead(state.task);
  refreshProposalCards();
}

/* ------------------------------------------------------------------ timeline */
const KIND_ICON = { user: "🧑", plan: "🗺️", gate: "🛡️", design: "🎨", rejected: "⛔", repair: "🔧", proposal: "✋", applied: "💾",
  version: "🕓", run: "▶️", fix: "🔁", summary: "✅", error: "⚠️", info: "ℹ️", stopped: "⏹️", memory: "🧠" };

function bubble(evt, ...children) {
  return el("article", { class: "rounded-2xl border border-line bg-surface-1/70 p-3 animate-rise", dataset: { event: String(evt.id), kind: evt.kind } },
    el("div", { class: "flex items-center gap-2 text-sm" },
      el("span", { "aria-hidden": "true", text: KIND_ICON[evt.kind] || "•" }),
      el("span", { class: "font-medium min-w-0 break-words", text: evt.title || evt.kind }),
      el("span", { class: "ml-auto text-[11px] text-ink-faint shrink-0", text: timeAgo(evt.created_at) })),
    ...children);
}

function verdictTable(verdicts) {
  if (!verdicts?.length) return null;
  return el("div", { class: "mt-2 overflow-x-auto" }, el("table", { class: "w-full text-xs" },
    el("tbody", {}, verdicts.map((v) => el("tr", { class: "border-t border-line" },
      el("td", { class: "py-1 pr-2 font-mono whitespace-nowrap", text: `${v.name}${v.version ? "==" + v.version : ""}` }),
      el("td", { class: "py-1 pr-2" }, statusBadge(v.status)),
      el("td", { class: "py-1 text-ink-muted", text: `${v.reason || ""}${v.safe_version && v.status === "upgrade" ? ` → ${v.safe_version}` : ""}${v.alternative ? ` · use ${v.alternative}` : ""}` }))))));
}

function listBlock(title, items, cls = "") {
  if (!items?.length) return null;
  return el("div", { class: `mt-2 text-xs ${cls}` }, el("div", { class: "text-ink-faint", text: title }),
    el("ul", { class: "list-disc pl-5 space-y-0.5" }, items.map((i) => el("li", { class: "break-all", text: String(i) }))));
}

function outputBlock(text, open = false) {
  const det = el("details", { class: "mt-2" }, el("summary", { title: "Show what the command printed", class: "cursor-pointer text-xs text-ink-muted", text: "Output" }),
    el("pre", { class: "mt-1 max-h-72 overflow-auto rounded-xl bg-[#0b0d14] text-[#dfe3f0] p-3 text-[12px] whitespace-pre-wrap break-all", text: text || "(no output)" }));
  if (open) det.open = true;
  return det;
}

function renderEvent(evt) {
  const d = evt.data || {};
  switch (evt.kind) {
    case "user": {
      const node = el("article", { class: "ml-auto max-w-[85%] rounded-2xl rounded-tr-md bg-gradient-to-br from-brand-500 to-brand-600 text-white px-4 py-2.5 animate-rise", dataset: { event: String(evt.id) } },
        el("div", { class: "whitespace-pre-wrap break-words text-sm", text: d.prompt || evt.title }),
        el("div", { class: "mt-1 text-[11px] text-white/70", text: `effort ${d.effort || "medium"}${d.image ? " · with a design screenshot" : ""}${d.retry_of ? ` · retry of #${d.retry_of}` : ""}` }));
      return el("div", { class: "flex" }, node);
    }
    case "plan": {
      const plan = d.plan || {};
      return bubble(evt,
        listBlock("Steps", plan.steps),
        listBlock("Files", (plan.files || []).map((f) => `${f.action || "change"} ${f.path}${f.why ? ` - ${f.why}` : ""}`)),
        listBlock("Libraries", (plan.libraries || []).map((l) => `${l.name}${l.version ? "==" + l.version : ""} (${l.ecosystem || "PyPI"})`)),
        listBlock("Tests", plan.tests, "font-mono"));
    }
    case "gate": return bubble(evt, verdictTable(d.verdicts), listBlock("Pinned", d.notes));
    case "design": {
      const parts = [];
      if (d.brief) parts.push(listBlock("Design brief", [d.brief.layout, ...(d.brief.components || []).slice(0, 8)]));
      if (d.brief?.colors?.length) parts.push(el("div", { class: "mt-2 flex gap-1" }, d.brief.colors.slice(0, 8).map((c) => { const s = el("span", { class: "size-5 rounded border border-line", title: c }); s.style.background = String(c).slice(0, 30); return s; })));
      const imgs = el("div", { class: "mt-2 flex flex-wrap gap-2" });
      if (d.image) imgs.append(el("img", { src: d.image, alt: "Your design", class: "max-h-48 rounded-lg border border-line" }));
      if (d.screenshot) imgs.append(el("img", { src: d.screenshot, alt: "Rendered page", class: "max-h-48 rounded-lg border border-line" }));
      if (imgs.childElementCount) parts.push(imgs);
      parts.push(listBlock("Differences", d.differences));
      if (d.error) parts.push(el("div", { class: "mt-1 text-xs text-warn", text: d.error }));
      return bubble(evt, ...parts);
    }
    case "rejected": case "repair": return bubble(evt, listBlock("Problems", d.problems, "text-warn"));
    case "proposal": return proposalCard(evt);
    case "applied": return bubble(evt, listBlock("Written", d.written, "font-mono"), listBlock("Deleted", d.deleted, "font-mono text-bad"));
    case "version": return bubble(evt, el("div", { class: "mt-1 text-xs text-ink-muted font-mono break-all", text: `chain ${String(d.chain_hash || "").slice(0, 24)}…  ${d.verify?.ok ? "✓ verified" : "✗ " + (d.verify?.problems || []).join("; ")}` }));
    case "run": return bubble(evt, el("div", { class: "mt-1 text-xs text-ink-muted", text: `${d.image || ""} · ${fmtMs(d.duration_ms)}` }), listBlock("Notes", d.notes), outputBlock(d.output, d.status !== "ok"));
    case "fix": return bubble(evt, outputBlock(d.reason));
    case "summary": {
      const body = el("div", { class: "prose-chat mt-2 text-sm" });
      setMarkdown(body, d.summary || "");
      return bubble(evt, body);
    }
    case "stopped": return bubble(evt, el("div", { class: "mt-1 text-xs text-ink-muted", text: d.restored ? `Restored ${d.written?.length || 0} file(s), removed ${d.deleted?.length || 0}. The partial work is in History.` : "Nothing had been written yet." }));
    default: return bubble(evt, d.error ? el("div", { class: "mt-1 text-xs text-warn break-words", text: d.error }) : null,
      d.problems ? listBlock("Details", d.problems) : null);
  }
}

/* ------------------------------------------------------------------ proposal (permission) cards */
function proposalItems(change) {
  const items = [];
  (change.files || []).forEach((f) => items.push({ key: f.path, label: f.path, note: `${f.bytes} B`, kind: "file" }));
  (change.deletes || []).forEach((p) => items.push({ key: p, label: p, note: "delete - needs your password", kind: "delete" }));
  (change.commands || []).forEach((c, i) => items.push({ key: `cmd:${i}`, label: c, note: "run in the sandbox", kind: "cmd" }));
  return items;
}

function selectionList(change, onChange) {
  const sel = change.selected ? new Set(change.selected) : null;
  const box = el("div", { class: "space-y-1" });
  for (const it of proposalItems(change)) {
    const cb = el("input", { title: "Include this file in what you approve", type: "checkbox", class: "mt-0.5", value: it.key });
    cb.checked = !sel || sel.has(it.key);
    cb.addEventListener("change", () => onChange(box));
    box.append(el("label", { class: `flex items-start gap-2 text-xs ${it.kind === "delete" ? "text-bad" : ""}` }, cb,
      el("span", { class: `min-w-0 break-all ${it.kind === "cmd" ? "font-mono" : ""}`, text: it.label }),
      el("span", { class: "ml-auto shrink-0 text-ink-faint", text: it.note })));
  }
  return box;
}

function selectedKeys(box) {
  const all = [...box.querySelectorAll("input[type=checkbox]")];
  const on = all.filter((c) => c.checked).map((c) => c.value);
  return on.length === all.length ? null : on;
}

async function saveSelection(box) {
  try { await api.post(`/api/code/tasks/${state.taskId}/select`, { selected: selectedKeys(box) }); } catch (e) { toastError(e, "Selection not saved"); }
}

function proposalCard(evt) {
  const change = evt.data?.change || {};
  const card = bubble(evt);
  card.dataset.changeId = String(change.id || "");
  const checks = change.checks || {};
  card.append(
    listBlock("⚠ Does not parse (flagged)", checks.parse_problems, "text-warn"),
    verdictTable((checks.gate || []).filter((v) => v.status !== "go")),
    listBlock("Pinned to safe versions", checks.pinned));
  const actions = el("div", { class: "proposal-actions mt-3 space-y-2" });
  card.append(actions);
  fillProposal(card, change);
  return card;
}

function fillProposal(card, change) {
  const actions = card.querySelector(".proposal-actions");
  if (!actions) return;
  const pending = state.task && state.task.status === "awaiting" && state.task.approval_id === change.approval_id;
  const diffBtn = el("button", { title: "See exactly which lines change", type: "button", class: "btn-ghost btn-xs" }, "Show the diff");
  const diffBox = el("div", { class: "hidden" });
  diffBtn.addEventListener("click", async () => {
    if (!diffBox.childElementCount) {
      try { const full = await api.get(`/api/code/changes/${change.id}`); diffBox.append(renderDiff(full.diff)); } catch (e) { toastError(e); return; }
    }
    diffBox.classList.toggle("hidden");
  });
  const status = el("div", { class: "text-xs text-ink-faint", text: pending ? "Waiting for your decision (the permission dialog is open on your devices)." : `Change set ${change.status || ""}` });
  actions.replaceChildren(status, el("div", { class: "flex flex-wrap gap-2" }, diffBtn), diffBox);
  if (!pending) return;
  const list = selectionList(change, saveSelection);
  const approve = el("button", { title: "Write the ticked files. A version is saved first", type: "button", class: "btn btn-primary btn-sm" }, "Approve selected");
  const decline = el("button", { title: "Write nothing", type: "button", class: "btn btn-sm" }, "Decline");
  approve.addEventListener("click", () => decide(true, list));
  decline.addEventListener("click", () => decide(false, list));
  actions.append(list, el("div", { class: "flex gap-2" }, approve, decline));
}

async function decide(approve, box) {
  const selected = selectedKeys(box);
  const deletes = [...box.querySelectorAll("label.text-bad input")].filter((c) => c.checked);
  let password = "";
  if (approve && deletes.length) {
    password = await askPassword("Confirm the deletions", `${deletes.length} file(s) will be deleted (they stay recoverable in History).`, "Approve");
    if (!password) return;
  }
  try {
    await api.post(`/api/code/tasks/${state.taskId}/decide`, { approve, selected, password });
    toast(approve ? "Approved - applying through the journal." : "Declined - every file goes back to the start.", { level: approve ? "success" : "info" });
  } catch (e) { toastError(e); }
}

function refreshProposalCards() {
  document.querySelectorAll('#task-timeline article[data-kind="proposal"]').forEach(async (card) => {
    const id = card.dataset.changeId;
    if (!id) return;
    try { fillProposal(card, await api.get(`/api/code/changes/${id}`)); } catch { /* gone */ }
  });
}

/* Per-file ticks inside the shared permission dialog (shell.js) for this task's change set. */
new MutationObserver(() => {
  const t = state.task;
  if (!t || t.status !== "awaiting" || !t.approval_id) return;
  document.querySelectorAll("#dialog-root .dialog").forEach(async (dlg) => {
    if (dlg.dataset.codeTicks || !(dlg.getAttribute("aria-label") || "").startsWith(`Apply Elvin's changes to ${P.name}`)) return;
    dlg.dataset.codeTicks = "1";
    try {
      const full = await api.get(`/api/code/tasks/${t.id}`);
      if (!full.change || full.change.approval_id !== t.approval_id) return;
      const body = dlg.querySelector(".dialog-body");
      body?.prepend(el("div", { class: "mb-3 rounded-xl border border-line p-2" },
        el("div", { class: "text-xs font-medium mb-1 text-ink", text: "Apply only what you tick:" }), selectionList(full.change, saveSelection)));
    } catch { /* dialog still works without ticks */ }
  });
}).observe(document.getElementById("dialog-root") || document.body, { childList: true, subtree: true });

/* ------------------------------------------------------------------ loading */
async function loadEvents(reset = false) {
  if (!state.taskId || state.loading) return;
  state.loading = true;
  const timeline = $("#task-timeline");
  try {
    if (reset) { timeline.replaceChildren(el("div", { class: "skeleton h-16" })); state.lastEventId = 0; state.seen.clear(); }
    let more = true;
    while (more) {
      const res = await api.get(`/api/code/tasks/${state.taskId}/events?after=${state.lastEventId}&limit=200`);
      if (reset) { timeline.replaceChildren(); reset = false; }
      for (const evt of res.items) {
        if (state.seen.has(evt.id)) continue;
        state.seen.add(evt.id);
        timeline.append(renderEvent(evt));
      }
      state.lastEventId = res.last_id;
      more = res.has_more;
    }
    timeline.scrollTop = timeline.scrollHeight;
  } catch (e) { toastError(e); } finally { state.loading = false; }
}

async function selectTask(id) {
  state.taskId = Number(id);
  history.replaceState(null, "", `${location.pathname}?task=${state.taskId}`);
  document.querySelectorAll("#task-list button").forEach((b) => b.classList.remove("bg-surface-2"));
  try {
    state.task = await api.get(`/api/code/tasks/${state.taskId}`);
    renderHead(state.task);
  } catch (e) { toastError(e); return; }
  await loadEvents(true);
}

onSync("code_event", ({ data }) => { if (data && data.task_id === state.taskId) loadEvents(false); });
onSync("code_task", ({ id, data }) => { if (id === state.taskId && data) applyTask(data); });

/* ------------------------------------------------------------------ sandbox runs */
const runBox = $("#run-output");
function showRun(run) {
  state.runId = run.id;
  runBox.classList.remove("hidden");
  runBox.replaceChildren(el("div", { class: "flex items-center gap-2 text-xs" }, el("span", { class: "font-mono truncate", text: `$ ${run.command}` }), statusBadge(run.status),
    run.duration_ms ? el("span", { class: "text-ink-faint", text: fmtMs(run.duration_ms) }) : null),
  el("pre", { id: "run-pre", class: "mt-1 max-h-60 overflow-auto rounded-xl bg-[#0b0d14] text-[#dfe3f0] p-2 text-[11.5px] whitespace-pre-wrap break-all", text: run.output || "" }));
}
$("#run-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const command = $("#run-command").value.trim();
  if (!command) return;
  try { showRun(await api.post(`/api/code/projects/${P.projectId}/runs`, { command })); } catch (err) { toastError(err, "Not run"); }
});
on("code.run.line", (m) => { if (m.run_id === state.runId) { const pre = $("#run-pre"); if (pre) { pre.textContent += `${m.line}\n`; pre.scrollTop = pre.scrollHeight; } } });
onSync("code_run", async ({ id, data }) => {
  if (id !== state.runId || !data || ["queued", "running"].includes(data.status)) return;
  try { showRun(await api.get(`/api/code/runs/${id}`)); } catch { /* ignore */ }
});
let runList = null; // run history: created when it is opened the first time
$("#run-history")?.addEventListener("toggle", (e) => {
  if (!e.currentTarget.open || runList) return;
  runList = runHistory($("#run-history-list"), P.projectId, async (id) => {
    try { showRun(await api.get(`/api/code/runs/${id}`)); runBox.scrollIntoView({ block: "nearest", behavior: smooth() }); } catch (err) { toastError(err); }
  }, { limit: 8 });
});

/* ------------------------------------------------------------------ project memory */
function memoryRow(m) {
  const del = el("button", { type: "button", class: "btn-ghost btn-xs text-bad", title: "Forget" }, "✕");
  del.addEventListener("click", async () => {
    if (!(await confirmDialog("Forget this fact?", m.fact, { okLabel: "Forget", danger: true }))) return;
    try { await api.del(`/api/code/projects/${P.projectId}/memory/${m.id}`); } catch (e) { toastError(e); }
  });
  return el("div", { class: "flex items-start gap-2 text-xs rounded-lg px-2 py-1.5 bg-surface-2/60" }, el("span", { class: "min-w-0 flex-1 break-words", text: m.fact }), del);
}
liveList({ container: $("#memory-list"), url: `/api/code/projects/${P.projectId}/memory`, render: memoryRow, entity: "code_memory", limit: 50, empty: "Nothing remembered yet." });
$("#memory-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fact = $("#memory-fact").value.trim();
  if (fact.length < 3) return;
  try { const r = await api.post(`/api/code/projects/${P.projectId}/memory`, { fact }); $("#memory-fact").value = ""; toast(r.created ? "Remembered for this project" : "Already remembered", { level: "success" }); } catch (err) { toastError(err); }
});

/* ------------------------------------------------------------------ start */
const initial = Number(new URLSearchParams(location.search).get("task") || 0);
if (initial) selectTask(initial);
integrityBanner(P.projectId, () => tasks.reload());
