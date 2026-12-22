/*! Elvin Ace - zero-knowledge password vault. The master password never leaves this page:
    WebCrypto PBKDF2-SHA256 (600,000 rounds, random salt) derives a non-extractable AES-256-GCM key; every entry is
    sealed with a fresh 12-byte IV before it is sent. The server stores {v, iv, ct} only. Generator (unbiased
    crypto randomness), strength meter, weak/reused flags, auto-lock, copy with clipboard auto-clear.
    NEURONYX parity: CSV import (Chrome, Edge, Firefox, Bitwarden, 1Password - parsed and encrypted here, logins you
    already have are skipped), encrypted backup (the server's ciphertext + header in one file, still locked with the
    master password), restore of such a backup into an empty vault, plain CSV export after re-typing the master
    password, and a right-click / Shift+F10 menu on every login. */
import { api } from "../core/api.js";
import { $, confirmDialog, debounce, dialog, el, timeAgo, toast } from "../core/ui.js";
import { onSync } from "../core/realtime.js";
import { contextMenu } from "../menus.js";

const root = $("#vault-root");
const RESET_PHRASE = root?.dataset.resetPhrase || "DELETE ALL PASSWORDS";
const ITERATIONS = 600000;
const MIN_MASTER = 12;
const CLIPBOARD_CLEAR_MS = 30000;
const enc = new TextEncoder();
const dec = new TextDecoder();
const AAD_ITEM = enc.encode("elvin-vault/v1/item");
const AAD_CHECK = enc.encode("elvin-vault/v1/check");
const CHECK_TEXT = "elvin-vault-ok";
const COMMON = ["password", "passwort", "123456", "12345678", "qwerty", "azerty", "letmein", "welcome", "admin", "iloveyou",
  "monkey", "dragon", "football", "baseball", "abc123", "111111", "sunshine", "princess", "master", "login", "starwars",
  "shadow", "superman", "trustno1", "secret", "elvin"];

const vault = { meta: null, key: null, items: [], failed: 0, timer: null, lastCopy: 0, busy: false };

/* ------------------------------------------------------------------ crypto */
function b64(bytes) { let s = ""; for (const b of bytes) s += String.fromCharCode(b); return btoa(s); }
function unb64(text) { const bin = atob(text); const out = new Uint8Array(bin.length); for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i); return out; }
async function deriveKey(password, salt, iterations) {
  const material = await crypto.subtle.importKey("raw", enc.encode(password), "PBKDF2", false, ["deriveKey"]);
  return crypto.subtle.deriveKey({ name: "PBKDF2", hash: "SHA-256", salt, iterations }, material,
    { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
}
async function seal(key, obj, aad) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv, additionalData: aad }, key, enc.encode(JSON.stringify(obj))));
  return { v: 1, iv: b64(iv), ct: b64(ct) };
}
async function unseal(key, box, aad) {
  const pt = await crypto.subtle.decrypt({ name: "AES-GCM", iv: unb64(box.iv), additionalData: aad }, key, unb64(box.ct));
  return JSON.parse(dec.decode(pt));
}
async function makeMeta(password) {
  const salt = crypto.getRandomValues(new Uint8Array(16));
  const key = await deriveKey(password, salt, ITERATIONS);
  const check = await seal(key, { check: CHECK_TEXT }, AAD_CHECK);
  return { key, meta: { v: 1, kdf: "PBKDF2-SHA256", iterations: ITERATIONS, salt: b64(salt), check } };
}
async function keyFor(password, meta) {
  const key = await deriveKey(password, unb64(meta.salt), meta.iterations);
  const box = meta.check.v ? meta.check : { v: 1, ...meta.check };
  const check = await unseal(key, box, AAD_CHECK);  // throws on a wrong password (GCM tag mismatch)
  if (check.check !== CHECK_TEXT) throw new Error("bad check");
  return key;
}

/* ------------------------------------------------------------------ generator + strength */
function randomInt(max) {
  const limit = Math.floor(0x100000000 / max) * max;  // rejection sampling: no modulo bias
  const buf = new Uint32Array(1);
  for (;;) { crypto.getRandomValues(buf); if (buf[0] < limit) return buf[0] % max; }
}
export function generatePassword({ length = 20, lower = true, upper = true, digits = true, symbols = true, avoidSimilar = true } = {}) {
  const strip = (s) => (avoidSimilar ? s.replace(/[Il1O0o]/g, "") : s);
  const sets = [lower && strip("abcdefghijklmnopqrstuvwxyz"), upper && strip("ABCDEFGHIJKLMNOPQRSTUVWXYZ"),
    digits && strip("0123456789"), symbols && "!#$%&*+-=?@^_~.:;"].filter(Boolean);
  if (!sets.length) sets.push(strip("abcdefghijklmnopqrstuvwxyz"));
  length = Math.max(8, Math.min(64, length));
  const all = sets.join("");
  const chars = sets.map((s) => s[randomInt(s.length)]);
  while (chars.length < length) chars.push(all[randomInt(all.length)]);
  for (let i = chars.length - 1; i > 0; i--) { const j = randomInt(i + 1); [chars[i], chars[j]] = [chars[j], chars[i]]; }
  return chars.join("");
}
export function strength(pw) {
  if (!pw) return { score: 0, label: "empty", bits: 0 };
  let pool = 0;
  if (/[a-z]/.test(pw)) pool += 26;
  if (/[A-Z]/.test(pw)) pool += 26;
  if (/\d/.test(pw)) pool += 10;
  if (/[^A-Za-z0-9]/.test(pw)) pool += 33;
  let bits = pw.length * Math.log2(Math.max(pool, 2));
  const lower = pw.toLowerCase();
  if (COMMON.some((c) => lower.includes(c))) bits = Math.min(bits, 24);
  if (/^(.)\1*$/.test(pw)) bits = Math.min(bits, 6);
  if (/(abc|bcd|cde|def|123|234|345|456|567|678|789|890|qwe|wer|ert|asd|sdf|zxc)/i.test(pw)) bits -= 10;
  bits -= Math.max(0, pw.length - new Set(pw).size - pw.length / 3) * 2;
  bits = Math.max(0, bits);
  const score = bits < 28 ? 0 : bits < 36 ? 1 : bits < 60 ? 2 : bits < 80 ? 3 : 4;
  return { score, bits: Math.round(bits), label: ["very weak", "weak", "fair", "strong", "very strong"][score] };
}
function meter(pw) {
  const s = strength(pw);
  const tone = s.score <= 1 ? "bg-bad" : s.score === 2 ? "bg-warn" : "bg-ok";
  const icon = s.score <= 1 ? "✕" : s.score === 2 ? "▲" : "●";
  const filled = pw ? Math.max(1, s.score) : 0;
  return el("div", { class: "space-y-1", "aria-live": "polite" },
    el("div", { class: "grid grid-cols-4 gap-1" }, ...[1, 2, 3, 4].map((i) => el("span", { class: `h-1.5 rounded-full ${i <= filled ? tone : "bg-surface-3"}` }))),
    el("div", { class: "text-[11px] text-ink-muted", text: pw ? `${icon} ${s.label} · ~${s.bits} bits` : "" }));
}
function attachMeter(input, holder) {
  const render = () => holder.replaceChildren(meter(input.value));
  input.addEventListener("input", render);
  render();
}

/* ------------------------------------------------------------------ views */
function show(view) {
  ["unsupported", "setup", "locked", "unlocked"].forEach((v) => $(`#vault-${v}`).classList.toggle("hidden", v !== view));
  const pill = $("#vault-state span");
  if (pill) pill.textContent = view === "unlocked" ? "unlocked" : view === "setup" ? "not set up" : view === "unsupported" ? "unavailable" : "locked";
  $("#vault-state").classList.toggle("text-ok", view === "unlocked");
}

function lock(message) {
  vault.key = null;
  vault.items = [];
  clearTimeout(vault.timer);
  $("#entry-list").replaceChildren();
  $("#unlock-pw").value = "";
  if (vault.meta) show("locked"); else show("setup");
  if (message) toast(message, { level: "info", title: "Vault locked" });
}
function lockMinutes() { return Math.max(1, Math.min(60, Number(localStorage.getItem("elvin.vault.lock") || 5))); }
function armAutoLock() {
  clearTimeout(vault.timer);
  if (!vault.key) return;
  vault.timer = setTimeout(() => lock(`Locked after ${lockMinutes()} min without use.`), lockMinutes() * 60000);
}
const touch = debounce(armAutoLock, 300);
["pointerdown", "keydown", "scroll"].forEach((ev) => document.addEventListener(ev, () => { if (vault.key) touch(); }, { passive: true }));
window.addEventListener("pagehide", () => lock());

async function copyText(value, what) {
  try {
    await navigator.clipboard.writeText(value);
  } catch { toast("Copy failed - this browser blocked clipboard access.", { level: "warn" }); return; }
  const stamp = Date.now();
  vault.lastCopy = stamp;
  toast(`${what} copied - the clipboard is cleared in 30 s.`, { level: "success" });
  const clear = async () => {
    if (vault.lastCopy !== stamp) return;  // something newer was copied from the vault
    try { await navigator.clipboard.writeText(""); } catch { window.addEventListener("focus", clear, { once: true }); }
  };
  setTimeout(clear, CLIPBOARD_CLEAR_MS);
}

function safeUrl(url) {
  try {
    const u = new URL(url.includes("://") ? url : `https://${url}`);
    return u.protocol === "https:" || u.protocol === "http:" ? u.href : null;
  } catch { return null; }
}
function hostOf(url) { const s = safeUrl(url || ""); return s ? new URL(s).hostname : ""; }

/* ------------------------------------------------------------------ list */
function flags() {
  const counts = new Map();
  vault.items.forEach((it) => { if (it.data.password) counts.set(it.data.password, (counts.get(it.data.password) || 0) + 1); });
  return counts;
}
function entryRow(it, reused) {
  const d = it.data;
  const s = strength(d.password || "");
  const pw = el("code", { class: "text-sm tracking-wider", text: "••••••••••" });
  let visible = false;
  const toggle = el("button", { title: "Show or hide the password", class: "btn-ghost btn-xs", type: "button", text: "Show" });
  toggle.addEventListener("click", () => { visible = !visible; pw.textContent = visible ? d.password : "••••••••••"; toggle.textContent = visible ? "Hide" : "Show"; });
  const copyUser = el("button", { title: "Copy the user name", class: "btn-ghost btn-xs", type: "button", text: "Copy user" });
  copyUser.addEventListener("click", () => copyText(d.username || "", "User name"));
  const copyPw = el("button", { title: "Copy the password. The clipboard is emptied after 30 seconds where the browser allows it", class: "btn-ghost btn-xs", type: "button", text: "Copy password" });
  copyPw.addEventListener("click", () => copyText(d.password || "", "Password"));
  const edit = el("button", { title: "Change this login", class: "btn-ghost btn-xs", type: "button", text: "Edit" });
  edit.addEventListener("click", () => editEntry(it));
  const del = el("button", { title: "Delete this login for good (asks first)", class: "btn-ghost btn-xs text-bad", type: "button", text: "Delete" });
  del.addEventListener("click", () => deleteEntry(it));
  const url = safeUrl(d.url || "");
  const title = d.title || hostOf(d.url) || "(untitled)";
  return el("div", { class: "p-3 flex flex-wrap items-center gap-3 animate-fade focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-500/60 rounded-lg",
    dataset: { entryId: String(it.id) }, tabindex: "0", "aria-label": `${title} - right-click or Shift+F10 for actions` },
    el("span", { class: "size-9 shrink-0 rounded-xl grid place-items-center bg-brand-500/15 text-brand-400 font-semibold", text: title.slice(0, 1).toUpperCase() }),
    el("div", { class: "min-w-0 flex-1" },
      el("div", { class: "flex flex-wrap items-center gap-2" }, el("span", { class: "font-medium truncate", text: title }),
        s.score <= 1 && d.password ? el("span", { class: "badge badge-bad", text: "✕ weak" }) : null,
        reused ? el("span", { class: "badge badge-warn", text: "▲ reused" }) : null),
      el("div", { class: "text-xs text-ink-muted truncate" }, d.username || "no user name",
        url ? el("span", {}, " · ", el("a", { title: "Open the site in a new tab", href: url, target: "_blank", rel: "noopener noreferrer", class: "text-brand-400 hover:underline", text: hostOf(d.url) })) : null,
        ` · changed ${timeAgo(it.updated_at)}`)),
    el("div", { class: "flex flex-wrap items-center gap-1" }, pw, toggle, copyUser, copyPw, edit, del));
}
function renderList() {
  const q = $("#vault-search").value.trim().toLowerCase();
  const counts = flags();
  const items = vault.items.filter((it) => !q || [it.data.title, it.data.url, it.data.username, it.data.notes].some((v) => (v || "").toLowerCase().includes(q)))
    .sort((a, b) => (a.data.title || a.data.url || "").localeCompare(b.data.title || b.data.url || ""));
  $("#entry-list").replaceChildren(...(items.length ? items.map((it) => entryRow(it, counts.get(it.data.password) > 1))
    : [el("div", { class: "empty py-12", text: vault.items.length ? "No match." : "No saved logins yet - add one, or use the generator." })]));
  const weak = vault.items.filter((it) => it.data.password && strength(it.data.password).score <= 1).length;
  const reused = vault.items.filter((it) => counts.get(it.data.password) > 1).length;
  $("#vault-summary").textContent = `${vault.items.length} login(s) · ${weak} weak · ${reused} reused${vault.failed ? ` · ${vault.failed} could not be decrypted` : ""}`;
}
$("#vault-search").addEventListener("input", renderList);

async function loadItems() {
  const rows = [];
  let offset = 0;
  for (;;) {
    const page = await api.get(`/api/vault/items?offset=${offset}&limit=500`);
    rows.push(...page.items);
    if (page.next_offset === null || page.next_offset === undefined) break;
    offset = page.next_offset;
  }
  const items = [];
  let failed = 0;
  for (const row of rows) {
    try { items.push({ id: row.id, updated_at: row.updated_at, data: await unseal(vault.key, JSON.parse(row.blob), AAD_ITEM) }); } catch { failed++; }
  }
  vault.items = items;
  vault.failed = failed;
  renderList();
}

/* ------------------------------------------------------------------ entries */
function entryForm(data = {}) {
  const field = (label, input) => el("div", { class: "space-y-1" }, el("label", { class: "label block", text: label }), input);
  const title = el("input", { title: "How you recognise this login", class: "input", maxlength: 200, placeholder: "e.g. GitHub" });
  const url = el("input", { title: "The address of the sign-in page", class: "input", maxlength: 500, placeholder: "https://github.com/login" });
  const user = el("input", { title: "The user name or e-mail of this login", class: "input", maxlength: 300, autocomplete: "off" });
  const pass = el("input", { title: "The password. It is encrypted before it leaves this browser", class: "input font-mono", type: "password", maxlength: 500, autocomplete: "new-password" });
  const notes = el("textarea", { title: "Anything else, encrypted too", class: "input", rows: 3, maxlength: 4000 });
  title.value = data.title || ""; url.value = data.url || ""; user.value = data.username || ""; pass.value = data.password || ""; notes.value = data.notes || "";
  const meterBox = el("div");
  attachMeter(pass, meterBox);
  const gen = el("button", { title: "Make a strong random password", class: "btn btn-sm", type: "button", text: "Generate" });
  gen.addEventListener("click", () => { pass.value = generatePassword({ length: 20 }); pass.type = "text"; pass.dispatchEvent(new Event("input")); });
  const reveal = el("button", { title: "Show or hide the password", class: "btn btn-sm", type: "button", text: "Show" });
  reveal.addEventListener("click", () => { pass.type = pass.type === "password" ? "text" : "password"; reveal.textContent = pass.type === "password" ? "Show" : "Hide"; });
  const body = el("div", { class: "space-y-3" }, field("Title", title), field("Website", url), field("User name / e-mail", user),
    el("div", { class: "space-y-1" }, el("label", { class: "label block", text: "Password" }), el("div", { class: "flex gap-2" }, pass, reveal, gen), meterBox),
    field("Notes (encrypted too)", notes));
  const read = () => ({ title: title.value.trim(), url: url.value.trim(), username: user.value.trim(), password: pass.value, notes: notes.value, updated: Date.now() });
  return { body, read };
}
async function saveEntry(existing) {
  const form = entryForm(existing?.data);
  const ok = await dialog({ title: existing ? "Edit login" : "Add a login", body: form.body, wide: true,
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Encrypt and save", value: true, kind: "primary" }] });
  if (ok !== true || !vault.key) return;
  const data = form.read();
  if (!data.title && !data.url) return toast("Give it a title or a website.", { level: "warn" });
  try {
    const blob = JSON.stringify(await seal(vault.key, data, AAD_ITEM));
    if (existing) await api.put(`/api/vault/items/${existing.id}`, { blob });
    else await api.post("/api/vault/items", { blob });
    toast("Saved - encrypted in this browser.", { level: "success" });
    await loadItems();
  } catch (e) { toast(e.message, { level: "error" }); }
}
const editEntry = (it) => saveEntry(it);
async function deleteEntry(it) {
  if (!(await confirmDialog(`Delete “${it.data.title || hostOf(it.data.url) || "this login"}”?`, "It is removed on every device. This cannot be undone.", { danger: true, okLabel: "Delete" }))) return;
  try { await api.del(`/api/vault/items/${it.id}`); await loadItems(); toast("Deleted.", { level: "success" }); } catch (e) { toast(e.message, { level: "error" }); }
}

async function openGenerator() {
  const out = el("input", { title: "Your new password", class: "input font-mono", readonly: true, "aria-label": "Generated password" });
  const len = el("input", { title: "How many characters it has", type: "range", min: 8, max: 64, value: 20, class: "flex-1 accent-brand-500", "aria-label": "Length" });
  const lenLabel = el("span", { class: "tabular-nums text-sm w-8 text-right" });
  const opts = { lower: true, upper: true, digits: true, symbols: true, avoidSimilar: true };
  const boxes = Object.keys(opts).map((k) => {
    const cb = el("input", { title: "Use these characters", type: "checkbox", class: "accent-brand-500" });
    cb.checked = opts[k];
    cb.addEventListener("change", () => { opts[k] = cb.checked; regen(); });
    return el("label", { class: "flex items-center gap-1.5 text-sm" }, cb, { lower: "a-z", upper: "A-Z", digits: "0-9", symbols: "symbols", avoidSimilar: "no look-alikes (l 1 I O 0)" }[k]);
  });
  const meterBox = el("div");
  function regen() {
    out.value = generatePassword({ ...opts, length: Number(len.value) });
    lenLabel.textContent = len.value;
    meterBox.replaceChildren(meter(out.value));
  }
  len.addEventListener("input", regen);
  const again = el("button", { title: "Make another one", class: "btn btn-sm", type: "button", text: "New" });
  again.addEventListener("click", regen);
  const copyBtn = el("button", { title: "Copy the password", class: "btn btn-sm", type: "button", text: "Copy" });
  copyBtn.addEventListener("click", () => copyText(out.value, "Password"));
  regen();
  await dialog({ title: "Password generator", body: el("div", { class: "space-y-3" },
    el("div", { class: "flex gap-2" }, out, again, copyBtn), meterBox,
    el("div", { class: "flex items-center gap-2" }, el("span", { class: "text-sm", text: "Length" }), len, lenLabel),
    el("div", { class: "flex flex-wrap gap-3" }, ...boxes),
    el("p", { class: "text-xs text-ink-faint", text: "Made in this browser with unbiased cryptographic randomness - never sent anywhere." })),
  actions: [{ label: "Close", value: true, kind: "primary" }] });
}

/* ------------------------------------------------------------------ setup / unlock / rekey / reset */
async function busyDerive(button, fn) {
  const label = button.textContent;
  button.disabled = true;
  button.textContent = "Deriving the key (600,000 rounds)…";
  try { return await fn(); } finally { button.disabled = false; button.textContent = label; }
}
$("#setup-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  e.stopPropagation();  // JS-handled: core/boot.js would disable the submit button (and Enter) for good
  const pw = $("#setup-pw").value;
  if (pw.length < MIN_MASTER) return toast(`Use at least ${MIN_MASTER} characters.`, { level: "warn" });
  if (pw !== $("#setup-pw2").value) return toast("The two passwords differ.", { level: "warn" });
  if (strength(pw).score < 2) return toast("This master password is too easy to guess - make it longer or less common.", { level: "warn" });
  const button = e.submitter || $("#setup-form button");
  vault.busy = true;
  try {
    const made = await busyDerive(button, () => makeMeta(pw));
    await api.post("/api/vault/meta", { meta: made.meta });
    vault.meta = made.meta;
    vault.key = made.key;
    $("#setup-pw").value = ""; $("#setup-pw2").value = "";
    show("unlocked");
    await loadItems();
    armAutoLock();
    toast("Vault created. Remember the master password - it cannot be recovered.", { level: "success" });
  } catch (err) { toast(err.message, { level: "error" }); } finally { setTimeout(() => { vault.busy = false; }, 1000); }
});
$("#unlock-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  e.stopPropagation();
  const button = e.submitter || $("#unlock-form button");
  try {
    vault.key = await busyDerive(button, () => keyFor($("#unlock-pw").value, vault.meta));
  } catch {
    vault.key = null;
    await new Promise((r) => setTimeout(r, 600));
    toast("Wrong master password.", { level: "error" });
    $("#unlock-pw").select();
    return;
  }
  $("#unlock-pw").value = "";
  show("unlocked");
  await loadItems();
  armAutoLock();
});
$("#lock-now").addEventListener("click", () => lock("Locked."));
$("#add-entry").addEventListener("click", () => saveEntry(null));
$("#open-generator").addEventListener("click", openGenerator);
$("#lock-minutes").value = String(lockMinutes());
$("#lock-minutes").addEventListener("change", (e) => { localStorage.setItem("elvin.vault.lock", e.target.value); armAutoLock(); });

$("#change-master").addEventListener("click", async () => {
  if (vault.failed) return toast("Some entries cannot be decrypted, so the vault cannot be re-encrypted safely.", { level: "error" });
  const cur = el("input", { title: "The master password you use now", class: "input", type: "password", autocomplete: "current-password", "aria-label": "Current master password" });
  const next = el("input", { title: "At least 12 characters. Nobody can recover it", class: "input", type: "password", autocomplete: "new-password", "aria-label": "New master password" });
  const again = el("input", { title: "Type the new one again", class: "input", type: "password", autocomplete: "new-password", "aria-label": "Repeat the new master password" });
  const meterBox = el("div");
  attachMeter(next, meterBox);
  const ok = await dialog({ title: "Change master password", body: el("div", { class: "space-y-2" },
    el("label", { class: "label block", text: "Current master password" }), cur,
    el("label", { class: "label block", text: `New master password (${MIN_MASTER}+ characters)` }), next, meterBox,
    el("label", { class: "label block", text: "Repeat the new one" }), again,
    el("p", { class: "text-xs text-ink-faint", text: "Every entry is re-encrypted in this browser and replaced in one step - all or nothing." })),
  actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Re-encrypt everything", value: true, kind: "danger" }] });
  if (ok !== true) return;
  if (next.value.length < MIN_MASTER || next.value !== again.value || strength(next.value).score < 2) return toast("The new master password is too short, too weak or does not match.", { level: "warn" });
  try { await keyFor(cur.value, vault.meta); } catch { return toast("The current master password is wrong - nothing changed.", { level: "error" }); }
  vault.busy = true;
  try {
    toast("Re-encrypting…", { level: "info" });
    const made = await makeMeta(next.value);
    const items = [];
    for (const it of vault.items) items.push({ id: it.id, blob: JSON.stringify(await seal(made.key, it.data, AAD_ITEM)) });
    await api.post("/api/vault/rekey", { meta: made.meta, items });
    vault.meta = made.meta;
    vault.key = made.key;
    await loadItems();
    toast("Master password changed - other devices lock and need the new one.", { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); } finally { setTimeout(() => { vault.busy = false; }, 1000); }
});

async function resetVault() {
  const r = await dialog({ title: "Delete every saved password?", tone: "warn", dismissable: false,
    message: "Use this only when the master password is lost: every saved login is deleted on every device and cannot be recovered. Confirm with your Elvin ACCOUNT password (not the master password).",
    input: { label: "Account password", type: "password", required: true }, confirmText: RESET_PHRASE,
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Delete all passwords", value: true, kind: "danger" }] });
  if (!r || typeof r !== "object") return;
  try {
    await api.post("/api/vault/reset", { password: r.value, confirm_text: RESET_PHRASE });
    vault.meta = null;
    lock();
    toast("The vault was deleted. Create a new one when you are ready.", { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); }
}
$("#reset-vault").addEventListener("click", resetVault);
$("#forgot-btn").addEventListener("click", resetVault);

/* ------------------------------------------------------------------ import / backup / restore / export (here only) */
const BACKUP_FORMAT = "elvin-vault-backup";
const FILE_MAX = 8 * 1024 * 1024;
const MAX_ITEMS = Number(root?.dataset.maxItems || 2000);
const FIELD_MAX = { title: 200, url: 500, username: 300, password: 500, notes: 4000 };
// Column names used by Chrome / Edge (name,url,username,password,note), Firefox (url,username,password,httpRealm…),
// Bitwarden (folder,favorite,type,name,notes,fields,reprompt,login_uri,login_username,login_password,login_totp),
// 1Password (Title,Url,Username,Password,OTPAuth,Favorite,Archived,Tags,Notes) and LastPass (url,username,password,
// totp,extra,name,grouping,fav).
const COLUMNS = {
  url: ["url", "login_uri", "login uri", "website", "web site", "origin", "site", "uri", "hostname", "login url", "address"],
  title: ["name", "title", "account", "item name", "label"],
  username: ["username", "login_username", "user", "login", "email", "e-mail", "user name", "login name", "userid"],
  password: ["password", "login_password", "pass", "passwd"],
  notes: ["note", "notes", "comment", "comments", "extra"],
  totp: ["login_totp", "otpauth", "totp", "otp", "one-time password"],
  type: ["type"],
};

function today() { return new Date().toISOString().slice(0, 10); }
function saveFile(name, text, type) {
  const href = URL.createObjectURL(new Blob([text], { type }));
  const a = el("a", { href, download: name, class: "hidden" });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(href), 15000);
}

function delimiterOf(text) {
  const first = (text.split(/\r?\n/, 1)[0] || "").replace(/"[^"]*"/g, "");
  const best = [",", ";", "\t"].map((d) => [d, first.split(d).length - 1]).sort((a, b) => b[1] - a[1])[0];
  return best[1] > 0 ? best[0] : ",";
}

/** RFC 4180 CSV: quoted fields, "" escapes, CRLF / LF, any delimiter. Empty rows are dropped. */
export function parseCsv(text, delimiter = ",") {
  const rows = [];
  let row = [];
  let field = "";
  let quoted = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"' && text[i + 1] === '"') { field += '"'; i++; } else if (ch === '"') quoted = false; else field += ch;
    } else if (ch === '"') quoted = true;
    else if (ch === delimiter) { row.push(field); field = ""; }
    else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[i + 1] === "\n") i++;
      row.push(field);
      if (row.some((c) => c !== "")) rows.push(row);
      row = [];
      field = "";
    } else field += ch;
  }
  row.push(field);
  if (row.some((c) => c !== "")) rows.push(row);
  return rows;
}

function sourceOf(header) {
  if (header.includes("login_uri") || header.includes("login_password")) return "Bitwarden";
  if (header.includes("httprealm") || header.includes("formactionorigin")) return "Firefox";
  if (header.includes("otpauth") || (header.includes("title") && header.includes("archived"))) return "1Password";
  if (header.includes("grouping") && header.includes("extra")) return "LastPass";
  if (header.includes("name") && header.includes("url")) return "Chrome / Edge";
  return "a CSV file";
}

function cleanEntry(d) {
  const cut = (v, n) => String(v ?? "").slice(0, n);
  return { title: cut(d.title, FIELD_MAX.title).trim(), url: cut(d.url, FIELD_MAX.url).trim(), username: cut(d.username, FIELD_MAX.username).trim(),
    password: cut(d.password, FIELD_MAX.password), notes: cut(d.notes, FIELD_MAX.notes), updated: Date.now() };
}

/** Logins from a password-manager CSV export (passwords are kept exactly as they are). */
export function entriesFromCsv(text) {
  const clean = String(text || "").replace(/^﻿/, "");
  const rows = parseCsv(clean, delimiterOf(clean));
  if (!rows.length) throw new Error("This file is empty.");
  const header = rows[0].map((c) => c.trim().toLowerCase());
  const at = Object.fromEntries(Object.entries(COLUMNS).map(([field, names]) => [field, header.findIndex((h) => names.includes(h))]));
  if (at.password < 0) throw new Error("No password column - expected a CSV export from Chrome, Edge, Firefox, Bitwarden or 1Password (url / username / password columns).");
  const entries = [];
  let noPassword = 0;
  let notLogins = 0;
  for (const row of rows.slice(1)) {
    const get = (field) => (at[field] >= 0 ? String(row[at[field]] ?? "").trim() : "");
    const type = get("type").toLowerCase();
    if (type && type !== "login") { notLogins++; continue; } // Bitwarden cards, notes, identities
    const password = String(row[at.password] ?? "");
    if (!password) { noPassword++; continue; }
    const url = get("url");
    const totp = get("totp");
    const notes = [get("notes"), totp ? `One-time code (TOTP) secret: ${totp}` : ""].filter(Boolean).join("\n");
    entries.push(cleanEntry({ title: get("title") || hostOf(url), url, username: get("username"), password, notes }));
  }
  return { entries, noPassword, notLogins, source: sourceOf(header) };
}

function originKey(url) {
  const s = safeUrl(url || "");
  return s ? new URL(s).origin : String(url || "").trim().toLowerCase();
}
function loginKey(d) { return `${originKey(d.url)}\u0000${(d.username || "").trim()}\u0000${d.password || ""}`; }

function splitFresh(list) {
  const have = new Set(vault.items.map((it) => loginKey(it.data)));
  const fresh = [];
  let dupes = 0;
  for (const d of list) {
    const k = loginKey(d);
    if (have.has(k)) { dupes++; continue; }
    have.add(k);
    fresh.push(d);
  }
  return { fresh, dupes };
}

async function askPassword(title, label, message = "") {
  const r = await dialog({ title, message, input: { label, type: "password", required: true },
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Unlock", value: true, kind: "primary" }] });
  return r && typeof r === "object" ? r.value : null;
}

function parseBackup(text) {
  let data = null;
  try { data = JSON.parse(text); } catch { throw new Error("This is not an Elvin Ace backup (not JSON)."); }
  const m = data?.meta;
  if (!data || data.format !== BACKUP_FORMAT || !m || !Array.isArray(data.items)) throw new Error("This JSON file is not an Elvin Ace password backup.");
  if (m.kdf !== "PBKDF2-SHA256" || !Number.isInteger(m.iterations) || m.iterations < 100000 || m.iterations > 5000000 || typeof m.salt !== "string" || !m.check?.iv) {
    throw new Error("This backup's header is damaged or unsupported.");
  }
  if (data.items.length > MAX_ITEMS) throw new Error(`This backup has more than ${MAX_ITEMS} logins.`);
  if (!data.items.every((b) => b && typeof b.iv === "string" && typeof b.ct === "string")) throw new Error("This backup contains damaged entries.");
  return data;
}

/** Decrypt every entry of a backup with the master password it was made with (here, never on the server). */
async function openBackup(data) {
  const pw = await askPassword("Unlock the backup", "Master password of this backup",
    `Made ${data.created ? new Date(data.created).toLocaleString() : "with Elvin Ace"} · ${data.items.length} login(s). It is decrypted in this browser only.`);
  if (!pw) return null;
  toast(`Deriving the backup's key (${data.meta.iterations.toLocaleString()} rounds)…`, { level: "info", timeout: 2500 });
  let key;
  try { key = await keyFor(pw, data.meta); } catch { throw new Error("Wrong master password for this backup - nothing was imported."); }
  const list = [];
  let broken = 0;
  for (const box of data.items) {
    try { list.push(await unseal(key, { v: 1, iv: box.iv, ct: box.ct }, AAD_ITEM)); } catch { broken++; }
  }
  return { key, list, broken };
}

async function importLogins(list, { from, file, csvNote = false, skipped = [] }) {
  const { fresh, dupes } = splitFresh(list.map(cleanEntry));
  const notes = [dupes ? `${dupes} already in your vault` : "", ...skipped].filter(Boolean);
  if (!fresh.length) {
    toast(`Nothing new to import from ${file}${notes.length ? ` (${notes.join(", ")})` : ""}.`, { level: "info" });
    return;
  }
  if (vault.items.length + fresh.length > MAX_ITEMS) {
    toast(`Not imported: the vault holds at most ${MAX_ITEMS} logins (you have ${vault.items.length}, the file adds ${fresh.length}).`, { level: "error" });
    return;
  }
  const ok = await dialog({ title: `Import ${fresh.length} login(s)?`, tone: "info",
    body: el("div", { class: "space-y-2" },
      el("p", { text: `From ${from} (${file}). Every login is encrypted in this browser before it is sent - the server only stores ciphertext.` }),
      notes.length ? el("p", { class: "text-xs text-ink-faint", text: `Skipped: ${notes.join(" · ")}.` }) : null,
      csvNote ? el("p", { class: "alert alert-warn text-xs", text: "The CSV file itself is not encrypted: delete it (and empty the recycle bin of your computer) once the import is done." }) : null),
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Encrypt and import", value: true, kind: "primary" }] });
  if (ok !== true || !vault.key) return;
  vault.busy = true;
  try {
    const blobs = [];
    for (const d of fresh) blobs.push(JSON.stringify(await seal(vault.key, d, AAD_ITEM)));
    const res = await api.post("/api/vault/items/batch", { blobs });
    await loadItems();
    toast(`Imported ${res.count} login(s)${dupes ? ` - ${dupes} were already saved` : ""}.`, { level: "success", title: "Import done" });
  } catch (e) { toast(`${e.message} Nothing was imported.`, { level: "error", title: "Not imported" }); }
  finally { setTimeout(() => { vault.busy = false; }, 1000); }
}

async function importFrom(name, text) {
  if (/\.json$/i.test(name) || text.trimStart().startsWith("{")) {
    const data = parseBackup(text);
    const opened = await openBackup(data);
    if (!opened) return;
    await importLogins(opened.list, { from: "an Elvin Ace backup", file: name,
      skipped: opened.broken ? [`${opened.broken} damaged entr${opened.broken === 1 ? "y" : "ies"}`] : [] });
    return;
  }
  const parsed = entriesFromCsv(text);
  const skipped = [parsed.noPassword ? `${parsed.noPassword} without a password` : "", parsed.notLogins ? `${parsed.notLogins} cards / notes / identities` : ""];
  await importLogins(parsed.entries, { from: parsed.source, file: name, csvNote: true, skipped: skipped.filter(Boolean) });
}

async function restoreFrom(name, text) {
  const data = parseBackup(text);
  const opened = await openBackup(data);
  if (!opened) return;
  if (opened.broken) throw new Error(`${opened.broken} entr${opened.broken === 1 ? "y" : "ies"} of this backup cannot be decrypted - nothing was restored.`);
  const ok = await confirmDialog(`Restore ${opened.list.length} login(s)?`,
    `${name} becomes your vault on every device. Its master password stays the one it was made with.`, { okLabel: "Restore" });
  if (!ok) return;
  vault.busy = true;
  try {
    await api.post("/api/vault/restore", { meta: data.meta, blobs: data.items.map((b) => JSON.stringify({ v: 1, iv: b.iv, ct: b.ct })) });
    vault.meta = (await api.get("/api/vault/meta")).meta;
    vault.key = opened.key;
    show("unlocked");
    await loadItems();
    armAutoLock();
    toast(`Restored ${opened.list.length} login(s).`, { level: "success", title: "Vault restored" });
  } finally { setTimeout(() => { vault.busy = false; }, 1000); }
}

let fileMode = "import";
function pickFile(mode) {
  fileMode = mode;
  const input = $("#vault-file");
  input.value = "";
  input.click();
}
$("#vault-file").addEventListener("change", async (e) => {
  const file = e.target.files?.[0];
  if (!file) return;
  if (file.size > FILE_MAX) { toast("This file is too large for a password export (8 MB at most).", { level: "error" }); return; }
  try {
    const text = await file.text();
    if (fileMode === "restore") await restoreFrom(file.name, text);
    else if (vault.key) await importFrom(file.name, text);
  } catch (err) { toast(err.message, { level: "error", title: fileMode === "restore" ? "Not restored" : "Not imported" }); }
  finally { e.target.value = ""; }
});
$("#import-vault").addEventListener("click", () => { if (vault.key) pickFile("import"); });
$("#restore-backup").addEventListener("click", () => pickFile("restore"));

$("#backup-vault").addEventListener("click", async () => {
  if (!vault.key) return;
  try {
    const m = await api.get("/api/vault/meta");
    const rows = [];
    let offset = 0;
    for (;;) {
      const page = await api.get(`/api/vault/items?offset=${offset}&limit=500`);
      rows.push(...page.items);
      if (page.next_offset === null || page.next_offset === undefined) break;
      offset = page.next_offset;
    }
    const backup = { format: BACKUP_FORMAT, version: 1, app: "Elvin Ace", created: new Date().toISOString(), count: rows.length,
      meta: m.meta, items: rows.map((r) => { const b = JSON.parse(r.blob); return { v: 1, iv: b.iv, ct: b.ct }; }) };
    saveFile(`elvin-vault-backup-${today()}.json`, JSON.stringify(backup, null, 1), "application/json");
    toast(`Encrypted backup of ${rows.length} login(s) downloaded - it opens only with your master password.`, { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); }
});

function csvOf(list) {
  const cell = (v) => `"${String(v ?? "").replaceAll('"', '""')}"`;
  return `${["name,url,username,password,note", ...list.map((d) => [d.title, d.url, d.username, d.password, d.notes].map(cell).join(","))].join("\r\n")}\r\n`;
}
$("#export-csv").addEventListener("click", async () => {
  if (!vault.key) return;
  const r = await dialog({ title: "Export as plain CSV?", tone: "warn",
    message: "The file is NOT encrypted: anyone who opens it sees every password. Use it only to move to another password manager (Chrome, Edge, Firefox, Bitwarden and 1Password read this format), then delete it.",
    input: { label: "Your master password", type: "password", required: true },
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Export CSV", value: true, kind: "danger" }] });
  if (!r || typeof r !== "object") return;
  try { await keyFor(r.value, vault.meta); } catch { toast("Wrong master password - nothing was exported.", { level: "error" }); return; }
  saveFile(`elvin-passwords-${today()}.csv`, csvOf(vault.items.map((it) => it.data)), "text/csv");
  toast(`${vault.items.length} login(s) exported as plain text - delete the file when you are done.`, { level: "warn", title: "CSV exported" });
});

/* ------------------------------------------------------------------ right-click / Shift+F10 menu on a login */
contextMenu($("#entry-list"), "[data-entry-id]", (row) => {
  const it = vault.items.find((x) => String(x.id) === row.dataset.entryId);
  if (!it || !vault.key) return [];
  const d = it.data;
  const url = safeUrl(d.url || "");
  return [
    { label: "Copy user name", disabled: !d.username, action: () => copyText(d.username || "", "User name") },
    { label: "Copy password", disabled: !d.password, action: () => copyText(d.password || "", "Password") },
    url ? { label: "Open website", href: url, newTab: true } : null,
    "-",
    { label: "Edit…", action: () => editEntry(it) },
    { label: "Delete…", danger: true, action: () => deleteEntry(it) },
  ];
}, { title: (row) => row.querySelector(".font-medium")?.textContent || "Login" });

/* ------------------------------------------------------------------ live sync + init */
onSync("vault", debounce(async (msg) => {
  if (vault.busy) return;  // this device is the one re-encrypting
  if (msg.action === "rekey" || msg.action === "reset" || (msg.action === "create" && msg.id == null)) {
    const m = await api.get("/api/vault/meta");
    if (!m.exists) {
      const had = !!vault.meta;
      vault.meta = null;
      lock(had ? "The vault was deleted on another device." : "");
      return;
    }
    if (m.meta.salt !== vault.meta?.salt) {  // a new master password (or a vault created elsewhere)
      const wasOpen = !!vault.key;
      vault.meta = m.meta;
      lock(wasOpen ? "The master password was changed on another device." : "");
    }
    return;
  }
  if (vault.key) await loadItems();
  else { const m = await api.get("/api/vault/meta"); $("#locked-info").textContent = `${m.count} saved login(s) · encrypted with ${m.meta?.kdf || "PBKDF2"}`; }
}, 300));

async function init() {
  if (!window.isSecureContext || !window.crypto?.subtle) { show("unsupported"); return; }
  try {
    const m = await api.get("/api/vault/meta");
    vault.meta = m.meta;
    $("#locked-info").textContent = m.exists ? `${m.count} saved login(s) · ${m.meta.kdf}, ${m.meta.iterations.toLocaleString()} rounds · AES-256-GCM` : "";
    show(m.exists ? "locked" : "setup");
    $(m.exists ? "#unlock-pw" : "#setup-pw")?.focus();
  } catch (e) { toast(e.message, { level: "error" }); }
}
attachMeter($("#setup-pw"), $(".meter[data-for='setup-pw']"));
init();
