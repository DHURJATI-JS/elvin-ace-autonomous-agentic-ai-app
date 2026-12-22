/*! Elvin Ace - contacts page: search, favourites, add/edit dialog, live sync across devices. */
import { api } from "../core/api.js";
import { $, confirmDialog, debounce, dialog, el, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { contextMenu, copyText } from "../menus.js";

const HANDLES = ($("#contacts-page").dataset.handles || "").split(",").filter(Boolean);
const params = {};
const countEl = $("#contacts-count");
const limitText = countEl.textContent.split("/")[1]?.trim() || "";

function initials(name) {
  return (name || "?").split(/\s+/).filter(Boolean).slice(0, 2).map((p) => p[0].toUpperCase()).join("");
}

const shown = new Map(); // id -> contact of a rendered card (right-click menus)

function card(c) {
  shown.set(c.id, c);
  const fav = el("button", { class: `btn-icon size-8 ${c.favorite ? "text-bad" : ""}`, type: "button", title: c.favorite ? "Unfavourite" : "Favourite", "aria-label": "Favourite" }, c.favorite ? "♥" : "♡");
  fav.addEventListener("click", () => api.patch(`/api/contacts/${c.id}`, { favorite: !c.favorite }).catch((e) => toast(e.message, { level: "error" })));
  const handles = Object.entries(c.handles || {});
  return el("div", { class: "card card-hover p-4 flex flex-col gap-2 animate-rise", role: "listitem" },
    el("div", { class: "flex items-center gap-3" },
      el("span", { class: "avatar shrink-0", text: initials(c.name) }),
      el("div", { class: "min-w-0 flex-1" },
        el("div", { class: "font-medium truncate", text: c.name }),
        el("div", { class: "text-xs text-ink-muted truncate", text: c.email || c.phone || "no e-mail / phone" })),
      fav),
    c.phone && c.email ? el("div", { class: "text-xs text-ink-muted", text: c.phone }) : null,
    handles.length ? el("div", { class: "flex flex-wrap gap-1" }, handles.map(([k, v]) => el("span", { class: "badge", text: `${k}: ${v}` }))) : null,
    (c.tags || []).length || c.blocked ? el("div", { class: "flex flex-wrap gap-1" },
      c.blocked ? el("span", { class: "badge badge-bad", text: "blocked" }) : null,
      (c.tags || []).map((t) => el("span", { class: "badge badge-brand", text: `#${t}` }))) : null,
    c.notes ? el("p", { class: "text-xs text-ink-muted line-clamp-2 whitespace-pre-wrap", text: c.notes }) : null,
    el("div", { class: "mt-auto flex flex-wrap gap-1 pt-1" },
      c.email ? el("a", { title: "Write an e-mail to this person", class: "btn btn-sm", href: `/mail?compose=${encodeURIComponent(c.email)}`, text: "E-mail" }) : null,
      el("button", { title: "Change this contact", class: "btn-ghost btn-xs", type: "button", text: "Edit", onclick: () => editor(c) }),
      el("button", { title: "Delete this contact on all your devices (asks first)", class: "btn-ghost btn-xs text-bad", type: "button", text: "Delete", onclick: () => remove(c) })));
}

const list = liveList({
  container: $("#contacts-list"), url: "/api/contacts", render: card, entity: "contact", params, limit: 30,
  empty: "No contacts yet.",
  onLoaded: (page) => { if (typeof page.total === "number") countEl.textContent = `${page.total} / ${limitText}`; },
});

function field(label, value, attrs = {}) {
  const input = el(attrs.textarea ? "textarea" : "input", { class: "input", ...attrs, textarea: undefined, "aria-label": label });
  input.value = value || "";
  return [el("label", { class: "label", text: label }), input, input];
}

async function editor(c = null) {
  const [lName, name] = field("Name", c?.name, { maxlength: "300", required: true });
  const [lEmail, email] = field("E-mail", c?.email, { maxlength: "300", type: "email" });
  const [lPhone, phone] = field("Phone", c?.phone, { maxlength: "60" });
  const [lTags, tags] = field("Tags (comma separated)", (c?.tags || []).join(", "), { maxlength: "400" });
  const [lNotes, notes] = field("Notes", c?.notes, { textarea: true, rows: "3", maxlength: "5000" });
  const fav = el("input", { title: "Favourites are easy to find and count as trusted", type: "checkbox", class: "accent-brand-500" });
  fav.checked = !!c?.favorite;
  const handleInputs = {};
  const handleRows = HANDLES.filter((k) => ["whatsapp", "telegram", "signal", "instagram", "x"].includes(k)).map((k) => {
    const inp = el("input", { title: `Name or number on ${k}`, class: "input h-9", maxlength: "120", placeholder: k === "whatsapp" ? "+49 170 1234567" : "@handle", "aria-label": k });
    inp.value = c?.handles?.[k] || "";
    handleInputs[k] = inp;
    return el("label", { class: "grid grid-cols-[90px_1fr] items-center gap-2 text-xs" }, el("span", { class: "text-ink-muted", text: k }), inp);
  });
  const body = el("div", { class: "space-y-2" }, lName, name, el("div", { class: "grid sm:grid-cols-2 gap-2" },
    el("div", {}, lEmail, email), el("div", {}, lPhone, phone)),
    el("div", { class: "label", text: "Messenger handles" }), ...handleRows, lTags, tags, lNotes, notes,
    el("label", { class: "flex items-center gap-2 text-sm" }, fav, "Favourite"));
  // Re-opened with the problem shown (same inputs, nothing typed is lost) until it saves or the user cancels.
  let problem = null;
  for (;;) {
    const content = problem ? el("div", { class: "space-y-2" }, el("div", { class: "alert alert-error text-sm", text: problem }), body) : body;
    const ok = await dialog({ title: c ? "Edit contact" : "New contact", body: content,
      actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: c ? "Save" : "Add", value: true, kind: "primary" }] });
    if (ok !== true) return;
    const handles = {};
    for (const [k, inp] of Object.entries(handleInputs)) if (inp.value.trim()) handles[k] = inp.value.trim();
    const payload = { name: name.value.trim(), email: email.value.trim(), phone: phone.value.trim(), tags: tags.value,
      notes: notes.value, favorite: fav.checked, handles };
    if (!payload.name) { problem = "A name is required."; continue; }
    try {
      if (c) await api.patch(`/api/contacts/${c.id}`, payload);
      else await api.post("/api/contacts", payload);
      toast(c ? "Contact saved" : "Contact added", { level: "success", timeout: 2000 });
      return;
    } catch (e) { problem = `Not saved: ${e.message}`; }
  }
}

async function remove(c) {
  if (!(await confirmDialog("Delete this contact?", `${c.name} will be removed on every device.`, { danger: true, okLabel: "Delete" }))) return;
  try { await api.del(`/api/contacts/${c.id}`); } catch (e) { toast(e.message, { level: "error" }); }
}

function toggle(btn, key) {
  btn.addEventListener("click", () => {
    const on = btn.getAttribute("aria-pressed") !== "true";
    btn.setAttribute("aria-pressed", String(on));
    btn.classList.toggle("text-brand-400", on);
    if (on) params[key] = true; else delete params[key];
    list.setParams(params);
  });
}

$("#contacts-search").addEventListener("input", debounce((e) => { params.q = e.target.value.trim(); list.setParams(params); }, 300));
toggle($("#contacts-fav"), "favorite");
toggle($("#contacts-blocked"), "blocked");
$("#contact-new").addEventListener("click", () => editor(null));

/* ------------------------------------------------------------------ right-click menus (menus.js) */
async function setFavorite(c, favorite) {
  try { await api.patch(`/api/contacts/${c.id}`, { favorite }); } catch (e) { toast(e.message, { level: "error" }); }
}

async function duplicate(c) {
  try {
    await api.post("/api/contacts", { name: `${c.name} (copy)`.slice(0, 300), email: c.email || null, phone: c.phone || null, notes: c.notes || null,
      handles: c.handles || {}, tags: c.tags || [], favorite: false });
    toast("Contact duplicated", { level: "success", timeout: 2000 });
  } catch (e) { toast(e.message, { level: "error", title: "Not duplicated" }); }
}

contextMenu($("#contacts-list"), "[data-key]", (node) => {
  const c = shown.get(Number(node.dataset.key));
  if (!c) return null;
  return [
    { label: "Edit…", icon: "edit", action: () => editor(c) },
    c.email ? { label: "Write an e-mail", icon: "mail", href: `/mail?compose=${encodeURIComponent(c.email)}` } : null,
    c.email ? { label: "Copy e-mail address", icon: "copy", action: () => copyText(c.email, "E-mail address") } : null,
    c.phone ? { label: "Copy phone number", icon: "copy", action: () => copyText(c.phone, "Phone number") } : null,
    { label: "Favourite", icon: "heart", checked: !!c.favorite, action: () => setFavorite(c, !c.favorite) },
    { label: "Duplicate", icon: "duplicate", action: () => duplicate(c) },
    "-",
    { label: "Delete…", icon: "trash", danger: true, action: () => remove(c) },
  ];
}, { title: (node) => shown.get(Number(node.dataset.key))?.name || "Contact" });
contextMenu($("#contacts-list"), null, (root, e) => (e.target.closest("[data-key]") ? null : [
  { label: "New contact…", icon: "plus", action: () => editor(null) },
  { label: "Refresh", icon: "refresh", action: () => list.reload() },
]), { title: "Contacts" });
