/*! Elvin Ace - api-access.js: API keys for other apps - create (the key is shown once), policy, use against the
    limits, memories, revoke - and the API log with filters, search by meaning and questions to the AI. */
import { api, qs } from "../core/api.js";
import { $, el, dialog, confirmDialog, toast, timeAgo, fmtBytes, smooth } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { onSync } from "../core/realtime.js";
import { setMarkdown } from "../core/md.js";

const options = await api.get("/api/api-keys/options");
const EXEC_HELP = {
  none: "The AI only answers. Files sent with a message are read for it.",
  read: "It may look things up with tools that only read.",
  actions: "It may also act: create files, search the web, control devices... Risky steps still ask you here first.",
};

/* ------------------------------------------------------------ policy form */
function checks(choices, selected, name) {
  const boxes = Object.entries(choices).map(([value, label]) => {
    const input = el("input", { type: "checkbox", value, class: "size-4 accent-brand-500", checked: selected.includes(value) });
    return el("label", { class: "flex items-center gap-2 text-sm", title: `${name}: ${label}` }, input, el("span", { text: label }));
  });
  const node = el("div", { class: "grid gap-1.5 sm:grid-cols-2" }, boxes);
  return { node, read: () => [...node.querySelectorAll("input:checked")].map((i) => i.value) };
}

function group(title, help, ...body) {
  return el("fieldset", { class: "space-y-2 border-t border-line pt-3" }, el("legend", { class: "font-medium text-sm pr-2", text: title }),
    help ? el("p", { class: "text-xs text-ink-muted", text: help }) : null, ...body);
}

function localTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

function policyForm(p, chats = []) {
  const send = checks(options.payload_types, p.send_types, "The app may send");
  const receive = checks(options.payload_types, p.receive_types, "The app may receive");
  const memory = checks(options.memory_kinds, p.memory_kinds, "The AI may read");
  const areas = checks(options.data_areas, p.data_areas, "The AI's tools may use");
  const run = el("div", { class: "space-y-1.5" }, Object.entries(options.exec_permissions).map(([value, label]) => el("label", { class: "flex items-start gap-2 text-sm", title: label },
    el("input", { type: "radio", name: "exec", value, class: "mt-1 size-4 accent-brand-500", checked: p.exec_permission === value }),
    el("span", {}, el("span", { class: "font-medium", text: label }), el("span", { class: "block text-xs text-ink-muted", text: EXEC_HELP[value] })))));
  const number = (name, label, title) => {
    const input = el("input", { type: "number", min: 1, class: "input h-9", placeholder: String(options.defaults[name]), title });
    input.value = p[name] ?? "";
    return [el("label", { class: "space-y-1" }, el("span", { class: "label", text: label }), input), () => (input.value === "" ? null : Number(input.value))];
  };
  const [minute, readMinute] = number("per_minute", "Requests per minute", "Empty = the default");
  const [day, readDay] = number("per_day", "Requests per day (UTC)", "Empty = the default");
  const [atOnce, readAtOnce] = number("max_concurrent", "In progress at once", "Replies still being written count. Empty = the default");
  const ips = el("textarea", { class: "input min-h-16 font-mono text-xs", rows: 2, placeholder: "203.0.113.7\n203.0.113.0/24", title: "One address or network per line. Empty = any address" });
  ips.value = (p.ip_allowlist || []).join("\n");
  const expires = el("input", { type: "datetime-local", class: "input h-9", title: "The key stops working at this time. Empty = never" });
  expires.value = localTime(p.expires_at);
  const bound = el("input", { type: "checkbox", class: "size-4 accent-brand-500", checked: p.bound, title: "The app can only use one chat and cannot start others" });
  const chatSel = el("select", { class: "input h-9 max-w-xs", title: "The only chat this key may use" }, chats.map((c) => el("option", { value: c.id, text: `${c.title} (${c.messages} messages)` })));
  if (p.bound_chat_id) chatSel.value = String(p.bound_chat_id);
  const node = el("div", { class: "space-y-4" },
    group("The app may send", "Every file is checked against its checksum and scanned for viruses.", send.node),
    group("The app may receive", "Replies, and files you or the AI put into its chat.", receive.node),
    group("What its AI may run", "", run),
    group("Your memory", "The AI has its own memory for this key. Tick what it may also read (never change) of yours - nothing means none.", memory.node),
    group("Your other data", "What its tools may touch besides the files of its own chat. Only matters when tools are allowed above.", areas.node),
    group("Chats", "", el("label", { class: "flex items-center gap-2 text-sm" }, bound, el("span", { text: "Bind the key to one chat (a chat named by the app is ignored)" })), chats.length ? chatSel : null),
    group("Limits", "", el("div", { class: "grid gap-2 sm:grid-cols-3" }, minute, day, atOnce),
      el("label", { class: "space-y-1 block" }, el("span", { class: "label", text: "Allowed IP addresses" }), ips),
      el("label", { class: "space-y-1 block" }, el("span", { class: "label", text: "Expires" }), expires)));
  return { node, read: () => ({
    send_types: send.read(), receive_types: receive.read(), exec_permission: node.querySelector("input[name=exec]:checked")?.value || "none",
    memory_kinds: memory.read(), data_areas: areas.read(), bound: bound.checked, ...(chats.length ? { bound_chat_id: Number(chatSel.value) } : {}),
    per_minute: readMinute(), per_day: readDay(), max_concurrent: readAtOnce(),
    ip_allowlist: ips.value.split(/[\s,;]+/).filter(Boolean), expires_at: expires.value ? new Date(expires.value).toISOString() : null }) };
}

/* Show a form until it was saved or given up: a refused value never loses what was typed. */
async function formDialog(title, form, okLabel, save) {
  for (;;) {
    const choice = await dialog({ title, wide: true, dismissable: false, body: form.node, actions: [{ label: "Cancel", value: "cancel", kind: "ghost" }, { label: okLabel, value: "save", kind: "primary" }] });
    if (choice !== "save") return null;
    try { return await save(form.read()); } catch (e) { toast(e.message, { level: "error", title: "Not saved" }); }
  }
}

/* ------------------------------------------------------------ keys */
async function copy(text) {
  try { await navigator.clipboard.writeText(text); toast("Copied.", { level: "success" }); } catch { toast("Copy failed - select the text and copy it by hand.", { level: "warn" }); }
}

async function newKey() {
  const name = el("input", { class: "input", maxlength: 80, placeholder: "e.g. Phone app, web shop, home automation", "aria-label": "Name of the app", title: "The app that will use this key - its chat gets this name" });
  const form = policyForm({ send_types: ["text", "images", "documents", "spreadsheets", "code"], receive_types: ["text", "images", "documents", "spreadsheets", "code"], exec_permission: "none", memory_kinds: [], data_areas: [], bound: false, ip_allowlist: [] });
  form.node.prepend(el("label", { class: "block space-y-1" }, el("span", { class: "label", text: "Name of the app" }), name));
  const made = await formDialog("New API key", form, "Create key", (policy) => api.post("/api/api-keys", { name: name.value.trim(), policy }));
  if (!made) return;
  const sample = `curl ${made.base_url}/messages \\\n  -H "Authorization: Bearer ${made.key}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"text": "Hello", "wait": 60}'`;
  const copyBtn = el("button", { class: "btn btn-sm", type: "button", title: "Copy the key to the clipboard", text: "Copy key" });
  copyBtn.addEventListener("click", () => copy(made.key));
  await dialog({ title: `API key “${made.item.name}” created`, tone: "warn", wide: true, dismissable: false,
    body: el("div", { class: "space-y-3" }, el("p", { class: "text-warn", text: made.notice }),
      el("code", { class: "block break-all rounded-xl bg-surface-2 p-3 text-sm select-all", text: made.key }), copyBtn,
      el("p", { class: "text-xs", text: "Example:" }), el("pre", { class: "rounded-xl bg-[#0b0d14] text-[#dfe3f0] p-3 text-xs whitespace-pre-wrap break-all", text: sample }),
      el("p", { class: "text-xs text-ink-muted" }, "All calls are described in the ", el("a", { title: "Every call with an example", class: "underline", href: "/help/api", text: "API reference" }), ".")),
    actions: [{ label: "I copied it", value: true, kind: "primary" }] });
}

async function editPolicy(k) {
  let chats = [];
  try { chats = (await api.get(`/api/api-keys/${k.id}/chats`)).items; } catch (e) { toast(e.message, { level: "error" }); return; }
  const form = policyForm(k.policy, chats);
  const saved = await formDialog(`Policy of “${k.name}”`, form, "Save policy", (values) => api.put(`/api/api-keys/${k.id}/policy`, values));
  if (saved) toast("Policy saved. It applies to the key and its chats at once.", { level: "success" });
}

async function showMemories(k) {
  const box = el("div", {});
  const list = liveList({ container: box, url: `/api/api-keys/${k.id}/memories`, empty: "Nothing remembered for this key yet.", render: (m) => {
    const del = el("button", { class: "btn-ghost btn-xs", type: "button", title: "Delete this memory of the key", text: "Delete" });
    del.addEventListener("click", async () => { try { await api.del(`/api/api-keys/${k.id}/memories/${m.id}`); list.reload(); } catch (e) { toast(e.message, { level: "error" }); } });
    return el("div", { class: "flex items-start gap-2 border-b border-line py-2 text-sm" }, el("span", { class: "badge", text: m.category }), el("span", { class: "flex-1 break-words", text: m.content }), del);
  } });
  await dialog({ title: `What the AI remembers for “${k.name}”`, wide: true, message: "Only this key's chats use these. Your own memories are on the Memory page.", body: box, actions: [{ label: "Close", value: true }] });
  list.destroy();
}

function meter(label, u, title) {
  const share = Math.min(1, u.used / Math.max(1, u.max));
  const fill = el("div", { class: `h-full rounded-full ${share >= 0.9 ? "bg-bad" : share >= 0.7 ? "bg-warn" : "bg-brand-500"}` });
  fill.style.width = `${Math.round(share * 100)}%`;
  return el("div", { class: "min-w-0", title }, el("div", { class: "flex justify-between gap-2 text-[11px] text-ink-muted" }, el("span", { text: label }), el("span", { class: "tabular-nums", text: `${u.used} / ${u.max}` })),
    el("div", { class: "mt-1 h-1.5 overflow-hidden rounded-full bg-surface-3", role: "meter", "aria-valuemin": 0, "aria-valuemax": u.max, "aria-valuenow": u.used, "aria-label": `${label}: ${u.used} of ${u.max}` }, fill));
}

function keyCard(k) {
  const btn = (text, title, fn, cls = "btn btn-sm") => { const b = el("button", { class: cls, type: "button", title, text }); b.addEventListener("click", fn); return b; };
  const revoke = () => confirmDialog(`Revoke “${k.name}”?`, "The app is locked out at once. This cannot be undone. Its chat stays and can be deleted afterwards.", { danger: true, okLabel: "Revoke key" })
    .then((ok) => ok && api.post(`/api/settings/api-keys/${k.id}/revoke`, {}).then(() => toast("Key revoked.", { level: "success" })).catch((e) => toast(e.message, { level: "error" })));
  const remove = () => confirmDialog(`Remove “${k.name}” from the list?`, "Its policy and what the AI remembered for it are deleted. Its chats stay, without any permission, until you delete them.", { okLabel: "Remove" })
    .then((ok) => ok && api.del(`/api/settings/api-keys/${k.id}`).catch((e) => toast(e.message, { level: "error" })));
  const p = k.policy;
  return el("article", { class: "card p-4 space-y-3", dataset: { keyId: k.id } },
    el("div", { class: "flex flex-wrap items-center gap-2" },
      el("span", { class: k.revoked ? "badge badge-bad" : "badge badge-ok", text: k.revoked ? "✕ revoked" : "● active" }),
      el("span", { class: "font-medium break-words", text: k.name }), el("code", { class: "text-xs text-ink-muted", text: `${k.prefix}…` }),
      el("span", { class: "ml-auto text-xs text-ink-faint", text: `last used ${k.last_used_at ? timeAgo(k.last_used_at) : "never"}` })),
    el("p", { class: "text-sm", title: "What the AI may do in this key's chats" }, `${p.text.charAt(0).toUpperCase()}${p.text.slice(1)}.`),
    el("p", { class: "text-xs text-ink-muted", text: [`Sends ${p.send_types.map((t) => options.payload_types[t]).join(", ")}`, p.bound ? "bound to one chat" : "", p.ip_allowlist?.length ? `only from ${p.ip_allowlist.join(", ")}` : "", p.expires_at ? `expires ${new Date(p.expires_at).toLocaleString()}` : ""].filter(Boolean).join(" · ") }),
    !k.revoked && p.chosen === false ? el("p", { class: "text-xs text-warn", text: "Nobody chose a policy for this key yet: here it may only exchange text, but through the older /v1 API its “elvin-agent” model still uses all your memories. Save a policy to limit both." }) : null,
    k.usage ? el("div", { class: "grid gap-3 sm:grid-cols-3" }, meter("This minute", k.usage.minute, "Requests in the running minute"), meter("Today", k.usage.day, "Requests since midnight UTC"), meter("In progress", k.usage.running, "Open requests and replies still being written")) : null,
    el("div", { class: "flex flex-wrap gap-1.5" },
      !k.revoked ? btn("Edit policy", "Change what this key may do, its limits and its expiry", () => editPolicy(k)) : null,
      btn(`Memories (${k.memories})`, "What the AI remembers for this key - only its chats use it", () => showMemories(k)),
      btn("Calls", "Show only this key's calls in the log below", () => { $("#f-key").value = String(k.id); loadLog(true); $("#log").scrollIntoView({ behavior: smooth() }); }),
      !k.revoked ? btn("Revoke", "Lock the app out at once", revoke, "btn-ghost btn-sm text-bad") : btn("Remove", "Remove the revoked key from this list", remove, "btn-ghost btn-sm")));
}

const keys = liveList({ container: $("#keys"), url: "/api/api-keys", render: keyCard, entity: "api_key", empty: "No API keys yet. Create one for each app that may talk to Elvin.",
  onLoaded: (_, items) => {
    const active = [...items.values()].filter((i) => !i.item.revoked).length;
    $("#keys-limit").textContent = `${active} of ${options.max_active_keys} active`;
    const sel = $("#f-key");
    const chosen = sel.value;
    sel.replaceChildren(el("option", { value: "", text: "All keys" }), el("option", { value: "0", text: "No valid key" }), ...[...items.values()].map((i) => el("option", { value: i.item.id, text: i.item.name })));
    sel.value = chosen;
    const wanted = new URLSearchParams(location.search).get("key");
    if (wanted && !sel.dataset.opened) { sel.dataset.opened = "1"; const hit = items.get(wanted); if (hit) editPolicy(hit.item); }
  } });
$("#new-key").addEventListener("click", newKey);
setInterval(() => { if (!document.hidden && !document.querySelector(".dialog-backdrop")) keys.reload(); }, 30000); // the meters move on

/* ------------------------------------------------------------ log */
const val = (id) => $(id).value.trim();
const asIso = (v) => (v ? new Date(v).toISOString() : "");
const filters = () => ({ key_id: val("#f-key") === "" ? undefined : Number(val("#f-key")), status: val("#f-status"), code: val("#f-code"), ip: val("#f-ip"), since: asIso(val("#f-since")), until: asIso(val("#f-until")) });
let next = 0;

function logRow(c) {
  const bad = c.status >= 500 ? "badge-bad" : c.status >= 400 ? "badge-warn" : "badge-ok";
  const size = [c.bytes_in ? `${fmtBytes(c.bytes_in)} in` : "", c.bytes_out ? `${fmtBytes(c.bytes_out)} out` : ""].filter(Boolean).join(", ");
  const files = (c.files || []).map((f) => `${f.name} (${f.type}, ${fmtBytes(f.size)})`).join(", ");
  return el("tr", { class: "border-b border-line/60 align-top", dataset: { id: c.id } },
    el("td", { class: "py-2 pr-3 whitespace-nowrap text-xs", title: new Date(c.created_at).toLocaleString(), text: timeAgo(c.created_at) }),
    el("td", { class: "py-2 pr-3", text: c.key_name || "no valid key" }),
    el("td", { class: "py-2 pr-3 font-mono text-xs break-all", text: `${c.method} ${c.path}` }),
    el("td", { class: "py-2 pr-3 whitespace-nowrap" }, el("span", { class: `badge ${bad}`, title: c.error_code || "Successful", text: `${c.status}${c.error_code ? ` ${c.error_code}` : ""}` })),
    el("td", { class: "py-2 pr-3 whitespace-nowrap text-xs tabular-nums", title: size, text: `${c.latency_ms} ms` }),
    el("td", { class: "py-2 pr-3 text-xs", text: c.ip }),
    el("td", { class: "py-2 text-xs text-ink-muted break-words min-w-48" }, c.summary, files ? el("div", { class: "text-ink-faint", text: `Files: ${files}` }) : null));
}

function showStats(s) {
  if (!s) return;
  const chip = (text, title) => el("span", { class: "chip", title, text });
  $("#log-stats").replaceChildren(chip(`${s.calls} calls`, "Calls the filters match"), chip(`${s.failed} with an error`, "Status 400 and above"),
    ...s.by_error.slice(0, 5).map((e) => chip(`${e.value}: ${e.calls}`, "Calls with this error code")), ...s.by_ip.slice(0, 3).map((i) => chip(`${i.value}: ${i.calls}`, "Calls from this address")));
}

async function loadLog(reset) {
  const body = $("#log-rows");
  if (reset) { next = 0; body.replaceChildren(); }
  try {
    const page = await api.get(`/api/api-logs${qs({ ...filters(), q: val("#f-q"), offset: next, limit: 50 })}`);
    page.items.forEach((c) => body.append(logRow(c)));
    next = page.next_offset;
    $("#log-more").classList.toggle("hidden", next === null);
    if (reset) showStats(page.stats);
    if (!body.childElementCount) body.append(el("tr", {}, el("td", { colspan: 7, class: "py-6 text-center text-sm text-ink-muted", text: "No calls match." })));
    $("#log-kept").textContent = `the newest ${Number(page.kept).toLocaleString()} calls are kept`;
  } catch (e) { toast(e.message, { level: "error" }); }
}
$("#log-filters").addEventListener("submit", (e) => { e.preventDefault(); e.stopPropagation(); loadLog(true); });
$("#log-clear").addEventListener("click", () => { $("#log-filters").reset(); $("#ask-answer").classList.add("hidden"); loadLog(true); });
$("#log-refresh").addEventListener("click", () => loadLog(true));
$("#log-more").addEventListener("click", () => loadLog(false));
$("#log-ask").addEventListener("submit", async (e) => {
  e.preventDefault();
  e.stopPropagation();
  const question = val("#ask-q");
  if (question.length < 3) return;
  const box = $("#ask-answer");
  box.classList.remove("hidden");
  box.replaceChildren(el("div", { class: "skeleton h-12" }));
  try {
    const r = await api.post("/api/api-logs/ask", { question, ...filters() });
    const text = el("div", { class: "prose-chat text-sm" });
    setMarkdown(text, r.answer);
    box.replaceChildren(text, el("p", { class: "mt-2 text-[11px] text-ink-faint", text: `Answered from ${r.stats.calls} matching calls. The AI can be wrong - the calls below are the facts.` }));
    $("#log-rows").replaceChildren(...r.calls.slice().reverse().map(logRow));
    $("#log-more").classList.add("hidden");
    showStats(r.stats);
  } catch (err) { box.replaceChildren(el("div", { class: "alert alert-error text-sm", text: err.message })); }
});
onSync("api_log", () => loadLog(true));
loadLog(true);
