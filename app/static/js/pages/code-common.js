/*! Elvin Ace - code-common.js: helpers shared by every page of the coding agent (project data, badges, diff
    rendering, password dialog, downloads, the integrity banner, the run history). */
import { api } from "../core/api.js";
import { $, dialog, el, timeAgo, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";

export function page() {
  const root = document.getElementById("code-page");
  return {
    root,
    projectId: Number(root?.dataset.projectId || 0),
    slug: root?.dataset.projectSlug || "",
    name: root?.dataset.projectName || "",
    tab: root?.dataset.tab || "",
  };
}

const STATUS_TONE = {
  done: "badge-ok", ok: "badge-ok", imported: "badge-ok", applied: "badge-ok", go: "badge-ok", passed: "badge-ok",
  executed: "badge-ok", approved: "badge-ok", builtin: "badge-ok",
  queued: "badge-brand", planning: "badge-brand", writing: "badge-brand", applying: "badge-brand", testing: "badge-brand",
  fixing: "badge-brand", running: "badge-brand", cloning: "badge-brand", scanning: "badge-brand", proposed: "badge-brand",
  awaiting: "badge-warn", upgrade: "badge-warn", unverified: "badge-warn", timeout: "badge-warn", stopped: "badge-warn",
  interrupted: "badge-warn", expired: "badge-warn", pending: "badge-warn", stale: "badge-warn",
  failed: "badge-bad", error: "badge-bad", blocked: "badge-bad", declined: "badge-bad", refused: "badge-bad",
  rejected: "badge-bad", infected: "badge-bad",
};
const STATUS_LABEL = { awaiting: "waiting for approval" };

export function statusBadge(status) {
  return el("span", { class: `badge ${STATUS_TONE[status] || ""}`, text: STATUS_LABEL[status] || status || "?" });
}

const SEV_TONE = { critical: "badge-bad", high: "badge-bad", medium: "badge-warn", moderate: "badge-warn", low: "badge-brand", info: "", unknown: "" };
export function sevBadge(sev) {
  return el("span", { class: `badge ${SEV_TONE[String(sev || "").toLowerCase()] ?? ""}`, text: sev || "unknown" });
}

/** A unified diff as a coloured, scrollable <pre> (text only - never HTML). */
export function renderDiff(text, { maxHeight = "28rem" } = {}) {
  const pre = el("pre", { class: "rounded-xl bg-[#0b0d14] text-[#dfe3f0] p-3 text-[12px] leading-5 overflow-auto font-mono" });
  pre.style.maxHeight = maxHeight;
  const lines = String(text || "").split("\n");
  for (const line of lines.slice(0, 20000)) {
    let cls = "block whitespace-pre";
    if (line.startsWith("+++") || line.startsWith("---")) cls += " text-[#9d8bff] font-semibold";
    else if (line.startsWith("@@")) cls += " text-[#22d3ee]";
    else if (line.startsWith("+")) cls += " text-[#7ee2a8] bg-[#7ee2a8]/10";
    else if (line.startsWith("-")) cls += " text-[#ff8f8f] bg-[#ff7b7b]/10";
    else if (line.startsWith("Binary") || line.startsWith("!!")) cls += " text-[#f5c26b]";
    pre.append(el("span", { class: cls, text: line || " " }));
  }
  if (!text) pre.append(el("span", { class: "text-[#6b7189]", text: "(no textual changes)" }));
  return pre;
}

/** Ask for the account password in a UI dialog. Returns the password or null. */
export async function askPassword(title, message, okLabel = "Confirm") {
  const r = await dialog({ title, message, tone: "warn",
    input: { label: "Your password", type: "password", required: true },
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: okLabel, value: true, kind: "danger" }] });
  return r && typeof r === "object" ? r.value : null;
}

/** Download a same-origin URL (CSV exports...) without leaving the page. */
export function download(url) {
  const a = el("a", { href: url, download: "" });
  document.body.append(a);
  a.click();
  a.remove();
}

export function fmtMs(ms) {
  if (ms === null || ms === undefined) return "";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`;
  return `${Math.floor(ms / 60000)} min ${Math.round((ms % 60000) / 1000)} s`;
}

export function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleString();
}

export function errorText(e) {
  return e?.message || String(e || "Something went wrong");
}

export function toastError(e, title = "") {
  toast(errorText(e), { level: "error", title });
}

/** Shows files changed outside Elvin since the last version (restore / accept / rebuild). */
export async function integrityBanner(projectId, onChanged = null) {
  const box = $("#integrity-banner");
  if (!box || !projectId) return;
  let rep;
  try { rep = await api.get(`/api/code/projects/${projectId}/integrity`); } catch { return; }
  if (!rep || rep.status === "ok" || rep.status === "no_versions" || rep.status === "history_off") { box.classList.add("hidden"); return; }
  const lines = [];
  if (rep.status === "folder_missing") lines.push("The project folder was deleted outside the app.");
  if (rep.changed?.length) lines.push(`${rep.changed.length} changed: ${rep.changed.slice(0, 6).join(", ")}${rep.changed.length > 6 ? "…" : ""}`);
  if (rep.deleted?.length && rep.status !== "folder_missing") lines.push(`${rep.deleted.length} deleted: ${rep.deleted.slice(0, 6).join(", ")}${rep.deleted.length > 6 ? "…" : ""}`);
  if (rep.added?.length) lines.push(`${rep.added.length} new: ${rep.added.slice(0, 6).join(", ")}${rep.added.length > 6 ? "…" : ""}`);
  const actions = el("div", { class: "flex flex-wrap gap-2 mt-2" });
  const act = async (url, label) => {
    try {
      const res = await api.post(url, {});
      toast(res.message || label, { level: "success" });
      box.classList.add("hidden");
      onChanged?.();
    } catch (e) { toastError(e); }
  };
  if (rep.status === "folder_missing") {
    actions.append(el("button", { title: "Write the version list again from the files that are there", class: "btn btn-sm btn-primary", type: "button", onclick: () => act(`/api/code/projects/${projectId}/integrity/rebuild`, "Folder rebuilt") }, `Rebuild from v${rep.version_no}`));
  } else {
    actions.append(
      el("button", { title: "Keep the files as they are now and save them as a new version", class: "btn btn-sm", type: "button", onclick: () => act(`/api/code/projects/${projectId}/integrity/accept`, "Changes accepted as a new version") }, "Accept the changes"),
      el("button", { title: "Put back the files of the last saved version", class: "btn btn-sm", type: "button", onclick: () => act(`/api/code/projects/${projectId}/integrity/restore`, "Files restored") }, `Restore changed/deleted files from v${rep.version_no}`));
  }
  box.className = "alert alert-warn animate-fade";
  box.replaceChildren(el("div", { class: "font-medium", text: "Files changed while Elvin was not looking" }),
    ...lines.map((l) => el("div", { class: "text-[13px] text-ink-muted break-all", text: l })), actions);
}

/** Run history of a project (sandbox runs: command, status, duration, output tail) - AJAX pages of `limit`
    runs, refreshed live on every device. `onOpen(runId)` shows a run's full output. */
export function runHistory(container, projectId, onOpen, { limit = 10 } = {}) {
  const SOURCES = { editor: "you", task: "Elvin", tool: "chat", chat: "chat" };
  function row(r) {
    const tail = r.output_tail || "";
    const cut = (r.output_chars || 0) > tail.length;
    return el("div", { class: "rounded-xl border border-line px-2.5 py-2 space-y-1.5 animate-fade" },
      el("div", { class: "flex flex-wrap items-center gap-x-2 gap-y-1 text-xs" },
        el("code", { class: "font-mono truncate min-w-0 flex-1", title: r.command, text: `$ ${r.command}` }),
        statusBadge(r.status),
        r.exit_code !== null && r.exit_code !== undefined ? el("span", { class: "text-ink-faint", text: `exit ${r.exit_code}` }) : null,
        r.duration_ms ? el("span", { class: "text-ink-faint tabular-nums", text: fmtMs(r.duration_ms) }) : null,
        el("span", { class: "text-ink-faint", title: fmtTime(r.created_at), text: `${timeAgo(r.created_at)} · ${SOURCES[r.source] || r.source}` })),
      tail ? el("pre", { class: "max-h-28 overflow-auto rounded-lg bg-[#0b0d14] text-[#dfe3f0] p-2 text-[11px] leading-4 whitespace-pre-wrap break-all", text: `${cut ? "… " : ""}${tail}` }) : null,
      onOpen && (tail || r.status === "running" || r.status === "queued") ? el("button", { title: "Show everything the command printed", type: "button", class: "btn-ghost btn-xs", onclick: () => onOpen(r.id) }, cut ? "Show the full output" : "Show in the output panel") : null);
  }
  return liveList({ container, url: `/api/code/projects/${projectId}/runs`, render: row, entity: "code_run", limit,
    empty: "No runs yet - press Run to start one in the sandbox." });
}
