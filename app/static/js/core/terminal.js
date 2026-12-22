/*! Elvin Ace - terminal.js: the live terminal drawer (progressive logs of every job, worker, model and device) plus
    the command line (NEURONYX nyxsh parity). A few commands run right here (clear, queue, jobs, cancel, features,
    open); everything else goes to the server shell (/api/terminal/exec) - its commands, or plain text, which is
    talk for the AI. The server's optional "client" answer drives this browser: the prompt's folder (cwd), voice
    on|off (answers read aloud), say, a download (chat export) and the chat job whose answer to follow. */
import { api } from "./api.js";
import { $, el } from "./ui.js";
import { isMuted } from "./mute.js";
import { on } from "./realtime.js";
import { state } from "./shell.js";
import { contextMenu, copyText } from "../menus.js";
import { chatIdFromPath, downloadFile } from "../chat-export.js";

const MAX_LINES = 600;
const VOICE_KEY = "elvin.terminal.voice";
const FOLLOW_MAX = 20;
let body;
let filter = "";
const PAGE = 120; // lines loaded at once
const feed = { next: null, oldest: Infinity, extra: 0 }; // offset of the next older page (null = none), oldest id shown
let olderBtn; // "Load older lines", on top of the lines while there are older ones
const followed = new Map(); // job id -> {chat_id, message_id}: answers this browser asked for

function fmtTime(t) {
  const d = new Date((t || Date.now() / 1000) * 1000);
  return d.toTimeString().slice(0, 8);
}

export function addLine(line, { prepend = false } = {}) {
  if (!body) return;
  if (filter && line.level !== filter) return;
  const row = el("div", { class: "tline", dataset: { level: line.level || "info" } },
    el("span", { class: "ts", text: fmtTime(line.t) }),
    el("span", { class: "src", text: `[${(line.source || "sys").slice(0, 14)}]` }),
    el("span", { class: "msg break-all", text: line.message }));
  const stick = body.scrollTop + body.clientHeight >= body.scrollHeight - 30;
  if (prepend) { if (olderBtn?.isConnected) olderBtn.after(row); else body.prepend(row); } else body.append(row);
  const first = () => (olderBtn?.isConnected ? olderBtn.nextElementSibling : body.firstElementChild);
  while (!prepend && body.childElementCount > MAX_LINES + feed.extra) first().remove(); // lines loaded on purpose stay
  if (stick && !prepend) body.scrollTop = body.scrollHeight;
}

function print(message, level = "info") {
  addLine({ t: Date.now() / 1000, level, source: "shell", message });
}

export function toggleTerminal(force) {
  const t = $("#terminal");
  if (!t) return;
  const open = force ?? t.dataset.open !== "true";
  t.dataset.open = String(open);
  localStorage.setItem("elvin.terminal", open ? "1" : "0");
  if (open) { body.scrollTop = body.scrollHeight; $("#terminal-cmd")?.focus(); }
}

/* ------------------------------------------------------------------ prompt, voice, say */
function setPrompt(cwd) {
  const p = $("#terminal-form .text-ink-faint");
  if (p) p.textContent = `:${cwd || "~"}$`;
}

function voiceOn() { return localStorage.getItem(VOICE_KEY) === "1"; }

async function speakText(text, chatId) {
  try {
    if (isMuted()) { print("sound is off on this device - press the speaker button in the top bar (Alt+M) to hear it"); return; }
    const voice = await import("../voice.js"); // the character voice -> Kokoro -> the browser's own voice
    await voice.speak(text, { chatId: chatId || null, quiet: true });
  } catch { print("could not play the voice on this device", "warn"); }
}

async function speakAnswer(job) {
  try {
    const page = await api.get(`/api/chats/${job.chat_id}/messages?before=${job.message_id + 1}&limit=1`);
    const msg = (page.items || []).find((m) => m.id === job.message_id);
    if (msg?.content?.trim()) await speakText(msg.content, job.chat_id);
  } catch { /* the chat was deleted meanwhile */ }
}

function applyClient(c) {
  if (!c) return;
  if (c.cwd) setPrompt(c.cwd);
  if ("voice" in c) {
    const now = c.voice === "toggle" ? !voiceOn() : c.voice === "status" ? voiceOn() : !!c.voice;
    localStorage.setItem(VOICE_KEY, now ? "1" : "0");
    if (c.voice === "toggle" || c.voice === "status") print(now ? "voice is ON - answers are read aloud" : "voice is OFF", "ok");
  }
  if (c.say?.text) speakText(c.say.text, c.say.chat_id);
  if (c.download) {
    downloadFile(c.download).then((name) => print(`saved ${name}`, "ok")).catch((e) => print(`download failed: ${e.message}`, "error"));
  }
  if (c.job?.id) {
    followed.set(c.job.id, c.job);
    while (followed.size > FOLLOW_MAX) followed.delete(followed.keys().next().value);
  }
}

/* ------------------------------------------------------------------ commands handled in this browser */
const LOCAL = {
  help: { args: 0, run: async () => {
    print("local: clear · queue · jobs · cancel <job> · features · open <page> · Ctrl+L clears · ↑/↓ history");
    try {
      const res = await api.post("/api/terminal/exec", { command: "help" });
      (res.lines || []).forEach((l) => print(l));
    } catch { print("server shell unavailable", "warn"); }
  } },
  clear: { args: 0, run: () => body.replaceChildren() },
  queue: { args: 0, run: () => { const q = state.queue; print(`workers ${q.workers} · running ${q.running} · queued ${q.queued} · send limit ${q.inflight}/${q.limit} · ${q.accepting ? "accepting" : "FULL"}`); } },
  jobs: { args: 0, run: async () => {
    const page = await api.get("/api/jobs?limit=10&status=queued,running,waiting");
    if (!page.items.length) print("no active jobs");
    page.items.forEach((j) => print(`${j.id.slice(0, 8)}  ${j.status.padEnd(8)} ${Math.round(j.progress * 100)}%  ${j.title}`));
  } },
  cancel: { args: 1, test: /^[0-9a-f-]{4,36}$/i, run: async (arg) => {
    const page = await api.get("/api/jobs?limit=50&status=queued,running,waiting");
    const job = page.items.find((j) => j.id.startsWith(arg || "~"));
    if (!job) return print("no such active job", "warn");
    await api.post(`/api/jobs/${job.id}/cancel`, {});
    print(`cancel requested for ${job.id.slice(0, 8)}`, "warn");
  } },
  features: { args: 0, run: async () => {
    const f = await api.get("/api/features");
    Object.entries(f).forEach(([k, v]) => print(`${k.padEnd(10)} ${v.available ? "available" : "unavailable"} ${v.state ? "(" + v.state + ")" : ""} ${v.reason || ""}`, v.available ? "ok" : "warn"));
  } },
  open: { args: 1, test: /^\/?[\w\-/]{1,80}$/, run: (arg) => { location.href = arg.startsWith("/") ? arg : `/${arg}`; } },
};

function withCurrentChat(cmdline) {
  // `export` on a chat page exports the chat that is open (no id needed).
  const id = chatIdFromPath();
  if (!id || !/^export(\s+(md|txt|json|markdown|text))?\s*$/i.test(cmdline)) return cmdline;
  return cmdline.replace(/^export/i, `export ${id}`);
}

async function run(cmdline) {
  const words = cmdline.trim().split(/\s+/);
  const [cmd, ...rest] = words;
  print(`$ ${cmdline}`, "step");
  try {
    const local = LOCAL[cmd];
    if (local && rest.length === local.args && (!local.test || local.test.test(rest[0] || ""))) return await local.run(rest.join(" "));
    const res = await api.post("/api/terminal/exec", { command: withCurrentChat(cmdline) });
    (res.lines || [String(res.output ?? "")]).forEach((l) => print(l, res.ok === false ? "error" : "info"));
    applyClient(res.client);
  } catch (e) {
    print(e.status === 404 ? `unknown command: ${cmd} (type help)` : e.message, "error");
  }
}

/* ------------------------------------------------------------------ init */
export async function initTerminal() {
  body = $("#terminal-body");
  if (!body) return;
  if (localStorage.getItem("elvin.terminal") === "1") toggleTerminal(true);
  const input = $("#terminal-cmd");
  if (input) input.placeholder = "type help - or just ask anything";
  document.addEventListener("click", (e) => {
    const t = e.target.closest("[data-action]");
    if (!t) return;
    if (t.dataset.action === "toggle-terminal") toggleTerminal();
    if (t.dataset.action === "terminal-clear") body.replaceChildren();
  });
  document.addEventListener("keydown", (e) => {
    if (e.ctrlKey && e.key === "`") { e.preventDefault(); toggleTerminal(); }
  });
  const filterSelect = $("#terminal-filter");
  filterSelect?.addEventListener("change", (e) => { filter = e.target.value; body.replaceChildren(); loadHistory(); });
  const history = [];
  let hIdx = 0;
  $("#terminal-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    const v = input.value.trim();
    if (!v) return;
    history.push(v);
    hIdx = history.length;
    input.value = "";
    run(v);
  });
  input?.addEventListener("keydown", (e) => {
    if (e.key === "ArrowUp" && history.length) { hIdx = Math.max(0, hIdx - 1); e.target.value = history[hIdx]; e.preventDefault(); }
    if (e.key === "ArrowDown" && history.length) { hIdx = Math.min(history.length, hIdx + 1); e.target.value = history[hIdx] || ""; e.preventDefault(); }
    if (e.ctrlKey && (e.key === "l" || e.key === "L")) { e.preventDefault(); body.replaceChildren(); }
  });
  // Right-click (or Shift+F10 on a focused line) in the log: copy, clear, filter.
  contextMenu(body, ".tline", (row) => {
    const setFilter = (value) => { if (filterSelect) { filterSelect.value = value; filterSelect.dispatchEvent(new Event("change")); } };
    return [
      { label: "Copy line", action: () => copyText(row.querySelector(".msg")?.textContent || "", "Line") },
      { label: "Copy everything shown", action: () => copyText([...body.querySelectorAll(".tline")].map((n) => n.innerText.replace(/\n/g, " ")).join("\n"), "Terminal") },
      { label: "Clear", hint: "Ctrl+L", action: () => body.replaceChildren() },
      "-",
      ...[["", "Show everything"], ["step", "Only steps"], ["warn", "Only warnings"], ["error", "Only errors"]]
        .map(([value, label]) => ({ label, checked: filter === value, action: () => setFilter(value) })),
    ];
  }, { title: "Terminal" });
  on("terminal", (line) => addLine(line));
  on("connection", ({ connected }) => print(connected ? "connected to Elvin Ace (live)" : "connection lost - reconnecting…", connected ? "ok" : "warn"));
  on("job.done", (j) => {
    const job = followed.get(j.job_id);
    if (!job) return;
    followed.delete(j.job_id);
    if (j.status === "succeeded" && voiceOn()) speakAnswer(job);
  });
  api.get("/api/terminal/cwd").then((r) => setPrompt(r.cwd)).catch(() => {});
  await loadHistory();
}

const historyUrl = (offset) => `/api/terminal?limit=${PAGE}&offset=${offset}${filter ? `&level=${encodeURIComponent(filter)}` : ""}`;

async function loadHistory() {
  Object.assign(feed, { next: null, oldest: Infinity, extra: 0 });
  try {
    const page = await api.get(historyUrl(0));
    page.items.slice().reverse().forEach((l) => addLine(l));
    feed.next = page.next_offset;
    feed.oldest = Math.min(...page.items.map((l) => l.id));
    if (feed.next !== null) body.prepend(olderButton());
  } catch { /* ignore */ }
}

function olderButton() {
  olderBtn ??= el("button", { type: "button", class: "btn-ghost btn-xs mx-auto flex text-[#a1a7bb]", text: "Load older lines",
    title: `Show the ${PAGE} lines before the first one here` , onclick: loadOlder });
  return olderBtn;
}

async function loadOlder() {
  if (feed.next === null || olderBtn.disabled) return;
  olderBtn.disabled = true;
  try {
    const page = await api.get(historyUrl(feed.next));
    const height = body.scrollHeight;
    const fresh = page.items.filter((l) => l.id < feed.oldest); // new lines moved the pages meanwhile: no line twice
    fresh.forEach((l) => addLine(l, { prepend: true }));
    feed.extra += fresh.length;
    feed.oldest = Math.min(feed.oldest, ...fresh.map((l) => l.id));
    feed.next = page.next_offset;
    body.scrollTop += body.scrollHeight - height; // the line being read stays where it is
    if (feed.next === null) olderBtn.remove();
  } catch (e) { print(`Could not load older lines: ${e.message}`, "warn"); }
  olderBtn.disabled = false;
}
