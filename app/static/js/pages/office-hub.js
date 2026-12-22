/*! Elvin Ace - office hub: new / import / create with AI, recent documents, sheets and decks (paginated, live). */
import { api } from "../core/api.js";
import { $, $$, confirmDialog, el, promptDialog, toast, debounce, timeAgo, smooth } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { META, PAGE, cleanJobError, officeApi, resolveColor, slideTheme, docTheme, uid, watchJob, download } from "../office/common.js";
import { icon } from "../office/menus.js";
import { contextMenu, copyText, menuButton } from "../menus.js";

const KIND_LABEL = { doc: "Document", sheet: "Spreadsheet", slides: "Presentation" };
const EXPORTS = { doc: [["docx", "Word (.docx)"], ["md", "Markdown"], ["txt", "Plain text"], ["edoc", "Elvin document (.edoc)"]],
  sheet: [["xlsx", "Excel (.xlsx)"], ["csv", "CSV"], ["esheet", "Elvin sheet (.esheet)"]],
  slides: [["pptx", "PowerPoint (.pptx)"], ["md", "Outline (Markdown)"], ["eslides", "Elvin slides (.eslides)"]] };

/* ------------------------------------------------------------------ previews */
function slidePreview(p) {
  const theme = slideTheme(p.theme);
  const box = el("div", { class: "hub-prev hub-prev-slides" });
  const bg = { ...(theme.bg || {}), ...(p.bg || {}) };
  if (bg.image) {
    box.style.backgroundImage = `url("${bg.image}")`;
    box.style.backgroundSize = "cover";
    box.style.backgroundPosition = "center";
  } else if (bg.gradient) {
    const g = bg.gradient;
    box.style.backgroundImage = `linear-gradient(${Number(g[2]) || 135}deg, ${resolveColor(g[0], theme, "#7c5cff")}, ${resolveColor(g[1], theme, "#22d3ee")})`;
  } else box.style.background = resolveColor(bg.color, theme, "#ffffff");
  const bar = el("i", { class: "hub-prev-accent" });
  bar.style.background = p.accent || theme.accent?.[0] || "#7c5cff";
  const title = el("div", { class: "hub-prev-title", text: p.first_title || p.title || "Untitled" });
  title.style.color = p.title_color || theme.title || "#111";
  box.append(bar, title, el("span", { class: "hub-prev-count", text: `${p.slides || 1} slide${(p.slides || 1) === 1 ? "" : "s"}` }));
  return box;
}

function docPreview(p) {
  const theme = docTheme(p.theme);
  const paper = el("div", { class: "hub-prev hub-prev-doc" });
  const page = el("div", { class: "hub-paper" });
  page.style.background = theme.paper || "#fff";
  const h = el("div", { class: "hub-paper-h", text: p.headings?.[0] || p.title || "Untitled" });
  h.style.color = theme.title || "#111";
  page.append(h);
  if (p.snippet) { const s = el("p", { class: "hub-paper-p", text: p.snippet }); if (theme.dark) s.style.color = theme.text || "#ddd"; page.append(s); }
  (p.headings || []).slice(1, 4).forEach((t) => { const s = el("div", { class: "hub-paper-h2", text: t }); s.style.color = theme.title || "#111"; page.append(s); });
  if (p.image) { const img = el("img", { src: p.image, alt: "", class: "hub-paper-img", loading: "lazy" }); page.append(img); }
  paper.append(page, el("span", { class: "hub-prev-count", text: `${p.words || 0} words` }));
  return paper;
}

function sheetPreview(p) {
  const box = el("div", { class: "hub-prev hub-prev-sheet" });
  const grid = el("div", { class: "hub-grid-mini" });
  const rows = p.preview?.length ? p.preview : [["", "", "", "", ""]];
  rows.slice(0, 5).forEach((row, r) => row.slice(0, 4).forEach((v) => {
    const c = el("span", { class: `hub-cell ${r === 0 ? "is-head" : ""}`, text: String(v ?? "") });
    grid.append(c);
  }));
  box.append(grid, el("span", { class: "hub-prev-count", text: `${p.cells || 0} cells${p.charts ? ` · ${p.charts} chart${p.charts > 1 ? "s" : ""}` : ""}` }));
  return box;
}

/* ------------------------------------------------------------------ cards */
function card(f) {
  const p = f.preview || {};
  const preview = f.kind === "slides" ? slidePreview(p) : f.kind === "sheet" ? sheetPreview(p) : docPreview(p);
  const more = el("button", { type: "button", class: "btn-icon hub-more", title: "More actions", "aria-label": "More actions" }, icon("more", "size-5"));
  const node = el("article", { class: "hub-card card card-hover animate-rise", tabindex: "0", "aria-label": `${KIND_LABEL[f.kind] || "File"}: ${f.title}` },
    preview,
    el("div", { class: "hub-card-foot" },
      el("span", { class: `o-kind-badge o-kind-${f.kind}` }, icon(f.kind || "doc", "size-4")),
      el("div", { class: "min-w-0 flex-1" },
        el("div", { class: "hub-card-title", text: f.title || f.name, title: f.title || f.name }),
        el("div", { class: "hub-card-meta truncate", text: `${KIND_LABEL[f.kind] || ""} · v${f.version} · ${timeAgo(f.updated_at)}${f.origin === "ai" ? " · AI" : ""}` })),
      more));
  const open = () => { location.href = f.url; };
  node.addEventListener("click", (e) => { if (!e.target.closest(".hub-more")) open(); });
  node.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.target.closest(".hub-more")) open(); }); // Enter on ⋯ opens its menu
  hubFiles.set(f.id, f);
  menuButton(more, () => cardItems(f), { title: f.title || f.name });
  return node;
}

/* ------------------------------------------------------------------ right-click menus (shared menus.js) */
const hubFiles = new Map(); // id -> file of a rendered card
const folderOf = (path) => (path || "").split("/").slice(0, -1).join("/");

/** Open, present, duplicate, rename, export (download or keep a copy in the workspace), delete. */
function cardItems(f) {
  const formats = EXPORTS[f.kind] || [];
  return [
    { label: "Open", icon: "open", hint: "Enter", href: f.url },
    f.present_url ? { label: f.kind === "slides" ? "Present slideshow" : "Present / reading mode", icon: "present", href: f.present_url } : null,
    { label: "Show in Files", icon: "folder", href: `/files?${new URLSearchParams({ folder: folderOf(f.path), open: String(f.id) })}` },
    "-",
    { label: "Duplicate", icon: "duplicate", action: () => duplicate(f) },
    { label: "Rename…", icon: "edit", action: () => rename(f) },
    { label: "Export", icon: "download", items: [
      { header: "Download as" },
      ...formats.map(([fmt, label]) => ({ label, icon: "download", action: () => download(officeApi.exportUrl(f.id, fmt)) })),
      "-",
      { header: "Keep a copy in the workspace" },
      ...formats.filter(([fmt]) => !["edoc", "esheet", "eslides"].includes(fmt)).map(([fmt, label]) => ({ label, icon: "copy", action: () => exportCopy(f, fmt, label) })),
    ] },
    { label: "Copy link", icon: "link", action: () => copyText(new URL(f.url, location.href).href, "Link") },
    "-",
    { label: "Move to recycle bin", icon: "trash", danger: true, action: () => remove(f) },
  ];
}

async function exportCopy(f, fmt, label) {
  try {
    const res = await api.post(`/api/office/files/${f.id}/export`, { format: fmt });
    toast(`Saved ${res.path} (${label}).`, { level: "success", action: { label: "Show", run: () => { location.href = `/files?${new URLSearchParams({ folder: folderOf(res.path), open: String(res.file_id) })}`; } } });
  } catch (e) { toast(e.message, { level: "error", title: "Not exported" }); }
}

/** Empty space of the hub: what can be made here. */
function pageItems() {
  return [
    { label: "New document", icon: "doc", action: () => createFile("doc", "Untitled document") },
    { label: "New spreadsheet", icon: "sheet", action: () => createFile("sheet", "Untitled spreadsheet") },
    { label: "New presentation", icon: "slides", action: () => createFile("slides", "Untitled presentation") },
    "-",
    { label: "Import a file…", icon: "upload", action: () => $("#hub-import-file").click() },
    { label: "Create with AI…", icon: "sparkles", action: () => { $("#ai-brief").scrollIntoView({ behavior: smooth(), block: "center" }); $("#ai-brief").focus({ preventScroll: true }); } },
    "-",
    { label: "Refresh", icon: "refresh", action: () => list.reload() },
  ];
}
contextMenu($("#hub-list"), "[data-key]", (node) => { const f = hubFiles.get(Number(node.dataset.key)); return f ? cardItems(f) : null; },
  { title: (node) => hubFiles.get(Number(node.dataset.key))?.title || "" });
contextMenu($("#office-page"), null, (root, e) => (e.target.closest("[data-key], #ai-form, #ai-jobs") ? null : pageItems()), { title: "Office" });

async function duplicate(f) {
  try {
    const copy = await api.post(`/api/office/files/${f.id}/duplicate`, {});
    toast(`“${copy.title}” created.`, { level: "success", action: { label: "Open", run: () => { location.href = copy.url; } } });
  } catch (e) { toast(e.message, { level: "error" }); }
}

async function rename(f) {
  const title = await promptDialog("Rename", { label: "Title", value: f.title, okLabel: "Rename" });
  if (!title || title === f.title) return;
  try { await officeApi.rename(f.id, title); toast("Renamed.", { level: "success" }); } catch (e) { toast(e.message, { level: "error" }); }
}

async function remove(f) {
  const ok = await confirmDialog(`Delete “${f.title}”?`, "It moves to the recycle bin on every device. You can restore it (with its version history) from the Files page.", { danger: true, okLabel: "Move to recycle bin" });
  if (!ok) return;
  try { await officeApi.remove(f.id); toast("Moved to the recycle bin.", { level: "success" }); } catch (e) { toast(e.message, { level: "error" }); }
}

/* ------------------------------------------------------------------ list */
let filter = "";
const list = liveList({ container: $("#hub-list"), url: "/api/office/files", render: card, entity: "office", limit: 24,
  empty: "Nothing here yet - create a document, a spreadsheet or a presentation above." });
$$("#hub-filter [data-filter]").forEach((b) => b.addEventListener("click", () => {
  filter = b.dataset.filter;
  $$("#hub-filter [data-filter]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
  list.setParams({ kind: filter, q: $("#hub-search").value.trim() });
}));
$("#hub-search").addEventListener("input", debounce(() => list.setParams({ kind: filter, q: $("#hub-search").value.trim() }), 300));

/* ------------------------------------------------------------------ new files & templates */
async function createFile(kind, title, content = null) {
  try {
    const f = await officeApi.create({ kind, title, content });
    location.href = f.url;
  } catch (e) { toast(e.message, { level: "error", title: "Could not create the file" }); }
}
$$("[data-new]").forEach((b) => b.addEventListener("click", () => createFile(b.dataset.new, `Untitled ${KIND_LABEL[b.dataset.new].toLowerCase()}`)));

const run = (t, extra = {}) => ({ t, ...extra });
function slideFromLayout(layout, texts) {
  const spec = META.layouts?.[layout] || META.layouts?.["title-content"];
  return { id: uid("s"), layout, bg: {}, transition: "fade", notes: texts.notes || "", elements: (spec?.elements || []).map((tpl) => {
    const e = structuredClone(tpl);
    const bullets = !!e.bullets;
    const fixed = e.paras_text;
    delete e.bullets; delete e.paras_text;
    e.id = uid("e");
    e.rot = 0;
    if (e.type === "text") {
      const v = texts[e.role];
      const lines = v === undefined ? (fixed || []) : Array.isArray(v) ? v : [v];
      e.paras = lines.filter((x) => x !== "").map((line) => ({ runs: [run(String(line))], ...(bullets ? { bullet: true } : {}) }));
      e.style = e.style || {};
    }
    return e;
  }) };
}

const TEMPLATES = [
  { kind: "doc", title: "Meeting notes", hint: "Agenda, decisions, action items", build: (title) => ({ type: "edoc", v: 1, title, theme: "modern", page: { size: "A4", margin: 72 }, bg: { color: null, image: null, opacity: 0.18 }, blocks: [
    { id: uid("b"), type: "heading", level: 1, runs: [run(title)] },
    { id: uid("b"), type: "paragraph", runs: [run("Date: ", { b: true }), run(new Date().toLocaleDateString()), run("   Attendees: ", { b: true }), run("…")] },
    { id: uid("b"), type: "heading", level: 2, runs: [run("Agenda")] },
    { id: uid("b"), type: "list", ordered: true, items: [{ runs: [run("Status update")], level: 0 }, { runs: [run("Open questions")], level: 0 }, { runs: [run("Next steps")], level: 0 }] },
    { id: uid("b"), type: "heading", level: 2, runs: [run("Decisions")] },
    { id: uid("b"), type: "list", ordered: false, items: [{ runs: [run("…")], level: 0 }] },
    { id: uid("b"), type: "heading", level: 2, runs: [run("Action items")] },
    { id: uid("b"), type: "table", header: true, rows: [[{ runs: [run("Task")] }, { runs: [run("Owner")] }, { runs: [run("Due")] }], [{ runs: [] }, { runs: [] }, { runs: [] }], [{ runs: [] }, { runs: [] }, { runs: [] }]] },
  ] }) },
  { kind: "sheet", title: "Product sales", hint: "Formulas, totals and a combo chart", build: (title) => {
    const cells = {};
    const head = ["Product", "Q1", "Q2", "Q3", "Q4", "Total", "Growth"];
    head.forEach((h, i) => { cells[`${"ABCDEFG"[i]}1`] = { v: h, b: true, bg: "#ede9fe" }; });
    const data = [["Backpack", 120, 135, 160, 210], ["Lamp", 80, 70, 95, 120], ["Bottle", 200, 230, 250, 260], ["Charger", 60, 90, 130, 170]];
    data.forEach((row, r) => {
      const n = r + 2;
      row.forEach((v, c) => { cells[`${"ABCDE"[c]}${n}`] = c ? { v, fmt: "currency" } : { v }; });
      cells[`F${n}`] = { f: `=SUM(B${n}:E${n})`, fmt: "currency", b: true };
      cells[`G${n}`] = { f: `=ROUND((E${n}-B${n})/B${n},4)`, fmt: "percent" };
    });
    cells.A6 = { v: "Total", b: true };
    "BCDEF".split("").forEach((c) => { cells[`${c}6`] = { f: `=SUM(${c}2:${c}5)`, fmt: "currency", b: true }; });
    return { type: "esheet", v: 1, title, active: 0, sheets: [{ id: uid("sh"), name: "Sales", rows: 100, cols: 26, cells, colw: { A: 140 }, freeze: 1, filter: null,
      charts: [{ id: uid("c"), type: "combo", title: "Quarterly sales by product", range: "A1:E5", series: "rows", trend: false, palette: "brand", w: 520, h: 300 },
        { id: uid("c"), type: "bar", title: "Totals", range: "A1:A5", series: "cols", trend: true, palette: "ocean", w: 520, h: 300 }],
      cf: [{ range: "G2:G5", type: "scale", colors: ["#f87171", "#fde68a", "#4ade80"] }, { range: "F2:F5", type: "bars", colors: ["#7c5cff"] }] }] };
  } },
  { kind: "slides", title: "Pitch deck", hint: "Title, problem, solution, numbers, ask", build: (title) => ({ type: "eslides", v: 1, title, theme: "aurora", w: 1280, h: 720, slides: [
    slideFromLayout("title", { title, subtitle: "One line that explains why this matters" }),
    slideFromLayout("title-content", { title: "The problem", body: ["Who has it?", "How painful is it today?", "Why now?"], notes: "Tell a short story about one real customer." }),
    slideFromLayout("two-column", { title: "Our solution", left: ["What it does", "How it works"], right: ["Why it is better", "What it costs"] }),
    slideFromLayout("big-number", { stat: "3x", caption: "faster than the usual way" }),
    slideFromLayout("section", { title: "The ask", subtitle: "What we need and what you get" }),
  ] }) },
];
const tplWrap = $("#hub-templates");
tplWrap.append(el("span", { class: "text-xs text-ink-faint mr-1", text: "Start from a template:" }));
for (const t of TEMPLATES) {
  const b = el("button", { title: `Start from the template “${t.title || t.name || t.label}”`, type: "button", class: "hub-tpl" }, el("span", { class: `o-kind-badge o-kind-${t.kind}` }, icon(t.kind, "size-4")),
    el("span", {}, el("b", { text: t.title }), el("small", { text: t.hint })));
  b.addEventListener("click", () => createFile(t.kind, t.title, t.build(t.title)));
  tplWrap.append(b);
}

/* ------------------------------------------------------------------ import */
$("#hub-import").addEventListener("click", () => $("#hub-import-file").click());
$("#hub-import-file").addEventListener("change", async (e) => {
  const file = e.target.files?.[0];
  e.target.value = "";
  if (!file) return;
  const btn = $("#hub-import");
  btn.disabled = true;
  const close = toast(`Importing ${file.name} (virus scan + conversion)…`, { timeout: 0 });
  try {
    const f = await officeApi.importFile(file);
    close?.();
    toast(`Imported as “${f.title}”.`, { level: "success", action: { label: "Open", run: () => { location.href = f.url; } } });
  } catch (err) {
    close?.();
    toast(err.message, { level: "error", title: "Import failed" });
  } finally { btn.disabled = false; }
});

/* ------------------------------------------------------------------ create with AI */
let aiKind = "doc";
const EXAMPLES = {
  doc: ["Project proposal for a community garden", "One-page study guide on photosynthesis", "Trip itinerary for 3 days in Kyoto"],
  sheet: ["Monthly household budget with totals and a chart", "Compare 5 laptops: price, battery, weight, score", "Sales by product per quarter with growth %"],
  slides: ["6-slide pitch for a solar backpack", "Team onboarding deck with an agenda and FAQ", "Quarterly review: wins, numbers, next steps"],
};
const fluxOk = PAGE.flux === "1";
const fluxBox = $("#ai-flux");
if (!fluxOk) {
  fluxBox.disabled = true;
  $("#ai-flux-wrap").classList.add("is-disabled");
  $("#ai-flux-wrap").title = `FLUX unavailable: ${PAGE.fluxReason || "not installed"}`;
  const reason = $("#ai-flux-reason");
  reason.textContent = `FLUX unavailable - ${PAGE.fluxReason || "not installed"}`;
  reason.classList.remove("hidden");
}

function setKind(kind) {
  aiKind = kind;
  $$(".hub-seg-btn").forEach((b) => b.setAttribute("aria-checked", String(b.dataset.kind === kind)));
  const select = $("#ai-theme");
  const themes = kind === "slides" ? META.slide_themes : kind === "doc" ? META.doc_themes : null;
  select.replaceChildren(el("option", { value: "", text: themes ? "Theme: AI chooses" : "No theme for sheets" }));
  Object.entries(themes || {}).forEach(([k, t]) => select.append(el("option", { value: k, text: `Theme: ${t.label || k}` })));
  select.disabled = !themes;
  $("#ai-flux-wrap").classList.toggle("hidden", kind === "sheet");
  $("#ai-flux-label").textContent = kind === "slides" ? "FLUX backgrounds for slides" : "Generate pictures with FLUX";
  const ex = $("#ai-examples");
  ex.replaceChildren(...EXAMPLES[kind].map((t) => {
    const chip = el("button", { title: "Use this idea", type: "button", class: "o-chip", text: t });
    chip.addEventListener("click", () => { $("#ai-brief").value = t; $("#ai-brief").focus(); });
    return chip;
  }));
}
$$(".hub-seg-btn").forEach((b) => b.addEventListener("click", () => setKind(b.dataset.kind)));
setKind("doc");

function jobCard(title, kind) {
  const steps = el("div", { class: "hub-job-steps" });
  const status = el("span", { class: "hub-job-status", text: "Queued…" });
  const bar = el("i");
  const node = el("div", { class: "hub-job animate-rise" },
    el("div", { class: "flex items-center gap-3" },
      el("span", { class: `o-kind-badge o-kind-${kind}` }, icon(kind, "size-4")),
      el("div", { class: "min-w-0 flex-1" }, el("div", { class: "font-medium truncate", text: title }), status),
      el("span", { class: "o-spinner-dark" })),
    el("div", { class: "hub-job-bar" }, bar), steps);
  $("#ai-jobs").prepend(node);
  return {
    step(msg) { status.textContent = msg; steps.append(el("div", { class: "hub-job-step animate-fade", text: msg })); while (steps.childElementCount > 6) steps.firstElementChild.remove(); },
    progress(v) { bar.style.width = `${Math.round(Math.max(0.05, v) * 100)}%`; },
    done(ok, msg, actions = []) {
      node.classList.add(ok ? "is-ok" : "is-bad");
      node.querySelector(".o-spinner-dark")?.remove();
      status.textContent = msg;
      bar.style.width = "100%";
      if (actions.length) node.append(el("div", { class: "flex flex-wrap gap-2 mt-2" }, ...actions));
    },
  };
}

$("#ai-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const brief = $("#ai-brief").value.trim();
  const title = $("#ai-title-input").value.trim();
  if (!brief && !title) { $("#ai-brief").focus(); toast("Describe what the AI should create.", { level: "warn" }); return; }
  const send = $("#ai-send");
  send.dataset.localBusy = "1";
  send.disabled = true;
  const body = { kind: aiKind, title, brief, theme: $("#ai-theme").value || null,
    images: aiKind === "doc" && fluxOk && fluxBox.checked, flux_backgrounds: aiKind === "slides" && fluxOk && fluxBox.checked };
  let res;
  try {
    res = await officeApi.aiCreate(body);
  } catch (err) {
    toast(err.message, { level: "error", title: "Could not start" });
    send.dataset.localBusy = "0";
    send.disabled = false;
    return;
  }
  send.dataset.localBusy = "0";
  send.disabled = false;
  $("#ai-brief").value = "";
  $("#ai-title-input").value = "";
  (res.warnings || []).forEach((w) => toast(w, { level: "warn" }));
  const jc = jobCard(title || brief.slice(0, 80), aiKind);
  const out = await watchJob(res.job_id, { onStep: (m) => jc.step(m), onProgress: (v) => jc.progress(v) });
  if (out.status === "succeeded" && out.result?.ok !== false && out.result?.url) {
    const openBtn = el("a", { title: "Open the new file", class: "btn btn-sm btn-primary", href: out.result.url, text: "Open" });
    const actions = [openBtn];
    if (out.result.kind !== "sheet") actions.push(el("a", { title: "Start the slideshow", class: "btn btn-sm", href: `${out.result.url}/present`, text: "Present" }));
    jc.done(true, `Created “${out.result.title || "file"}” (v${out.result.version || 1})`, actions);
    (out.result.warnings || []).forEach((w) => toast(w, { level: "warn" }));
    toast("Your file is ready.", { level: "success", action: { label: "Open", run: () => { location.href = out.result.url; } } });
  } else {
    const msg = cleanJobError(out.result?.error || out.error) || "The AI could not create it - nothing was saved.";
    jc.done(false, msg);
    toast(msg, { level: "error", title: "Nothing was saved", timeout: 10000 });
  }
});
