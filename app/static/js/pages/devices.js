/*! Elvin Ace - Devices page: This PC (the agent the server runs itself: pair / start / stop / unpair), paired
    agents / extensions (live status), control panel, command history (AJAX), browser sessions (sign out / block),
    pairing dialog with copyable commands, blocked list. */
import { api, qs } from "../core/api.js";
import { $, el, dialog, confirmDialog, promptDialog, toast, timeAgo, busy, debounce, smooth } from "../core/ui.js";
import { on, onSync } from "../core/realtime.js";
import { liveList } from "../core/list.js";
import { setMarkdown } from "../core/md.js";
import { saving } from "../core/saving.js";

const root = $("#devices-root");
const LIMITS = JSON.parse(root?.dataset.limits || "{}");
const S = {
  selected: Number(localStorage.getItem("elvin.devices.selected")) || null,
  devices: new Map(),
  mine: new Set(),
  jobs: new Set(),
  log: [],
};
const STATUS_TONE = { ok: "badge-ok", sent: "badge-brand", pending: "badge-brand", error: "badge-bad", refused: "badge-bad", timeout: "badge-warn", cancelled: "badge-warn" };

/* ------------------------------------------------------------------ helpers */
function fail(e) { toast(e.message || String(e), { level: "error" }); }
/** replaceChildren() turns null into the text "null": drop empty slots first. */
function fill(node, ...kids) { node.replaceChildren(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false)); }
function osGlyph(d) {
  const o = (d.os || "").toLowerCase();
  if (d.kind === "extension") return "EXT";
  return o.includes("win") ? "WIN" : o.includes("mac") || o.includes("darwin") ? "MAC" : o ? "LNX" : "?";
}
function statusBadge(d) {
  if (d.blocked) return el("span", { class: "badge badge-bad", text: "blocked" });
  return el("span", { class: `badge ${d.online ? "badge-ok" : ""}`, text: d.online ? "online" : "offline" });
}
function statsLine(d) {
  const s = d.info?.stats || {};
  const parts = [];
  if (typeof s.cpu === "number") parts.push(`CPU ${Math.round(s.cpu)}%`);
  if (typeof s.mem === "number") parts.push(`RAM ${Math.round(s.mem)}%`);
  if (typeof s.battery === "number") parts.push(`battery ${Math.round(s.battery)}%${s.charging ? " (charging)" : ""}`);
  const seen = d.online ? "connected" : d.last_seen_at ? `last seen ${timeAgo(d.last_seen_at)}` : "never connected";
  return [seen, ...parts].join(" · ");
}
async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); return true; }
  } catch { /* fall back below */ }
  const ta = el("textarea", { class: "fixed -left-[9999px] top-0", "aria-hidden": "true" });
  ta.value = text;
  document.body.append(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  ta.remove();
  return ok;
}
function kv(obj) {
  const box = el("dl", { class: "grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs" });
  for (const [k, v] of Object.entries(obj || {})) {
    if (v === null || v === undefined || v === "" || k === "message") continue;
    box.append(el("dt", { class: "text-ink-faint", text: k.replace(/_/g, " ") }),
      el("dd", { class: "text-ink break-words", text: typeof v === "object" ? JSON.stringify(v) : String(v) }));
  }
  return box;
}

/* ------------------------------------------------------------------ overview */
async function loadOverview() {
  try {
    const o = await api.get("/api/devices/overview");
    fill($("#overview"),
      el("span", { class: "chip", text: `${o.devices}/${o.limit} devices paired` }),
      el("span", { class: `chip ${o.online ? "text-ok" : ""}`, text: `${o.online} online` }),
      o.blocked ? el("span", { class: "chip text-bad", text: `${o.blocked} blocked` }) : null,
      el("span", { class: "chip", text: `${o.browsers_online} browser device(s) online` }),
      el("span", { class: "chip", text: `LAN only: ${o.lan_only ? "on" : "OFF"}` }),
      el("span", { class: "chip", text: `max ${o.commands_per_minute} commands/min` }));
  } catch { /* offline */ }
}

/* ------------------------------------------------------------------ Android phones (agent 1.6+) */
const PHONE_STATE = { device: "ready", unauthorized: "tap Allow on the phone", offline: "offline" };
function phonesBlock(d) {
  const phones = d.phones || [];
  if (!phones.length) return null;
  return el("ul", { class: "text-xs space-y-0.5", "aria-label": "Android phones connected to this computer" },
    phones.map((p) => el("li", { class: "flex items-center gap-1.5 min-w-0" },
      el("span", { class: `size-2 rounded-full shrink-0 ${p.state === "device" ? "bg-ok" : "bg-warn"}` }),
      el("span", { class: "font-medium truncate", text: p.model }),
      el("span", { class: "text-ink-faint", text: `${p.transport === "wifi" ? "Wi-Fi" : "USB"} · ${PHONE_STATE[p.state] || p.state}` }))));
}
async function phoneCommand(d, action, args) {
  const sent = await api.post(`/api/devices/${d.id}/commands`, { action, args });
  for (let i = 0; i < 90; i += 1) {
    const c = await api.get(`/api/devices/commands/${sent.id}`);
    if (!["sent", "pending"].includes(c.status)) return c;
    await new Promise((r) => setTimeout(r, 500));
  }
  return { status: "timeout", error: "the computer did not answer" };
}
async function pairPhone(d) {
  const host = await promptDialog("Pair a phone over Wi-Fi (1/3)", { label: "On the phone: Developer options → Wireless debugging → Pair device with pairing code. The address and port it shows:", value: "" });
  if (!host) return;
  const code = await promptDialog("Pair a phone over Wi-Fi (2/3)", { label: "The six-digit pairing code the phone shows:", value: "" });
  if (!code) return;
  const paired = await phoneCommand(d, "android_pair", { host: host.trim(), code: code.trim() });
  if (paired.status !== "ok") { toast(paired.error || "Pairing failed", { level: "warn" }); return; }
  const connect = await promptDialog("Pair a phone over Wi-Fi (3/3)", { label: "Paired. Now the address and port at the top of the Wireless debugging screen:", value: host.trim().split(":")[0] + ":" });
  if (!connect) return;
  const done = await phoneCommand(d, "android_connect", { host: connect.trim() });
  toast(done.status === "ok" ? "Phone connected - it shows here within half a minute" : (done.error || "Not connected"), { level: done.status === "ok" ? "success" : "warn" });
}

/* ------------------------------------------------------------------ device cards */
function deviceCard(d) {
  S.devices.set(d.id, d);
  const caps = (d.capabilities || []);
  const selected = S.selected === d.id;
  const card = el("article", { class: `card p-4 flex flex-col gap-3 transition ${selected ? "ring-2 ring-brand-500/60" : ""}` },
    el("div", { class: "flex items-start gap-3" },
      el("div", { class: "size-10 shrink-0 rounded-xl grid place-items-center bg-surface-2 text-[11px] font-bold tracking-wide text-brand-400", text: osGlyph(d) }),
      el("div", { class: "min-w-0 flex-1" },
        el("div", { class: "flex items-center gap-2 min-w-0" },
          el("span", { class: `size-2.5 rounded-full shrink-0 ${d.blocked ? "bg-bad" : d.online ? "bg-ok animate-pulse" : "bg-surface-3"}` }),
          el("span", { class: "font-medium truncate", text: d.name }),
          el("span", { class: "badge", text: d.kind }),
          d.this_pc ? el("span", { class: "badge badge-brand", text: "this PC" }) : null),
        el("div", { class: "text-xs text-ink-faint truncate", text: [d.os, d.hostname, d.last_ip].filter(Boolean).join(" · ") || "details arrive when it connects" })),
      statusBadge(d)),
    el("div", { class: "text-xs text-ink-muted", text: statsLine(d) }),
    phonesBlock(d),
    caps.length ? el("div", { class: "flex flex-wrap gap-1" },
      caps.slice(0, 8).map((c) => el("span", { class: "badge", text: c.replace(/_/g, " ") })),
      caps.length > 8 ? el("span", { class: "badge", text: `+${caps.length - 8}` }) : null) : null,
    d.blocked && d.blocked_reason ? el("div", { class: "text-xs text-bad", text: `Blocked: ${d.blocked_reason}` }) : null,
    el("div", { class: "mt-auto flex flex-wrap gap-1.5" }));
  const actions = card.lastElementChild;
  if (d.kind === "agent") {
    const control = el("button", { title: selected ? "The panel below controls this device" : "Show the controls for this device below", class: "btn btn-sm", type: "button", text: selected ? "Controlling" : "Control" });
    control.addEventListener("click", () => select(d.id));
    actions.append(control);
    if (caps.includes("android_pair") && d.online) {
      const pair = el("button", { title: "Connect an Android phone to this computer over Wi-Fi (wireless debugging, Android 11+)", class: "btn-ghost btn-xs", type: "button", text: "Pair a phone…" });
      pair.addEventListener("click", () => pairPhone(d).catch(fail));
      actions.append(pair);
    }
  } else {
    actions.append(el("a", { title: "This browser is used from the built-in browser's page", class: "btn btn-sm", href: "/browser", text: "Open Browser page" }));
  }
  const rename = el("button", { title: "Give the device another name. You can use it in chats", class: "btn-ghost btn-xs", type: "button", text: "Rename" });
  rename.addEventListener("click", async () => {
    const name = await promptDialog("Rename device", { label: "Name", value: d.name });
    if (name) saving(rename, () => api.patch(`/api/devices/${d.id}`, { name }), { saved: "Renamed" });
  });
  const block = el("button", { title: d.blocked ? "Let this device connect again" : "Disconnect this device and refuse it from now on", class: `btn-ghost btn-xs ${d.blocked ? "" : "text-bad"}`, type: "button", text: d.blocked ? "Unblock" : "Block" });
  block.addEventListener("click", () => (d.blocked ? unblockDevice(d) : blockDevice(d)));
  const remove = el("button", { title: "End the pairing. The device needs a new code to come back (asks first)", class: "btn-ghost btn-xs text-bad", type: "button", text: "Remove" });
  remove.addEventListener("click", () => removeDevice(d));
  actions.append(rename, block, remove);
  return card;
}

async function blockDevice(d) {
  const r = await dialog({ title: `Block ${d.name}?`, tone: "warn",
    message: `${d.name} is disconnected now and its token is refused until you unblock it here. Commands in progress are stopped.`,
    input: { label: "Reason (optional)", type: "text" },
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Block device", value: true, kind: "danger" }] });
  if (!r || typeof r !== "object") return;
  try { await api.post(`/api/devices/${d.id}/block`, { reason: r.value || "" }); toast(`${d.name} blocked`, { level: "success" }); } catch (e) { fail(e); }
}
async function unblockDevice(d) {
  try { await api.post(`/api/devices/${d.id}/unblock`, {}); toast(`${d.name} unblocked - it reconnects within 5 minutes`, { level: "success" }); } catch (e) { fail(e); }
}
async function removeDevice(d) {
  const ok = await confirmDialog(`Remove ${d.name}?`, `The device is unpaired: its token stops working immediately and the agent exits. Its command history and screenshots are deleted. Pair it again with a new code to reconnect.`, { danger: true, okLabel: "Remove device" });
  if (!ok) return;
  try { await api.del(`/api/devices/${d.id}`); toast(`${d.name} removed`, { level: "success" }); if (S.selected === d.id) select(null); } catch (e) { fail(e); }
}

const deviceList = liveList({
  container: $("#device-list"), url: "/api/devices", render: deviceCard, entity: "device", limit: 30,
  empty: "No devices paired yet - click “Add device”, run the command on the other computer, and it shows up here.",
  onLoaded: () => { fillDeviceSelects(); renderControl(); },
});

/* ------------------------------------------------------------------ This PC (the server's own agent) */
const THIS_PC_STATE = {
  not_paired: ["not paired", ""], starting: ["starting…", "badge-brand"], connecting: ["connecting…", "badge-brand"],
  online: ["online", "badge-ok"], stopped: ["stopped", "badge-warn"], blocked: ["blocked", "badge-bad"], error: ["error", "badge-bad"],
};
let thisPc = null;

function thisPcButton(label, cls, handler) {
  const b = el("button", { title: { "Pair this PC": "Let Elvin control the computer it runs on (asks for your approval)", Stop: "Stop the agent on this PC. The pairing stays", Start: "Start the agent on this PC", Unpair: "Remove this PC. Elvin cannot control it any more" }[label] || label, class: `btn btn-sm ${cls}`, type: "button", text: label });
  b.addEventListener("click", () => handler(b));
  return b;
}

function renderThisPc(s) {
  if (!s) return;
  thisPc = s;
  const [text, tone] = THIS_PC_STATE[s.state] || [s.state, ""];
  const badge = $("#this-pc-badge");
  badge.className = `badge ${tone}`;
  badge.textContent = text;
  const buttons = [];
  if (s.supported && !s.paired) buttons.push(thisPcButton("Pair this PC", "btn-primary", pairThisPc));
  if (s.paired && (s.running || s.online)) buttons.push(thisPcButton("Stop", "", stopThisPc));
  if (s.paired && !s.running && !s.online && s.state !== "blocked") buttons.push(thisPcButton("Start", "btn-primary", startThisPc));
  if (s.paired) buttons.push(thisPcButton("Unpair", "btn-ghost text-bad", unpairThisPc));
  fill($("#this-pc-actions"), buttons);
  const d = s.device;
  const facts = [
    ["Device", d ? d.name : `${s.name} (not paired yet)`],
    ["Status", d ? statsLine(d) : "Elvin cannot control this PC until you pair it."],
    ["Autostart", s.paired ? (s.enabled ? "on - starts with Elvin Ace" : "off - press Start to run it again") : "-"],
    ["Policy", s.policy_path],
  ];
  fill($("#this-pc-body"),
    !s.supported ? el("div", { class: "alert alert-warn text-xs mb-2", text: `Not available: ${s.unsupported_reason}` }) : null,
    s.error ? el("div", { class: "alert alert-error text-xs mb-2", text: s.error }) : null,
    el("dl", { class: "grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs" },
      facts.flatMap(([k, v]) => [el("dt", { class: "text-ink-faint", text: k }), el("dd", { class: "text-ink break-all", text: String(v || "") })])));
}

async function loadThisPc() {
  try { renderThisPc(await api.get("/api/devices/local")); } catch { /* offline */ }
}
const loadThisPcSoon = debounce(loadThisPc, 500);

async function thisPcCall(button, method, url, okText, body = {}) {
  busy(button, true);
  try {
    const r = method === "del" ? await api.del(url) : await api.post(url, body);
    renderThisPc(r.status);
    if (r.ok === false) toast(r.error || "Nothing was done.", { level: "error" });
    else toast(r.message || okText, { level: "success" });
  } catch (e) { fail(e); } finally { busy(button, false); }
}
async function pairThisPc(b) {
  const password = await promptDialog("Pair this PC?", {
    message: `Elvin Ace starts its own device agent on ${thisPc?.hostname || "this PC"} in the background (no window), pairs it and starts it with the app from now on. Its policy.json applies like on any device: power actions, Claude Code and stopping processes stay off, terminals are refused, and the AI still asks before sensitive actions. You can stop or unpair it here any time.`,
    label: "Your account password (this lets Elvin control this PC)", type: "password", okLabel: "Pair this PC" });
  if (password) await thisPcCall(b, "post", "/api/devices/local/pair", "This PC is paired.", { password });
}
async function startThisPc(b) { await thisPcCall(b, "post", "/api/devices/local/start", "This PC's agent is running."); }
async function stopThisPc(b) {
  const ok = await confirmDialog("Stop this PC's agent?", "Elvin can no longer control this PC until you press Start again (it stays paired; autostart is turned off).", { okLabel: "Stop" });
  if (ok) await thisPcCall(b, "post", "/api/devices/local/stop", "This PC's agent was stopped.");
}
async function unpairThisPc(b) {
  const ok = await confirmDialog("Unpair this PC?", "The agent stops, its device token is deleted and Elvin can no longer control this PC. Pair it again any time.", { danger: true, okLabel: "Unpair" });
  if (ok) await thisPcCall(b, "del", "/api/devices/local", "This PC was unpaired.");
}
onSync("local_agent", ({ data }) => renderThisPc(data));

on("device.status", (s) => {
  if (thisPc?.device?.id === s.id) loadThisPcSoon();
  const entry = deviceList.items.get(String(s.id));
  if (!entry) return;
  const d = { ...entry.item, online: s.online, blocked: s.blocked, last_seen_at: s.last_seen_at, info: { ...(entry.item.info || {}), stats: s.stats || entry.item.info?.stats } };
  const fresh = deviceCard(d);
  fresh.dataset.key = String(d.id);
  entry.node.replaceWith(fresh);
  entry.node = fresh;
  entry.item = d;
  if (S.selected === d.id) renderControlHeader();
  loadOverviewSoon();
});

function fillDeviceSelects() {
  const agents = [...S.devices.values()].filter((d) => d.kind === "agent");
  const ctl = $("#control-device");
  ctl.replaceChildren(el("option", { value: "", text: agents.length ? "choose a device…" : "no agents paired" }),
    ...agents.map((d) => el("option", { value: String(d.id), text: `${d.name}${d.online ? "" : " (offline)"}` })));
  ctl.value = S.selected && S.devices.has(S.selected) ? String(S.selected) : "";
  const hf = $("#history-filter");
  const current = hf.value;
  hf.replaceChildren(el("option", { value: "", text: "all devices" }),
    ...[...S.devices.values()].map((d) => el("option", { value: String(d.id), text: d.name })));
  hf.value = [...hf.options].some((o) => o.value === current) ? current : "";
}

function select(id) {
  S.selected = id;
  if (id) localStorage.setItem("elvin.devices.selected", String(id)); else localStorage.removeItem("elvin.devices.selected");
  deviceList.items.forEach((entry) => {
    const fresh = deviceCard(entry.item);
    fresh.dataset.key = String(entry.item.id);
    entry.node.replaceWith(fresh);
    entry.node = fresh;
  });
  fillDeviceSelects();
  renderControl();
  if (id) $("#control-card")?.scrollIntoView({ behavior: smooth(), block: "start" });
}
$("#control-device").addEventListener("change", (e) => select(Number(e.target.value) || null));

/* ------------------------------------------------------------------ control panel */
const out = { log: null, result: null, header: null };

function current() { return S.selected ? S.devices.get(S.selected) : null; }
function can(d, action) { return !(d.capabilities || []).length || d.capabilities.includes(action); }

function renderControlHeader() {
  const d = current();
  if (!out.header || !d) return;
  out.header.replaceChildren(
    el("span", { class: `size-2.5 rounded-full ${d.blocked ? "bg-bad" : d.online ? "bg-ok animate-pulse" : "bg-surface-3"}` }),
    el("span", { class: "font-medium", text: d.name }),
    el("span", { class: "text-xs text-ink-faint", text: `${d.os || "?"} · ${statsLine(d)}` }));
  root.querySelectorAll("[data-needs-online]").forEach((b) => {
    const why = d.blocked ? `${d.name} is blocked` : !d.online ? `${d.name} is offline`
      : !can(d, b.dataset.needsOnline) ? "Not available on this device (a package is missing there, or it is disabled in its policy.json)" : "";
    b.disabled = !!why;
    b.title = why;
  });
}

async function send(action, args, button) {
  const d = current();
  if (!d) return;
  busy(button, true);
  try {
    const res = await api.post(`/api/devices/${d.id}/commands`, { action, args });
    if (res.approval) toast(res.message || "Waiting for your approval", { title: "Approval needed", level: "warn" });
    else { S.mine.add(res.command.id); logLine(`→ ${res.command.label}…`, "step"); }
    return res;
  } catch (e) { fail(e); return null; } finally { busy(button, false); }
}

function logLine(message, level = "info") {
  if (!out.log) return;
  out.log.append(el("div", { class: `tline ${level === "error" ? "text-bad" : level === "ok" ? "text-ok" : level === "step" ? "text-accent" : ""}` },
    el("span", { class: "ts", text: new Date().toTimeString().slice(0, 8) }), el("span", { class: "msg break-all", text: message })));
  while (out.log.childElementCount > 80) out.log.firstElementChild.remove();
  out.log.scrollTop = out.log.scrollHeight;
}

function miniForm({ label, placeholder, button, action, needs, textarea = false, extra = null, onSubmit }) {
  const input = el(textarea ? "textarea" : "input", { class: "input", placeholder, rows: textarea ? 3 : undefined, "aria-label": label });
  const btn = el("button", { title: label, class: "btn btn-sm shrink-0", type: "submit", text: button, dataset: { needsOnline: needs || action } });
  const form = el("form", { class: "space-y-1.5" }, el("label", { class: "label", text: label }),
    el("div", { class: textarea ? "space-y-2" : "flex gap-2" }, input, textarea ? null : btn), extra, textarea ? el("div", { class: "flex justify-end" }, btn) : null);
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const value = input.value.trim();
    if (!value) { input.focus(); return; }
    const ok = await onSubmit(value, btn, form);
    if (ok) input.value = "";
  });
  return form;
}

function renderControl() {
  const box = $("#control");
  const d = current();
  if (!d || d.kind !== "agent") {
    box.replaceChildren(el("div", { class: "empty py-8", text: S.devices.size ? "Choose a device above (or click Control on a card) to send it commands." : "Pair a device first - click “Add device”." }));
    out.log = out.result = out.header = null;
    return;
  }
  out.header = el("div", { class: "flex flex-wrap items-center gap-2" });
  const quick = el("div", { class: "flex flex-wrap gap-1.5" });
  const quickBtn = (text, action, args) => {
    const b = el("button", { title: { screenshot: "Take a picture of the device's screen", ocr_screen: "Read the text on the device's screen", list_processes: "Show what runs on the device, the busiest first", system_info: "Show system, processor, memory and disks", network_info: "Show network adapters and addresses", system_logs: args.source === "agent" ? "Show the last lines of the Elvin agent's log" : "Show the last lines of the system log" }[action] || text, class: "btn btn-sm", type: "button", text, dataset: { needsOnline: action } });
    b.addEventListener("click", () => send(action, args, b));
    return b;
  };
  quick.append(quickBtn("Screenshot", "screenshot", {}), quickBtn("Read screen (OCR)", "ocr_screen", { limit: 150 }),
    quickBtn("Processes", "list_processes", { sort: "cpu", limit: 25 }), quickBtn("System info", "system_info", {}),
    quickBtn("Network (ipconfig)", "network_info", {}),
    quickBtn("System logs", "system_logs", { source: "system", lines: 60 }), quickBtn("Agent log", "system_logs", { source: "agent", lines: 80 }));

  const url = miniForm({ label: "Open a web page", placeholder: "https://…", button: "Open", action: "open_url",
    onSubmit: async (v, b) => !!(await send("open_url", { url: /^https?:\/\//i.test(v) ? v : `https://${v}` }, b)) });
  const yt = miniForm({ label: "Play on YouTube", placeholder: "lofi beats to study to", button: "Play", action: "open_url",
    onSubmit: async (v, b) => {
      busy(b, true);
      try {
        const r = await api.post(`/api/devices/${d.id}/youtube`, { query: v });
        S.mine.add(r.command.id);
        logLine(r.video ? `→ playing ${r.url}` : `→ no video picked automatically, opening YouTube results`, "step");
        return true;
      } catch (e) { fail(e); return false; } finally { busy(b, false); }
    } });
  const app = miniForm({ label: "Launch an app", placeholder: "Spotify, Notepad, Chrome, VS Code…", button: "Launch", action: "launch_app",
    onSubmit: async (v, b) => !!(await send("launch_app", { app: v }, b)) });
  const dbl = el("input", { title: "Click twice", type: "checkbox", class: "accent-brand-500" });
  const click = miniForm({ label: "Click text on the screen (OCR)", placeholder: "Sign in", button: "Click", action: "click_text",
    extra: el("label", { class: "flex items-center gap-1.5 text-xs text-ink-muted" }, dbl, "double-click"),
    onSubmit: async (v, b) => !!(await send("click_text", { text: v, double: dbl.checked }, b)) });
  const target = el("input", { title: "The text that is clicked before typing, e.g. the name of a field", class: "input", placeholder: "click this text first (optional), e.g. Search" , "aria-label": "Type into" });
  const enter = el("input", { title: "Press Enter after the text", type: "checkbox", class: "accent-brand-500" });
  const secret = el("input", { title: "Do not keep the typed text in the command history, e.g. for passwords", type: "checkbox", class: "accent-brand-500" });
  const type = miniForm({ label: "Type text", placeholder: "Text to type on the device…", button: "Type", action: "type_text", textarea: true,
    extra: el("div", { class: "grid gap-2 sm:grid-cols-[1fr_auto_auto] items-center" }, target,
      el("label", { class: "flex items-center gap-1.5 text-xs text-ink-muted" }, enter, "press Enter"),
      el("label", { class: "flex items-center gap-1.5 text-xs text-ink-muted" }, secret, "hide in history")),
    onSubmit: async (v, b) => {
      const args = { text: v };
      if (target.value.trim()) args.target = target.value.trim();
      if (enter.checked) args.enter = true;
      if (secret.checked) args.secret = true;
      return !!(await send("type_text", args, b));
    } });
  const hotkey = miniForm({ label: "Press keys", placeholder: "ctrl+s, alt+tab, cmd+space…", button: "Send", action: "hotkey",
    onSubmit: async (v, b) => !!(await send("hotkey", { keys: v.split("+").map((k) => k.trim()).filter(Boolean) }, b)) });
  const notify = miniForm({ label: "Show a notification", placeholder: "Dinner is ready!", button: "Notify", action: "notify",
    onSubmit: async (v, b) => !!(await send("notify", { title: "Elvin Ace", message: v }, b)) });

  const power = el("div", { class: "flex flex-wrap gap-1.5" });
  for (const [label, action] of [["Lock", "lock"], ["Sleep", "sleep"], ["Restart", "restart"], ["Shut down", "shutdown"]]) {
    const b = el("button", { title: `${label} this device. You approve it with your password first`, class: `btn btn-sm ${action === "shutdown" || action === "restart" ? "text-bad" : ""}`, type: "button", text: label, dataset: { needsOnline: "power" } });
    b.addEventListener("click", async () => {
      busy(b, true);
      try { await api.post(`/api/devices/${d.id}/power`, { action }); toast("Approve it in the dialog (password required). Nothing happens before that.", { title: `${label} ${d.name}?`, level: "warn" }); } catch (e) { fail(e); } finally { busy(b, false); }
    });
    power.append(b);
  }

  const folderKey = `elvin.devices.folder.${d.id}`;
  const folder = el("input", { title: "The folder Claude Code may work in. The device's policy.json must allow it", class: "input", placeholder: "Allow-listed folder on that device, e.g. C:\\code\\site", "aria-label": "Folder" });
  folder.value = localStorage.getItem(folderKey) || "";
  const timeout = el("select", { title: "Stop Claude Code after this time", class: "input w-auto", "aria-label": "Timeout" },
    [["300", "5 min"], ["900", "15 min"], ["1800", "30 min"], ["3600", "60 min"]].map(([v, t]) => el("option", { value: v, text: t })));
  timeout.value = "900";
  const claude = miniForm({ label: "Instruct Claude Code on this device", placeholder: "Fix the failing tests and explain what you changed…", button: "Send to Claude Code",
    action: "claude_code", textarea: true, extra: el("div", { class: "flex gap-2" }, folder, timeout),
    onSubmit: async (v, b) => {
      if (!folder.value.trim()) { folder.focus(); toast("Enter the folder (it must be allowed in the device's policy.json).", { level: "warn" }); return false; }
      localStorage.setItem(folderKey, folder.value.trim());
      busy(b, true);
      try {
        await api.post(`/api/devices/${d.id}/claude-code`, { folder: folder.value.trim(), instruction: v, timeout_s: Number(timeout.value) });
        toast("Approve it in the dialog - Claude Code starts after that and streams its output here.", { title: "Approval needed", level: "warn" });
        return true;
      } catch (e) { fail(e); return false; } finally { busy(b, false); }
    } });

  const focus = el("input", { title: "What you noticed, so the check looks there first", class: "input", placeholder: "What is wrong? (optional) e.g. it is very slow", "aria-label": "Diagnose focus" });
  const diag = el("button", { title: "Read logs, processes and system data, and let the AI explain the problem", class: "btn btn-primary btn-sm shrink-0", type: "button", text: "Diagnose with AI", dataset: { aiSend: "", needsOnline: "system_info" } });
  diag.setAttribute("data-ai-send", "");
  diag.addEventListener("click", async () => {
    busy(diag, true);
    try {
      const r = await api.post(`/api/devices/${d.id}/diagnose`, { focus: focus.value.trim() });
      S.jobs.add(r.job_id);
      logLine("→ AI diagnosis queued (progress in the terminal)…", "step");
      out.result.replaceChildren(el("div", { class: "text-sm text-ink-muted flex items-center gap-2" }, el("span", { class: "typing" }, el("span"), el("span"), el("span")), "Collecting evidence from the device…"));
    } catch (e) { fail(e); } finally { busy(diag, false); }
  });

  out.log = el("div", { class: "terminal-body h-40 rounded-xl bg-[#06070b] text-[#c9d1e6] font-mono text-[12px]", role: "log", "aria-live": "polite" });
  out.result = el("div", { class: "rounded-xl border border-line p-3 min-h-24 text-sm", "aria-live": "polite" },
    el("div", { class: "text-ink-faint text-sm", text: "Results appear here (screenshots, processes, system info, Claude Code output…)." }));

  const section = (title, ...kids) => el("div", { class: "space-y-2" }, el("div", { class: "text-[11px] font-semibold uppercase tracking-[.12em] text-ink-faint", text: title }), ...kids);
  fill(box,
    out.header,
    !d.online ? el("div", { class: "alert alert-warn text-sm", text: `${d.name} is offline - start the agent on it (python elvin_agent.py). Buttons re-enable when it connects.` }) : null,
    section("Look", quick),
    el("div", { class: "grid gap-4 md:grid-cols-2" }, url, yt, app, click),
    el("div", { class: "grid gap-4 md:grid-cols-2" }, type, el("div", { class: "space-y-4" }, hotkey, notify)),
    el("div", { class: "grid gap-4 md:grid-cols-2" },
      section("Power - needs approval + password, 30 s cancel window", power,
        el("p", { class: "text-[11.5px] text-ink-faint", text: "Also needs power enabled in the device's policy.json (--allow-power)." })),
      section("AI system check", el("div", { class: "flex gap-2" }, focus, diag))),
    claude,
    el("p", { class: "text-[11.5px] text-ink-faint", text: "Claude Code runs `claude -p` on that device inside an allow-listed folder with a timeout; it can read and edit files there. Every run needs your approval." }),
    section("Live output", out.log),
    section("Result", out.result));
  renderControlHeader();
}

function renderResult(cmd) {
  if (!out.result) return;
  const r = cmd.result || {};
  const head = el("div", { class: "flex flex-wrap items-center gap-2 mb-2" },
    el("span", { class: `badge ${STATUS_TONE[cmd.status] || ""}`, text: cmd.status }),
    el("span", { class: "font-medium", text: cmd.label }),
    el("span", { class: "text-xs text-ink-faint", text: cmd.duration_ms ? `${(cmd.duration_ms / 1000).toFixed(1)} s` : "" }));
  const body = el("div", { class: "space-y-2" });
  if (cmd.status !== "ok") body.append(el("div", { class: "alert alert-error", text: cmd.error || cmd.status }));
  else if (cmd.action === "screenshot" && r.image) body.append(screenshotViewer(cmd, r));
  else if (cmd.action === "list_processes") {
    const table = el("table", { class: "w-full text-xs" }, el("thead", {}, el("tr", { class: "text-left text-ink-faint" },
      ["pid", "name", "cpu %", "memory MB"].map((h) => el("th", { class: "py-1 pr-3 font-medium", text: h })))),
      el("tbody", {}, (r.processes || []).map((p) => el("tr", { class: "border-t border-line" },
        [p.pid, p.name, p.cpu, p.memory_mb].map((v) => el("td", { class: "py-1 pr-3", text: String(v) }))))));
    body.append(el("div", { class: "max-h-72 overflow-auto" }, table));
  } else if (cmd.action === "ocr_screen") {
    body.append(el("ol", { class: "text-xs space-y-0.5 max-h-72 overflow-auto list-decimal pl-5" }, (r.lines || []).map((l) => el("li", { text: l.text }))));
  } else if (cmd.action === "system_logs") {
    body.append(el("pre", { class: "rounded-lg bg-surface-2 p-2 text-[11px] whitespace-pre-wrap max-h-72 overflow-auto", text: (r.lines || []).join("\n") || "no lines" }));
  } else if (cmd.action === "network_info") {
    body.append(el("div", { class: "text-sm", text: cmd.summary || "" }),
      el("pre", { class: "rounded-lg bg-surface-2 p-2 text-[11px] whitespace-pre-wrap max-h-80 overflow-auto", text: r.text || "no output" }));
  } else if (cmd.action === "claude_code") {
    const md = el("div", { class: "prose-chat" });
    setMarkdown(md, r.result || "_no final message_");
    body.append(md, el("details", { class: "text-xs" }, el("summary", { title: "Show the steps Claude Code took", class: "cursor-pointer text-ink-faint", text: `steps (${(r.tail || []).length}) · ${r.num_turns ?? "?"} turns${r.cost_usd ? ` · $${Number(r.cost_usd).toFixed(3)}` : ""}` }),
      el("pre", { class: "mt-1 whitespace-pre-wrap max-h-72 overflow-auto", text: (r.tail || []).join("\n") })));
  } else body.append(el("div", { class: "text-sm", text: cmd.summary || "done" }), kv(r));
  out.result.replaceChildren(head, body);
}

function screenshotViewer(cmd, r) {
  const img = el("img", { src: r.image, alt: `Screenshot of ${cmd.device_name || "device"}`, class: "rounded-lg border border-line w-full select-none", draggable: "false" });
  const through = el("input", { type: "checkbox", class: "accent-brand-500" });
  img.addEventListener("click", async (e) => {
    if (!through.checked) return;
    const rect = img.getBoundingClientRect();
    const x = Math.round((e.clientX - rect.left) * img.naturalWidth / rect.width);
    const y = Math.round((e.clientY - rect.top) * img.naturalHeight / rect.height);
    await send("click_xy", { x, y, space: "screenshot", width: img.naturalWidth, height: img.naturalHeight }, null);
  });
  through.addEventListener("change", () => img.classList.toggle("cursor-crosshair", through.checked));
  const again = el("button", { title: "Take a new picture of the screen", class: "btn btn-sm", type: "button", text: "New screenshot", dataset: { needsOnline: "screenshot" } });
  again.addEventListener("click", () => send("screenshot", {}, again));
  return el("div", { class: "space-y-2" }, img, el("div", { class: "flex flex-wrap items-center gap-3 text-xs text-ink-muted" },
    el("label", { class: "flex items-center gap-1.5" }, through, "click on the picture = click on the device"), again,
    el("a", { title: "Open the picture in a new tab", class: "btn-ghost btn-xs", href: r.image, target: "_blank", rel: "noopener", text: "open full size" })));
}

on("device.progress", (p) => {
  if (p.device_id === S.selected) logLine(p.message, p.level);
});
onSync("device_command", async ({ action, id, data }) => {
  if (action !== "update" || !data || !S.mine.has(id)) return;
  logLine(`${data.status === "ok" ? "✓" : "✗"} ${data.label}: ${data.summary || data.status}`, data.status === "ok" ? "ok" : "error");
  if (data.device_id !== S.selected) return;
  try { renderResult(await api.get(`/api/devices/commands/${id}`)); } catch (e) { fail(e); }
});
on("job.done", (j) => {
  if (!S.jobs.has(j.job_id)) return;
  S.jobs.delete(j.job_id);
  if (!out.result) return;
  if (j.status !== "succeeded") { out.result.replaceChildren(el("div", { class: "alert alert-error", text: `Diagnosis ${j.status}: ${j.error || ""}` })); return; }
  const res = j.result || {};
  const md = el("div", { class: "prose-chat" });
  setMarkdown(md, res.summary_markdown || res.error || "No result.");
  const shot = (res.artifacts || []).find((a) => a.type === "image");
  fill(out.result, md, shot ? el("img", { src: shot.url, alt: "Screenshot used for the diagnosis", class: "mt-2 rounded-lg border border-line w-full" }) : null);
});

/* ------------------------------------------------------------------ command history */
function historyRow(c) {
  const row = el("div", { class: "py-2.5 flex items-start gap-3 text-sm" },
    el("span", { class: `badge ${STATUS_TONE[c.status] || ""} mt-0.5`, text: c.status }),
    el("div", { class: "min-w-0 flex-1" },
      el("div", { class: "flex flex-wrap items-center gap-x-2" }, el("span", { class: "font-medium", text: c.label }),
        el("span", { class: "text-xs text-ink-faint", text: `${c.device_name || "device"} · by ${c.requested_by}${c.approval_id ? " · approved" : ""} · ${timeAgo(c.created_at)}` })),
      el("div", { class: "text-xs text-ink-muted truncate", text: c.summary || "" })),
    el("div", { class: "flex gap-1 shrink-0" }));
  const actions = row.lastElementChild;
  const view = el("button", { title: "Show what this command did and returned", class: "btn-ghost btn-xs", type: "button", text: "View" });
  view.addEventListener("click", () => showCommand(c.id));
  actions.append(view);
  if (c.status === "sent" || c.status === "pending") {
    const cancel = el("button", { title: "Stop waiting for this command", class: "btn-ghost btn-xs text-bad", type: "button", text: "Cancel" });
    cancel.addEventListener("click", async () => { try { await api.post(`/api/devices/commands/${c.id}/cancel`, {}); } catch (e) { fail(e); } });
    actions.append(cancel);
  }
  return row;
}
async function showCommand(id) {
  try {
    const c = await api.get(`/api/devices/commands/${id}`);
    const body = el("div", { class: "space-y-3" },
      el("div", { class: "text-xs text-ink-faint", text: `${c.device_name || "device"} · ${c.status} · requested by ${c.requested_by} · ${new Date(c.created_at).toLocaleString()}` }),
      Object.keys(c.args || {}).length ? el("pre", { class: "rounded-lg bg-surface-2 p-2 text-[11px] whitespace-pre-wrap", text: JSON.stringify(c.args, null, 2) }) : null,
      c.error ? el("div", { class: "alert alert-error", text: c.error }) : null,
      c.image ? el("img", { src: c.image, alt: "Screenshot", class: "rounded-lg border border-line w-full" }) : null,
      c.result ? el("pre", { class: "rounded-lg bg-surface-2 p-2 text-[11px] whitespace-pre-wrap max-h-80 overflow-auto", text: JSON.stringify({ ...c.result, image: undefined }, null, 2) }) : null);
    await dialog({ title: c.label, body, wide: true });
  } catch (e) { fail(e); }
}
const history = liveList({ container: $("#history"), url: "/api/devices/commands", render: historyRow, entity: "device_command", limit: 20,
  empty: "No commands yet." });
$("#history-filter").addEventListener("change", (e) => history.setParams({ device_id: e.target.value || undefined }));

/* ------------------------------------------------------------------ browser sessions */
function sessionRow(s) {
  const row = el("div", { class: `rounded-xl border border-line p-3 text-sm ${s.current ? "bg-brand-500/5" : ""}` },
    el("div", { class: "flex items-center gap-2" },
      el("span", { class: `size-2 rounded-full ${s.online ? "bg-ok" : "bg-surface-3"}` }),
      el("span", { class: "font-medium truncate", text: s.label }),
      s.current ? el("span", { class: "badge badge-brand", text: "this device" }) : null,
      s.blocked ? el("span", { class: "badge badge-bad", text: "blocked" }) : null),
    el("div", { class: "text-xs text-ink-faint mt-0.5", text: `${s.ip || "?"} · ${s.online ? `online (${s.tabs} tab${s.tabs === 1 ? "" : "s"})` : `seen ${timeAgo(s.last_seen_at)}`} · signed in ${timeAgo(s.created_at)}` }),
    el("div", { class: "mt-2 flex gap-1.5" }));
  const actions = row.lastElementChild;
  const out_ = el("button", { title: "End the login of this browser", class: "btn-ghost btn-xs", type: "button", text: "Sign out" });
  out_.addEventListener("click", () => signOut(s));
  const block = el("button", { title: "Sign this browser out and refuse it from now on", class: "btn-ghost btn-xs text-bad", type: "button", text: "Block" });
  block.addEventListener("click", () => blockSession(s));
  actions.append(out_, block);
  return row;
}
const SELF_TEXT = "This is the device you are using right now. Blocking it signs you out here immediately and this browser cannot sign in again until you unblock it from another device (Devices → Blocked).";
async function signOut(s) {
  const self = s.current;
  const ok = await confirmDialog(`Sign out ${s.label}?`, self ? "This is your current session - you will be signed out here." : `${s.label} (${s.ip || "?"}) is signed out now. It can sign in again (block it to prevent that).`, { danger: true, okLabel: "Sign out" });
  if (!ok) return;
  try { await api.post(`/api/devices/sessions/${encodeURIComponent(s.id)}/signout`, { confirm_self: self }); toast("Signed out", { level: "success" }); if (self) location.href = "/auth/login"; } catch (e) { fail(e); }
}
const PASSWORD_TEXT = "A device that knows the password can still sign in from a different network (another IP address). If it may know the password, change ADMIN_PASSWORD in .env and restart Elvin Ace - that signs every device out.";
const isLoopback = (ip) => !ip || ip.startsWith("127.") || ip === "::1" || ip === "localhost";
async function blockSession(s, forceSelf = false) {
  const self = s.current || forceSelf;
  // Other signed-in browsers at the same IP (this one included) would be locked out too: then the IP is opt-in.
  const shared = [...sessions.items.values()].map((e) => e.item).filter((x) => x.id !== s.id && x.ip && x.ip === s.ip && x.client !== s.client);
  const byIp = el("input", { title: "Also refuse every other device with this network address", type: "checkbox", class: "accent-brand-500", checked: !shared.length });
  const reason = el("input", { title: "Why you block it. Only you see it", class: "input", placeholder: "Reason (optional)" });
  const ipChoice = isLoopback(s.ip)
    ? el("p", { class: "text-xs text-ink-faint", text: `Its IP address (${s.ip || "?"}) is this PC itself, which is never blocked: only this browser is.` })
    : el("label", { class: "flex items-start gap-2 text-xs" }, byIp,
      el("span", { text: shared.length
        ? `Also block IP address ${s.ip} - ${shared.length} other signed-in browser(s) use it too (${shared.map((x) => x.current ? "this device" : x.label).join(", ")}) and would be signed out and blocked as well.`
        : `Also block its IP address ${s.ip} (recommended: otherwise it can come back by clearing its cookies). This PC's own addresses are never blocked.` }));
  const body = el("div", { class: "space-y-3" },
    el("p", { text: self ? SELF_TEXT : `${s.label} (${s.ip || "?"}) is signed out and its live connection is closed now; it cannot use Elvin Ace again until you unblock it.` }),
    reason, ipChoice,
    el("p", { class: "text-xs text-warn", text: PASSWORD_TEXT }));
  const r = await dialog({ title: self ? "Block THIS device?" : `Block ${s.label}?`, tone: "warn", body, confirmText: self ? "BLOCK" : null,
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: self ? "Block this device" : "Block", value: "block", kind: "danger" }] });
  if (r !== "block") return;
  // checked: block the IP too (a shared IP only when ticked on purpose); unchecked: this browser only
  const byIpValue = isLoopback(s.ip) || !byIp.checked ? false : shared.length ? true : null;
  try {
    const res = await api.post(`/api/devices/sessions/${encodeURIComponent(s.id)}/block`, { reason: reason.value.trim(), by_ip: byIpValue, confirm_self: self });
    if (self) { setTimeout(() => location.reload(), 600); return; }
    await dialog({ title: `${s.label} blocked`, tone: "warn",
      body: el("div", { class: "space-y-2 text-sm" },
        el("p", { text: res.ip_blocked ? `Its browser and its IP address ${res.ip} are blocked (${res.sessions_revoked} session(s) signed out).` : `Its browser is blocked (${res.sessions_revoked} session(s) signed out).` }),
        res.ip_note ? el("p", { class: "text-ink-muted", text: res.ip_note }) : null,
        el("p", { class: "text-warn", text: res.notice || PASSWORD_TEXT })) });
  } catch (e) {
    if (e.status === 409 && !self) return blockSession(s, true);
    fail(e);
  }
}
const sessions = liveList({ container: $("#session-list"), url: "/api/devices/sessions", render: sessionRow, entity: "device_session", limit: 20,
  empty: "No browser sessions." });
on("presence", debounce(() => { sessions.reload(); loadOverview(); }, 600));

/* ------------------------------------------------------------------ blocked */
function blockedRow(b) {
  const row = el("div", { class: "rounded-xl border border-bad/25 bg-bad/5 p-3 text-sm" },
    el("div", { class: "flex items-center gap-2" }, el("span", { class: "badge badge-bad", text: b.type === "device" ? "device" : "browser" }),
      el("span", { class: "font-medium truncate", text: b.label })),
    el("div", { class: "text-xs text-ink-faint mt-0.5", text: [b.detail, b.reason, b.created_at ? timeAgo(b.created_at) : ""].filter(Boolean).join(" · ") }),
    el("div", { class: "mt-2" }));
  const unblock = el("button", { title: "Let it connect and sign in again", class: "btn-ghost btn-xs", type: "button", text: "Unblock" });
  unblock.addEventListener("click", async () => {
    try {
      if (b.type === "device") await api.post(`/api/devices/${b.id}/unblock`, {});
      else await api.del(`/api/devices/blocked/${b.id}`);
      toast(`${b.label} unblocked`, { level: "success" });
      blocked.reload();
    } catch (e) { fail(e); }
  });
  row.lastElementChild.append(unblock);
  return row;
}
const blocked = liveList({ container: $("#blocked-list"), url: "/api/devices/blocked", render: blockedRow, entity: "device_block", limit: 20,
  empty: "Nothing is blocked." });
onSync("device", debounce(() => { blocked.reload(); loadOverview(); }, 400));

/* ------------------------------------------------------------------ pairing */
async function loadPairings() {
  try {
    const page = await api.get("/api/devices/pairings");
    const box = $("#pairing-list");
    box.replaceChildren(...(page.items.length ? page.items.map((p) => {
      const cancel = el("button", { title: "The code stops working at once", class: "btn-ghost btn-xs text-bad", type: "button", text: "Cancel" });
      cancel.addEventListener("click", async () => { try { await api.del(`/api/devices/pairings/${p.id}`); loadPairings(); } catch (e) { fail(e); } });
      return el("div", { class: "flex items-center gap-2 text-sm" }, el("span", { class: "badge", text: p.kind }),
        el("span", { class: "truncate flex-1", text: p.name }), el("span", { class: "text-xs text-ink-faint", text: `expires in ${Math.max(0, Math.ceil((Date.parse(p.expires_at) - Date.now()) / 60000))} min` }), cancel);
    }) : [el("div", { class: "text-xs text-ink-faint", text: "No open codes. Codes expire after 10 minutes and work once." })]));
  } catch { /* ignore */ }
}
onSync("device_pairing", debounce(loadPairings, 300));

async function openPairing() {
  const name = el("input", { title: "How the device is called in the app and in chats", class: "input", placeholder: "e.g. Gaming PC", maxlength: "80", "aria-label": "Device name" });
  const kind = el("select", { title: "A computer runs the Elvin agent, a browser uses the extension", class: "input", "aria-label": "Kind" }, el("option", { value: "agent", text: "Computer (device agent: Windows / macOS / Linux)" }),
    el("option", { value: "extension", text: "Browser extension" }));
  const body = el("div", { class: "space-y-3" }, el("label", { class: "label block", text: "Name shown in the app" }), name,
    el("label", { class: "label block", text: "What are you pairing?" }), kind,
    el("p", { class: "text-xs text-ink-faint", text: `You get a one-time code (valid ${LIMITS.pairing_minutes || 10} minutes) and a command to paste on that computer. Up to ${LIMITS.devices || 10} devices.` }));
  const r = await dialog({ title: "Add a device", body, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Create pairing code", value: "go", kind: "primary" }] });
  if (r !== "go") return;
  if (!name.value.trim()) { toast("Give the device a name.", { level: "warn" }); return openPairing(); }
  let p;
  try { p = await api.post("/api/devices/pairings", { name: name.value.trim(), kind: kind.value }); } catch (e) { fail(e); return; }
  loadPairings();
  showPairing(p);
}

function showPairing(p) {
  let os = /mac/i.test(navigator.userAgent) ? "macos" : /linux/i.test(navigator.userAgent) ? "linux" : "windows";
  let server = p.server_urls[0];
  const pre = el("pre", { class: "rounded-xl bg-[#0b0d14] text-[#dfe3f0] p-3 text-[11.5px] whitespace-pre-wrap break-all max-h-64 overflow-auto" });
  const tabs = el("div", { class: "flex gap-1" });
  const status = el("div", { class: "text-sm flex items-center gap-2 text-ink-muted" }, el("span", { class: "typing" }, el("span"), el("span"), el("span")), "Waiting for the device to pair…");
  const expiry = el("div", { class: "text-xs text-ink-faint" });
  const commands = () => (p.commands_by_url?.[server] || p.commands)[os];
  const paint = () => {
    pre.textContent = commands();
    tabs.replaceChildren(...[["windows", "Windows (PowerShell)"], ["macos", "macOS"], ["linux", "Linux"]].map(([k, t]) => {
      const b = el("button", { title: `Show the steps for ${t}`, class: `btn btn-xs ${k === os ? "btn-primary" : ""}`, type: "button", text: t });
      b.addEventListener("click", () => { os = k; paint(); });
      return b;
    }));
  };
  const copy = el("button", { title: "Copy the command that installs and connects the agent", class: "btn btn-sm", type: "button", text: "Copy command" });
  copy.addEventListener("click", async () => toast((await copyText(commands())) ? "Copied" : "Select the text and copy it manually", { level: "info" }));
  const copyCode = el("button", { title: "Copy the one-time code", class: "btn-ghost btn-xs", type: "button", text: "copy code" });
  copyCode.addEventListener("click", async () => toast((await copyText(p.code)) ? "Code copied" : "Copy failed", { level: "info" }));
  const urlSel = p.server_urls.length > 1 ? el("select", { title: "The address the device uses to reach Elvin Ace", class: "input input-xs w-auto", "aria-label": "Server address" }, p.server_urls.map((u) => el("option", { value: u, text: u }))) : null;
  urlSel?.addEventListener("change", () => { server = urlSel.value; paint(); });
  const body = el("div", { class: "space-y-3" },
    el("div", { class: "text-center space-y-1" }, el("div", { class: "font-mono text-3xl font-semibold tracking-[.25em] text-ink", text: p.code }), expiry, copyCode),
    p.warning ? el("div", { class: "alert alert-warn text-xs", text: p.warning }) : null,
    el("div", { class: "flex flex-wrap items-center gap-2" }, tabs, urlSel ? el("span", { class: "text-xs text-ink-faint", text: "server:" }) : null, urlSel),
    pre, el("div", { class: "flex justify-between items-center gap-2" }, status, copy),
    el("p", { class: "text-[11.5px] text-ink-faint", text: p.kind === "extension" ? "Enter these values in the extension's options page." : "Needs Python 3.9+ on that computer. The token it receives is stored only there; power and Claude Code stay off until you enable them in its policy.json (see agent/README.md)." }));
  paint();
  const expires = Date.parse(p.expires_at);
  const tick = () => {
    const s = Math.max(0, Math.round((expires - Date.now()) / 1000));
    expiry.textContent = s ? `valid for ${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")} · single use` : "expired - create a new code";
  };
  tick();
  const timer = setInterval(tick, 1000);
  const stop = onSync("device", ({ action, data }) => {
    if (action === "create" && data?.name === p.name) {
      status.replaceChildren(el("span", { class: "badge badge-ok", text: "paired" }), `${data.name} is paired - it appears online in a moment.`);
    }
  });
  dialog({ title: `Pair “${p.name}”`, body, wide: true, actions: [{ label: "Done", value: true, kind: "primary" }] })
    .finally(() => { clearInterval(timer); stop(); loadPairings(); });
}
$("#add-device").addEventListener("click", openPairing);

/* ------------------------------------------------------------------ boot */
const loadOverviewSoon = debounce(loadOverview, 800);
$("#refresh-all").addEventListener("click", () => { deviceList.reload(); history.reload(); sessions.reload(); blocked.reload(); loadPairings(); loadOverview(); loadThisPc(); });
loadOverview();
loadPairings();
loadThisPc();
renderControl();
