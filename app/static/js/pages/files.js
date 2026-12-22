/*! Elvin Ace - Files page: folder tree (categories + projects + app folders), grid/list views with AJAX pagination,
    live sync across devices, uploads (files + whole folders, drag & drop, progress), preview panel (images, text/code
    with editing, PDF first page, documents, audio/video, archives), version timeline with diff/restore, semantic
    search, recycle bin, quarantine and disk usage. Every destructive action asks in a UI dialog first.
    Right-click (long press on phones, Shift+F10) menus follow the folder rules of the server (rules in /api/files/tree
    and /api/files/folders): "New ▸" offers only what may live in that folder (Documents: document + text file,
    Music: generate music, a project or the root: everything), plus new folder, upload, cut / copy / paste, sort,
    select all; files, folders, the recycle bin and quarantine get the actions that are valid for them. */
import { api, newKey, qs } from "../core/api.js";
import { $, confirmDialog, debounce, dialog, el, fmtBytes, promptDialog, svgIcon, timeAgo, toast } from "../core/ui.js";
import { on, onSync } from "../core/realtime.js";
import { liveList } from "../core/list.js";
import { showApproval } from "../core/shell.js";
import { askElvin, contextMenu, copyText, isTextField, menuOpen } from "../menus.js";

const app = $("#files-app");
const MAX_MB = Number(app.dataset.maxMb) || 25;
const MAX_FILES = Number(app.dataset.maxFiles) || 2000;
const REQUEST_MB = Number(app.dataset.requestMb) || 26;
const RECYCLE_DAYS = Number(app.dataset.recycleDays) || 30;
const listEl = $("#file-list");
const panel = $("#preview-panel");
const treeEl = $("#tree");
const main = $("#files-main");

const ICON = {
  folder: "M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z",
  file: "M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5",
  images: "M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zM21 16l-5-5-9 9M9 8a2 2 0 1 0 0 4 2 2 0 0 0 0-4z",
  documents: "M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5M9 13h6M9 17h6",
  spreadsheets: "M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zM3 10h18M3 15h18M9 4v16M15 4v16",
  presentations: "M5 4h14a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zM12 16v4M8 20h8",
  pdfs: "M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5M8 15h2a1.5 1.5 0 0 0 0-3H8v5",
  music: "M9 18V5l12-2v13M6 15a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM18 13a3 3 0 1 0 0 6 3 3 0 0 0 0-6z",
  videos: "M4 6h11a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1zM16 10l5-3v10l-5-3",
  code: "m8 8-4 4 4 4M16 8l4 4-4 4M14 4l-4 16",
  archives: "M4 4h16a1 1 0 0 1 1 1v3H3V5a1 1 0 0 1 1-1zM5 8v11a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V8M10 12h4",
  text: "M5 3h10l4 4v14H5zM9 9h6M9 13h6M9 17h4",
  other: "M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5",
  downloads: "M12 4v12M7 11l5 5 5-5M4 20h16",
  screenshots: "M4 8V5a1 1 0 0 1 1-1h3M16 4h3a1 1 0 0 1 1 1v3M20 16v3a1 1 0 0 1-1 1h-3M8 20H5a1 1 0 0 1-1-1v-3",
  voices: "M9 3h6v11H9zM5 11a7 7 0 0 0 14 0M12 18v3",
  backgrounds: "M3 7l9-4 9 4-9 4zM3 12l9 4 9-4M3 17l9 4 9-4",
  all: "M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM3 11h18",
  trash: "M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13",
  shield: "M12 3 4 6v6c0 5 3.5 8 8 9 4.5-1 8-4 8-9V6z",
  x: "M6 6l12 12M18 6 6 18",
  download: "M12 4v12M7 11l5 5 5-5M4 20h16",
  upload: "M12 20V8M7 13l5-5 5 5M4 4h16",
  edit: "M4 20h4L19 9l-4-4L4 16z",
  history: "M3 12a9 9 0 1 0 3-6.7L3 8M3 3v5h5M12 7v5l3 2",
  move: "M5 12h14M13 6l6 6-6 6",
  project: "M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM12 11v4M10 13h4",
  check: "m5 12 5 5L20 7",
};
const icon = (name, cls = "size-4") => svgIcon(ICON[name] || ICON.file, cls);
//: office files open in their editor (/office/<kind>/<id>)
const OFFICE = { edoc: "doc", esheet: "sheet", eslides: "slides" };
const OFFICE_LABEL = { doc: "document", sheet: "spreadsheet", slides: "presentation" };
const SORTS = [["updated", "Recently changed"], ["created", "Recently added"], ["name", "Name"], ["size", "Size"]];
const CATEGORY_FOLDERS = ["images", "documents", "spreadsheets", "presentations", "pdfs", "music", "videos", "code", "archives", "text"];

const state = { view: "folder", folder: "", q: "", sort: "updated", layout: localStorage.getItem("files.layout") || "grid",
  openId: null, tree: null, editing: false, uploading: false, selected: new Set(), anchor: null };
let list = null;
const fileCache = new Map(); // id -> the file as last rendered (cards, rows, search results, recycle bin, quarantine)
const rulesCache = new Map(); // folder path ("" = root) -> what may be done there (app/services/file_ops.folder_rules)
let clip = (() => { // { mode: "cut" | "copy", files: [...] } - Cut / Copy, then Paste into a folder (kept for this tab)
  try { return JSON.parse(sessionStorage.getItem("files.clip") || "null"); } catch { return null; }
})();
let features = null; // /api/media/features: FLUX (image) and ACE-Step (music) availability with the reason
let uploadTarget = null; // folder of "Upload here" (null: the open folder)
let lastPointer = "mouse";

/* ------------------------------------------------------------ helpers */
const thumbUrl = (f, size) => `/api/files/${f.id}/thumb?size=${size}&v=${(f.sha256 || "").slice(0, 12)}`;
const labelOf = (path) => {
  if (!path) return "Workspace";
  const top = (state.tree?.folders || []).find((x) => x.path === path);
  if (top) return top.label;
  const proj = (state.tree?.projects || []).find((p) => p.path === path);
  return proj ? proj.name : path.split("/").pop();
};
const scanBadge = (s) => s === "clean" ? el("span", { class: "badge badge-ok", title: "Virus-scanned with ClamAV", text: "scanned" })
  : s === "quarantined" ? el("span", { class: "badge badge-bad", text: "quarantined" })
    : el("span", { class: "badge badge-warn", title: "Not virus-scanned (scanner switched off)", text: "not scanned" });
const fail = (e, title = "") => toast(e.message || String(e), { level: e.status === 423 ? "warn" : "error", title });
const extOf = (name) => (name.includes(".") ? name.split(".").pop().toLowerCase() : "");
const officeKind = (f) => OFFICE[extOf(f.name)] || null;
const categoryFolder = (category) => (CATEGORY_FOLDERS.includes(category) ? category : "other");
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const mediaHref = () => $("#sidebar nav a[href='/media'], #sidebar nav a[href='/library']")?.getAttribute("href") || "/media";

function rulesFor(path) { return rulesCache.get(path || "") || null; }
function accepts(rules, f) { return !!rules && (rules.accepts === "*" || (rules.accepts || []).includes(categoryFolder(f.category))); }
async function loadRules(path) {
  if (rulesCache.has(path || "")) return rulesFor(path);
  try {
    const r = await api.get(`/api/files/folder-rules${qs({ folder: path })}`);
    rulesCache.set(path || "", r);
    return r;
  } catch { return null; }
}

function thumbImg(f, size, cls) {
  const img = el("img", { src: thumbUrl(f, size), alt: "", loading: "lazy", draggable: "false", class: cls });
  img.addEventListener("error", () => img.replaceWith(el("span", { class: `${cls} grid place-items-center text-ink-faint` }, icon(f.category, "size-8"))), { once: true });
  return img;
}

function download(url) {
  const a = el("a", { href: url, download: "" });
  document.body.append(a);
  a.click();
  a.remove();
}

/** Resolve when a queued job finishes: { status, result }. Live via Socket.IO, polling as a fallback. */
function watchJob(jobId) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (r) => {
      if (done) return;
      done = true;
      off();
      clearInterval(poll);
      resolve(r);
    };
    const off = on("job.done", (j) => { if (j.job_id === jobId) finish({ status: j.status, result: j.result || {} }); });
    const poll = setInterval(async () => {
      try {
        const j = await api.get(`/api/jobs/${jobId}`);
        if (["succeeded", "failed", "cancelled", "dead"].includes(j.status)) finish({ status: j.status, result: j.result || {} });
      } catch { /* offline: keep waiting */ }
    }, 5000);
  });
}

/* ------------------------------------------------------------ tree + usage */
function treeItem({ label, iconName, count, active, onClick, title, data }) {
  const b = el("button", { type: "button", class: `nav-link w-full ${active ? "is-active" : ""}`, title: title || label, dataset: data },
    icon(iconName, "size-[17px] shrink-0"), el("span", { class: "truncate flex-1 text-left", text: label }),
    count ? el("span", { class: "text-[11px] text-ink-faint tabular-nums", text: String(count) }) : null);
  b.addEventListener("click", onClick);
  return el("li", {}, b);
}

function treeGroup(label, items) {
  return el("div", {}, el("div", { class: "px-2.5 pb-1.5 text-[10.5px] font-semibold uppercase tracking-[.14em] text-ink-faint", text: label }),
    el("ul", { class: "space-y-0.5" }, items));
}

function isActive(view, folder = "") {
  if (state.view !== view) return false;
  if (view !== "folder") return true;
  return state.folder === folder;
}

async function loadTree() {
  try {
    const t = await api.get("/api/files/tree");
    state.tree = t;
    if (t.root) rulesCache.set("", t.root);
    [...t.folders, ...t.projects].forEach((f) => { if (f.rules) rulesCache.set(f.path, f.rules); });
    const cats = t.folders.filter((f) => !f.managed);
    const managed = t.folders.filter((f) => f.managed);
    const total = cats.reduce((n, f) => n + f.count, 0) + managed.reduce((n, f) => n + f.count, 0) + t.projects.reduce((n, p) => n + p.count, 0);
    treeEl.replaceChildren(
      treeGroup("Workspace", [
        treeItem({ label: "All files", iconName: "all", count: total, active: isActive("folder", ""), onClick: () => go({ folder: "" }), data: { folder: "" } }),
        ...cats.map((f) => treeItem({ label: f.label, iconName: f.key, count: f.count, active: isActive("folder", f.path), title: `${f.path}/ · ${fmtBytes(f.bytes)}`, onClick: () => go({ folder: f.path }), data: { folder: f.path } }))]),
      treeGroup("Projects", t.projects.length ? t.projects.map((p) => treeItem({ label: p.name, iconName: "project", count: p.count, active: isActive("folder", p.path), title: `${p.path}/`, onClick: () => go({ folder: p.path }), data: { folder: p.path } }))
        : [el("li", { class: "px-2.5 text-[12px] text-ink-faint", text: "No projects yet" })]),
      treeGroup("App folders", managed.map((f) => treeItem({ label: f.label, iconName: f.key, count: f.count, active: isActive("folder", f.path), onClick: () => go({ folder: f.path }), data: { folder: f.path } }))),
      treeGroup("Safety", [
        treeItem({ label: "Recycle bin", iconName: "trash", count: t.recycle, active: isActive("recycle"), onClick: () => go({ view: "recycle" }), data: { view: "recycle" } }),
        treeItem({ label: "Quarantine", iconName: "shield", count: t.quarantine, active: isActive("quarantine"), onClick: () => go({ view: "quarantine" }), data: { view: "quarantine" } })]));
    const sel = $("#mobile-folder");
    sel.replaceChildren(el("option", { value: "folder:", text: "All files" }),
      ...cats.map((f) => el("option", { value: `folder:${f.path}`, text: `${f.label} (${f.count})` })),
      ...t.projects.map((p) => el("option", { value: `folder:${p.path}`, text: `📁 ${p.name} (${p.count})` })),
      ...managed.map((f) => el("option", { value: `folder:${f.path}`, text: `${f.label} (${f.count})` })),
      el("option", { value: "recycle:", text: `Recycle bin (${t.recycle})` }), el("option", { value: "quarantine:", text: `Quarantine (${t.quarantine})` }));
    sel.value = state.view === "folder" ? `folder:${state.folder.split("/").slice(0, state.folder.startsWith("projects/") ? 2 : 1).join("/")}` : `${state.view}:`;
    integrityBanner(t.blocked);
    renderCrumbs();
  } catch (e) {
    treeEl.replaceChildren(el("div", { class: "alert alert-error text-xs", text: `Could not load folders: ${e.message}` }));
  }
}
const refreshTree = debounce(() => { loadTree(); loadUsage(); }, 400);

async function loadUsage() {
  const box = $("#usage");
  try {
    const u = await api.get("/api/files/usage");
    const pct = u.disk.total ? Math.min(100, Math.round((u.disk.used / u.disk.total) * 100)) : 0;
    const bar = el("div", { class: "h-1.5 rounded-full bg-surface-3 overflow-hidden" }, el("div", { class: `h-full rounded-full ${pct > 90 ? "bg-bad" : pct > 75 ? "bg-warn" : "bg-gradient-to-r from-brand-500 to-accent"}` }));
    bar.firstElementChild.style.width = `${pct}%`;
    box.replaceChildren(
      el("div", { class: "flex justify-between font-medium text-ink" }, el("span", { text: "Disk usage" }), el("span", { class: "tabular-nums", text: `${fmtBytes(u.disk.free)} free` })),
      bar,
      el("div", { text: `Workspace: ${u.files} files · ${fmtBytes(u.bytes)}` }),
      el("div", { text: `Versions: ${u.versions.count} · ${fmtBytes(u.versions.bytes)}` }),
      el("div", { text: `Recycle bin: ${u.recycle.files} · ${fmtBytes(u.recycle.bytes)}` }),
      el("div", { class: "text-ink-faint", text: `Max ${u.limits.file_mb} MB per file · ${u.limits.folder_upload_files} files per upload · ${u.limits.workspace_files} files in total` }));
  } catch { box.replaceChildren(); }
}

function integrityBanner(blocked) {
  const b = $("#integrity-banner");
  b.classList.toggle("hidden", !blocked);
  if (blocked) b.replaceChildren(el("span", { text: "Workspace files were changed outside the app - the app is locked until you decide. " }),
    el("a", { title: "Decide what happens with files that changed outside the app", href: "/integrity", class: "underline font-medium", text: "Open the file check" }));
}

/* ------------------------------------------------------------ navigation */
function updateUrl(push) {
  const p = new URLSearchParams();
  if (state.view !== "folder") p.set("view", state.view);
  if (state.view === "folder" && state.folder) p.set("folder", state.folder);
  if (state.view === "search" && state.q) p.set("q", state.q);
  if (state.openId) p.set("open", state.openId);
  const url = `/files${p.toString() ? `?${p}` : ""}`;
  if (url !== location.pathname + location.search) history[push ? "pushState" : "replaceState"](null, "", url);
}

function go({ view = "folder", folder = "", q = "" } = {}, push = true) {
  if (!state.uploading) $("#upload-panel").classList.add("hidden");
  const moved = view !== state.view || folder !== state.folder;
  state.view = view;
  state.folder = view === "folder" ? folder : "";
  state.q = view === "search" ? q : "";
  if (moved) clearSelection();
  if (view !== "search") $("#search").value = "";
  updateUrl(push);
  renderCrumbs();
  renderHead();
  if (state.tree) loadTree();
  if (view === "search") runSearch(); else mountList();
  if (view === "folder") loadRules(state.folder);
}

function renderCrumbs() {
  const c = $("#crumbs");
  const crumb = (text, onClick, current = false, folder = null) => {
    const b = el("button", { type: "button", class: `truncate max-w-48 rounded-md px-1.5 py-0.5 ${current ? "font-semibold text-ink" : "text-ink-muted hover:text-ink hover:bg-surface-2"}`, text,
      dataset: folder === null ? undefined : { folder } });
    if (!current) b.addEventListener("click", onClick);
    return b;
  };
  const sep = () => el("span", { class: "text-ink-faint", text: "/" });
  if (state.view === "recycle") return c.replaceChildren(icon("trash"), crumb("Recycle bin", null, true));
  if (state.view === "quarantine") return c.replaceChildren(icon("shield"), crumb("Quarantine", null, true));
  if (state.view === "search") return c.replaceChildren(crumb("Workspace", () => go({ folder: "" }), false, ""), sep(), crumb(`Search: “${state.q}”`, null, true));
  const parts = state.folder ? state.folder.split("/") : [];
  const nodes = [crumb("Workspace", () => go({ folder: "" }), !parts.length, "")];
  let acc = "";
  parts.forEach((part, i) => {
    acc = acc ? `${acc}/${part}` : part;
    const target = acc;
    if (part === "projects" && i === 0) return;
    nodes.push(sep(), crumb(i === 0 || (parts[0] === "projects" && i === 1) ? labelOf(target) : part, () => go({ folder: target }), i === parts.length - 1, target));
    if (!rulesCache.has(target)) loadRules(target); // their right-click menus need the folder rules
  });
  c.replaceChildren(...nodes);
}

async function renderHead() {
  const head = $("#view-head");
  head.replaceChildren();
  if (state.view === "recycle") {
    const empty = el("button", { title: "Delete everything in the bin for good (asks first)", type: "button", class: "btn btn-sm text-bad" }, icon("trash"), "Empty recycle bin");
    empty.addEventListener("click", emptyRecycle);
    head.append(el("p", { class: "text-xs text-ink-muted flex-1", text: `Deleted files are kept for ${RECYCLE_DAYS} days and can be restored. Deleting permanently needs your password and typing CONFIRM.` }), empty);
    return;
  }
  if (state.view === "quarantine") {
    head.append(el("p", { class: "text-xs text-ink-muted", text: "Files the virus scanner flagged (and files moved out of the workspace by the file check). Infected uploads were never saved - only a record is kept." }));
    return;
  }
  if (state.view !== "folder" || !state.folder) return;
  try {
    const res = await api.get(`/api/files/folders${qs({ folder: state.folder })}`);
    if (res.rules) rulesCache.set(res.folder, res.rules);
    if (state.view !== "folder" || res.folder !== state.folder) return;
    head.replaceChildren(...res.subfolders.map((s) => {
      if (s.rules) rulesCache.set(s.path, s.rules);
      const chip = el("button", { type: "button", class: "chip", dataset: { folder: s.path, count: String(s.count) }, title: `${s.path}/` },
        icon("folder", "size-3.5"), el("span", { text: s.name }), el("span", { class: "text-ink-faint", text: s.count ? String(s.count) : "empty" }));
      chip.addEventListener("click", () => go({ folder: s.path }));
      return chip;
    }));
  } catch { /* no sub-folders */ }
}

/* ------------------------------------------------------------ lists */
function onFileClick(e, f) {
  if (e.ctrlKey || e.metaKey) { e.preventDefault(); toggleSelect(f.id); state.anchor = f.id; return; }
  if (e.shiftKey && state.anchor !== null) { e.preventDefault(); selectRange(state.anchor, f.id); return; }
  if (state.selected.size && lastPointer !== "mouse") { toggleSelect(f.id); return; } // touch: tapping extends the selection
  if (state.selected.size) clearSelection();
  state.anchor = f.id;
  openPreview(f.id);
}

function card(f) {
  fileCache.set(f.id, f);
  const node = el("button", { title: `Open ${f.name}`, type: "button", class: "group card card-hover text-left overflow-hidden flex flex-col min-w-0", dataset: { id: f.id } },
    el("div", { class: "relative aspect-[4/3] bg-surface-2 overflow-hidden" },
      thumbImg(f, 320, `size-full ${f.kind === "image" ? "object-cover" : "object-cover object-top"}`),
      f.scan_status !== "clean" ? el("span", { class: "absolute top-1.5 right-1.5" }, scanBadge(f.scan_status)) : null,
      f.version_count > 1 ? el("span", { class: "absolute bottom-1.5 right-1.5 badge bg-black/60 text-white", text: `v${f.version_count}` }) : null,
      el("span", { class: "sel-mark absolute top-1.5 left-1.5 hidden size-5 rounded-full bg-brand-500 text-white grid place-items-center shadow", "aria-hidden": "true" }, icon("check", "size-3.5"))),
    el("div", { class: "p-2.5 min-w-0" },
      el("div", { class: "truncate text-[13px] font-medium text-ink", text: f.name, title: f.path }),
      el("div", { class: "truncate text-[11px] text-ink-faint", text: `${fmtBytes(f.size)} · ${timeAgo(f.updated_at)}` })));
  node.addEventListener("click", (e) => onFileClick(e, f));
  paintNode(node);
  return node;
}

function row(f, extra = null) {
  fileCache.set(f.id, f);
  const node = el("button", { title: `Open ${f.name}`, type: "button", class: "w-full flex items-center gap-3 rounded-xl px-2.5 py-2 text-left hover:bg-surface-2 transition min-w-0", dataset: { id: f.id } },
    thumbImg(f, 160, "size-10 shrink-0 rounded-lg object-cover border border-line bg-surface-2"),
    el("div", { class: "min-w-0 flex-1" },
      el("div", { class: "truncate text-[13.5px] font-medium text-ink", text: f.name }),
      el("div", { class: "truncate text-[11.5px] text-ink-faint font-mono", text: f.path }),
      extra),
    el("span", { class: "hidden sm:block w-20 shrink-0 text-right text-xs text-ink-muted tabular-nums", text: fmtBytes(f.size) }),
    el("span", { class: "hidden md:block w-24 shrink-0 text-right text-xs text-ink-faint", text: timeAgo(f.updated_at) }));
  node.addEventListener("click", (e) => onFileClick(e, f));
  paintNode(node);
  return node;
}

function recycleItem(f) {
  fileCache.set(f.id, f);
  const restore = el("button", { title: "Put the file back where it was", type: "button", class: "btn btn-sm" }, "Restore");
  const purge = el("button", { title: "Delete this file for good. It cannot be restored", type: "button", class: "btn-ghost btn-xs text-bad" }, "Delete permanently");
  restore.addEventListener("click", () => restoreFromBin(f));
  purge.addEventListener("click", () => purgeFile(f));
  return el("div", { class: "flex flex-wrap items-center gap-3 rounded-xl border border-line bg-surface-1/60 px-3 py-2.5 animate-fade" },
    el("span", { class: "text-ink-faint" }, icon(f.category, "size-5")),
    el("div", { class: "min-w-0 flex-1" },
      el("div", { class: "truncate text-[13.5px] font-medium", text: f.name }),
      el("div", { class: "truncate text-[11.5px] text-ink-faint", text: `from ${f.original_path || "?"} · deleted ${timeAgo(f.deleted_at)} · ${fmtBytes(f.size)}` })),
    f.lost ? el("span", { class: "badge badge-warn", title: "The file was gone from disk; it can only come back from its saved versions", text: "content lost" }) : null,
    restore, purge);
}

async function deleteQuarantine(f) {
  const what = f.kept_copy ? "this record and the encrypted copy kept in data/quarantine" : "this record";
  if (!(await confirmDialog(`Delete “${f.name}” from quarantine?`, `This deletes ${what}. It cannot be undone.`, { danger: true, okLabel: "Delete" }))) return;
  try { await api.del(`/api/files/quarantine/${f.id}`); toast("Quarantine record deleted", { level: "success" }); } catch (e) { fail(e); }
}

function quarantineItem(f) {
  fileCache.set(f.id, f);
  const del = el("button", { title: "Remove this entry from the list. The file itself was never kept", type: "button", class: "btn-ghost btn-xs text-bad" }, "Delete record");
  del.addEventListener("click", () => deleteQuarantine(f));
  return el("div", { class: "flex flex-wrap items-center gap-3 rounded-xl border border-bad/25 bg-bad/5 px-3 py-2.5 animate-fade" },
    el("span", { class: "text-bad" }, icon("shield", "size-5")),
    el("div", { class: "min-w-0 flex-1" },
      el("div", { class: "truncate text-[13.5px] font-medium", text: f.name }),
      el("div", { class: "truncate text-[11.5px] text-ink-faint", text: `${f.signature ? `detected: ${f.signature}` : f.reason || "moved out of the workspace"} · ${f.source || ""} · ${timeAgo(f.deleted_at || f.created_at)} · ${fmtBytes(f.size)}` })),
    f.kept_copy ? el("span", { class: "badge", title: "An encrypted (harmless) copy is kept", text: "copy kept" }) : null, del);
}

function mountList() {
  list?.destroy();
  const special = state.view === "recycle" || state.view === "quarantine";
  const grid = !special && state.layout === "grid";
  listEl.className = grid ? "p-4 grid gap-3 grid-cols-[repeat(auto-fill,minmax(150px,1fr))]" : "p-2 sm:p-3 flex flex-col gap-1";
  const url = state.view === "recycle" ? "/api/files/recycle" : state.view === "quarantine" ? "/api/files/quarantine" : "/api/files";
  const params = special ? {} : { folder: state.folder, sort: state.sort, order: state.sort === "name" ? "asc" : "desc" };
  const render = state.view === "recycle" ? recycleItem : state.view === "quarantine" ? quarantineItem : grid ? card : (f) => row(f);
  const empty = state.view === "recycle" ? "The recycle bin is empty." : state.view === "quarantine" ? "Nothing in quarantine - no infected file was found."
    : state.folder ? "No files here yet - drop files or folders to upload, or right-click for New." : "No files yet - upload files or folders, or let Elvin create some.";
  list = liveList({ container: listEl, url, render, entity: "file", params, limit: 48, empty, onLoaded: () => paintMarks() });
  listEl.querySelectorAll(":scope > :not(.contents)").forEach((n) => n.classList.add("col-span-full"));
}

async function runSearch() {
  list?.destroy();
  list = null;
  listEl.className = "p-2 sm:p-3 flex flex-col gap-1.5";
  listEl.replaceChildren(...[1, 2, 3].map(() => el("div", { class: "skeleton h-14 m-1" })));
  const q = state.q;
  try {
    const res = await api.get(`/api/files/search${qs({ q, limit: 30 })}`);
    if (state.view !== "search" || state.q !== q) return;
    if (!res.items.length) return listEl.replaceChildren(el("div", { class: "empty", text: `No files match “${q}”.` }));
    listEl.replaceChildren(el("p", { class: "px-2 pb-1 text-xs text-ink-faint", text: `${res.items.length} result(s) - ranked by meaning (content) and name.` }),
      ...res.items.map((f) => row(f, el("div", { class: "mt-0.5 flex items-start gap-1.5" },
        el("span", { class: `badge ${f.match.includes("content") ? "badge-brand" : ""}`, text: f.match }),
        f.snippet ? el("span", { class: "line-clamp-2 text-[12px] text-ink-muted", text: f.snippet }) : null))));
  } catch (e) {
    listEl.replaceChildren(el("div", { class: "alert alert-error m-3", text: `Search failed: ${e.message}` }));
  }
}

/* ------------------------------------------------------------ selection (Ctrl/Shift+click, Select all, touch) */
const selBar = el("div", { id: "selection-bar", class: "hidden mx-4 mt-3 flex flex-wrap items-center gap-1.5 rounded-xl border border-brand-500/40 bg-brand-500/10 px-3 py-2 text-sm", role: "toolbar", "aria-label": "Selected files" });
$("#upload-panel").before(selBar);

function selectedFiles() { return [...state.selected].map((id) => fileCache.get(id)).filter(Boolean); }
function visibleIds() { return [...listEl.querySelectorAll("[data-id]")].map((n) => Number(n.dataset.id)); }

function paintNode(node) {
  const id = Number(node.dataset.id);
  const on = state.selected.has(id);
  node.classList.toggle("ring-2", on);
  node.classList.toggle("ring-brand-500", on);
  node.setAttribute("aria-pressed", String(on));
  node.querySelector(".sel-mark")?.classList.toggle("hidden", !on);
  node.classList.toggle("opacity-50", clip?.mode === "cut" && clip.files.some((f) => f.id === id));
}

function paintMarks() {
  listEl.querySelectorAll("[data-id]").forEach(paintNode);
  renderSelectionBar();
}

function toggleSelect(id, on = !state.selected.has(id)) {
  if (on) state.selected.add(id); else state.selected.delete(id);
  paintMarks();
}

function selectRange(from, to) {
  const ids = visibleIds();
  const a = ids.indexOf(from);
  const b = ids.indexOf(to);
  if (a < 0 || b < 0) { toggleSelect(to, true); return; }
  ids.slice(Math.min(a, b), Math.max(a, b) + 1).forEach((id) => state.selected.add(id));
  paintMarks();
}

function selectAll() {
  const ids = visibleIds();
  if (!ids.length) { toast("Nothing to select here.", { level: "info", timeout: 1800 }); return; }
  ids.forEach((id) => state.selected.add(id));
  paintMarks();
  toast(`${plural(ids.length, "file")} selected${list && listEl.querySelector(".btn:not(.hidden)") ? " (the loaded ones - scroll for more)" : ""}.`, { level: "info", timeout: 2200 });
}

function clearSelection() {
  if (!state.selected.size) return;
  state.selected.clear();
  paintMarks();
}

function renderSelectionBar() {
  const n = state.selected.size;
  selBar.classList.toggle("hidden", !n);
  if (!n) { selBar.replaceChildren(); return; }
  const btn = (label, fn, cls = "btn-ghost btn-xs") => {
    const b = el("button", { type: "button", class: cls, text: label });
    b.addEventListener("click", fn);
    return b;
  };
  selBar.replaceChildren(el("span", { class: "font-medium mr-1", text: `${n} selected` }),
    btn("Cut", () => setClip("cut", selectedFiles())), btn("Copy", () => setClip("copy", selectedFiles())),
    btn("Move to…", () => moveFiles(selectedFiles())), btn("Ask Elvin", () => askAbout(selectedFiles())),
    btn("Delete", () => deleteFiles(selectedFiles()), "btn-ghost btn-xs text-bad"), btn("Clear", clearSelection, "btn-ghost btn-xs ml-auto"));
}

/* ------------------------------------------------------------ preview panel */
function closePreview() {
  if (state.editing) { toast("Save or cancel your edit first.", { level: "warn" }); return; }
  state.openId = null;
  panel.classList.add("hidden");
  panel.classList.remove("flex");
  updateUrl(false);
}

async function openPreview(id, tab = "preview") {
  if (state.editing && state.openId !== id) { toast("Save or cancel your edit first.", { level: "warn" }); return; }
  state.openId = id;
  updateUrl(false);
  panel.classList.remove("hidden");
  panel.classList.add("flex");
  panel.replaceChildren(el("div", { class: "p-4 space-y-3" }, el("div", { class: "skeleton h-6 w-2/3" }), el("div", { class: "skeleton h-48" })));
  try {
    const f = await api.get(`/api/files/${id}`);
    if (state.openId !== id) return;
    renderPanel(f, tab);
  } catch (e) {
    panel.replaceChildren(el("div", { class: "p-4 space-y-3" }, el("div", { class: "alert alert-error", text: e.status === 404 ? "This file no longer exists." : e.message }), closeButton()));
  }
}

function closeButton() {
  const b = el("button", { title: "Close the preview (Esc)", type: "button", class: "btn-icon", "aria-label": "Close" }, icon("x", "size-5"));
  b.addEventListener("click", closePreview);
  return b;
}

function renderPanel(f, tab = "preview") {
  state.editing = false;
  const tabs = el("div", { class: "flex gap-1 border-b border-line px-3" });
  const body = el("div", { class: "flex-1 min-h-0 overflow-y-auto scrollbar-thin p-4" });
  const select = (name) => {
    tabs.querySelectorAll("button").forEach((b) => b.classList.toggle("border-brand-500", b.dataset.tab === name));
    tabs.querySelectorAll("button").forEach((b) => b.classList.toggle("text-ink", b.dataset.tab === name));
    body.replaceChildren(el("div", { class: "skeleton h-40" }));
    const render = name === "versions" ? versionsBody : name === "details" ? detailsBody : previewBody;
    render(f).then((node) => { if (state.openId === f.id) body.replaceChildren(node); }).catch((e) => body.replaceChildren(el("div", { class: "alert alert-error", text: e.message })));
  };
  for (const [name, label] of [["preview", "Preview"], ["versions", `Versions (${f.versions ?? f.version_count})`], ["details", "Details"]]) {
    const b = el("button", { title: { preview: "Look at the file", versions: "Earlier saves: compare, download or restore", details: "Size, type, dates and search index" }[name], type: "button", class: "px-3 py-2 text-[13px] text-ink-muted border-b-2 border-transparent -mb-px hover:text-ink", dataset: { tab: name }, text: label });
    b.addEventListener("click", () => select(name));
    tabs.append(b);
  }
  const actions = el("div", { class: "flex flex-wrap gap-1.5 px-4 pb-3" });
  if (f.deleted) {
    const r = el("button", { title: "Put the file back where it was", type: "button", class: "btn btn-sm" }, "Restore");
    r.addEventListener("click", () => restoreFromBin(f));
    actions.append(r);
  } else {
    if (officeKind(f)) actions.append(el("a", { title: "Edit this file in the office editor", class: "btn btn-sm btn-primary", href: `/office/${officeKind(f)}/${f.id}` }, icon("edit"), "Open in editor"));
    actions.append(el("a", { title: "Save a copy on this device", class: "btn btn-sm", href: f.download, download: f.name }, icon("download"), "Download"));
    const mk = (label, name, fn, cls = "btn-ghost btn-xs") => { const b = el("button", { type: "button", class: cls }, icon(name, "size-3.5"), label); b.addEventListener("click", () => fn(f)); return b; };
    actions.append(mk("Rename", "edit", renameFile), mk("Move", "move", moveFile), mk("Delete", "trash", deleteFile, "btn-ghost btn-xs text-bad"));
  }
  panel.replaceChildren(
    el("div", { class: "flex items-start gap-3 p-4 pb-2" },
      el("span", { class: "mt-1 text-brand-400" }, icon(f.category, "size-5")),
      el("div", { class: "min-w-0 flex-1" },
        el("h2", { class: "font-semibold text-[15px] break-words", text: f.name }),
        el("div", { class: "text-[11.5px] text-ink-faint font-mono break-all", text: f.deleted ? `recycle bin · from ${f.original_path || "?"}` : f.path }),
        el("div", { class: "mt-1.5 flex flex-wrap gap-1" }, el("span", { class: "badge", text: f.category }), scanBadge(f.scan_status),
          el("span", { class: "badge", text: fmtBytes(f.size) }), f.indexed ? el("span", { class: "badge badge-brand", title: "Indexed for semantic search", text: "searchable" }) : null)),
      closeButton()),
    actions, tabs, body);
  select(tab);
}

async function previewBody(f) {
  const box = el("div", { class: "space-y-3" });
  if (f.deleted) {
    box.append(el("p", { class: "text-sm text-ink-muted", text: "This file is in the recycle bin. Restore it to preview it." }));
    return box;
  }
  if (f.kind === "image") {
    box.append(el("div", { class: "rounded-xl border border-line bg-surface-2 p-2" }, el("img", { src: f.preview, alt: f.name, class: "mx-auto max-h-[60vh] rounded-lg" })));
    return box;
  }
  if (f.kind === "audio") {
    box.append(thumbImg(f, 320, "mx-auto max-h-40 rounded-xl"), el("audio", { controls: true, src: f.preview, preload: "metadata", class: "w-full" }));
    return box;
  }
  if (f.kind === "video") {
    box.append(el("video", { controls: true, src: f.preview, preload: "metadata", class: "w-full max-h-[55vh] rounded-xl bg-black" }),
      el("p", { class: "text-[11.5px] text-ink-faint", text: "If the video does not play, your browser does not support this format - download it instead." }));
    return box;
  }
  if (f.kind !== "text") box.append(el("img", { src: thumbUrl(f, 640), alt: `Preview of ${f.name}`, class: "mx-auto max-h-[45vh] rounded-xl border border-line" }));
  const t = await api.get(`/api/files/${f.id}/text`);
  if (t.missing) { box.append(el("div", { class: "alert alert-warn", text: "The file is missing on disk - run the file check." })); return box; }
  if (t.archive) {
    const a = t.archive;
    box.append(el("p", { class: "text-xs text-ink-muted", text: `${a.count} entries · ${fmtBytes(a.total)} unpacked${a.truncated ? " · first 300 shown" : ""}. Archives are never unpacked automatically.` }),
      a.unsafe ? el("div", { class: "alert alert-warn text-xs", text: "Some entries have unsafe paths (absolute or with ..) - a classic “zip slip” trick. Unpack with care." }) : null,
      el("ul", { class: "text-[12px] font-mono divide-y divide-line rounded-xl border border-line max-h-[45vh] overflow-y-auto" },
        a.entries.map((x) => el("li", { class: `flex gap-2 px-2.5 py-1 ${x.unsafe ? "text-bad" : ""}` }, el("span", { class: "truncate flex-1", text: x.name }), el("span", { class: "text-ink-faint shrink-0", text: x.dir ? "folder" : fmtBytes(x.size) })))));
    return box;
  }
  if (t.text === null || t.text === undefined) {
    box.append(el("p", { class: "text-sm text-ink-muted", text: t.binary ? "Binary content - no text preview." : "No preview for this file type - download it to open it." }));
    return box;
  }
  const pre = el("pre", { class: "rounded-xl bg-surface-2 border border-line p-3 text-[12.5px] leading-relaxed whitespace-pre-wrap break-words max-h-[60vh] overflow-auto font-mono", text: t.text || "(empty)" });
  const bar = el("div", { class: "flex flex-wrap items-center gap-2" },
    el("span", { class: "text-[11.5px] text-ink-faint flex-1", text: t.extracted ? "Text extracted from the document (formatting not shown)." : `${t.language ? t.language.toUpperCase() : "Text"}${t.truncated ? " · truncated preview" : ""}` }));
  if (t.editable) {
    const edit = el("button", { title: "Change the text of this file here", type: "button", class: "btn btn-sm" }, icon("edit", "size-3.5"), "Edit");
    edit.addEventListener("click", () => box.replaceChildren(editor(f, t)));
    bar.append(edit);
  }
  box.append(bar, pre);
  return box;
}

function editor(f, t) {
  state.editing = true;
  const ta = el("textarea", { title: "The text of the file", class: "input font-mono text-[12.5px] leading-relaxed min-h-[50vh]", spellcheck: "false", "aria-label": "File content" });
  ta.value = t.text;
  const note = el("input", { title: "A short note that helps you find this version again", class: "input h-9 text-xs", placeholder: "What changed? (optional note for this version)", maxlength: "300" });
  const save = el("button", { title: "Save the text. The version before it is kept", type: "button", class: "btn btn-primary btn-sm" }, "Save as new version");
  const cancel = el("button", { title: "Stop editing and throw the changes away", type: "button", class: "btn-ghost btn-xs" }, "Cancel");
  cancel.addEventListener("click", () => { state.editing = false; renderPanel(f, "preview"); });
  save.addEventListener("click", async () => {
    save.disabled = true;
    try {
      const updated = await api.put(`/api/files/${f.id}/text`, { content: ta.value, base_sha256: t.sha256, note: note.value });
      state.editing = false;
      toast(`Saved - version ${updated.version_count}`, { level: "success" });
      openPreview(f.id);
    } catch (e) { fail(e, "Not saved"); save.disabled = false; }
  });
  ta.addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.key === "s") { e.preventDefault(); save.click(); } });
  return el("div", { class: "space-y-2" }, ta, note, el("div", { class: "flex justify-end gap-2" }, cancel, save),
    el("p", { class: "text-[11px] text-ink-faint", text: "Saving creates a new version; older versions stay restorable. Ctrl+S saves." }));
}

async function versionsBody(f) {
  const wrap = el("ol", { class: "relative space-y-3 border-l border-line pl-4 ml-1.5" });
  const more = el("button", { title: "Show versions saved earlier", type: "button", class: "btn btn-sm mx-auto hidden" }, "Load older versions");
  let next = 0;
  async function load() {
    const page = await api.get(`/api/files/${f.id}/versions${qs({ offset: next, limit: 20 })}`);
    page.items.forEach((v) => wrap.append(versionItem(f, v)));
    next = page.next_offset;
    more.classList.toggle("hidden", next === null);
  }
  more.addEventListener("click", () => load().catch(fail));
  await load();
  return el("div", { class: "space-y-3" },
    el("p", { class: "text-[11.5px] text-ink-faint", text: "Every save is a version (with timestamp). Restoring saves that content again as the newest version." }),
    wrap.childElementCount ? wrap : el("div", { class: "empty py-8", text: "No versions yet." }), more);
}

function versionItem(f, v) {
  const when = new Date(v.created_at);
  const buttons = el("div", { class: "mt-1.5 flex flex-wrap gap-1" });
  if (v.has_content && !v.current && f.kind === "text") {
    const d = el("button", { title: "Show which lines differ from the file as it is now", type: "button", class: "btn-ghost btn-xs" }, "Compare with current");
    d.addEventListener("click", () => showDiff(f, v));
    buttons.append(d);
  }
  if (v.has_content) buttons.append(el("a", { title: "Download the file as it was in this version", class: "btn-ghost btn-xs", href: `/api/files/${f.id}/versions/${v.version_no}/download` }, "Download"));
  if (v.has_content && !v.current && !f.deleted) {
    const r = el("button", { title: "Make this version the current one. Nothing is lost", type: "button", class: "btn-ghost btn-xs text-brand-400" }, "Restore");
    r.addEventListener("click", () => restoreVersion(f, v));
    buttons.append(r);
  }
  return el("li", { class: "relative animate-fade" },
    el("span", { class: `absolute -left-[21.5px] top-1.5 size-2.5 rounded-full ring-4 ring-surface-1 ${v.current ? "bg-brand-500" : "bg-surface-3"}` }),
    el("div", { class: "flex flex-wrap items-center gap-1.5" },
      el("span", { class: "text-[13px] font-medium", text: `Version ${v.version_no}` }),
      v.current ? el("span", { class: "badge badge-brand", text: "current" }) : null,
      el("span", { class: `badge ${v.author === "ai" ? "badge-warn" : ""}`, text: v.author === "ai" ? "Elvin (AI)" : v.author }),
      el("span", { class: "text-[11px] text-ink-faint", title: when.toLocaleString(), text: `${when.toLocaleString()} · ${timeAgo(v.created_at)}` })),
    el("div", { class: "text-[12px] text-ink-muted", text: `${v.note || "-"} · ${fmtBytes(v.size)}${v.has_content ? "" : " · no copy kept (too large)"}` }),
    buttons);
}

async function showDiff(f, v) {
  try {
    const d = await api.get(`/api/files/${f.id}/versions/${v.version_no}/diff`);
    const pre = el("pre", { class: "rounded-xl bg-[#0b0d14] text-[#dfe3f0] p-3 text-[12px] leading-relaxed overflow-auto max-h-[60vh] font-mono" });
    if (d.binary || !d.diff) pre.textContent = d.changed ? "The contents differ (binary file - no line diff)." : "No differences.";
    else d.diff.split("\n").forEach((line) => pre.append(el("span", { class: line.startsWith("+") && !line.startsWith("+++") ? "text-[#7ee2a8]" : line.startsWith("-") && !line.startsWith("---") ? "text-[#ff7b7b]" : line.startsWith("@@") ? "text-[#8be9fd]" : "" , text: `${line}\n` })));
    await dialog({ title: `Version ${v.version_no} → current`, body: el("div", {}, pre, d.truncated ? el("p", { class: "mt-2 text-xs", text: "Long diff - truncated." }) : null), wide: true,
      actions: [{ label: "Close", value: true, kind: "primary" }] });
  } catch (e) { fail(e); }
}

async function restoreVersion(f, v) {
  if (!(await confirmDialog(`Restore version ${v.version_no}?`, `“${f.name}” gets the content of version ${v.version_no} (from ${new Date(v.created_at).toLocaleString()}). The current content stays in the history, so you can switch back.`, { okLabel: "Restore" }))) return;
  try {
    const updated = await api.post(`/api/files/${f.id}/versions/${v.version_no}/restore`, {});
    toast(`Restored - now version ${updated.version_count}`, { level: "success" });
    openPreview(f.id, "versions");
  } catch (e) { fail(e, "Not restored"); }
}

async function detailsBody(f) {
  const rows = [["Path", f.deleted ? f.original_path : f.path], ["Folder", f.folder], ["Type", `${f.category} · ${f.mime}`], ["Size", `${fmtBytes(f.size)} (${f.size.toLocaleString()} bytes)`],
    ["SHA-256", f.sha256], ["Added", f.created_at ? new Date(f.created_at).toLocaleString() : "-"], ["Changed", f.updated_at ? new Date(f.updated_at).toLocaleString() : "-"],
    ["Origin", f.origin], ["Virus scan", f.scan_status], ["Search index", f.indexed ? "indexed" : "pending"], ["Uploaded as", f.rel_path || "-"]];
  const dl = el("dl", { class: "grid grid-cols-[7rem_1fr] gap-x-3 gap-y-1.5 text-[12.5px]" },
    rows.flatMap(([k, v]) => [el("dt", { class: "text-ink-faint", text: k }), el("dd", { class: "break-all font-mono text-ink-muted", text: String(v ?? "-") })]));
  const box = el("div", { class: "space-y-4" }, dl);
  if (!f.deleted) {
    const re = el("button", { title: "Read the file again, so the search finds its content", type: "button", class: "btn btn-sm" }, "Re-index for search");
    re.addEventListener("click", async () => { try { await api.post(`/api/files/${f.id}/reindex`, {}); toast("Queued for indexing", { level: "info" }); } catch (e) { fail(e); } });
    box.append(re);
  }
  return box;
}

/* ------------------------------------------------------------ file actions */
async function renameFile(f) {
  const office = officeKind(f);
  if (office) { // office files: the title inside and the file name stay the same
    const stem = f.name.replace(/\.[^.]+$/, "");
    const title = await promptDialog(`Rename ${OFFICE_LABEL[office]}`, { label: "Title", value: stem, okLabel: "Rename" });
    if (!title || title === stem) return;
    try {
      await api.patch(`/api/office/files/${f.id}`, { title });
      toast(`Renamed to “${title}”`, { level: "success" });
      if (state.openId === f.id) openPreview(f.id);
    } catch (e) { fail(e, "Not renamed"); }
    return;
  }
  const name = await promptDialog("Rename file", { label: "New name", value: f.name, okLabel: "Rename",
    message: "Keep the extension - the content must still match it. A different file type moves the file into its own folder." });
  if (!name || name === f.name) return;
  try {
    const updated = await api.patch(`/api/files/${f.id}`, { name });
    toast(`Renamed to ${updated.name}`, { level: "success" });
    if (state.openId === f.id) openPreview(f.id);
  } catch (e) { fail(e, "Not renamed"); }
}

async function moveTargets(files) {
  const cats = [...new Set(files.map((f) => categoryFolder(f.category)))];
  const options = [];
  if (cats.length === 1) {
    const cat = cats[0];
    options.push({ value: cat, label: `${labelOf(cat)} (${cat}/)` });
    try {
      const subs = await api.get(`/api/files/folders${qs({ folder: cat })}`);
      subs.subfolders.forEach((s) => options.push({ value: s.path, label: `${s.path}/` }));
    } catch { /* none */ }
  }
  (state.tree?.projects || []).forEach((p) => options.push({ value: p.path, label: `Project: ${p.name}` }));
  options.push({ value: "downloads", label: "Downloads (downloads/)" });
  return { cats, options };
}

async function moveFile(f) { return moveFiles([f]); }

async function moveFiles(files) {
  if (!files.length) return;
  const one = files.length === 1 ? files[0] : null;
  const { cats, options } = await moveTargets(files);
  const here = one ? one.folder : null;
  if (here && !options.some((o) => o.value === here)) options.unshift({ value: here, label: `${here}/` });
  const select = el("select", { title: "Folders that take this kind of file", class: "input mt-1" }, options.map((o) => el("option", { value: o.value, text: o.value === here ? `${o.label} - current folder` : o.label })));
  if (here) select.value = here;
  const sub = el("input", { title: "Put the files into a new folder of this name", class: "input mt-2", placeholder: "Optional new sub-folder, e.g. holiday-2026", maxlength: "80" });
  const rule = cats.length === 1 ? `A ${cats[0]} file can live in ${cats[0]}/ (and its sub-folders), a project folder or downloads/.`
    : "These files are of different types: they can go together into a project folder or downloads/.";
  const body = el("div", { class: "space-y-1" }, el("label", { class: "label", text: "Move to" }), select, sub, el("p", { class: "text-[11.5px] text-ink-faint pt-1", text: rule }));
  const ok = await dialog({ title: one ? `Move “${one.name}”` : `Move ${plural(files.length, "file")}`, body, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Move", value: true, kind: "primary" }] });
  if (ok !== true) return;
  const folder = sub.value.trim() ? `${select.value}/${sub.value.trim().replace(/^\/+|\/+$/g, "")}` : select.value;
  let moved = 0;
  const problems = [];
  for (const f of files) {
    if (folder === f.folder) continue;
    try {
      await api.patch(`/api/files/${f.id}`, { folder });
      moved += 1;
      if (state.openId === f.id) openPreview(f.id);
    } catch (e) { problems.push(`${f.name}: ${e.message}`); }
  }
  if (problems.length) toast(problems.slice(0, 3).join(" · "), { level: moved ? "warn" : "error", title: `${plural(moved, "file")} moved` });
  else if (moved) toast(`Moved to ${folder}/`, { level: "success" });
  else toast("Already in that folder.", { level: "info" });
  clearSelection();
}

async function deleteFile(f) { return deleteFiles([f]); }

async function deleteFiles(files) {
  if (!files.length) return;
  const one = files.length === 1 ? files[0] : null;
  const title = one ? `Delete “${one.name}”?` : `Delete ${plural(files.length, "file")}?`;
  if (!(await confirmDialog(title, `${one ? "It goes" : "They go"} to the recycle bin on every device and can be restored for ${RECYCLE_DAYS} days.`, { danger: true, okLabel: "Move to recycle bin" }))) return;
  const done = [];
  const problems = [];
  for (const f of files) {
    try {
      await api.del(`/api/files/${f.id}`);
      done.push(f);
      if (state.openId === f.id) { state.editing = false; closePreview(); }
    } catch (e) { problems.push(`${f.name}: ${e.message}`); }
  }
  files.forEach((f) => state.selected.delete(f.id));
  paintMarks();
  if (problems.length) toast(problems.slice(0, 3).join(" · "), { level: "error", title: "Not deleted" });
  if (done.length) {
    toast(one ? `“${one.name}” moved to the recycle bin` : `${plural(done.length, "file")} moved to the recycle bin`,
      { level: "success", action: { label: "Undo", run: () => done.forEach((f) => restoreFromBin(f)) } });
  }
}

async function restoreFromBin(f) {
  try {
    const restored = await api.post(`/api/files/${f.id}/restore`, {});
    toast(`Restored to ${restored.path}`, { level: "success", action: { label: "Open", run: () => openPreview(restored.id) } });
  } catch (e) { fail(e, "Not restored"); }
}

async function purgeFile(f) {
  try {
    const res = await api.post(`/api/files/${f.id}/purge`, {});
    toast("Confirm the permanent deletion in the dialog (password + CONFIRM).", { level: "info" });
    showApproval(res.approval);
  } catch (e) { fail(e); }
}

async function emptyRecycle() {
  try {
    const res = await api.post("/api/files/recycle/empty", {});
    showApproval(res.approval);
  } catch (e) { fail(e); }
}

/** A copy of a file in ``folder`` (office files keep their title + "(copy)" through the office API). */
function copyInto(f, folder) {
  return officeKind(f) ? api.post(`/api/office/files/${f.id}/duplicate`, { folder }) : api.post(`/api/files/${f.id}/duplicate`, { folder });
}

async function duplicateFile(f) {
  try {
    const copy = await copyInto(f, f.folder);
    toast(`Copied as ${copy.name || copy.title}`, { level: "success", action: { label: "Open", run: () => (copy.url ? (location.href = copy.url) : openPreview(copy.id)) } });
  } catch (e) { fail(e, "Not copied"); }
}

const fileLink = (f) => `${location.origin}/files?${new URLSearchParams({ folder: f.folder, open: String(f.id) })}`;

function askAbout(files) {
  if (!files.length) return;
  const one = files.length === 1 ? files[0] : null;
  const projects = [...new Set(files.map((f) => f.project_id).filter(Boolean))];
  return askElvin({
    title: one ? `About ${one.name}` : `About ${plural(files.length, "file")}`,
    question: one ? "What is in this file? Summarise the important points." : "What are these files about? Summarise each one and how they relate.",
    context: `Attached (the chat may read ${one ? "it" : "them"}): ${files.slice(0, 20).map((f) => f.path).join(", ")}${files.length > 20 ? " - only the first 20 are attached." : ""}`,
    attachments: files.slice(0, 20).map((f) => f.id), projectId: projects.length === 1 ? projects[0] : null,
  }).catch((e) => fail(e, "Could not start the chat"));
}

/* ------------------------------------------------------------ clipboard: cut / copy / paste */
function keepClip() {
  try { if (clip) sessionStorage.setItem("files.clip", JSON.stringify(clip)); else sessionStorage.removeItem("files.clip"); } catch { /* storage off */ }
}

function setClip(mode, files) {
  if (!files.length) return;
  clip = { mode, files: files.map((f) => ({ id: f.id, name: f.name, category: f.category, folder: f.folder, kind: f.kind, project_id: f.project_id })) };
  keepClip();
  paintMarks();
  toast(`${plural(files.length, "file")} ${mode === "cut" ? "cut" : "copied"} - open a folder and choose Paste (Ctrl+V or right-click).`, { level: "info", timeout: 2600 });
}

function pasteItem(folder, rules) {
  const base = { label: "Paste", icon: "paste", hint: "Ctrl+V" };
  if (!clip?.files.length) return { ...base, disabled: true, reason: "Cut or copy files first (right-click a file)." };
  if (!rules) return { ...base, disabled: true, reason: "Files cannot be pasted here." };
  const n = clip.files.length;
  const ok = clip.files.filter((f) => accepts(rules, f));
  if (!ok.length) return { ...base, disabled: true, reason: `${labelOf(folder)} only holds ${(rules.accepts || []).join(", ")} files.` };
  const label = `Paste ${plural(n, "file")}${clip.mode === "cut" ? " (move)" : ""}`;
  return { ...base, label, action: () => paste(folder) };
}

async function paste(folder) {
  if (!clip?.files.length) return;
  const rules = rulesFor(folder) || await loadRules(folder);
  const { mode, files } = clip;
  let done = 0;
  const problems = [];
  for (const f of files) {
    const dest = folder || categoryFolder(f.category); // the root: every file into its category folder
    if (!accepts(rules, f)) { problems.push(`${f.name}: ${labelOf(folder)} only holds ${(rules?.accepts || []).join(", ")} files`); continue; }
    try {
      if (mode === "cut") {
        if (f.folder === dest) continue;
        await api.patch(`/api/files/${f.id}`, { folder: dest });
      } else await copyInto(f, dest);
      done += 1;
    } catch (e) { problems.push(`${f.name}: ${e.message}`); }
  }
  if (mode === "cut") clip = null; // a cut is pasted once
  keepClip();
  paintMarks();
  if (problems.length) toast(problems.slice(0, 3).join(" · "), { level: done ? "warn" : "error", title: `${plural(done, "file")} pasted` });
  else toast(`${plural(done, "file")} ${mode === "cut" ? "moved" : "copied"} to ${folder ? `${folder}/` : "their folders"}`, { level: "success" });
}

/* ------------------------------------------------------------ new files, folders, media */
function whereText(folder) {
  return folder ? `Saved in ${labelOf(folder)} (${folder}/).` : "Saved in its category folder.";
}

async function newOffice(kind, folder) {
  const label = OFFICE_LABEL[kind];
  const title = await promptDialog(`New ${label}`, { label: "Name", value: `Untitled ${label}`, okLabel: "Create and open", message: whereText(folder) });
  if (!title) return;
  try {
    const f = await api.post("/api/office/files", { kind, title, folder: folder || undefined });
    toast(`Created ${f.path}`, { level: "success" });
    location.href = f.url;
  } catch (e) { fail(e, "Not created"); }
}

async function newTextFile({ folder = null, ext = "txt" } = {}) {
  const hints = { md: "Markdown (.md) - documents keep text as Markdown; plain .txt files belong in Text.",
    txt: "The extension decides the folder: .txt → text/, .md → documents/, .py → code/…", py: "Any code extension: .py, .js, .html, .css, .json, .sql…" };
  const name = el("input", { title: "The name of the new file", class: "input", value: `untitled.${ext}`, maxlength: "150", "aria-label": "File name" });
  const content = el("textarea", { title: "The text of the new file", class: "input font-mono text-[12.5px] min-h-48 mt-2", placeholder: "Content (optional)", spellcheck: "false", "aria-label": "Content" });
  const where = folder !== null ? el("p", { class: "text-[11.5px] text-ink-faint mt-1", text: whereText(folder) }) : null;
  const ok = await dialog({ title: ext === "py" ? "New code file" : "New text file", body: el("div", {}, el("label", { class: "label", text: `Name - ${hints[ext] || hints.txt}` }), name, where, content),
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Create", value: true, kind: "primary" }] });
  if (ok !== true || !name.value.trim()) return;
  const target = folder !== null ? folder || undefined
    : state.view === "folder" && /^(projects\/|downloads|screenshots|voices|backgrounds)/.test(state.folder) ? state.folder : undefined;
  try {
    const f = await api.post("/api/files/new", { name: name.value.trim(), content: content.value, folder: target });
    toast(`Created ${f.path}`, { level: "success" });
    openPreview(f.id);
  } catch (e) { fail(e, "Not created"); }
}

async function newFolder(parent) {
  const name = await promptDialog("New folder", { label: "Name", value: "New folder", okLabel: "Create", message: `Inside ${labelOf(parent)} (${parent}/).` });
  if (!name) return;
  try {
    const r = await api.post("/api/files/folders", { parent, name });
    if (r.rules) rulesCache.set(r.path, r.rules);
    toast(`Folder ${r.path}/ created`, { level: "success", action: { label: "Open", run: () => go({ folder: r.path }) } });
    if (state.view === "folder" && state.folder === parent) renderHead();
  } catch (e) { fail(e, "Not created"); }
}

async function renameFolder(path) {
  const old = path.split("/").pop();
  const name = await promptDialog("Rename folder", { label: "New name", value: old, okLabel: "Rename", message: "Every file in it keeps its name, versions and links." });
  if (!name || name === old) return;
  try {
    const r = await api.post("/api/files/folders/rename", { folder: path, name });
    toast(`Renamed to ${r.path}/`, { level: "success" });
    if (state.view === "folder" && (state.folder === path || state.folder.startsWith(`${path}/`))) go({ folder: r.path + state.folder.slice(path.length) }, false);
    else renderHead();
  } catch (e) { fail(e, "Not renamed"); }
}

async function deleteFolder(path, count = null) {
  const message = count === 0 ? "The empty folder is removed."
    : `${count === null ? "Every file in it goes" : count === 1 ? "The file in it goes" : `The ${count} files in it go`} to the recycle bin on every device - each file can be restored for ${RECYCLE_DAYS} days, back into this folder.`;
  if (!(await confirmDialog(`Delete the folder “${path.split("/").pop()}”?`, message,
    { danger: true, okLabel: count === 0 ? "Delete folder" : "Move to recycle bin" }))) return;
  try {
    const r = await api.post("/api/files/folders/delete", { folder: path });
    toast(r.files ? `${plural(r.files, "file")} moved to the recycle bin` : "Folder deleted", { level: "success" });
    if (state.view === "folder" && (state.folder === path || state.folder.startsWith(`${path}/`))) go({ folder: path.split("/").slice(0, -1).join("/") });
    else renderHead();
  } catch (e) { fail(e, "Not deleted"); }
}

function pickUpload(folder, accept = "", whole = false) {
  uploadTarget = folder;
  const input = whole ? $("#folder-input") : $("#file-input");
  input.setAttribute("accept", accept);
  input.click();
}

function unavailable(kind) {
  const f = features?.[kind];
  if (!features) return "Checking whether FLUX / ACE-Step are available…";
  if (f?.available) return "";
  const why = String(f?.reason || (kind === "image" ? "FLUX is not installed" : "ACE-Step is not installed"));
  return `${why.charAt(0).toUpperCase()}${why.slice(1)}.`;
}

function generateItem(kind, folder) {
  const label = kind === "image" ? "Generate image…" : "Generate music…";
  const icon = kind === "image" ? "sparkles" : "music";
  const why = unavailable(kind);
  return why ? { label, icon, disabled: true, reason: why } : { label, icon, action: () => generate(kind, folder) };
}

async function generate(kind, folder) {
  const image = kind === "image";
  const limits = features?.limits || {};
  const prompt = el("textarea", { title: "Describe what should be made", class: "input min-h-24", maxlength: image ? "1500" : "1000", "aria-label": "Prompt",
    placeholder: image ? "a lighthouse on a cliff at dawn, watercolour" : "mellow lofi hip hop, rainy evening, soft piano, 80 bpm" });
  const extra = [];
  const aspect = el("select", { title: "The shape of the picture", class: "input", "aria-label": "Aspect" }, [["square", "Square"], ["landscape", "Landscape"], ["portrait", "Portrait"], ["slide", "Slide (16:9)"]].map(([v, l]) => el("option", { value: v, text: l })));
  const count = el("select", { title: "How many versions to make", class: "input", "aria-label": "How many" }, Array.from({ length: Math.max(1, limits.images_per_request || 4) }, (_, i) => el("option", { value: String(i + 1), text: String(i + 1) })));
  const seconds = el("select", { title: "How long the track is", class: "input", "aria-label": "Length" }, [30, 60, 90, 120, 180].filter((s) => s >= (limits.music_seconds_min || 10) && s <= (limits.music_seconds_max || 240)).map((s) => el("option", { value: String(s), text: `${s} s` })));
  seconds.value = "60";
  const instrumental = el("input", { title: "Music without singing", type: "checkbox", class: "accent-brand-500" });
  instrumental.checked = true;
  if (image) extra.push(el("div", { class: "grid grid-cols-2 gap-2" }, el("label", { class: "block" }, el("span", { class: "label", text: "Aspect" }), aspect), el("label", { class: "block" }, el("span", { class: "label", text: "Pictures" }), count)));
  else extra.push(el("div", { class: "grid grid-cols-2 gap-2 items-end" }, el("label", { class: "block" }, el("span", { class: "label", text: "Length" }), seconds),
    el("label", { class: "flex items-center gap-2 text-sm pb-2" }, instrumental, "Instrumental")));
  const home = image ? "images" : "music";
  const move = folder && folder !== home;
  const note = move ? `Saved in ${home}/ and the media library, then moved into ${folder}/ when it is ready (keep this page open).` : `Saved in ${home}/ and the media library.`;
  const body = el("div", { class: "space-y-3" }, el("label", { class: "label block", text: "Describe it" }), prompt, ...extra,
    el("p", { class: "text-[11.5px] text-ink-faint", text: `${note} AI-generated - review it before you share it.` }));
  const ok = await dialog({ title: image ? "Generate image (FLUX)" : "Generate music (ACE-Step)", body, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Generate", value: true, kind: "primary" }] });
  if (ok !== true) return;
  const text = prompt.value.trim();
  if (text.length < 3) { toast("Describe it in a few words.", { level: "warn" }); return; }
  const payload = image ? { prompt: text, aspect: aspect.value, count: Number(count.value) } : { prompt: text, duration: Number(seconds.value), instrumental: instrumental.checked };
  let res;
  try { res = await api.post(`/api/media/generate/${kind}`, payload); } catch (e) { fail(e, e.status === 503 ? "Not available" : "Could not start"); return; }
  toast(`Queued - the GPU is handed over automatically. ${image ? "The image" : "The track"} appears here when it is ready.`, { level: "info", action: { label: "Open Media", run: () => { location.href = mediaHref(); } } });
  if (!move) return;
  const out = await watchJob(res.job_id);
  if (out.status !== "succeeded") return;
  let moved = 0;
  for (const id of out.result?.file_ids || []) {
    try { await api.patch(`/api/files/${id}`, { folder }); moved += 1; } catch { /* e.g. a cover image cannot go into a music folder */ }
  }
  if (moved) toast(`${plural(moved, "file")} moved into ${folder}/`, { level: "success" });
}

/* ------------------------------------------------------------ right-click menus */
function newItems(folder, rules) {
  const kinds = new Set(rules?.new || []);
  const items = [];
  if (kinds.has("doc")) items.push({ label: "New document", icon: "doc", action: () => newOffice("doc", folder) });
  if (kinds.has("sheet")) items.push({ label: "New spreadsheet", icon: "sheet", action: () => newOffice("sheet", folder) });
  if (kinds.has("slides")) items.push({ label: "New presentation", icon: "slides", action: () => newOffice("slides", folder) });
  if (kinds.has("text")) items.push({ label: "New text file", icon: "text", action: () => newTextFile({ folder, ext: "txt" }) });
  else if (kinds.has("markdown")) items.push({ label: "New text file", icon: "text", action: () => newTextFile({ folder, ext: "md" }) });
  if (kinds.has("code")) items.push({ label: "New code file", icon: "code", action: () => newTextFile({ folder, ext: "py" }) });
  if (kinds.has("image") || kinds.has("music")) items.push("-");
  if (kinds.has("image")) items.push(generateItem("image", folder), { label: "Upload pictures…", icon: "image", action: () => pickUpload(folder, "image/*") });
  if (kinds.has("music")) items.push(generateItem("music", folder));
  return items;
}

/** "New ▸", "New folder", uploads and Paste for a folder ("" = the root). */
function folderActionItems(folder, rules, { here = true } = {}) {
  const items = [];
  const made = newItems(folder, rules);
  if (made.length) items.push({ label: "New", icon: "plus", items: made, id: "new" });
  if (rules?.new_folder) items.push({ label: "New folder…", icon: "folderPlus", action: () => newFolder(folder) });
  else if (rules?.why?.new_folder) items.push({ label: "New folder…", icon: "folderPlus", disabled: true, reason: rules.why.new_folder });
  items.push("-");
  if (rules && rules.upload === false) items.push({ label: here ? "Upload files…" : "Upload files here…", icon: "upload", disabled: true, reason: rules.why?.upload });
  else {
    items.push({ label: here ? "Upload files…" : "Upload files here…", icon: "upload", action: () => pickUpload(folder) },
      { label: here ? "Upload folder…" : "Upload a folder here…", icon: "folderUp", action: () => pickUpload(folder, "", true) });
  }
  items.push(pasteItem(folder, rules));
  return items;
}

function backgroundItems() {
  const refresh = { label: "Refresh", icon: "refresh", action: refreshAll };
  if (state.view === "recycle") return [{ label: "Empty recycle bin…", icon: "trash", danger: true, action: emptyRecycle }, "-", refresh];
  if (state.view === "quarantine") return [refresh];
  const view = [
    { label: "Sort by", icon: "sort", items: SORTS.map(([value, label]) => ({ label, checked: state.sort === value, action: () => setSort(value) })), disabled: state.view === "search", reason: "Search results are ranked by meaning." },
    { label: "View", icon: state.layout === "grid" ? "grid" : "list", items: [{ label: "Grid", checked: state.layout === "grid", action: () => setLayout("grid") }, { label: "List", checked: state.layout === "list", action: () => setLayout("list") }] },
    refresh,
    { label: "Select all", icon: "select", hint: "Ctrl+A", action: selectAll },
    state.selected.size ? { label: "Clear selection", icon: "x", hint: "Esc", action: clearSelection } : null,
  ];
  if (state.view === "search") return [{ label: "Clear search", icon: "x", action: () => go({ folder: "" }) }, "-", ...view];
  return [...folderActionItems(state.folder, rulesFor(state.folder)), "-", ...view];
}

function fileItems(f) {
  if (f.scan_status === "quarantined") return [{ label: "Delete record…", icon: "trash", danger: true, action: () => deleteQuarantine(f) }];
  if (f.deleted) {
    const from = (f.original_path || "").split("/").slice(0, -1).join("/");
    return [
      { label: "Restore", icon: "restore", action: () => restoreFromBin(f) },
      from ? { label: "Open the original folder", icon: "folder", action: () => go({ folder: from }) } : null,
      "-",
      { label: "Delete permanently…", icon: "trash", danger: true, action: () => purgeFile(f) },
    ];
  }
  if (state.selected.size > 1 && state.selected.has(f.id)) return selectionItems();
  const office = officeKind(f);
  const inline = ["image", "audio", "video", "text"].includes(f.kind);
  return [
    office ? { label: "Open in editor", icon: "edit", hint: "Enter", href: `/office/${office}/${f.id}` } : { label: "Open", icon: "eye", hint: "Enter", action: () => openPreview(f.id) },
    office ? { label: "Preview", icon: "eye", action: () => openPreview(f.id) } : inline ? { label: "Open in new tab", icon: "open", href: f.preview, newTab: true } : null,
    { label: "Download", icon: "download", action: () => download(f.download) },
    state.view === "search" ? { label: "Open its folder", icon: "folder", action: () => go({ folder: f.folder }) } : null,
    "-",
    { label: "Cut", icon: "cut", hint: "Ctrl+X", action: () => setClip("cut", [f]) },
    { label: "Copy", icon: "copy", hint: "Ctrl+C", action: () => setClip("copy", [f]) },
    { label: "Rename…", icon: "edit", hint: "F2", action: () => renameFile(f) },
    { label: "Move to…", icon: "move", action: () => moveFile(f) },
    { label: "Duplicate", icon: "duplicate", action: () => duplicateFile(f) },
    { label: "Copy link", icon: "link", action: () => copyText(fileLink(f), "Link") },
    "-",
    { label: "Versions / history", icon: "history", action: () => openPreview(f.id, "versions") },
    { label: "Ask Elvin about this file…", icon: "sparkles", action: () => askAbout([f]) },
    { label: state.selected.has(f.id) ? "Deselect" : "Select", icon: "select", action: () => { toggleSelect(f.id); state.anchor = f.id; } },
    "-",
    { label: "Delete", icon: "trash", hint: "Del", danger: true, action: () => deleteFile(f) },
  ];
}

function selectionItems() {
  const files = selectedFiles();
  return [
    { header: `${plural(files.length, "file")} selected` },
    { label: "Cut", icon: "cut", hint: "Ctrl+X", action: () => setClip("cut", files) },
    { label: "Copy", icon: "copy", hint: "Ctrl+C", action: () => setClip("copy", files) },
    { label: "Move to…", icon: "move", action: () => moveFiles(files) },
    { label: "Ask Elvin about these files…", icon: "sparkles", action: () => askAbout(files) },
    "-",
    { label: "Clear selection", icon: "x", hint: "Esc", action: clearSelection },
    { label: `Delete ${plural(files.length, "file")}`, icon: "trash", hint: "Del", danger: true, action: () => deleteFiles(files) },
  ];
}

function folderItems(path, count = null) {
  const rules = rulesFor(path);
  if (!rules) { loadRules(path); return [{ label: "Open", icon: "folder", action: () => go({ folder: path }) }]; }
  return [
    { label: "Open", icon: "folder", action: () => go({ folder: path }) },
    "-",
    ...folderActionItems(path, rules, { here: false }),
    "-",
    { label: "Rename…", icon: "edit", disabled: !rules.rename, reason: rules.why?.rename, action: () => renameFolder(path) },
    { label: "Copy link", icon: "link", action: () => copyText(`${location.origin}/files${path ? `?folder=${encodeURIComponent(path)}` : ""}`, "Link") },
    "-",
    { label: "Delete folder…", icon: "trash", danger: true, disabled: !rules.delete, reason: rules.why?.delete, action: () => deleteFolder(path, count) },
  ];
}

function folderNodeItems(node) {
  if (node.dataset.view === "recycle") return [{ label: "Open the recycle bin", icon: "trash", action: () => go({ view: "recycle" }) }, "-", { label: "Empty recycle bin…", icon: "trash", danger: true, action: emptyRecycle }];
  if (node.dataset.view === "quarantine") return [{ label: "Open quarantine", icon: "shield", action: () => go({ view: "quarantine" }) }];
  const count = node.dataset.count === undefined ? null : Number(node.dataset.count);
  return folderItems(node.dataset.folder || "", count);
}

function fileOf(node) { return fileCache.get(Number(node.dataset.id || node.dataset.key)); }

function refreshAll() {
  loadTree();
  loadUsage();
  if (state.view === "search") runSearch(); else list?.reload();
  if (state.view === "folder") renderHead();
}

function setSort(value) {
  state.sort = value;
  $("#sort").value = value;
  if (state.view === "folder") mountList();
}

/* ------------------------------------------------------------ uploads */
function xhrUpload(fd, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/files/upload");
    xhr.setRequestHeader(api.csrfHeader(), api.csrf());
    xhr.setRequestHeader("X-Idempotency-Key", newKey());
    xhr.setRequestHeader("Accept", "application/json");
    xhr.upload.addEventListener("progress", (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); });
    xhr.addEventListener("load", () => {
      let body = null;
      try { body = JSON.parse(xhr.responseText || "null"); } catch { body = { detail: (xhr.responseText || "").slice(0, 200) }; }
      if (xhr.status >= 200 && xhr.status < 300) resolve(body);
      else { const err = new Error((body && (typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail))) || `HTTP ${xhr.status}`); err.status = xhr.status; reject(err); }
    });
    xhr.addEventListener("error", () => reject(new Error("Network error - the upload did not reach the server.")));
    xhr.send(fd);
  });
}

async function uploadEntries(entries, target = null) {
  if (!entries.length) return;
  const folder = target !== null ? target : state.view === "folder" ? state.folder : "";
  if (entries.length > MAX_FILES) {
    toast(`At most ${MAX_FILES} files per upload - only the first ${MAX_FILES} are sent.`, { level: "warn" });
    entries = entries.slice(0, MAX_FILES);
  }
  const limit = MAX_MB * 1024 * 1024;
  const rejected = entries.filter((e) => e.file.size > limit).map((e) => ({ name: e.path, reason: `Larger than ${MAX_MB} MB.` }));
  const ok = entries.filter((e) => e.file.size <= limit);
  const budget = Math.max(1, REQUEST_MB * 0.85) * 1024 * 1024;
  const batches = [];
  let cur = [];
  let bytes = 0;
  for (const e of ok) {
    if (cur.length && (cur.length >= 200 || bytes + e.file.size > budget)) { batches.push({ items: cur, bytes }); cur = []; bytes = 0; }
    cur.push(e);
    bytes += e.file.size;
  }
  if (cur.length) batches.push({ items: cur, bytes });
  const total = ok.reduce((n, e) => n + e.file.size, 0) || 1;
  const box = $("#upload-panel");
  const bar = el("div", { class: "h-full rounded-full bg-gradient-to-r from-brand-500 to-accent transition-[width] duration-200" });
  const status = el("div", { class: "text-xs text-ink-muted", text: "Checking and virus-scanning…" });
  box.replaceChildren(el("div", { class: "card p-3 space-y-2 animate-rise" },
    el("div", { class: "flex items-center gap-2 text-sm font-medium" }, icon("upload"), el("span", { text: `Uploading ${entries.length} file(s)${folder ? ` into ${folder}/` : ""}` })),
    el("div", { class: "h-1.5 rounded-full bg-surface-3 overflow-hidden" }, bar), status));
  box.classList.remove("hidden");
  bar.style.width = "2%";
  state.uploading = true;
  const saved = [];
  const batchId = newKey().replace(/[^A-Za-z0-9]/g, "").slice(0, 24);
  let done = 0;
  for (const [i, b] of batches.entries()) {
    const fd = new FormData();
    b.items.forEach((e) => fd.append("files", e.file, e.path));
    fd.append("batch", batchId);
    if (folder) fd.append("folder", folder);
    status.textContent = batches.length > 1 ? `Batch ${i + 1}/${batches.length} - uploading, then virus-scanning…` : "Uploading, then virus-scanning every file…";
    try {
      const res = await xhrUpload(fd, (p) => { bar.style.width = `${Math.max(2, Math.round(((done + p * b.bytes) / total) * 100))}%`; if (p >= 1) status.textContent = "Scanning and filing…"; });
      saved.push(...(res.files || []));
      rejected.push(...(res.rejected || []));
    } catch (e) {
      rejected.push(...b.items.map((x) => ({ name: x.path, reason: e.message })));
      if (e.status === 423) break;
    }
    done += b.bytes;
  }
  state.uploading = false;
  bar.style.width = "100%";
  const summary = el("div", { class: "card p-3 space-y-2 animate-fade" },
    el("div", { class: "flex items-center gap-2 text-sm" },
      el("span", { class: saved.length ? "text-ok" : "text-warn", text: saved.length ? "✓" : "!" }),
      el("span", { class: "flex-1", text: `${saved.length} file(s) saved and filed into their folders${rejected.length ? ` · ${rejected.length} refused` : ""}.` })));
  if (rejected.length) {
    summary.append(el("details", { class: "text-xs", open: rejected.length <= 5 },
      el("summary", { title: "Show each refused file and the reason", class: "cursor-pointer text-ink-muted", text: "Why were files refused?" }),
      el("ul", { class: "mt-1 space-y-0.5 max-h-40 overflow-y-auto" }, rejected.slice(0, 300).map((r) => el("li", {}, el("span", { class: "font-mono", text: r.name }), el("span", { class: "text-ink-faint", text: ` - ${r.reason}` }))))));
  }
  const close = el("button", { title: "Close this report", type: "button", class: "btn-ghost btn-xs" }, "Dismiss");
  close.addEventListener("click", () => box.classList.add("hidden"));
  summary.append(el("div", { class: "flex justify-end" }, close));
  box.replaceChildren(summary);
  toast(`${saved.length} uploaded${rejected.length ? `, ${rejected.length} refused` : ""}`, { level: rejected.length ? (saved.length ? "warn" : "error") : "success" });
  if (saved.length === 1 && !rejected.length) openPreview(saved[0].id);
}

async function walkEntry(entry, out, prefix = "") {
  if (out.length > MAX_FILES) return;
  if (entry.isFile) {
    try { const file = await new Promise((res, rej) => entry.file(res, rej)); out.push({ file, path: `${prefix}${file.name}` }); } catch { /* unreadable */ }
  } else if (entry.isDirectory) {
    const reader = entry.createReader();
    for (;;) {
      const batch = await new Promise((res) => reader.readEntries(res, () => res([])));
      if (!batch.length) break;
      for (const child of batch) await walkEntry(child, out, `${prefix}${entry.name}/`);
    }
  }
}

/* ------------------------------------------------------------ wiring */
function takeTarget() {
  const target = uploadTarget;
  uploadTarget = null;
  $("#file-input").removeAttribute("accept");
  return target;
}
// The page's own upload buttons always upload into the open folder (an "Upload here" picker that was cancelled
// does not leave its folder behind).
$("#upload-btn").addEventListener("click", () => { takeTarget(); $("#file-input").click(); });
$("#mobile-upload").addEventListener("click", () => { takeTarget(); $("#file-input").click(); });
$("#upload-folder-btn").addEventListener("click", () => { takeTarget(); $("#folder-input").click(); });
$("#new-file-btn").addEventListener("click", () => newTextFile());
$("#file-input").addEventListener("change", (e) => { const target = takeTarget(); uploadEntries([...e.target.files].map((f) => ({ file: f, path: f.name })), target); e.target.value = ""; });
$("#folder-input").addEventListener("change", (e) => { const target = takeTarget(); uploadEntries([...e.target.files].map((f) => ({ file: f, path: f.webkitRelativePath || f.name })), target); e.target.value = ""; });
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
main.addEventListener("dragover", (e) => { if (!hasFiles(e)) return; e.preventDefault(); $("#drop-hint").classList.remove("hidden"); });
main.addEventListener("dragleave", (e) => { if (!main.contains(e.relatedTarget)) $("#drop-hint").classList.add("hidden"); });
main.addEventListener("drop", async (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  $("#drop-hint").classList.add("hidden");
  const roots = [...(e.dataTransfer.items || [])].map((i) => (i.kind === "file" && i.webkitGetAsEntry ? i.webkitGetAsEntry() : null)).filter(Boolean);
  const plain = [...(e.dataTransfer.files || [])];
  const entries = [];
  if (roots.length) for (const r of roots) await walkEntry(r, entries);
  else plain.forEach((f) => entries.push({ file: f, path: f.name }));
  uploadEntries(entries);
});
$("#search").addEventListener("input", debounce((e) => {
  const q = e.target.value.trim();
  if (q) go({ view: "search", q }, state.view !== "search"); else if (state.view === "search") go({ folder: "" });
}, 380));
$("#sort").addEventListener("change", (e) => { state.sort = e.target.value; if (state.view === "folder") mountList(); });
function setLayout(layout, remount = true) {
  state.layout = layout === "list" ? "list" : "grid";
  localStorage.setItem("files.layout", state.layout);
  $("#view-grid").setAttribute("aria-pressed", String(state.layout === "grid"));
  $("#view-list").setAttribute("aria-pressed", String(state.layout === "list"));
  $("#view-grid").classList.toggle("text-brand-400", state.layout === "grid");
  $("#view-list").classList.toggle("text-brand-400", state.layout === "list");
  if (remount && state.view === "folder") mountList();
}
$("#view-grid").addEventListener("click", () => setLayout("grid"));
$("#view-list").addEventListener("click", () => setLayout("list"));
$("#mobile-folder").addEventListener("change", (e) => { const [view, folder] = e.target.value.split(":"); go({ view, folder }); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && state.openId && !document.querySelector(".dialog-backdrop")) closePreview(); });
window.addEventListener("popstate", () => applyUrl(false));
document.addEventListener("pointerdown", (e) => { lastPointer = e.pointerType || "mouse"; }, true);
listEl.style.setProperty("-webkit-touch-callout", "none"); // a long press opens the file's menu, not the browser's

// Right-click / long press / Shift+F10: files (and recycle-bin / quarantine items), folders (tree, chips,
// breadcrumbs), and the empty space of the open folder. The innermost target wins (see menus.js).
contextMenu(listEl, "[data-id], [data-key]", (node) => { const f = fileOf(node); return f ? fileItems(f) : null; },
  { title: (node) => fileOf(node)?.name || "" });
contextMenu(main, null, (root, e) => (e.target.closest("[data-folder], [data-view], [data-id], [data-key], #upload-panel, #integrity-banner") ? null : backgroundItems()),
  { title: () => (state.view === "recycle" ? "Recycle bin" : state.view === "quarantine" ? "Quarantine" : state.view === "search" ? "Search results" : labelOf(state.folder)) });
contextMenu(app, "[data-folder], [data-view]", folderNodeItems,
  { title: (node) => (node.dataset.view ? (node.dataset.view === "recycle" ? "Recycle bin" : "Quarantine") : labelOf(node.dataset.folder || "")) });

// Keyboard: Ctrl+A select all, Ctrl+C / Ctrl+X / Ctrl+V copy, cut, paste files, Del delete, F2 rename, Esc deselect.
document.addEventListener("keydown", (e) => {
  if (isTextField(e.target) || document.querySelector(".dialog-backdrop") || menuOpen()) return;
  if (state.view !== "folder" && state.view !== "search") return;
  const mod = (e.ctrlKey || e.metaKey) && !e.altKey;
  const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
  const focused = fileCache.get(Number(document.activeElement?.closest?.("#file-list [data-id]")?.dataset.id));
  const targets = () => (state.selected.size ? selectedFiles() : focused ? [focused] : []);
  const noText = () => !String(window.getSelection?.() || "").trim();
  if (mod && !e.shiftKey && key === "a") { e.preventDefault(); selectAll(); }
  else if (mod && (key === "c" || key === "x") && noText() && targets().length) { e.preventDefault(); setClip(key === "x" ? "cut" : "copy", targets()); }
  else if (mod && key === "v" && clip && state.view === "folder") { e.preventDefault(); paste(state.folder); }
  else if (key === "Delete" && targets().length) { e.preventDefault(); deleteFiles(targets()); }
  else if (key === "F2" && focused) { e.preventDefault(); renameFile(focused); }
  else if (key === "Escape" && state.selected.size && !state.openId) clearSelection();
});

onSync("file", (msg) => {
  refreshTree();
  if (state.view === "search") debouncedSearch();
  if (state.view === "folder" && (msg.action === "folder" || msg.action === "bulk")) debouncedHead();
  if (state.openId && !state.editing && (msg.id === state.openId || msg.action === "bulk" || msg.action === "purge")) refreshPanel();
});
onSync("integrity", (msg) => { integrityBanner(Boolean(msg.data?.blocked)); refreshTree(); });
const debouncedSearch = debounce(() => runSearch(), 600);
const debouncedHead = debounce(() => renderHead(), 500);
const refreshPanel = debounce(() => { if (state.openId && !state.editing) openPreview(state.openId, panel.querySelector("[data-tab].border-brand-500")?.dataset.tab || "preview"); }, 500);

function applyUrl(push = false) {
  const p = new URLSearchParams(location.search);
  const view = ["recycle", "quarantine", "search"].includes(p.get("view")) ? p.get("view") : "folder";
  const q = p.get("q") || "";
  if (view === "search" && q) $("#search").value = q;
  go({ view: view === "search" && !q ? "folder" : view, folder: p.get("folder") || "", q }, push);
  const open = Number(p.get("open"));
  if (open) openPreview(open); else if (state.openId) { state.editing = false; closePreview(); }
}

setLayout(state.layout, false);
loadTree();
loadUsage();
applyUrl(false);
api.get("/api/media/features").then((f) => { features = f; }).catch(() => {
  const off = { available: false, reason: "the media module is not available" };
  features = { image: off, music: off, limits: {} };
});
