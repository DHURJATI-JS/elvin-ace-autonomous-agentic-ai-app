/*! Elvin Ace - to-dos page: quick add with natural-language due dates, filters, AJAX pagination, live sync. */
import { api } from "../core/api.js";
import { $, $$, confirmDialog, debounce, dialog, el, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { contextMenu, copyText } from "../menus.js";

const TZ = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
const PRIO = { 1: ["High", "badge-bad"], 2: ["Normal", ""], 3: ["Low", "badge-ok"] };
const params = { done: "false" };

function dueText(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const opts = { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" };
  return d.toLocaleString(undefined, opts);
}

const shown = new Map(); // id -> to-do of a rendered row (right-click menus)

function row(t) {
  shown.set(t.id, t);
  const box = el("input", { type: "checkbox", class: "size-4 accent-brand-500 cursor-pointer", "aria-label": `Done: ${t.title}` });
  box.checked = t.done;
  box.addEventListener("change", async () => {
    try { await api.patch(`/api/todos/${t.id}`, { done: box.checked, tz: TZ }); }
    catch (e) { box.checked = !box.checked; toast(e.message, { level: "error" }); }
  });
  const [plabel, pcls] = PRIO[t.priority] || PRIO[2];
  const node = el("div", { class: `card px-3 py-2.5 flex items-start gap-3 animate-rise ${t.done ? "opacity-60" : ""}`, role: "listitem" },
    el("div", { class: "pt-0.5" }, box),
    el("div", { class: "min-w-0 flex-1" },
      el("div", { class: `font-medium break-words ${t.done ? "line-through" : ""}`, text: t.title }),
      t.notes ? el("div", { class: "text-xs text-ink-muted mt-0.5 whitespace-pre-wrap line-clamp-3", text: t.notes }) : null,
      el("div", { class: "mt-1 flex flex-wrap gap-1.5 text-[11px]" },
        t.priority !== 2 ? el("span", { class: `badge ${pcls}`, text: plabel }) : null,
        t.due_at ? el("span", { class: `badge ${t.overdue ? "badge-bad" : ""}`, text: `${t.overdue ? "overdue · " : "due "}${dueText(t.due_at)}` }) : null)),
    el("div", { class: "flex gap-1 shrink-0" },
      el("button", { title: "Change title, notes, due date or priority", class: "btn-ghost btn-xs", type: "button", text: "Edit", onclick: () => edit(t) }),
      el("button", { title: "Delete this to-do on all your devices (asks first)", class: "btn-ghost btn-xs text-bad", type: "button", text: "Delete", onclick: () => remove(t) })));
  return node;
}

const list = liveList({
  container: $("#todos-list"), url: "/api/todos", render: row, entity: "todo", params, limit: 40,
  empty: "Nothing here - add a to-do above.",
  onLoaded: (page) => { if (typeof page.open === "number") $("#todos-open").textContent = `${page.open} open`; },
});

async function remove(t) {
  if (!(await confirmDialog("Delete this to-do?", `“${t.title}” will be removed on every device.`, { danger: true, okLabel: "Delete" }))) return;
  try { await api.del(`/api/todos/${t.id}`); toast("Deleted", { level: "success", timeout: 2000 }); }
  catch (e) { toast(e.message, { level: "error" }); }
}

async function edit(t) {
  const title = el("input", { title: "What you want to get done", class: "input", maxlength: "300", "aria-label": "Title" });
  title.value = t.title;
  const notes = el("textarea", { title: "Details, only for you", class: "input", rows: "3", maxlength: "10000", "aria-label": "Notes" });
  notes.value = t.notes || "";
  const due = el("input", { title: "A new due date in plain words. Empty = keep it", class: "input", maxlength: "200", placeholder: "e.g. friday 5pm (empty = keep)", "aria-label": "Due" });
  const clear = el("input", { title: "Take the due date away", type: "checkbox", class: "accent-brand-500" });
  const prio = el("select", { title: "High ones come first", class: "input", "aria-label": "Priority" },
    [["1", "High"], ["2", "Normal"], ["3", "Low"]].map(([v, l]) => el("option", { value: v, text: l })));
  prio.value = String(t.priority);
  const body = el("div", { class: "space-y-2" },
    el("label", { class: "label", text: "Title" }), title,
    el("label", { class: "label", text: "Notes" }), notes,
    el("label", { class: "label", text: `Due ${t.due_at ? `(now ${dueText(t.due_at)})` : ""}` }), due,
    el("label", { class: "flex min-h-7 items-center gap-2 text-xs" }, clear, "Remove the due date"),
    el("label", { class: "label", text: "Priority" }), prio);
  const ok = await dialog({ title: "Edit to-do", body, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Save", value: true, kind: "primary" }] });
  if (ok !== true) return;
  try {
    await api.patch(`/api/todos/${t.id}`, { title: title.value.trim(), notes: notes.value, priority: Number(prio.value),
      due: due.value.trim() || null, clear_due: clear.checked, tz: TZ });
    toast("Saved", { level: "success", timeout: 2000 });
  } catch (e) { toast(e.message, { level: "error", title: "Not saved" }); }
}

const dueHint = $("#todo-due-hint");
$("#todo-due").addEventListener("input", debounce(async (e) => {
  const v = e.target.value.trim();
  if (!v) { dueHint.textContent = ""; return; }
  try {
    const r = await api.post("/api/reminders/parse", { when: v, tz: TZ });
    dueHint.textContent = r.ok ? `→ ${r.description}` : r.error;
    dueHint.classList.toggle("text-bad", !r.ok);
  } catch { dueHint.textContent = ""; }
}, 450));

$("#todo-add").addEventListener("submit", async (e) => {
  e.preventDefault();
  e.stopPropagation(); // AJAX form: keep boot.js from disabling the button permanently
  const title = $("#todo-title").value.trim();
  if (!title) return;
  const btn = e.submitter;
  if (btn) btn.disabled = true;
  try {
    await api.post("/api/todos", { title, due: $("#todo-due").value.trim() || null, priority: Number($("#todo-priority").value), tz: TZ });
    $("#todo-title").value = ""; $("#todo-due").value = ""; dueHint.textContent = "";
    $("#todo-title").focus();
  } catch (err) { toast(err.message, { level: "error", title: "Not added" }); }
  finally { if (btn) btn.disabled = false; }
});

$$("[data-done]").forEach((b) => b.addEventListener("click", () => {
  $$("[data-done]").forEach((x) => { x.setAttribute("aria-selected", String(x === b)); x.classList.toggle("text-brand-400", x === b); });
  params.done = b.dataset.done;
  list.setParams(params);
}));
$("[data-done='false']").classList.add("text-brand-400");
$("#todo-due-filter").addEventListener("change", (e) => { params.due = e.target.value; list.setParams(params); });
$("#todo-search").addEventListener("input", debounce((e) => { params.q = e.target.value.trim(); list.setParams(params); }, 350));
$("#todo-clear").addEventListener("click", async () => {
  if (!(await confirmDialog("Delete all completed to-dos?", "Every to-do marked done is removed on every device.", { danger: true, okLabel: "Delete done" }))) return;
  try { const r = await api.post("/api/todos/clear-done", {}); toast(`${r.deleted} deleted`, { level: "success" }); }
  catch (e) { toast(e.message, { level: "error" }); }
});

/* ------------------------------------------------------------------ right-click menus (menus.js) */
async function setDone(t, done) {
  try { await api.patch(`/api/todos/${t.id}`, { done, tz: TZ }); toast(done ? "Done" : "Open again", { level: "success", timeout: 1500 }); }
  catch (e) { toast(e.message, { level: "error" }); }
}

async function duplicate(t) {
  const due = t.due_at && Date.parse(t.due_at) > Date.now() ? t.due_at : null;
  try {
    await api.post("/api/todos", { title: t.title, notes: t.notes || null, priority: t.priority, due, tz: TZ });
    toast(`Duplicated${t.due_at && !due ? " (without the past due date)" : ""}`, { level: "success", timeout: 2000 });
  } catch (e) { toast(e.message, { level: "error", title: "Not duplicated" }); }
}

contextMenu($("#todos-list"), "[data-key]", (node) => {
  const t = shown.get(Number(node.dataset.key));
  if (!t) return null;
  return [
    { label: "Edit…", icon: "edit", action: () => edit(t) },
    { label: "Done", icon: "check", checked: !!t.done, action: () => setDone(t, !t.done) },
    { label: "Duplicate", icon: "duplicate", action: () => duplicate(t) },
    { label: "Copy text", icon: "copy", action: () => copyText([t.title, t.notes].filter(Boolean).join("\n"), "To-do") },
    "-",
    { label: "Delete…", icon: "trash", danger: true, action: () => remove(t) },
  ];
}, { title: (node) => shown.get(Number(node.dataset.key))?.title || "To-do" });
contextMenu($("#todos-list"), null, (root, e) => (e.target.closest("[data-key]") ? null : [
  { label: "New to-do", icon: "plus", action: () => { $("#todo-title").scrollIntoView({ block: "center" }); $("#todo-title").focus(); } },
  { label: "Delete completed…", icon: "trash", danger: true, action: () => $("#todo-clear").click() },
  "-",
  { label: "Refresh", icon: "refresh", action: () => list.reload() },
]), { title: "To-dos" });
