/*! Elvin Ace - reminders page: natural-language quick add with a live preview, snooze, repeat, live sync. */
import { api } from "../core/api.js";
import { $, $$, confirmDialog, debounce, dialog, el, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { onSync } from "../core/realtime.js";
import { contextMenu, copyText } from "../menus.js";

const TZ = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
const params = { status: "upcoming" };
$("#rem-tz span").textContent = TZ || "server time";

// Tell the server which timezone this device uses (drives "tomorrow at 9" and repeat rules), once per change.
if (TZ && localStorage.getItem("elvin.tz") !== TZ) {
  api.post("/api/prefs/timezone", { tz: TZ }).then(() => localStorage.setItem("elvin.tz", TZ)).catch(() => {});
}

function relative(iso) {
  const ms = Date.parse(iso) - Date.now();
  const abs = Math.abs(ms);
  const m = Math.round(abs / 60000);
  const txt = m < 1 ? "now" : m < 60 ? `${m} min` : m < 1440 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${Math.round(m / 1440)} d`;
  if (txt === "now") return "now";
  return ms >= 0 ? `in ${txt}` : `${txt} ago`;
}

const STATUS = { upcoming: ["upcoming", "badge-brand"], due: ["due now", "badge-warn"], delivered: ["delivered", "badge-ok"],
  snoozed: ["snoozed", "badge-warn"], done: ["done", ""] };

const shown = new Map(); // id -> reminder of a rendered row (right-click menus)

function row(r) {
  shown.set(r.id, r);
  const [slabel, scls] = STATUS[r.status] || ["", ""];
  const actions = el("div", { class: "flex flex-wrap gap-1 max-sm:w-full max-sm:pl-4 sm:shrink-0" }); // phones: below the text
  if (!r.done) {
    actions.append(
      el("button", { title: "Remind me later", class: "btn-ghost btn-xs", type: "button", text: "Snooze", onclick: () => snooze(r) }),
      el("button", { title: r.repeat !== "none" ? "End this repeating reminder" : "Tick it off", class: "btn-ghost btn-xs", type: "button", text: r.repeat !== "none" ? "Stop" : "Done", onclick: () => done(r) }));
  } else {
    actions.append(el("button", { title: "Make it active again", class: "btn-ghost btn-xs", type: "button", text: "Reopen", onclick: () => reopen(r) }));
  }
  actions.append(el("button", { title: "Change text, time or repetition", class: "btn-ghost btn-xs", type: "button", text: "Edit", onclick: () => edit(r) }),
    el("button", { title: "Delete this reminder on all your devices (asks first)", class: "btn-ghost btn-xs text-bad", type: "button", text: "Delete", onclick: () => remove(r) }));
  return el("div", { class: `card px-3 py-2.5 flex flex-wrap items-start gap-x-3 gap-y-1 sm:flex-nowrap animate-rise ${r.done ? "opacity-60" : ""}`, role: "listitem" },
    el("span", { class: `mt-1 size-2.5 rounded-full shrink-0 ${r.urgent ? "bg-bad" : r.status === "upcoming" ? "bg-brand-400" : "bg-surface-3"}` }),
    el("div", { class: "min-w-0 flex-1" },
      el("div", { class: "font-medium break-words", text: r.text }),
      el("div", { class: "mt-0.5 text-xs text-ink-muted", text: `${r.description} · ${relative(r.due_at)}` }),
      el("div", { class: "mt-1 flex flex-wrap gap-1.5 text-[11px]" },
        slabel ? el("span", { class: `badge ${scls}`, text: slabel }) : null,
        r.repeat !== "none" ? el("span", { class: "badge", text: `repeats ${r.repeat_label}` }) : null,
        r.urgent ? el("span", { class: "badge badge-bad", text: "urgent" }) : null,
        r.source_chat_id ? el("a", { title: "Open the chat this reminder came from", class: "badge badge-brand", href: `/chat/${r.source_chat_id}`, text: "from a chat" }) : null)),
    actions);
}

const list = liveList({
  container: $("#reminders-list"), url: "/api/reminders", render: row, entity: "reminder", params, limit: 40,
  empty: "No reminders here.",
  onLoaded: (page) => {
    for (const [k, v] of Object.entries(page.counts || {})) {
      const c = $(`[data-count="${k}"]`);
      if (c) c.textContent = v ? `(${v})` : "";
    }
  },
});
setInterval(() => list.reload(), 60000);  // keep "in 5 min" fresh

async function snooze(r) {
  const choice = await dialog({ title: "Snooze reminder", message: r.text,
    actions: [{ label: "Cancel", value: null, kind: "ghost" }, { label: "10 min", value: "10" }, { label: "1 hour", value: "60" },
      { label: "Tomorrow 9:00", value: "tomorrow at 9am" }, { label: "Other…", value: "other", kind: "primary" }] });
  if (!choice) return;
  let body = /^\d+$/.test(choice) ? { minutes: Number(choice) } : { until: choice };
  if (choice === "other") {
    const r2 = await dialog({ title: "Snooze until…", input: { label: "When", placeholder: "in 3 hours / friday 8am", required: true },
      actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Snooze", value: true, kind: "primary" }] });
    if (!r2 || typeof r2 !== "object") return;
    body = { until: r2.value };
  }
  try { await api.post(`/api/reminders/${r.id}/snooze`, { ...body, tz: TZ }); toast("Snoozed", { level: "success", timeout: 2000 }); }
  catch (e) { toast(e.message, { level: "error" }); }
}

async function done(r) {
  try { await api.post(`/api/reminders/${r.id}/done`, {}); }
  catch (e) { toast(e.message, { level: "error" }); }
}

async function reopen(r) {
  try { await api.patch(`/api/reminders/${r.id}`, { done: false, tz: TZ }); }
  catch (e) { toast(e.message, { level: "error" }); }
}

async function remove(r) {
  if (!(await confirmDialog("Delete this reminder?", `“${r.text}” will be removed on every device.`, { danger: true, okLabel: "Delete" }))) return;
  try { await api.del(`/api/reminders/${r.id}`); } catch (e) { toast(e.message, { level: "error" }); }
}

async function edit(r) {
  const text = el("input", { title: "What you want to be reminded of", class: "input", maxlength: "1000", "aria-label": "Text" });
  text.value = r.text;
  const when = el("input", { title: "A new time, e.g. friday 14:00. Empty = keep it", class: "input", maxlength: "300", placeholder: `keep: ${r.description}`, "aria-label": "When" });
  const repeat = el("select", { title: "How often it comes back", class: "input", "aria-label": "Repeat" },
    [["", "keep"], ["none", "once"], ["daily", "daily"], ["weekdays", "weekdays"], ["weekly", "weekly"], ["monthly", "monthly"], ["yearly", "yearly"], ["hourly", "hourly"]]
      .map(([v, l]) => el("option", { value: v, text: l })));
  const hint = el("p", { class: "text-xs text-ink-muted min-h-4" });
  when.addEventListener("input", debounce(async () => {
    if (!when.value.trim()) { hint.textContent = ""; return; }
    const p = await api.post("/api/reminders/parse", { when: when.value, tz: TZ }).catch(() => null);
    hint.textContent = p ? (p.ok ? `→ ${p.description}` : p.error) : "";
  }, 400));
  const body = el("div", { class: "space-y-2" }, el("label", { class: "label", text: "Remind me to" }), text,
    el("label", { class: "label", text: "When (leave empty to keep)" }), when, hint, el("label", { class: "label", text: "Repeat" }), repeat);
  const ok = await dialog({ title: "Edit reminder", body, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Save", value: true, kind: "primary" }] });
  if (ok !== true) return;
  const payload = { text: text.value.trim(), tz: TZ };
  if (when.value.trim()) payload.when = when.value.trim();
  if (repeat.value) payload.repeat = repeat.value;
  try { await api.patch(`/api/reminders/${r.id}`, payload); toast("Saved", { level: "success", timeout: 2000 }); }
  catch (e) { toast(e.message, { level: "error", title: "Not saved" }); }
}

// ------------------------------------------------------------------ quick add with live preview
const preview = $("#rem-preview");
const sentence = $("#rem-sentence");
sentence.addEventListener("input", debounce(async () => {
  const v = sentence.value.trim();
  if (v.length < 4) { preview.textContent = ""; return; }
  const p = await api.post("/api/reminders/parse", { sentence: v, tz: TZ }).catch(() => null);
  if (!p) { preview.textContent = ""; return; }
  preview.classList.toggle("text-bad", !p.ok);
  preview.textContent = p.ok ? `→ “${p.text}” · ${p.description}` : p.error;
}, 400));

$("#rem-quick").addEventListener("submit", async (e) => {
  e.preventDefault();
  e.stopPropagation(); // AJAX form: keep boot.js from disabling the button permanently
  const v = sentence.value.trim();
  if (!v) return;
  const btn = e.submitter || $("#rem-quick button[type=submit]");
  btn.disabled = true;
  try {
    const r = await api.post("/api/reminders", { sentence: v, tz: TZ });
    sentence.value = ""; preview.textContent = "";
    toast(`${r.text} - ${r.description}`, { title: "Reminder set", level: "success" });
  } catch (err) { toast(err.message, { level: "error", title: "Not set" }); }
  finally { btn.disabled = false; }
});

$("#rem-add-fields").addEventListener("click", async () => {
  const text = $("#rem-text").value.trim();
  const when = $("#rem-when").value.trim();
  if (!text || !when) { toast("Fill in what and when.", { level: "warn" }); return; }
  const payload = { text, when, tz: TZ };
  if ($("#rem-repeat").value) payload.repeat = $("#rem-repeat").value;
  try {
    const r = await api.post("/api/reminders", payload);
    $("#rem-text").value = ""; $("#rem-when").value = "";
    toast(`${r.text} - ${r.description}`, { title: "Reminder set", level: "success" });
  } catch (err) { toast(err.message, { level: "error", title: "Not set" }); }
});

$$("[data-status]").forEach((b) => b.addEventListener("click", () => {
  $$("[data-status]").forEach((x) => { x.setAttribute("aria-selected", String(x === b)); x.classList.toggle("text-brand-400", x === b); });
  params.status = b.dataset.status;
  list.setParams(params);
}));
$("[data-status='upcoming']").classList.add("text-brand-400");
$("#rem-clear").addEventListener("click", async () => {
  if (!(await confirmDialog("Delete all finished reminders?", "Every reminder marked done is removed on every device.", { danger: true, okLabel: "Delete done" }))) return;
  try { const r = await api.post("/api/reminders/clear-done", {}); toast(`${r.deleted} deleted`, { level: "success" }); }
  catch (e) { toast(e.message, { level: "error" }); }
});
onSync("reminder", ({ action, data }) => {
  if (action === "delivered" && data && document.visibilityState === "visible") {
    $(`#reminders-list [data-key="${data.id}"]`)?.classList.add("ring-2", "ring-brand-500/50");
  }
});

/* ------------------------------------------------------------------ right-click menus (menus.js) */
async function duplicate(r) {
  const body = { text: r.text, repeat: r.repeat, tz: TZ };
  if (Date.parse(r.due_at) > Date.now()) body.at = r.due_at;
  else {
    const when = await dialog({ title: "Duplicate reminder", message: r.text, input: { label: "When should the copy remind you?", value: "tomorrow at 9am", required: true },
      actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Duplicate", value: true, kind: "primary" }] });
    if (!when || typeof when !== "object") return;
    body.when = when.value;
  }
  try { const copy = await api.post("/api/reminders", body); toast(`${copy.text} - ${copy.description}`, { title: "Reminder duplicated", level: "success" }); }
  catch (e) { toast(e.message, { level: "error", title: "Not duplicated" }); }
}

contextMenu($("#reminders-list"), "[data-key]", (node) => {
  const r = shown.get(Number(node.dataset.key));
  if (!r) return null;
  return [
    { label: "Edit…", icon: "edit", action: () => edit(r) },
    r.done ? { label: "Reopen", icon: "undo", action: () => reopen(r) }
      : { label: r.repeat !== "none" ? "Stop repeating (done)" : "Done", icon: "check", action: () => done(r) },
    r.done ? null : { label: "Snooze…", icon: "clock", action: () => snooze(r) },
    { label: "Duplicate", icon: "duplicate", action: () => duplicate(r) },
    { label: "Copy text", icon: "copy", action: () => copyText(`${r.text} - ${r.description}`, "Reminder") },
    r.source_chat_id ? { label: "Open the chat it came from", icon: "chat", href: `/chat/${r.source_chat_id}` } : null,
    "-",
    { label: "Delete…", icon: "trash", danger: true, action: () => remove(r) },
  ];
}, { title: (node) => shown.get(Number(node.dataset.key))?.text || "Reminder" });
contextMenu($("#reminders-list"), null, (root, e) => (e.target.closest("[data-key]") ? null : [
  { label: "New reminder", icon: "plus", action: () => { sentence.scrollIntoView({ block: "center" }); sentence.focus(); } },
  { label: "Delete finished…", icon: "trash", danger: true, action: () => $("#rem-clear").click() },
  "-",
  { label: "Refresh", icon: "refresh", action: () => list.reload() },
]), { title: "Reminders" });
