/* Elvin Ace Connector - background (Chrome/Edge/Brave MV3 service worker, Firefox event page).
 *
 * Connects to the paired Elvin Ace app over Socket.IO (namespace /device, auth {token}) and executes the
 * allow-listed commands the app sends ("ext.command" -> "ext.result"). Pairing: popup -> POST /api/devices/pair
 * with the one-time code from the app's Devices page -> long device token (stored in extension storage only).
 * See README.md for the protocol. Nothing runs on a page unless the app asks for it.
 */
/* global io, importScripts */
if (typeof importScripts === "function" && typeof io === "undefined") {
  try { importScripts("socket.io.min.js"); } catch (e) { console.error("Elvin Ace: socket.io failed to load", e); }
}

const ext = globalThis.browser ?? globalThis.chrome;
const VERSION = ext.runtime.getManifest().version;
const CAPABILITIES = ["tabs.list", "tab.open", "tab.navigate", "tab.activate", "tab.close", "page.scan",
  "page.screenshot", "page.click", "page.type", "page.press", "page.scroll", "page.read", "page.summarize", "ping"];
const RESTRICTED = /^(chrome|edge|brave|opera|vivaldi|about|moz-extension|chrome-extension|view-source|devtools|file):/i;
const LOOPBACK = /^(localhost|127(?:\.\d{1,3}){3}|\[::1\]|0\.0\.0\.0)$/i;
const APP_PAGE = "this tab shows Elvin Ace itself - the app's own pages are never driven by the AI (open them yourself)";
let socket = null;
let serverOrigin = ""; // the paired Elvin Ace server: commands never touch its own pages
let status = { state: "idle", detail: "", since: Date.now() };

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function browserName() {
  const ua = (navigator.userAgent || "").toLowerCase();
  if (ua.includes("edg/")) return "Edge";
  if (ua.includes("firefox")) return "Firefox";
  if (navigator.brave) return "Brave";
  if (ua.includes("opr/")) return "Opera";
  return "Chrome";
}
function setStatus(state, detail = "") {
  status = { state, detail: String(detail || "").slice(0, 200), since: Date.now() };
  const badge = { connected: "", connecting: "…", error: "!", revoked: "!", disconnected: "off", unpaired: "" }[state] ?? "";
  try {
    ext.action.setBadgeText({ text: badge });
    ext.action.setBadgeBackgroundColor({ color: state === "connected" ? "#22c55e" : state === "connecting" ? "#7c5cff" : "#ef4444" });
  } catch { /* the action API may be missing */ }
}
async function settings() {
  return (await ext.storage.local.get(["server", "token", "name", "enabled"])) || {};
}
function cleanServer(url) {
  const u = new URL(String(url || "").trim());
  if (!/^https?:$/.test(u.protocol)) throw new Error("The server address must start with http:// or https://");
  return `${u.protocol}//${u.host}`;
}

/* ------------------------------------------------------------------ connection */
async function connect() {
  const s = await settings();
  serverOrigin = originOf(s.server);
  if (socket) { socket.removeAllListeners(); socket.disconnect(); socket = null; }
  if (!s.server || !s.token) { setStatus("unpaired"); return; }
  if (s.enabled === false) { setStatus("disconnected", "turned off in the popup"); return; }
  if (typeof io !== "function") { setStatus("error", "socket.io client missing"); return; }
  setStatus("connecting");
  socket = io(`${s.server}/device`, {
    path: "/socket.io", transports: ["websocket"], reconnectionDelayMax: 15000,
    auth: { token: s.token, os: navigator.platform || "", hostname: "", capabilities: CAPABILITIES,
      info: { kind: "extension", browser: browserName(), version: VERSION } },
  });
  socket.on("connect", () => {
    setStatus("connected");
    socket.emit("ext.hello", { kind: "extension", browser: browserName(), version: VERSION, capabilities: CAPABILITIES });
  });
  socket.on("disconnect", (reason) => setStatus("disconnected", reason));
  socket.on("connect_error", (err) => setStatus("error", err?.message || "connection failed"));
  socket.on("device.revoked", async (d) => {
    setStatus("revoked", d?.reason || "this extension was removed in the app");
    if (!String(d?.reason || "").includes("replaced")) await ext.storage.local.remove("token");
    socket?.disconnect();
  });
  socket.on("ext.command", async (cmd) => {
    const id = cmd?.id || cmd?.request_id;
    let reply;
    try {
      const fn = ACTIONS[cmd?.action];
      if (!fn) throw new Error(`unknown action ${String(cmd?.action).slice(0, 40)}`);
      const result = await fn(cmd.args || {});
      reply = { id, request_id: id, ok: true, result };
    } catch (e) {
      reply = { id, request_id: id, ok: false, error: String(e?.message || e).slice(0, 400) };
    }
    socket?.emit("ext.result", reply);
  });
}

/* ------------------------------------------------------------------ actions */
function originOf(url) {
  try { const u = new URL(String(url || "")); return `${u.protocol}//${u.host}`.toLowerCase(); } catch { return ""; }
}
/* Defence in depth (the server refuses these too): a page of the paired Elvin Ace server - same origin, or the same
 * port on a loopback name (localhost / 127.0.0.1 / [::1]) - is never scripted, opened or navigated by a command. */
function isAppPage(url) {
  if (!serverOrigin || !url) return false;
  let u; let s;
  try { u = new URL(String(url)); s = new URL(serverOrigin); } catch { return false; }
  if (originOf(u.href) === serverOrigin) return true;
  const port = (x) => x.port || (x.protocol === "https:" ? "443" : "80");
  return LOOPBACK.test(u.hostname) && port(u) === port(s);
}
function guardTab(tab) {
  if (isAppPage(tab?.url) || isAppPage(tab?.pendingUrl)) throw new Error(APP_PAGE);
  return tab;
}
function checkUrl(url) {
  const u = new URL(String(url || ""));
  if (!/^https?:$/.test(u.protocol)) throw new Error("only http(s) addresses can be opened");
  if (isAppPage(u.href)) throw new Error(APP_PAGE);
  return u.href;
}
async function commandTab(args) { return guardTab(await targetTab(args)); }
async function targetTab(args) {
  if (args.tab_id !== undefined && args.tab_id !== null && args.tab_id !== "") return ext.tabs.get(Number(args.tab_id));
  const [tab] = await ext.tabs.query({ active: true, lastFocusedWindow: true });
  if (!tab) throw new Error("no active tab");
  return tab;
}
async function onPage(tab, op, args = {}) {
  if (!tab.url || RESTRICTED.test(tab.url)) throw new Error("this page belongs to the browser itself and cannot be scripted");
  await ext.scripting.executeScript({ target: { tabId: tab.id }, files: ["content.js"] });
  const res = await ext.tabs.sendMessage(tab.id, { elvin: true, op, args });
  if (!res) throw new Error("the page did not answer");
  if (res.error) throw new Error(res.error);
  return res.result;
}
const ACTIONS = {
  ping: async () => ({ pong: true, version: VERSION, browser: browserName() }),
  "tabs.list": async () => ({
    tabs: (await ext.tabs.query({})).slice(0, 150).map((t) => ({ tab_id: t.id, window_id: t.windowId, title: (t.title || "").slice(0, 200), url: (t.url || "").slice(0, 500), active: !!t.active })),
  }),
  "tab.open": async (a) => { const t = await ext.tabs.create({ url: checkUrl(a.url), active: a.active !== false }); return { tab_id: t.id }; },
  "tab.navigate": async (a) => { const url = checkUrl(a.url); const t = await commandTab(a); await ext.tabs.update(t.id, { url }); return { tab_id: t.id }; },
  "tab.activate": async (a) => {
    guardTab(await ext.tabs.get(Number(a.tab_id)));
    const t = await ext.tabs.update(Number(a.tab_id), { active: true });
    try { await ext.windows.update(t.windowId, { focused: true }); } catch { /* not focusable */ }
    return { tab_id: t.id };
  },
  "tab.close": async (a) => { guardTab(await ext.tabs.get(Number(a.tab_id))); await ext.tabs.remove(Number(a.tab_id)); return { closed: Number(a.tab_id) }; },
  "page.scan": async (a) => { const t = await commandTab(a); return { tab_id: t.id, url: t.url, title: t.title, ...(await onPage(t, "scan", a)) }; },
  "page.screenshot": async (a) => {
    const t = await commandTab(a);
    if (!t.active) { await ext.tabs.update(t.id, { active: true }); await sleep(450); }
    const quality = Math.max(30, Math.min(90, Number(a.quality) || 70));
    const dataUrl = await ext.tabs.captureVisibleTab(t.windowId, { format: "jpeg", quality });
    return { tab_id: t.id, url: t.url, title: t.title, data_url: dataUrl };
  },
  "page.click": async (a) => { const t = await commandTab(a); return onPage(t, "click", a); },
  "page.type": async (a) => { const t = await commandTab(a); return onPage(t, "type", a); },
  "page.press": async (a) => { const t = await commandTab(a); return onPage(t, "press", a); },
  "page.scroll": async (a) => { const t = await commandTab(a); return onPage(t, "scroll", a); },
  "page.read": async (a) => { const t = await commandTab(a); return { tab_id: t.id, url: t.url, title: t.title, ...(await onPage(t, "read", a)) }; },
  "page.summarize": async (a) => summarize(await commandTab(a), a),
};
async function summarize(tab, a = {}) {
  if (!socket || !socket.connected) throw new Error("not connected to Elvin Ace");
  const page = await onPage(tab, "read", { max_chars: 20000 });
  const answer = await socket.timeout(190000).emitWithAck("ext.summarize", {
    url: tab.url, title: tab.title, text: page.text, action: a.action || "summarize", question: a.question || "", language: a.language || "",
  });
  if (!answer || answer.ok === false) throw new Error(answer?.error || "the app could not summarize the page");
  return { tab_id: tab.id, url: tab.url, summary: answer.summary || "" };
}

/* ------------------------------------------------------------------ pairing + popup messages */
async function pair(server, code, name) {
  const base = cleanServer(server);
  const res = await fetch(`${base}/api/devices/pair`, {
    method: "POST", headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ code: String(code || "").trim(), name: String(name || `${browserName()} extension`).slice(0, 80),
      os: navigator.platform || "", hostname: "", capabilities: CAPABILITIES, info: { kind: "extension", browser: browserName() }, version: VERSION }),
  });
  let body = null;
  try { body = await res.json(); } catch { body = null; }
  if (!res.ok || !body?.token) throw new Error(body?.detail || `pairing failed (HTTP ${res.status})`);
  await ext.storage.local.set({ server: base, token: body.token, name: body.name || name || "", enabled: true });
  await connect();
  return { name: body.name, device_id: body.device_id };
}

ext.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || !msg.type || sender.id !== ext.runtime.id || sender.tab) return undefined; // popup/options page only
  (async () => {
    const s = await settings();
    switch (msg.type) {
      case "status": return { ...status, paired: !!(s.server && s.token), server: s.server || "", name: s.name || "", enabled: s.enabled !== false, version: VERSION };
      case "pair": return pair(msg.server, msg.code, msg.name);
      case "set-token": {
        const base = cleanServer(msg.server);
        if (!msg.token || String(msg.token).length < 20) throw new Error("that token looks too short");
        await ext.storage.local.set({ server: base, token: String(msg.token).trim(), name: msg.name || "", enabled: true });
        await connect();
        return { ok: true };
      }
      case "enable": await ext.storage.local.set({ enabled: !!msg.enabled }); await connect(); return { ok: true };
      case "unpair": await ext.storage.local.remove(["token"]); await connect(); return { ok: true };
      case "summarize": return summarize(await targetTab({}), msg);
      case "scan": { const t = await targetTab({}); return onPage(t, "scan", {}); }
      default: throw new Error("unknown request");
    }
  })().then((result) => sendResponse({ ok: true, result }), (e) => sendResponse({ ok: false, error: String(e?.message || e) }));
  return true;
});

/* ------------------------------------------------------------------ keep the connection alive */
ext.alarms.create("elvin-keepalive", { periodInMinutes: 0.5 });
ext.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name !== "elvin-keepalive") return;
  if (!socket || (!socket.connected && !socket.active)) connect();
});
ext.runtime.onStartup?.addListener(() => connect());
ext.runtime.onInstalled?.addListener(() => connect());
connect();
