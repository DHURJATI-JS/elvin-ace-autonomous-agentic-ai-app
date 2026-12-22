/*! Elvin Ace - projects page (paginated, live across devices). */
import { api } from "../core/api.js";
import { $, confirmDialog, dialog, el, badgeColor, inkOn, promptDialog, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { contextMenu, copyText } from "../menus.js";

let archived = false;

const shown = new Map(); // id -> project of a rendered card (right-click menus)

function card(p) {
  shown.set(p.id, p);
  const node = el("div", { class: "card card-hover p-4 flex flex-col gap-3" },
    el("div", { class: "flex items-center gap-3" },
      el("span", { class: "size-9 rounded-xl grid place-items-center text-white text-sm font-semibold", text: p.name.slice(0, 1).toUpperCase() }),
      el("div", { class: "min-w-0" }, el("div", { class: "font-medium truncate", text: p.name }), el("div", { class: "text-xs text-ink-faint", text: `${p.chats} chat(s) · folder projects/${p.slug}` }))),
    p.description ? el("p", { class: "text-sm text-ink-muted line-clamp-3", text: p.description }) : null,
    el("div", { class: "mt-auto flex flex-wrap gap-1.5" }));
  Object.assign(node.querySelector("span").style, { background: badgeColor(p.color), color: inkOn(p.color) });
  const actions = node.lastElementChild;
  const open = el("a", { title: "Show the chats of this project", class: "btn btn-sm", href: `/chat?project=${p.id}`, text: "Open chats" });
  const rename = el("button", { title: "Give the project another name. Its folder keeps the old one", class: "btn-ghost btn-xs", type: "button", text: "Rename" });
  const arch = el("button", { title: p.archived ? "Show the project in the lists again" : "Hide the project from the lists. Nothing is deleted", class: "btn-ghost btn-xs", type: "button", text: p.archived ? "Unarchive" : "Archive" });
  const del = el("button", { title: "Delete the project and its chats (asks first, and what happens to the files)", class: "btn-ghost btn-xs text-bad", type: "button", text: "Delete" });
  rename.addEventListener("click", async () => { const n = await promptDialog("Rename project", { value: p.name, label: "Name" }); if (n) await api.patch(`/api/projects/${p.id}`, { name: n }).catch((e) => toast(e.message, { level: "error" })); });
  arch.addEventListener("click", () => api.patch(`/api/projects/${p.id}`, { archived: !p.archived }).catch((e) => toast(e.message, { level: "error" })));
  del.addEventListener("click", () => deleteProject(p));
  actions.append(open, rename, arch, del);
  return node;
}

async function deleteProject(p) {
  if (!(await confirmDialog(`Delete “${p.name}”?`, `All ${p.chats} chat(s) in this project will be deleted on every device. You will choose what happens to its files next.`, { danger: true, okLabel: "Continue" }))) return;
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
  } catch (e) { toast(e.message, { level: "error" }); }
}

const list = liveList({ container: $("#projects"), url: "/api/projects", render: card, entity: "project", empty: "No projects yet - create one to group chats and files." });
$("#new-project").addEventListener("click", async () => {
  const name = await promptDialog("New project", { label: "Name", placeholder: "e.g. Kyoto trip" });
  if (!name) return;
  try { await api.post("/api/projects", { name }); toast("Project created", { level: "success" }); } catch (e) { toast(e.message, { level: "error" }); }
});
$("#toggle-archived").addEventListener("click", (e) => { archived = !archived; e.currentTarget.classList.toggle("text-brand-400", archived); list.setParams({ archived }); });

/* ------------------------------------------------------------------ right-click menus (menus.js) */
async function newChat(p) {
  try {
    const chat = await api.post("/api/chats", { title: "New chat", project_id: p.id });
    location.href = `/chat/${chat.id}`;
  } catch (e) { toast(e.message, { level: "error", title: "No chat started" }); }
}

async function renameProject(p) {
  const name = await promptDialog("Rename project", { value: p.name, label: "Name" });
  if (name && name !== p.name) await api.patch(`/api/projects/${p.id}`, { name }).catch((e) => toast(e.message, { level: "error" }));
}

contextMenu($("#projects"), "[data-key]", (node) => {
  const p = shown.get(Number(node.dataset.key));
  if (!p) return null;
  return [
    { label: "Open chats", icon: "open", href: `/chat?project=${p.id}` },
    { label: "New chat in this project", icon: "chat", action: () => newChat(p) },
    { label: "Show files", icon: "folder", href: `/files?folder=${encodeURIComponent(`projects/${p.slug}`)}` },
    { label: "Open in Code", icon: "code", href: `/code/p/${p.id}` },
    "-",
    { label: "Rename…", icon: "edit", action: () => renameProject(p) },
    { label: p.archived ? "Unarchive" : "Archive", icon: "archive", action: () => api.patch(`/api/projects/${p.id}`, { archived: !p.archived }).catch((e) => toast(e.message, { level: "error" })) },
    { label: "Copy link", icon: "link", action: () => copyText(`${location.origin}/chat?project=${p.id}`, "Link") },
    "-",
    { label: "Delete…", icon: "trash", danger: true, action: () => deleteProject(p) },
  ];
}, { title: (node) => shown.get(Number(node.dataset.key))?.name || "Project" });
contextMenu($("#projects"), null, (root, e) => (e.target.closest("[data-key]") ? null : [
  { label: "New project…", icon: "plus", action: () => $("#new-project").click() },
  { label: "Show archived projects", icon: "archive", checked: archived, action: () => $("#toggle-archived").click() },
]), { title: "Projects" });
