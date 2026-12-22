/*! Elvin Ace - Settings → AI models the assistant can command: register API models (OpenAI-compatible / Anthropic),
    CLI agents on paired devices and desktop chat apps, with quick-add presets. API keys are write-only. */
import { api } from "../core/api.js";
import { $, $$, confirmDialog, el, timeAgo, toast, smooth } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { saving } from "../core/saving.js";

const form = $("#model-form");
const HELP = {
  api: "Local endpoints (localhost or your LAN, e.g. Ollama at http://127.0.0.1:11434/v1) answer without a dialog. Cloud endpoints are checked by the SSRF guard and every prompt to them asks you first.",
  cli: "Runs on a paired device without a shell: the prompt is one argument ({prompt}) or standard input, inside the allowed folder and the device's own policy. Every run asks you first. Claude Code works today; other CLIs need a device agent with the run_cli action.",
  app: "Elvin types the prompt into the app's window and reads the reply (needs the device.operate tool). Every prompt asks you first.",
};
let editing = null;
let presets = [];

function showKind() {
  const kind = form.elements.kind.value;
  $$("[data-kind]", form).forEach((n) => n.classList.toggle("hidden", !n.dataset.kind.split(" ").includes(kind)));
  $("#kind-help").textContent = HELP[kind] || "";
}

function resetForm() {
  editing = null;
  form.reset();
  form.elements.enabled.checked = true;
  $("#form-title").textContent = "Add a model";
  $("#model-save").textContent = "Add model";
  $("#model-cancel").classList.add("hidden");
  $("#model-clear-key").classList.add("hidden");
  form.elements.api_key.placeholder = "optional";
  showKind();
}

function fill(item) {
  const f = form.elements;
  for (const name of ["name", "description", "kind", "provider", "base_url", "model", "command", "prompt_via", "folder", "app", "device", "timeout_s"]) {
    if (f[name] && item[name] !== undefined && item[name] !== null) f[name].value = item[name];
  }
  f.aliases.value = (item.aliases || []).join(", ");
  f.enabled.checked = item.enabled !== false;
  f.api_key.value = "";
  showKind();
}

function startEdit(item) {
  resetForm();
  editing = item;
  fill(item);
  $("#form-title").textContent = `Edit ${item.name}`;
  $("#model-save").textContent = "Save changes";
  $("#model-cancel").classList.remove("hidden");
  $("#model-clear-key").classList.toggle("hidden", !item.has_key);
  form.elements.api_key.placeholder = item.has_key ? "a key is saved - type a new one to replace it" : "optional";
  form.scrollIntoView({ behavior: smooth(), block: "start" });
}

function body() {
  const f = form.elements;
  const kind = f.kind.value;
  const data = { name: f.name.value.trim(), aliases: f.aliases.value, description: f.description.value.trim(), kind,
    timeout_s: Number(f.timeout_s.value) || undefined, enabled: f.enabled.checked };
  if (kind === "api") Object.assign(data, { provider: f.provider.value, base_url: f.base_url.value.trim(), model: f.model.value.trim() });
  if (kind === "cli") Object.assign(data, { command: f.command.value.trim(), prompt_via: f.prompt_via.value, folder: f.folder.value.trim(), device: f.device.value.trim() || "this device" });
  if (kind === "app") Object.assign(data, { app: f.app.value.trim(), device: f.device.value.trim() || "this device" });
  if (kind === "api" && f.api_key.value.trim()) data.api_key = f.api_key.value.trim();
  return data;
}

const SCOPE = { local: ["badge badge-ok", "local - no dialog"], cloud: ["badge badge-warn", "cloud - asks first"],
  device: ["badge badge-warn", "device - asks first"], app: ["badge badge-warn", "app - asks first"] };

function row(item) {
  const [cls, label] = SCOPE[item.scope] || ["badge", item.scope];
  const edit = el("button", { title: "Change this model's settings", class: "btn-ghost btn-xs", type: "button", text: "Edit" });
  edit.addEventListener("click", () => startEdit(item));
  const toggle = el("button", { title: item.enabled ? "Keep the entry, but do not use it" : "Let Elvin use this model again", class: "btn-ghost btn-xs", type: "button", text: item.enabled ? "Turn off" : "Turn on" });
  toggle.addEventListener("click", async () => {
    const { ok } = await saving(toggle, () => api.patch(`/api/ai-models/${item.id}`, { enabled: !item.enabled }), { saved: item.enabled ? "Turned off" : "Turned on" });
    if (ok) list.reload();
  });
  const check = el("button", { title: "Test whether the model can be reached", class: "btn-ghost btn-xs", type: "button", text: "Check" });
  check.addEventListener("click", async () => {
    check.disabled = true;
    try {
      const r = await api.post(`/api/ai-models/${item.id}/check`, {});
      toast(`${item.name}: ${r.detail}`, { level: r.ok ? "success" : "warn", timeout: 7000 });
    } catch (e) { toast(e.message, { level: "error" }); }
    finally { check.disabled = false; }
  });
  const remove = el("button", { title: "Delete this entry and its key (asks first)", class: "btn-ghost btn-xs text-bad", type: "button", text: "Remove" });
  remove.addEventListener("click", async () => {
    if (!(await confirmDialog(`Remove “${item.name}”?`, "The assistant can no longer ask this model. Its saved API key is deleted too.", { danger: true, okLabel: "Remove" }))) return;
    try { await api.del(`/api/ai-models/${item.id}`); toast(`${item.name} removed`, { level: "success" }); list.reload(); if (editing?.id === item.id) resetForm(); }
    catch (e) { toast(e.message, { level: "error" }); }
  });
  return el("div", { class: "py-3 flex flex-wrap items-center gap-2 text-sm" },
    el("span", { class: item.enabled ? "badge badge-ok" : "badge", text: item.enabled ? "● on" : "○ off" }),
    el("span", { class: "font-medium", text: item.name }),
    el("span", { class: "chip", text: item.kind }),
    el("span", { class: cls, text: label }),
    item.has_key ? el("span", { class: "badge", text: "key saved" }) : null,
    el("span", { class: "ml-auto text-xs text-ink-faint", text: item.last_used_at ? `used ${timeAgo(item.last_used_at)}` : "never used" }),
    check, edit, toggle, remove,
    el("span", { class: "basis-full text-xs text-ink-muted", text: `${item.description || "No description yet."} · ${item.where}` + ((item.aliases || []).length ? ` · aliases: ${item.aliases.join(", ")}` : "") }));
}

const list = liveList({ container: $("#models-list"), url: "/api/ai-models", render: row, entity: "ai_model", limit: 30,
  empty: "No AI models yet - pick a preset below or fill in the form.",
  onLoaded: (r) => { $("#models-count").textContent = r && r.total != null ? `${r.total} registered` : ""; } });

form.elements.kind.addEventListener("change", showKind);
$("#model-cancel").addEventListener("click", resetForm);
$("#model-clear-key").addEventListener("click", async () => {
  if (!editing) return;
  if (!(await confirmDialog(`Remove the saved key of “${editing.name}”?`, "Calls to this model then go out without a key.", { okLabel: "Remove key" }))) return;
  const { ok } = await saving($("#model-clear-key"), () => api.patch(`/api/ai-models/${editing.id}`, { clear_key: true }), { saved: "Key removed" });
  if (ok) { resetForm(); list.reload(); }
});
form.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const { ok } = await saving($("#model-save"), async () => {
    const data = body();
    return editing ? api.patch(`/api/ai-models/${editing.id}`, data) : api.post("/api/ai-models", data);
  }, { saved: (r) => `${r.item.name} saved (${r.item.where})` });
  if (ok) { resetForm(); list.reload(); }
});

async function loadPresets() {
  try { presets = (await api.get("/api/ai-models/presets")).items || []; }
  catch { presets = []; }
  $("#preset-list").replaceChildren(...presets.map((p) => {
    const b = el("button", { title: `Fill in the form for ${p.label}`, class: "chip", type: "button", text: `+ ${p.label}` });
    b.addEventListener("click", () => { resetForm(); fill({ ...p, enabled: true }); form.elements.name.focus(); });
    return b;
  }));
}

resetForm();
loadPresets();
