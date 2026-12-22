/*! Elvin Ace - skills page: installed skills (paginated, live), integrity checks, load/unload, upload (a skill with its
    README, or an exported package) with the validation report, untrusted files ("Verify & import"), details (README,
    rendered doc + manifest), "Regenerate README", export as a standalone package, repeated-task suggestions. */
import { api } from "../core/api.js";
import { $, busy, confirmDialog, debounce, dialog, el, toast, timeAgo } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { onSync } from "../core/realtime.js";
import { setMarkdown } from "../core/md.js";
import { contextMenu, copyText } from "../menus.js";
import { reflow } from "./help-reflow.js"; // md.js turns every newline into a line break: join hard-wrapped lines first
import { saving } from "../core/saving.js";

const STATUS = {
  loaded: { cls: "badge-ok", label: "loaded" },
  unloaded: { cls: "", label: "unloaded" },
  invalid: { cls: "badge-bad", label: "invalid" },
  tampered: { cls: "badge-bad", label: "tampered" },
  untrusted: { cls: "badge-warn", label: "untrusted" },
  pending: { cls: "badge-brand", label: "pending approval" },
};
const RISK = { low: "badge-ok", medium: "badge-warn", high: "badge-bad", critical: "badge-bad" };

const filters = { q: "", status: "", kind: "" };

function statusBadge(status) {
  const s = STATUS[status] || { cls: "", label: status };
  return el("span", { class: `badge ${s.cls}`, text: s.label });
}

function checkLine(c) {
  const mark = c.ok ? "✓" : c.severity === "error" ? "✗" : c.severity === "warn" ? "⚠" : "•";
  const tone = c.ok ? "text-ok" : c.severity === "error" ? "text-bad" : c.severity === "warn" ? "text-warn" : "text-ink-muted";
  const row = el("li", { class: "py-1.5" },
    el("div", { class: "flex items-start gap-2" },
      el("span", { class: `${tone} font-semibold w-4 shrink-0`, text: mark }),
      el("div", { class: "min-w-0" },
        el("div", { class: "text-sm", text: c.label }),
        c.detail ? el("div", { class: "text-xs text-ink-muted break-words", text: c.detail }) : null)));
  if (Array.isArray(c.steps) && c.steps.length) {
    row.append(el("ul", { class: "mt-1 ml-6 text-[11.5px] font-mono text-ink-faint space-y-0.5" }, c.steps.map((s) => el("li", { class: "break-all", text: s }))));
  }
  return row;
}

function checksList(checks) {
  const failed = (checks || []).filter((c) => !c.ok && c.severity === "error");
  const sorted = [...failed, ...(checks || []).filter((c) => !failed.includes(c))];
  return el("ul", { class: "divide-y divide-line max-h-[46vh] overflow-y-auto pr-1" }, sorted.map(checkLine));
}

function reportBody(report) {
  const head = el("div", { class: "flex flex-wrap items-center gap-2 mb-2" },
    report.ok ? el("span", { class: "badge badge-ok", text: "all checks passed" }) : el("span", { class: "badge badge-bad", text: `${(report.errors || []).length} check(s) failed` }),
    report.name ? el("span", { class: "chip", text: `${report.name} v${report.version || "?"}` }) : null,
    report.checksum ? el("span", { class: "chip font-mono", text: `sha256 ${report.checksum.slice(0, 16)}…` }) : null);
  return el("div", {}, head, checksList(report.checks || []));
}

async function showReport(title, report, ok) {
  await dialog({ title, body: reportBody(report), tone: ok ? "success" : "warn", wide: true });
}

/* ------------------------------------------------------------------ cards */
const shown = new Map(); // name -> skill of a rendered card (right-click menus)

function card(s) {
  shown.set(s.name, s);
  const node = el("article", { class: "card card-hover p-4 flex flex-col gap-3 animate-rise" });
  const handlerNote = s.handler?.declared ? (s.handler.registered ? "handler" : "declarative") : "declarative";
  node.append(
    el("div", { class: "flex items-start gap-3" },
      el("div", { class: "min-w-0 flex-1" },
        el("div", { class: "flex flex-wrap items-center gap-1.5" },
          el("h4", { class: "font-medium truncate", text: s.title }),
          statusBadge(s.status),
          s.builtin ? el("span", { class: "badge badge-brand", text: "built-in · permanent" }) : el("span", { class: "badge", text: `custom · ${s.source}` })),
        el("div", { class: "mt-0.5 text-xs text-ink-faint font-mono truncate", text: `${s.name} v${s.version} · ${s.category} · ${handlerNote}` }))),
    el("p", { class: "text-sm text-ink-muted line-clamp-3", text: s.summary || "" }),
    el("div", { class: "flex flex-wrap gap-1.5 text-[11px]" },
      s.risk ? el("span", { class: `badge ${RISK[s.risk] || ""}`, text: `risk ${s.risk}` }) : null,
      el("span", { class: "badge font-mono", title: s.checksum, text: `sha256 ${s.checksum_short}` }),
      el("span", { class: `badge ${s.checks_failed ? "badge-bad" : "badge-ok"}`, text: s.checks_failed ? `${s.checks_failed} check(s) failed` : `${s.checks_total} checks ok` }),
      s.checks_warned ? el("span", { class: "badge badge-warn", text: `${s.checks_warned} warning(s)` }) : null,
      el("span", { class: "badge", text: s.usage_count ? `used ${s.usage_count}× · ${Math.round((s.success_rate || 0) * 100)}% ok` : "not used yet" }),
      s.last_used_at ? el("span", { class: "badge", text: `last ${timeAgo(s.last_used_at)}` }) : null),
    ...(s.verify_error ? [el("div", { class: "alert alert-error text-xs", text: s.verify_error })] : []));
  const actions = el("div", { class: "mt-auto flex flex-wrap gap-1.5" });
  const viewBtn = el("button", { class: "btn btn-sm", type: "button", text: "View", title: "Procedure, document, checks and manifest of this skill" });
  viewBtn.addEventListener("click", () => view(s.name));
  const readmeBtn = el("button", { class: "btn btn-sm", type: "button", text: "README", title: `Read what “${s.title}” does, when it is used, what it asks approval for and its limits` });
  readmeBtn.addEventListener("click", () => view(s.name, "README"));
  actions.append(viewBtn, readmeBtn);
  if (s.status === "loaded") actions.append(actionBtn("Unload", () => post(`/api/skills/${s.name}/unload`, `Unloaded ${s.title}`)));
  else if (s.status === "unloaded") actions.append(actionBtn("Load", () => post(`/api/skills/${s.name}/load`, `Loaded ${s.title}`), "btn-primary"));
  if (s.status !== "tampered") actions.append(actionBtn("Re-verify", () => verify(s)));
  if (s.status === "tampered" && s.builtin) actions.append(actionBtn("Re-trust…", () => retrust(s), "btn-danger"));
  if (s.status === "tampered" && !s.builtin) actions.append(actionBtn("Verify & import", () => importFile(`${s.name}.md`)));
  if (s.status === "loaded" || s.status === "unloaded") actions.append(actionBtn("Export…", () => exportSkill(s), "", true, "Download this skill as a standalone package you can share or put on GitHub"));
  if (!s.builtin) actions.append(actionBtn("Delete…", () => remove(s), "text-bad", true));
  node.append(actions);
  return node;
}

function actionBtn(label, fn, extra = "", ghost = false, title = null) {
  const b = el("button", { class: ghost ? `btn-ghost btn-xs ${extra}` : `btn btn-sm ${extra}`, type: "button", text: label, title });
  b.addEventListener("click", async () => { pressed = b; busy(b, true); try { await fn(); } finally { busy(b, false); } });
  return b;
}
let pressed = null; // the button of the action that runs: the answer is shown next to it

async function post(url, okMessage) {
  const { ok } = await saving(pressed, () => api.post(url, {}), { saved: okMessage });
  if (ok) refreshStats();
}

async function verify(s) {
  try {
    const res = await api.post(`/api/skills/${s.name}/verify`, {});
    toast(res.ok ? `${s.title}: all checks pass` : `${s.title}: ${res.skill.status}`, { level: res.ok ? "success" : "warn" });
    if (!res.ok) await dialog({ title: `${s.title} - check results`, body: checksList(res.skill.checks || []), tone: "warn", wide: true });
  } catch (e) { toast(e.message, { level: "error" }); }
}

async function retrust(s) {
  const ok = await confirmDialog(`Re-trust “${s.title}”?`, "The built-in skill file changed after its checksum was recorded. Re-trust it only if you made or reviewed this change. All checks run again and an approval dialog (with your password) follows.", { danger: true, okLabel: "Continue" });
  if (!ok) return;
  try { await api.post(`/api/skills/${s.name}/retrust`, {}); toast("Approval requested - confirm it with your password.", { level: "info" }); } catch (e) { toast(e.message, { level: "error" }); }
}

async function remove(s) {
  const ok = await confirmDialog(`Delete “${s.title}”?`, "The custom skill and its file will be deleted. An approval dialog with your password follows.", { danger: true, okLabel: "Continue" });
  if (!ok) return;
  try { await api.post(`/api/skills/${s.name}/delete`, {}); toast("Approval requested - confirm it with your password.", { level: "info" }); } catch (e) { toast(e.message, { level: "error" }); }
}

/* ------------------------------------------------------------------ README */
const WRITTEN_BY = {
  author: { cls: "badge-ok", text: "written by its author" },
  ai: { cls: "badge-brand", text: "generated · wording by the AI" },
  template: { cls: "badge-brand", text: "generated from the skill file" },
};

/** The README tab: who wrote it, what is wrong with it, the rendered text and "Regenerate README" (custom skills).
    It refreshes itself when the background job has written a new one. */
function readmePane(s) {
  const pane = el("div", {});
  const draw = (skill) => {
    const r = skill.readme || {};
    const by = WRITTEN_BY[r.by];
    const doc = el("div", { class: "prose-chat text-ink max-h-[52vh] overflow-y-auto pr-1" });
    if (r.markdown) setMarkdown(doc, reflow(r.markdown)); // core/md.js escapes everything first: a README can never add HTML
    else doc.append(el("p", { class: "text-ink-muted", text: "This skill has no README.md yet." }));
    const bar = el("div", { class: "flex flex-wrap items-center gap-2 mb-2" },
      by ? el("span", { class: `badge ${by.cls}`, text: by.text }) : null,
      el("span", { class: "text-xs text-ink-faint font-mono break-all", text: r.path || "" }));
    if (!skill.builtin) {
      bar.append(actionBtn("Regenerate README", () => regenerateReadme(skill), "", false,
        "Write this README again from the skill file and a fresh test run (with the AI model when it is available)"));
    }
    pane.replaceChildren(bar,
      ...(r.problems?.length ? [el("div", { class: "alert alert-warn text-xs mb-2", text: `This README does not follow the rules: ${r.problems.join("; ")}` })] : []),
      doc);
  };
  draw(s);
  const stop = onSync("skill", async (msg) => {
    if (!pane.isConnected) return stop?.(); // the dialog was closed
    if (msg.action !== "readme" || msg.id !== s.name) return;
    try { draw(await api.get(`/api/skills/${s.name}`)); } catch { /* the next open shows it */ }
  });
  return pane;
}

async function regenerateReadme(s) {
  const own = s.readme?.by === "author";
  if (own) {
    const ok = await confirmDialog(`Replace the README of “${s.title}”?`, "It was written by a person. The new text is generated from the skill file and replaces it; the old text is not kept.", { danger: true, okLabel: "Replace it" });
    if (!ok) return;
  }
  try {
    await api.post(`/api/skills/${s.name}/readme`, { overwrite: own });
    toast("Testing the skill and writing its README - it appears here when it is done.", { level: "info" });
  } catch (e) { toast(e.message, { level: "error" }); }
}

/* ------------------------------------------------------------------ export */
async function exportSkill(s) {
  let p;
  try { p = await api.get(`/api/skills/${s.name}/package`); } catch (e) { return toast(e.message, { level: "error" }); }
  const body = el("div", { class: "space-y-3 text-sm" },
    el("p", { text: "A folder that works on its own: share the zip, or put the folder on GitHub. Somebody else installs it with “Upload skill” on their Skills page, where it is scanned and tested like every upload." }),
    el("ul", { class: "divide-y divide-line" }, p.files.map((f) => el("li", { class: "py-1.5 flex flex-wrap items-center gap-2" },
      el("span", { class: "font-mono text-xs", text: f.name }),
      el("span", { class: "text-[11px] text-ink-faint", text: `${(f.size / 1024).toFixed(1)} KB` }),
      el("span", { class: "text-[11px] text-ink-faint font-mono", title: f.sha256, text: `sha256 ${f.sha256.slice(0, 12)}…` })))),
    s.builtin ? el("p", { class: "text-xs text-ink-muted", text: "This is the standalone version of a built-in skill: it runs the declared steps and asks before every risky one. An Elvin Ace that already has the skill refuses it." }) : null,
    ...(p.notes.length ? [el("div", { class: "alert alert-warn text-xs", text: p.notes.join(" ") })] : []),
    el("div", { class: "flex flex-wrap gap-2" },
      el("a", { class: "btn btn-primary btn-sm", href: `/api/skills/${encodeURIComponent(s.name)}/export`, download: p.zip, title: `Download ${p.zip}`, text: "Download the zip" }),
      el("a", { class: "btn btn-sm", href: "/help/skill-curation#publish-a-skill-on-its-own", title: "Step by step: put this skill on GitHub", text: "How to publish it" })));
  return dialog({ title: `Export “${s.title}”`, body, wide: true, actions: [{ label: "Close", value: true }] });
}

/* ------------------------------------------------------------------ detail */
function tabs(sections, active = "") {
  const start = Math.max(0, sections.findIndex(([label]) => label === active));
  const bar = el("div", { class: "flex flex-wrap gap-1 border-b border-line mb-3", role: "tablist" });
  const panes = el("div", {});
  sections.forEach(([label, node], i) => {
    const b = el("button", { class: `btn-ghost btn-xs ${i === start ? "text-brand-400" : ""}`, type: "button", role: "tab", text: label });
    const pane = el("div", { class: i === start ? "" : "hidden", role: "tabpanel" }, node);
    b.addEventListener("click", () => {
      [...panes.children].forEach((p) => p.classList.add("hidden"));
      [...bar.children].forEach((x) => x.classList.remove("text-brand-400"));
      pane.classList.remove("hidden");
      b.classList.add("text-brand-400");
    });
    bar.append(b);
    panes.append(pane);
  });
  return el("div", {}, bar, panes);
}

async function view(name, tab = "") {
  let s;
  try { s = await api.get(`/api/skills/${name}`); } catch (e) { return toast(e.message, { level: "error" }); }
  const doc = el("div", { class: "prose-chat text-ink max-h-[52vh] overflow-y-auto pr-1" });
  if (s.body) setMarkdown(doc, reflow(s.body));
  else doc.append(el("p", { class: "text-ink-muted", text: "The document is not shown because the file does not match its verified checksum (or is missing)." }));
  const m = s.manifest || {};
  const steps = el("ol", { class: "list-decimal pl-5 space-y-1.5 text-sm" }, (m.procedure || []).map((st) =>
    el("li", {}, el("span", { class: "font-medium", text: st.title }), " ",
      el("code", { text: st.tool }), st.confirm ? el("span", { class: "badge badge-warn ml-1", text: "asks approval" }) : null,
      st.when ? el("span", { class: "badge ml-1", text: `when ${st.when.var} ${st.when.op} ${st.when.value !== undefined ? JSON.stringify(st.when.value) : ""}` }) : null)));
  const safety = m.safety || {};
  const overview = el("div", { class: "space-y-3 text-sm" },
    el("p", { text: m.description || "" }),
    el("div", { class: "flex flex-wrap gap-1.5" },
      statusBadge(s.status), el("span", { class: `badge ${RISK[safety.risk] || ""}`, text: `risk ${safety.risk || "?"}` }),
      el("span", { class: "badge", text: `network ${safety.network || "?"}` }),
      safety.requires_password ? el("span", { class: "badge badge-warn", text: "password for risky steps" }) : null,
      el("span", { class: "badge", text: `max ${m.limits?.max_steps} steps · ${m.limits?.max_runtime_s}s · ${m.limits?.max_calls_per_hour}/h` })),
    el("div", {}, el("div", { class: "label mb-1", text: "Procedure" }), steps),
    el("div", {}, el("div", { class: "label mb-1", text: "Boundaries" }), el("ul", { class: "list-disc pl-5 text-ink-muted" }, (safety.boundaries || []).map((b) => el("li", { text: b })))),
    el("div", { class: "text-xs text-ink-faint break-all font-mono", text: `sha256 ${s.checksum} · ${s.path} · verified ${s.last_verified_at ? timeAgo(s.last_verified_at) : "never"}` }),
    m.disclaimer ? el("p", { class: "text-[11.5px] text-ink-faint", text: m.disclaimer }) : null);
  const manifest = el("pre", { class: "rounded-xl bg-surface-2 p-3 text-xs whitespace-pre-wrap break-all max-h-[52vh] overflow-auto", text: JSON.stringify(m, null, 2) });
  const raw = el("a", { title: "Read the skill file as text in a new tab", class: "chip", href: `/api/skills/${encodeURIComponent(s.name)}/raw`, target: "_blank", rel: "noopener", text: "Open the raw .md file" });
  await dialog({ title: `${s.title} · v${s.version}`, wide: true,
    body: el("div", {}, tabs([["Overview", overview], ["README", readmePane(s)], ["Document", doc], [`Checks (${(s.checks || []).length})`, checksList(s.checks)], ["Manifest", el("div", { class: "space-y-2" }, manifest, raw)]], tab)),
    actions: [{ label: "Close", value: true, kind: "primary" }] });
}

/* ------------------------------------------------------------------ upload / import */
/** The parts of an upload among the chosen files: one skill (.md) with its README.md and skill.json, or one .zip. */
function uploadParts(files) {
  const named = (name) => files.find((f) => f.name.toLowerCase() === name);
  const skills = files.filter((f) => f.name.toLowerCase().endsWith(".md") && f.name.toLowerCase() !== "readme.md");
  const pkg = named("skill.json");
  const own = skills.length > 1 ? skills.filter((f) => /^\uFEFF?---json/.test(f.head || "")) : skills;
  const zip = files.find((f) => f.name.toLowerCase().endsWith(".zip"));
  if (zip && files.length === 1) return { file: zip };
  if (own.length !== 1) return { error: own.length ? `Choose one skill at a time (${own.length} .md files found)` : "Choose a skill: its <skill-name>.md file, or the .zip of an exported skill" };
  return { file: own[0], readme: named("readme.md"), package: pkg };
}

/** A skill of the same kind exists: say which one, and offer to update it when it is a custom skill. */
async function showDuplicate(e, twin, files) {
  const actions = [{ label: "Close", value: false, kind: "ghost" }];
  if (!twin.duplicate_builtin) actions.push({ label: `Update “${twin.duplicate_title}” instead`, value: "update", kind: "primary" });
  const others = (e.body.report.errors || []).length > 1; // the full report only when there is more to fix
  const choice = await dialog({ title: "You already have a skill like this", message: twin.detail, body: others ? reportBody(e.body.report) : null, tone: "warn", wide: true, actions });
  if (choice === "update") await uploadFiles(files, twin.duplicate_of);
}

async function uploadFiles(files, update = "") {
  const page = $("#skills-page").dataset;
  const parts = uploadParts(files);
  if (parts.error) return toast(parts.error, { level: "warn" });
  const { file } = parts;
  const isZip = file.name.toLowerCase().endsWith(".zip");
  const max = isZip ? Number(page.maxZipMb || 4) * 1024 * 1024 : Number(page.maxKb || 64) * 1024;
  if (file.size > max) return toast(`The file is larger than ${isZip ? `${page.maxZipMb} MB` : `${max / 1024} KB`}`, { level: "warn" });
  const fd = new FormData();
  fd.append("file", file);
  if (parts.readme) fd.append("readme", parts.readme);
  if (parts.package) fd.append("package", parts.package);
  if (update) fd.append("update", update);
  fd.append("load", "true");
  const label = $("#upload-label");
  label.classList.add("opacity-60", "pointer-events-none");
  toast("Scanning and testing the skill…", { level: "info", timeout: 2500 });
  try {
    const res = await api.post("/api/skills/upload", fd);
    toast(`${res.skill.title} installed and ${res.skill.status}`, { level: "success" });
    await showReport(`Skill installed: ${res.skill.title}`, res.report, true);
    refreshStats();
  } catch (e) {
    const twin = (e.body?.report?.checks || []).find((c) => c.id === "duplicate" && !c.ok);
    if (twin) await showDuplicate(e, twin, files);
    else if (e.body?.report) await showReport("Skill refused", e.body.report, false);
    else toast(e.message, { level: "error" });
  } finally {
    label.classList.remove("opacity-60", "pointer-events-none");
  }
}

/** Files picked in an <input type=file>. A folder may hold several .md files: their first bytes tell the skill. */
async function pickFiles(input) {
  const folders = (f) => (f.webkitRelativePath || "").split("/").slice(1, -1);
  const files = [...(input.files || [])].filter((f) => !folders(f).some((d) => d.startsWith(".")))
    .sort((a, b) => folders(a).length - folders(b).length); // the folder's own README before one in a sub-folder
  input.value = "";
  for (const f of files.filter((x) => x.name.toLowerCase().endsWith(".md")).slice(0, 50)) f.head = await f.slice(0, 16).text();
  if (files.length) await uploadFiles(files);
}

async function importFile(filename) {
  try {
    const res = await api.post("/api/skills/import", { filename, load: true });
    toast(`${res.skill.title} verified and imported`, { level: "success" });
    await showReport(`Imported: ${res.skill.title}`, res.report, true);
  } catch (e) {
    if (e.body?.report) await showReport(`Not imported: ${filename}`, e.body.report, false);
    else toast(e.message, { level: "error" });
  }
  loadUntrusted();
  refreshStats();
}

async function loadUntrusted() {
  const section = $("#untrusted-section");
  const list = $("#untrusted-list");
  try {
    const res = await api.get("/api/skills/untrusted");
    section.classList.toggle("hidden", !res.items.length);
    list.replaceChildren(...res.items.map((f) => {
      const b = el("button", { title: "Check the file (format, safety rules, virus scan) and add the skill after your approval", class: "btn btn-sm ml-auto", type: "button", text: "Verify & import" });
      b.addEventListener("click", async () => { busy(b, true); try { await importFile(f.filename); } finally { busy(b, false); } });
      return el("div", { class: "flex items-center gap-3 py-2" },
        statusBadge("untrusted"),
        el("div", { class: "min-w-0" }, el("div", { class: "font-mono text-sm truncate", text: f.filename }),
          el("div", { class: "text-[11px] text-ink-faint", text: `${(f.size / 1024).toFixed(1)} KB · changed ${timeAgo(f.modified)}` })),
        b);
    }));
  } catch { section.classList.add("hidden"); }
}

/* ------------------------------------------------------------------ stats */
async function refreshStats() {
  const box = $("#skill-stats");
  try {
    const st = await api.get("/api/skills/stats");
    const chip = (label, value, status) => {
      const b = el("button", { class: `chip ${filters.status === status ? "border-brand-500/60 text-ink" : ""}`, type: "button" },
        el("span", { text: label }), el("span", { class: "font-semibold tabular-nums", text: String(value) }));
      b.addEventListener("click", () => { filters.status = filters.status === status ? "" : status; $("#skill-status").value = filters.status; skills.setParams(filters); refreshStats(); });
      return b;
    };
    box.replaceChildren(
      el("span", { class: "chip", text: `${st.total} skills · ${st.builtin} built-in · ${st.custom}/${st.max_custom} custom` }),
      chip("loaded", st.by_status.loaded, "loaded"), chip("unloaded", st.by_status.unloaded, "unloaded"),
      chip("invalid", st.by_status.invalid, "invalid"), chip("tampered", st.by_status.tampered, "tampered"),
      ...(st.untrusted ? [el("span", { class: "chip text-warn", text: `${st.untrusted} untrusted file(s)` })] : []));
  } catch { /* offline */ }
}

/* ------------------------------------------------------------------ repeated tasks */
function patternRow(p) {
  const row = el("div", { class: "card p-3 flex flex-wrap items-center gap-3 animate-fade" },
    el("div", { class: "min-w-0 flex-1" },
      el("div", { class: "text-sm truncate", text: `“${p.example}”` }),
      el("div", { class: "mt-0.5 text-[11px] text-ink-faint", text: `${p.count}× · ${p.steps.length ? `${p.steps.length} step(s) recorded: ${p.steps.map((s) => s.tool).join(" → ")}` : "no successful run recorded yet"} · last ${timeAgo(p.last_seen_at)}` })),
    el("span", { class: `badge ${p.status === "suggested" || p.status === "proposed" ? "badge-brand" : p.status === "failed" ? "badge-bad" : ""}`, text: p.status }));
  if (p.steps.length && ["tracking", "failed"].includes(p.status)) {
    row.append(actionBtn("Create skill", async () => {
      try { await api.post(`/api/skills/patterns/${p.id}/build`, {}); toast("Building the skill - you will see its test report for approval.", { level: "info" }); } catch (e) { toast(e.message, { level: "error" }); }
    }, "btn-primary"));
  }
  if (p.status !== "dismissed") {
    row.append(actionBtn("Dismiss", async () => {
      try { await api.post(`/api/skills/patterns/${p.id}/dismiss`, {}); } catch (e) { toast(e.message, { level: "error" }); }
    }, "", true));
  }
  return row;
}

/* ------------------------------------------------------------------ guide + tools */
async function openAuthoring() {
  try {
    const res = await api.get("/api/skills/authoring");
    const body = el("div", { class: "prose-chat text-ink max-h-[64vh] overflow-y-auto pr-1" });
    setMarkdown(body, res.markdown);
    await dialog({ title: "Skill authoring guide (for people and other LLMs)", body, wide: true, actions: [{ label: "Close", value: true, kind: "primary" }] });
  } catch (e) { toast(e.message, { level: "error" }); }
}

async function openTools() {
  try {
    const res = await api.get("/api/skills/tools");
    const rows = res.items.map((t) => el("tr", {},
      el("td", { class: "font-mono text-xs", text: t.name }),
      el("td", { class: "text-xs", text: [...t.required, ...t.optional.map((o) => `${o}?`)].join(", ") }),
      el("td", {}, t.approval ? el("span", { class: "badge badge-warn", text: "approval" }) : null),
      el("td", {}, el("span", { class: `badge ${t.loaded ? "badge-ok" : ""}`, text: t.loaded ? "loaded" : "not loaded" }))));
    const table = el("div", { class: "overflow-x-auto max-h-[60vh] overflow-y-auto" },
      el("table", { class: "w-full text-left text-sm" },
        el("thead", {}, el("tr", {}, ["Tool", "Arguments", "", "Status"].map((h) => el("th", { class: "py-1 pr-3 text-xs text-ink-faint", text: h })))),
        el("tbody", { class: "divide-y divide-line" }, rows)));
    await dialog({ title: "Tool catalogue", body: table, wide: true, actions: [{ label: "Close", value: true, kind: "primary" }] });
  } catch (e) { toast(e.message, { level: "error" }); }
}

/* ------------------------------------------------------------------ wiring */
const skills = liveList({ container: $("#skills-list"), url: "/api/skills", render: card, entity: "skill", params: filters, limit: 20, key: (s) => s.name, empty: "No skills registered yet - they appear after the first start." });
liveList({ container: $("#patterns-list"), url: "/api/skills/patterns", render: patternRow, entity: "task_pattern", limit: 10, empty: "No repeated tasks yet. Ask for the same kind of task a few times and suggestions appear here." });

$("#skill-search").addEventListener("input", debounce((e) => { filters.q = e.target.value.trim(); skills.setParams(filters); }, 250));
$("#skill-status").addEventListener("change", (e) => { filters.status = e.target.value; skills.setParams(filters); refreshStats(); });
$("#skill-kind").addEventListener("change", (e) => { filters.kind = e.target.value; skills.setParams(filters); });
$("#skill-file").addEventListener("change", (e) => pickFiles(e.target));
$("#skill-folder").addEventListener("change", (e) => pickFiles(e.target));
$("#open-authoring").addEventListener("click", openAuthoring);
$("#open-tools").addEventListener("click", openTools);
onSync("skill", debounce(() => { refreshStats(); loadUntrusted(); }, 400));

refreshStats();
loadUntrusted();

/* ------------------------------------------------------------------ right-click menus (menus.js) */
contextMenu($("#skills-list"), "[data-key]", (node) => {
  const s = shown.get(node.dataset.key);
  if (!s) return null;
  const loadable = s.status === "loaded" || s.status === "unloaded";
  return [
    { label: "Info", icon: "info", action: () => view(s.name) },
    { label: "README", icon: "info", action: () => view(s.name, "README") },
    { label: "Export as a package…", icon: "open", disabled: !loadable, reason: `A ${s.status} skill cannot be exported - verify it first.`, action: () => exportSkill(s) },
    { label: "Loaded", icon: "power", checked: s.status === "loaded", disabled: !loadable,
      reason: `A ${s.status} skill cannot be loaded - re-verify it first.`,
      action: () => post(`/api/skills/${s.name}/${s.status === "loaded" ? "unload" : "load"}`, `${s.status === "loaded" ? "Unloaded" : "Loaded"} ${s.title}`) },
    s.status !== "tampered" ? { label: "Verify", icon: "shield", action: () => verify(s) } : null,
    s.status === "tampered" && s.builtin ? { label: "Re-trust…", icon: "shield", danger: true, action: () => retrust(s) } : null,
    s.status === "tampered" && !s.builtin ? { label: "Verify & import", icon: "shield", action: () => importFile(`${s.name}.md`) } : null,
    { label: "Open the raw .md file", icon: "open", href: `/api/skills/${encodeURIComponent(s.name)}/raw`, newTab: true },
    { label: "Copy name", icon: "copy", action: () => copyText(s.name, "Skill name") },
    "-",
    { label: "Delete…", icon: "trash", danger: true, disabled: !!s.builtin, reason: "Built-in skills are permanent - unload it instead.", action: () => remove(s) },
  ];
}, { title: (node) => shown.get(node.dataset.key)?.title || "Skill" });
contextMenu($("#skills-list"), null, (root, e) => (e.target.closest("[data-key]") ? null : [
  { label: "Upload a skill (.md or .zip)…", icon: "upload", action: () => $("#skill-file").click() },
  { label: "Skill curation guide", icon: "info", href: "/help/skill-curation" },
  { label: "Skill authoring guide", icon: "info", action: openAuthoring },
  { label: "Tool catalogue", icon: "list", action: openTools },
  "-",
  { label: "Refresh", icon: "refresh", action: () => { skills.reload(); refreshStats(); } },
]), { title: "Skills" });
