/*! Elvin Ace - characters page: personas with a default (Kokoro) or cloned voice.
    Cloning: record in the browser (MediaRecorder -> decoded -> 24 kHz mono 16-bit WAV, converted here) or upload any
    audio file (converted the same way), 5-20 s, explicit consent; the server checks it with Whisper turbo and adds it
    to the voice library. Live on every device (Socket.IO "character" sync) with AJAX pagination.
    Elvin Ace is built in (no delete; only the voice can be changed or reset). One character is the default: its
    voice speaks in every chat without its own character ("Use in all chats"). */
import { api } from "../core/api.js";
import { $, $$, confirmDialog, dialog, el, timeAgo, toast, smooth } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { blobToWav, encodeWav, micProblem, openRecorder, playSamples, speak, stopPlayback } from "../voice.js";
import { saving } from "../core/saving.js";

const root = $("#characters-root");
const config = JSON.parse(root.dataset.config || "{}");
const limits = config.limits || {};
const MIN_S = Number(limits.sample_min_s || 5);
const MAX_S = Number(limits.sample_max_s || 20);
const SAMPLE_RATE = 24000;
const TEST_SENTENCE = "Hello! This is how I sound. I hope you have a lovely, calm day.";

const editor = $("#editor");
const form = $("#character-form");
let editing = null; // character being edited (null = new)
let avatarFile = null;
let sample = null; // {wav, seconds, samples, sampleRate}
let recorder = null;
let total = 0;

/* ------------------------------------------------------------------ list */
function initials(name) {
  return (name || "?").split(/\s+/).map((w) => w[0]).join("").slice(0, 2).toUpperCase();
}

function avatar(c, cls = "size-14") {
  if (c.avatar_url) return el("img", { src: `${c.avatar_url}?v=${encodeURIComponent(c.updated_at || "")}`, alt: "", class: `${cls} rounded-2xl object-cover shrink-0` });
  return el("div", { class: `${cls} rounded-2xl grid place-items-center shrink-0 bg-gradient-to-br from-brand-500 to-accent text-white font-semibold`, text: initials(c.name) });
}

function card(c) {
  const preview = el("button", { title: "Hear the greeting in this character's voice", type: "button", class: "btn-ghost btn-xs" }, "▶ Preview voice");
  preview.addEventListener("click", () => previewVoice(c, preview));
  const use = el("button", { title: "Let this character answer in a chat", type: "button", class: "btn-ghost btn-xs" }, "Use in chat");
  use.addEventListener("click", () => useInChat(c));
  const edit = el("button", { type: "button", class: "btn-ghost btn-xs", title: c.builtin ? `Choose another voice for ${c.name}, or reset it` : `Change the name, persona, picture or voice of ${c.name}` }, c.builtin ? "Voice" : "Edit");
  edit.addEventListener("click", () => openEditor(c));
  const everywhere = c.is_default ? null : el("button", { type: "button", class: "btn-ghost btn-xs", title: `Every chat without its own character speaks in the voice of ${c.name} from now on` }, "Use in all chats");
  everywhere?.addEventListener("click", () => makeDefault(c, everywhere));
  const del = c.builtin ? null : el("button", { type: "button", class: "btn-ghost btn-xs text-bad", title: `Delete ${c.name} on every device (asks first)` }, "Delete");
  del?.addEventListener("click", () => removeCharacter(c));
  return el("article", { class: `card card-hover p-4 flex flex-col gap-3 animate-rise ${c.is_default ? "ring-2 ring-brand-500" : ""}`, "data-default": String(c.is_default), "data-builtin": String(c.builtin) },
    el("div", { class: "flex gap-3 min-w-0" }, avatar(c),
      el("div", { class: "min-w-0 flex-1" },
        el("div", { class: "font-semibold truncate", text: c.name }),
        el("div", { class: "mt-1 flex flex-wrap gap-1" },
          c.is_default ? el("span", { class: "badge badge-ok", title: "This voice speaks in every chat that has no character of its own", text: "✓ Speaks in all chats" }) : null,
          c.builtin ? el("span", { class: "badge badge-brand", title: "Elvin Ace is part of the app: it is always here and cannot be deleted", text: "Built-in" }) : null,
          el("span", { class: `badge ${c.cloned ? "badge-brand" : ""}`, text: c.cloned ? `Cloned voice · ${c.voice_seconds}s sample` : c.voice_label }),
          el("span", { class: "badge", text: `updated ${timeAgo(c.updated_at)}` })))),
    c.greeting ? el("p", { class: "text-sm italic text-ink line-clamp-2", text: `“${c.greeting}”` }) : null,
    el("p", { class: "text-[13px] text-ink-muted line-clamp-3", text: c.persona }),
    el("div", { class: "mt-auto flex flex-wrap gap-1 border-t border-line pt-2" }, preview, use, everywhere, edit, del));
}

/* "Use in all chats": the default voice of every chat without its own character, on every device. */
async function makeDefault(c, button) {
  button.disabled = true;
  try {
    await api.post(`/api/characters/${c.id}/default`, {});
    toast(`${c.name} now speaks in every chat that has no character of its own.`, { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); button.disabled = false; }
}

const grid = $("#characters-grid");
liveList({
  container: grid, url: "/api/characters", render: card, entity: "character", limit: 30,
  empty: "No characters yet - create one with a persona and a voice.",
  onLoaded: (page) => {
    total = page.custom_total ?? total; // the built-in Elvin Ace does not count
    $("#char-count").textContent = `${total}/${limits.characters_total}`;
    $("#new-character").disabled = total >= limits.characters_total;
    [...grid.children].forEach((child) => { if (!child.classList.contains("contents")) child.classList.add("col-span-full"); });
  },
});

async function previewVoice(c, button) {
  stopPlayback();
  button.disabled = true;
  button.textContent = c.cloned ? "Loading the voice…" : "Speaking…";
  const done = () => { button.disabled = false; button.textContent = "▶ Preview voice"; };
  const handle = await speak(c.greeting || `Hi, I'm ${c.name}.`, { characterId: c.id, onEnd: done });
  if (!handle) done();
  else {
    button.textContent = handle.engine === "clone" ? "Speaking (cloned voice)…" : handle.engine === "kokoro" ? "Speaking (Kokoro)…" : "Speaking (browser)…";
    button.disabled = false;
    if (!handle.duration && handle.engine === "browser") setTimeout(done, 4000);
  }
}

async function useInChat(c) {
  let chats = [];
  try { chats = (await api.get("/api/chats?all=true&limit=50")).items || []; } catch { /* offline */ }
  const select = el("select", { title: "Which chat this character answers in", class: "input mt-2", "aria-label": "Chat" },
    el("option", { value: "new", text: `New chat with ${c.name}` }),
    ...chats.map((ch) => el("option", { value: ch.id, text: `${ch.title}${ch.character_id === c.id ? " (already)" : ""}` })));
  const body = el("div", {}, el("p", { class: "text-sm", text: `${c.name} will answer in that chat with this persona, and "Speak" uses ${c.cloned ? "the cloned voice" : "their default voice"}.` }), select);
  const ok = await dialog({ title: `Use ${c.name} in a chat`, body, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Open chat", value: true, kind: "primary" }] });
  if (!ok) return;
  try {
    let chatId = select.value;
    if (chatId === "new") chatId = (await api.post("/api/chats", { title: `Chat with ${c.name}`.slice(0, 200) })).id;
    await api.patch(`/api/chats/${chatId}`, { set_character: true, character_id: c.id });
    location.href = `/chat/${chatId}`;
  } catch (e) { toast(e.message, { level: "error" }); }
}

async function removeCharacter(c) {
  const ok = await confirmDialog(`Delete ${c.name}?`, `${c.cloned ? "Their cloned voice is removed from the voice library and the voice sample is deleted. " : ""}${c.is_default ? "Elvin Ace speaks in all chats again. " : ""}The picture is deleted too, and chats that used ${c.name} go back to Elvin. This happens on every device and cannot be undone.`, { danger: true, okLabel: "Delete" });
  if (!ok) return;
  try {
    const res = await api.del(`/api/characters/${c.id}`);
    toast(`${c.name} deleted${res.chats_detached ? ` (${res.chats_detached} chat(s) back to Elvin)` : ""}.`, { level: "success" });
    if (editing?.id === c.id) closeEditor();
  } catch (e) { toast(e.message, { level: "error" }); }
}

/* ------------------------------------------------------------------ editor */
function voiceChoice() { return form.querySelector("input[name=voice_choice]:checked")?.value || "default"; }

function showVoicePanels() {
  const choice = voiceChoice();
  $("#panel-default").classList.toggle("hidden", choice !== "default");
  $("#panel-clone").classList.toggle("hidden", choice !== "clone");
  if (choice === "clone") $("#mic-note").textContent = micProblem() ? `Recording is not possible here: ${micProblem()} You can upload a sample instead.` : "";
}
$$("input[name=voice_choice]").forEach((r) => r.addEventListener("change", showVoicePanels));

function setAvatarPreview(src, name) {
  const box = $("#avatar-preview");
  if (src) box.replaceChildren(el("img", { src, alt: "", class: "size-full object-cover" }));
  else box.replaceChildren(document.createTextNode(initials(name)));
}

function resetSample() {
  sample = null;
  $("#sample-status").textContent = "No sample yet.";
  $("#sample-status").className = "text-xs text-ink-muted";
  $("#sample-play").classList.add("hidden");
  $("#rec-time").textContent = "0.0 s";
}

function openEditor(c = null) {
  editing = c;
  form.reset();
  avatarFile = null;
  resetSample();
  $("#editor-title").textContent = c ? `Edit ${c.name}` : "New character";
  $("#save-status").textContent = "";
  const fixed = !!c?.builtin; // Elvin Ace: only the voice can be changed
  for (const field of [form.name, form.persona, form.greeting, $("#avatar-input")]) {
    field.disabled = fixed;
    field.classList.toggle("opacity-60", fixed);
  }
  for (const id of ["#avatar-label", "#avatar-hint"]) $(id).classList.toggle("hidden", fixed);
  $("#builtin-note").classList.toggle("hidden", !fixed);
  $("#voice-reset").classList.toggle("hidden", !fixed);
  form.name.value = c?.name || "";
  form.persona.value = c?.persona || "";
  form.greeting.value = c?.greeting || "";
  setAvatarPreview(c?.avatar_url ? `${c.avatar_url}?v=${encodeURIComponent(c.updated_at || "")}` : null, c?.name || "?");
  const keepWrap = $("#mode-keep-wrap");
  keepWrap.classList.toggle("hidden", !c || (fixed && !c.cloned));
  if (c) {
    $("#current-voice").textContent = `(${c.voice_label})`;
    const mode = fixed && !c.cloned ? "default" : "keep"; // Elvin Ace: straight to the list of voices
    form.querySelector(`input[name=voice_choice][value=${mode}]`).checked = true;
    selectVoice(c.voice_name);
  } else {
    form.querySelector("input[name=voice_choice][value=default]").checked = true;
  }
  showVoicePanels();
  editor.classList.remove("hidden");
  editor.scrollIntoView({ behavior: smooth(), block: "start" });
  (fixed ? $("#kokoro-voice") : form.name).focus();
}

function closeEditor() {
  recorder?.cancel();
  recorder = null;
  stopPlayback();
  editor.classList.add("hidden");
  editing = null;
}
$("#new-character").addEventListener("click", () => openEditor(null));
$("#editor-close").addEventListener("click", closeEditor);
$("#editor-cancel").addEventListener("click", closeEditor);

$("#avatar-input").addEventListener("change", (e) => {
  const f = e.target.files?.[0];
  if (!f) return;
  if (f.size > (limits.avatar_mb || 8) * 1024 * 1024) { toast(`The picture is larger than ${limits.avatar_mb} MB.`, { level: "warn" }); e.target.value = ""; return; }
  avatarFile = f;
  const reader = new FileReader();
  reader.addEventListener("load", () => setAvatarPreview(reader.result, form.name.value));
  reader.readAsDataURL(f);
});

/* ------------------------------------------------------------------ voice sample */
function describeSample(s) {
  const status = $("#sample-status");
  const secs = s.seconds;
  let text = `${secs.toFixed(1)} s sample ready`;
  let cls = "text-xs text-ok";
  if (secs <= MIN_S) { text = `${secs.toFixed(1)} s - too short: record more than ${MIN_S} s (8-15 s works best).`; cls = "text-xs text-bad"; }
  else if (s.trimmed) text += ` (trimmed to ${MAX_S} s)`;
  let peak = 0;
  for (let i = 0; i < s.samples.length; i += 64) peak = Math.max(peak, Math.abs(s.samples[i]));
  if (secs > MIN_S && peak < 0.02) { text = "The sample is almost silent - check the microphone."; cls = "text-xs text-bad"; }
  status.textContent = `${text}. Whisper turbo checks it when you save.`;
  status.className = cls;
  $("#sample-play").classList.remove("hidden");
}

function useSample(result) {
  if (result.seconds > MAX_S) {
    const keep = result.samples.subarray(0, Math.floor((MAX_S - 0.05) * result.sampleRate));
    result = { ...result, samples: keep, seconds: keep.length / result.sampleRate, wav: encodeWav(keep, result.sampleRate), trimmed: true };
  }
  sample = result;
  describeSample(result);
}

$("#rec-btn").addEventListener("click", async () => {
  if (recorder) {
    const r = recorder;
    recorder = null;
    $("#rec-label").textContent = "Converting…";
    const blob = await r.stop();
    finishRecording(blob);
    return;
  }
  const problem = micProblem();
  if (problem) { toast(`${problem} Upload a sample instead.`, { level: "warn", title: "Microphone" }); return; }
  stopPlayback();
  try {
    recorder = await openRecorder({
      maxSeconds: MAX_S,
      onLevel: (v) => { $("#rec-level").style.width = `${Math.round(v * 100)}%`; },
      onTick: (s) => { $("#rec-time").textContent = `${s.toFixed(1)} s`; },
      onAutoStop: (blob) => { recorder = null; finishRecording(blob); },
    });
    $("#rec-label").textContent = "Stop";
    $("#rec-dot").classList.remove("hidden");
    $("#sample-status").textContent = `Recording… read the text above; it stops by itself at ${MAX_S} s.`;
    $("#sample-status").className = "text-xs text-ink-muted";
  } catch (e) {
    recorder = null;
    toast(`${e.message} You can upload a sample instead.`, { level: "warn", title: "Microphone" });
  }
});

async function finishRecording(blob) {
  $("#rec-dot").classList.add("hidden");
  $("#rec-label").textContent = "Record again";
  $("#rec-level").style.width = "0%";
  if (!blob || !blob.size) { resetSample(); return; }
  try { useSample(await blobToWav(blob, SAMPLE_RATE)); } catch (e) { toast(e.message, { level: "error" }); resetSample(); }
}

$("#sample-input").addEventListener("change", async (e) => {
  const f = e.target.files?.[0];
  e.target.value = "";
  if (!f) return;
  if (f.size > 50 * 1024 * 1024) { toast("That file is too large for a voice sample.", { level: "warn" }); return; }
  $("#sample-status").textContent = "Converting the file…";
  try { useSample(await blobToWav(f, SAMPLE_RATE)); } catch (err) { toast(err.message, { level: "error" }); resetSample(); }
});

$("#sample-play").addEventListener("click", () => { if (sample) playSamples(sample.samples, sample.sampleRate).catch((e) => toast(e.message, { level: "error" })); });

/* Hear the chosen Kokoro voice before saving it. */
$("#voice-test").addEventListener("click", async () => {
  const button = $("#voice-test");
  const voice = $("#kokoro-voice").value || config.kokoro_default;
  button.disabled = true;
  const handle = await speak(TEST_SENTENCE, { voice });
  button.disabled = false;
  if (handle?.engine === "browser") toast(`Kokoro is not reachable, so ${voice} cannot be heard right now.`, { level: "warn" });
});

$("#voice-reset").addEventListener("click", async () => {
  const name = editing?.name;
  if (!editing) return;
  try {
    const saved = await api.del(`/api/characters/${editing.id}/voice`);
    closeEditor();
    toast(`${name} speaks with the original voice again (${saved.voice_label}).`, { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); }
});

/* Choose a Kokoro voice in the list. One the list does not have (Kokoro is down: only the common ones are listed) is
   added, so saving never swaps it for the default. */
function selectVoice(name) {
  const select = $("#kokoro-voice");
  const wanted = name && name !== select.options[0]?.dataset.voice ? name : "";
  if (wanted && ![...select.options].some((o) => o.value === wanted)) select.append(el("option", { value: wanted, text: wanted }));
  select.value = wanted;
}

function loadKokoroVoices() {
  api.get("/api/voice/kokoro-voices").then((r) => {
    const select = $("#kokoro-voice");
    const current = select.value;
    select.replaceChildren(el("option", { value: "", text: `${r.default} (default)`, "data-voice": r.default }), ...r.voices.filter((v) => v !== r.default).map((v) => el("option", { value: v, text: v })));
    selectVoice(current);
  }).catch(() => {});
}

/* ------------------------------------------------------------------ save */
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (recorder) { toast("Stop the recording first.", { level: "info" }); return; }
  const choice = voiceChoice();
  const name = form.name.value.trim();
  const persona = form.persona.value.trim();
  if (!name || persona.length < 10) { toast("Give the character a name and a persona of at least a sentence.", { level: "warn" }); return; }
  if (choice === "clone") {
    if (!sample) { toast("Record or upload a voice sample first.", { level: "warn" }); return; }
    if (sample.seconds <= MIN_S) { toast(`The sample must be longer than ${MIN_S} s.`, { level: "warn" }); return; }
    if (!$("#consent").checked) { toast("Tick the consent box: you must be the speaker or have their permission.", { level: "warn", title: "Consent required" }); return; }
  }
  $("#save-status").textContent = choice === "clone" ? "Checking the sample with Whisper turbo and adding the voice to the library (the first time the voice model loads it can take ~30 s)…" : "";
  const { ok } = await saving($("#save-btn"), async () => {
    if (!editing) {
      const fd = new FormData();
      fd.append("name", name);
      fd.append("persona", persona);
      fd.append("greeting", form.greeting.value.trim());
      fd.append("voice_mode", choice === "clone" ? "clone" : "default");
      fd.append("kokoro_voice", $("#kokoro-voice").value);
      fd.append("consent", choice === "clone" && $("#consent").checked ? "true" : "false");
      if (avatarFile) fd.append("avatar", avatarFile, avatarFile.name);
      if (choice === "clone") fd.append("sample", new Blob([sample.wav], { type: "audio/wav" }), "sample.wav");
      const created = await api.post("/api/characters", fd);
      if (created.voice_notice) toast(created.voice_notice, { level: "warn", title: `${created.name} is ready`, timeout: 12000 });
      else toast(`${created.name} is ready${created.cloned ? " with a cloned voice" : ""}.`, { level: "success" });
    } else {
      const id = editing.id;
      await api.patch(`/api/characters/${id}`, { ...(editing.builtin ? {} : { name, persona, greeting: form.greeting.value.trim() }), ...(choice === "default" ? { kokoro_voice: $("#kokoro-voice").value } : {}) });
      if (avatarFile) {
        const fd = new FormData();
        fd.append("avatar", avatarFile, avatarFile.name);
        await api.post(`/api/characters/${id}/avatar`, fd);
      }
      if (choice === "default" && editing.cloned) {
        await api.del(`/api/characters/${id}/voice`);
        await api.patch(`/api/characters/${id}`, { kokoro_voice: $("#kokoro-voice").value });
      }
      if (choice === "clone") {
        const fd = new FormData();
        fd.append("sample", new Blob([sample.wav], { type: "audio/wav" }), "sample.wav");
        fd.append("consent", "true");
        await api.post(`/api/characters/${id}/voice`, fd);
      }
    }
  });
  $("#save-status").textContent = "";
  if (ok) closeEditor();
});

loadKokoroVoices();
