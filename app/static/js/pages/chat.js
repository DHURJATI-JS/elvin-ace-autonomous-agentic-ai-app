/*! Elvin Ace - chat page: chat list (paginated, live, drag to reorder, phone drawer, project filter) + streaming
    conversation (joins a reply that is already streaming, with its steps timeline), regenerate any reply / edit &
    resend the last message, pictures, files and whole folders as attachments. */
import { api, newKey, qs } from "../core/api.js";
import { $, confirmDialog, debounce, dialog, el, fmtBytes, promptDialog, svgIcon, timeAgo, toast } from "../core/ui.js";
import { isConnected, on, onSync } from "../core/realtime.js";
import { setMarkdown } from "../core/md.js";
import { showApproval, state as shellState } from "../core/shell.js";
import { speak } from "../voice.js";
import { mergeSteps, mergeStream, skipKnown, skipPending } from "./chat_stream.js";
import { linkCitations, searchedText, sourcesRow, textWithSources, webMark, webToggle } from "./chat_sources.js";
import { cameraProblem, screenCaptureProblem, takePhoto, takeScreenshot } from "../capture.js";
import { chooseExport } from "../chat-export.js";
import { openChatDetails } from "../chat-details.js";
import { scheduledTaskCard } from "./scheduled_card.js";
import { TEACH_URL, teachCard } from "./teach_steps.js";
import { answerNote, questionCard } from "./question_card.js";
import { linkPreviews } from "./link_previews.js";

const main = $("#chat-main");
const inner = $("#messages-inner");
const scroller = $("#messages");
const input = $("#composer-input");
const sendBtn = $("#send-btn");
const stopBtn = $("#stop-btn");
const effortSel = $("#effort");
const web = webToggle($("#web-btn")); // "Search the web": on until turned off, per device
const listEl = $("#chat-list");
const sidebar = $("#chat-sidebar");
const scrim = $("#chat-drawer-scrim");
const num = (value, fallback) => Number(value) || fallback;
const LIMIT = {
  chars: num(main.dataset.maxChars, 8000), attachments: num(main.dataset.maxAttachments, 20),
  pictures: num(main.dataset.maxPictures, 6), pictureMb: num(main.dataset.pictureMb, 8),
  folders: num(main.dataset.maxFolders, 5), folderFiles: num(main.dataset.folderFiles, 1000),
  folderMb: num(main.dataset.folderMb, 500), fileMb: num(main.dataset.fileMb, 25), requestMb: num(main.dataset.requestMb, 26),
};
const MB = 1024 * 1024;
/* Tool / VCS / cache folders are never attached (they are never uploaded to GitHub either). */
const JUNK_DIRS = new Set([".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".next", ".gradle", ".cache"]);

let chatId = Number(main.dataset.chatId) || null;
let oldest = null;
let hasOlder = false;
let listOffset = 0;
let listNext = 0;
let listQuery = "";
let listArchived = false;
const startProject = new URLSearchParams(location.search).get("project") || "";
let listProject = /^\d+$/.test(startProject) ? startProject : ""; // /chat?project=<id> (Projects -> "Open chats")
const projectNames = new Map();
const bubbles = new Map(); // message id -> {row, body, steps, meta, text, status, role, joining, live, base, skip, stepLines, ...}
const jobToMsg = new Map();
const earlyDeltas = new Map(); // job id -> text streamed before this page knew the message
const earlySteps = new Map(); // job id -> steps logged before this page knew the message
const goneJobs = new Set(); // jobs of removed replies: their late events are ignored
const approvalStatus = new Map(); // approval id -> latest status seen live
let attachments = []; // {kind: "file", id, name} | {kind: "image", name, dataUrl} | {kind: "folder", name, batch, file_ids, files, bytes, uploading}
let uploading = 0;

/* ------------------------------------------------------------ phone drawer */
/* Below the 56 px topbar: #main is its own stacking context, so the topbar always stays on top (and usable). */
const DRAWER = ["!flex", "fixed", "top-14", "bottom-0", "left-0", "z-50", "shadow-2xl", "!bg-surface-1"];
const drawerOpen = () => sidebar.dataset.drawer === "open";
function openDrawer() {
  sidebar.classList.add(...DRAWER);
  sidebar.dataset.drawer = "open";
  scrim.classList.remove("hidden");
  $("#chat-drawer-btn")?.setAttribute("aria-expanded", "true");
  $("#chat-drawer-close")?.focus({ preventScroll: true });
}
function closeDrawer({ focus = false } = {}) {
  if (!drawerOpen()) return;
  sidebar.classList.remove(...DRAWER);
  delete sidebar.dataset.drawer;
  scrim.classList.add("hidden");
  const btn = $("#chat-drawer-btn");
  btn?.setAttribute("aria-expanded", "false");
  if (focus) btn?.focus({ preventScroll: true });
}

/* ------------------------------------------------------------ chat list */
function chatItem(c) {
  const a = el("a", { href: `/chat/${c.id}`, role: "listitem", draggable: "true",
    class: `group flex items-center gap-2 rounded-lg px-2.5 py-2 text-[13.5px] transition hover:bg-surface-2 ${c.id === chatId ? "bg-brand-500/12 text-ink" : "text-ink-muted"}`,
    dataset: { id: c.id } },
    c.pinned ? el("span", { class: "text-brand-400", title: "Pinned", text: "●" }) : null,
    el("span", { class: "truncate flex-1", text: c.title || "New chat" }),
    c.api ? el("span", { class: "badge badge-brand max-w-28 truncate", title: `Chat of the API key “${c.api.name}”: ${c.api.policy}`, text: `API · ${c.api.name}` }) : null,
    el("span", { class: "text-[10.5px] text-ink-faint group-hover:hidden", text: timeAgo(c.last_message_at || c.created_at) }),
    el("button", { class: "hidden group-hover:inline-grid btn-icon size-6", type: "button", "aria-label": "Chat actions", title: "Chat actions: rename, pin, archive, move, export or delete (or right-click the chat)", dataset: { menu: c.id }, text: "⋯" }));
  a.addEventListener("click", (e) => {
    if (e.target.closest("[data-menu]")) { e.preventDefault(); chatMenu(c); return; }
    e.preventDefault();
    openChat(c.id, c.title);
  });
  a.addEventListener("contextmenu", (e) => { e.preventDefault(); chatMenu(c); });
  a.addEventListener("dragstart", (e) => { e.dataTransfer.setData("application/x-elvin-chat", String(c.id)); e.dataTransfer.setData("text/plain", String(c.id)); a.classList.add("opacity-50"); });
  a.addEventListener("dragend", () => a.classList.remove("opacity-50"));
  a.addEventListener("dragover", (e) => { if (![...e.dataTransfer.types].includes("application/x-elvin-chat")) return; e.preventDefault(); a.classList.add("ring-1", "ring-brand-500/50"); });
  a.addEventListener("dragleave", () => a.classList.remove("ring-1", "ring-brand-500/50"));
  a.addEventListener("drop", async (e) => {
    const moved = e.dataTransfer.getData("application/x-elvin-chat");
    if (!moved) return;
    e.preventDefault();
    e.stopPropagation();
    a.classList.remove("ring-1", "ring-brand-500/50");
    const dragged = listEl.querySelector(`[data-id="${CSS.escape(moved)}"]`);
    if (!dragged || dragged === a) return;
    listEl.insertBefore(dragged, a);
    // Relative move: the server renumbers ALL chats, so the ones not loaded in this list keep their order.
    try { await api.post("/api/chats/reorder", { id: Number(moved), before_id: c.id }); } catch (err) { toast(err.message, { level: "error" }); loadChats(true); }
  });
  return a;
}

function emptyListText() {
  if (listQuery) return "No chats match";
  if (listArchived) return "No archived chats";
  return listProject ? "No chats in this project yet" : "No chats yet";
}

async function loadChats(reset = true) {
  if (reset) { listOffset = 0; listNext = 0; listEl.replaceChildren(...[1, 2, 3, 4].map(() => el("div", { class: "skeleton h-9 m-1" }))); }
  if (listNext === null) return;
  try {
    const page = await api.get(`/api/chats${qs({ q: listQuery, archived: listArchived, project_id: listProject || undefined, offset: reset ? 0 : listNext, limit: 40 })}`);
    if (reset) listEl.replaceChildren();
    listEl.querySelector(".load-more")?.remove();
    page.items.forEach((c) => listEl.append(chatItem(c)));
    listNext = page.next_offset;
    if (listNext !== null) {
      const more = el("button", { class: "load-more btn-ghost btn-xs w-full justify-center my-2", type: "button", title: "Load older chats" }, "Load more");
      more.addEventListener("click", () => loadChats(false));
      listEl.append(more);
    }
    if (reset && !page.items.length) listEl.append(el("div", { class: "empty py-10 text-xs", text: emptyListText() }));
  } catch (e) {
    if (reset) listEl.replaceChildren(el("div", { class: "alert alert-error m-2 text-xs", text: e.message }));
    else toast(e.message, { level: "error", title: "Older chats" }); // the chats that are already there stay
  }
}

function renderFilterChip() {
  const box = $("#chat-filter");
  if (!listProject) { box.replaceChildren(); box.classList.add("hidden"); return; }
  const clear = el("button", { type: "button", class: "text-ink-faint hover:text-bad", "aria-label": "Clear the project filter", title: "Show the chats without a project", text: "✕" });
  clear.addEventListener("click", () => setProject(""));
  box.replaceChildren(el("span", { class: "chip", dataset: { filterProject: listProject } },
    el("span", { class: "max-w-48 truncate", text: `📁 ${projectNames.get(listProject) || `Project #${listProject}`}` }), clear));
  box.classList.remove("hidden");
}

function setProject(value) {
  listProject = value ? String(value) : "";
  $("#chat-project").value = listProject;
  const url = new URL(location.href);
  if (listProject) url.searchParams.set("project", listProject); else url.searchParams.delete("project");
  history.replaceState(history.state, "", `${url.pathname}${url.search}`);
  renderFilterChip();
  loadChats(true);
}

async function loadProjects() {
  const sel = $("#chat-project");
  try {
    const page = await api.get("/api/projects?limit=100");
    projectNames.clear();
    page.items.forEach((p) => projectNames.set(String(p.id), p.name));
    const options = [el("option", { value: "", text: "No project" }), ...page.items.map((p) => el("option", { value: p.id, text: `📁 ${p.name}` }))];
    if (listProject && !projectNames.has(listProject)) options.push(el("option", { value: listProject, text: `📁 Project #${listProject}` }));
    sel.replaceChildren(...options);
    sel.value = listProject;
  } catch { /* ignore */ }
  renderFilterChip();
}

/* The chat of an API key: the key's policy holds for everyone who writes in it - said above the messages, with a
   link to change it. */
function showApiBar(c) {
  document.getElementById("api-bar")?.remove();
  if (!c?.api) return;
  const { name, policy, key_id: keyId, removed, active } = c.api;
  const state = removed ? " The key was removed: nothing is permitted here any more." : active ? "" : " The key is revoked: the app behind it is locked out.";
  $("#messages").before(el("div", { id: "api-bar", class: "flex flex-wrap items-center gap-x-2 gap-y-1 border-b border-line bg-surface-1/60 px-4 py-2 text-xs", role: "note" },
    el("span", { class: "badge badge-brand", text: `API · ${name}` }),
    el("span", { class: "text-ink-muted min-w-0 break-words", title: "These limits hold for your own messages here as well" }, "Limited by API key ", el("strong", { class: "text-ink", text: name }), `: ${policy}.${state}`),
    removed ? null : el("a", { class: "underline ml-auto", href: `/api-keys?key=${keyId}`, title: "Change what this key - and this chat - may do", text: "Edit policy" })));
}

async function refreshApiBar() {
  if (!chatId) { showApiBar(null); return; }
  const id = chatId;
  try { const c = await api.get(`/api/chats/${id}`); if (id === chatId) showApiBar(c); } catch { /* the chat is gone */ }
}

async function chatMenu(c) {
  const choice = await dialog({ title: c.title || "Chat", message: "What do you want to do with this chat?", actions: [
    { label: "Chat details", value: "details" },
    { label: "Rename", value: "rename" }, { label: c.pinned ? "Unpin" : "Pin", value: "pin" },
    { label: c.archived ? "Unarchive" : "Archive", value: "archive" }, { label: "Move to project", value: "move" },
    { label: "Export…", value: "export" }, { label: "Delete", value: "delete", kind: "danger" }] });
  try {
    if (choice === "details") await openChatDetails(c.id, c.title || "Chat");
    else if (choice === "rename") {
      const t = await promptDialog("Rename chat", { value: c.title, label: "Title" });
      if (t) await api.patch(`/api/chats/${c.id}`, { title: t });
    } else if (choice === "pin") await api.patch(`/api/chats/${c.id}`, { pinned: !c.pinned });
    else if (choice === "archive") await api.patch(`/api/chats/${c.id}`, { archived: !c.archived });
    else if (choice === "export") await chooseExport(c.id);
    else if (choice === "move") {
      const page = await api.get("/api/projects?limit=100");
      const select = el("select", { title: "The chat's files and memories belong to this project", class: "input mt-2" }, el("option", { value: "", text: "No project" }), ...page.items.map((p) => el("option", { value: p.id, text: p.name })));
      select.value = c.project_id ?? "";
      const ok = await dialog({ title: "Move chat to a project", body: select, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Move", value: true, kind: "primary" }] });
      if (ok) await api.patch(`/api/chats/${c.id}`, { move_to_project: true, project_id: select.value ? Number(select.value) : null });
    } else if (choice === "delete" && c.api && !c.api.deletable) {
      const go = await dialog({ title: "This chat cannot be deleted yet", tone: "info", message: `It belongs to the API key “${c.api.name}” and keeps everything that key sends and gets. Revoke the key first, then you can delete the chat.`, actions: [{ label: "Close", value: false, kind: "ghost" }, { label: "Open API keys", value: true, kind: "primary" }] });
      if (go) location.href = "/api-keys";
    } else if (choice === "delete") {
      if (await confirmDialog("Delete this chat?", `“${c.title}” and all its messages will be deleted on every device. This cannot be undone.`, { danger: true, okLabel: "Delete" })) {
        await api.del(`/api/chats/${c.id}`);
        if (c.id === chatId) { chatId = null; history.replaceState(null, "", "/chat"); renderWelcome(); }
        toast("Chat deleted", { level: "success" });
      }
    }
  } catch (e) { toast(e.message, { level: "error" }); }
}

/* ------------------------------------------------------------ messages */
function providerBadge(meta) {
  if (!meta?.provider) return null;
  const label = { gateway: "Gemma · gateway", docker_gemma: "Gemma · Docker fallback", docker_qwen: "Qwen3-Coder", gpu_qwen: "Qwen3-Coder · GPU", claude: "Claude" }[meta.provider] || meta.provider;
  return el("span", { class: `badge ${meta.fallback ? "badge-warn" : "badge-brand"}`, title: meta.model || "", text: label });
}

const STEP_ICON = { done: "✓", ok: "✓", running: "…", pending: "·", waiting: "⏸", skipped: "↷", failed: "✖", error: "✖" };
const RISK_BADGE = { low: "badge-ok", medium: "badge-warn", high: "badge-bad", critical: "badge-bad" };
const OPEN = new Set(["pending", "streaming"]);
const SETTLED = new Set(["done", "error", "stopped"]);
const STEP_LEVELS = new Set(["step", "warn", "error"]); // terminal lines shown under a reply
const LIVE_STEPS = 12; // lines shown while a reply runs (a finished one lists them all, collapsed)
const PENDING_STEP_MS = 2500; // a step saved before this page asked may still arrive live for this long
const PATH = {
  regenerate: "M3 12a9 9 0 0 1 15.5-6.3L21 8M21 3v5h-5M21 12a9 9 0 0 1-15.5 6.3L3 16M3 21v-5h5",
  edit: "M4 20h4L19 9l-4-4L4 16z",
};

function renderPlan(meta, container) {
  const steps = meta?.plan?.steps || [];
  // one step that worked is in the steps timeline already: "Plan: working it out" said nothing new
  if (!steps.length || (steps.length === 1 && steps[0].status === "ok" && !meta.skill?.title)) return;
  const box = el("div", { class: "steps my-2" },
    el("div", { class: "text-[11px] uppercase tracking-wide text-ink-faint mb-1", text: meta.skill?.title ? `Plan · skill: ${meta.skill.title}` : "Plan" }));
  for (const st of steps.slice(0, 16)) {
    const status = st.status || "pending";
    box.append(el("div", { class: status === "failed" || status === "error" ? "text-bad" : status === "waiting" ? "text-warn" : "" ,
      text: `${STEP_ICON[status] || "·"} ${st.label || st.tool}${st.error ? ` - ${st.error}` : ""}` }));
  }
  container.append(box);
}

/* An approval card shows the approval's newest status: from a live event, or from the server (current on load). */
function cardStatus(card) {
  const live = approvalStatus.get(card.approval_id);
  if (live && live !== "pending") return live;
  return card.status || live || "pending";
}

function renderCards(meta, container) {
  for (const card of meta?.cards || []) {
    if (card.type === "scheduled_task") { container.append(scheduledTaskCard(card)); continue; }
    const status = cardStatus(card);
    const node = el("div", { class: "mt-2 card p-3 border-l-4 border-l-brand-500", dataset: { approvalCard: card.approval_id } },
      el("div", { class: "flex flex-wrap items-center gap-2" },
        el("span", { class: "font-medium text-sm", text: card.title || "Approval needed" }),
        el("span", { class: `badge ${RISK_BADGE[card.risk] || "badge"}`, text: card.risk || "medium" }),
        el("span", { class: "badge card-status", text: status })),
      card.summary ? el("div", { class: "mt-1 text-[13px] text-ink-muted line-clamp-4", text: card.summary }) : null);
    if (status === "pending") {
      const btn = el("button", { class: "btn btn-primary btn-sm mt-2", type: "button", dataset: { review: "1" }, title: "Open the approval dialog: see the details, then approve or decline", text: card.type === "skill_suggestion" ? "Review skill" : "Review & approve" });
      btn.addEventListener("click", async () => {
        try {
          const page = await api.get("/api/approvals?status=pending&limit=50");
          const a = page.items.find((x) => x.id === card.approval_id);
          if (a) { await showApproval(a); return; }
          toast("This request is no longer pending.", { level: "info" });
          const recent = await api.get("/api/approvals?status=all&limit=100");
          updateApproval(card.approval_id, recent.items.find((x) => x.id === card.approval_id)?.status || "expired");
        } catch (e) { toast(e.message, { level: "error" }); }
      });
      node.append(btn);
    }
    container.append(node);
  }
}

function updateApproval(id, status) {
  if (!id || !status) return;
  approvalStatus.set(id, status);
  document.querySelectorAll(`[data-approval-card="${id}"]`).forEach((node) => {
    const badge = node.querySelector(".card-status");
    if (badge) badge.textContent = status;
    if (status !== "pending") node.querySelector("[data-review]")?.remove();
  });
}

function renderArtifacts(meta, container) {
  for (const a of meta?.artifacts || []) {
    if (a.type === "image") container.append(el("a", { href: a.url, target: "_blank", rel: "noopener" }, el("img", { src: a.thumb || a.url, alt: a.title || "image", class: "mt-2 rounded-xl border border-line max-h-80" })));
    else if (a.type === "audio") container.append(el("div", { class: "mt-2 card p-3" }, el("div", { class: "text-xs text-ink-muted mb-1", text: a.title || "Audio" }), el("audio", { controls: true, src: a.url, class: "w-full" })));
    else if (a.type === "link" && TEACH_URL.test(a.url || "")) container.append(teachCard(Number(TEACH_URL.exec(a.url)[1]))); // "Show me the steps"
    else if (a.type === "file" || a.type === "link" || a.type === "doc") container.append(el("a", { class: "chip mt-2 mr-2", href: a.url, target: a.type === "link" ? "_blank" : undefined, rel: "noopener", text: `📎 ${a.title || a.url}` }));
    else if (a.type === "chart") container.append(el("a", { class: "chip mt-2 mr-2", href: a.url, text: `📊 ${a.title || "Open chart"}` }));
  }
}

/* What the user attached: pictures (stored files - or data URLs in older messages), folders, files. */
function userAttachments(meta) {
  const out = [];
  const pictureIds = (meta.image_file_ids || []).filter((id) => Number.isInteger(id));
  const pictures = [...pictureIds.map((id) => ({ src: `/api/files/${id}/thumb?size=320`, href: `/files/${id}/preview` })),
    ...(meta.images || []).filter((u) => typeof u === "string" && u.startsWith("data:image/") && !u.startsWith("data:image/svg")).map((u) => ({ src: u, href: null }))];
  if (pictures.length) {
    out.push(el("div", { class: "mt-2 flex flex-wrap justify-end gap-1.5" }, pictures.slice(0, 6).map((p) => {
      const img = el("img", { src: p.src, alt: "Picture sent in the chat", loading: "lazy", class: "size-24 rounded-lg border border-line object-cover bg-surface-2" });
      return p.href ? el("a", { href: p.href, target: "_blank", rel: "noopener" }, img) : img;
    })));
  }
  const chips = [];
  if (/^https?:/.test(meta.page?.url || "")) { // asked from the browser's AI panel (browser_panel.js)
    chips.push(el("a", { class: "chip max-w-full", href: `/browser?url=${encodeURIComponent(meta.page.url)}`, dataset: { page: "1" },
      title: `Asked about this page: ${meta.page.title || ""}\n${meta.page.url}\nClick to open it in the built-in browser` }, el("span", { class: "truncate", text: `🌐 About: ${meta.page.title || meta.page.url}` })));
  }
  for (const f of meta.folders || []) chips.push(el("span", { class: "chip", title: f.path || "", text: `📁 ${f.name} · ${f.files} file(s)` }));
  const loose = (meta.attachments || []).filter((id) => !pictureIds.includes(id)).length;
  if (loose) chips.push(el("span", { class: "chip", text: `📎 ${loose} file(s)` }));
  if (chips.length) out.push(el("div", { class: "mt-2 flex flex-wrap justify-end gap-1.5" }, chips));
  return out;
}

/* ``restore`` (default): an open reply this page did not start gets the steps it logged before (from the server). */
function renderMessage(m, { animate = true, restore = true } = {}) {
  if (bubbles.has(m.id)) return bubbles.get(m.id);
  const isUser = m.role === "user";
  const body = el("div", { class: isUser ? "whitespace-pre-wrap break-words text-[14.5px] leading-relaxed" : "prose-chat text-ink" });
  const steps = el("div", { class: "steps hidden" });
  const metaRow = el("div", { class: "mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-ink-faint" });
  const artifacts = el("div", {});
  const row = el("div", { class: `msg-row ${isUser ? "msg-user" : "msg-assistant"} ${animate ? "" : "!animate-none"}`, dataset: { id: m.id } },
    isUser ? null : el("span", { class: "logo-orb !size-7 mt-1" }),
    el("div", { class: "bubble" }, isUser ? null : steps, body, artifacts, metaRow));
  // An open reply that this page did not start: it may have streamed for a while already (see catchUp).
  const entry = { row, body, steps, metaRow, artifacts, meta: m.meta || {}, text: m.content || "", status: m.status, role: m.role,
    created: m.created_at, joining: !isUser && OPEN.has(m.status), live: "", base: "", skip: 0,
    jobId: null, stepLines: [], pending: [], pendingUntil: 0, restoring: false, restoreBuf: [], stepsOpen: false, stepsSig: "" };
  bubbles.set(m.id, entry);
  if (m.job_id) {
    bindJob(entry, m.id, m.job_id, { restore });
    const early = earlyDeltas.get(m.job_id);
    if (early) { earlyDeltas.delete(m.job_id); entry.live = early; if (entry.joining) catchUp(entry, m.id); }
  }
  paint(entry, m);
  return entry;
}

/* The job writing a reply: its deltas and steps reach the message from now on. With ``restore``, an open reply first
   rebuilds the steps logged before this page knew it (they come from the server), then follows the live ones. */
function bindJob(entry, id, jobId, { restore = true } = {}) {
  if (!jobId || entry.jobId === jobId) return;
  entry.jobId = jobId;
  jobToMsg.set(jobId, id);
  goneJobs.delete(jobId);
  const early = earlySteps.get(jobId) || [];
  earlySteps.delete(jobId);
  if (entry.role !== "assistant" || !OPEN.has(entry.status)) return;
  if (restore) restoreSteps(entry, id);
  early.forEach((step) => pushStep(entry, step));
}

/* Icons of the message row instead of words ("Speak", "Copy"): the tooltip and aria-label say what they do. */
const ROW_ICON = {
  copy: "M9 9h10v10H9zM15 9V5H5v10h4",
  speak: "M11 5 6.5 9H3v6h3.5L11 19V5ZM15 9a4.2 4.2 0 0 1 0 6M17.7 6.3a8 8 0 0 1 0 11.4",
  clock: "M12 7.5V12l3 1.8M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Z",
};
const iconButton = (path, label) => el("button", { class: "btn-ghost btn-xs px-1.5", type: "button", title: label, "aria-label": label }, svgIcon(path, "size-3.5"));
const clock = (text, title) => el("span", { class: "inline-flex items-center gap-1", title }, svgIcon(ROW_ICON.clock, "size-3"), el("span", { text }));
const fullTime = (at) => (at ? new Date(at).toLocaleString(undefined, { dateStyle: "full", timeStyle: "short" }) : "");

/* An icon button of a message's action row (tooltip = its label). AI buttons wait while the AI queue is full. */
function actionButton(path, label, onClick, { dataset = {}, text = "", cls = "btn-ghost btn-xs" } = {}) {
  const btn = el("button", { class: `${cls} gap-1`, type: "button", title: label, "aria-label": label, dataset: { ...dataset, aiSend: "", title: label } },
    svgIcon(path, "size-3.5"), text ? el("span", { text }) : null);
  btn.disabled = !shellState.queue.accepting;
  btn.addEventListener("click", () => onClick(btn));
  return btn;
}

function retryButton(id) { // in the alert of a failed reply: the same as the action row's "Regenerate"
  const btn = el("button", { class: "btn btn-sm", type: "button", dataset: { retry: id, aiSend: "", title: "Write this reply again" }, title: "Write this reply again", text: "Retry" });
  btn.disabled = !shellState.queue.accepting;
  btn.addEventListener("click", () => regenerate(id, btn));
  return btn;
}

function paint(entry, m) {
  entry.text = m.content ?? entry.text;
  entry.status = m.status ?? entry.status;
  entry.meta = { ...entry.meta, ...(m.meta || {}) };
  if (m.created_at) entry.created = m.created_at;
  const id = Number(entry.row.dataset.id);
  if (m.job_id) bindJob(entry, id, m.job_id);
  if (entry.role === "user") {
    entry.body.textContent = entry.text;
    entry.artifacts.replaceChildren(...userAttachments(entry.meta));
    const edit = actionButton(PATH.edit, "Edit & resend", (btn) => editAndResend(id, btn), { dataset: { edit: id },
      cls: "inline-flex items-center rounded-md px-1.5 h-6 text-[11px] text-white/80 hover:text-white hover:bg-white/15 transition disabled:opacity-50" });
    edit.hidden = lastQuestionRow() !== entry.row; // only the user's last message (markLastQuestion keeps it so)
    entry.metaRow.replaceChildren(answerNote(entry.meta) || "", edit, entry.meta.web ? webMark() : "",
      entry.meta.via === "api" ? el("span", { class: "rounded bg-white/20 px-1.5 text-white", title: `Sent by the external app through its API key${entry.meta.origin?.ip ? `, from ${entry.meta.origin.ip}` : ""}`, text: "via API" }) : "",
      entry.meta.edited_at ? el("span", { class: "opacity-70", title: new Date(entry.meta.edited_at).toLocaleString(), text: "edited" }) : "",
      el("span", { class: "ml-auto opacity-70" }, clock(timeAgo(entry.created), fullTime(entry.created))));
    return;
  }
  if (!OPEN.has(entry.status)) { entry.joining = false; entry.live = ""; entry.skip = 0; }
  if (!OPEN.has(entry.status) && Array.isArray(entry.meta.steps)) { // the copy saved when it ended: the same everywhere
    entry.stepLines = entry.meta.steps.filter((l) => l && typeof l.text === "string").map((l) => ({ level: l.level, text: l.text }));
    entry.pending = [];
  }
  renderSteps(entry);
  if (OPEN.has(entry.status) && !entry.text && !entry.live) {
    entry.body.replaceChildren(el("span", { class: "typing" }, el("span"), el("span"), el("span")));
  } else if (entry.joining && entry.live) {
    renderJoining(entry);
  } else {
    showText(entry, entry.text);
  }
  entry.artifacts.replaceChildren();
  const sources = sourcesRow(entry.meta.sources, { open: entry.sourcesOpen, onToggle: (open) => { entry.sourcesOpen = open; } });
  if (sources) entry.artifacts.append(sources);
  renderPlan(entry.meta, entry.artifacts);
  renderArtifacts(entry.meta, entry.artifacts);
  renderCards(entry.meta, entry.artifacts);
  linkPreviews(entry, chatId); // cards and video players for its links, above the artifacts
  if (entry.meta.question) entry.artifacts.append(questionCard(entry.meta.question, { chatId, messageId: id, onAnswered: appendTurn }));
  if (entry.status === "error") {
    entry.artifacts.append(el("div", { class: "alert alert-error mt-2 flex flex-wrap items-center gap-2 text-[13px]", role: "status" },
      el("span", { class: "flex-1 min-w-40", text: entry.meta.error || "The reply failed." }), retryButton(Number(entry.row.dataset.id))));
  }
  const copy = iconButton(ROW_ICON.copy, "Copy this reply to the clipboard");
  copy.addEventListener("click", () => navigator.clipboard?.writeText(textWithSources(entry.text, entry.meta.sources)).then(() => toast("Copied", { level: "success", timeout: 1500 })));
  const speakBtn = iconButton(ROW_ICON.speak, "Read this reply aloud");
  speakBtn.addEventListener("click", () => speakText(entry.text));
  const again = SETTLED.has(entry.status)
    ? actionButton(PATH.regenerate, "Regenerate - write this reply again", (btn) => regenerate(id, btn), { dataset: { regenerate: id } }) : "";
  entry.metaRow.replaceChildren(
    providerBadge(entry.meta) || "",
    entry.meta.effort_capped ? el("span", { class: "badge badge-warn", text: "effort capped (CPU model)" }) : "",
    entry.meta.skill?.name ? el("span", { class: "badge badge-brand", title: entry.meta.skill.disclaimer || "", text: `skill: ${entry.meta.skill.title || entry.meta.skill.name}` }) : "",
    entry.meta.offline ? el("span", { class: "badge badge-warn", text: "offline answer (no AI model reachable)" }) : "",
    entry.meta.corrected ? el("span", { class: "badge badge-warn", title: "The model claimed an action it did not perform; the claim was corrected.", text: "corrected claim" }) : "",
    entry.status === "error" ? el("span", { class: "badge badge-bad", text: "error" }) : "",
    entry.status === "stopped" ? el("span", { class: "badge", dataset: { stopped: "1" }, text: "Stopped" }) : "",
    entry.meta.latency_ms ? clock(`${(entry.meta.latency_ms / 1000).toFixed(1)}s`, `Answered in ${(entry.meta.latency_ms / 1000).toFixed(1)} seconds, ${fullTime(entry.created)}`) : "",
    SETTLED.has(entry.status) ? copy : "",
    entry.status === "done" ? speakBtn : "",
    again);
  updateSuggestion();
}

/* The reply's text; the numbers of its web sources become pills that open them (chat_sources.js). */
function showText(entry, text) {
  setMarkdown(entry.body, text);
  linkCitations(entry.body, entry.meta.sources);
}

/* ------------------------------------------------------------ suggested reply (prefill, like Claude Code) */
/* The latest finished reply may end with an offer ("Shall I generate a cover image for this track as well?"): the
   server turns it into the user's likely answer (meta.suggestion). It shows as the empty composer's placeholder; Tab
   (or → in an empty box) fills it in, typing anything replaces it. Touch screens get a chip to tap instead. */
const DEFAULT_PLACEHOLDER = input.placeholder;
const coarsePointer = window.matchMedia("(pointer: coarse)");
let suggestion = "";
const suggestChip = el("button", { type: "button", class: "suggest-chip", hidden: true,
  title: "Use this reply (Tab)", "aria-label": "Use the suggested reply" });
input.before(suggestChip);
suggestChip.addEventListener("click", () => acceptSuggestion());

function latestEntry() {
  const rows = inner.querySelectorAll(":scope > [data-id]");
  const last = rows[rows.length - 1];
  return last ? bubbles.get(Number(last.dataset.id)) : null;
}

/* No offer in the reply: the server predicts the user's likely next message for the open chat (next_prompt.py), once
   per reply, and the grey text appears when it arrives - unless the user has started typing. */
const nextAsked = new Set();
async function askNextPrompt(entry) {
  const id = [...bubbles].find(([, b]) => b === entry)?.[0];
  if (!id || nextAsked.has(id) || entry.meta?.next_prompt === false) return;
  nextAsked.add(id);
  const chat = chatId;
  try {
    const r = await api.post(`/api/chats/${chat}/messages/${id}/next-prompt`, {});
    if (r?.suggestion && chat === chatId) { entry.meta = { ...(entry.meta || {}), suggestion: r.suggestion }; updateSuggestion(); }
  } catch { /* no suggestion this time */ }
}

function updateSuggestion() {
  const entry = latestEntry();
  suggestion = entry && entry.role === "assistant" && entry.status === "done" ? String(entry.meta?.suggestion || "") : "";
  if (entry && entry.role === "assistant" && entry.status === "done" && !suggestion && chatId) askNextPrompt(entry);
  const show = Boolean(suggestion) && !input.value;
  input.placeholder = show ? `${suggestion}   ⇥ Tab` : DEFAULT_PLACEHOLDER;
  suggestChip.hidden = !(show && coarsePointer.matches);
  suggestChip.textContent = show ? `↳ ${suggestion}` : "";
}

function acceptSuggestion() {
  if (!suggestion) return false;
  input.value = suggestion;
  autosize();
  updateSuggestion();
  input.focus();
  input.setSelectionRange(input.value.length, input.value.length);
  return true;
}

/* ------------------------------------------------------------ steps timeline under a reply */
/* Live while the reply runs (the newest lines), then a collapsed list of all of them: built from the copy the server
   keeps in meta.steps, so it is the same after a reload, after visiting another page and on every device. */
function stepNode(line) {
  const icon = line.level === "warn" ? "⚠" : line.level === "error" ? "✖" : line.level === "ok" ? "✓" : "›";
  return el("div", { class: line.level === "warn" ? "text-warn" : line.level === "error" ? "text-bad" : "", dataset: { step: line.level }, text: `${icon} ${line.text}` });
}

function renderSteps(entry) {
  if (entry.role !== "assistant") return;
  const lines = entry.stepLines;
  const live = OPEN.has(entry.status);
  const last = lines[lines.length - 1];
  const searched = live ? "" : searchedText(entry.meta.searches); // "Searched the web: ..."
  const sig = live ? `live|${lines.length}|${last?.level}|${last?.text}` : `done|${searched}|${lines.map((l) => `${l.level}|${l.text}`).join("\n")}`;
  if (sig === entry.stepsSig) return; // unchanged: an open list stays open
  entry.stepsSig = sig;
  if (!lines.length) { entry.steps.className = "steps hidden"; entry.steps.replaceChildren(); return; }
  if (live) {
    entry.steps.className = "steps";
    entry.steps.replaceChildren(...lines.slice(-LIVE_STEPS).map(stepNode));
    return;
  }
  const count = (level) => lines.filter((l) => l.level === level).length;
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
  const notes = [count("warn") ? plural(count("warn"), "warning") : "", count("error") ? plural(count("error"), "error") : ""].filter(Boolean);
  const details = el("details", { class: "steps steps-done", dataset: { steps: lines.length } },
    el("summary", { class: "cursor-pointer select-none py-1 text-ink-faint hover:text-ink", text: [plural(lines.length, "step"), ...notes, searched].filter(Boolean).join(" · ") }),
    el("div", { class: "mt-1 space-y-0.5" }, lines.map(stepNode)));
  details.open = entry.stepsOpen;
  details.addEventListener("toggle", () => { entry.stepsOpen = details.open; });
  entry.steps.className = "";
  entry.steps.replaceChildren(details);
}

/* A live step: held back while the steps are being restored (merged afterwards); a line restored from the server
   just before its live event arrived is not shown twice. */
function pushStep(entry, step) {
  if (entry.restoring) { entry.restoreBuf.push(step); return; }
  if (entry.pending.length) {
    const [skip, rest] = Date.now() < entry.pendingUntil ? skipPending(step, entry.pending) : [false, []];
    entry.pending = rest;
    if (skip) return;
  }
  entry.stepLines.push(step);
  if (entry.stepLines.length > 400) entry.stepLines.splice(0, entry.stepLines.length - 400);
  const stick = atBottom();
  renderSteps(entry);
  if (stick) toBottom();
}

/* The steps an open reply logged before this page knew it (opened mid-reply, back from another page, another
   device): read from the server (paginated), merged with the live lines that arrived meanwhile, then live. */
async function restoreSteps(entry, id) {
  if (entry.restoring || !chatId) return;
  const chat = chatId;
  entry.restoring = true;
  entry.restoreBuf = [];
  let saved = [];
  try {
    for (let offset = 0, pages = 0; offset !== null && offset !== undefined && pages < 5; pages += 1) {
      const page = await api.get(`/api/chats/${chat}/messages/${id}/steps${qs({ offset, limit: 200 })}`);
      saved.push(...(page.items || []).map((l) => ({ level: l.level, text: l.text })));
      offset = page.next_offset;
    }
  } catch { saved = null; /* keep what arrives live */ }
  const live = entry.restoreBuf;
  entry.restoring = false;
  entry.restoreBuf = [];
  if (bubbles.get(id) !== entry || chatId !== chat) return;
  if (!(Array.isArray(entry.meta.steps) && !OPEN.has(entry.status))) { // not ended with its saved copy meanwhile
    if (saved) {
      const merged = mergeSteps(saved, live);
      entry.stepLines = merged.lines;
      entry.pending = merged.pending;
      entry.pendingUntil = Date.now() + PENDING_STEP_MS;
    } else entry.stepLines.push(...live);
  }
  const stick = atBottom();
  renderSteps(entry);
  if (stick) toBottom();
}

function restoreOpenSteps() {
  for (const [id, entry] of bubbles) if (entry.role === "assistant" && entry.jobId && OPEN.has(entry.status)) restoreSteps(entry, id);
}

function atBottom() { return scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 80; }
function toBottom() { scroller.scrollTop = scroller.scrollHeight; }
/* The end of the chat stays in view while something in it grows: the plan, cards, previews and pictures of a reply come
   after its text, and ended up behind the composer. Scrolling up lets go, scrolling back down holds on again. */
let pinned = true;
scroller.addEventListener("scroll", () => { pinned = atBottom(); }, { passive: true });
const grows = new ResizeObserver(() => { if (pinned) toBottom(); });
grows.observe(inner);
grows.observe(scroller);

async function loadMessages(reset = true) {
  if (!chatId) return;
  const url = `/api/chats/${chatId}/messages${qs({ before: reset ? undefined : oldest, limit: 40 })}`;
  const page = await api.get(url);
  if (reset) { inner.replaceChildren(); bubbles.clear(); }
  const prevHeight = scroller.scrollHeight;
  const frag = document.createDocumentFragment();
  page.items.forEach((m) => frag.append(renderMessage(m, { animate: false }).row));
  if (reset) inner.append(frag); else inner.prepend(frag);
  oldest = page.before;
  hasOlder = page.has_more;
  if (reset) toBottom(); else scroller.scrollTop = scroller.scrollHeight - prevHeight;
  if (reset && !page.items.length) renderWelcome(true);
  updateStopButton();
  markLastQuestion();
}

/* "Edit & resend" sits on the user's last message only. */
function lastQuestionRow() {
  const rows = inner.querySelectorAll(".msg-user[data-id]");
  return rows[rows.length - 1] || null;
}
function markLastQuestion() {
  const last = lastQuestionRow();
  inner.querySelectorAll(".msg-user[data-id]").forEach((row) => {
    const btn = row.querySelector("[data-edit]");
    if (btn) btn.hidden = row !== last;
  });
  updateSuggestion();
}

/* Messages deleted (a reply regenerated here or on another device): gone from the page, late events of their jobs
   are ignored. */
function removeMessages(ids) {
  for (const id of ids) {
    const entry = bubbles.get(id);
    if (!entry) continue;
    entry.row.remove();
    bubbles.delete(id);
    for (const [job, mid] of jobToMsg) if (mid === id) { jobToMsg.delete(job); goneJobs.add(job); earlyDeltas.delete(job); earlySteps.delete(job); }
  }
  while (goneJobs.size > 200) goneJobs.delete(goneJobs.values().next().value);
  updateStopButton();
  markLastQuestion();
}

/* How many messages are below this one on the page (all newer messages are always loaded). */
function rowsBelow(entry) {
  let n = 0;
  for (let node = entry.row.nextElementSibling; node; node = node.nextElementSibling) if (node.matches(".msg-row[data-id]")) n += 1;
  return n;
}

function renderWelcome(keepChat = false) {
  if (!keepChat) { bubbles.clear(); $("#chat-title").textContent = "Chat"; }
  const ideas = ["Tell me what to do today", "Make a calm lofi track with matching cover art", "Create a 5-slide deck about Mars with FLUX backgrounds",
    "Plan a 3-day trip to Kyoto with a budget chart", "Upload this folder as a GitHub repo", "Check my inbox for scams and manipulation"];
  inner.replaceChildren(el("div", { class: "pt-[8vh] text-center animate-rise" },
    el("span", { class: "logo-orb logo-orb-lg" }),
    el("h2", { class: "mt-5 text-2xl font-semibold tracking-tight", text: "What should we get done?" }),
    el("p", { class: "mt-2 text-ink-muted text-sm", text: "Elvin plans multi-step work - documents, images, music, e-mail, files, browsing and your devices." }),
    el("div", { class: "mt-6 flex flex-wrap justify-center gap-2" }, ideas.map((t) => {
      const b = el("button", { class: "chip", type: "button", title: "Put this idea in the message box - edit it, then send", text: t });
      b.addEventListener("click", () => { input.value = t; input.focus(); autosize(); });
      return b;
    }))));
}

async function openChat(id, title) {
  closeDrawer();
  chatId = id;
  main.dataset.chatId = id;
  history.pushState(null, "", `/chat/${id}`);
  $("#chat-title").textContent = title || "Chat";
  document.title = `${title || "Chat"} · Elvin Ace`;
  listEl.querySelectorAll("[data-id]").forEach((n) => n.classList.toggle("bg-brand-500/12", Number(n.dataset.id) === id));
  try {
    const c = await api.get(`/api/chats/${id}`);
    effortSel.value = c.effort || "medium";
    showApiBar(c);
    await loadMessages(true);
  } catch (e) { toast(e.message, { level: "error" }); }
}

function newChat() {
  closeDrawer();
  chatId = null;
  main.dataset.chatId = "";
  history.pushState(null, "", listProject ? `/chat?project=${listProject}` : "/chat");
  showApiBar(null);
  renderWelcome();
  loadChats(true);
  input.focus();
}

function updateStopButton() {
  const busy = [...bubbles.values()].some((b) => b.role === "assistant" && OPEN.has(b.status));
  stopBtn.classList.toggle("hidden", !busy);
}

/* ------------------------------------------------------------ joining a reply that is already streaming */
/* A page that opens a chat mid-answer (or a second device) first fetches what the server has, then merges it with
   the deltas it received meanwhile (chat_stream.js) and only then appends deltas - the start is never missing. */
function renderJoining(entry) {
  const stick = atBottom();
  showText(entry, entry.base ? `${entry.base}\n\n…\n\n${entry.live}` : entry.live);
  if (stick) toBottom();
}

async function catchUp(entry, id) {
  if (entry.catching) return;
  entry.catching = true;
  try {
    for (let attempt = 0; attempt < 10 && entry.joining; attempt += 1) {
      if (attempt) await new Promise((resolve) => { setTimeout(resolve, 1000); });
      if (!entry.joining || !chatId) break;
      let m = null;
      try { m = (await api.get(`/api/chats/${chatId}/messages?limit=12`)).items.find((x) => x.id === id); } catch { /* try again */ }
      if (!m || !entry.joining) continue;
      if (!OPEN.has(m.status)) { paint(entry, m); updateStopButton(); return; }
      const merged = mergeStream(m.content || "", entry.live);
      if (merged) {
        Object.assign(entry, { joining: false, text: merged.text, skip: merged.skip, live: "", base: "" });
        const stick = atBottom();
        showText(entry, entry.text);
        if (stick) toBottom();
        return;
      }
      entry.base = m.content || "";
      renderJoining(entry);
    }
  } finally { entry.catching = false; }
}

function applyDelta(entry, id, piece) {
  entry.status = "streaming";
  if (entry.joining) {
    entry.live += piece;
    renderJoining(entry);
    catchUp(entry, id);
    return;
  }
  const [delta, skip] = skipKnown(piece, entry.skip);
  entry.skip = skip;
  if (!delta) return;
  const stick = atBottom();
  entry.text += delta;
  showText(entry, entry.text);
  if (stick) toBottom();
}

/* ------------------------------------------------------------ attachments */
function renderTray() {
  const tray = $("#attach-tray");
  tray.replaceChildren(...attachments.map((a) => {
    const label = a.kind === "folder" ? `${a.name} · ${a.uploading ? "uploading…" : `${a.files} file(s)`}` : a.name;
    const chip = el("span", { class: "chip", dataset: { kind: a.kind }, title: a.kind === "folder" ? `${a.files} file(s), ${fmtBytes(a.bytes)} - attached as one folder` : a.name },
      a.kind === "image" ? el("img", { src: a.dataUrl, alt: "", class: "size-6 rounded object-cover" }) : a.kind === "folder" ? "📁" : "📎",
      el("span", { class: "max-w-48 truncate", text: label }));
    const x = el("button", { type: "button", class: "text-ink-faint hover:text-bad", "aria-label": `Remove ${a.name}`, title: "Remove this attachment (nothing is deleted)", text: "✕" });
    x.addEventListener("click", () => { attachments = attachments.filter((other) => other !== a); renderTray(); });
    if (!a.uploading) chip.append(x);
    return chip;
  }));
}

async function imageToDataUrl(file, max = 1600) {
  const bmp = await createImageBitmap(file);
  const scale = Math.min(1, max / Math.max(bmp.width, bmp.height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.round(bmp.width * scale);
  canvas.height = Math.round(bmp.height * scale);
  canvas.getContext("2d").drawImage(bmp, 0, 0, canvas.width, canvas.height);
  if (!/jpe?g/i.test(file.type)) { // screenshots and charts stay sharp (lossless) unless that gets big
    const png = canvas.toDataURL("image/png");
    if (png.length < 3.5 * MB) return png;
  }
  return canvas.toDataURL("image/jpeg", 0.88);
}

const isJunkPath = (path) => path.split("/").slice(0, -1).some((part) => JUNK_DIRS.has(part));

/* Parts of one folder upload: each request stays under the server's request size (same batch id for all). */
function requestParts(entries) {
  const budget = Math.max(1, LIMIT.requestMb * 0.85) * MB;
  const parts = [];
  let cur = [];
  let bytes = 0;
  for (const e of entries) {
    if (cur.length && (cur.length >= 200 || bytes + e.file.size > budget)) { parts.push(cur); cur = []; bytes = 0; }
    cur.push(e);
    bytes += e.file.size;
  }
  if (cur.length) parts.push(cur);
  return parts;
}

/* A whole folder becomes ONE attachment: uploaded as one tree (POST /api/chats/attach-folder, virus-scanned), then
   sent with the message as {batch, file_ids} - so its size is not limited by the per-message attachment count. */
async function attachFolder(name, all) {
  const entries = all.filter((e) => !isJunkPath(e.path));
  const junk = all.length - entries.length;
  if (!entries.length) { toast(`“${name}” has no files to attach${junk ? ` (only ${junk} file(s) in .git / node_modules / caches)` : ""}.`, { level: "warn" }); return; }
  if (attachments.filter((a) => a.kind === "folder").length >= LIMIT.folders) { toast(`At most ${LIMIT.folders} folders per message.`, { level: "warn" }); return; }
  const total = entries.reduce((n, e) => n + e.file.size, 0);
  if (entries.length > LIMIT.folderFiles) { toast(`“${name}” has ${entries.length} files - an attached folder may hold at most ${LIMIT.folderFiles}.`, { level: "error", title: "Folder too big" }); return; }
  if (total > LIMIT.folderMb * MB) { toast(`“${name}” is ${fmtBytes(total)} - an attached folder may hold at most ${LIMIT.folderMb} MB.`, { level: "error", title: "Folder too big" }); return; }
  const tooBig = entries.filter((e) => e.file.size > LIMIT.fileMb * MB);
  const sendable = entries.filter((e) => e.file.size <= LIMIT.fileMb * MB);
  const unit = { kind: "folder", name, batch: newKey().replace(/[^A-Za-z0-9]/g, "").slice(0, 24), file_ids: [], files: 0, bytes: 0, uploading: true };
  attachments.push(unit);
  uploading += 1;
  renderTray();
  toast(`Attaching the folder “${name}” (${sendable.length} files) - every file is virus-scanned…`, { level: "info" });
  const rejected = tooBig.map((e) => ({ name: e.path, reason: `Larger than ${LIMIT.fileMb} MB.` }));
  try {
    for (const part of requestParts(sendable)) {
      const fd = new FormData();
      part.forEach((e) => fd.append("files", e.file, e.path));
      fd.append("batch", unit.batch);
      if (chatId) fd.append("chat_id", chatId); else if (listProject) fd.append("project_id", listProject);
      const res = await api.post("/api/chats/attach-folder", fd);
      for (const f of res.files || []) { unit.file_ids.push(f.id); unit.files += 1; unit.bytes += f.size || 0; }
      rejected.push(...(res.rejected || []));
      if (res.folders?.[0]?.path) unit.path = res.folders[0].path;
    }
  } catch (e) {
    rejected.push({ name, reason: e.message });
    toast(e.message, { level: "error", title: "Folder upload failed" });
  } finally {
    uploading -= 1;
    unit.uploading = false;
  }
  if (!unit.file_ids.length) attachments = attachments.filter((a) => a !== unit);
  if (rejected.length) {
    const first = rejected.slice(0, 3).map((r) => `${r.name}: ${r.reason}`).join(" · ");
    toast(`${rejected.length} file(s) of “${name}” were not attached (scan / size / type). ${first}`, { level: unit.file_ids.length ? "warn" : "error", timeout: 9000 });
  } else toast(`Folder “${name}” attached (${unit.files} files${junk ? `, ${junk} cache/VCS files skipped` : ""}).`, { level: "success", timeout: 3000 });
  renderTray();
}

async function uploadLoose(files) {
  const fd = new FormData();
  files.slice(0, 200).forEach((f) => fd.append("files", f, f.name));
  if (chatId) fd.append("chat_id", chatId); else if (listProject) fd.append("project_id", listProject);
  toast(`Uploading ${files.length} file(s) - every file is virus-scanned…`, { level: "info" });
  uploading += 1;
  try {
    const res = await api.post("/api/files/upload", fd);
    (res.files || []).forEach((f) => attachments.push({ kind: "file", id: f.id, name: f.name }));
    if (res.rejected?.length) toast(`${res.rejected.length} file(s) were refused (scan/size/type).`, { level: "warn" });
  } catch (e) {
    toast(e.status === 404 ? "The file manager is still being set up - try again shortly." : e.message, { level: "error", title: "Upload failed" });
  } finally { uploading -= 1; }
}

async function addFiles(files) {
  const list = [...files];
  if (!list.length) return;
  const room = () => LIMIT.attachments - attachments.filter((a) => a.kind !== "folder").length;
  const picturesLeft = LIMIT.pictures - attachments.filter((a) => a.kind === "image").length;
  const pictureFiles = list.filter((f) => /^image\/(png|jpeg|webp|gif|bmp)$/i.test(f.type) && f.size < 40 * MB);
  const images = pictureFiles.slice(0, Math.max(0, Math.min(picturesLeft, room())));
  if (pictureFiles.length > images.length) toast(`At most ${LIMIT.pictures} pictures and ${LIMIT.attachments} attachments per message.`, { level: "warn" });
  for (const f of images) {
    try { attachments.push({ kind: "image", name: f.name, dataUrl: await imageToDataUrl(f) }); } catch { toast(`“${f.name}” could not be read as a picture.`, { level: "warn" }); }
  }
  const others = list.filter((f) => !pictureFiles.includes(f)).slice(0, Math.max(0, room()));
  if (others.length) await uploadLoose(others);
  renderTray();
}

/* Camera photo / annotated screenshot (app/static/js/capture.js): sent like any picture (scanned + re-encoded by the
   server). The buttons hide where the browser cannot capture (no camera, phones without screen capture, plain http). */
function addCapturedPicture(dataUrl, name) {
  if (!dataUrl) return;
  const room = LIMIT.attachments - attachments.filter((a) => a.kind !== "folder").length;
  const picturesLeft = LIMIT.pictures - attachments.filter((a) => a.kind === "image").length;
  if (room <= 0 || picturesLeft <= 0) {
    toast(`At most ${LIMIT.pictures} pictures and ${LIMIT.attachments} attachments per message.`, { level: "warn" });
    return;
  }
  attachments.push({ kind: "image", name, dataUrl });
  renderTray();
}

function wireCapture() {
  const cam = $("#camera-btn");
  const shot = $("#shot-btn");
  if (cam && cameraProblem()) cam.remove();
  else cam?.addEventListener("click", async () => addCapturedPicture(await takePhoto(), "camera.jpg"));
  if (shot && screenCaptureProblem()) shot.remove();
  else shot?.addEventListener("click", async () => addCapturedPicture(await takeScreenshot(), "screenshot.png"));
}

/* Folder picker (webkitdirectory): one attachment per top folder, sub-folders kept. */
function addFolderPick(files) {
  const groups = new Map();
  for (const f of files) {
    const path = f.webkitRelativePath || f.name;
    const top = path.includes("/") ? path.split("/")[0] : "folder";
    if (!groups.has(top)) groups.set(top, []);
    groups.get(top).push({ file: f, path: path.includes("/") ? path : `${top}/${path}` });
  }
  for (const [name, entries] of groups) attachFolder(name, entries);
}

/* Drag and drop: folders are walked recursively (webkitGetAsEntry), each one attached as one folder. */
async function walkEntry(entry, out, prefix = "") {
  if (out.length > LIMIT.folderFiles) return;
  if (entry.isFile) {
    try { const file = await new Promise((res, rej) => { entry.file(res, rej); }); out.push({ file, path: `${prefix}${file.name}` }); } catch { /* unreadable */ }
  } else if (entry.isDirectory) {
    if (prefix && JUNK_DIRS.has(entry.name)) return;
    const reader = entry.createReader();
    for (;;) {
      const batch = await new Promise((res) => { reader.readEntries(res, () => res([])); });
      if (!batch.length) break;
      for (const child of batch) await walkEntry(child, out, `${prefix}${entry.name}/`);
    }
  }
}

async function onDrop(e) {
  const roots = [...(e.dataTransfer.items || [])].filter((i) => i.kind === "file").map((i) => (i.webkitGetAsEntry ? i.webkitGetAsEntry() : null));
  const plain = [...(e.dataTransfer.files || [])]; // read now: the drop data is gone after the first await
  if (!roots.length || roots.some((r) => !r)) { addFiles(plain); return; }
  const loose = [];
  for (const entry of roots) {
    if (entry.isDirectory) {
      const found = [];
      await walkEntry(entry, found);
      await attachFolder(entry.name, found);
    } else {
      try { loose.push(await new Promise((res, rej) => { entry.file(res, rej); })); } catch { /* unreadable */ }
    }
  }
  if (loose.length) addFiles(loose);
}

/* ------------------------------------------------------------ send / stream */
function autosize() {
  input.style.height = "auto";
  input.style.height = `${Math.min(224, input.scrollHeight)}px`;
  const n = input.value.length;
  $("#char-count").textContent = n > LIMIT.chars * 0.8 ? `${n}/${LIMIT.chars}` : "";
}

/* A reply this page started: it follows it from its very first delta and step (they may have come before the
   response did). */
function followReply(res) {
  const reply = renderMessage(res.assistant_message, { restore: false });
  bindJob(reply, res.assistant_message.id, res.job_id, { restore: false });
  const early = earlyDeltas.get(res.job_id) || "";
  earlyDeltas.delete(res.job_id);
  if (reply.joining) { reply.text = `${early}${reply.live}`; reply.live = ""; reply.base = ""; reply.joining = false; }
  else if (early) reply.text += early;
  if (reply.text) showText(reply, reply.text);
  return reply;
}

/* A new turn on screen. */
function appendTurn(res) {
  if (inner.querySelector(".pt-\\[8vh\\]")) inner.replaceChildren();
  const userEntry = renderMessage(res.user_message);
  const reply = followReply(res);
  inner.append(userEntry.row, reply.row);
  toBottom();
  updateStopButton();
  markLastQuestion();
}

/* A regenerated reply: the removed messages go, the question is repainted (edited text), the new reply follows. */
function applyRegenerate(res) {
  removeMessages((res.removed_ids || []).filter((id) => id !== res.assistant_message.id));
  const question = bubbles.get(res.user_message.id);
  if (question) paint(question, res.user_message);
  const reply = followReply(res);
  if (!reply.row.isConnected) inner.append(reply.row);
  toBottom();
  updateStopButton();
  markLastQuestion();
}

async function send() {
  const text = input.value.trim();
  if (!text || sendBtn.disabled) return;
  if (uploading) { toast("Wait until the attachments have finished uploading.", { level: "warn" }); return; }
  if (!shellState.queue.accepting) { toast("The AI queue is full - your message can be sent as soon as a worker is free.", { level: "warn" }); return; }
  sendBtn.dataset.localBusy = "1";
  sendBtn.disabled = true;
  sendBtn.classList.add("is-busy"); // a spinner until the server has the message
  sendBtn.setAttribute("aria-busy", "true");
  try {
    if (!chatId) {
      const chat = await api.post("/api/chats", { title: "New chat", effort: effortSel.value, project_id: listProject ? Number(listProject) : null });
      chatId = chat.id;
      main.dataset.chatId = chat.id;
      history.pushState(null, "", `/chat/${chat.id}`);
      inner.replaceChildren();
      bubbles.clear();
    }
    const payload = { content: text, effort: effortSel.value, web: web.isOn(),
      attachments: attachments.filter((a) => a.kind === "file").map((a) => a.id),
      images: attachments.filter((a) => a.kind === "image").map((a) => a.dataUrl),
      folders: attachments.filter((a) => a.kind === "folder" && a.file_ids.length).map((a) => ({ batch: a.batch, file_ids: a.file_ids })) };
    const res = await api.post(`/api/chats/${chatId}/messages`, payload);
    input.value = "";
    attachments = [];
    renderTray();
    autosize();
    appendTurn(res);
  } catch (e) {
    toast(e.message, { level: e.status === 429 ? "warn" : "error", title: e.status === 429 ? "Busy" : "Not sent" });
  } finally {
    delete sendBtn.dataset.localBusy;
    sendBtn.classList.remove("is-busy");
    sendBtn.removeAttribute("aria-busy");
    sendBtn.disabled = !shellState.queue.accepting;
    input.focus();
  }
}

/* ------------------------------------------------------------ regenerate / edit & resend */
/* The server deletes the reply (or what is below the edited message) and everything below it, stops the chat's
   running replies and writes a new reply - in one step (POST .../regenerate). Deleting needs confirmation: a dialog
   asks first whenever more than the reply itself goes, and the server checks that count (``expected_below``). */
const belowText = (n) => `This removes the ${n} message${n === 1 ? "" : "s"} below and writes a new reply.`;

async function regenerate(id, btn) {
  const entry = bubbles.get(id);
  if (!chatId || !entry || entry.role !== "assistant") return;
  const below = rowsBelow(entry);
  if (below > 0 && !(await confirmDialog("Write a new reply?", belowText(below), { danger: true, okLabel: "Remove and rewrite" }))) return;
  await sendAgain(id, { expected_below: below }, btn);
}

async function editAndResend(id, btn) {
  const entry = bubbles.get(id);
  if (!chatId || !entry || entry.role !== "user") return;
  const below = rowsBelow(entry);
  const extra = below > 1; // more than the reply below it goes
  const result = await dialog({ title: "Edit & resend", tone: extra ? "warn" : "info", wide: true,
    message: extra ? belowText(below) : "Your message gets the new text and a new reply is written.",
    input: { type: "textarea", label: "Your message", value: entry.text, required: true },
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: extra ? "Remove and resend" : "Resend", value: true, kind: extra ? "danger" : "primary" }] });
  const content = result && typeof result === "object" ? String(result.value || "").trim() : "";
  if (!content) return;
  if (content.length > LIMIT.chars) { toast(`At most ${LIMIT.chars} characters per message.`, { level: "warn" }); return; }
  await sendAgain(id, { content, expected_below: below }, btn);
}

async function sendAgain(id, body, btn) {
  if (!shellState.queue.accepting) { toast("The AI queue is full - try again as soon as a worker is free.", { level: "warn", title: "Busy" }); return; }
  if (btn) { btn.dataset.localBusy = "1"; btn.disabled = true; }
  try {
    applyRegenerate(await api.post(`/api/chats/${chatId}/messages/${id}/regenerate`, { effort: effortSel.value, web: web.isOn(), ...body }));
  } catch (e) {
    toast(e.message, { level: e.status === 429 ? "warn" : "error", title: e.status === 429 ? "Busy" : "Not written again" });
    if (e.status === 409 || e.status === 404 || e.status === 503) loadMessages(true).catch(() => {}); // show what the chat holds now
  } finally {
    if (btn) { delete btn.dataset.localBusy; btn.disabled = !shellState.queue.accepting; }
  }
}

function speakText(text) {
  speak(text, { chatId }); // cloned character voice -> Kokoro -> browser voice (app/static/js/voice.js)
}

async function repaintLatest() {
  if (!chatId) return;
  try {
    const page = await api.get(`/api/chats/${chatId}/messages?limit=12`);
    page.items.forEach((m) => { const e = bubbles.get(m.id); if (e) paint(e, m); });
  } catch { /* ignore */ }
  updateStopButton();
}

/* ------------------------------------------------------------ realtime */
on("job.delta", (d) => {
  if (goneJobs.has(d.job_id)) return;
  const id = jobToMsg.get(d.job_id);
  const entry = id && bubbles.get(id);
  if (!entry) {
    if (chatId && d.chat_id === chatId) { // the reply's message is not known yet here (send response / sync still on the way)
      earlyDeltas.set(d.job_id, `${earlyDeltas.get(d.job_id) || ""}${d.delta}`);
      if (earlyDeltas.size > 20) earlyDeltas.delete(earlyDeltas.keys().next().value);
    }
    return;
  }
  applyDelta(entry, id, d.delta);
});
on("approval", (a) => updateApproval(a?.id, a?.status));
onSync("approval", (msg) => updateApproval(msg.id, msg.data?.status));
on("job.provider", (d) => {
  const entry = bubbles.get(d.message_id || jobToMsg.get(d.job_id));
  if (entry) { entry.meta = { ...entry.meta, provider: d.provider, model: d.model, fallback: d.fallback }; paint(entry, {}); }
});
on("job.sources", (d) => { // the pages read for a web answer come before its text: its numbers are links at once
  const entry = bubbles.get(d.message_id || jobToMsg.get(d.job_id));
  if (entry && OPEN.has(entry.status)) { entry.meta = { ...entry.meta, sources: d.sources }; paint(entry, {}); }
});
on("terminal", (line) => {
  if (!line.job_id || !STEP_LEVELS.has(line.level) || goneJobs.has(line.job_id)) return;
  const step = { level: line.level, text: String(line.message ?? "").slice(0, 300) };
  const entry = bubbles.get(jobToMsg.get(line.job_id));
  if (!entry) { // its message is not known here yet (send response / sync still on the way): kept for it
    const kept = earlySteps.get(line.job_id) || [];
    kept.push(step);
    earlySteps.set(line.job_id, kept.slice(-60));
    if (earlySteps.size > 30) earlySteps.delete(earlySteps.keys().next().value);
    return;
  }
  if (OPEN.has(entry.status)) pushStep(entry, step);
});
on("job.done", async (d) => {
  const id = jobToMsg.get(d.job_id);
  if (!id || !chatId) return;
  await repaintLatest();
});
let socketState = isConnected() ? "up" : "new"; // up -> down -> up: after a reconnect, catch up on what was missed
on("connection", ({ connected }) => {
  if (connected && socketState === "down" && chatId) { repaintLatest(); restoreOpenSteps(); }
  if (connected) socketState = "up"; else if (socketState === "up") socketState = "down";
});
onSync("message", async (msg) => {
  if (!chatId || msg.data?.chat_id !== chatId) return;
  if (msg.action === "delete") { removeMessages([msg.id]); return; }
  if (msg.action === "create" && msg.data && !bubbles.has(msg.id)) {
    inner.querySelector(".pt-\\[8vh\\]")?.remove();
    const stick = atBottom();
    inner.append(renderMessage(msg.data).row);
    if (stick) toBottom();
    updateStopButton();
    markLastQuestion();
  } else if (msg.action === "update" && bubbles.has(msg.id)) {
    if (msg.data?.role && msg.data?.content !== undefined) { paint(bubbles.get(msg.id), msg.data); updateStopButton(); } else await repaintLatest();
  }
});
const refreshList = debounce(() => loadChats(true), 300);
const refreshBar = debounce(refreshApiBar, 400);
onSync("chat", (msg) => {
  refreshList();
  refreshBar();
  if (msg.id === chatId && msg.action === "update" && msg.data?.title) $("#chat-title").textContent = msg.data.title;
  if (msg.id === chatId && msg.action === "delete") { chatId = null; history.replaceState(null, "", "/chat"); renderWelcome(); }
});
onSync("project", () => loadProjects());

/* ------------------------------------------------------------ wiring */
$("#composer").addEventListener("submit", (e) => { e.preventDefault(); send(); });
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); return; }
  if ((e.key === "Tab" || e.key === "ArrowRight") && !e.shiftKey && !e.altKey && !e.ctrlKey && !e.metaKey
      && !input.value && suggestion && acceptSuggestion()) e.preventDefault();
});
input.addEventListener("input", () => { autosize(); updateSuggestion(); });
input.addEventListener("paste", (e) => {
  const files = [...(e.clipboardData?.files || [])].filter((f) => f.type.startsWith("image/"));
  if (files.length) { e.preventDefault(); addFiles(files); }
});
stopBtn.addEventListener("click", async () => {
  if (!chatId) return;
  try {
    const res = await api.post(`/api/chats/${chatId}/stop`, {});
    toast(res?.stopped ? "Stopping…" : "Nothing is running in this chat any more.", { level: "info", timeout: 1800 });
    if (!res?.stopped) repaintLatest();
  } catch (e) { toast(e.message, { level: "error", title: "Could not stop the reply" }); }
});
$("#new-chat").addEventListener("click", newChat);
$("#phone-new-chat").addEventListener("click", newChat);
$("#chat-drawer-btn").addEventListener("click", () => (drawerOpen() ? closeDrawer({ focus: true }) : openDrawer()));
$("#chat-drawer-close").addEventListener("click", () => closeDrawer({ focus: true }));
scrim.addEventListener("click", () => closeDrawer({ focus: true }));
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || !drawerOpen() || $("#dialog-root")?.childElementCount) return;
  e.preventDefault();
  closeDrawer({ focus: true });
});
matchMedia("(min-width: 768px)").addEventListener("change", (e) => { if (e.matches) closeDrawer(); });
$("#chat-search").addEventListener("input", debounce((e) => { listQuery = e.target.value.trim(); loadChats(true); }, 250));
$("#chat-archived").addEventListener("click", (e) => { listArchived = !listArchived; e.currentTarget.setAttribute("aria-pressed", String(listArchived)); e.currentTarget.classList.toggle("text-brand-400", listArchived); loadChats(true); });
$("#chat-project").addEventListener("change", (e) => setProject(e.target.value));
wireCapture();
$("#attach-btn").addEventListener("click", () => $("#file-input").click());
$("#folder-btn").addEventListener("click", () => $("#folder-input").click());
$("#file-input").addEventListener("change", (e) => { addFiles(e.target.files); e.target.value = ""; });
$("#folder-input").addEventListener("change", (e) => { addFolderPick([...e.target.files]); e.target.value = ""; });
$("#voice-btn").addEventListener("click", () => document.dispatchEvent(new CustomEvent("elvin:voice-input", { detail: { input } })));
effortSel.addEventListener("change", () => { if (chatId) api.patch(`/api/chats/${chatId}`, { effort: effortSel.value }).catch(() => {}); });
scroller.addEventListener("scroll", debounce(() => { if (scroller.scrollTop < 60 && hasOlder) loadMessages(false); }, 120));
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
main.addEventListener("dragover", (e) => { if (!hasFiles(e)) return; e.preventDefault(); $("#drop-hint").classList.remove("hidden"); });
main.addEventListener("dragleave", (e) => { if (!main.contains(e.relatedTarget)) $("#drop-hint").classList.add("hidden"); });
main.addEventListener("drop", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  $("#drop-hint").classList.add("hidden");
  onDrop(e);
});
window.addEventListener("popstate", () => {
  const m = location.pathname.match(/^\/chat\/(\d+)/);
  if (m) openChat(Number(m[1])); else { chatId = null; showApiBar(null); renderWelcome(); }
});
// Back from another page out of the browser's page cache: the socket missed what happened meanwhile.
window.addEventListener("pageshow", (e) => { if (e.persisted && chatId) loadMessages(true).catch(() => {}); });

api.get("/api/settings/prefs").then((prefs) => {
  const eff = prefs?.default_effort || prefs?.prefs?.default_effort;
  if (eff && !chatId && [...effortSel.options].some((o) => o.value === eff)) effortSel.value = eff;
}).catch(() => {});
renderFilterChip();
loadProjects();
loadChats(true);
refreshApiBar();
if (chatId) loadMessages(true).catch((e) => toast(e.message, { level: "error" })); else renderWelcome();
autosize();
input.focus();
