/*! Elvin Ace - code-editor.js: project editor on CodeMirror 5.65.21 (vendored, MIT - static/vendor/codemirror).
    File tree, syntax highlighting, line numbers, search/replace (Ctrl+F, Ctrl+G, Shift+Ctrl+F), light/dark theme
    (follows the app), ghost-text completions from Qwen3-Coder (Tab accepts, Esc dismisses), Ctrl+S save (atomic,
    versioned, conflict-checked), Ctrl+Enter run, image previews, HTML preview (network-blocked Chromium), sandbox
    runs with live output and a run history, safe uploads: files / .zip (unpacked with zip-slip and zip-bomb
    protection) and whole folders (folder picker or drag & drop: every path checked first, every file scanned by
    ClamAV, written all-or-nothing). No CDNs, no eval, no inline styles. */
import { api, ApiError, newKey } from "../core/api.js";
import { $, confirmDialog, debounce, el, fmtBytes, promptDialog, toast, smooth } from "../core/ui.js";
import { on, onSync } from "../core/realtime.js";
import { askPassword, fmtMs, integrityBanner, page, runHistory, statusBadge, toastError } from "./code-common.js";

const P = page();
const CM = window.CodeMirror;
const host = $("#editor-host");
const state = { path: null, sha: null, lang: "text", dirty: false, folder: "", ghost: "", ghostPos: null,
  ghostMark: null, req: null, saving: false, savedShas: new Set(), edits: 0,
  expanded: new Set(JSON.parse(sessionStorage.getItem(`code-tree-${P.projectId}`) || "[]")), runId: null };

/** Server language -> CodeMirror mode / MIME type (modes are loaded by editor.html). */
const MODES = { python: "python", javascript: "javascript", typescript: "text/typescript", json: "application/json",
  html: "htmlmixed", css: "css", scss: "text/x-scss", less: "text/x-less", markdown: "markdown", toml: "toml",
  yaml: "yaml", shell: "shell", powershell: "powershell", sql: "text/x-sql", go: "go", rust: "rust",
  java: "text/x-java", c: "text/x-csrc", cpp: "text/x-c++src", csharp: "text/x-csharp", kotlin: "text/x-kotlin",
  ruby: "ruby", php: "application/x-httpd-php", xml: "xml", dockerfile: "dockerfile", text: null };

/* ------------------------------------------------------------------ the editor */
const cm = CM(host, {
  value: "", mode: null, theme: "elvin", lineNumbers: true, indentUnit: 4, tabSize: 4, indentWithTabs: false,
  matchBrackets: true, autoCloseBrackets: true, styleActiveLine: true, readOnly: "nocursor", spellcheck: false,
  autocorrect: false, autocapitalize: false, screenReaderLabel: "File content", viewportMargin: 20,
  extraKeys: {
    "Ctrl-S": () => save(), "Cmd-S": () => save(),
    "Ctrl-Enter": () => runNow(), "Cmd-Enter": () => runNow(),
    Tab: (c) => acceptGhostOrIndent(c), "Shift-Tab": "indentLess",
    Esc: () => { if (!state.ghost) return CM.Pass; clearGhost(); return undefined; },
    "Ctrl-F": "findPersistent", "Cmd-F": "findPersistent",
    "Ctrl-/": "toggleComment", "Cmd-/": "toggleComment",
  },
});

function acceptGhostOrIndent(c) {
  if (state.ghost && state.ghostPos && samePos(c.getCursor(), state.ghostPos)) {
    const text = state.ghost;
    clearGhost();
    c.replaceRange(text, c.getCursor(), null, "+ghost");
    return;
  }
  if (c.somethingSelected()) c.execCommand("indentMore");
  else c.execCommand("insertSoftTab");
}

const samePos = (a, b) => a && b && a.line === b.line && a.ch === b.ch;

function setDirty(d) {
  state.dirty = d;
  $("#file-dirty").classList.toggle("hidden", !d);
}

cm.on("change", (_c, change) => {
  state.edits += 1; // every change - typing merged into one undo step included
  if (change.origin === "setValue") return;
  if (change.origin !== "+ghost") clearGhost();
  setDirty(!cm.isClean());
  requestGhost();
});
cm.on("cursorActivity", () => { if (state.ghost && !samePos(cm.getCursor(), state.ghostPos)) clearGhost(); });

/* ------------------------------------------------------------------ ghost text (Qwen3-Coder) */
function clearGhost() {
  state.ghostMark?.clear();
  state.ghostMark = null;
  state.ghost = "";
  state.ghostPos = null;
  $("#ghost-state").textContent = "";
}

function showGhost(text, pos) {
  clearGhost();
  if (!text) return;
  const widget = el("span", { class: "ce-ghost", text, "aria-hidden": "true" });
  state.ghostMark = cm.setBookmark(pos, { widget, insertLeft: true });
  state.ghost = text;
  state.ghostPos = pos;
  $("#ghost-state").textContent = "Tab to accept · Esc to dismiss";
}

const requestGhost = debounce(async () => {
  if (!state.path || cm.getOption("readOnly") || cm.somethingSelected()) return;
  const cur = cm.getCursor();
  const nextChar = cm.getLine(cur.line).slice(cur.ch, cur.ch + 1);
  if (nextChar && !/[\s)\]}'"`;,]/.test(nextChar)) return; // only at the end of a token
  const index = cm.indexFromPos(cur);
  const edits = state.edits;
  const prefix = cm.getRange(cm.posFromIndex(Math.max(0, index - 6000)), cur);
  const suffix = cm.getRange(cur, cm.posFromIndex(index + 2000));
  state.req?.abort();
  const ctrl = new AbortController();
  state.req = ctrl;
  $("#ghost-state").textContent = "Qwen is thinking…";
  try {
    const res = await api.post(`/api/code/projects/${P.projectId}/complete`, { path: state.path, prefix, suffix }, { signal: ctrl.signal });
    if (ctrl.signal.aborted || state.edits !== edits || !samePos(cm.getCursor(), cur)) return;
    if (res.completion) showGhost(res.completion, cur);
    else $("#ghost-state").textContent = "";
  } catch (e) {
    if (e.name !== "AbortError") $("#ghost-state").textContent = e.status === 429 ? "autocomplete paused (rate limit)" : "";
  }
}, 550);

/* ------------------------------------------------------------------ files */
function enableFileButtons(onFile, editable = false) {
  ["#btn-rename", "#btn-delete"].forEach((s) => { $(s).disabled = !onFile; });
  $("#btn-search").disabled = !editable;
}

function showEditor(show) {
  host.classList.toggle("hidden", !show);
  $("#viewer").classList.toggle("hidden", show);
  if (show) cm.refresh();
}

function showRunHint(run) {
  const hint = $("#run-local");
  if (run?.local) {
    hint.textContent = `On this computer (${run.os}, ${run.shell}): ${run.local}`;
    hint.classList.remove("hidden");
  } else hint.classList.add("hidden");
}

function lineSeparatorOf(text) {
  // keep Windows line endings when the whole file uses them (no lone "\n"); mixed files are normalised to "\n"
  return text.includes("\r\n") && !/(^|[^\r])\n/.test(text) ? "\r\n" : null;
}

async function openFile(path, { force = false } = {}) {
  if (state.dirty && !force && path !== state.path) {
    if (!(await confirmDialog("Discard unsaved changes?", `${state.path} has unsaved changes.`, { okLabel: "Discard", danger: true }))) return;
  }
  try {
    const f = await api.get(`/api/code/projects/${P.projectId}/file?path=${encodeURIComponent(path)}`);
    state.path = f.path;
    state.folder = f.path.includes("/") ? f.path.slice(0, f.path.lastIndexOf("/")) : "";
    $("#file-path").textContent = f.path;
    $("#btn-preview").disabled = !/\.html?$/i.test(f.path);
    clearGhost();
    if (f.kind === "text") {
      state.sha = f.sha;
      state.lang = f.language || "text";
      cm.setOption("lineSeparator", lineSeparatorOf(f.content));
      cm.setOption("mode", MODES[state.lang] ?? null);
      cm.setOption("readOnly", false);
      cm.setValue(f.content);
      cm.clearHistory();
      cm.markClean();
      setDirty(false);
      enableFileButtons(true, true);
      $("#btn-save").disabled = false;
      showEditor(true);
      cm.scrollTo(0, 0);
      cm.setCursor(0, 0);
      cm.focus();
      const cmd = f.run?.sandbox || "";
      if (cmd && (!$("#run-command").value || $("#run-command").dataset.auto === "1")) {
        $("#run-command").value = cmd;
        $("#run-command").dataset.auto = "1";
      }
      showRunHint(f.run);
    } else {
      state.sha = null;
      cm.setOption("readOnly", "nocursor");
      cm.setValue("");
      cm.markClean();
      $("#btn-save").disabled = true;
      enableFileButtons(true, false);
      setDirty(false);
      showRunHint(null);
      const viewer = $("#viewer");
      if (f.kind === "image") viewer.replaceChildren(el("img", { src: f.url, alt: f.path, class: "max-h-[60vh] max-w-full rounded-xl border border-line bg-[repeating-conic-gradient(#8882_0_25%,transparent_0_50%)] bg-[length:16px_16px]" }),
        el("div", { class: "mt-2 text-xs text-ink-faint", text: `${f.path} · ${fmtBytes(f.size)}` }));
      else viewer.replaceChildren(el("div", { class: "empty", text: f.kind === "too_big" ? `This file is too large for the editor (${fmtBytes(f.size)}).` : `Binary file (${fmtBytes(f.size)}) - not shown.` }));
      showEditor(false);
    }
    markActive();
  } catch (e) { toastError(e, "Could not open the file"); }
}

function closeFile(message = "Pick a file on the left - or create one, or drop a folder to upload it.") {
  state.path = null;
  state.sha = null;
  cm.setOption("readOnly", "nocursor");
  cm.setValue("");
  cm.markClean();
  clearGhost();
  setDirty(false);
  $("#file-path").textContent = "No file open";
  $("#btn-save").disabled = true;
  $("#btn-preview").disabled = true;
  enableFileButtons(false);
  showRunHint(null);
  $("#viewer").replaceChildren(el("div", { class: "empty", text: message }));
  showEditor(false);
  markActive();
}

async function save() {
  if (!state.path || cm.getOption("readOnly")) return;
  const btn = $("#btn-save");
  btn.disabled = true;
  state.saving = true;
  const content = cm.getValue();
  const edits = state.edits;
  const done = (res, message) => {
    state.sha = res.sha;
    state.savedShas.add(res.sha);
    if (state.edits === edits) { cm.markClean(); setDirty(false); } // typed while saving: stays unsaved
    toast(message, { level: "success", timeout: 2200 });
  };
  try {
    const res = await api.put(`/api/code/projects/${P.projectId}/file`, { path: state.path, content, base_sha: state.sha });
    done(res, `Saved ${state.path}${res.version_no ? ` · v${res.version_no}` : ""}`);
  } catch (e) {
    if (e.status === 409) {
      const overwrite = await confirmDialog("The file changed elsewhere", `${e.message}\n\nOverwrite it with your version? (the other version stays in History)`, { okLabel: "Overwrite", danger: true });
      if (overwrite) {
        try {
          done(await api.put(`/api/code/projects/${P.projectId}/file`, { path: state.path, content, base_sha: null, create: true }), "Saved (overwritten)");
        } catch (err) { toastError(err); }
      }
    } else toastError(e, "Not saved");
  } finally { btn.disabled = false; state.saving = false; }
}
$("#btn-save").addEventListener("click", save);
$("#btn-search").addEventListener("click", () => { cm.focus(); cm.execCommand("findPersistent"); });

/* ------------------------------------------------------------------ tree */
function persistExpanded() { sessionStorage.setItem(`code-tree-${P.projectId}`, JSON.stringify([...state.expanded])); }

function treeNodes(items, depth) {
  const frag = [];
  for (const it of items) {
    const row = el("button", { type: "button", class: "tree-row", role: "treeitem", dataset: { path: it.path, type: it.type } });
    row.style.paddingLeft = `${0.4 + depth * 0.85}rem`;
    if (it.type === "dir") {
      const open = state.expanded.has(it.path);
      row.setAttribute("aria-expanded", String(open));
      row.append(el("span", { class: "w-3 text-ink-faint", text: it.skipped ? "·" : open ? "▾" : "▸" }), el("span", { class: "truncate", text: `${it.name}/` }));
      if (it.skipped) { row.disabled = true; row.title = "not shown (dependencies / caches)"; row.classList.add("opacity-50"); }
      row.addEventListener("click", () => {
        state.folder = it.path;
        if (state.expanded.has(it.path)) state.expanded.delete(it.path); else state.expanded.add(it.path);
        persistExpanded();
        loadTree();
      });
      frag.push(row);
      if (open && it.children) frag.push(...treeNodes(it.children, depth + 1));
    } else {
      row.append(el("span", { class: "w-3" }), el("span", { class: "truncate", text: it.name }), el("span", { class: "ml-auto text-[10.5px] text-ink-faint", text: fmtBytes(it.size) }));
      row.addEventListener("click", () => openFile(it.path));
      frag.push(row);
    }
  }
  return frag;
}

function markActive() {
  document.querySelectorAll("#tree .tree-row").forEach((r) => r.classList.toggle("is-active", r.dataset.path === state.path));
}

async function loadTree() {
  try {
    const { tree } = await api.get(`/api/code/projects/${P.projectId}/tree`);
    const box = $("#tree");
    box.replaceChildren(...(tree.length ? treeNodes(tree, 0) : [el("div", { class: "empty py-8 text-sm", text: "Empty project - create a file, upload files or a .zip, or drop a folder here." })]));
    markActive();
  } catch (e) { toastError(e); }
}
const reloadTree = debounce(loadTree, 300);

$("#tree-refresh").addEventListener("click", loadTree);
$("#tree-new-file").addEventListener("click", async () => {
  const name = await promptDialog("New file", { label: "Path inside the project", value: state.folder ? `${state.folder}/` : "", placeholder: "src/app.py", okLabel: "Create" });
  if (!name) return;
  try { const r = await api.post(`/api/code/projects/${P.projectId}/files`, { path: name, kind: "file" }); await loadTree(); openFile(r.path, { force: true }); } catch (e) { toastError(e); }
});
$("#tree-new-folder").addEventListener("click", async () => {
  const name = await promptDialog("New folder", { label: "Folder path", value: state.folder ? `${state.folder}/` : "", okLabel: "Create" });
  if (!name) return;
  try { const r = await api.post(`/api/code/projects/${P.projectId}/files`, { path: name, kind: "folder" }); state.expanded.add(r.path); persistExpanded(); loadTree(); } catch (e) { toastError(e); }
});

/* ------------------------------------------------------------------ uploads: files / .zip */
async function uploadFiles(files) {
  if (!files.length) return;
  const fd = new FormData();
  files.forEach((f) => fd.append("files", f, f.name));
  fd.append("dest", state.folder || "");
  toast(`Uploading ${files.length} file(s) - every file is scanned by ClamAV…`, { level: "info" });
  try {
    await api.post(`/api/code/projects/${P.projectId}/upload`, fd);
    toast("Uploaded and saved as a version.", { level: "success" });
    loadTree();
  } catch (err) { toastError(err, "Upload refused"); }
}
$("#tree-upload").addEventListener("click", () => $("#upload-input").click());
$("#upload-input").addEventListener("change", (e) => {
  const files = [...(e.target.files || [])];
  e.target.value = "";
  uploadFiles(files);
});

/* ------------------------------------------------------------------ uploads: whole folders */
const SKIP_DIRS = new Set([".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".next", ".cache", ".parcel-cache", ".gradle", ".eggs"]);
const JUNK = new Set([".ds_store", "thumbs.db", "desktop.ini", "__macosx"]);
const MAX_LISTED = 20000;
const upload = { id: null, xhr: null, cancelled: false };

function skipPath(path) {
  const parts = path.split("/");
  return parts.some((p, i) => p.toLowerCase() === ".git" || JUNK.has(p.toLowerCase()) || (i < parts.length - 1 && SKIP_DIRS.has(p)));
}

function progress(text, share) {
  $("#upload-progress").classList.remove("hidden");
  $("#upload-progress-text").textContent = text;
  $("#upload-progress-bar").style.width = `${Math.round(Math.max(0, Math.min(1, share)) * 100)}%`;
}
function hideProgress() { $("#upload-progress").classList.add("hidden"); }

function detail(body, status) {
  if (Array.isArray(body?.detail)) return body.detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
  return body?.detail || body?.error || `HTTP ${status}`;
}

/** POST a batch with upload progress (fetch cannot report it): CSRF + idempotency headers like api.js. */
function xhrPost(url, formData, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    upload.xhr = xhr;
    xhr.open("POST", url);
    xhr.setRequestHeader(api.csrfHeader(), api.csrf());
    xhr.setRequestHeader("X-Idempotency-Key", newKey());
    xhr.setRequestHeader("Accept", "application/json");
    xhr.upload.addEventListener("progress", (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); });
    xhr.addEventListener("load", () => {
      let body = null;
      try { body = JSON.parse(xhr.responseText || "null"); } catch { body = { detail: (xhr.responseText || "").slice(0, 300) }; }
      if (xhr.status >= 200 && xhr.status < 300) resolve(body);
      else reject(new ApiError(xhr.status, detail(body, xhr.status), body));
    });
    xhr.addEventListener("error", () => reject(new Error("the connection was interrupted")));
    xhr.addEventListener("abort", () => reject(new Error("cancelled")));
    xhr.send(formData);
  });
}

function* batches(entries, maxFiles, maxBytes) {
  let batch = [];
  let bytes = 0;
  for (const e of entries) {
    if (batch.length && (batch.length >= maxFiles || bytes + e.file.size > maxBytes)) { yield batch; batch = []; bytes = 0; }
    batch.push(e);
    bytes += e.file.size;
  }
  if (batch.length) yield batch;
}

async function uploadFolder(entries) {
  if (upload.id) { toast("An upload is already running.", { level: "info" }); return; }
  const wanted = entries.filter((e) => !skipPath(e.path));
  const skipped = entries.length - wanted.length;
  if (!wanted.length) { toast(skipped ? `Nothing to upload - ${skipped} file(s) in .git, dependency folders or OS junk are skipped.` : "The folder is empty.", { level: "info" }); return; }
  const dest = state.folder || "";
  progress(`Checking ${wanted.length} path(s)…`, 0);
  let plan;
  try {
    plan = await api.post(`/api/code/projects/${P.projectId}/uploads`, { dest, files: wanted.map((e) => ({ path: e.path, size: e.file.size })) });
  } catch (err) { hideProgress(); toastError(err, "Upload refused - nothing was uploaded"); return; }
  upload.id = plan.upload_id;
  upload.cancelled = false;
  const byPath = new Map(wanted.map((e) => [e.path, e]));
  const todo = plan.files.map((f) => byPath.get(f.path)).filter(Boolean);
  const total = todo.reduce((n, e) => n + e.file.size, 0) || 1;
  let doneFiles = 0;
  let doneBytes = 0;
  const label = () => `Uploading · ClamAV scans every file: ${doneFiles}/${todo.length} files · ${fmtBytes(doneBytes)} of ${fmtBytes(total)}`;
  try {
    for (const batch of batches(todo, plan.batch_files, plan.batch_bytes)) {
      if (upload.cancelled) throw new Error("cancelled");
      const fd = new FormData();
      const size = batch.reduce((n, e) => n + e.file.size, 0);
      batch.forEach((e) => { fd.append("files", e.file, e.file.name); fd.append("paths", e.path); });
      progress(label(), doneBytes / total);
      await xhrPost(`/api/code/projects/${P.projectId}/uploads/${plan.upload_id}/files`, fd,
        (share) => progress(label(), (doneBytes + share * size) / total));
      doneFiles += batch.length;
      doneBytes += size;
    }
    progress(`Saving ${todo.length} file(s) into the project (write-ahead journal, all-or-nothing)…`, 1);
    const res = await api.post(`/api/code/projects/${P.projectId}/uploads/${plan.upload_id}/commit`, {});
    const notSent = skipped + (plan.skipped_count || 0);
    toast(`Uploaded ${res.files} file(s)${res.replaced ? ` (${res.replaced} replaced)` : ""}${res.version_no ? ` · v${res.version_no}` : ""}${notSent ? ` · ${notSent} skipped (.git, dependencies, junk)` : ""}.`, { level: "success" });
    if (dest) state.expanded.add(dest);
    loadTree();
  } catch (err) {
    if (upload.cancelled) toast("Upload cancelled - nothing was saved.", { level: "info" });
    else toastError(err, "Upload stopped - nothing was saved");
    api.del(`/api/code/projects/${P.projectId}/uploads/${plan.upload_id}`).catch(() => {});
  } finally {
    hideProgress();
    upload.id = null;
    upload.xhr = null;
  }
}

$("#upload-cancel").addEventListener("click", () => { upload.cancelled = true; upload.xhr?.abort(); });
$("#tree-upload-folder").addEventListener("click", () => $("#upload-folder-input").click());
$("#upload-folder-input").addEventListener("change", (e) => {
  const files = [...(e.target.files || [])];
  e.target.value = "";
  uploadFolder(files.map((f) => ({ file: f, path: f.webkitRelativePath || f.name })));
});

/** Files of dropped folders (FileSystemEntry API), skipping .git / dependency folders while walking. */
async function walkEntries(roots) {
  const out = [];
  const readAll = (reader) => new Promise((resolve, reject) => reader.readEntries(resolve, reject));
  const fileOf = (entry) => new Promise((resolve, reject) => entry.file(resolve, reject));
  async function walk(entry, prefix) {
    if (out.length > MAX_LISTED) throw new Error(`the folder has more than ${MAX_LISTED} files`);
    if (entry.isFile) { out.push({ file: await fileOf(entry), path: `${prefix}${entry.name}` }); return; }
    if (!entry.isDirectory || SKIP_DIRS.has(entry.name) || JUNK.has(entry.name.toLowerCase())) return;
    const reader = entry.createReader();
    for (let batch = await readAll(reader); batch.length; batch = await readAll(reader)) {
      for (const child of batch) await walk(child, `${prefix}${entry.name}/`);
    }
  }
  for (const root of roots) await walk(root, "");
  return out;
}

const pane = $("#tree-pane");
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
pane.addEventListener("dragover", (e) => { if (!hasFiles(e)) return; e.preventDefault(); e.dataTransfer.dropEffect = "copy"; pane.classList.add("drop-target"); });
pane.addEventListener("dragleave", (e) => { if (!pane.contains(e.relatedTarget)) pane.classList.remove("drop-target"); });
pane.addEventListener("drop", async (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  pane.classList.remove("drop-target");
  // the entries must be taken synchronously: the drag data is gone after the first await
  const roots = [...(e.dataTransfer.items || [])].filter((i) => i.kind === "file").map((i) => i.webkitGetAsEntry?.()).filter(Boolean);
  const plain = [...(e.dataTransfer.files || [])];
  if (!roots.some((r) => r.isDirectory)) { uploadFiles(plain); return; } // single files / .zip: the normal upload
  try {
    progress("Reading the dropped folder…", 0);
    const entries = await walkEntries(roots);
    hideProgress();
    uploadFolder(entries);
  } catch (err) { hideProgress(); toastError(err, "Could not read the dropped folder"); }
});

/* ------------------------------------------------------------------ rename / delete / preview */
$("#btn-rename").addEventListener("click", async () => {
  if (!state.path) return;
  const target = await promptDialog("Rename / move", { label: "New path", value: state.path, okLabel: "Rename" });
  if (!target || target === state.path) return;
  try { const r = await api.post(`/api/code/projects/${P.projectId}/rename`, { path: state.path, new_path: target }); await loadTree(); openFile(r.path, { force: true }); } catch (e) { toastError(e); }
});
$("#btn-delete").addEventListener("click", async () => {
  if (!state.path) return;
  const password = await askPassword(`Delete ${state.path}?`, "Deleting needs your password. A safety copy is kept in History first.", "Delete");
  if (!password) return;
  try {
    await api.post(`/api/code/projects/${P.projectId}/delete`, { paths: [state.path], password });
    toast("Deleted - recoverable in History.", { level: "success" });
    closeFile();
    loadTree();
  } catch (e) { toastError(e, "Not deleted"); }
});
$("#btn-preview").addEventListener("click", () => {
  if (!state.path) return;
  const out = $("#run-output");
  out.classList.remove("hidden");
  const img = el("img", { alt: `Rendered ${state.path}`, class: "max-w-full rounded-xl border border-line" });
  img.addEventListener("error", () => out.replaceChildren(el("div", { class: "alert alert-warn", text: "The page could not be rendered (is Chromium/Playwright installed?)." })));
  img.src = `/api/code/projects/${P.projectId}/render?path=${encodeURIComponent(state.path)}&t=${Date.now()}`;
  out.replaceChildren(el("div", { class: "text-xs text-ink-muted mb-1", text: `${state.path} rendered with every network request blocked:` }), img);
});

/* ------------------------------------------------------------------ runs */
function showRun(run) {
  state.runId = run.id;
  const out = $("#run-output");
  out.classList.remove("hidden");
  out.replaceChildren(el("div", { class: "flex flex-wrap items-center gap-2 text-xs" }, el("span", { class: "font-mono truncate", text: `$ ${run.command}` }), statusBadge(run.status),
    run.exit_code !== null && run.exit_code !== undefined ? el("span", { class: "text-ink-faint", text: `exit ${run.exit_code}` }) : null,
    run.duration_ms ? el("span", { class: "text-ink-faint", text: fmtMs(run.duration_ms) }) : null),
  el("pre", { id: "run-pre", class: "mt-1 max-h-72 overflow-auto rounded-xl bg-[#0b0d14] text-[#dfe3f0] p-3 text-[12px] whitespace-pre-wrap break-all", text: run.output || (run.status === "queued" ? "Waiting for a worker…" : "") }));
}

async function openRun(id) {
  try {
    showRun(await api.get(`/api/code/runs/${id}`));
    $("#run-output").scrollIntoView({ block: "nearest", behavior: smooth() });
  } catch (e) { toastError(e); }
}

function runNow() { $("#run-form").requestSubmit(); }

$("#run-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const command = $("#run-command").value.trim();
  if (!command) { toast("Type a command to run in the sandbox.", { level: "info" }); return; }
  $("#run-command").dataset.auto = "0";
  if (state.dirty) await save();
  try { showRun(await api.post(`/api/code/projects/${P.projectId}/runs`, { command })); } catch (err) { toastError(err, "Not run"); }
});
$("#run-command").addEventListener("input", () => { $("#run-command").dataset.auto = "0"; });
on("code.run.line", (m) => { if (m.run_id === state.runId) { const pre = $("#run-pre"); if (pre) { pre.textContent += `${m.line}\n`; pre.scrollTop = pre.scrollHeight; } } });
onSync("code_run", async ({ id, data }) => {
  if (id !== state.runId || !data || ["queued", "running"].includes(data.status)) return;
  try { showRun(await api.get(`/api/code/runs/${id}`)); } catch { /* ignore */ }
});

let runList = null; // created when the run history is opened the first time
$("#run-history").addEventListener("toggle", (e) => {
  if (e.currentTarget.open && !runList) runList = runHistory($("#run-history-list"), P.projectId, openRun, { limit: 10 });
});

/* ------------------------------------------------------------------ live sync */
onSync("code_file", async ({ action, data }) => {
  if (!data || data.project_id !== P.projectId) return;
  reloadTree();
  if (action === "delete" && state.path && (data.paths || []).includes(state.path) && !state.dirty) { closeFile("This file was deleted (it stays recoverable in History)."); return; }
  // our own save echoes back through the sync event (sometimes before the HTTP answer): never warn about it
  if (state.path && data.path === state.path && data.sha && data.sha !== state.sha && !state.saving &&
      !state.savedShas.has(data.sha)) {
    if (!state.dirty) openFile(state.path, { force: true });
    else toast(`${state.path} was changed on another device - saving will ask before overwriting.`, { level: "warn" });
  }
});
onSync("code_version", ({ data }) => { if (data?.project_id === P.projectId) reloadTree(); });
window.addEventListener("beforeunload", (e) => { if ((state.dirty || upload.id) && !window.__elvinForceReload) { e.preventDefault(); e.returnValue = ""; } });

loadTree();
enableFileButtons(false);
const initial = new URLSearchParams(location.search).get("path");
if (initial) openFile(initial, { force: true });
integrityBanner(P.projectId, loadTree);
