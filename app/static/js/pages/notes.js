/*! Elvin Ace - notes page: semantic search, AJAX pagination, editor, live sync across devices. */
import { api } from "../core/api.js";
import { $, confirmDialog, debounce, el, timeAgo, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { onSync } from "../core/realtime.js";
import { contextMenu, copyText } from "../menus.js";
import { saving } from "../core/saving.js";

const form = $("#note-form");
const empty = $("#note-empty");
const fTitle = $("#note-title");
const fTags = $("#note-tags");
const fBody = $("#note-body");
const fPin = $("#note-pin");
const status = $("#note-status");
const remote = $("#note-remote");
const state = { current: null, dirty: false, pinned: false, params: {} };

function setDirty(on) {
  state.dirty = on;
  status.textContent = on ? "Unsaved changes" : (state.current ? status.dataset.saved || "" : "New note");
}

const shown = new Map(); // id -> note of a rendered row (right-click menus)

function row(n) {
  shown.set(n.id, n);
  const node = el("button", { class: "w-full text-left rounded-xl px-3 py-2.5 hover:bg-surface-2 transition border border-transparent", type: "button", role: "listitem" },
    el("div", { class: "flex items-center gap-1.5" },
      n.pinned ? el("span", { class: "text-brand-400 text-xs", text: "●", title: "Pinned" }) : null,
      el("span", { class: "font-medium truncate", text: n.title || "Untitled" }),
      el("span", { class: "ml-auto shrink-0 text-[11px] text-ink-faint", text: timeAgo(n.updated_at) })),
    el("div", { class: "text-xs text-ink-muted line-clamp-2 mt-0.5", text: n.snippet || "(empty)" }),
    (n.tags || []).length ? el("div", { class: "mt-1 flex flex-wrap gap-1" }, n.tags.slice(0, 6).map((t) => el("span", { class: "badge", text: `#${t}` }))) : null,
    typeof n.score === "number" ? el("div", { class: "mt-1 text-[10.5px] text-ink-faint", text: `match ${(n.score * 100).toFixed(0)}%` }) : null);
  if (state.current === n.id) node.classList.add("border-brand-500/40", "bg-surface-2");
  node.addEventListener("click", () => openNote(n.id));
  return node;
}

function highlight() {
  document.querySelectorAll("#notes-list [data-key]").forEach((node) => {
    const on = Number(node.dataset.key) === state.current;
    node.classList.toggle("border-brand-500/40", on);
    node.classList.toggle("bg-surface-2", on);
  });
}

const list = liveList({
  container: $("#notes-list"), url: "/api/notes", render: row, entity: "note", limit: 30,
  empty: "No notes yet - create your first one.",
  onLoaded: (page) => {
    if (typeof page.total === "number") $("#notes-count").textContent = `${page.total} / ${$("#notes-count").textContent.split("/")[1]?.trim() || ""}`;
    $("#notes-mode").textContent = state.params.q ? "ranked by meaning + words" : "";
  },
});

function applyParams() { list.setParams({ ...state.params }); }
$("#notes-search").addEventListener("input", debounce((e) => { state.params.q = e.target.value.trim(); applyParams(); }, 350));
$("#notes-tag").addEventListener("input", debounce((e) => { state.params.tag = e.target.value.trim(); applyParams(); }, 350));
$("#notes-pinned").addEventListener("click", (e) => {
  const on = e.currentTarget.getAttribute("aria-pressed") !== "true";
  e.currentTarget.setAttribute("aria-pressed", String(on));
  e.currentTarget.classList.toggle("text-brand-400", on);
  if (on) state.params.pinned = true; else delete state.params.pinned;
  applyParams();
});

function showEditor(n) {
  empty.classList.add("hidden");
  form.classList.remove("hidden");
  remote.classList.add("hidden");
  state.current = n ? n.id : null;
  fTitle.value = n?.title || "";
  fTags.value = (n?.tags || []).join(", ");
  fBody.value = n?.body || "";
  state.pinned = !!n?.pinned;
  fPin.setAttribute("aria-pressed", String(state.pinned));
  fPin.classList.toggle("text-brand-400", state.pinned);
  status.dataset.saved = n ? `Saved · edited ${timeAgo(n.updated_at)}` : "";
  setDirty(false);
  $("#note-delete").classList.toggle("hidden", !n);
  highlight();
  const url = new URL(location.href);
  if (n) url.searchParams.set("id", n.id); else url.searchParams.delete("id");
  history.replaceState(null, "", url);
  (n ? fBody : fTitle).focus();
}

async function guardDirty() {
  if (!state.dirty) return true;
  return confirmDialog("Discard unsaved changes?", "This note has changes that are not saved yet.", { danger: true, okLabel: "Discard" });
}

async function openNote(id) {
  if (state.current === id) return;
  if (!(await guardDirty())) return;
  try { showEditor(await api.get(`/api/notes/${id}`)); }
  catch (e) { toast(e.message, { level: "error", title: "Could not open the note" }); }
}

async function save() {
  const payload = { title: fTitle.value.trim(), body: fBody.value, tags: fTags.value, pinned: state.pinned };
  if (!payload.title && !payload.body.trim()) { toast("Write something first.", { level: "warn" }); return; }
  const { ok, value } = await saving($("#note-save"), () => (state.current ? api.patch(`/api/notes/${state.current}`, payload) : api.post("/api/notes", payload)));
  if (ok) showEditor(value);
}

// stopPropagation: boot.js would otherwise disable this AJAX form's buttons for good
form.addEventListener("submit", (e) => { e.preventDefault(); e.stopPropagation(); save(); });
[fTitle, fTags, fBody].forEach((f) => f.addEventListener("input", () => setDirty(true)));
fPin.addEventListener("click", () => {
  state.pinned = !state.pinned;
  fPin.setAttribute("aria-pressed", String(state.pinned));
  fPin.classList.toggle("text-brand-400", state.pinned);
  setDirty(true);
});
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s" && !form.classList.contains("hidden")) { e.preventDefault(); save(); }
});
$("#note-new").addEventListener("click", async () => { if (await guardDirty()) showEditor(null); });
$("#note-delete").addEventListener("click", async () => {
  if (!state.current) return;
  const ok = await confirmDialog("Delete this note?", `“${fTitle.value || "Untitled"}” will be deleted on every device. This cannot be undone.`, { danger: true, okLabel: "Delete" });
  if (!ok) return;
  try {
    await api.del(`/api/notes/${state.current}`);
    state.current = null; state.dirty = false;
    form.classList.add("hidden"); empty.classList.remove("hidden");
    toast("Note deleted", { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); }
});
window.addEventListener("beforeunload", (e) => { if (state.dirty && !window.__elvinForceReload) { e.preventDefault(); e.returnValue = ""; } });

// Another device changed the open note.
onSync("note", async ({ action, id }) => {
  if (!state.current || id !== state.current) return;
  if (action === "delete") {
    state.current = null; state.dirty = false;
    form.classList.add("hidden"); empty.classList.remove("hidden");
    toast("This note was deleted on another device.", { level: "warn" });
    return;
  }
  if (action === "update") {
    if (state.dirty) {
      remote.textContent = "This note was changed on another device. Saving now overwrites those changes.";
      remote.classList.remove("hidden");
    } else {
      try { const n = await api.get(`/api/notes/${id}`); state.current = null; showEditor(n); } catch { /* deleted meanwhile */ }
    }
  }
});

/* ------------------------------------------------------------------ right-click menus (menus.js) */
function closeEditor() {
  state.current = null;
  state.dirty = false;
  form.classList.add("hidden");
  empty.classList.remove("hidden");
}

async function togglePin(n) {
  try {
    const saved = await api.patch(`/api/notes/${n.id}`, { pinned: !n.pinned });
    if (state.current === n.id && !state.dirty) { state.current = null; showEditor(saved); }
    toast(saved.pinned ? "Pinned" : "Unpinned", { level: "success", timeout: 1500 });
  } catch (e) { toast(e.message, { level: "error" }); }
}

async function duplicateNote(n) {
  try {
    const full = await api.get(`/api/notes/${n.id}`);
    const copy = await api.post("/api/notes", { title: `${full.title || "Untitled"} (copy)`.slice(0, 200), body: full.body || "", tags: full.tags || [], pinned: false });
    toast("Note duplicated", { level: "success", action: { label: "Open", run: () => openNote(copy.id) } });
  } catch (e) { toast(e.message, { level: "error", title: "Not duplicated" }); }
}

async function copyNote(n) {
  try {
    const full = await api.get(`/api/notes/${n.id}`);
    copyText([full.title, full.body].filter(Boolean).join("\n\n"), "Note");
  } catch (e) { toast(e.message, { level: "error" }); }
}

async function deleteNote(n) {
  const ok = await confirmDialog("Delete this note?", `“${n.title || "Untitled"}” will be deleted on every device. This cannot be undone.`, { danger: true, okLabel: "Delete" });
  if (!ok) return;
  try {
    if (state.current === n.id) closeEditor();
    await api.del(`/api/notes/${n.id}`);
    toast("Note deleted", { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); }
}

contextMenu($("#notes-list"), "[data-key]", (node) => {
  const n = shown.get(Number(node.dataset.key));
  if (!n) return null;
  return [
    { label: "Open", icon: "edit", hint: "Enter", action: () => openNote(n.id) },
    { label: "Pinned", icon: "pin", checked: !!n.pinned, action: () => togglePin(n) },
    { label: "Duplicate", icon: "duplicate", action: () => duplicateNote(n) },
    { label: "Copy text", icon: "copy", action: () => copyNote(n) },
    "-",
    { label: "Delete…", icon: "trash", danger: true, action: () => deleteNote(n) },
  ];
}, { title: (node) => shown.get(Number(node.dataset.key))?.title || "Note" });
contextMenu($("#notes-list"), null, (root, e) => (e.target.closest("[data-key]") ? null : [
  { label: "New note", icon: "plus", action: async () => { if (await guardDirty()) showEditor(null); } },
]), { title: "Notes" });

const initial = Number(new URLSearchParams(location.search).get("id"));
if (initial) openNote(initial);
