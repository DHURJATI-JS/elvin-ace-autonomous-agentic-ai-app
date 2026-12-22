/*! Elvin Ace - core/mute.js: the global mute of this device (speaker button in the top bar, Alt+M, Ctrl+K "Mute").
    Muting stops everything that plays right now and keeps it silent until the sound is switched on again: spoken
    replies and live talk (voice.js, live/engine.js), notification sounds (palette.js), every <audio> / <video> of a
    page and embedded YouTube players. Remembered per device (localStorage), shared by its open tabs.
    Exports: isMuted, setMuted, toggleMute, onMute(fn) -> unsubscribe, mutedNotice (the "sound is off" toast),
             playerUrl (an embed URL that follows the switch), initMute (core/shell.js calls it once per page). */
import { $$, toast } from "./ui.js";

const KEY = "elvin.muted";
const EVENT = "elvin:mute";
const NOTICE_MS = 4000;
const YOUTUBE = /^https:\/\/www\.youtube(-nocookie)?\.com\/embed\//;
export const MUTED_TEXT = "Sound is off on this device. Press the speaker button in the top bar (Alt+M) to switch it on.";
const silenced = new WeakSet(); // players this switch muted: only those get their sound back (camera previews stay mute)
let fallback = false; // storage blocked (private mode): the state lives as long as the page
let noticeAt = -NOTICE_MS;

export function isMuted() {
  try { return localStorage.getItem(KEY) === "1"; } catch { return fallback; }
}

export function setMuted(on, { announce = false } = {}) {
  fallback = !!on;
  try { localStorage.setItem(KEY, on ? "1" : "0"); } catch { /* storage blocked */ }
  apply();
  if (announce) toast(on ? "Sound off on this device" : "Sound on", { level: "info", timeout: 1800 });
}

export function toggleMute(options) { setMuted(!isMuted(), options); }

/** fn(muted) after every change, also one made in another tab of this device. Returns the unsubscribe function. */
export function onMute(fn) {
  const listener = (e) => fn(e.detail.muted);
  document.addEventListener(EVENT, listener);
  return () => document.removeEventListener(EVENT, listener);
}

/** Say why nothing is heard (at most one toast every few seconds). */
export function mutedNotice() {
  if (performance.now() - noticeAt < NOTICE_MS) return;
  noticeAt = performance.now();
  toast(MUTED_TEXT, { level: "info", timeout: NOTICE_MS, title: "Muted" });
}

/** The address for an embedded player: YouTube then obeys the switch, and starts silent while the sound is off. */
export function playerUrl(url) {
  if (!YOUTUBE.test(url || "")) return url;
  const address = new URL(url);
  address.searchParams.set("enablejsapi", "1");
  if (isMuted()) address.searchParams.set("mute", "1");
  return address.href;
}

/* ------------------------------------------------------------------ players on the page */
function silence(media) {
  if (media.muted) return;
  media.muted = true;
  silenced.add(media);
}

function applyToPlayers(muted) {
  for (const media of $$("audio, video")) {
    if (!muted) {
      if (silenced.has(media)) media.muted = false;
      silenced.delete(media);
    } else if (!media.muted) {
      if (!media.paused) media.pause(); // "stops what is playing": it does not run on in silence
      silence(media);
    }
  }
  for (const frame of $$("iframe")) {
    if (!YOUTUBE.test(frame.src)) continue;
    for (const func of muted ? ["pauseVideo", "mute"] : ["unMute"]) {
      frame.contentWindow?.postMessage(JSON.stringify({ event: "command", func, args: "" }), new URL(frame.src).origin);
    }
  }
}

/* While the sound is off: a player that starts stays silent and says why; so does one turned up with its own button.
   Players the page keeps muted itself (a camera preview, a help clip) are left alone. */
function keepSilent(e) {
  const media = e.target;
  if (!isMuted() || !(media instanceof HTMLMediaElement) || (media.muted && !silenced.has(media))) return;
  const turnedUp = !media.muted;
  if (turnedUp) silence(media);
  if (turnedUp || e.type === "play") mutedNotice();
}

/* ------------------------------------------------------------------ the switch */
function syncButtons(muted) {
  for (const button of $$('[data-action="toggle-mute"]')) {
    button.title = muted ? "Sound is off on this device - click to hear Elvin, notifications, music and video again (Alt+M)"
      : "Sound is on - click to mute everything on this device: spoken replies, live talk, notification sounds, music and video (Alt+M)";
    button.setAttribute("aria-pressed", String(muted));
    button.classList.toggle("text-warn", muted);
    button.querySelector("[data-sound=on]")?.classList.toggle("hidden", muted);
    button.querySelector("[data-sound=off]")?.classList.toggle("hidden", !muted);
  }
}

function apply() {
  const muted = isMuted();
  if (muted && "speechSynthesis" in window) window.speechSynthesis.cancel(); // the browser's own voice
  applyToPlayers(muted);
  syncButtons(muted);
  document.dispatchEvent(new CustomEvent(EVENT, { detail: { muted } }));
}

function onKey(e) {
  if (e.code !== "KeyM" || !e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || e.repeat) return;
  e.preventDefault(); // works while typing too: Alt+M writes nothing anyone wants in a message
  toggleMute({ announce: true });
}

export function initMute() {
  syncButtons(isMuted());
  document.addEventListener("keydown", onKey);
  document.addEventListener("play", keepSilent, true); // media events do not bubble: caught on their way down
  document.addEventListener("volumechange", keepSilent, true);
  window.addEventListener("storage", (e) => { if (e.key === KEY || e.key === null) apply(); }); // another tab
}
