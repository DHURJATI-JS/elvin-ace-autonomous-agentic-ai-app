/*! Elvin Ace - code.js: the Code hub (projects of the coding agent, sandbox status). Live across devices. */
import { api } from "../core/api.js";
import { $, confirmDialog, dialog, el, badgeColor, inkOn, promptDialog, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { onSync } from "../core/realtime.js";
import { contextMenu, copyText } from "../menus.js";
import { toastError } from "./code-common.js";

let archived = false;

function stat(label, value) {
  return el("div", { class: "rounded-xl bg-surface-2/70 px-2.5 py-1.5" },
    el("div", { class: "text-[11px] text-ink-faint", text: label }),
    el("div", { class: "text-sm font-semibold tabular-nums", text: String(value) }));
}

const shown = new Map(); // id -> project of a rendered card (right-click menus)

function card(p) {
  shown.set(p.id, p);
  const dot = el("span", { class: "size-9 shrink-0 rounded-xl grid place-items-center text-white text-sm font-semibold", text: (p.name || "?").slice(0, 1).toUpperCase() });
  Object.assign(dot.style, { background: badgeColor(p.color), color: inkOn(p.color) });
  const node = el("a", { href: `/code/p/${p.id}`, class: "card card-hover p-4 flex flex-col gap-3 animate-rise" },
    el("div", { class: "flex items-center gap-3 min-w-0" }, dot,
      el("div", { class: "min-w-0" },
        el("div", { class: "font-medium truncate", text: p.name }),
        el("div", { class: "text-xs text-ink-faint truncate", text: p.folder }))),
    p.description ? el("p", { class: "text-sm text-ink-muted line-clamp-2", text: p.description }) : null,
    el("div", { class: "grid grid-cols-3 gap-2 mt-auto" }, stat("tasks", p.tasks), stat("versions", p.versions),
      stat("running", p.active)));
  if (p.active) node.querySelector(".grid").lastChild.classList.add("ring-2", "ring-brand-500/40");
  return node;
}

async function loadStatus() {
  const box = $("#code-status");
  try {
    const s = await api.get("/api/code/status");
    const chip = (ok, text, title) => el("span", { class: `chip ${ok ? "" : "text-warn"}`, title: title || "" },
      el("span", { class: `size-2 rounded-full ${ok ? "bg-ok" : "bg-warn"}` }), text);
    box.replaceChildren(
      chip(s.sandbox.available, s.sandbox.available ? `Sandbox ready (Docker · ${s.sandbox.cpus} CPU · ${s.sandbox.memory})` : "Sandbox unavailable - start Docker Desktop", s.sandbox.reason || ""),
      chip(s.gpu_coder.available, s.gpu_coder.available ? "Qwen3-Coder writes the code" : "Qwen3-Coder is off - another model codes", s.gpu_coder.reason || ""),
      el("span", { class: "chip", text: `max ${s.limits.active_tasks} tasks at once · ${s.limits.changes_per_step} changes per step` }));
  } catch (e) {
    box.replaceChildren(el("span", { class: "chip text-warn", text: `Status unavailable: ${e.message}` }));
  }
}

const list = liveList({ container: $("#projects"), url: "/api/code/projects", render: card, entity: "project",
  empty: "No projects yet - create one, or clone a repository.", limit: 30 });
onSync("code_task", () => list.reload());
$("#new-project").addEventListener("click", async () => {
  const name = await promptDialog("New project", { label: "Name", placeholder: "e.g. todo-api" });
  if (!name) return;
  try {
    const p = await api.post("/api/projects", { name });
    toast(`Project created - folder projects/${p.slug}`, { level: "success" });
    location.href = `/code/p/${p.id}`;
  } catch (e) { toastError(e); }
});
$("#toggle-archived").addEventListener("click", (e) => {
  archived = !archived;
  e.currentTarget.setAttribute("aria-pressed", String(archived));
  e.currentTarget.classList.toggle("text-brand-400", archived);
  list.setParams({ archived });
});
loadStatus();

/* ------------------------------------------------------------------ right-click menus (menus.js) */
async function runCommand(p) {
  const command = await promptDialog(`Run in the sandbox - ${p.name}`, { label: "Command", placeholder: "python main.py", okLabel: "Run",
    message: "Runs in the project's Docker sandbox (no network unless the project allows it). The output appears in the project's run history." });
  if (!command) return;
  try {
    const run = await api.post(`/api/code/projects/${p.id}/runs`, { command });
    toast(`Started: ${run.command || command}`, { level: "success", action: { label: "Open the project", run: () => { location.href = `/code/p/${p.id}`; } } });
  } catch (e) { toastError(e, "Not run"); }
}

async function deleteProject(p) {
  if (!(await confirmDialog(`Delete “${p.name}”?`, "The project, its chats and its coding history will be deleted on every device. You choose what happens to its files next.", { danger: true, okLabel: "Continue" }))) return;
  const choice = await dialog({ title: "What about the project's files?", tone: "warn",
    message: "Keep them (moved to removed-projects, nothing lost) or delete them too (moved to the recycle bin; needs your password).",
    actions: [{ label: "Cancel", value: null, kind: "ghost" }, { label: "Keep files", value: "keep", kind: "primary" }, { label: "Delete files too", value: "delete", kind: "danger" }] });
  if (!choice) return;
  let password = "";
  if (choice === "delete") {
    const r = await dialog({ title: "Confirm with your password", input: { label: "Password", type: "password", required: true }, tone: "warn",
      actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Delete project and files", value: true, kind: "danger" }] });
    if (!r || typeof r !== "object") return;
    password = r.value;
  }
  try {
    const res = await api.post(`/api/projects/${p.id}/delete`, { delete_files: choice === "delete", password });
    toast(`Deleted - ${res.chats_deleted} chat(s) removed, files ${res.files?.files || "kept"}.`, { level: "success" });
  } catch (e) { toastError(e, "Not deleted"); }
}

contextMenu($("#projects"), "[data-key]", (node) => {
  const p = shown.get(Number(node.dataset.key));
  if (!p) return null;
  return [
    { label: "Open", icon: "open", href: `/code/p/${p.id}` },
    { label: "Open in the editor", icon: "code", href: `/code/p/${p.id}/editor` },
    { label: "Run a command…", icon: "terminal", action: () => runCommand(p) },
    { label: "History", icon: "history", href: `/code/p/${p.id}/history` },
    { label: "Show files", icon: "folder", href: `/files?folder=${encodeURIComponent(p.folder || `projects/${p.slug}`)}` },
    "-",
    { label: p.archived ? "Unarchive" : "Archive", icon: "archive", action: () => api.patch(`/api/projects/${p.id}`, { archived: !p.archived }).then(() => list.reload()).catch(toastError) },
    { label: "Copy link", icon: "link", action: () => copyText(`${location.origin}/code/p/${p.id}`, "Link") },
    "-",
    { label: "Delete…", icon: "trash", danger: true, action: () => deleteProject(p) },
  ];
}, { title: (node) => shown.get(Number(node.dataset.key))?.name || "Project" });
contextMenu($("#projects"), null, (root, e) => (e.target.closest("[data-key]") ? null : [
  { label: "New project…", icon: "plus", action: () => $("#new-project").click() },
  { label: "Show archived projects", icon: "archive", checked: archived, action: () => $("#toggle-archived").click() },
]), { title: "Code projects" });
