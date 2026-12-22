/*! Elvin Ace - teach_steps.js: the "Show me the steps" card (teach mode of device.operate) and the steps editor
   shared with the Devices page. One plain line per step: click …, press …, type …, wait …. Saved encrypted for that
   app and goal; Elvin uses them automatically next time. */
import { api } from "../core/api.js";
import { busy, el, toast } from "../core/ui.js";

export const TEACH_URL = /^\/devices\?teach=(\d+)$/;
const EXAMPLES = ["press ctrl+shift+p", "type Claude Code: Focus Input", "press enter", "type the message", "press enter"];

/* An ordered list of text inputs: add, remove, move up / down. value() -> the non-empty lines. */
export function stepsEditor(steps = []) {
  const list = el("ol", { class: "space-y-1.5 list-decimal pl-5" });
  function row(text = "") {
    const input = el("input", { title: "One action, e.g. click Save, press Ctrl+S, type a name", class: "input input-sm flex-1 min-w-0", maxlength: "300", "aria-label": "Step",
      placeholder: "click …, press …, type …, wait …" });
    input.value = text;
    const move = (dir) => {
      const li = input.closest("li");
      const other = dir < 0 ? li.previousElementSibling : li.nextElementSibling;
      if (other) (dir < 0 ? other.before(li) : other.after(li));
    };
    const li = el("li", {},
      el("div", { class: "flex items-center gap-1" }, input,
        el("button", { class: "btn btn-xs btn-ghost", type: "button", title: "Move up", "aria-label": "Move up", onclick: () => move(-1) }, "↑"),
        el("button", { class: "btn btn-xs btn-ghost", type: "button", title: "Move down", "aria-label": "Move down", onclick: () => move(1) }, "↓"),
        el("button", { class: "btn btn-xs btn-ghost", type: "button", title: "Remove step", "aria-label": "Remove step", onclick: () => { li.remove(); if (!list.children.length) list.append(row()); } }, "✕")));
    return li;
  }
  for (const s of steps.length ? steps : [""]) list.append(row(s));
  const add = el("button", { title: "Add another step at the end", class: "btn btn-xs mt-2", type: "button", onclick: () => { const r = row(); list.append(r); r.querySelector("input").focus(); } }, "+ Add step");
  const node = el("div", {}, list, add);
  return { node, value: () => [...list.querySelectorAll("input")].map((i) => i.value.trim()).filter(Boolean) };
}

/* The inline chat card: what Elvin was trying to do, the steps form, the app name and an optional note. */
export function teachCard(id) {
  const box = el("div", { class: "mt-2 card p-3 border-l-4 border-l-accent space-y-2", dataset: { teachCard: String(id) } },
    el("div", { class: "text-sm text-ink-muted", text: "Loading…" }));
  load(box, id);
  return box;
}

async function load(box, id) {
  let proc;
  try { proc = await api.get(`/api/devices/procedures/${id}`); }
  catch (e) { box.replaceChildren(el("div", { class: "text-sm text-ink-muted", text: e.message || "These steps are gone." })); return; }
  const editor = stepsEditor(proc.steps?.length ? proc.steps : []);
  const app = el("input", { title: "The app these steps are for", class: "input input-sm", maxlength: "80", "aria-label": "App name" });
  app.value = proc.app_label || proc.app || "";
  const note = el("textarea", { title: "Anything Elvin should watch out for", class: "input input-sm", rows: "2", maxlength: "1000", "aria-label": "Note (optional)", placeholder: "Optional note, e.g. the box is in the side bar" });
  note.value = proc.note || "";
  const status = el("div", { class: "text-xs text-ink-faint", "aria-live": "polite" });
  const save = el("button", { title: "Elvin uses these steps the next time", class: "btn btn-primary btn-sm", type: "button" }, proc.status === "saved" ? "Save changes" : "Save & run now");
  const saveOnly = el("button", { title: "Save the steps without running them now", class: "btn btn-sm", type: "button" }, "Only save");
  async function submit(run) {
    const steps = editor.value();
    if (!steps.length) { toast("Add at least one step.", { level: "warn" }); return; }
    busy(save, true);
    try {
      const res = await api.post(`/api/devices/procedures/${id}/teach`, { steps, app: app.value.trim() || null, note: note.value.trim() || null, run });
      status.textContent = res.message || "Saved.";
      toast(res.message || "Saved - I will use these steps next time.", { level: "ok" });
    } catch (e) { status.textContent = e.message; toast(e.message, { level: "error" }); }
    finally { busy(save, false); }
  }
  save.addEventListener("click", () => submit(proc.status !== "saved"));
  saveOnly.addEventListener("click", () => submit(false));
  const why = proc.request?.why ? `I got stuck: ${proc.request.why}.` : "";
  box.replaceChildren(
    el("div", { class: "flex flex-wrap items-center gap-2" },
      el("span", { class: "font-medium text-sm", text: "Show me the steps" }),
      el("span", { class: `badge ${proc.status === "saved" ? "badge-ok" : "badge-warn"}`, text: proc.status === "saved" ? "saved" : "needs your steps" })),
    el("p", { class: "text-[13px] text-ink-muted", text: `${proc.goal || ""}${why ? " - " + why : ""} Type one step per line; I remember them for ${proc.app_label || proc.app} and this goal.` }),
    el("label", { class: "label block", text: "App" }), app,
    el("label", { class: "label block", text: "Steps (in order)" }), editor.node,
    el("p", { class: "text-[11px] text-ink-faint", text: `Example: ${EXAMPLES.join(" → ")}. “type the message” types the approved text. Keys that open a command runner, lock or delete are refused.` }),
    el("label", { class: "label block", text: "Note" }), note,
    el("div", { class: "flex flex-wrap gap-2" }, save, proc.status === "saved" ? null : saveOnly), status,
    el("p", { class: "text-[11px] text-ink-faint", text: "Running asks for your approval first and shows the steps and the exact text. Saved steps are stored encrypted; edit or delete them on the Devices page." }));
}
