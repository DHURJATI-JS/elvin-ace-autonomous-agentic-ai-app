/*! Elvin Ace - devices_procedures.js: "Learned procedures" on the Devices page - the steps you showed Elvin for an
   app and a goal (teach mode). View, edit and delete them (deleting asks first); /devices?teach=<id> opens the
   "Show me the steps" form for a request Elvin made in a chat. */
import { api } from "../core/api.js";
import { $, confirmDialog, dialog, el, timeAgo, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { stepsEditor, teachCard } from "./teach_steps.js";

const root = $("#procedure-list");

async function edit(proc) {
  const editor = stepsEditor(proc.steps || []);
  const app = el("input", { title: "The app these steps are for", class: "input input-sm", maxlength: "80", "aria-label": "App" });
  app.value = proc.app_label || proc.app || "";
  const goal = el("input", { title: "What the steps achieve", class: "input input-sm", maxlength: "300", "aria-label": "Goal" });
  goal.value = proc.goal || "";
  const note = el("textarea", { title: "Anything Elvin should watch out for", class: "input input-sm", rows: "2", maxlength: "1000", "aria-label": "Note" });
  note.value = proc.note || "";
  const body = el("div", { class: "space-y-2" }, el("label", { class: "label block", text: "App" }), app,
    el("label", { class: "label block", text: "Goal" }), goal, el("label", { class: "label block", text: "Steps" }), editor.node,
    el("label", { class: "label block", text: "Note" }), note);
  const ok = await dialog({ title: "Edit the steps", body, wide: true,
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Save", value: true, kind: "primary" }] });
  if (ok !== true) return;
  try {
    await api.patch(`/api/devices/procedures/${proc.id}`, { app: app.value.trim() || null, goal: goal.value.trim() || null,
      steps: editor.value(), note: note.value.trim() });
    toast("Saved.", { level: "ok" });
  } catch (e) { toast(e.message, { level: "error" }); }
}

async function remove(proc) {
  if (!(await confirmDialog("Delete these steps?", `Elvin forgets how to “${proc.goal}” in ${proc.app_label || proc.app}. This cannot be undone.`, { danger: true, okLabel: "Delete" }))) return;
  try { await api.del(`/api/devices/procedures/${proc.id}`); toast("Deleted.", { level: "ok" }); }
  catch (e) { toast(e.message, { level: "error" }); }
}

function render(proc) {
  const saved = proc.status === "saved";
  return el("div", { class: "card p-3 space-y-1.5" },
    el("div", { class: "flex flex-wrap items-center gap-2" },
      el("span", { class: "font-medium text-sm", text: proc.app_label || proc.app }),
      el("span", { class: `badge ${saved ? "badge-ok" : "badge-warn"}`, text: saved ? `saved · used ${proc.uses}×` : "waiting for your steps" }),
      el("span", { class: "text-xs text-ink-faint ml-auto", text: proc.updated_at ? timeAgo(proc.updated_at) : "" })),
    el("div", { class: "text-[13px]", text: proc.goal }),
    saved ? el("ol", { class: "list-decimal pl-5 text-[13px] text-ink-muted" }, (proc.steps || []).map((s) => el("li", { text: s }))) : null,
    proc.note ? el("div", { class: "text-xs text-ink-faint", text: proc.note }) : null,
    el("div", { class: "flex flex-wrap gap-1.5" },
      saved ? el("button", { title: "Change the steps", class: "btn btn-xs", type: "button", onclick: () => edit(proc) }, "Edit")
        : el("button", { title: "Tell Elvin how it is done", class: "btn btn-xs btn-primary", type: "button", onclick: () => openTeach(proc.id) }, "Show the steps"),
      el("button", { title: "Forget these steps (asks first)", class: "btn btn-xs btn-danger", type: "button", onclick: () => remove(proc) }, "Delete")));
}

function openTeach(id) {
  dialog({ title: "Show me the steps", body: teachCard(id), wide: true, actions: [{ label: "Close", value: true }] });
}

if (root) {
  liveList({ container: root, url: "/api/devices/procedures", render, entity: "learned_procedure",
    empty: "No learned steps yet. When Elvin cannot find something in an app, it asks you to show the steps once." });
  const teach = new URLSearchParams(location.search).get("teach");
  if (teach && /^\d+$/.test(teach)) openTeach(Number(teach));
}
