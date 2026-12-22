/*! Elvin Ace - Settings page: theme, default effort, notification sound/voice, wellbeing sensitivities, API keys
    (shown once), integrations, features, limits and the GLOBAL RESET (password + CONFIRM + "absolutely sure"). */
import { api } from "../core/api.js";
import { $, $$, confirmDialog, dialog, el, timeAgo, toast } from "../core/ui.js";
import { onSync } from "../core/realtime.js";
import { liveList } from "../core/list.js";
import { saving } from "../core/saving.js";

const root = $("#settings-root");
const CONFIRM = root?.dataset.confirmWord || "CONFIRM";
let sensitivities = [];
let savedSens = "[]";

/* ------------------------------------------------------------------ appearance + effort */
function applyTheme(theme) {
  const html = document.documentElement;
  html.dataset.theme = theme;
  const dark = theme === "dark" || (theme === "system" && matchMedia("(prefers-color-scheme: dark)").matches);
  html.classList.toggle("dark", dark);
  document.cookie = `theme=${theme}; path=/; max-age=${3600 * 24 * 365}; samesite=lax`;
}
function selectRadio(groupSel, value) {
  $$(`${groupSel} [data-value]`).forEach((b) => b.setAttribute("aria-checked", String(b.dataset.value === value)));
}
const savePrefs = (control, body, opts) => saving(control, () => api.patch("/api/settings/prefs", body), opts);
$$("#theme-group [data-value]").forEach((b) => b.addEventListener("click", () => {
  const before = document.documentElement.dataset.theme;
  selectRadio("#theme-group", b.dataset.value);
  applyTheme(b.dataset.value);
  savePrefs(b, { theme: b.dataset.value }, { undo: () => { selectRadio("#theme-group", before); applyTheme(before); } });
}));
$$("#effort-group [data-value]").forEach((b) => b.addEventListener("click", () => {
  const before = $("#effort-group [aria-checked=true]")?.dataset.value;
  selectRadio("#effort-group", b.dataset.value);
  savePrefs(b, { default_effort: b.dataset.value }, { undo: () => selectRadio("#effort-group", before) });
}));

/* ------------------------------------------------------------------ notifications */
function renderPermission() {
  const state = $("#desktop-state");
  const button = $("#desktop-allow");
  if (!("Notification" in window)) { state.textContent = "Desktop notifications are not supported by this browser."; button.classList.add("hidden"); return; }
  const p = Notification.permission;
  state.textContent = `Desktop notifications: ${p === "granted" ? "allowed on this device" : p === "denied" ? "blocked in this browser's site settings" : "not decided yet"}`;
  button.classList.toggle("hidden", p !== "default");
}
$("#desktop-allow").addEventListener("click", async () => { await Notification.requestPermission(); renderPermission(); });
["sound", "speak"].forEach((k) => $(`#notif-${k}`).addEventListener("change", ({ target }) => savePrefs(target,
  { notifications: { [k]: target.checked } }, { undo: () => { target.checked = !target.checked; } })));

/* ------------------------------------------------------------------ links and videos */
function renderLinkPreviews({ enabled, per_message: max }) {
  const box = $("#link-previews");
  box.checked = enabled && max !== 0;
  box.disabled = max === 0;
  if (max !== undefined) $("#link-previews-max").textContent = max ? `At most ${max} under one reply.` : "Switched off in .env (LIMIT_LINK_PREVIEWS_PER_MESSAGE=0).";
}
$("#link-previews").addEventListener("change", ({ target }) => saving(target, () => api.put("/api/settings/link-previews", { enabled: target.checked }),
  { undo: () => { target.checked = !target.checked; } }));
api.get("/api/settings/link-previews").then(renderLinkPreviews).catch((e) => toast(e.message, { level: "error" }));

/* ------------------------------------------------------------------ wellbeing */
function renderSens() {
  $("#sens-chips").replaceChildren(...(sensitivities.length ? sensitivities.map((s) => {
    const x = el("button", { title: `Remove “${s}” from the list`, type: "button", class: "text-ink-faint hover:text-bad", "aria-label": `Remove ${s}`, text: "✕" });
    x.addEventListener("click", () => { sensitivities = sensitivities.filter((v) => v !== s); renderSens(); });
    return el("span", { class: "chip" }, s, x);
  }) : [el("span", { class: "text-sm text-ink-muted", text: "None set." })]));
  $("#sens-save").disabled = JSON.stringify(sensitivities) === savedSens;
}
$("#sens-form").addEventListener("submit", (e) => {
  e.preventDefault();
  e.stopPropagation();  // JS-handled: core/boot.js would disable the submit button for good
  const v = $("#sens-input").value.trim().toLowerCase().replace(/\s+/g, " ");
  if (!v) return;
  if (!sensitivities.includes(v)) sensitivities.push(v);
  $("#sens-input").value = "";
  renderSens();
});
$("#sens-save").addEventListener("click", async (e) => {
  const { ok, value } = await saving(e.currentTarget, () => api.put("/api/settings/wellbeing", { sensitivities }));
  if (!ok) return;
  sensitivities = value.sensitivities;
  savedSens = JSON.stringify(sensitivities);
  renderSens();
});
$("#sens-detected").addEventListener("click", async () => {
  const box = $("#sens-detected-list");
  if (!box.classList.contains("hidden")) { box.classList.add("hidden"); return; }
  try {
    const r = await api.get("/api/settings/wellbeing?reveal=true");
    box.replaceChildren(r.detected.length
      ? el("p", {}, "From what you shared in chats: ", ...r.detected.map((d) => el("span", { class: "chip mx-0.5", text: d })),
        el("span", { class: "block text-xs text-ink-faint mt-1", text: "These are already used. Delete the health memory on the Memory page to remove one." }))
      : el("p", { class: "text-ink-muted", text: "Nothing detected from your health memories." }));
    box.classList.remove("hidden");
  } catch (e) { toast(e.message, { level: "error" }); }
});

/* ------------------------------------------------------------------ API keys */
function keyRow(k) {
  const revoke = !k.revoked ? el("button", { title: "The key stops working at once. It stays in the list", class: "btn-ghost btn-xs text-bad", type: "button", text: "Revoke" }) : null;
  revoke?.addEventListener("click", async () => {
    if (!(await confirmDialog(`Revoke “${k.name}”?`, "Apps using this key stop working immediately. This cannot be undone.", { danger: true, okLabel: "Revoke key" }))) return;
    try { await api.post(`/api/settings/api-keys/${k.id}/revoke`, {}); toast("Key revoked.", { level: "success" }); } catch (e) { toast(e.message, { level: "error" }); }
  });
  const remove = k.revoked ? el("button", { title: "Remove the revoked key from the list", class: "btn-ghost btn-xs", type: "button", text: "Remove" }) : null;
  remove?.addEventListener("click", async () => {
    if (!(await confirmDialog(`Remove “${k.name}” from the list?`, "The key is already revoked; this only removes it from the list.", { okLabel: "Remove" }))) return;
    try { await api.del(`/api/settings/api-keys/${k.id}`); } catch (e) { toast(e.message, { level: "error" }); }
  });
  return el("div", { class: "py-2.5 flex flex-wrap items-center gap-2 text-sm" },
    el("span", { class: k.revoked ? "badge badge-bad" : "badge badge-ok", text: k.revoked ? "✕ revoked" : "● active" }),
    el("span", { class: "font-medium", text: k.name }),
    el("code", { class: "text-xs text-ink-muted", text: `${k.prefix}…` }),
    el("span", { class: "ml-auto text-xs text-ink-faint", text: `created ${timeAgo(k.created_at)} · last used ${k.last_used_at ? timeAgo(k.last_used_at) : "never"}` }),
    revoke, remove);
}
liveList({ container: $("#key-list"), url: "/api/settings/api-keys", render: keyRow, entity: "api_key", limit: 20,
  empty: "No API keys yet." });
$("#api-base").textContent = `${location.origin}/v1`;

async function copy(text) {
  try { await navigator.clipboard.writeText(text); toast("Copied.", { level: "success" }); } catch { toast("Copy failed - select the text and copy it by hand.", { level: "warn" }); }
}
$("#key-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  e.stopPropagation();
  const name = $("#key-name").value.trim();
  if (!name) return;
  let r;
  try { r = await api.post("/api/settings/api-keys", { name }); } catch (err) { toast(err.message, { level: "error" }); return; }
  $("#key-name").value = "";
  const keyBox = el("code", { class: "block break-all rounded-xl bg-surface-2 p-3 text-sm select-all", text: r.key });
  const sample = `curl ${r.base_url}/chat/completions \\\n  -H "Authorization: Bearer ${r.key}" -H "Content-Type: application/json" \\\n  -d '{"model": "elvin-auto", "messages": [{"role": "user", "content": "Hello"}]}'`;
  const copyBtn = el("button", { title: "Copy the key. It is shown only this once", class: "btn btn-sm", type: "button", text: "Copy key" });
  copyBtn.addEventListener("click", () => copy(r.key));
  await dialog({ title: `API key “${r.item.name}” created`, tone: "warn", wide: true, dismissable: false,
    body: el("div", { class: "space-y-3" }, el("p", { class: "text-warn", text: r.notice }), keyBox, copyBtn,
      el("p", { class: "text-xs", text: "Example:" }), el("pre", { class: "rounded-xl bg-[#0b0d14] text-[#dfe3f0] p-3 text-xs whitespace-pre-wrap break-all", text: sample })),
    actions: [{ label: "I copied it", value: true, kind: "primary" }] });
  loadSettings();
});

/* ------------------------------------------------------------------ integrations, features, limits */
function okBadge(ok, yes = "configured", no = "not configured") {
  return el("span", { class: ok ? "badge badge-ok" : "badge", text: ok ? `● ${yes}` : `○ ${no}` });
}
async function loadSettings() {
  let s;
  try { s = await api.get("/api/settings"); } catch (e) { toast(e.message, { level: "error" }); return; }
  selectRadio("#theme-group", s.prefs.theme);
  selectRadio("#effort-group", s.prefs.default_effort);
  $("#notif-sound").checked = !!s.prefs.notifications.sound;
  $("#notif-speak").checked = !!s.prefs.notifications.speak;
  sensitivities = [...s.wellbeing.sensitivities];
  savedSens = JSON.stringify(sensitivities);
  renderSens();
  $("#keys-count").textContent = `${s.api_keys.active}/${s.api_keys.max} active`;
  $("#integration-list").replaceChildren(...s.integrations.map((i) => el("li", { class: "py-2 flex flex-wrap items-center gap-2" },
    okBadge(i.configured), el("span", { class: "font-medium", text: i.label }), el("span", { class: "basis-full sm:basis-auto sm:ml-auto text-xs text-ink-muted", text: i.detail }))));
  $("#feature-list").replaceChildren(...Object.entries(s.features).map(([name, f]) => el("li", { class: "py-2 flex flex-wrap items-center gap-2" },
    okBadge(f.available, "available", "unavailable"), el("span", { class: "font-medium capitalize", text: name }),
    el("span", { class: "text-xs text-ink-faint", text: f.state ? `runtime ${f.runtime}: ${f.state}` : "" }),
    f.reason ? el("span", { class: "basis-full text-xs text-ink-muted", text: f.reason }) : null)));
  $("#limit-list").replaceChildren(...Object.entries(s.limits).map(([k, v]) => el("div", { class: "flex justify-between gap-3 border-b border-line/60 py-1" },
    el("span", { class: "text-ink-muted", text: k.replaceAll("_", " ") }), el("span", { class: "tabular-nums font-medium", text: Number(v).toLocaleString() }))));
}

/* ------------------------------------------------------------------ global reset */
$("#reset-btn").addEventListener("click", async () => {
  const deleteFiles = $("#reset-files").checked;
  const first = await dialog({
    title: "Reset Elvin Ace?", tone: "warn", dismissable: false,
    message: `Step 1 of 2. Everything in the database will be deleted on every device. ${deleteFiles ? "Workspace files will be moved to the recycle folder." : "Files on disk are kept and registered again (virus-scanned and indexed) right after the reset."}`,
    input: { label: "Your account password", type: "password", required: true }, confirmText: CONFIRM,
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Continue", value: true, kind: "danger" }],
  });
  if (!first || typeof first !== "object") return;
  let check;
  try { check = await api.post("/api/settings/reset/check", { password: first.value, confirm_text: first.confirm.trim() }); } catch (e) {
    toast(e.message, { level: "error", title: "Reset refused" });
    return;
  }
  const counts = Object.entries(check.counts).sort((a, b) => b[1] - a[1]);
  const body = el("div", { class: "space-y-3" },
    el("p", { class: "text-ink", text: `This permanently deletes ${check.rows.toLocaleString()} rows in ${check.tables} tables. There is no undo.` }),
    counts.length ? el("ul", { class: "max-h-48 overflow-y-auto rounded-xl border border-line divide-y divide-line text-xs" },
      ...counts.map(([t, n]) => el("li", { class: "flex justify-between px-3 py-1.5" }, el("span", { text: t }), el("span", { class: "tabular-nums", text: n.toLocaleString() })))) : null,
    el("p", { class: "text-xs", text: `Kept: ${check.keep.join(", ")}. Redis keys ${check.redis_prefix} are cleared. ${deleteFiles ? `Files in ${check.workspace} are moved to the recycle folder.` : "Files on disk are kept."}` }),
    el("p", { class: "text-xs text-ink-faint", text: `This confirmation expires in ${Math.round(check.expires_in / 60)} minutes.` }));
  const sure = await dialog({ title: "Are you absolutely sure?", tone: "warn", body, dismissable: false,
    actions: [{ label: "No, keep everything", value: false, kind: "ghost" }, { label: "Yes, erase everything", value: true, kind: "danger" }] });
  if (sure !== true) { toast("Nothing was deleted.", { level: "info" }); return; }
  try {
    const r = await api.post("/api/settings/reset", { token: check.token, confirm_text: CONFIRM, acknowledge: true, delete_files: deleteFiles });
    toast(`Done: ${r.rows_deleted.toLocaleString()} rows deleted. Every device reloads now.`, { level: "success", title: "Elvin Ace was reset" });
    setTimeout(() => location.reload(), 1800);
  } catch (e) { toast(e.message, { level: "error", title: "Reset failed" }); }
});

/* ------------------------------------------------------------------ live sync from other devices */
onSync("settings", (msg) => {
  if (typeof msg.data?.link_previews === "boolean") renderLinkPreviews({ enabled: msg.data.link_previews });
  const d = msg.data || {};
  if (d.prefs) {
    selectRadio("#theme-group", d.prefs.theme);
    selectRadio("#effort-group", d.prefs.default_effort);
    $("#notif-sound").checked = !!d.prefs.notifications?.sound;
    $("#notif-speak").checked = !!d.prefs.notifications?.speak;
  }
  if (d.wellbeing) { sensitivities = [...d.wellbeing.sensitivities]; savedSens = JSON.stringify(sensitivities); renderSens(); }
});
onSync("api_key", () => loadSettings());

selectRadio("#theme-group", root?.dataset.themePref || "dark");
selectRadio("#effort-group", root?.dataset.effort || "medium");
renderPermission();
loadSettings();
