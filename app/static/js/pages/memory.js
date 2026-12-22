/*! Elvin Ace - Memory page: the cognitive profile by category, the emotional-state (scope) timeline, semantic
    search, add / edit / pin / delete, "forget everything about X" and a reveal toggle for sensitive memories.
    Live on every device (sync "memory"). */
import { api, qs } from "../core/api.js";
import { $, confirmDialog, debounce, dialog, el, promptDialog, timeAgo, toast, smooth } from "../core/ui.js";
import { onSync } from "../core/realtime.js";
import { liveList } from "../core/list.js";
import { contextMenu, copyText } from "../menus.js";
import { saving } from "../core/saving.js";

const root = $("#memory-root");
const SCOPE_H = Number(root?.dataset.scopeHours || 6);
// Validated categorical slots 1-3 (all-pairs safe), light / dark - one per scope status.
const STATUS_COLORS = { light: { active: "#257de0", expired: "#f47230", invalidated: "#00b894" },
  dark: { active: "#338ced", expired: "#e76624", invalidated: "#00a888" } };
let reveal = false;
let overview = null;
let detail = null;
let detailKind = null;
let emoChart = null;
let emoPoints = [];

/* ------------------------------------------------------------------ helpers */
const isDark = () => document.documentElement.classList.contains("dark");
const fmtTime = (iso) => (iso ? new Date(iso).toLocaleString(undefined, { weekday: "short", hour: "2-digit", minute: "2-digit" }) : "");
function remaining(iso) {
  const ms = Date.parse(iso) - Date.now();
  if (ms <= 0) return "0 min";
  const h = Math.floor(ms / 3600000);
  const m = Math.round((ms % 3600000) / 60000);
  return h ? `${h} h ${m} min` : `${m} min`;
}
function badge(tone, text) { return el("span", { class: `badge ${tone}`, text }); }
function statusBadge(m) {
  if (m.status === "active") return badge("badge-ok", `● valid until ${new Date(m.valid_until).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}`);
  if (m.status === "expired") return badge("", "○ expired");
  if (m.status === "invalidated") return badge("badge-warn", "▲ invalidated");
  return null;
}
function chatLink(id, title) {
  return el("a", { class: "text-brand-400 hover:underline", href: `/chat/${id}`, text: `chat #${id}${title ? ` “${title.slice(0, 40)}”` : ""}` });
}

/* ------------------------------------------------------------------ memory rows */
function memRow(m, { compact = false } = {}) {
  const content = m.hidden
    ? el("button", { title: "Show this memory. It is hidden because it is personal", class: "text-left text-sm text-ink-muted italic hover:text-ink", type: "button", text: "•••• sensitive - click to reveal" })
    : el("p", { class: `text-sm break-words ${compact ? "line-clamp-2" : ""}`, text: m.content });
  if (m.hidden) content.addEventListener("click", () => setReveal(true));
  const chips = el("div", { class: "flex flex-wrap items-center gap-1.5 text-[11px] text-ink-faint" },
    m.pinned ? badge("badge-brand", "📌 pinned") : null,
    statusBadge(m),
    m.sensitive ? badge("", "🔒 sensitive") : null,
    el("span", { text: timeAgo(m.created_at) }),
    compact ? null : el("span", { text: `importance ${Math.round(m.importance * 100)}%` }),
    compact || !m.hits ? null : el("span", { text: `recalled ${m.hits}×` }),
    m.source === "user" ? el("span", { text: "added by you" }) : null,
    m.source_chat_id && !compact ? el("span", {}, "from ", chatLink(m.source_chat_id, m.source_chat_title)) : null);
  const reason = m.status === "invalidated" && !compact
    ? el("p", { class: "text-xs text-warn" }, `Invalidated ${fmtTime(m.invalidated_at)}: ${m.invalidation_reason || "no reason recorded"}`,
      m.invalidated_by_chat_id ? el("span", {}, " - by ", chatLink(m.invalidated_by_chat_id, m.invalidated_by_chat_title)) : null)
    : null;
  const pin = el("button", { class: "btn-icon size-7", type: "button", title: m.pinned ? "Unpin" : "Pin", "aria-label": m.pinned ? "Unpin" : "Pin", text: m.pinned ? "★" : "☆" });
  pin.addEventListener("click", () => patch(m.id, { pinned: !m.pinned }, m.pinned ? "Unpinned" : "Pinned"));
  const edit = el("button", { title: "Change text, category or importance", class: "btn-ghost btn-xs", type: "button", text: "Edit" });
  edit.addEventListener("click", () => editMemory(m));
  const del = el("button", { title: "Forget this memory (asks first)", class: "btn-ghost btn-xs text-bad", type: "button", text: "Delete" });
  del.addEventListener("click", () => deleteMemory(m));
  const node = el("div", { class: `${compact ? "py-2" : "py-3"} flex items-start gap-3 animate-fade` },
    el("div", { class: "min-w-0 flex-1 space-y-1" }, content, chips, reason),
    el("div", { class: "flex items-center gap-0.5 shrink-0" }, pin, m.hidden ? null : edit, del));
  contextMenu(node, null, () => memoryItems(m), { title: m.label || "Memory" });
  return node;
}

/** Right-click / long-press menu of one memory (menus.js). */
function memoryItems(m) {
  return [
    { label: "Pinned", icon: "pin", checked: !!m.pinned, action: () => patch(m.id, { pinned: !m.pinned }, m.pinned ? "Unpinned" : "Pinned") },
    m.hidden ? { label: "Reveal sensitive memories", icon: "eye", action: () => setReveal(true) } : { label: "Edit…", icon: "edit", action: () => editMemory(m) },
    m.hidden ? null : { label: "Copy text", icon: "copy", action: () => copyText(m.content || "", "Memory") },
    m.source_chat_id ? { label: "Open the chat it came from", icon: "chat", href: `/chat/${m.source_chat_id}` } : null,
    "-",
    { label: "Delete…", icon: "trash", danger: true, action: () => deleteMemory(m) },
  ];
}

async function patch(id, body, message) {
  const at = document.activeElement; // the star, or the Edit button its dialog gave the focus back to
  await saving(at?.matches("button") ? at : $("#detail-list"), () => api.patch(`/api/memories/${id}`, body), { saved: message });
}

async function deleteMemory(m) {
  const preview = m.hidden ? "This sensitive memory" : `“${(m.content || "").slice(0, 160)}”`;
  if (!(await confirmDialog("Delete this memory?", `${preview} will be forgotten on every device. This cannot be undone.`, { danger: true, okLabel: "Delete" }))) return;
  try { await api.del(`/api/memories/${m.id}`); toast("Memory deleted.", { level: "success" }); } catch (e) { toast(e.message, { level: "error" }); }
}

function kindSelect(value) {
  const select = el("select", { title: "What kind of memory it is", class: "input", "aria-label": "Category" });
  select.append(...$("#kind-options").content.cloneNode(true).querySelectorAll("option"));
  if (value) select.value = value;
  return select;
}

async function editMemory(m) {
  const text = el("textarea", { title: "What Elvin remembers", class: "input", rows: 4, maxlength: 2000, "aria-label": "Memory" });
  text.value = m.content || "";
  const imp = el("input", { title: "Important memories are used first", type: "range", min: 0, max: 100, step: 5, class: "w-full accent-brand-500", "aria-label": "Importance" });
  imp.value = String(Math.round(m.importance * 100));
  const body = el("div", { class: "space-y-3" }, el("label", { class: "label block", text: m.label }), text,
    el("label", { class: "label block", text: "Importance (how much Elvin relies on it)" }), imp);
  const ok = await dialog({ title: "Edit memory", body, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Save", value: true, kind: "primary" }] });
  if (ok !== true) return;
  const content = text.value.trim();
  if (!content) return toast("A memory cannot be empty - delete it instead.", { level: "warn" });
  patch(m.id, { content, importance: Number(imp.value) / 100 }, "Memory updated.");
}

async function addMemory() {
  const kind = kindSelect("preference");
  const text = el("textarea", { title: "Write it like you would say it", class: "input", rows: 3, maxlength: 2000, placeholder: "e.g. I prefer short answers with bullet points", "aria-label": "What to remember" });
  const polarity = el("select", { title: "Is it a good or a bad feeling?", class: "input", "aria-label": "Polarity" },
    el("option", { value: "negative", text: "negative (tense, sad, tired…)" }), el("option", { value: "neutral", text: "neutral" }),
    el("option", { value: "positive", text: "positive - also ends the open negative states" }));
  const polWrap = el("div", { class: "hidden space-y-1" }, el("label", { class: "label block", text: "How does it feel?" }), polarity,
    el("p", { class: "text-xs text-ink-faint", text: `Emotional states are scope memories: valid for ${SCOPE_H} hours.` }));
  kind.addEventListener("change", () => polWrap.classList.toggle("hidden", kind.value !== "emotion"));
  const pinned = el("input", { title: "Pinned memories are always shown first", type: "checkbox", class: "accent-brand-500" });
  const body = el("div", { class: "space-y-3" }, el("label", { class: "label block", text: "Category" }), kind,
    el("label", { class: "label block", text: "What should Elvin remember?" }), text, polWrap,
    el("label", { class: "flex min-h-7 items-center gap-2 text-sm" }, pinned, "Pin it (shown first)"));
  const ok = await dialog({ title: "Add a memory", body, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Remember", value: true, kind: "primary" }] });
  if (ok !== true) return;
  const content = text.value.trim();
  if (!content) return toast("Write something to remember.", { level: "warn" });
  try {
    const r = await api.post("/api/memories", { kind: kind.value, content, pinned: pinned.checked, polarity: kind.value === "emotion" ? polarity.value : null });
    toast(r.merged ? "Merged into a very similar memory." : "Remembered.", { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); }
}

async function forget() {
  const topic = await promptDialog("Forget everything about…", { label: "Topic, person or thing", placeholder: "e.g. my old job, Alex, the dentist", okLabel: "Find memories",
    message: "Elvin will show every memory that mentions or is about it. You choose what is deleted." });
  if (!topic) return;
  let preview;
  try { preview = await api.post("/api/memory/forget/preview", { topic, reveal }); } catch (e) { return toast(e.message, { level: "error" }); }
  if (!preview.items.length) return toast(`Nothing remembered about “${topic}”.`, { level: "info" });
  const boxes = [];
  const list = el("div", { class: "max-h-[45vh] overflow-y-auto divide-y divide-line rounded-xl border border-line" },
    ...preview.items.map((m) => {
      const cb = el("input", { title: "Untick what Elvin should keep", type: "checkbox", class: "mt-1 accent-brand-500", checked: true, "aria-label": "Forget this" });
      cb.checked = true;
      boxes.push([cb, m.id]);
      return el("label", { class: "flex items-start gap-2 p-2.5 cursor-pointer hover:bg-surface-2" }, cb,
        el("span", { class: "min-w-0" }, el("span", { class: "block text-sm break-words", text: m.hidden ? "•••• sensitive memory" : m.content }),
          el("span", { class: "block text-[11px] text-ink-faint", text: `${m.label} · ${m.reason} · ${timeAgo(m.created_at)}` })));
    }));
  const body = el("div", { class: "space-y-2" },
    el("p", { text: `${preview.count} memor${preview.count === 1 ? "y" : "ies"} found${preview.truncated ? " (the first 200)" : ""}. Untick anything that should stay.` }), list);
  const ok = await dialog({ title: `Forget “${preview.topic}”?`, body, tone: "warn", wide: true,
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Forget the selected memories", value: true, kind: "danger" }] });
  if (ok !== true) return;
  const ids = boxes.filter(([cb]) => cb.checked).map(([, id]) => id);
  if (!ids.length) return toast("Nothing selected - nothing was deleted.", { level: "info" });
  try {
    const r = await api.post("/api/memory/forget", { ids });
    toast(`Forgot ${r.deleted} memor${r.deleted === 1 ? "y" : "ies"} about “${preview.topic}”.`, { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); }
}

/* ------------------------------------------------------------------ overview + categories */
function renderMood(o) {
  const mood = o.current_mood;
  const icon = $("#mood-icon");
  if (!mood) {
    $("#mood-label").textContent = "No active mood";
    $("#mood-sub").textContent = `Nothing noted in the last ${o.scope_hours} hours.`;
    icon.className = "size-12 shrink-0 rounded-2xl grid place-items-center bg-surface-2";
    return;
  }
  $("#mood-label").textContent = `${mood.label} (${mood.polarity})`;
  $("#mood-sub").textContent = `Noted ${timeAgo(mood.since)} · valid for another ${remaining(mood.until)} unless it improves in a chat.`;
  icon.className = `size-12 shrink-0 rounded-2xl grid place-items-center ${mood.polarity === "negative" ? "bg-warn/15" : "bg-ok/15"}`;
}

function categoryCard(c) {
  const open = el("button", { title: "Show every memory of this category", class: "btn-ghost btn-xs ml-auto", type: "button", text: c.count ? `Open all ${c.count} →` : "Open" });
  open.addEventListener("click", () => (c.kind === "emotion" ? $("#emo-title").scrollIntoView({ behavior: smooth() }) : openDetail(c)));
  const items = (c.items || []).map((m) => memRow(m, { compact: true }));
  return el("article", { class: "card p-4 flex flex-col gap-2" },
    el("div", { class: "flex items-center gap-2" },
      el("h4", { class: "font-semibold", text: c.label }),
      c.sensitive ? badge("", "🔒 sensitive") : null,
      el("span", { class: "ml-auto text-xs tabular-nums text-ink-muted", text: c.count ? `${c.active}/${c.count} valid` : "empty" })),
    el("p", { class: "text-xs text-ink-faint", text: c.description }),
    items.length ? el("div", { class: "divide-y divide-line" }, ...items) : el("p", { class: "text-sm text-ink-muted py-2", text: "Nothing yet." }),
    el("div", { class: "flex mt-auto pt-1" }, open));
}

async function loadOverview() {
  try {
    overview = await api.get(`/api/memory/overview${qs({ top: 4, reveal })}`);
  } catch (e) { $("#category-grid").replaceChildren(el("div", { class: "alert alert-error", text: e.message })); return; }
  renderMood(overview);
  $("#stat-total").textContent = String(overview.total);
  $("#stat-pinned").textContent = String(overview.pinned);
  $("#stat-care").textContent = overview.sensitivities ? String(overview.sensitivities.length) : (overview.sensitivities_count ? "🔒" : "0");
  $("#stat-care").title = overview.sensitivities ? overview.sensitivities.join(", ") : "Reveal sensitive memories to see these";
  const cats = overview.categories.slice().sort((a, b) => (b.count > 0) - (a.count > 0));
  $("#category-grid").replaceChildren(...cats.map(categoryCard));
}

function openDetail(c) {
  detailKind = c.kind;
  $("#detail-title").textContent = c.label;
  $("#detail-desc").textContent = c.description;
  $("#category-grid").classList.add("hidden");
  $("#category-detail").classList.remove("hidden");
  $("#back-to-grid").classList.remove("hidden");
  detail?.destroy();
  detail = liveList({ container: $("#detail-list"), url: "/api/memories", render: (m) => memRow(m), entity: "memory", limit: 20,
    params: { kind: c.kind, status: $("#detail-status").value, reveal }, empty: "No memories in this category with this filter." });
  $("#category-detail").scrollIntoView({ behavior: smooth(), block: "start" });
}
function closeDetail() {
  detail?.destroy();
  detail = null;
  detailKind = null;
  $("#category-detail").classList.add("hidden");
  $("#category-grid").classList.remove("hidden");
  $("#back-to-grid").classList.add("hidden");
}
$("#back-to-grid").addEventListener("click", closeDetail);
$("#detail-status").addEventListener("change", (e) => detail?.setParams({ kind: detailKind, status: e.target.value, reveal }));

/* ------------------------------------------------------------------ emotional timeline */
function windowBar(m) {
  const start = Date.parse(m.valid_from || m.created_at);
  const end = Date.parse(m.valid_until || m.created_at);
  const stop = m.invalidated_at ? Date.parse(m.invalidated_at) : Math.min(Date.now(), end);
  const total = Math.max(1, end - start);
  const filled = el("i", { class: `block h-full rounded-full ${m.status === "active" ? "bg-gradient-to-r from-brand-400 to-accent" : m.status === "invalidated" ? "bg-warn/60" : "bg-ink-faint/50"}` });
  filled.style.width = `${Math.max(2, Math.min(100, ((stop - start) / total) * 100))}%`;
  return el("div", { class: "space-y-1" },
    el("div", { class: "h-1.5 rounded-full bg-surface-3 overflow-hidden", title: `${fmtTime(m.valid_from)} → ${fmtTime(m.valid_until)}` }, filled),
    el("div", { class: "flex justify-between text-[10.5px] text-ink-faint tabular-nums" }, el("span", { text: `from ${fmtTime(m.valid_from || m.created_at)}` }), el("span", { text: `until ${fmtTime(m.valid_until)}` })));
}
function emoRow(m) {
  const meta = m.meta || {};
  const polarity = meta.polarity || "neutral";
  const arrow = polarity === "negative" ? "↓" : polarity === "positive" ? "↑" : "→";
  let fate;
  if (m.status === "active") fate = el("p", { class: "text-xs text-ok", text: `Active - Elvin takes it into account for another ${remaining(m.valid_until)}.` });
  else if (m.status === "expired") fate = el("p", { class: "text-xs text-ink-muted", text: `Expired ${fmtTime(m.valid_until)} - the ${SCOPE_H} h scope ended; it no longer affects suggestions.` });
  else fate = el("p", { class: "text-xs text-warn" }, `Invalidated ${fmtTime(m.invalidated_at)}: ${m.invalidation_reason || "no reason recorded"}`,
    m.invalidated_by_chat_id ? el("span", {}, " - in ", chatLink(m.invalidated_by_chat_id, m.invalidated_by_chat_title)) : null);
  const del = el("button", { title: "Forget this feeling (asks first)", class: "btn-ghost btn-xs text-bad", type: "button", text: "Delete" });
  del.addEventListener("click", () => deleteMemory(m));
  const node = el("div", { class: "py-3 grid gap-2 md:grid-cols-[1fr_16rem] items-start animate-fade" },
    el("div", { class: "min-w-0 space-y-1" },
      el("div", { class: "flex flex-wrap items-center gap-2" },
        el("span", { class: "font-medium", text: `${arrow} ${meta.label || "feeling"}` }),
        badge("", polarity), statusBadge(m),
        meta.intensity !== undefined ? el("span", { class: "text-[11px] text-ink-faint", text: `intensity ${Math.round(meta.intensity * 100)}%` }) : null,
        el("span", { class: "text-[11px] text-ink-faint" }, timeAgo(m.created_at), m.source_chat_id ? el("span", {}, " · noticed in ", chatLink(m.source_chat_id, m.source_chat_title)) : null),
        el("span", { class: "ml-auto" }, del)),
      meta.trigger ? el("p", { class: "text-sm text-ink-muted italic break-words", text: `“${String(meta.trigger).slice(0, 240)}”` }) : null,
      fate),
    windowBar(m));
  contextMenu(node, null, () => [
    m.source_chat_id ? { label: "Open the chat it was noticed in", icon: "chat", href: `/chat/${m.source_chat_id}` } : null,
    meta.trigger ? { label: "Copy text", icon: "copy", action: () => copyText(`${meta.label || "feeling"}: ${meta.trigger}`, "Text") } : null,
    "-",
    { label: "Delete…", icon: "trash", danger: true, action: () => deleteMemory(m) },
  ], { title: meta.label || "Feeling" });
  return node;
}
const emoList = liveList({ container: $("#emo-list"), url: "/api/memory/emotions", render: emoRow, entity: "memory", limit: 10,
  empty: "No emotional states noted yet - they appear when you tell Elvin how you feel.",
  onLoaded: (page) => {
    $("#emo-active").textContent = `${page.counts.active} active`;
    $("#emo-expired").textContent = `${page.counts.expired} expired`;
    $("#emo-invalid").textContent = `${page.counts.invalidated} invalidated`;
  } });

function renderEmoChart() {
  if (typeof window.Chart !== "function") return;
  const palette = isDark() ? STATUS_COLORS.dark : STATUS_COLORS.light;
  const cs = getComputedStyle(document.documentElement);
  const text = cs.getPropertyValue("--ink-muted").trim();
  const grid = cs.getPropertyValue("--line").trim();
  const surface = cs.getPropertyValue("--s1").trim();
  const sets = ["active", "expired", "invalidated"].map((status) => ({
    label: status, data: emoPoints.filter((p) => p.status === status), backgroundColor: palette[status], borderColor: surface,
    borderWidth: 2, pointRadius: 5, pointHoverRadius: 7 }));
  if (emoChart) emoChart.destroy();
  const canvas = $("#emo-chart");
  let note = canvas.parentElement.querySelector(".chart-empty");
  if (!note) {
    note = el("div", { class: "chart-empty absolute inset-0 grid place-items-center text-sm text-ink-muted", text: "No emotional states in the last 7 days." });
    canvas.parentElement.append(note);
  }
  note.classList.toggle("hidden", emoPoints.length > 0);
  canvas.classList.toggle("invisible", emoPoints.length === 0);
  emoChart = new window.Chart(canvas, {
    type: "scatter", data: { datasets: sets },
    options: { responsive: true, maintainAspectRatio: false, animation: { duration: 200 },
      plugins: { legend: { position: "top", align: "start", labels: { color: text, usePointStyle: true, pointStyle: "circle", boxWidth: 8, boxHeight: 8 } },
        tooltip: { callbacks: { label: (ctx) => `${ctx.raw.label} (${ctx.dataset.label}) · ${new Date(ctx.raw.x).toLocaleString()}` } } },
      scales: {
        x: { type: "linear", grid: { display: false }, border: { color: grid }, ticks: { color: text, maxTicksLimit: 7, callback: (v) => new Date(v).toLocaleDateString(undefined, { weekday: "short", hour: "2-digit" }) } },
        y: { min: -1, max: 1, grid: { color: grid }, border: { display: false }, ticks: { color: text, stepSize: 0.5 } },
      } },
  });
}
async function loadEmoChart() {
  try {
    const page = await api.get(`/api/memory/emotions${qs({ hours: 168, limit: 100 })}`);
    emoPoints = page.items.filter((m) => m.meta && typeof m.meta.valence === "number")
      .map((m) => ({ x: Date.parse(m.created_at), y: m.meta.valence, label: m.meta.label || "feeling", status: m.status }));
    renderEmoChart();
  } catch { /* the list shows the error */ }
}

/* ------------------------------------------------------------------ search */
async function search(e) {
  e?.preventDefault();
  e?.stopPropagation();  // a JS-handled form: core/boot.js would disable its submit button
  const q = $("#search-q").value.trim();
  const box = $("#search-results");
  if (!q) { box.classList.add("hidden"); return; }
  box.classList.remove("hidden");
  box.replaceChildren(el("div", { class: "skeleton h-10" }));
  try {
    const r = await api.get(`/api/memory/search${qs({ q, kinds: $("#search-kind").value, active_only: $("#search-active").checked, reveal, limit: 15 })}`);
    const clear = el("button", { title: "Empty the search and show everything", class: "btn-ghost btn-xs", type: "button", text: "clear" });
    clear.addEventListener("click", () => { $("#search-q").value = ""; box.classList.add("hidden"); });
    box.replaceChildren(el("div", { class: "flex items-center text-xs text-ink-muted" }, el("span", { class: "mr-auto", text: `${r.items.length} result(s) for “${r.query}”, best first` }), clear),
      ...(r.items.length ? r.items.map((m) => el("div", { class: "rounded-xl border border-line px-3" },
        el("div", { class: "pt-2 text-[11px] text-ink-faint", text: `${m.label} · relevance ${m.score.toFixed(2)}` }), memRow(m)))
        : [el("p", { class: "text-sm text-ink-muted", text: "Nothing found." })]));
  } catch (err) { box.replaceChildren(el("div", { class: "alert alert-error", text: err.message })); }
}
$("#search-form").addEventListener("submit", search);

/* ------------------------------------------------------------------ reveal + wiring */
function setReveal(value) {
  reveal = value;
  const b = $("#reveal-toggle");
  b.setAttribute("aria-pressed", String(reveal));
  b.querySelector("span").textContent = reveal ? "Hide sensitive" : "Reveal sensitive";
  b.classList.toggle("text-warn", reveal);
  loadOverview();
  if (detail) detail.setParams({ kind: detailKind, status: $("#detail-status").value, reveal });
  if (!$("#search-results").classList.contains("hidden")) search();
}
$("#reveal-toggle").addEventListener("click", () => setReveal(!reveal));
$("#add-btn").addEventListener("click", addMemory);
$("#forget-btn").addEventListener("click", forget);

const refresh = debounce(() => { loadOverview(); loadEmoChart(); }, 400);
onSync("memory", refresh);
new MutationObserver(renderEmoChart).observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
setInterval(() => { if (document.visibilityState === "visible") { emoList.reload(); loadOverview(); } }, 120000);

loadOverview();
loadEmoChart();
const initial = new URLSearchParams(location.search).get("q");
if (initial) { $("#search-q").value = initial; search(); }

// The empty space of the page: what can be added or looked up (menus.js).
contextMenu(root, null, (node, e) => (e.target.closest("button, a, canvas, form") ? null : [
  { label: "Add a memory…", icon: "plus", action: addMemory },
  { label: "Forget everything about…", icon: "trash", danger: true, action: forget },
  { label: "Show sensitive memories", icon: "eye", checked: reveal, action: () => setReveal(!reveal) },
  "-",
  { label: "Search memories", icon: "info", action: () => { $("#search-q").scrollIntoView({ block: "center" }); $("#search-q").focus(); } },
]), { title: "Memory" });
