/*! Elvin Ace - mail page: folders, classification badges + reasons, wellbeing quarantine behind a content warning,
    compose with AI drafting (data-ai-send), approval-based sending, block sender, teach Elvin, blocked people
    (one list for e-mail, phone numbers and social media), social-media guard. Everything is paginated (AJAX) and live across devices. */
import { api } from "../core/api.js";
import { $, $$, confirmDialog, debounce, dialog, el, timeAgo, toast, smooth } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { on, onSync } from "../core/realtime.js";
import { saving } from "../core/saving.js";

const root = $("#mail-app");
const TONES = (root.dataset.tones || "friendly").split(",");
const SMTP = root.dataset.smtp === "on";
const pane = $("#mail-pane");
const TITLES = { inbox: "Inbox", quarantine: "Quarantine", spam: "Spam", blocked: "Blocked", drafts: "Drafts",
  outbox: "Outbox", sent: "Sent", trash: "Trash" };
const CLASS_BADGE = { urgent: "badge-bad", important: "badge-brand", promotion: "", spam: "badge-warn", scam: "badge-bad",
  phishing: "badge-bad", manipulation: "badge-bad", normal: "" };
const SEND_STATE = { pending: ["waiting for approval", "badge-warn"], approved: ["approved", "badge-ok"], executed: ["sent", "badge-ok"],
  declined: ["declined - not sent", "badge-bad"], expired: ["approval expired", "badge-bad"], failed: ["not sent", "badge-bad"] };
const state = { folder: "inbox", params: { folder: "inbox" }, current: null, mode: null, jobs: new Map(), paneList: null };

function resetPane() {
  if (state.paneList) { state.paneList.destroy(); state.paneList = null; }
}

/* ------------------------------------------------------------------ helpers */
function clsBadge(c) {
  if (!c || c === "normal") return null;
  return el("span", { class: `badge ${CLASS_BADGE[c] || ""}`, text: c });
}

function riskMeter(score) {
  const pct = Math.round((score || 0) * 100);
  const bar = el("i", { class: `block h-full rounded-full ${pct >= 60 ? "bg-bad" : pct >= 30 ? "bg-warn" : "bg-ok"}` });
  bar.style.width = `${Math.max(3, pct)}%`;
  return el("div", { class: "flex items-center gap-2 text-xs text-ink-muted", title: "Heuristic risk score" },
    el("span", { text: "risk" }), el("span", { class: "h-1.5 w-28 rounded-full bg-surface-3 overflow-hidden" }, bar),
    el("span", { class: "tabular-nums", text: `${pct}%` }));
}

function when(m) { return m.received_at || m.updated_at || m.created_at; }

function waitJob(jobId, timeoutMs = 300000) {
  return new Promise((resolve) => {
    const timer = setTimeout(() => { state.jobs.delete(jobId); resolve({ status: "timeout" }); }, timeoutMs);
    state.jobs.set(jobId, (d) => { clearTimeout(timer); resolve(d); });
  });
}
on("job.done", (d) => { const fn = state.jobs.get(d.job_id); if (fn) { state.jobs.delete(d.job_id); fn(d); } });

function aiButton(label, onClick, title = "Let the AI do this. You see the result before anything is sent") {
  const b = el("button", { title, class: "btn btn-sm", type: "button", "data-ai-send": "", "data-title": title }, label);
  b.addEventListener("click", async () => {
    b.dataset.localBusy = "1"; b.disabled = true;
    try { await onClick(); } finally { delete b.dataset.localBusy; b.disabled = false; }
  });
  return b;
}

/* ------------------------------------------------------------------ list */
function row(m) {
  const who = ["drafts", "outbox", "sent"].includes(m.folder) ? `To: ${m.to || "(no recipient)"}` : (m.from_name || m.from_addr || m.from || "(unknown sender)");
  const node = el("button", { class: `w-full text-left rounded-xl px-3 py-2.5 border border-transparent hover:bg-surface-2 transition ${state.current === m.id ? "bg-surface-2 border-brand-500/40" : ""}`, type: "button", role: "listitem" },
    el("div", { class: "flex items-center gap-1.5 min-w-0" },
      !m.read ? el("span", { class: "size-2 rounded-full bg-brand-500 shrink-0", title: "unread" }) : null,
      el("span", { class: `truncate ${m.read ? "" : "font-semibold"}`, text: who }),
      el("span", { class: "ml-auto shrink-0 text-[11px] text-ink-faint", text: timeAgo(when(m)) })),
    el("div", { class: `text-sm truncate ${m.hidden ? "italic text-ink-muted" : ""}`, text: m.subject }),
    m.snippet ? el("div", { class: "text-xs text-ink-faint truncate", text: m.snippet }) : null,
    el("div", { class: "mt-1 flex flex-wrap gap-1 text-[10.5px]" },
      clsBadge(m.classification),
      m.risk_score >= 0.3 ? el("span", { class: "badge", text: `risk ${Math.round(m.risk_score * 100)}%` }) : null,
      m.hidden ? el("span", { class: "badge badge-warn", text: "content warning" }) : null,
      m.flagged ? el("span", { class: "badge badge-brand", text: "flagged" }) : null,
      m.send_state ? el("span", { class: `badge ${(SEND_STATE[m.send_state.status] || ["", ""])[1]}`, text: (SEND_STATE[m.send_state.status] || [m.send_state.status])[0] }) : null));
  node.addEventListener("click", () => (["drafts", "outbox"].includes(m.folder) ? openDraft(m.id) : openMessage(m.id)));
  return node;
}

const list = liveList({ container: $("#mail-list"), url: "/api/mail/messages", render: row, entity: "email", params: state.params,
  limit: 30, empty: "No messages here." });

function setFolder(folder) {
  state.folder = folder;
  state.params = { ...state.params, folder };
  $("#folder-title").textContent = TITLES[folder] || folder;
  $$("[data-folder]").forEach((b) => b.classList.toggle("is-active", b.dataset.folder === folder));
  $$("[data-view]").forEach((b) => b.classList.remove("is-active"));
  $("#quarantine-cleanup").classList.toggle("hidden", folder !== "quarantine");
  list.setParams(state.params);
  const url = new URL(location.href);
  url.searchParams.set("folder", folder);
  url.searchParams.delete("id");
  url.hash = "";
  history.replaceState(null, "", url);
}

const refreshStatus = debounce(async () => {
  try {
    const s = await api.get("/api/mail/status");
    for (const [f, c] of Object.entries(s.counts || {})) {
      const span = $(`[data-folder-count="${f}"]`);
      if (!span) continue;
      const n = ["inbox", "quarantine"].includes(f) ? c.unread || (f === "quarantine" ? c.total : 0) : c.total;
      span.textContent = n ? String(n) : "";
    }
    $("#blocks-count").textContent = s.blocked_senders ? String(s.blocked_senders) : "";
    const banner = $("#wellbeing-banner");
    banner.classList.toggle("hidden", !s.wellbeing?.active);
    if (s.wellbeing?.active) {
      banner.textContent = "Wellbeing protection is on: messages that may be harmful for you are hidden in Quarantine behind a content warning. Nothing is deleted unless you approve it.";
    }
  } catch { /* offline */ }
}, 300);

/* ------------------------------------------------------------------ reading a message */
function header(m) {
  return el("div", { class: "space-y-1" },
    el("h2", { class: "text-lg font-semibold break-words", text: m.subject }),
    el("div", { class: "text-sm text-ink-muted break-all" }, el("span", { class: "text-ink-faint", text: "From " }), m.from || "(unknown)"),
    m.to ? el("div", { class: "text-xs text-ink-faint break-all", text: `To ${m.to}` }) : null,
    el("div", { class: "text-xs text-ink-faint", text: when(m) ? new Date(when(m)).toLocaleString() : "" }));
}

function reasonsBox(m) {
  if (!m.reasons?.length && (!m.classification || m.classification === "normal")) return null;
  return el("div", { class: "rounded-xl border border-line bg-surface-2/60 p-3 space-y-2" },
    el("div", { class: "flex flex-wrap items-center gap-2" }, clsBadge(m.classification) || el("span", { class: "badge", text: "normal" }), riskMeter(m.risk_score)),
    m.reasons?.length ? el("ul", { class: "list-disc pl-5 text-xs text-ink-muted space-y-0.5" }, m.reasons.slice(0, 12).map((r) => el("li", { text: r }))) : null,
    el("p", { class: "text-[11px] text-ink-faint", text: "Why Elvin flagged this - heuristic signals, not proof." }));
}

function actionBar(m) {
  const bar = el("div", { class: "flex flex-wrap gap-1.5" });
  const add = (label, fn, cls = "btn btn-sm") => bar.append(el("button", { class: cls, type: "button", text: label, onclick: fn }));
  if (!["sent", "drafts", "outbox"].includes(m.folder)) {
    add("Reply with AI", () => openCompose({ replyTo: m }));
    add("Block sender…", () => blockSender(m));
    add("Teach Elvin…", () => showTeach(m));
  }
  if (["quarantine", "spam", "blocked", "trash"].includes(m.folder)) add("Restore to inbox", () => restore(m));
  if (m.folder === "inbox") add("Move to spam", () => moveTo(m, "spam"));
  if (m.thread_id && (m.thread_size || 1) > 1) add(`Conversation (${m.thread_size})`, () => showThread(m));
  add("Re-check", () => reclassify(m), "btn-ghost btn-sm");
  add(m.folder === "trash" ? "Delete forever…" : "Delete…", () => removeMessage(m), "btn-ghost btn-sm text-bad");
  return bar;
}

async function openMessage(id, { reveal = false } = {}) {
  resetPane();
  state.current = id; state.mode = "message";
  let m;
  try { m = await api.get(`/api/mail/messages/${id}${reveal ? "?reveal=true" : ""}`); }
  catch (e) { pane.replaceChildren(el("div", { class: "alert alert-error", text: e.message })); return; }
  const url = new URL(location.href); url.searchParams.set("id", id); history.replaceState(null, "", url);
  if (m.hidden) {
    pane.replaceChildren(el("div", { class: "max-w-2xl space-y-4 animate-fade" },
      el("div", { class: "card p-5 space-y-3" },
        el("h2", { class: "text-lg font-semibold", text: "Hidden for your wellbeing" }),
        el("p", { class: "text-sm text-ink-muted", text: m.reasons?.[0] || "This message may be distressing." }),
        el("div", { class: "text-sm" }, el("span", { class: "text-ink-faint", text: "From " }), m.from),
        el("p", { class: "text-xs text-ink-faint", text: "It stays here until you decide. Blocking or deleting always asks for your approval first." }),
        el("div", { class: "flex flex-wrap gap-2" },
          el("button", { title: "Never see this sender again, and delete the message (asks first)", class: "btn btn-sm", type: "button", text: "Block sender & delete…", onclick: () => blockSender(m, true) }),
          el("button", { title: "It is harmless: move it back to the inbox", class: "btn-ghost btn-sm", type: "button", text: "Restore to inbox", onclick: () => restore(m) }),
          el("button", { title: "Show the text that was hidden (asks first)", class: "btn-ghost btn-sm", type: "button", text: "Show anyway…", onclick: async () => {
            if (await confirmDialog("Show the hidden message?", m.reasons?.[0] || "It may contain distressing content.", { okLabel: "Show it" })) openMessage(id, { reveal: true });
          } })))));
    return;
  }
  pane.replaceChildren(el("article", { class: "max-w-3xl space-y-4 animate-fade" },
    header(m), reasonsBox(m), actionBar(m),
    el("pre", { class: "whitespace-pre-wrap break-words font-sans text-[14px] leading-relaxed rounded-xl border border-line bg-surface-1/60 p-4", text: m.body || "(empty message)" }),
    el("p", { class: "text-[11px] text-ink-faint", text: "Links are shown as plain text in [brackets] so you can see where they really lead." })));
  if (window.innerWidth < 768) pane.scrollIntoView({ behavior: smooth() });
}

async function showThread(m) {
  try {
    const t = await api.get(`/api/mail/thread?id=${encodeURIComponent(m.thread_id)}`);
    const items = t.items.map((x) => el("details", { class: "card p-3", open: x.id === m.id ? "" : undefined },
      el("summary", { class: "cursor-pointer text-sm" }, el("span", { class: "font-medium", text: x.from_name || x.from_addr || x.to }), ` · ${new Date(when(x)).toLocaleString()} · ${x.folder}`),
      el("pre", { class: "mt-2 whitespace-pre-wrap break-words font-sans text-sm", text: x.hidden ? "(hidden for your wellbeing)" : (x.body || "") })));
    pane.replaceChildren(el("div", { class: "max-w-3xl space-y-2 animate-fade" },
      el("div", { class: "flex items-center gap-2" }, el("h2", { class: "text-lg font-semibold", text: "Conversation" }),
        el("button", { title: "Back to the message", class: "btn-ghost btn-sm ml-auto", type: "button", text: "Back", onclick: () => openMessage(m.id) })), ...items));
  } catch (e) { toast(e.message, { level: "error" }); }
}

/* ------------------------------------------------------------------ actions on messages */
async function blockSender(m, withDelete = false) {
  const reason = el("input", { title: "What kind of message it is, in your own words", class: "input", maxlength: "300", placeholder: `e.g. ${m.classification !== "normal" ? m.classification : "unwanted"} messages`, "aria-label": "Reason" });
  const del = el("input", { title: "Also delete this message", type: "checkbox", class: "accent-brand-500" });
  del.checked = withDelete;
  const body = el("div", { class: "space-y-2" },
    el("p", { class: "text-sm", text: `Block ${m.from || "this sender"}? Their messages go to the Blocked folder and future ones are filtered.` }),
    el("label", { class: "label", text: "Reason (optional)" }), reason,
    el("label", { class: "flex items-center gap-2 text-sm" }, del, "Also delete their messages permanently"),
    el("p", { class: "text-xs text-ink-faint", text: "You will confirm once more in the approval dialog (it appears on every device)." }));
  const ok = await dialog({ title: "Block sender", body, tone: "warn", actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Ask for approval", value: true, kind: "danger" }] });
  if (ok !== true) return;
  try {
    await api.post(`/api/mail/messages/${m.id}/block`, { reason: reason.value.trim(), delete_messages: del.checked });
    toast("Approval requested - confirm it in the dialog.", { level: "info" });
  } catch (e) { toast(e.message, { level: "error", title: "Not blocked" }); }
}

async function restore(m) {
  try { await api.post(`/api/mail/messages/${m.id}/restore`, {}); toast("Moved to the inbox", { level: "success" }); openMessage(m.id, { reveal: false }); }
  catch (e) { toast(e.message, { level: "error" }); }
}

async function moveTo(m, folder) {
  try { await api.patch(`/api/mail/messages/${m.id}`, { folder }); toast(`Moved to ${folder}`, { level: "success" }); }
  catch (e) { toast(e.message, { level: "error" }); }
}

async function reclassify(m) {
  try { const r = await api.post(`/api/mail/messages/${m.id}/reclassify`, {}); toast(`Re-checked: ${r.classification}`, { level: "info" }); openMessage(m.id); }
  catch (e) { toast(e.message, { level: "error" }); }
}

async function removeMessage(m) {
  const forever = m.folder === "trash" || ["drafts", "outbox"].includes(m.folder);
  const ok = await confirmDialog(forever ? "Delete permanently?" : "Move to trash?", forever ? "This cannot be undone." : "You can restore it from the Trash folder.", { danger: true, okLabel: forever ? "Delete" : "Move to trash" });
  if (!ok) return;
  try {
    await api.del(`/api/mail/messages/${m.id}${forever ? "?permanent=true" : ""}`);
    state.current = null;
    pane.replaceChildren(el("div", { class: "empty", text: forever ? "Deleted." : "Moved to the trash." }));
  } catch (e) { toast(e.message, { level: "error" }); }
}

/* ------------------------------------------------------------------ compose */
async function openDraft(id) {
  try { openCompose({ draft: await api.get(`/api/mail/messages/${id}`) }); }
  catch (e) { toast(e.message, { level: "error" }); }
}

function openCompose({ draft = null, to = "", replyTo = null } = {}) {
  resetPane();
  state.mode = "compose"; state.current = draft?.id || null;
  let draftId = draft?.id || null;
  const fTo = el("input", { title: "Who gets the e-mail. Separate several addresses with commas", class: "input", maxlength: "5000", placeholder: "name@example.com, Priya <priya@example.org>", "aria-label": "To" });
  fTo.value = draft?.to || to || (replyTo ? replyTo.from : "");
  const fSubject = el("input", { title: "What the e-mail is about", class: "input", maxlength: "300", placeholder: "Subject", "aria-label": "Subject" });
  fSubject.value = draft?.real_subject ?? draft?.subject ?? (replyTo ? `Re: ${replyTo.subject.replace(/^(re:\s*)+/i, "")}` : "");
  const fBody = el("textarea", { title: "The text of the e-mail", class: "input min-h-[34vh] leading-relaxed", maxlength: "100000", placeholder: "Write your e-mail…", "aria-label": "Message" });
  fBody.value = draft?.body || "";
  const fIntent = el("input", { title: "Say in a few words what the e-mail should say. The AI writes it", class: "input", maxlength: "2000", placeholder: replyTo ? "What should the reply say? e.g. accept politely, propose Tuesday" : "What should the AI write? e.g. ask Priya to move the meeting to Friday", "aria-label": "What should the e-mail say" });
  const fTone = el("select", { title: "How the text should sound", class: "input w-auto", "aria-label": "Tone" }, TONES.map((t) => el("option", { value: t, text: t })));
  const statusLine = el("p", { class: "text-xs text-ink-faint min-h-4" });
  if (draft?.send_state) {
    const [label] = SEND_STATE[draft.send_state.status] || [draft.send_state.status];
    statusLine.textContent = `Outbox: ${label}${draft.send_state.error ? ` - ${draft.send_state.error}` : ""}. Editing moves it back to drafts.`;
  } else if (draft?.reasons?.length) statusLine.textContent = draft.reasons.join(" · ");

  async function save(quiet = false) {
    const payload = { to: fTo.value.trim(), subject: fSubject.value, body: fBody.value };
    try {
      const d = draftId ? await api.patch(`/api/mail/drafts/${draftId}`, payload)
        : await api.post("/api/mail/drafts", { ...payload, reply_to_id: replyTo?.id || null });
      draftId = d.id; state.current = d.id;
      if (!quiet) toast("Draft saved", { level: "success", timeout: 1800 });
      return d;
    } catch (e) { toast(e.message, { level: "error", title: "Draft not saved" }); return null; }
  }

  async function runAi(request) {
    statusLine.textContent = "The AI is writing…";
    let res;
    try { res = await request(); } catch (e) { statusLine.textContent = ""; toast(e.message, { level: "error", title: "AI not started" }); return; }
    draftId = res.draft_id; state.current = draftId;
    const done = await waitJob(res.job_id);
    if (done.status !== "succeeded") { statusLine.textContent = ""; toast(done.error || `AI ${done.status}`, { level: "error", title: "The AI could not write it" }); return; }
    const d = await api.get(`/api/mail/messages/${draftId}`);
    fSubject.value = d.real_subject ?? d.subject; fBody.value = d.body || "";
    statusLine.textContent = "AI draft ready - read it, edit it, then send for approval.";
  }

  const writeBtn = aiButton("Write with AI", async () => {
    if (fIntent.value.trim().length < 3) { fIntent.focus(); toast("Tell the AI what to write.", { level: "warn" }); return; }
    if (draftId) await save(true);
    await runAi(() => api.post("/api/mail/drafts/ai", { draft_id: draftId, to: fTo.value.trim(), subject: fSubject.value,
      intent: fIntent.value.trim(), tone: fTone.value, reply_to_id: replyTo?.id || null }));
  });
  const rewriteBtn = aiButton("Rewrite in tone", async () => {
    if (!fBody.value.trim()) { toast("Nothing to rewrite yet.", { level: "warn" }); return; }
    const d = await save(true);
    if (!d) return;
    await runAi(() => api.post(`/api/mail/drafts/${d.id}/rewrite`, { tone: fTone.value, instruction: fIntent.value.trim() }));
  });
  const sendBtn = el("button", { title: "Show the e-mail once more. It is sent after you approve it", class: "btn btn-primary btn-sm", type: "button" }, "Send…");
  sendBtn.addEventListener("click", async () => {
    const d = await save(true);
    if (!d) return;
    try {
      await api.post(`/api/mail/drafts/${d.id}/send`, {});
      statusLine.textContent = SMTP ? "Waiting for your approval - the dialog shows the full e-mail." : "Waiting for approval - SMTP is not configured, so it will stay in the outbox.";
      toast("Approval requested - nothing is sent until you approve.", { level: "info" });
    } catch (e) { toast(e.message, { level: "error", title: "Not sent" }); }
  });
  const delBtn = el("button", { title: "Delete this draft (asks first)", class: "btn-ghost btn-sm text-bad", type: "button", text: "Discard…" });
  delBtn.addEventListener("click", async () => {
    if (!draftId) { pane.replaceChildren(); return; }
    if (!(await confirmDialog("Discard this draft?", "It is deleted on every device.", { danger: true, okLabel: "Discard" }))) return;
    try { await api.del(`/api/mail/messages/${draftId}?permanent=true`); pane.replaceChildren(el("div", { class: "empty", text: "Draft discarded." })); }
    catch (e) { toast(e.message, { level: "error" }); }
  });

  pane.replaceChildren(el("div", { class: "max-w-3xl space-y-3 animate-fade" },
    el("h2", { class: "text-lg font-semibold", text: replyTo ? "Reply" : draft ? "Draft" : "New e-mail" }),
    replyTo ? el("p", { class: "text-xs text-ink-faint", text: `Replying to ${replyTo.from} - the original is given to the AI as data only.` }) : null,
    el("label", { class: "label", text: "To" }), fTo,
    el("label", { class: "label", text: "Subject" }), fSubject,
    el("div", { class: "rounded-xl border border-line bg-surface-2/50 p-3 space-y-2" },
      el("div", { class: "label", text: "Let the AI draft it" }), fIntent,
      el("div", { class: "flex flex-wrap items-center gap-2" }, el("span", { class: "text-xs text-ink-muted", text: "Tone" }), fTone, writeBtn, rewriteBtn)),
    fBody, statusLine,
    el("div", { class: "flex flex-wrap gap-2" },
      el("button", { title: "Keep it in Drafts and send it later", class: "btn btn-sm", type: "button", text: "Save draft", onclick: () => save(false) }), sendBtn, delBtn),
    el("p", { class: "text-[11px] text-ink-faint", text: `Sending always opens an approval dialog with the complete e-mail first (max ${root.dataset.perHour}/hour). AI drafts can be wrong - read before sending.` })));
  fTo.value ? fIntent.focus() : fTo.focus();
}

/* ------------------------------------------------------------------ views: blocked people, teach, social */
function activateView(name) {
  resetPane();
  state.mode = name; state.current = null;
  $$("[data-view]").forEach((b) => b.classList.toggle("is-active", b.dataset.view === name));
  if (window.innerWidth < 768) pane.scrollIntoView({ behavior: smooth() }); // phones: the pane is below the list
}

/** What can be blocked: [channel, label, example]. One list for e-mail, phone numbers and social media. */
const BLOCK_KINDS = [["email", "E-mail address", "spam@example.com"], ["domain", "Whole e-mail domain", "spam-shop.example"],
  ["phone", "Phone number (WhatsApp, Telegram, SMS)", "+1 202 555 0100"], ["whatsapp", "WhatsApp chat", "the name or number the chat shows"],
  ["telegram", "Telegram chat", "the name the chat shows"], ["instagram", "Instagram", "@handle"], ["x", "X (Twitter)", "@handle"],
  ["facebook", "Facebook", "profile name"], ["signal", "Signal", "+1 202 555 0100"], ["sms", "SMS", "+1 202 555 0100"],
  ["linkedin", "LinkedIn", "profile name"], ["discord", "Discord", "user name"], ["other", "Other", "name or address"]];
const SITE_NAMES = { whatsapp: "WhatsApp", telegram: "Telegram", instagram: "Instagram", x: "X" };
const SITE_PRESS = { phone: "WhatsApp", whatsapp: "WhatsApp", telegram: "Telegram", instagram: "Instagram", x: "X" };

function showBlocks() {
  activateView("blocks");
  const params = {};
  const box = el("div", { class: "space-y-1.5" });
  const used = el("span", { class: "text-xs text-ink-faint" });
  const search = el("input", { title: "Search the blocked people", class: "input input-xs flex-1 min-w-40", type: "search", maxlength: "200", placeholder: "Search name, address, reason", "aria-label": "Search blocked people" });
  const kind = el("select", { title: "Show only one kind of block", class: "input input-xs w-auto", "aria-label": "Kind" }, el("option", { value: "", text: "all kinds" }),
    ...BLOCK_KINDS.map(([v, label]) => el("option", { value: v, text: label })));
  const reload = () => state.paneList?.setParams(params);
  search.addEventListener("input", debounce(() => { params.q = search.value.trim(); reload(); }, 300));
  kind.addEventListener("change", () => { params.channel = kind.value; reload(); });
  pane.replaceChildren(el("div", { class: "max-w-2xl space-y-3 animate-fade" },
    el("div", { class: "flex flex-wrap items-center gap-2" }, el("h2", { class: "text-lg font-semibold", text: "Blocked people" }), used,
      el("button", { title: "Block an address, a number or a name yourself", class: "btn btn-primary btn-sm ml-auto", type: "button", text: "Block someone…", onclick: () => manualBlock() })),
    el("p", { class: "text-sm text-ink-muted", text: "Mail from them goes to your provider's spam folder, never deleted. Their messages disappear from Elvin's lists, summaries and notifications. On WhatsApp, Telegram, Instagram and X, Elvin can also press the site's own Block in its browser, if you are logged in there." }),
    blockSettings(used),
    el("div", { class: "flex flex-wrap items-center gap-2" }, search, kind), box));
  state.paneList = liveList({ container: box, url: "/api/mail/blocks", entity: "sender_block", params, empty: "Nobody is blocked.", render: blockRow });
}

/** "Ask me" / "block automatically" switches, saved at once. */
function blockSettings(used) {
  const toggle = (label, hint, key) => {
    const input = el("input", { type: "checkbox", class: "accent-brand-500 mt-1" });
    input.addEventListener("change", () => saving(input, () => api.put("/api/guard/settings", { [key]: input.checked }),
      { undo: () => { input.checked = !input.checked; } }));
    return [input, el("label", { class: "flex items-start gap-2 text-sm" }, input, el("span", {}, label, el("span", { class: "block text-xs text-ink-faint", text: hint })))];
  };
  const [ask, askRow] = toggle("Ask me when someone clearly sends spam, scams or abuse", "One question per person, with quotes. Nothing is blocked until you approve.", "suggest");
  const [auto, autoRow] = toggle("Block obvious spam from strangers without asking", "Never your contacts or people you wrote to. You get a notification and can undo it here.", "auto_block");
  api.get("/api/guard/settings").then((s) => {
    ask.checked = !!s.suggest; auto.checked = !!s.auto_block;
    used.textContent = `${s.today} of ${s.limit_per_day} blocks used today`;
  }).catch((e) => toast(e.message, { level: "error" }));
  return el("div", { class: "card p-3 space-y-2" }, askRow, autoRow);
}

function siteLine(b, platform) {
  const name = SITE_NAMES[platform] || platform;
  const s = (b.sites || {})[platform];
  if (s?.status === "blocked") return el("span", { class: "badge badge-ok", text: `blocked on ${name} too` });
  if (s?.status === "queued") return el("span", { class: "badge badge-warn", text: `blocking on ${name}…` });
  return el("div", { class: "text-xs text-ink-muted flex flex-wrap items-center gap-2" },
    el("span", { class: "flex-1 min-w-40", text: s ? `Not blocked on ${name}. ${s.note}` : `Not blocked on ${name} itself.` }),
    el("button", { class: "btn-ghost btn-xs", type: "button", text: s ? `Try ${name} again…` : `Block on ${name}…`, onclick: async () => {
      try { await api.post(`/api/mail/blocks/${b.id}/site`, { platform }); toast("Approval requested - confirm it in the dialog.", { level: "info" }); }
      catch (e) { toast(e.message, { level: "error", title: "Not started" }); }
    } }));
}

function blockRow(b) {
  const quotes = (b.evidence || []).map((e) => el("div", { class: "border-l-2 border-line pl-3 text-xs text-ink-muted break-words" },
    el("span", { class: "italic", text: `“${e.quote}”` }), el("span", { class: "text-ink-faint", text: ` ${e.why}` })));
  return el("div", { class: "card px-3 py-2 mb-1.5 space-y-1.5" },
    el("div", { class: "flex items-center gap-2" },
      el("div", { class: "min-w-0 flex-1" },
        el("div", { class: "flex items-center gap-2" }, el("span", { class: "font-medium truncate", text: b.display }), el("span", { class: "badge", text: b.kind })),
        el("div", { class: "text-xs text-ink-faint", text: `Why: ${b.reason || "no reason was kept"} · ${b.added_by_label} · ${timeAgo(b.created_at)}` })),
      el("button", { title: "Let this person reach you again", class: "btn-ghost btn-xs shrink-0", type: "button", text: "Unblock", onclick: () => unblock(b) })),
    ...quotes, ...(b.site_options || []).map((p) => siteLine(b, p)));
}

async function unblock(b) {
  const onSite = (b.site_options || []).filter((p) => b.sites?.[p]?.status === "blocked").map((p) => SITE_NAMES[p] || p);
  const text = `${b.display} can reach you again${["email", "domain"].includes(b.channel) ? "; their blocked mail returns to the inbox" : ""}.`
    + (onSite.length ? ` They stay blocked on ${onSite.join(" and ")} itself: unblock them there too.` : "");
  if (!(await confirmDialog("Unblock?", text, { okLabel: "Unblock" }))) return;
  try { await api.del(`/api/mail/blocks/${b.id}`); toast("Unblocked", { level: "success" }); state.paneList?.reload(); refreshStatus(); }
  catch (e) { toast(e.message, { level: "error" }); }
}

async function manualBlock(preset = {}) {
  const channel = el("select", { title: "Where this person writes to you", class: "input", "aria-label": "What to block" }, BLOCK_KINDS.map(([v, label]) => el("option", { value: v, text: label })));
  channel.value = preset.channel || "email";
  const address = el("input", { title: "The address, number or name as the app shows it", class: "input", maxlength: "320", "aria-label": "Address, number or name" });
  address.value = preset.address || "";
  const reason = el("input", { title: "Why you block them. Only you see it", class: "input", maxlength: "300", placeholder: "Reason (optional)", "aria-label": "Reason" });
  const onSite = el("input", { title: "Also block them in the messenger itself, after you approve it", type: "checkbox", class: "accent-brand-500" });
  const siteText = el("span");
  const siteLabel = el("label", { class: "flex items-center gap-2 text-sm" }, onSite, siteText);
  const update = () => {
    address.placeholder = BLOCK_KINDS.find(([v]) => v === channel.value)?.[2] || "";
    const site = SITE_PRESS[channel.value];
    siteLabel.classList.toggle("hidden", !site);
    siteText.textContent = site ? `Also press Block on ${site} itself (in Elvin's browser)` : "";
  };
  channel.addEventListener("change", update);
  update();
  onSite.checked = !!preset.channel;
  const ok = await dialog({ title: "Block someone", tone: "warn", body: el("div", { class: "space-y-2" }, channel, address, reason, siteLabel),
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Ask for approval", value: true, kind: "danger" }] });
  if (ok !== true || !address.value.trim()) return;
  try {
    await api.post("/api/mail/blocks", { channel: channel.value, address: address.value.trim(), reason: reason.value.trim(), platform: !!SITE_PRESS[channel.value] && onSite.checked });
    toast("Approval requested - confirm it in the dialog.", { level: "info" });
  } catch (e) { toast(e.message, { level: "error", title: "Not blocked" }); }
}

const TEACH_RE = /(?:this|that|it)\s+(?:is|was)\s+(?:a\s+)?new\s+(scam|manipulation|phishing|spam|lying|gaslighting|fraud)\s*(?:technique|tactic|trick|method)?\s*[:\-–—]\s*/i;

function showTeach(m = null) {
  activateView("teach");
  const domain = el("select", { title: "What kind of trick it is", class: "input w-auto", "aria-label": "Kind" }, ["manipulation", "scam", "phishing", "spam", "lying"].map((d) => el("option", { value: d, text: d })));
  const title = el("input", { title: "A short name for the trick", class: "input", maxlength: "200", placeholder: "Short name, e.g. 'fake parcel customs fee'", "aria-label": "Title" });
  const desc = el("textarea", { title: "How the trick works and what they want from you", class: "input", rows: "4", maxlength: "4000", placeholder: "This is a new manipulation technique: they pretend to be a relative with a new number and ask for money urgently…", "aria-label": "Description" });
  const phrases = el("textarea", { title: "Sentences that show up in such messages", class: "input", rows: "3", maxlength: "4000", placeholder: "Typical phrases, one per line (optional)", "aria-label": "Phrases" });
  const useMail = el("input", { title: "Use the open message as an example", type: "checkbox", class: "accent-brand-500" });
  useMail.checked = !!m;
  desc.addEventListener("input", () => {
    const hit = desc.value.match(TEACH_RE);
    if (hit) { const d = hit[1].toLowerCase(); domain.value = ({ gaslighting: "manipulation", fraud: "scam" })[d] || d; }
  });
  const result = el("div", { class: "text-sm" });
  const submit = el("button", { title: "Save it. New messages are checked against it", class: "btn btn-primary btn-sm", type: "button", text: "Teach Elvin" });
  submit.addEventListener("click", async () => {
    const description = desc.value.replace(TEACH_RE, "").trim() || desc.value.trim();
    if (description.length < 10) { toast("Describe the technique (at least 10 characters).", { level: "warn" }); return; }
    submit.disabled = true;
    try {
      const r = await api.post("/api/mail/teach", { domain: domain.value, title: title.value.trim() || null, description,
        phrases: phrases.value.split("\n").map((s) => s.trim()).filter(Boolean).slice(0, 50), email_id: useMail.checked && m ? m.id : null });
      result.replaceChildren(el("div", { class: r.ok ? "alert alert-info" : "alert alert-error", text: r.ok ? (r.message || `Saved (${r.status || "pending"}).`) : (r.error || "Not saved") }));
      if (r.ok) { desc.value = ""; phrases.value = ""; title.value = ""; }
    } catch (e) { result.replaceChildren(el("div", { class: "alert alert-error", text: e.message })); }
    finally { submit.disabled = false; }
  });
  pane.replaceChildren(el("div", { class: "max-w-2xl space-y-3 animate-fade" },
    el("h2", { class: "text-lg font-semibold", text: "Teach Elvin a new technique" }),
    el("p", { class: "text-sm text-ink-muted", text: "Describe a new scam, manipulation or phishing trick. It is stored as pending and only used after you confirm it - then the e-mail and social-media guards recognise it." }),
    el("div", { class: "flex items-center gap-2" }, el("span", { class: "label", text: "Kind" }), domain), title, desc, phrases,
    m ? el("label", { class: "flex items-center gap-2 text-sm" }, useMail, `Use the selected e-mail (“${m.subject.slice(0, 60)}”) as an example`) : null,
    submit, result,
    el("button", { title: "Look at your recent messages again with everything Elvin learned", class: "btn-ghost btn-sm", type: "button", text: "Re-check recent mail with what Elvin knows", onclick: rescan })));
}

async function showSocial(reveal = "") {
  activateView("social");
  let data;
  try { data = await api.get(`/api/guard/social${reveal ? `?reveal=${encodeURIComponent(reveal)}` : ""}`); }
  catch (e) { pane.replaceChildren(el("div", { class: "alert alert-error", text: e.message })); return; }
  const tools = data.tools || {};
  const cards = Object.entries(data.platforms || {}).map(([platform, info]) => {
    const scan = info.scan || {};
    const name = platform === "whatsapp" ? "WhatsApp" : "Telegram";
    const scanBtn = aiButton("Scan now", async () => {
      try {
        const r = await api.post(`/api/guard/social/${platform}/scan`, {});
        toast(`Scanning ${name} - log in via QR code in the Browser page if asked.`, { level: "info" });
        const done = await waitJob(r.job_id, 600000);
        if (done.status === "succeeded" && done.result && done.result.ok === false) toast(done.result.error || "Scan failed", { level: "warn", title: name });
        showSocial();
      } catch (e) { toast(e.message, { level: "error" }); }
    });
    if (!tools.browser) { scanBtn.disabled = true; scanBtn.dataset.localBusy = "1"; scanBtn.title = tools.reason || "browser tools unavailable"; }
    const sendBtn = el("button", { title: "Write a message. It is sent after you approve it", class: "btn btn-sm", type: "button", text: "Send a message…", onclick: () => socialSend(platform, name) });
    if (!tools.browser_send) { sendBtn.disabled = true; sendBtn.title = tools.send_reason || "browser tools unavailable"; }
    const items = (scan.items || []).map((it) => el("div", { class: "rounded-lg border border-line px-3 py-2 space-y-1" },
      el("div", { class: "flex items-center gap-2 text-sm" }, el("span", { class: "font-medium truncate", text: it.contact }),
        clsBadge(it.classification),
        it.known_contact ? el("span", { class: "badge badge-brand", text: "contact" }) : null,
        el("span", { class: "ml-auto text-[11px] text-ink-faint", text: it.time }),
        el("button", { title: "Block this person", class: "btn-ghost btn-xs", type: "button", text: "Block…", onclick: () => manualBlock({ channel: platform, address: it.contact }) })),
      it.hidden ? el("div", { class: "text-xs text-ink-muted flex items-center gap-2" }, el("span", { text: it.content_warning || "Hidden" }),
        el("button", { title: "Show the hidden text (asks first)", class: "btn-ghost btn-xs", type: "button", text: "Show…", onclick: async () => {
          if (await confirmDialog("Show this hidden message?", it.content_warning || "It may be distressing.", { okLabel: "Show" })) showSocial(it.id);
        } })) : el("div", { class: "text-xs text-ink-muted break-words", text: it.text || "" }),
      it.reasons?.length ? el("div", { class: "text-[11px] text-ink-faint", text: it.reasons.slice(0, 3).join(" · ") }) : null));
    return el("div", { class: "card p-4 space-y-3" },
      el("div", { class: "flex flex-wrap items-center gap-2" }, el("h3", { class: "font-semibold", text: name }),
        el("span", { class: `badge ${info.session?.logged_in ? "badge-ok" : ""}`, text: info.session?.logged_in ? "logged in" : "not logged in" }),
        scan.at ? el("span", { class: "text-xs text-ink-faint", text: `checked ${timeAgo(scan.at)}` }) : null,
        el("div", { class: "ml-auto flex gap-1.5" }, scanBtn, sendBtn)),
      scan.error ? el("div", { class: "alert alert-warn text-xs", text: scan.error }) : null,
      items.length ? el("div", { class: "space-y-1.5 max-h-[50vh] overflow-y-auto scrollbar-thin" }, items) : el("p", { class: "text-xs text-ink-faint", text: scan.at ? "No chats to show." : "No scan yet." }),
      scan.from_blocked ? el("p", { class: "text-xs text-ink-faint", text: `${scan.from_blocked} chat(s) from blocked people are hidden.` }) : null);
  });
  pane.replaceChildren(el("div", { class: "max-w-3xl space-y-3 animate-fade" },
    el("h2", { class: "text-lg font-semibold", text: "Social media guard" }),
    el("p", { class: "text-sm text-ink-muted", text: "Elvin reads your recent WhatsApp Web / Telegram Web chats in its built-in browser, flags ads from individuals, spam, scams and manipulation, and hides harmful messages for your wellbeing. You log in yourself by scanning the QR code in the live browser view. Sending and blocking always need your approval." }),
    !tools.browser ? el("div", { class: "alert alert-warn text-sm", text: `${tools.reason || "browser tools unavailable"}${tools.device ? " - the device agent can be used from chat (social.scan with a device)." : ""}` }) : null,
    ...cards,
    el("p", { class: "text-[11px] text-ink-faint", text: "Reading chats relies on what is visible on screen (OCR / page text) and can miss or misread messages. Detection is heuristic." })));
}

async function socialSend(platform, name) {
  const contact = el("input", { title: "The chat as the messenger shows it", class: "input", maxlength: "200", placeholder: "Contact name or number", "aria-label": "Contact" });
  const text = el("textarea", { title: "The text to send", class: "input", rows: "4", maxlength: "4000", placeholder: "Message", "aria-label": "Message" });
  const ok = await dialog({ title: `Send a ${name} message`, body: el("div", { class: "space-y-2" }, contact, text,
    el("p", { class: "text-xs text-ink-faint", text: "You approve the exact text in the next dialog; Elvin then types it and checks it appears in the chat." })),
  actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Ask for approval", value: true, kind: "primary" }] });
  if (ok !== true) return;
  try { await api.post(`/api/guard/social/${platform}/send`, { contact: contact.value.trim(), text: text.value.trim() }); toast("Approval requested.", { level: "info" }); }
  catch (e) { toast(e.message, { level: "error" }); }
}

async function rescan() {
  try {
    const r = await api.post("/api/mail/rescan", { limit: 100 });
    toast(`Re-checked ${r.scanned} e-mails, ${r.changed} changed.`, { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); }
}

/* ------------------------------------------------------------------ wiring */
$$("[data-folder]").forEach((b) => b.addEventListener("click", () => setFolder(b.dataset.folder)));
$$("[data-view]").forEach((b) => b.addEventListener("click", () => {
  const v = b.dataset.view;
  if (v === "blocks") { showBlocks(); history.replaceState(null, "", "#blocks"); } else if (v === "social") { showSocial(); history.replaceState(null, "", "#social"); } else showTeach();
}));
$("#mail-compose").addEventListener("click", () => openCompose());
$("#mail-search").addEventListener("input", debounce((e) => { state.params.q = e.target.value.trim(); list.setParams(state.params); }, 350));
$("#mail-class").addEventListener("change", (e) => { state.params.classification = e.target.value; list.setParams(state.params); });
$("#mail-unread").addEventListener("click", (e) => {
  const on = e.currentTarget.getAttribute("aria-pressed") !== "true";
  e.currentTarget.setAttribute("aria-pressed", String(on));
  e.currentTarget.classList.toggle("text-brand-400", on);
  if (on) state.params.unread = true; else delete state.params.unread;
  list.setParams(state.params);
});
$("#mail-poll").addEventListener("click", async () => {
  try { const r = await api.post("/api/mail/poll", {}); toast("Checking for new mail…", { level: "info" }); await waitJob(r.job_id, 240000); refreshStatus(); }
  catch (e) { toast(e.message, { level: "error" }); }
});
$("#mail-rescan").addEventListener("click", rescan);
$("#quarantine-cleanup").addEventListener("click", async () => {
  try {
    const r = await api.post("/api/mail/quarantine/cleanup", {});
    toast(r.status === "nothing_to_do" ? "Nothing to clean up." : "One approval dialog lists the senders - approve to block them and delete these messages.", { level: "info" });
  } catch (e) { toast(e.message, { level: "error" }); }
});

function showView(hash) {
  if (hash === "#social") { showSocial(); history.replaceState(null, "", "#social"); }
  else if (hash === "#blocks") { showBlocks(); history.replaceState(null, "", "#blocks"); }
}

onSync("email", ({ id, action }) => {
  refreshStatus();
  if (state.mode === "message" && state.current && id === state.current && action !== "create") {
    if (action === "delete") { state.current = null; pane.replaceChildren(el("div", { class: "empty", text: "This message was deleted." })); }
  }
});
onSync("sender_block", () => refreshStatus());
onSync("social_scan", () => { if (state.mode === "social") showSocial(); });

// initial state from the URL (setFolder clears the hash: read it first)
const sp = new URLSearchParams(location.search);
const startView = location.hash;
setFolder(TITLES[sp.get("folder")] ? sp.get("folder") : "inbox");
refreshStatus();
if (sp.get("id")) openMessage(Number(sp.get("id")));
else if (sp.has("compose")) openCompose({ to: sp.get("compose") || "" });
else showView(startView);
addEventListener("hashchange", () => showView(location.hash)); // a notification link while this page is open
