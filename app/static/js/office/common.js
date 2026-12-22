/*! Elvin Ace - office/common.js: shared helpers for the office editors.
    META (themes, layouts, shapes... from <script id="office-meta">), ids, colours/fonts, the office API,
    Autosaver (debounced versioned saves with optimistic concurrency + live sync across devices) and job watching. */
import { api } from "../core/api.js";
import { dialog, el, toast } from "../core/ui.js";
import { on, onSync } from "../core/realtime.js";

function readJson(id, fallback) {
  const node = document.getElementById(id);
  if (!node) return fallback;
  try { return JSON.parse(node.textContent || "null") ?? fallback; } catch { return fallback; }
}

export const META = readJson("office-meta", {});
export const PAGE = (() => { const n = document.getElementById("office-page"); return n ? { ...n.dataset } : {}; })();

export function uid(prefix = "") {
  const a = new Uint32Array(1);
  crypto.getRandomValues(a);
  return prefix + a[0].toString(16).padStart(8, "0");
}
export const clone = (o) => structuredClone(o);
export const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
export const round1 = (v) => Math.round(v * 10) / 10;

export const CLIENT_ID = (() => {
  let id = sessionStorage.getItem("elvin.office.client");
  if (!id) { id = uid("c"); sessionStorage.setItem("elvin.office.client", id); }
  return id;
})();

/* ------------------------------------------------------------------ themes, colours, fonts */
const FALLBACK_THEME = { label: "Default", bg: { color: "#ffffff" }, title: "#111827", text: "#374151", accent: ["#7c5cff", "#22d3ee", "#f472b6", "#f59e0b"], heading: "sans", body: "sans", palette: "brand" };
export const slideTheme = (name) => META.slide_themes?.[name] || META.slide_themes?.aurora || FALLBACK_THEME;
export const docTheme = (name) => META.doc_themes?.[name] || META.doc_themes?.modern || { ...FALLBACK_THEME, paper: "#ffffff" };

export function resolveColor(value, theme, fallback = null) {
  if (!value) return fallback;
  if (value.startsWith("@")) {
    const token = value.slice(1);
    if (token.startsWith("accent")) {
      const accents = theme?.accent?.length ? theme.accent : FALLBACK_THEME.accent;
      const idx = (Number(token.slice(6)) || 1) - 1;
      return accents[idx % accents.length];
    }
    if (token === "bg") return theme?.bg?.color || theme?.bg?.gradient?.[0] || theme?.paper || "#ffffff";
    return theme?.[token] || fallback;
  }
  return value;
}

export function fontCss(key, theme) {
  let k = key || "body";
  if (k === "heading" || k === "body") k = theme?.[k] || "sans";
  return (META.fonts?.[k] || META.fonts?.sans)?.css || "system-ui, sans-serif";
}

export const runsText = (runs) => (runs || []).map((r) => r.t || "").join("");
export const parasText = (paras, sep = "\n") => (paras || []).map((p) => runsText(p.runs)).join(sep);
export const palette = (name, theme) => (name === "theme" || !name ? (theme?.accent || META.palettes?.brand) : META.palettes?.[name]) || ["#7c5cff", "#22d3ee", "#f472b6", "#f59e0b", "#22c55e", "#3b82f6"];

/* ------------------------------------------------------------------ API */
export const officeApi = {
  load: (id) => api.get(`/api/office/files/${id}`),
  create: (body) => api.post("/api/office/files", body),
  rename: (id, title) => api.patch(`/api/office/files/${id}`, { title }),
  remove: (id) => api.del(`/api/office/files/${id}`),
  versions: (id, offset = 0) => api.get(`/api/office/files/${id}/versions?offset=${offset}&limit=30`),
  version: (id, no) => api.get(`/api/office/files/${id}/versions/${no}`),
  aiEdit: (id, body) => api.post(`/api/office/files/${id}/ai-edit`, body),
  aiCreate: (body) => api.post("/api/office/ai/create", body),
  background: (body) => api.post("/api/office/background", body),
  features: () => api.get("/api/office/features"),
  media: (offset = 0, q = "") => api.get(`/api/office/media?offset=${offset}&limit=40${q ? `&q=${encodeURIComponent(q)}` : ""}`),
  upload: (file) => { const fd = new FormData(); fd.append("file", file); return api.post("/api/office/media", fd); },
  importFile: (file, kind = "") => { const fd = new FormData(); fd.append("file", file); if (kind) fd.append("kind", kind); return api.post("/api/office/import", fd); },
  exportUrl: (id, fmt, extra = "") => `/api/office/files/${id}/export?format=${encodeURIComponent(fmt)}${extra}`,
};

export function download(url) {
  const a = el("a", { href: url, download: "" });
  document.body.append(a);
  a.click();
  a.remove();
}

/* ------------------------------------------------------------------ keyboard helpers */
export function keyCombo(e) {
  const parts = [];
  if (e.ctrlKey || e.metaKey) parts.push("ctrl");
  if (e.altKey) parts.push("alt");
  if (e.shiftKey) parts.push("shift");
  let k = e.key === " " ? "space" : (e.key || "").toLowerCase();
  if (k === "esc") k = "escape";
  parts.push(k);
  return parts.join("+");
}
export const isEditable = (t) => !!t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName || ""));

/* ------------------------------------------------------------------ jobs */
/** Job errors are stored as "ClassName: message" - show only the message. */
export const cleanJobError = (msg) => String(msg || "").replace(/^[A-Za-z_][\w.]*(Error|Rejected|Unavailable|Refused|Conflict|NotFound|Exception): /, "");

/** Resolve when a queued job finishes: { status, result, error }. Live via Socket.IO, polling as a fallback. */
export function watchJob(jobId, { onProgress = null, onStep = null } = {}) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (r) => {
      if (done) return;
      done = true;
      offs.forEach((f) => f());
      clearInterval(poll);
      resolve(r);
    };
    const offs = [
      on("job.done", (j) => { if (j.job_id === jobId) finish({ status: j.status, result: j.result || {}, error: j.error || "" }); }),
      on("job.progress", (j) => { if (j.job_id === jobId) onProgress?.(j.progress, j.message); }),
      on("terminal", (l) => { if (l.job_id === jobId && ["step", "warn", "error", "ok"].includes(l.level)) onStep?.(l.message, l.level); }),
    ];
    const poll = setInterval(async () => {
      try {
        const j = await api.get(`/api/jobs/${jobId}`);
        if (["succeeded", "failed", "cancelled", "dead"].includes(j.status)) finish({ status: j.status, result: j.result || {}, error: j.error || "" });
      } catch { /* offline: keep waiting */ }
    }, 4000);
  });
}

/* ------------------------------------------------------------------ autosave + live sync */
const STATUS_TEXT = { saved: "Saved", saving: "Saving…", dirty: "Unsaved changes", offline: "Offline - retrying", error: "Not saved", conflict: "Conflict", locked: "AI is editing…", deleted: "Deleted" };

/**
 * Debounced, versioned saves. Each save is a full snapshot sent with the version it is based on; the server refuses
 * stale versions (409) and the user decides. Remote saves (other devices, the AI) reload the editor when it has no
 * unsaved changes. new Autosaver({ fileId, kind, version, getContent, onRemote, onStatus })
 */
export class Autosaver {
  constructor({ fileId, kind, version, getContent, onRemote, onStatus = () => {}, delay = 2200, maxWait = 15000 }) {
    Object.assign(this, { fileId: Number(fileId), kind, version: Number(version) || 0, getContent, onRemote, onStatus, delay, maxWait });
    this.changes = 0;
    this.saved = 0;
    this.timer = null;
    this.firstDirty = 0;
    this.inflight = null;
    this.again = false;
    this.locked = false;
    this.retryMs = 2000;
    this.lastSaved = Date.now();
    this.unsub = onSync("office", (msg) => this.handleSync(msg));
    this.beforeUnload = (e) => { if (this.dirty && !window.__elvinForceReload) { e.preventDefault(); e.returnValue = ""; this.saveNow(); } };
    window.addEventListener("beforeunload", this.beforeUnload);
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden" && this.dirty) this.saveNow(); });
    window.addEventListener("online", () => { if (this.dirty) this.schedule(300); });
  }

  get dirty() { return this.changes !== this.saved; }

  status(state, extra = {}) {
    this.state = state;
    this.onStatus({ state, text: STATUS_TEXT[state] || state, version: this.version, at: this.lastSaved, ...extra });
  }

  markDirty() {
    this.changes += 1;
    if (!this.firstDirty) this.firstDirty = Date.now();
    if (!this.locked) this.status("dirty");
    this.schedule();
  }

  schedule(ms = this.delay) {
    if (this.locked) return;
    clearTimeout(this.timer);
    const overdue = this.firstDirty && Date.now() - this.firstDirty > this.maxWait;
    this.timer = setTimeout(() => this.saveNow(), overdue ? 0 : ms);
  }

  /** Save now. Resolves true when the content is stored (or nothing changed). */
  async saveNow({ note = "autosave", force = false } = {}) {
    if (this.locked && !force) return false;
    if (this.inflight) { this.again = true; return this.inflight; }
    if (!this.dirty && !force && note === "autosave") return true;
    clearTimeout(this.timer);
    const target = this.changes;
    let content;
    try { content = this.getContent(); } catch (e) { this.status("error", { message: e.message }); return false; }
    this.status("saving");
    this.inflight = (async () => {
      try {
        const res = await api.put(`/api/office/files/${this.fileId}`, { content, base_version: this.version, client: CLIENT_ID, note, force, done: true });
        this.version = res.version;
        this.saved = target;
        this.firstDirty = this.dirty ? Date.now() : 0;
        this.lastSaved = Date.now();
        this.retryMs = 2000;
        this.status(this.dirty ? "dirty" : "saved", { result: res });
        return true;
      } catch (e) {
        if (e.status === 409) { this.inflight = null; await this.conflict(e.body?.version); return false; }
        if (e.status === 422 || e.status === 413 || e.status === 400) {
          this.status("error", { message: e.message });
          toast(e.message, { level: "error", title: "Not saved" });
          return false;
        }
        if (e.status === 401 || e.status === 403 || e.status === 404) { this.status("error", { message: e.message }); return false; }
        this.status("offline", { message: e.message });
        clearTimeout(this.timer);
        this.timer = setTimeout(() => this.saveNow(), this.retryMs);
        this.retryMs = Math.min(30000, this.retryMs * 2);
        return false;
      } finally {
        this.inflight = null;
        if (this.again) { this.again = false; if (this.dirty) this.schedule(300); }
      }
    })();
    return this.inflight;
  }

  async conflict(remoteVersion) {
    this.status("conflict", { version: remoteVersion });
    if (this.conflictOpen) return;
    this.conflictOpen = true;
    const choice = await dialog({
      title: "Changed on another device", tone: "warn", dismissable: false,
      message: `A newer version (v${remoteVersion ?? "?"}) was saved on another device or by the AI while you had unsaved changes here.\n\n`
        + "Load it (your unsaved changes here are discarded), keep yours (it becomes the newest version - the other one stays in the version history), or save yours as a separate copy.",
      actions: [{ label: "Save mine as a copy", value: "copy", kind: "ghost" }, { label: "Load latest", value: "load" }, { label: "Keep mine", value: "keep", kind: "primary" }],
    });
    this.conflictOpen = false;
    try {
      if (choice === "keep") {
        await this.saveNow({ note: "kept over a newer version", force: true });
      } else if (choice === "copy") {
        const content = this.getContent();
        content.title = `${content.title || "Untitled"} (my copy)`;
        const f = await api.post("/api/office/files", { kind: this.kind, title: content.title, content });
        toast("Your version was saved as a copy.", { level: "success", action: { label: "Open copy", run: () => { location.href = f.url; } } });
        await this.reload();
      } else {
        await this.reload();
      }
    } catch (e) {
      toast(e.message, { level: "error", title: "Could not resolve the conflict" });
    }
  }

  async reload(info = null) {
    const data = await api.get(`/api/office/files/${this.fileId}`);
    this.version = data.version;
    this.saved = this.changes;
    this.firstDirty = 0;
    this.lastSaved = Date.now();
    await this.onRemote?.(data.content, data.version, info || {});
    this.status("saved");
    return data;
  }

  handleSync(msg) {
    if (Number(msg.id) !== this.fileId) return;
    const d = msg.data || {};
    if (msg.action === "delete") {
      this.locked = true;
      this.status("deleted");
      dialog({ title: "File moved to the recycle bin", message: "This file was deleted on another device. You can restore it from the Files page.", tone: "warn", dismissable: false,
        actions: [{ label: "Back to Office", value: true, kind: "primary" }] }).then(() => { location.href = "/office"; });
      return;
    }
    if (d.client && d.client === CLIENT_ID) return;
    if (!d.version || Number(d.version) <= this.version) return;
    if (this.locked && d.author === "ai") { this.reload(d).catch(() => {}); return; }
    if (this.dirty || this.inflight) { this.conflict(d.version); return; }
    this.reload(d).then(() => toast(`Updated from ${d.author === "ai" ? "the AI" : "another device"} (v${d.version}).`, { level: "info" })).catch(() => {});
  }

  /** While the AI edits the file the editor is read-only and autosave pauses. */
  lock(on = true) {
    this.locked = on;
    if (on) { clearTimeout(this.timer); this.status("locked"); } else this.status(this.dirty ? "dirty" : "saved");
  }

  destroy() {
    this.unsub?.();
    clearTimeout(this.timer);
    window.removeEventListener("beforeunload", this.beforeUnload);
  }
}

/** Small "Saved · v12" pill updater. */
export function bindStatus(node) {
  return (s) => {
    if (!node) return;
    node.dataset.state = s.state;
    node.textContent = s.state === "saved" ? `Saved · v${s.version}` : s.text;
    node.title = s.message || (s.state === "saved" ? `Version ${s.version} - every save is kept in the version history` : s.text);
  };
}

/* ------------------------------------------------------------------ shared dialogs */
const ago = (iso) => {
  const s = Math.round((Date.now() - Date.parse(iso)) / 1000);
  if (!Number.isFinite(s)) return "";
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return new Date(iso).toLocaleString();
};

/** Version history: every save is a timestamped version. Restoring loads that version as new content
    (undoable, saved as the newest version - history is never rewritten). onRestore(content, versionNo). */
export async function versionsDialog(saver, { onRestore }) {
  const list = el("div", { class: "o-versions" }, el("div", { class: "skeleton h-12" }), el("div", { class: "skeleton h-12" }));
  const more = el("button", { title: "Show versions saved earlier", type: "button", class: "btn btn-sm hidden", text: "Older versions" });
  let offset = 0;
  let chosen = null;
  async function load(reset) {
    const page = await officeApi.versions(saver.fileId, reset ? 0 : offset);
    if (reset) list.replaceChildren();
    for (const v of page.items) {
      const restore = el("button", { title: "Put this version back. The current one stays in the list", type: "button", class: "btn btn-xs", text: v.version === saver.version ? "Current" : "Restore" });
      restore.disabled = v.version === saver.version || !v.has_content;
      restore.addEventListener("click", () => { chosen = v.version; close(); });
      list.append(el("div", { class: "o-version" },
        el("div", { class: "o-version-meta" },
          el("b", { text: `v${v.version}` }), ` · ${ago(v.created_at)} · ${v.author}`,
          el("div", { class: "text-[11px] truncate", text: v.note || "" })),
        restore));
    }
    offset = page.next_offset ?? offset;
    more.classList.toggle("hidden", page.next_offset === null || page.next_offset === undefined);
  }
  more.addEventListener("click", () => load(false));
  let close = () => {};
  const body = el("div", { class: "space-y-3" },
    el("p", { class: "text-xs", text: "Every save is kept as a timestamped version (the newest 50). Restoring loads the old content into the editor and saves it as a new version - nothing is ever overwritten." }),
    list, more);
  const shown = dialog({ title: "Version history", body, wide: false, actions: [{ label: "Close", value: null, kind: "ghost" }] });
  close = () => shown.close(null);
  load(true).catch((e) => list.replaceChildren(el("div", { class: "alert alert-error", text: e.message })));
  await shown;
  if (chosen === null) return;
  try {
    const data = await officeApi.version(saver.fileId, chosen);
    await onRestore(data.content, chosen);
    await saver.saveNow({ note: `Restored version ${chosen}`, force: false });
    toast(`Version ${chosen} restored - saved as v${saver.version}.`, { level: "success" });
  } catch (e) {
    toast(e.message, { level: "error", title: "Could not restore" });
  }
}

/** Live "AI is working" pill shown over an editor while a job runs. Returns { set(text), close() }. */
export function progressPill(container, text = "Working…") {
  const label = el("span", { text });
  const node = el("div", { class: "o-ai-progress", role: "status" }, el("i", { class: "o-spinner" }), label);
  container.append(node);
  return { set: (t) => { label.textContent = t; }, close: () => node.remove() };
}

const AI_EXAMPLES = {
  doc: ["Make the tone more formal", "Add a conclusion section", "Summarise each section in one bullet list", "Fix grammar and spelling"],
  sheet: ["Add a Total row with SUM formulas", "Add a column with the growth % between Q1 and Q2", "Sort by revenue, highest first", "Create a bar chart of the data"],
  slides: ["Add a slide with three key takeaways", "Shorten every bullet to under 8 words", "Write speaker notes for every slide", "Switch to the Ocean theme"],
};

/** Ask the AI to edit the open file (all-or-nothing edit batch). Shows progress; the editor reloads when done. */
export async function aiEditDialog(saver, { kind, container }) {
  const examples = el("div", { class: "o-chipbar" });
  const input = el("textarea", { title: "Say what the AI should change. It shows the result before it is saved", class: "input", rows: "4", maxlength: "2000", placeholder: "Describe the change, e.g. “add a summary table” …", "aria-label": "Instruction" });
  for (const ex of AI_EXAMPLES[kind] || []) {
    const chip = el("button", { title: "Use this example", type: "button", class: "o-chip", text: ex });
    chip.addEventListener("click", () => { input.value = ex; input.focus(); });
    examples.append(chip);
  }
  const body = el("div", { class: "space-y-3" },
    el("p", { class: "text-xs", text: "The AI reads an outline of this file and returns a list of edits. They are applied all-or-nothing: if any edit is invalid, nothing changes. The previous version stays in the history." }),
    examples, input,
    el("p", { class: "o-disclaimer", text: "AI-generated content may be inaccurate - review the result." }));
  setTimeout(() => input.focus(), 60);
  const ok = await dialog({ title: "Edit with AI", body, wide: true, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Apply with AI", value: true, kind: "primary" }] });
  const instruction = input.value.trim();
  if (ok !== true || instruction.length < 2) return null;
  const pill = progressPill(container || document.body, "Asking the AI…");
  try {
    const result = await runAiEdit({ saver, instruction, onStep: (m) => pill.set(m) });
    toast(result?.summary || "The AI edit was applied.", { level: "success", title: "AI edit applied" });
    return result;
  } catch (e) {
    toast(e.message, { level: "error", title: "AI edit not applied", timeout: 9000 });
    return null;
  } finally {
    pill.close();
  }
}

/** Ask the AI to edit the open file; resolves when the job is done (the Autosaver reloads via sync). */
export async function runAiEdit({ saver, instruction, onStep }) {
  if (saver.dirty) await saver.saveNow({ note: "saved before AI edit" });
  const { job_id: jobId } = await officeApi.aiEdit(saver.fileId, { instruction, base_version: saver.version });
  saver.lock(true);
  try {
    const res = await watchJob(jobId, { onStep });
    if (res.status === "succeeded" && res.result?.ok !== false) {
      await saver.reload({ author: "ai" });
      return res.result;
    }
    throw new Error(cleanJobError(res.result?.error || res.error) || "The AI edit failed - nothing was changed.");
  } finally {
    saver.lock(false);
  }
}
