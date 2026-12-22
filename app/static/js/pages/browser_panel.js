/*! Elvin Ace - browser_panel.js: the AI side panel of the built-in browser.
    The user picks a chat (or "New chat about this page") and asks from here. The message goes to that chat together
    with the page of the current tab (POST /api/chats/{id}/messages with page: {tab}; the server reads the page
    itself), so the conversation and its context are the same on the Chat page and on every device.
    "References" lists the web sources and pages each answer used (GET /api/browser/chats/{id}/references).
    Replies stream in (job.delta); a reply that was already running when the chat was opened is polled instead. */
import { api, qs } from "../core/api.js";
import { $, $$, debounce, el, svgIcon, timeAgo, toast } from "../core/ui.js";
import { on, onSync } from "../core/realtime.js";
import { setMarkdown } from "../core/md.js";
import { state as shellState } from "../core/shell.js";
import { GLOBE, linkCitations, sourcesRow } from "./chat_sources.js";

const KEY = "bv-chat"; // the chat picked last, on this device
const OPEN = new Set(["pending", "streaming"]);
const QUICK = {
  summarize: () => "Summarize this page.",
  explain: () => "Explain this page in simple words.",
  facts: () => "List the key facts on this page as short bullet points.",
  translate: (lang) => `Translate the main text of this page into ${lang}.`,
};
const isWeb = (url) => /^https?:\/\//i.test(url || "");
const hostOf = (url) => { try { return new URL(url).hostname.replace(/^www\./, ""); } catch { return ""; } };

export function chatPanel({ activeTab, openUrl, quickAnswer }) {
  const log = $("#bv-chat-log");
  const refs = $("#bv-refs");
  const menu = $("#bv-chat-menu");
  const pick = $("#bv-chat-pick");
  const input = $("#bv-chat-input");
  const sendBtn = $("#bv-chat-send");
  const stopBtn = $("#bv-chat-stop");
  const webBtn = $("#bv-chat-web");
  let chat = null; // null = the next question starts a new chat
  let view = "chat";
  let include = true; // send the page along
  let web = false;
  let oldest = null;
  let selection = "";
  let polling = null;
  const entries = new Map(); // message id -> {id, role, row, body, extra, text, status, meta, follow, step}
  const jobs = new Map(); // job id -> message id
  const early = new Map(); // job id -> text streamed before its message was known here

  /* ---------------------------------------------------------- the page of the current tab */
  const usable = (t) => Boolean(t) && isWeb(t.url) && !t.private && !t.bot_block;
  function renderPage() {
    const t = activeTab();
    const box = $("#bv-page-chip");
    const ok = usable(t);
    box.classList.toggle("hidden", !t || !isWeb(t.url));
    box.classList.toggle("is-off", !ok || !include);
    const check = $("#bv-page-include");
    check.checked = ok && include;
    check.disabled = !ok;
    const name = t ? t.title || hostOf(t.url) : "";
    $("#bv-page-name").textContent = !t ? "" : t.private ? "Private tab: its page is never sent to a chat"
      : t.bot_block ? "This site shows a bot check instead of the page" : name;
    box.title = !ok ? "" : include ? `Sent with your question:\n${name}\n${t.url}` : "This page is not sent with your question";
    const chosen = $("#bv-page-selection");
    const show = ok && include && selection.trim().length > 0;
    chosen.classList.toggle("hidden", !show);
    chosen.textContent = show ? `Selected: “${selection.trim().replace(/\s+/g, " ").slice(0, 90)}${selection.trim().length > 90 ? "…" : ""}”` : "";
    input.placeholder = ok && include ? "Ask about this page…" : chat ? "Message this chat…" : "Ask anything…";
    if (!chat && !entries.size) renderIntro();
  }
  $("#bv-page-include").addEventListener("change", (e) => { include = e.target.checked; renderPage(); });
  on("browser.selection", (s) => { if (s && s.tab === activeTab()?.id) { selection = s.text || ""; renderPage(); } });

  /* ---------------------------------------------------------- which chat */
  function renderChat() {
    $("#bv-chat-name").textContent = chat ? chat.title || "Chat" : "New chat about this page";
    pick.title = chat ? `Your questions go to “${chat.title}” - click to choose another chat` : "Your question starts a new chat - click to choose one of your chats instead";
    const open = $("#bv-chat-open");
    open.classList.toggle("hidden", !chat);
    open.href = chat ? `/chat/${chat.id}` : "/chat";
    try { if (chat) localStorage.setItem(KEY, String(chat.id)); else localStorage.removeItem(KEY); } catch { /* private window */ }
    renderPage();
  }
  function reset() {
    entries.clear();
    jobs.clear();
    early.clear();
    oldest = null;
    clearTimeout(polling);
    log.replaceChildren();
    refs.replaceChildren();
    $("#bv-ref-count").classList.add("hidden");
    busyState();
  }
  function newChat() {
    chat = null;
    reset();
    setView("chat");
    renderChat();
    renderIntro();
  }
  async function selectChat(id, { quiet = false } = {}) {
    let found = null;
    try { found = await api.get(`/api/chats/${id}`); } catch (e) {
      if (!quiet) toast(e.message, { level: "error" });
      newChat();
      return;
    }
    chat = found;
    reset();
    renderChat();
    log.replaceChildren(el("div", { class: "skeleton h-14" }), el("div", { class: "skeleton mt-2 h-24" }));
    await loadMessages(true);
    if (view === "refs") loadRefs();
  }

  function closeMenu() { menu.classList.add("hidden"); pick.setAttribute("aria-expanded", "false"); }
  async function openMenu() {
    menu.classList.remove("hidden");
    pick.setAttribute("aria-expanded", "true");
    $("#bv-chat-search").value = "";
    $("#bv-chat-search").focus();
    await listChats("");
  }
  let asked = 0;
  async function listChats(q) {
    const ticket = asked += 1;
    const list = $("#bv-chat-list");
    let page = null;
    try { page = await api.get(`/api/chats${qs({ all: "true", limit: 20, q })}`); } catch (e) {
      list.replaceChildren(el("p", { class: "p-2 text-xs text-bad", text: e.message }));
      return;
    }
    if (ticket !== asked) return; // a newer search is on its way
    list.replaceChildren(...(page.items.length ? page.items.map((c) => {
      const item = el("button", { class: `bvp-menu-item ${chat?.id === c.id ? "is-on" : ""}`, type: "button", title: `Ask in “${c.title}”` },
        el("span", { class: "min-w-0 flex-1 truncate", text: c.title || "New chat" }),
        el("span", { class: "shrink-0 text-[10.5px] text-ink-faint", text: timeAgo(c.last_message_at || c.created_at) }));
      item.addEventListener("click", () => { closeMenu(); selectChat(c.id); input.focus(); });
      return item;
    }) : [el("p", { class: "p-2 text-xs text-ink-faint", text: q ? "No chat matches." : "No chats yet." })]));
  }
  pick.addEventListener("click", (e) => { e.stopPropagation(); if (menu.classList.contains("hidden")) openMenu(); else closeMenu(); });
  $("#bv-chat-search").addEventListener("input", debounce((e) => listChats(e.target.value.trim()), 250));
  $("#bv-chat-new").addEventListener("click", () => { closeMenu(); newChat(); input.focus(); });
  menu.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.stopPropagation(); closeMenu(); pick.focus(); } });
  document.addEventListener("click", (e) => { if (!menu.contains(e.target) && !pick.contains(e.target)) closeMenu(); });

  /* ---------------------------------------------------------- messages */
  const atBottom = () => log.scrollTop + log.clientHeight >= log.scrollHeight - 60;
  const toBottom = () => { log.scrollTop = log.scrollHeight; };
  function renderIntro() {
    const t = activeTab();
    const about = usable(t) && include ? t.title || hostOf(t.url) : "";
    log.replaceChildren(el("div", { class: "bvp-intro" },
      el("span", { class: "logo-orb" }),
      el("p", { class: "mt-3 text-sm font-medium text-ink", text: about ? `Ask about “${about.length > 80 ? `${about.slice(0, 79)}…` : about}”` : "Ask Elvin while you browse" }),
      el("p", { class: "mt-1 text-xs text-ink-muted", text: about ? "The page goes along with your question and stays in the chat, so you can keep asking - here or on the Chat page." : "Open a web page to ask about it, or just ask. Your questions and the answers are kept in the chat you choose." })));
  }

  function pageLine(page) {
    if (!isWeb(page?.url)) return null;
    return el("a", { class: "bvp-about", href: page.url, title: `Asked about this page:\n${page.title || ""}\n${page.url}` },
      svgIcon(GLOBE, "size-3 shrink-0"), el("span", { class: "truncate", text: `About: ${page.title || page.url}` }));
  }
  function artifact(a) {
    if (!a?.url) return null;
    if (a.type === "image") return el("img", { src: a.thumb || a.url, alt: a.title || "Picture", class: "mt-2 max-h-56 rounded-lg border border-line" });
    if (a.type === "audio") return el("audio", { controls: true, src: a.url, class: "mt-2 w-full" });
    return el("a", { class: "chip mt-2 mr-1.5 max-w-full", href: a.url }, el("span", { class: "truncate", text: a.title || a.url }));
  }

  function paint(entry, m = {}) {
    const live = OPEN.has(m.status ?? entry.status);
    if (!(live && entry.follow)) entry.text = m.content ?? entry.text; // a followed reply is ahead of its saved copy
    entry.status = m.status ?? entry.status;
    entry.meta = { ...entry.meta, ...(m.meta || {}) };
    if (m.job_id && !jobs.has(m.job_id)) {
      jobs.set(m.job_id, entry.id);
      if (entry.follow && early.has(m.job_id)) entry.text += early.get(m.job_id);
      early.delete(m.job_id);
    }
    if (entry.role === "user") {
      entry.body.textContent = entry.text;
      entry.extra.replaceChildren(pageLine(entry.meta.page) || "");
      return;
    }
    if (live && !entry.text) {
      entry.body.replaceChildren(el("span", { class: "flex items-center gap-2 text-xs text-ink-faint" },
        el("span", { class: "typing" }, el("span"), el("span"), el("span")), el("span", { class: "truncate", text: entry.step || "" })));
    } else {
      setMarkdown(entry.body, entry.text);
      linkCitations(entry.body, entry.meta.sources);
    }
    const waiting = (entry.meta.cards || []).filter((c) => c.status === "pending").length;
    entry.extra.replaceChildren(...[
      ...(entry.meta.artifacts || []).slice(0, 6).map(artifact),
      sourcesRow(entry.meta.sources),
      waiting ? el("a", { class: "chip mt-2", href: `/chat/${chat.id}`, title: "Open the chat to review what Elvin wants to do" }, "Waits for your approval - open the chat") : null,
      entry.status === "error" ? el("div", { class: "alert alert-error mt-2 text-xs", role: "status", text: entry.meta.error || "The reply failed - ask again." }) : null,
      entry.status === "stopped" ? el("span", { class: "badge mt-1", text: "Stopped" }) : null,
    ].filter(Boolean));
  }

  function makeEntry(m, { follow = false } = {}) {
    if (entries.has(m.id)) return entries.get(m.id);
    const user = m.role === "user";
    const body = el("div", { class: user ? "whitespace-pre-wrap break-words" : "prose-chat text-[13.5px]" });
    const extra = el("div", {});
    const entry = { id: m.id, role: user ? "user" : "assistant", body, extra, text: "", status: m.status, meta: {}, step: "", follow,
      row: el("div", { class: `bvp-msg ${user ? "is-user" : "is-ai"}`, dataset: { id: m.id } }, body, extra) };
    entries.set(m.id, entry);
    if (follow) entry.text = m.content || "";
    paint(entry, m);
    return entry;
  }
  function append(m, opts) {
    if (entries.has(m.id) || !["user", "assistant"].includes(m.role)) return;
    const stick = atBottom();
    log.querySelector(".bvp-intro")?.remove();
    log.append(makeEntry(m, opts).row);
    if (stick) toBottom();
    busyState();
  }

  async function loadMessages(first) {
    if (!chat) return;
    const id = chat.id;
    let page = null;
    try { page = await api.get(`/api/chats/${id}/messages${qs({ before: first ? undefined : oldest, limit: 30 })}`); } catch (e) {
      log.replaceChildren(el("div", { class: "alert alert-error text-xs", text: e.message }));
      return;
    }
    if (chat?.id !== id) return;
    if (first) { entries.clear(); log.replaceChildren(); }
    log.querySelector(".bvp-older")?.remove();
    const height = log.scrollHeight;
    log.prepend(...page.items.filter((m) => ["user", "assistant"].includes(m.role)).map((m) => makeEntry(m).row));
    oldest = page.before;
    if (page.has_more) {
      const more = el("button", { class: "bvp-older btn-ghost btn-xs mx-auto", type: "button", title: "Load the messages before these" }, "Earlier messages");
      more.addEventListener("click", () => loadMessages(false));
      log.prepend(more);
    }
    if (first) toBottom(); else log.scrollTop += log.scrollHeight - height;
    if (!entries.size) renderIntro();
    busyState();
    poll();
  }

  async function refresh() {
    if (!chat) return;
    const id = chat.id;
    const page = await api.get(`/api/chats/${id}/messages?limit=20`).catch(() => null);
    if (!page || chat?.id !== id) return;
    const newest = Math.max(0, ...entries.keys());
    for (const m of page.items) {
      if (entries.has(m.id)) { const stick = atBottom(); paint(entries.get(m.id), m); if (stick) toBottom(); } else if (m.id > newest) append(m);
    }
    busyState();
    if (view === "refs") loadRefs();
  }
  /* A reply that was already being written when this chat was opened: follow its saved copy. */
  function poll() {
    clearTimeout(polling);
    if (![...entries.values()].some((e) => OPEN.has(e.status) && !e.follow)) return;
    polling = setTimeout(async () => { await refresh(); poll(); }, 1300);
  }
  function busyState() { stopBtn.classList.toggle("hidden", ![...entries.values()].some((e) => e.role === "assistant" && OPEN.has(e.status))); }

  on("job.delta", (d) => {
    const entry = entries.get(jobs.get(d?.job_id));
    if (!entry) {
      if (chat && d?.chat_id === chat.id) {
        early.set(d.job_id, `${early.get(d.job_id) || ""}${d.delta}`);
        if (early.size > 10) early.delete(early.keys().next().value);
      }
      return;
    }
    if (!entry.follow) return;
    const stick = atBottom();
    entry.text += d.delta;
    entry.status = "streaming";
    setMarkdown(entry.body, entry.text);
    if (stick) toBottom();
  });
  on("terminal", (line) => {
    const entry = entries.get(jobs.get(line?.job_id));
    if (!entry || entry.text || line.level !== "step" || !OPEN.has(entry.status)) return;
    entry.step = String(line.message || "").slice(0, 120);
    paint(entry);
  });
  on("job.done", (d) => { if (jobs.has(d?.job_id)) refresh(); });
  let wasDown = false;
  on("connection", ({ connected }) => { if (connected && wasDown) refresh(); wasDown = !connected; });
  onSync("message", (msg) => {
    if (!chat || msg.data?.chat_id !== chat.id) return;
    if (msg.action === "delete") { entries.get(msg.id)?.row.remove(); entries.delete(msg.id); busyState(); return; }
    if (msg.action === "create" && msg.data.role) append(msg.data, { follow: msg.data.role === "assistant" });
    else if (msg.action === "update") refresh();
  });
  onSync("chat", (msg) => {
    if (!chat || msg.id !== chat.id) return;
    if (msg.action === "delete") { toast("This chat was deleted.", { level: "info" }); newChat(); }
    else if (msg.action === "update" && msg.data?.title) { chat = { ...chat, ...msg.data }; renderChat(); }
  });

  /* ---------------------------------------------------------- asking */
  async function ask(text) {
    const question = String(text || "").trim();
    if (!question || sendBtn.dataset.localBusy) return false;
    if (!shellState.queue.accepting) { toast("The AI queue is full - your question can be sent as soon as a worker is free.", { level: "warn" }); return false; }
    const t = activeTab();
    const withPage = include && usable(t);
    setView("chat");
    sendBtn.dataset.localBusy = "1";
    sendBtn.disabled = true;
    try {
      if (!chat) {
        chat = await api.post("/api/chats", { title: withPage ? (t.title || hostOf(t.url)).slice(0, 80) : "New chat" });
        reset();
        renderChat();
      }
      const body = { content: question, effort: chat.effort || "medium" };
      if (withPage) body.page = { tab: t.id };
      if (web) body.web = true;
      const res = await api.post(`/api/chats/${chat.id}/messages`, body);
      append(res.user_message);
      append({ ...res.assistant_message, job_id: res.job_id }, { follow: true });
      toBottom();
      return true;
    } catch (e) {
      toast(e.message, { level: e.status === 429 ? "warn" : "error", title: e.status === 429 ? "Busy" : "Not sent" });
      return false;
    } finally {
      delete sendBtn.dataset.localBusy;
      sendBtn.disabled = !shellState.queue.accepting;
    }
  }
  function autosize() { input.style.height = "auto"; input.style.height = `${Math.min(160, input.scrollHeight)}px`; }
  async function submit() {
    if (await ask(input.value)) { input.value = ""; autosize(); }
    input.focus();
  }
  $("#bv-chat-form").addEventListener("submit", (e) => { e.preventDefault(); submit(); });
  input.addEventListener("input", autosize);
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); } });
  webBtn.addEventListener("click", () => {
    web = !web;
    webBtn.setAttribute("aria-pressed", String(web));
    webBtn.title = web ? "Searching the web too is on: the answer also uses other pages and lists them - click to turn it off" : "Search the web too: the answer also uses other pages and lists them";
  });
  stopBtn.addEventListener("click", async () => { if (chat) await api.post(`/api/chats/${chat.id}/stop`, {}).catch((e) => toast(e.message, { level: "error" })); });
  $$("[data-quick]").forEach((b) => b.addEventListener("click", () => {
    const t = activeTab();
    const lang = $("#bv-ai-lang").value;
    if (!t || !isWeb(t.url)) { toast("Open a web page first.", { level: "warn" }); return; }
    if (t.private) { quickAnswer(b.dataset.quick === "facts" ? "summarize" : b.dataset.quick, { language: lang }); return; } // nothing of a private tab is kept in a chat
    include = true;
    renderPage();
    ask(QUICK[b.dataset.quick](lang));
  }));

  /* ---------------------------------------------------------- references */
  function setView(name) {
    view = name;
    log.classList.toggle("hidden", name !== "chat");
    refs.classList.toggle("hidden", name !== "refs");
    $$("[data-view]").forEach((b) => { b.classList.toggle("is-on", b.dataset.view === name); b.setAttribute("aria-selected", String(b.dataset.view === name)); });
    if (name === "refs") loadRefs();
  }
  function refItem(s) {
    return el("a", { class: "bvp-ref", href: s.url, title: `Open in a new tab of this browser:\n${s.url}` },
      el("span", { class: "bvp-ref-n" }, s.n ? String(s.n) : svgIcon(GLOBE, "size-3.5")),
      el("span", { class: "min-w-0 flex-1" },
        el("span", { class: "block break-words text-[13px] font-medium leading-snug text-ink", text: s.title }),
        el("span", { class: "block truncate text-[11.5px] text-ink-faint", text: s.kind === "page" ? `${s.domain} · the page you asked about` : s.domain }),
        s.snippet ? el("span", { class: "mt-0.5 line-clamp-2 block text-xs text-ink-muted", text: s.snippet }) : null));
  }
  async function loadRefs(before = null) {
    if (!chat) { refs.replaceChildren(el("div", { class: "empty py-10 text-sm", text: "Ask something first: the pages and web sources of each answer are listed here." })); return; }
    const id = chat.id;
    const res = await api.get(`/api/browser/chats/${id}/references${qs({ before: before || undefined, limit: 20 })}`).catch((e) => { toast(e.message, { level: "error" }); return null; });
    if (!res || chat?.id !== id) return;
    const groups = res.items.map((item) => el("section", { class: "bvp-refs-group" },
      el("h3", { class: "truncate text-[12px] font-medium text-ink-muted", title: item.question, text: item.question || "Answer" }),
      item.sources.map(refItem)));
    refs.querySelector(".bvp-older")?.remove();
    if (before) refs.append(...groups);
    else refs.replaceChildren(...(groups.length ? groups : [el("div", { class: "empty py-10 text-sm", text: "No answer in this chat used a page or a web source yet." })]));
    if (res.before) {
      const more = el("button", { class: "bvp-older btn-ghost btn-xs mx-auto", type: "button", title: "Load the references of earlier answers" }, "Earlier answers");
      more.addEventListener("click", () => loadRefs(res.before));
      refs.append(more);
    }
    const count = new Set([...refs.querySelectorAll(".bvp-ref")].map((a) => a.href)).size;
    $("#bv-ref-count").textContent = String(count);
    $("#bv-ref-count").classList.toggle("hidden", !count);
  }
  $$("[data-view]").forEach((b) => b.addEventListener("click", () => setView(b.dataset.view)));

  /* Links in answers and references open here, in this browser; Ctrl / middle click keep their usual meaning. */
  for (const box of [log, refs]) {
    box.addEventListener("click", (e) => {
      const a = e.target.closest("a[href]");
      if (!a || e.ctrlKey || e.metaKey || e.shiftKey || !isWeb(a.getAttribute("href"))) return;
      e.preventDefault();
      openUrl(a.href);
    });
  }

  let remembered = null;
  try { remembered = Number(localStorage.getItem(KEY)) || null; } catch { /* private window */ }
  if (remembered) selectChat(remembered, { quiet: true }); else newChat();
  return { ask, onTab: () => { selection = ""; renderPage(); }, onPage: renderPage, focus: () => input.focus() };
}
