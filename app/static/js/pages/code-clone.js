/*! Elvin Ace - code-clone.js: clone a repository into quarantine, read its README + licence, agree to every
    term, then ClamAV scans every file before it is imported as a project. Live on every device (Socket.IO). */
import { api } from "../core/api.js";
import { $, busy, confirmDialog, debounce, el, fmtBytes, timeAgo, toast } from "../core/ui.js";
import { on, onSync } from "../core/realtime.js";
import { liveList } from "../core/list.js";
import { setMarkdown } from "../core/md.js";
import { statusBadge, toastError } from "./code-common.js";

/** Status badge with clone-specific wording ("awaiting" = waiting for the user's agreement). */
function badge(status) {
  const node = statusBadge(status);
  const label = { awaiting: "waiting for your agreement", scanning: "virus scan + import", queued: "queued" }[status];
  if (label) node.textContent = label;
  return node;
}

const root = document.getElementById("clone-page");
const detail = $("#clone-detail");
const form = $("#clone-form");
const urlInput = $("#clone-url");
let current = Number(root?.dataset.selected || 0) || null;
let currentData = null;
const ticks = new Map(); // clone id -> Set of ticked term ids (kept across live re-renders)
const names = new Map(); // clone id -> project name typed by the user

/* ------------------------------------------------------------------ list */
function row(c) {
  const node = el("button", { type: "button", class: "clone-row w-full text-left rounded-xl px-3 py-2.5 transition hover:bg-surface-2 focus-visible:bg-surface-2" },
    el("div", { class: "flex items-center gap-2 min-w-0" },
      el("span", { class: "font-medium truncate flex-1", text: c.name || c.url }),
      badge(c.status)),
    el("div", { class: "mt-0.5 text-[11.5px] text-ink-faint truncate",
      text: [c.host, c.license_name, timeAgo(c.created_at)].filter(Boolean).join(" · ") }));
  node.dataset.id = String(c.id);
  node.addEventListener("click", () => select(c.id));
  if (c.id === current) node.classList.add("bg-brand-500/10", "ring-1", "ring-brand-500/30");
  return node;
}

function highlight() {
  document.querySelectorAll("#clone-list .clone-row").forEach((n) => {
    const on_ = Number(n.dataset.id) === current;
    n.classList.toggle("bg-brand-500/10", on_);
    n.classList.toggle("ring-1", on_);
    n.classList.toggle("ring-brand-500/30", on_);
  });
}

const list = liveList({ container: $("#clone-list"), url: "/api/code/clones", render: row, entity: "code_clone",
  empty: "No clones yet - paste a repository link above.", onLoaded: highlight });

/* ------------------------------------------------------------------ detail */
async function select(id, { quiet = false } = {}) {
  current = id;
  highlight();
  if (history.replaceState) history.replaceState(null, "", `/code/clone?id=${id}`);
  if (!quiet) detail.replaceChildren(el("div", { class: "space-y-3" }, el("div", { class: "skeleton h-6 w-1/2" }), el("div", { class: "skeleton h-40" })));
  try {
    const c = await api.get(`/api/code/clones/${id}`);
    if (current === id) render(c);
  } catch (e) {
    if (current === id) detail.replaceChildren(el("div", { class: "alert alert-error", text: e.message }));
  }
}

function header(c) {
  const link = el("a", { title: "Open the repository's page in a new tab", href: c.url.replace(/\.git$/, ""), target: "_blank", rel: "noopener noreferrer nofollow",
    class: "text-[12px] text-brand-400 underline underline-offset-2 break-all", text: c.url });
  const facts = [c.license_name ? `Licence: ${c.license_name}` : null,
    c.files ? `${c.files.toLocaleString()} file(s)` : null, c.bytes ? fmtBytes(c.bytes) : null].filter(Boolean);
  return el("div", { class: "flex flex-wrap items-start gap-3 pb-3 border-b border-line" },
    el("div", { class: "min-w-0 flex-1" },
      el("div", { class: "flex items-center gap-2" }, el("h3", { class: "text-base font-semibold truncate", text: c.name }), badge(c.status)),
      link,
      facts.length ? el("div", { class: "mt-1 text-[12px] text-ink-muted", text: facts.join(" · ") }) : null));
}

function actionButton(label, kind, run, attrs = {}) {
  const b = el("button", { type: "button", class: `btn btn-sm ${kind}`, ...attrs }, label);
  b.addEventListener("click", async () => {
    busy(b, true);
    try { await run(b); } catch (e) { toastError(e); } finally { if (b.isConnected) busy(b, false); }
  });
  return b;
}

async function cancelClone(c) {
  const ok = await confirmDialog("Discard this clone?", `${c.name}: the quarantined copy is deleted. Nothing was imported.`, { danger: true, okLabel: "Discard" });
  if (!ok) return;
  const res = await api.post(`/api/code/clones/${c.id}/cancel`, {});
  toast("Clone discarded.", { level: "info" });
  render(res);
}

async function retryClone(c) {
  const res = await api.post(`/api/code/clones/${c.id}/retry`, { project_name: names.get(c.id) || null });
  toast(res.status === "scanning" ? "Scanning again…" : "Cloning again…", { level: "info" });
  render(res);
}

function progressBox(text) {
  const bar = el("i", { class: "block h-full bg-gradient-to-r from-brand-400 to-accent transition-all duration-500" });
  bar.style.width = "8%";
  const box = el("div", { class: "rounded-xl border border-line bg-surface-2/50 p-4 space-y-2" },
    el("div", { class: "flex items-center gap-2 text-sm" }, el("span", { class: "typing" }, el("span"), el("span"), el("span")), el("span", { text })),
    el("div", { class: "h-1.5 w-full rounded-full bg-surface-3 overflow-hidden", id: "clone-progress" }, bar));
  return box;
}

function termsBox(c) {
  const set = ticks.get(c.id) || new Set();
  ticks.set(c.id, set);
  const all = () => (c.terms || []).every((t) => set.has(t.id));
  const nameInput = el("input", { title: "The name of the new project", class: "input", maxlength: "120", "aria-label": "Project name", placeholder: c.repo || "Project name" });
  nameInput.value = names.get(c.id) || c.repo || "";
  nameInput.addEventListener("input", () => names.set(c.id, nameInput.value));
  const agreeBtn = el("button", { title: "Scan every file for viruses, then import it as a project", type: "button", class: "btn btn-primary" }, "Agree & import");
  const counter = el("span", { class: "text-[12px] text-ink-faint" });
  const refresh = () => {
    agreeBtn.disabled = !all();
    counter.textContent = `${(c.terms || []).filter((t) => set.has(t.id)).length} of ${(c.terms || []).length} terms agreed`;
  };
  const items = (c.terms || []).map((t) => {
    const box = el("input", { title: "You must agree to every term before the import", type: "checkbox", class: "mt-1 size-4 accent-[#7c5cff] shrink-0", "aria-label": t.text });
    box.checked = set.has(t.id);
    box.addEventListener("change", () => { if (box.checked) set.add(t.id); else set.delete(t.id); refresh(); });
    return el("label", { class: "flex gap-3 items-start rounded-xl border border-line bg-surface-2/40 px-3 py-2.5 cursor-pointer hover:border-brand-500/40 transition" },
      box,
      el("span", { class: "min-w-0" },
        el("span", { class: "block text-sm text-ink", text: t.text }),
        t.plain ? el("span", { class: "block text-[12px] text-ink-muted mt-0.5", text: `In plain words: ${t.plain}` }) : null));
  });
  agreeBtn.addEventListener("click", async () => {
    if (!all()) return;
    busy(agreeBtn, true, "Starting the scan…");
    try {
      const res = await api.post(`/api/code/clones/${c.id}/agree`, { agreed: [...set], project_name: nameInput.value.trim() || null });
      toast("Agreed - ClamAV now scans every file before the import.", { level: "success" });
      render(res);
    } catch (e) {
      toastError(e);
      if (agreeBtn.isConnected) busy(agreeBtn, false);
    }
  });
  refresh();
  return el("section", { class: "space-y-2", "aria-label": "Terms" },
    el("h4", { class: "text-sm font-semibold", text: "Before importing, agree to each term" }),
    ...items,
    el("div", { class: "grid gap-2 sm:grid-cols-[minmax(0,1fr)_auto] items-end pt-2" },
      el("label", { class: "block" }, el("span", { class: "label block mb-1", text: "Project name" }), nameInput),
      el("div", { class: "flex flex-wrap items-center gap-2" }, counter, agreeBtn,
        actionButton("Discard", "btn-ghost text-bad", () => cancelClone(c)))));
}

function readmeBox(c) {
  const body = el("div", { class: "prose-chat text-ink max-h-[26rem] overflow-auto rounded-xl border border-line bg-surface-0/40 p-4" });
  if (c.readme) setMarkdown(body, c.readme);
  else body.append(el("p", { class: "text-ink-muted", text: "This repository has no README." }));
  return el("section", { class: "space-y-2", "aria-label": "README" },
    el("h4", { class: "text-sm font-semibold", text: "README" }), body);
}

function licenceBox(c) {
  const plain = el("div", { class: "prose-chat text-ink rounded-xl border border-brand-500/25 bg-brand-500/5 p-3" });
  if (c.plain) setMarkdown(plain, c.plain); else plain.classList.add("hidden");
  const explain = actionButton("Explain in plain language", "", async () => {
    const res = await api.post(`/api/code/clones/${c.id}/plain`, {});
    setMarkdown(plain, res.plain);
    plain.classList.remove("hidden");
  });
  const text = el("pre", { class: "rounded-xl bg-surface-2 p-3 text-[12px] whitespace-pre-wrap break-words max-h-80 overflow-auto",
    text: c.license_text || "No licence file was found. Without a licence the author keeps all rights: you may read the code, but not reuse or share it without permission." });
  const details = el("details", { class: "group" },
    el("summary", { title: "Read the licence as the authors wrote it", class: "cursor-pointer text-[13px] text-brand-400 select-none", text: c.license_text ? "Show the full licence text" : "What does “no licence” mean?" }), text);
  return el("section", { class: "space-y-2", "aria-label": "Licence" },
    el("div", { class: "flex flex-wrap items-center gap-2" },
      el("h4", { class: "text-sm font-semibold", text: `Licence: ${c.license_name || "unknown"}` }),
      el("span", { class: "ml-auto" }, explain)),
    details, plain,
    el("p", { class: "text-[11.5px] text-ink-faint", text: "Summaries and AI explanations are not legal advice - the licence text itself is what counts." }));
}

function resultList(title, items, tone) {
  return el("div", { class: `alert ${tone} space-y-1` },
    el("div", { class: "font-medium", text: title }),
    el("ul", { class: "list-disc pl-5 text-[12.5px] max-h-52 overflow-auto" },
      items.slice(0, 200).map((i) => el("li", { class: "break-all", text: i.signature ? `${i.file} - ${i.signature}` : `${i.file} (${i.skipped})` }))));
}

function render(c) {
  if (!c || c.id !== current) return;
  currentData = c;
  const parts = [header(c)];
  const st = c.status;
  if (st === "queued" || st === "cloning") {
    parts.push(progressBox(st === "queued" ? "Waiting for a worker to start the clone…" : "Cloning into quarantine (shallow, no hooks, no links)…"),
      el("div", { class: "flex gap-2" }, actionButton("Cancel", "btn-ghost text-bad", () => cancelClone(c))));
  } else if (st === "awaiting") {
    parts.push(el("div", { class: "alert alert-info text-[13px]", text: "The repository is in quarantine. Nothing has been imported or run. Read the README and the licence, then tick every term to import it." }),
      readmeBox(c), licenceBox(c), termsBox(c));
  } else if (st === "scanning") {
    parts.push(progressBox("ClamAV is scanning every file - the import starts when it is clean…"));
  } else if (st === "imported") {
    parts.push(el("div", { class: "alert alert-success space-y-2" },
      el("div", { class: "font-medium", text: `Imported as a project (${(c.files || 0).toLocaleString()} file(s), ${fmtBytes(c.bytes || 0)}).` }),
      c.error ? el("div", { class: "text-[12.5px] text-warn", text: c.error }) : null,
      c.project_id ? el("a", { title: "Open the imported project", class: "btn btn-primary btn-sm", href: `/code/p/${c.project_id}` }, "Open the project") : null));
    if (c.skipped?.length) parts.push(resultList(`${c.skipped.length} file(s) were skipped (names this computer cannot store safely, .git data or links):`, c.skipped, "alert-warn"));
    if (c.license_text || c.readme) parts.push(licenceBox(c));
  } else if (st === "rejected") {
    parts.push(resultList(c.error || "ClamAV found infected files - nothing was imported and the copy was deleted.", c.infected || [], "alert-error"));
  } else if (st === "failed") {
    parts.push(el("div", { class: "alert alert-error", text: c.error || "The clone failed." }),
      el("div", { class: "flex flex-wrap gap-2" },
        c.can_retry ? actionButton(c.quarantined ? "Retry the scan" : "Clone again", "btn-primary", () => retryClone(c)) : null,
        c.can_cancel ? actionButton("Discard", "btn-ghost text-bad", () => cancelClone(c)) : null));
    if (c.quarantined && c.terms?.length) parts.push(licenceBox(c));
  } else if (st === "cancelled") {
    parts.push(el("div", { class: "alert alert-info", text: "Cancelled - the quarantined copy was deleted." }),
      el("div", { class: "flex gap-2" }, actionButton("Clone again", "btn-primary", () => retryClone(c))));
  }
  detail.replaceChildren(el("div", { class: "space-y-4 animate-fade" }, ...parts));
}

/* ------------------------------------------------------------------ form + live updates */
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const url = urlInput.value.trim();
  if (!url) { urlInput.focus(); return; }
  const btn = $("#clone-submit");
  busy(btn, true, "Cloning…");
  try {
    const c = await api.post("/api/code/clones", { url });
    urlInput.value = "";
    toast(c.status === "queued" ? "Cloning into quarantine…" : `Already ${c.status}.`, { level: "info" });
    await select(c.id);
    list.reload();
  } catch (err) {
    toastError(err, "Cannot clone");
  } finally {
    busy(btn, false);
  }
});

const refreshCurrent = debounce(() => { if (current) select(current, { quiet: true }); }, 300);
onSync("code_clone", (msg) => {
  if (msg.id !== current) return;
  // keep the user's ticks while the terms are on screen; only re-render on a status change
  if (currentData && msg.data && msg.data.status === currentData.status && currentData.status === "awaiting") return;
  refreshCurrent();
});
on("job.progress", (j) => {
  if (!currentData || j.job_id !== currentData.job_id) return;
  const bar = document.querySelector("#clone-progress > i");
  if (bar) bar.style.width = `${Math.max(8, Math.round((j.progress || 0) * 100))}%`;
});

if (current) select(current);
