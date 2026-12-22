/*! Elvin Ace - code-history.js: versions of a project - verify the hash chain (tamper detection), diff any two
    versions (or a version and the current files), restore (a restore that removes files needs the password) and
    the per-project history switch: turning it off asks first and keeps every version unless the user also picks
    "delete the versions" (password + typed DELETE). */
import { api } from "../core/api.js";
import { $, confirmDialog, dialog, el, fmtBytes, promptDialog, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { onSync } from "../core/realtime.js";
import { askPassword, page, renderDiff, toastError } from "./code-common.js";

const P = page();
const state = { a: null, b: null, versions: new Map(), setting: null };

function versionRow(v) {
  state.versions.set(v.id, v);
  const verify = v.verify_ok === true ? el("span", { class: "badge badge-ok", text: "verified" }) :
    v.verify_ok === false ? el("span", { class: "badge badge-bad", text: "TAMPERED" }) : null;
  const row = el("button", { type: "button", class: "w-full text-left rounded-xl px-2.5 py-2 hover:bg-surface-2 transition border border-transparent", role: "listitem", dataset: { id: String(v.id) } },
    el("div", { class: "flex items-center gap-2" },
      el("span", { class: "font-mono text-xs text-brand-400", text: `v${v.version_no}` }),
      el("span", { class: "text-sm truncate min-w-0 flex-1", text: v.label || "version" }), verify),
    el("div", { class: "text-[11px] text-ink-faint flex flex-wrap gap-x-2" },
      el("span", { text: new Date(v.stamp || v.created_at).toLocaleString() }),
      el("span", { text: `${v.file_count} files · ${fmtBytes(v.total_bytes)}` }),
      el("span", { text: v.author }),
      el("span", { class: "font-mono", title: v.chain_hash, text: `#${String(v.chain_hash).slice(0, 10)}` })));
  row.addEventListener("click", () => pick(v.id));
  paint(row);
  return row;
}

function paint(row) {
  const id = Number(row.dataset.id);
  row.classList.toggle("border-brand-500", id === state.a);
  row.classList.toggle("bg-brand-500/10", id === state.a);
  row.classList.toggle("border-accent", id === state.b);
}

function repaint() {
  document.querySelectorAll("#versions [data-id]").forEach(paint);
  const a = state.versions.get(state.a);
  const b = state.b === "current" ? "current files" : state.versions.get(state.b);
  $("#compare-label").textContent = a ? `A = v${a.version_no}${b ? ` · B = ${typeof b === "string" ? b : `v${b.version_no}`}` : " · now pick B"}` : "Select a version (A), then another one or “current files” (B).";
  $("#btn-vs-current").disabled = !a;
  $("#btn-restore").disabled = !a;
}

async function pick(id) {
  if (state.a === null || (state.a !== null && state.b !== null)) { state.a = id; state.b = null; }
  else if (id === state.a) { state.a = null; }
  else { state.b = id; }
  repaint();
  if (state.a !== null && state.b !== null) await showDiff();
}

async function showDiff() {
  const a = state.versions.get(state.a);
  if (!a) return;
  const vb = state.b === "current" ? null : state.versions.get(state.b);
  // older version on the left
  let left = a.id;
  let right = state.b === "current" ? null : state.b;
  if (vb && vb.version_no < a.version_no) { left = vb.id; right = a.id; }
  $("#diff").replaceChildren(el("div", { class: "skeleton h-40" }));
  try {
    const d = await api.get(`/api/code/projects/${P.projectId}/diff?a=${left}${right ? `&b=${right}` : ""}`);
    $("#diff-summary").textContent = `${d.changed.length} changed · ${d.added.length} added · ${d.removed.length} removed${d.truncated ? " · (diff truncated)" : ""}`;
    $("#diff").replaceChildren(renderDiff(d.diff, { maxHeight: "62vh" }));
  } catch (e) { $("#diff").replaceChildren(); toastError(e); }
}

$("#btn-vs-current").addEventListener("click", () => { state.b = "current"; repaint(); showDiff(); });

$("#btn-restore").addEventListener("click", async () => {
  const v = state.versions.get(state.a);
  if (!v) return;
  let plan;
  try { plan = await api.get(`/api/code/versions/${v.id}/restore-plan`); } catch (e) { toastError(e); return; }
  if (!plan.write_count && !plan.delete_count) { toast(`The files already match v${v.version_no}.`, { level: "info" }); return; }
  const msg = `${plan.write_count} file(s) will be written` + (plan.delete_count ? ` and ${plan.delete_count} removed (${plan.deletes.slice(0, 5).join(", ")}${plan.delete_count > 5 ? "…" : ""})` : "") + ". The current state is saved as a version first.";
  let password = "";
  if (plan.needs_password) {
    password = await askPassword(`Restore v${v.version_no}?`, `${msg}\n\nThis restore removes files, so your password is required.`, "Restore");
    if (!password) return;
  } else if (!(await confirmDialog(`Restore v${v.version_no}?`, msg, { okLabel: "Restore" }))) return;
  try {
    const r = await api.post(`/api/code/versions/${v.id}/restore`, { password });
    toast(`Restored v${r.restored_version}: ${r.written.length} written, ${r.deleted.length} removed.`, { level: "success" });
  } catch (e) { toastError(e, "Not restored"); }
});

$("#btn-verify").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  const box = $("#verify-result");
  try {
    const r = await api.post(`/api/code/projects/${P.projectId}/verify`, {});
    box.className = `alert ${r.ok ? "alert-success" : "alert-error"} animate-fade`;
    box.replaceChildren(el("div", { class: "font-medium", text: r.ok ? `✓ All ${r.checked} version(s) verified: hashes, chain links, local manifest copies and every blob.` : `✗ ${r.problems.length} problem(s) found - history was modified outside Elvin` }),
      ...(r.problems || []).slice(0, 20).map((p) => el("div", { class: "text-xs break-all", text: p })));
    list.reload();
  } catch (err) { toastError(err); } finally { btn.disabled = false; }
});

$("#btn-snapshot").addEventListener("click", async () => {
  const label = await promptDialog("Save point", { label: "Label", value: "manual save point", okLabel: "Save" });
  if (!label) return;
  try { const r = await api.post(`/api/code/projects/${P.projectId}/snapshot`, { label }); toast(`Saved v${r.version?.version_no}`, { level: "success" }); } catch (e) { toastError(e); }
});

const list = liveList({ container: $("#versions"), url: `/api/code/projects/${P.projectId}/versions`, render: versionRow,
  entity: "code_version", limit: 30, empty: "No versions yet - they appear after the first save or approved step.",
  onLoaded: (p) => { $("#version-total").textContent = p.total !== null && p.total !== undefined ? `${p.total} version(s)` : ""; repaint(); } });

/* ------------------------------------------------------------------ history switch */
const toggle = $("#history-toggle");

function applySetting(s) {
  state.setting = s;
  toggle.checked = Boolean(s.enabled);
  toggle.disabled = false;
  const box = $("#history-off");
  box.classList.toggle("hidden", Boolean(s.enabled));
  if (s.enabled) return;
  box.replaceChildren(
    el("div", { class: "font-medium", text: "Version history is off for this project" }),
    el("p", { class: "text-[13px] text-ink-muted", text: `No version is saved after saves, uploads or Elvin's steps. Safety copies (the start of every task, before a restore and before deleting files) and save points you make are still kept. ${s.versions} existing version(s) are kept.` }),
    s.versions ? el("button", { title: "Delete every saved version of this project (asks first)", type: "button", class: "btn btn-sm btn-danger mt-1", onclick: () => deleteVersions() }, "Delete the existing versions…") : null);
}

async function loadSetting() {
  try { applySetting(await api.get(`/api/code/projects/${P.projectId}/history-setting`)); } catch (e) { toastError(e); }
}

async function deleteVersions() {
  const n = state.setting?.versions ?? 0;
  const r = await dialog({ title: `Delete all ${n} version(s) of ${P.name}?`, tone: "warn",
    message: "This cannot be undone: every saved version and its stored file copies are removed (the project files themselves are not touched). Enter your password and type DELETE.",
    input: { label: "Your password", type: "password", required: true }, confirmText: "DELETE",
    actions: [{ label: "Keep the versions", value: false, kind: "ghost" }, { label: "Delete the versions", value: true, kind: "danger" }] });
  if (!r || typeof r !== "object") { toast("The existing versions were kept.", { level: "info" }); return; }
  try {
    const res = await api.post(`/api/code/projects/${P.projectId}/versions/delete-all`, { password: r.value, confirm: r.confirm });
    toast(res.message, { level: "success" });
    state.a = null;
    state.b = null;
    $("#diff").replaceChildren();
    $("#diff-summary").textContent = "";
    list.reload();
    loadSetting();
  } catch (e) { toastError(e, "No version was deleted"); }
}

toggle.addEventListener("change", async () => {
  const wantOn = toggle.checked;
  toggle.checked = !wantOn; // only the server's answer changes the switch
  if (wantOn) {
    try {
      const r = await api.post(`/api/code/projects/${P.projectId}/history-setting`, { enabled: true });
      applySetting(r);
      toast(r.message, { level: "success" });
    } catch (e) { toastError(e); }
    return;
  }
  const n = state.setting?.versions ?? 0;
  const actions = [{ label: "Cancel", value: false, kind: "ghost" }];
  if (n) actions.push({ label: "Turn off and delete the versions…", value: "delete", kind: "danger" });
  actions.push({ label: n ? `Turn off, keep the ${n} version(s)` : "Turn off", value: "keep", kind: "primary" });
  const choice = await dialog({ title: "Turn version history off?", tone: "warn", actions,
    message: `Elvin stops saving a timestamped version after every save, upload and approved step of ${P.name}. Safety copies (the start of every task, before a restore and before deleting files) are still kept, so Stop and Retry keep working.` +
      (n ? `\n\nThe ${n} existing version(s) are kept unless you choose to delete them.` : "") });
  if (choice !== "keep" && choice !== "delete") return;
  try {
    const r = await api.post(`/api/code/projects/${P.projectId}/history-setting`, { enabled: false, confirm: true });
    applySetting(r);
    toast(r.message, { level: "success" });
  } catch (e) { toastError(e); return; }
  if (choice === "delete") await deleteVersions();
});

onSync("code_history", ({ data }) => { if (data?.project_id === P.projectId) loadSetting(); });
loadSetting();
