/*! Elvin Ace - voice.js: speech in and out for every page.
    Importing it (import "../voice.js") handles the chat mic button: the page dispatches
    document "elvin:voice-input" {detail: {input}} -> a pulsing recorder pill -> WAV (16 kHz) -> POST /api/voice/transcribe
    (Whisper turbo) -> the text is inserted at the cursor. When Whisper is unavailable (503) the browser's own
    SpeechRecognition is used when present.
    Exports: startVoiceInput, stopVoiceInput, openRecorder, blobToWav, encodeWav, playAudioBytes, playSamples,
             stopPlayback, speak, micProblem.
    Live-talk helpers (also used by js/live/*): getVoiceStatus, recognitionClass, speakableText, transcribeWav,
             fetchSpeech, pickBrowserVoice, SentenceStream, splitSentences, labelDefaultVoice.
    The global mute (core/mute.js) stops everything played here; while it is on, speak() says so and stays silent.
    CSP note: audio is played through Web Audio (decodeAudioData) - never blob: URLs, which media-src would refuse. */
import { ApiError, api } from "./core/api.js";
import { isMuted, MUTED_TEXT, mutedNotice, onMute } from "./core/mute.js";
import { el, toast } from "./core/ui.js";

const MAX_DICTATION_S = 120;
const STATUS_TTL_MS = 30000;
let statusCache = null;
let session = null; // the running dictation (one at a time)
let playCtx = null;
let playing = null;

/* ------------------------------------------------------------------ capability checks */
export function micProblem() {
  if (!window.isSecureContext) return "The microphone only works over HTTPS or on this computer (localhost).";
  const policy = document.permissionsPolicy || document.featurePolicy;
  try {
    if (policy && !policy.allowsFeature("microphone")) {
      return "The microphone is switched off by this app's Permissions-Policy (microphone=()). It must allow microphone=(self).";
    }
  } catch { /* old browsers */ }
  if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") return "This browser cannot record audio.";
  return "";
}

function recognitionClass() { return window.SpeechRecognition || window.webkitSpeechRecognition || null; }

async function voiceStatus(force = false) {
  if (!force && statusCache && Date.now() - statusCache.t < STATUS_TTL_MS) return statusCache.data;
  try {
    const data = await api.get("/api/voice/status");
    statusCache = { t: Date.now(), data };
    return data;
  } catch {
    return { stt: { available: false, reason: "the app is not reachable" } };
  }
}

function micErrorText(err) {
  const name = err?.name || "";
  if (name === "NotAllowedError" || name === "SecurityError") return "Microphone access was blocked. Allow the microphone for this site (and check the app's Permissions-Policy).";
  if (name === "NotFoundError" || name === "OverconstrainedError") return "No microphone was found.";
  if (name === "NotReadableError") return "The microphone is busy in another app.";
  return err?.message || "The microphone could not be started.";
}

/* ------------------------------------------------------------------ recording */
/** Start recording. Returns {stop(): Promise<Blob>, cancel(), seconds(), mime}. */
export async function openRecorder({ maxSeconds = MAX_DICTATION_S, onLevel = null, onTick = null, onAutoStop = null } = {}) {
  const problem = micProblem();
  if (problem) throw new Error(problem);
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } });
  } catch (err) {
    throw new Error(micErrorText(err));
  }
  const types = ["audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/webm", "audio/mp4"];
  const mime = types.find((t) => window.MediaRecorder.isTypeSupported?.(t)) || "";
  const rec = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
  const chunks = [];
  rec.addEventListener("dataavailable", (e) => { if (e.data && e.data.size) chunks.push(e.data); });
  const Ctx = window.AudioContext || window.webkitAudioContext;
  const meterCtx = Ctx ? new Ctx() : null;
  let analyser = null;
  let samples = null;
  if (meterCtx) {
    analyser = meterCtx.createAnalyser();
    analyser.fftSize = 1024;
    meterCtx.createMediaStreamSource(stream).connect(analyser);
    samples = new Float32Array(analyser.fftSize);
  }
  const started = performance.now();
  let finishing = null;
  const seconds = () => (performance.now() - started) / 1000;
  const timer = setInterval(() => {
    if (analyser) {
      analyser.getFloatTimeDomainData(samples);
      let sum = 0;
      for (let i = 0; i < samples.length; i += 1) sum += samples[i] * samples[i];
      onLevel?.(Math.min(1, Math.sqrt(sum / samples.length) * 5));
    }
    onTick?.(seconds());
    if (seconds() >= maxSeconds) finish().then((blob) => onAutoStop?.(blob));
  }, 100);
  const cleanup = () => {
    clearInterval(timer);
    stream.getTracks().forEach((t) => t.stop());
    meterCtx?.close().catch(() => {});
  };
  function finish() {
    if (finishing) return finishing;
    finishing = new Promise((resolve) => {
      const done = () => { cleanup(); resolve(new Blob(chunks, { type: rec.mimeType || mime || "audio/webm" })); };
      if (rec.state === "inactive") { done(); return; }
      rec.addEventListener("stop", done, { once: true });
      rec.stop();
    });
    return finishing;
  }
  rec.start(250);
  return {
    stop: finish,
    cancel: () => { if (!finishing) { finishing = Promise.resolve(null); if (rec.state !== "inactive") rec.stop(); cleanup(); } },
    seconds,
    mime: rec.mimeType || mime,
  };
}

/* ------------------------------------------------------------------ WAV */
/** 16-bit PCM mono WAV from float samples. */
export function encodeWav(samples, sampleRate) {
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const text = (offset, s) => { for (let i = 0; i < s.length; i += 1) view.setUint8(offset + i, s.charCodeAt(i)); };
  text(0, "RIFF");
  view.setUint32(4, 36 + samples.length * 2, true);
  text(8, "WAVE");
  text(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  text(36, "data");
  view.setUint32(40, samples.length * 2, true);
  let offset = 44;
  for (let i = 0; i < samples.length; i += 1, offset += 2) {
    const v = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(offset, v < 0 ? v * 0x8000 : v * 0x7fff, true);
  }
  return buffer;
}

/** Any audio the browser can decode (recording, mp3, m4a, ogg, wav...) -> {wav, seconds, samples, sampleRate}. */
export async function blobToWav(blob, sampleRate = 16000) {
  const raw = await blob.arrayBuffer();
  const Ctx = window.AudioContext || window.webkitAudioContext;
  if (!Ctx || !window.OfflineAudioContext) throw new Error("This browser cannot convert audio.");
  const ctx = new Ctx();
  let decoded;
  try {
    decoded = await ctx.decodeAudioData(raw.slice(0));
  } catch {
    throw new Error("That audio could not be decoded by the browser.");
  } finally {
    ctx.close().catch(() => {});
  }
  const frames = Math.max(1, Math.ceil(decoded.duration * sampleRate));
  const offline = new OfflineAudioContext(1, frames, sampleRate);
  const src = offline.createBufferSource();
  src.buffer = decoded;
  src.connect(offline.destination);
  src.start();
  const rendered = await offline.startRendering();
  const mono = rendered.getChannelData(0);
  return { wav: encodeWav(mono, sampleRate), seconds: rendered.duration, samples: mono, sampleRate };
}

/* ------------------------------------------------------------------ playback (Web Audio: CSP safe) */
function audioContext() {
  const Ctx = window.AudioContext || window.webkitAudioContext;
  if (!Ctx) return null;
  if (!playCtx || playCtx.state === "closed") playCtx = new Ctx();
  return playCtx;
}

/* The running speak(): stopPlayback(), a newer speak() and the global mute each end the older one (run changes). */
let run = 0;

function stopSource() {
  if (!playing) return;
  try { playing.stop(); } catch { /* already stopped */ }
  playing = null;
}

/** Stop everything this module plays: speech (also the parts still to come), a recorded sample, the browser voice. */
export function stopPlayback() {
  run += 1;
  stopSource();
  if ("speechSynthesis" in window) window.speechSynthesis.cancel();
}
onMute((muted) => { if (muted) stopPlayback(); });

async function playBuffer(buffer, onEnd) {
  const ctx = audioContext();
  if (ctx.state === "suspended") await ctx.resume();
  if (isMuted()) throw new Error(MUTED_TEXT);
  stopSource();
  const src = ctx.createBufferSource();
  src.buffer = buffer;
  src.connect(ctx.destination);
  src.addEventListener("ended", () => { if (playing === src) playing = null; onEnd?.(); });
  src.start();
  playing = src;
  return { stop: () => { try { src.stop(); } catch { /* ended */ } }, duration: buffer.duration };
}

/** Play encoded audio bytes (wav/mp3/ogg...). */
export async function playAudioBytes(arrayBuffer, { onEnd = null } = {}) {
  const ctx = audioContext();
  if (!ctx) throw new Error("This browser cannot play audio.");
  const buffer = await ctx.decodeAudioData(arrayBuffer.slice(0));
  stopPlayback();
  return playBuffer(buffer, onEnd);
}

/** Play raw mono float samples (e.g. a recorded voice sample before it is saved). */
export async function playSamples(samples, sampleRate, { onEnd = null } = {}) {
  const ctx = audioContext();
  if (!ctx) throw new Error("This browser cannot play audio.");
  const buffer = ctx.createBuffer(1, samples.length, sampleRate);
  buffer.copyToChannel(samples, 0);
  stopPlayback();
  return playBuffer(buffer, onEnd);
}

function speakable(text) {
  return String(text || "").replace(/```[\s\S]*?```/g, " code block ").replace(/!\[[^\]]*\]\([^)]*\)/g, " ")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1").replace(/ ?\[\d{1,2}\]/g, "") // "[1]" = a web source's number: never read aloud
    .replace(/[#*_`>|~]+/g, " ").replace(/\s+/g, " ").trim().slice(0, 4000);
}

const FIRST_PART = 90; // characters: the first words are heard quickly ...
const NEXT_PART = 320; // ... the rest in larger pieces, each made while the one before it plays
const SPEECH_MAX = 20000;

const NEW_BLOCK = /^\s*(?:[-+*•]\s|\d{1,2}[.)]\s|#{1,6}\s|>|\||$)/; // a list item, heading, quote, table row or empty line

/* Markdown -> the pieces that are spoken one after another, cut at sentences. A heading, list item or paragraph
   without a full stop gets one, so the voice pauses there; a line that only wraps runs on. */
function speechParts(text) {
  const lines = speechView(String(text || "").slice(0, SPEECH_MAX), true).split("\n");
  let flat = "";
  lines.forEach((line, i) => {
    const words = speakable(line.replace(/^\s*[-+*•]\s+/, ""));
    if (!/[\p{L}\p{N}]/u.test(words)) return; // a rule, a table border
    const ends = NEW_BLOCK.test(line) || i + 1 >= lines.length || NEW_BLOCK.test(lines[i + 1]);
    flat += `${words}${ends && !/[.!?…:;,]["')\]”’]*$/.test(words) ? "." : ""}${ends ? "\n" : " "}`;
  });
  const parts = [];
  for (const sentence of splitSentences(flat, 1)) {
    const last = parts.length - 1;
    if (last >= 0 && parts[last].length + sentence.length < (last ? NEXT_PART : FIRST_PART)) parts[last] += ` ${sentence}`;
    else parts.push(sentence);
  }
  return parts;
}

/* The browser's own voice, one utterance per part (long ones are cut off by some browsers). */
function speakInBrowser(parts, { onEnd, quiet }) {
  if (!("speechSynthesis" in window)) {
    if (!quiet) toast("No voice is available on this device.", { level: "warn" });
    onEnd();
    return null;
  }
  const voice = pickBrowserVoice();
  parts.forEach((part, i) => {
    const utterance = new SpeechSynthesisUtterance(part);
    if (voice) utterance.voice = voice;
    if (i === parts.length - 1) utterance.addEventListener("end", onEnd);
    utterance.addEventListener("error", onEnd); // also when it is stopped
    window.speechSynthesis.speak(utterance);
  });
  if (!quiet) toast("Using the browser voice (no server voice is reachable).", { level: "info", timeout: 2500 });
  return { engine: "browser" };
}

/** Speak text in the voice of characterId, else of the chat's character, else of the default character (Characters
    page): cloned voice -> Kokoro -> the browser's speechSynthesis. ``voice``: a Kokoro voice to try out instead.
    Long texts are spoken part by part, so the first words are heard quickly. Resolves {engine, stop(), duration} once
    it speaks; null when nothing is spoken - with a notice while the sound is off (core/mute.js). ``quiet``: no toasts. */
export async function speak(text, { chatId = null, characterId = null, voice = null, onEnd = null, quiet = false } = {}) {
  const parts = speechParts(text);
  if (!parts.length) return null;
  if (isMuted()) {
    if (!quiet) mutedNotice();
    return null;
  }
  stopPlayback();
  const mine = run;
  const ctrl = new AbortController();
  let ended = false;
  const end = () => {
    if (ended) return;
    ended = true;
    ctrl.abort(); // a part made ahead is not needed any more
    onEnd?.();
  };
  const make = (i) => {
    if (i >= parts.length) return null;
    const part = fetchSpeech(parts[i], { chatId, characterId, voice, signal: ctrl.signal })
      .then(async (res) => ({ ...res, buffer: await audioContext().decodeAudioData(res.bytes) }));
    part.catch(() => { /* dealt with when its turn comes */ });
    return part;
  };
  const handle = { stop: () => { if (mine === run) stopPlayback(); }, duration: null };
  let part = null;
  try { part = await make(0); } catch { /* no server voice: the browser speaks */ }
  if (mine !== run) { // stopped or muted while the first words were made
    end();
    return null;
  }
  if (!part) {
    const spoken = speakInBrowser(parts, { onEnd: end, quiet });
    return spoken && { ...handle, ...spoken };
  }
  if (part.note && !quiet) toast(part.note, { level: "info", timeout: 5000, title: "Voice" });
  const { engine, buffer } = part;
  (async () => {
    for (let i = 0; mine === run; i += 1) {
      const ahead = make(i + 1);
      await new Promise((resolve) => { playBuffer(part.buffer, resolve).catch(resolve); });
      if (!ahead || mine !== run) break;
      try { part = await ahead; } catch {
        if (mine === run) { speakInBrowser(parts.slice(i + 1), { onEnd: end, quiet: true }); return; }
      }
    }
    end();
  })();
  return { ...handle, engine, duration: parts.length === 1 ? buffer.duration : null };
}

/* ------------------------------------------------------------------ live-talk helpers */
/** /api/voice/status (cached 30 s): {stt: {available, reason}, voice, runtime, kokoro: {configured}, limits}. */
export function getVoiceStatus(force = false) { return voiceStatus(force); }
export { recognitionClass };
/** Markdown -> words for a voice (code blocks named, links reduced to their text, markers dropped). */
export function speakableText(text) { return speakable(text); }

/** POST a 16 kHz WAV to Whisper turbo -> {text, language, duration}. Throws ApiError (503 = Whisper unavailable). */
export async function transcribeWav(wav, { language = "", signal } = {}) {
  const fd = new FormData();
  fd.append("file", new Blob([wav], { type: "audio/wav" }), "speech.wav");
  fd.append("language", language);
  return api.post("/api/voice/transcribe", fd, { signal });
}

/** Server speech for one piece of text: cloned voice -> Kokoro. Resolves {bytes, engine, voice, note};
    throws ApiError (503 = no server voice: speak it with the browser's speechSynthesis instead). */
export async function fetchSpeech(text, { chatId = null, characterId = null, voice = null, signal } = {}) {
  const res = await api.post("/api/voice/speak", { text: String(text || "").slice(0, 4000), chat_id: chatId || undefined,
    character_id: characterId || undefined, voice: voice || undefined }, { raw: true, signal });
  if (!res.ok) {
    let detail = "";
    try { detail = (await res.json()).detail || ""; } catch { /* not JSON */ }
    throw new ApiError(res.status, detail || `HTTP ${res.status}`);
  }
  return { bytes: await res.arrayBuffer(), engine: res.headers.get("X-Voice-Engine") || "server",
    voice: res.headers.get("X-Voice-Name") || "", note: res.headers.get("X-Voice-Note") || "" };
}

/** Name the "no character" choice of a character picker after who speaks there: the default character. */
export function labelDefaultVoice(select, characters) {
  const speaker = characters.find((c) => c.is_default);
  if (speaker && !speaker.builtin && select.options[0]) select.options[0].textContent = `Elvin (${speaker.name}'s voice)`;
}

/** A pleasant English browser voice for the speechSynthesis fallback (null = the browser default). */
export function pickBrowserVoice(lang = navigator.language || "en") {
  if (!("speechSynthesis" in window)) return null;
  const voices = window.speechSynthesis.getVoices();
  const base = String(lang).toLowerCase().slice(0, 2);
  const local = voices.filter((v) => v.lang && v.lang.toLowerCase().startsWith(base));
  const pool = local.length ? local : voices.filter((v) => v.lang && v.lang.toLowerCase().startsWith("en"));
  for (const name of ["aria", "jenny", "zira", "samantha", "libby", "sonia", "natural", "female"]) {
    const found = pool.find((v) => v.name.toLowerCase().includes(name));
    if (found) return found;
  }
  return pool[0] || null;
}

/* Sentence splitting for streamed replies (ported from NEURONYX core/text.py): a reply is spoken sentence by
   sentence while it is still streaming. Code blocks are never read out (one "code block" placeholder instead). */
const ABBREVIATIONS = new Set(["mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "e.g", "i.e", "approx", "no", "fig", "inc", "ltd"]);
const CLOSERS = " \n\t\"')”";

function sentenceBoundaries(text, final = true) {
  const cuts = [];
  let start = 0;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (ch === "\n") { cuts.push(i + 1); start = i + 1; continue; }
    if (!".!?…".includes(ch)) continue;
    if (i + 1 >= text.length) { if (final) cuts.push(i + 1); continue; }
    if (!CLOSERS.includes(text[i + 1])) continue;
    if (ch === ".") {
      const tail = text.slice(start, i).trim().split(/\s+/);
      const last = (tail[tail.length - 1] || "").toLowerCase();
      // "Dr." / "e.g." / a single initial ("J. Smith") do not end a sentence
      if (ABBREVIATIONS.has(last.replace(/\.+$/, "")) || (last.length === 1 && last.toUpperCase() !== last.toLowerCase())) continue;
    }
    cuts.push(i + 1);
    start = i + 1;
  }
  return cuts;
}

/** Split text into speakable sentences; very short ones are merged forward. */
export function splitSentences(text, minChars = 18) {
  const pieces = [];
  let previous = 0;
  for (const cut of [...sentenceBoundaries(text), text.length]) {
    const piece = text.slice(previous, cut).trim();
    if (piece) pieces.push(piece);
    previous = cut;
  }
  const merged = [];
  for (const piece of pieces) {
    if (merged.length && merged[merged.length - 1].length < minChars) merged[merged.length - 1] += ` ${piece}`;
    else merged.push(piece);
  }
  return merged;
}

/* The part of a (streaming) Markdown reply that can be spoken: fenced code is replaced by one placeholder; with
   final=false a trailing "`" or "``" is held back (it may become a fence). Prefix-stable as text is appended. */
function speechView(raw, final) {
  let out = "";
  let inFence = false;
  let i = 0;
  while (i < raw.length) {
    if (raw.startsWith("```", i)) {
      if (!inFence) out += " (code block) ";
      inFence = !inFence;
      const eol = raw.indexOf("\n", i + 3);
      i = eol < 0 ? raw.length : eol + 1;
      continue;
    }
    if (!final && raw[i] === "`" && raw.length - i < 3 && raw.slice(i).split("").every((c) => c === "`")) break;
    if (!inFence) out += raw[i];
    i += 1;
  }
  return out;
}

/** Feed streamed text deltas, get complete sentences as soon as they end (NEURONYX SentenceStream). */
export class SentenceStream {
  constructor(minChars = 28) {
    this.minChars = minChars;
    this.raw = "";
    this.viewLength = 0;
    this.pending = "";
  }

  feed(delta) {
    this.raw += String(delta || "");
    const view = speechView(this.raw, false);
    this.pending += view.slice(this.viewLength);
    this.viewLength = view.length;
    const cuts = sentenceBoundaries(this.pending, false);
    if (!cuts.length) return [];
    const last = cuts[cuts.length - 1];
    const head = this.pending.slice(0, last);
    this.pending = this.pending.slice(last);
    const parts = splitSentences(head, this.minChars);
    if (parts.length && parts[parts.length - 1].length < this.minChars) {
      this.pending = `${parts.pop()} ${this.pending.trimStart()}`; // too short alone: joins what follows
    }
    return parts;
  }

  /** The rest, once the reply has ended. */
  flush() {
    const view = speechView(this.raw, true);
    this.pending += view.slice(this.viewLength);
    this.viewLength = view.length;
    const rest = this.pending.trim();
    this.pending = "";
    return rest ? splitSentences(rest, this.minChars) : [];
  }

  /** Everything fed so far (raw Markdown). */
  get text() { return this.raw; }
}

/* ------------------------------------------------------------------ dictation UI */
const fmt = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;

function insertText(input, text) {
  if (!input || !text) return;
  const start = input.selectionStart ?? input.value.length;
  const end = input.selectionEnd ?? input.value.length;
  const before = input.value.slice(0, start);
  const after = input.value.slice(end);
  const pad = before && !/\s$/.test(before) ? " " : "";
  const tail = after && !/^\s/.test(after) ? " " : "";
  const piece = `${pad}${text.trim()}${tail}`;
  if (typeof input.setRangeText === "function") input.setRangeText(piece, start, end, "end");
  else input.value = before + piece + after;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.focus();
}

function micButton(active) {
  const btn = document.getElementById("voice-btn");
  if (!btn) return;
  btn.classList.toggle("text-bad", active);
  btn.setAttribute("aria-pressed", String(active));
}

function buildPill(input, { onStop, onCancel }) {
  const level = el("i", { class: "block h-full w-0 rounded-full bg-gradient-to-r from-ok to-brand-400 transition-[width] duration-75" });
  const label = el("span", { class: "text-sm font-medium", text: "Listening…" });
  const time = el("span", { class: "text-xs tabular-nums text-ink-faint", text: "0:00" });
  const interim = el("div", { class: "hidden max-w-[60vw] truncate text-xs text-ink-muted" });
  const stopBtn = el("button", { title: "Stop recording and turn the speech into text", type: "button", class: "btn btn-primary btn-sm" }, "Stop");
  const cancelBtn = el("button", { title: "Throw the recording away", type: "button", class: "btn-ghost btn-xs" }, "Cancel");
  stopBtn.addEventListener("click", onStop);
  cancelBtn.addEventListener("click", onCancel);
  const dot = el("span", { class: "relative flex size-3" },
    el("span", { class: "absolute inline-flex h-full w-full rounded-full bg-bad opacity-75 animate-ping" }),
    el("span", { class: "relative inline-flex size-3 rounded-full bg-bad" }));
  const pill = el("div", { class: "voice-pill fixed z-[75] flex flex-col gap-1 rounded-2xl border border-line bg-surface-1/95 backdrop-blur-xl shadow-2xl px-4 py-2.5 animate-pop", role: "status", "aria-live": "polite" },
    el("div", { class: "flex items-center gap-3" }, dot, label, time,
      el("span", { class: "h-1.5 w-20 rounded-full bg-surface-3 overflow-hidden", "aria-hidden": "true" }, level), stopBtn, cancelBtn),
    interim);
  document.body.append(pill);
  const place = () => {
    const r = input?.getBoundingClientRect?.();
    const w = pill.offsetWidth || 320;
    const left = r ? Math.min(Math.max(8, r.left + r.width / 2 - w / 2), window.innerWidth - w - 8) : window.innerWidth / 2 - w / 2;
    const top = r ? Math.max(8, r.top - pill.offsetHeight - 12) : window.innerHeight - pill.offsetHeight - 96;
    pill.style.left = `${left}px`;
    pill.style.top = `${top}px`;
  };
  place();
  window.addEventListener("resize", place);
  return {
    level: (v) => { level.style.width = `${Math.round(v * 100)}%`; },
    tick: (s) => { time.textContent = fmt(s); },
    state: (text) => { label.textContent = text; },
    interim: (text) => { interim.textContent = text; interim.classList.toggle("hidden", !text); place(); },
    busy: () => { stopBtn.disabled = true; dot.classList.add("opacity-40"); },
    remove: () => { window.removeEventListener("resize", place); pill.remove(); },
  };
}

function onKey(e) {
  if (e.key === "Escape" && session) { e.stopPropagation(); session.cancel(); }
}

function endSession() {
  session?.pill.remove();
  session = null;
  micButton(false);
  document.removeEventListener("keydown", onKey, true);
}

async function transcribeBlob(blob, input) {
  let wav;
  try {
    ({ wav } = await blobToWav(blob, 16000));
  } catch (e) {
    toast(e.message, { level: "error", title: "Speech input" });
    return "error";
  }
  const fd = new FormData();
  fd.append("file", new Blob([wav], { type: "audio/wav" }), "speech.wav");
  fd.append("language", "");
  try {
    const res = await api.post("/api/voice/transcribe", fd);
    const text = (res.text || "").trim();
    if (!text) { toast("I did not catch any words - try again a little closer to the microphone.", { level: "warn" }); return "empty"; }
    insertText(input, text);
    return "ok";
  } catch (e) {
    if (e.status === 503) return "unavailable";
    toast(e.message, { level: "error", title: "Transcription failed" });
    return "error";
  }
}

function startRecognition(input) {
  const SR = recognitionClass();
  if (!SR) return false;
  const problem = micProblem();
  if (problem && !problem.startsWith("This browser")) { toast(problem, { level: "warn", title: "Speech input" }); return true; }
  const recognition = new SR();
  recognition.lang = document.documentElement.lang && document.documentElement.lang !== "en" ? document.documentElement.lang : (navigator.language || "en-US");
  recognition.interimResults = true;
  recognition.continuous = true;
  let finalText = "";
  const pill = buildPill(input, { onStop: () => recognition.stop(), onCancel: () => { finalText = ""; recognition.abort(); } });
  pill.state("Listening (browser)…");
  const started = performance.now();
  const timer = setInterval(() => {
    const s = (performance.now() - started) / 1000;
    pill.tick(s);
    if (s > MAX_DICTATION_S) recognition.stop();
  }, 250);
  recognition.addEventListener("result", (event) => {
    let interim = "";
    for (let i = event.resultIndex; i < event.results.length; i += 1) {
      const r = event.results[i];
      if (r.isFinal) finalText += `${r[0].transcript} `;
      else interim += r[0].transcript;
    }
    pill.interim(interim || finalText.slice(-120));
    pill.level(interim ? 0.6 : 0.2);
  });
  recognition.addEventListener("error", (event) => {
    if (event.error && event.error !== "aborted" && event.error !== "no-speech") toast(`Browser speech recognition: ${event.error}`, { level: "warn" });
  });
  recognition.addEventListener("end", () => {
    clearInterval(timer);
    if (finalText.trim()) insertText(input, finalText);
    endSession();
  });
  session = { pill, cancel: () => { finalText = ""; recognition.abort(); }, stop: () => recognition.stop() };
  micButton(true);
  document.addEventListener("keydown", onKey, true);
  try { recognition.start(); } catch (e) { toast(e.message, { level: "error" }); endSession(); }
  return true;
}

/** Start (or, when already listening, stop) dictation into a textarea / input. */
export async function startVoiceInput(input) {
  if (session) { session.stop(); return; }
  const status = await voiceStatus();
  const whisper = !!status?.stt?.available;
  if (!whisper) {
    if (startRecognition(input)) return;
    toast(`Speech input is not available: ${status?.stt?.reason || "Whisper turbo is not installed"} and this browser has no speech recognition.`, { level: "warn", title: "Speech input" });
    return;
  }
  const problem = micProblem();
  if (problem) { toast(problem, { level: "warn", title: "Microphone" }); return; }
  api.post("/api/voice/warm", {}).catch(() => {}); // load Whisper while the user speaks
  let recorder = null;
  const pill = buildPill(input, {
    onStop: () => session?.stop(),
    onCancel: () => session?.cancel(),
  });
  session = {
    pill,
    cancel: () => { recorder?.cancel(); endSession(); },
    stop: async () => {
      if (!recorder || session?.stopping) return;
      session.stopping = true;
      const secs = recorder.seconds();
      const blob = await recorder.stop();
      if (!blob || secs < 0.4) { toast("That was too short.", { level: "info", timeout: 1800 }); endSession(); return; }
      pill.busy();
      pill.state("Transcribing with Whisper turbo…");
      pill.level(0);
      const result = await transcribeBlob(blob, input);
      endSession();
      if (result === "unavailable") {
        if (recognitionClass()) {
          toast("Whisper turbo is busy or unavailable - please say it again, the browser is listening now.", { level: "info", timeout: 4000 });
          statusCache = null;
          startRecognition(input);
        } else {
          toast("Whisper turbo is not available right now and this browser has no speech recognition.", { level: "warn" });
        }
      }
    },
  };
  micButton(true);
  document.addEventListener("keydown", onKey, true);
  try {
    recorder = await openRecorder({
      maxSeconds: MAX_DICTATION_S,
      onLevel: (v) => pill.level(v),
      onTick: (s) => pill.tick(s),
      onAutoStop: () => session?.stop(),
    });
  } catch (e) {
    endSession(); // browser speech recognition needs the same microphone, so it is not tried here
    toast(e.message, { level: "warn", title: "Microphone" });
  }
}

export function stopVoiceInput() { session?.stop(); }

document.addEventListener("elvin:voice-input", (event) => {
  const input = event.detail?.input || document.activeElement;
  startVoiceInput(input);
});
