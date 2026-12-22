/*! Elvin Ace - workspace file check (/integrity): while files were moved, changed, deleted or added outside the app,
    every page leads here and this dialog must be answered - rearrange the files to their folders (per the database),
    accept the changes, or decide per kind of problem. The dialog cannot be dismissed; the app unlocks afterwards. */
import { api } from "../core/api.js";
import { $, dialog, el, fmtBytes, timeAgo, toast } from "../core/ui.js";
import { onSync } from "../core/realtime.js";

const statusEl = $("#integrity-status");
const decideBtn = $("#decide");
let report = null;
let blocked = $("#integrity-app").dataset.blocked === "yes";
let busy = false;

const SECTIONS = [
  { key: "moved", title: "Moved to another folder", hint: "Found elsewhere in the workspace with exactly the same content.",
    choices: [["rearrange", "Move them back to their folders (as recorded)"], ["accept", "Keep them where they are now (a wrong kind of folder is still corrected)"]],
    line: (i) => `${i.from}  →  ${i.to}` },
  { key: "changed", title: "Changed outside the app", hint: "Same place, different content (edited by another program?).",
    choices: [["keep", "Keep the new content as a new version (virus-scanned first)"], ["revert", "Put the last saved version back"]],
    line: (i) => `${i.path}  (${fmtBytes(i.old_size)} → ${fmtBytes(i.new_size)})${i.revertable ? "" : "  · no saved copy"}` },
  { key: "missing", title: "Missing", hint: "Recorded in the database but gone from disk.",
    choices: [["restore", "Restore them from their version history (when a saved copy exists)"], ["forget", "Remove them from the file list (to the recycle bin)"]],
    line: (i) => `${i.path}${i.restorable ? "  · saved copy available" : "  · no saved copy"}` },
  { key: "unknown", title: "New files Elvin does not know", hint: "Added to the workspace folder from outside the app.",
    choices: [["file", "Virus-scan, add, and file them into their category folders"], ["index", "Virus-scan and add them where they are"], ["quarantine", "Move them out of the workspace (kept in data/quarantine)"]],
    line: (i) => `${i.path}  (${fmtBytes(i.size)})${i.in_place_ok ? "" : "  · wrong folder"}` },
];

function counts(r) { return r?.counts || {}; }

function summaryLine(r) {
  const c = counts(r);
  const parts = SECTIONS.filter((s) => c[s.key]).map((s) => `${c[s.key]} ${s.title.toLowerCase()}`);
  return parts.length ? parts.join(" · ") : "No problems.";
}

function renderStatus() {
  const c = counts(report);
  const checked = report?.checked_at ? `Last check ${timeAgo(report.checked_at)}` : "";
  decideBtn.classList.toggle("hidden", !blocked);
  $("#to-files").classList.toggle("hidden", blocked);
  if (!report) { statusEl.replaceChildren(el("div", { class: "alert alert-info", text: "The check has not run yet - run it now." })); return; }
  const nodes = [];
  if (blocked) {
    nodes.push(el("div", { class: "alert alert-warn" },
      el("strong", { text: "Elvin is locked until you decide. " }), el("span", { text: summaryLine(report) })));
  } else {
    nodes.push(el("div", { class: "alert alert-success" }, el("strong", { text: "All workspace files are in order. " }),
      el("span", { text: `${report.files_in_db ?? 0} tracked file(s). ${checked}` })));
  }
  if (c.auto) nodes.push(el("p", { class: "text-xs text-ink-muted", text: `${c.auto} new file(s) in app folders (downloads, screenshots…) were virus-scanned and added automatically.` }));
  if (c.managed) nodes.push(el("p", { class: "text-xs text-warn", text: `${c.managed} file(s) in app folders are waiting for the virus scanner (they do not block the app).` }));
  if (c.links) nodes.push(el("p", { class: "text-xs text-ink-muted", text: `${c.links} link(s)/junction(s) inside the workspace are ignored (never followed).` }));
  statusEl.replaceChildren(...nodes);
}

function sectionNode(section, items, total) {
  const select = el("select", { class: "input h-9 text-xs mt-2", "aria-label": `${section.title}: what to do` },
    section.choices.map(([value, label]) => el("option", { value, text: label })));
  const list = el("ul", { class: "mt-2 max-h-36 overflow-y-auto rounded-lg border border-line divide-y divide-line text-[12px] font-mono" },
    items.map((i) => el("li", { class: "px-2.5 py-1 break-all", text: section.line(i) })));
  const node = el("section", { class: "rounded-xl border border-line bg-surface-2/40 p-3" },
    el("div", { class: "flex items-baseline gap-2" }, el("h3", { class: "text-[13.5px] font-semibold text-ink", text: section.title }),
      el("span", { class: "badge badge-warn", text: String(total) })),
    el("p", { class: "text-xs text-ink-muted", text: section.hint }), list,
    total > items.length ? el("p", { class: "mt-1 text-[11px] text-ink-faint", text: `…and ${total - items.length} more (all are handled).` }) : null,
    select);
  return { node, select };
}

async function decide() {
  if (busy || !report || !blocked) return;
  busy = true;
  const c = counts(report);
  const selects = {};
  const body = el("div", { class: "space-y-3" },
    el("p", { class: "text-sm", text: "Files in Elvin's workspace were changed outside the app. Choose what to do - the app stays locked until this is resolved. Nothing is deleted: entries that cannot be repaired go to the recycle bin; files moved out are kept in data/quarantine." }));
  for (const section of SECTIONS) {
    const items = report[section.key] || [];
    if (!c[section.key]) continue;
    const { node, select } = sectionNode(section, items, c[section.key]);
    selects[section.key] = select;
    body.append(node);
  }
  const choice = await dialog({ title: "Workspace files need your attention", tone: "warn", body, wide: true, dismissable: false,
    actions: [{ label: "Re-check", value: "recheck" }, { label: "Accept changes", value: "accept" },
      { label: "Apply my choices", value: "custom" }, { label: "Rearrange files to their folders", value: "rearrange", kind: "primary" }] });
  busy = false;
  if (choice === "recheck") return recheck(true);
  const payload = { mode: choice };
  if (choice === "custom") for (const [key, select] of Object.entries(selects)) payload[key] = select.value;
  await resolve(payload);
}

async function resolve(payload) {
  statusEl.replaceChildren(el("div", { class: "alert alert-info", text: "Repairing - moving, scanning and indexing files…" }), el("div", { class: "skeleton h-16" }));
  try {
    const res = await api.post("/api/integrity/resolve", payload);
    report = res.report;
    blocked = res.blocked;
    renderStatus();
    await showResults(res);
    if (blocked) decide();
  } catch (e) {
    toast(e.message, { level: "error", title: "Repair failed" });
    renderStatus();
  }
}

async function showResults(res) {
  const results = res.results || [];
  const errors = results.filter((r) => r.status === "error");
  const done = results.filter((r) => r.status === "done");
  const list = el("ul", { class: "max-h-[45vh] overflow-y-auto divide-y divide-line rounded-lg border border-line text-[12px]" },
    results.slice(0, 400).map((r) => el("li", { class: `px-2.5 py-1.5 ${r.status === "error" ? "text-bad" : ""}` },
      el("div", { class: "font-mono break-all", text: r.path }), el("div", { class: "text-ink-muted", text: r.message }))));
  const ok = await dialog({
    title: res.blocked ? "Some problems remain" : "Workspace repaired",
    tone: res.blocked ? "warn" : "success",
    body: el("div", { class: "space-y-2" },
      el("p", { class: "text-sm", text: `${done.length} fixed${errors.length ? `, ${errors.length} could not be fixed` : ""}.${res.blocked ? " Choose again for what is left." : " Elvin is unlocked."}` }),
      results.length ? list : null),
    dismissable: false, wide: true,
    actions: res.blocked ? [{ label: "Continue", value: true, kind: "primary" }]
      : [{ label: "Open Files", value: "files" }, { label: "Continue to Elvin", value: true, kind: "primary" }],
  });
  if (!res.blocked) {
    toast("Workspace files are in order.", { level: "success" });
    location.href = ok === "files" ? "/files" : "/chat";
  }
}

async function recheck(thenDecide = false) {
  $("#recheck").disabled = true;
  statusEl.replaceChildren(el("div", { class: "skeleton h-16" }));
  try {
    const res = await api.post("/api/integrity/recheck", {});
    report = res.report;
    blocked = res.blocked;
    renderStatus();
    if (blocked && thenDecide) decide();
    else if (!blocked) toast("Check complete - all files are in order.", { level: "success" });
  } catch (e) {
    toast(e.message, { level: "error", title: "Check failed" });
  } finally {
    $("#recheck").disabled = false;
  }
}

async function load() {
  try {
    const res = await api.get("/api/integrity");
    report = res.report;
    blocked = res.blocked;
    renderStatus();
    if (blocked) decide();
  } catch (e) {
    statusEl.replaceChildren(el("div", { class: "alert alert-error", text: e.message }));
  }
}

$("#recheck").addEventListener("click", () => recheck(true));
decideBtn.addEventListener("click", decide);
onSync("integrity", async () => {
  const res = await api.get("/api/integrity").catch(() => null);
  if (!res) return;
  report = res.report;
  blocked = res.blocked;
  renderStatus();
});
load();
