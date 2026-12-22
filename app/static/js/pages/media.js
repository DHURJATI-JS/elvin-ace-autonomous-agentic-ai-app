/*! Elvin Ace - media page: create (smart / image / music) through the AI queue, live job progress, the library
    (AJAX pagination + live sync across devices), a global player that keeps playing while filters and pages change
    (and resumes after a reload), uploads with a rights checkbox (virus-scanned), and the mood companion. */
import { api, qs } from "../core/api.js";
import { $, $$, confirmDialog, debounce, dialog, el, fmtBytes, timeAgo, toast, smooth } from "../core/ui.js";
import { on, onSync } from "../core/realtime.js";
import { liveList } from "../core/list.js";
import { setMarkdown } from "../core/md.js";
import { playerUrl } from "../core/mute.js";
import { state as shellState } from "../core/shell.js";
import { contextMenu, copyText } from "../menus.js";

const root = $("#media-root");
const config = JSON.parse(root.dataset.config || "{}");
const pagePath = root.dataset.pagePath || "/media";
const filesUpload = root.dataset.filesUpload === "true";
const MOODS = config.moods || [];
const PLAYER_KEY = "elvin.media.player";
const MEDIA_JOB = /^(media\.|mood\.today)/;

/* ------------------------------------------------------------------ small DOM helpers */
const NS = "http://www.w3.org/2000/svg";
function fillIcon(d, cls = "size-5") {
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "currentColor");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("class", cls);
  const p = document.createElementNS(NS, "path");
  p.setAttribute("d", d);
  svg.append(p);
  return svg;
}
function lineIcon(d, cls = "size-5") {
  const svg = fillIcon(d, cls);
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.8");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  return svg;
}
const ICON = {
  play: "M8 5v14l11-7z",
  pause: "M6 5h4v14H6zM14 5h4v14h-4z",
  heart: "M12 20s-7-4.4-9-9a5 5 0 0 1 9-3 5 5 0 0 1 9 3c-2 4.6-9 9-9 9z",
  music: "M9 18V5l12-2v13M6 21a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM18 19a3 3 0 1 0 0-6 3 3 0 0 0 0 6z",
  image: "M3 6a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM9 12a2 2 0 1 0 0-4 2 2 0 0 0 0 4zM21 16l-5-5-9 9",
  video: "M3 6a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM17 10l4-3v10l-4-3",
  link: "M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1",
};
const audio = $("#player-audio");
const bar = $("#player");
const player = { current: null, queue: [], seeking: false };
const fmtTime = (s) => (Number.isFinite(s) ? `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}` : "0:00");

/* ------------------------------------------------------------------ filters (kept in the URL, no reload) */
const filters = { kind: "", source: "", favorite: "", mood: "", q: "" };

function readUrl() {
  const p = new URLSearchParams(location.search);
  for (const key of Object.keys(filters)) filters[key] = p.get(key) || "";
}
function listParams() {
  return { kind: filters.kind, source: filters.source, favorite: filters.favorite ? "true" : undefined, mood: filters.mood, q: filters.q };
}
function writeUrl(push) {
  const keep = new URLSearchParams(location.search).get("play");
  const url = pagePath + qs({ ...Object.fromEntries(Object.entries(filters).filter(([, v]) => v)), play: keep || undefined });
  history[push ? "pushState" : "replaceState"]({ filters: { ...filters } }, "", url);
}
function syncFilterUi() {
  $$(".kind-opt").forEach((b) => {
    const match = (b.dataset.kind || "") === filters.kind && (b.dataset.source || "") === filters.source && (b.dataset.favorite || "") === filters.favorite;
    b.setAttribute("aria-checked", String(match));
  });
  $("#mood-filter").value = filters.mood;
  const search = $("#media-search");
  if (document.activeElement !== search) search.value = filters.q;
}
function applyFilters(push = true) {
  writeUrl(push);
  syncFilterUi();
  list.setParams(listParams());
}

/* ------------------------------------------------------------------ library cards */
function kindIcon(kind) {
  return lineIcon(ICON[kind === "music" ? "music" : kind === "image" ? "image" : kind === "video" ? "video" : "link"], "size-9 opacity-70");
}
function heart(on) {
  const svg = lineIcon(ICON.heart, "size-[18px]");
  if (on) svg.setAttribute("fill", "currentColor");
  return svg;
}
function moodChips(item, max = 3) {
  return (item.moods || []).slice(0, max).map((m) => el("span", { class: "badge", text: m }));
}
function metaLine(item) {
  const bits = [];
  if (item.kind === "music" && item.meta?.duration) bits.push(fmtTime(item.meta.duration));
  if (item.kind === "image" && item.meta?.width) bits.push(`${item.meta.width}×${item.meta.height}`);
  if (item.meta?.duration && item.kind !== "music") bits.push(String(item.meta.duration));
  if (item.source === "youtube") bits.push("YouTube");
  else if (item.source === "upload") bits.push("uploaded");
  else bits.push("AI");
  bits.push(timeAgo(item.created_at));
  return bits.join(" · ");
}

const shown = new Map(); // id -> library item of a rendered card (right-click menus)

function card(item) {
  const fav = el("button", { type: "button", class: `absolute top-2 right-2 btn-icon size-8 rounded-full bg-black/35 backdrop-blur ${item.favorite ? "text-bad" : "text-white"} hover:text-bad`, "aria-label": item.favorite ? "Remove from favourites" : "Add to favourites", "aria-pressed": String(!!item.favorite) }, heart(item.favorite));
  fav.addEventListener("click", (e) => { e.stopPropagation(); toggleFavorite(item); });
  let visual;
  const photo = item.kind === "image" && !!item.thumb; // a click opens the photo viewer (core/photo-viewer.js) directly
  if (item.thumb) visual = el("img", { src: item.thumb, alt: item.kind === "image" ? item.title : "", loading: "lazy", class: "absolute inset-0 size-full object-cover transition duration-300 group-hover:scale-[1.03]",
    dataset: photo ? { viewer: "", viewerSrc: `/api/media/items/${item.id}/file`, viewerName: item.title } : {} });
  else visual = el("div", { class: "absolute inset-0 grid place-items-center bg-gradient-to-br from-brand-500/30 via-surface-2 to-accent/20 text-ink-muted" }, kindIcon(item.kind));
  const playing = player.current?.id === item.id && !audio.paused;
  const play = item.kind === "image" ? null : el("button", { type: "button", class: "absolute bottom-2 right-2 size-10 rounded-full bg-brand-500 text-white grid place-items-center shadow-lg transition hover:scale-105 active:scale-95", "aria-label": `Play ${item.title}`, dataset: { play: item.id } }, fillIcon(playing ? ICON.pause : ICON.play, "size-5"));
  if (play) play.addEventListener("click", (e) => { e.stopPropagation(); playItem(item); });
  const details = photo ? el("button", { type: "button", class: "absolute bottom-2 right-2 btn-icon size-8 rounded-full bg-black/35 backdrop-blur text-white hover:text-brand-300", "aria-label": `Details of ${item.title}`, title: "Details: prompt, download, moods and delete" }, lineIcon(ICON.info || "M12 16v-4m0-4h.01M12 22a10 10 0 1 1 0-20 10 10 0 0 1 0 20Z", "size-4")) : null;
  if (details) details.addEventListener("click", (e) => { e.stopPropagation(); openItem(item); });
  const kindBadge = el("span", { class: "absolute top-2 left-2 badge bg-black/65 text-white backdrop-blur", text: item.kind === "link" ? "link" : item.kind });
  const frame = el("div", { class: "relative aspect-square overflow-hidden bg-surface-2 cursor-pointer", role: "button", tabindex: "0", "aria-label": `Open ${item.title}` }, visual, kindBadge, fav, play, details);
  const openIt = () => (photo ? visual.click() : openItem(item)); // a synthetic click reaches the viewer like a real one
  frame.addEventListener("click", (e) => { if (!photo || e.target !== visual) openItem(item); });
  frame.addEventListener("keydown", (e) => { if ((e.key === "Enter" || e.key === " ") && e.target === frame) { e.preventDefault(); openIt(); } });
  shown.set(item.id, item);
  return el("article", { class: `card card-hover group overflow-hidden flex flex-col ${playing ? "ring-2 ring-brand-500/60" : ""}`, dataset: { id: item.id } },
    frame,
    el("div", { class: "p-2.5 min-w-0 space-y-1" },
      el("div", { class: "text-[13.5px] font-medium truncate", title: item.title, text: item.title }),
      el("div", { class: "text-[11px] text-ink-faint truncate", text: metaLine(item) }),
      el("div", { class: "flex flex-wrap gap-1" }, moodChips(item))));
}

function fixGridExtras() {
  // liveList puts its "load more" button / empty state / sentinel into the grid: let them span the full width
  [...grid.children].forEach((child) => { if (!child.classList.contains("contents")) child.classList.add("col-span-full"); });
  grid.querySelectorAll(":scope > .contents > .skeleton, :scope > .contents > .alert").forEach((n) => n.classList.add("col-span-full", "h-40"));
}

let loadedItems = [];
const grid = $("#media-grid");
if (grid) grid.dataset.viewerGroup = ""; // previous / next in the viewer walk through the gallery
readUrl();
const list = liveList({
  container: grid, url: "/api/media/items", render: card, entity: "media", params: listParams(), limit: 24,
  empty: "Nothing here yet - create something on the left or upload your own media.",
  onLoaded: (page, items) => {
    loadedItems = [...items.values()].map((v) => v.item);
    $("#library-total").textContent = page.total != null ? `(${page.total})` : "";
    fixGridExtras();
  },
});
fixGridExtras();

async function toggleFavorite(item) {
  try {
    const data = await api.patch(`/api/media/items/${item.id}`, { favorite: !item.favorite });
    item.favorite = data.favorite;
    toast(data.favorite ? "Added to favourites" : "Removed from favourites", { level: "success", timeout: 1500 });
  } catch (e) { toast(e.message, { level: "error" }); }
}

/* ------------------------------------------------------------------ global player */

function showPlayer(item) {
  bar.classList.remove("hidden");
  $("#player-title").textContent = item.title;
  $("#player-sub").textContent = [(item.moods || []).slice(0, 2).join(", "), item.source === "generated" ? "AI music" : item.source].filter(Boolean).join(" · ");
  const cover = $("#player-cover");
  cover.replaceChildren(item.thumb ? el("img", { src: item.thumb, alt: "", class: "size-full object-cover" }) : lineIcon(ICON.music, "size-5"));
  if ("mediaSession" in navigator && window.MediaMetadata) {
    navigator.mediaSession.metadata = new window.MediaMetadata({ title: item.title, artist: "Elvin Ace", artwork: item.thumb ? [{ src: item.thumb, sizes: "480x480", type: "image/jpeg" }] : [] });
  }
}
function updatePlayIcon() {
  const paused = audio.paused;
  $(".player-play-icon").classList.toggle("hidden", !paused);
  $(".player-pause-icon").classList.toggle("hidden", paused);
  $("#player-toggle").setAttribute("aria-label", paused ? "Play" : "Pause");
  $$("[data-play]").forEach((b) => b.replaceChildren(fillIcon(Number(b.dataset.play) === player.current?.id && !paused ? ICON.pause : ICON.play, "size-5")));
}
function persist(force = false) {
  if (!player.current) { sessionStorage.removeItem(PLAYER_KEY); return; }
  const now = Date.now();
  if (!force && now - (persist.last || 0) < 2000) return;
  persist.last = now;
  const { id, title, url, thumb, moods, source, kind } = player.current;
  sessionStorage.setItem(PLAYER_KEY, JSON.stringify({ item: { id, title, url, thumb, moods, source, kind }, time: audio.currentTime || 0, queue: player.queue.map((q) => q.id) }));
}

function playItem(item, { fromQueue = false, startAt = 0, autoplay = true } = {}) {
  if (item.kind === "image") { openItem(item); return; }
  if (item.kind !== "music") { openVideo(item); return; }
  if (player.current?.id === item.id && !startAt) { togglePlay(); return; }
  if (!fromQueue) player.queue = loadedItems.filter((i) => i.kind === "music");
  if (!player.queue.some((q) => q.id === item.id)) player.queue.unshift(item);
  player.current = item;
  audio.src = item.url;
  if (startAt) audio.addEventListener("loadedmetadata", () => { audio.currentTime = Math.min(startAt, audio.duration || startAt); }, { once: true });
  showPlayer(item);
  if (autoplay) {
    audio.play().catch(() => toast("Press play to start the audio.", { level: "info", timeout: 2500 }));
    api.post(`/api/media/items/${item.id}/play`, {}).catch(() => {});
  }
  persist(true);
  updatePlayIcon();
}
function togglePlay() {
  if (!player.current) return;
  if (audio.paused) audio.play().catch((e) => toast(e.message, { level: "warn" }));
  else audio.pause();
}
function step(delta) {
  if (!player.current || !player.queue.length) return;
  const index = player.queue.findIndex((q) => q.id === player.current.id);
  const next = player.queue[(index + delta + player.queue.length) % player.queue.length];
  if (next && next.id !== player.current.id) playItem(next, { fromQueue: true });
  else { audio.currentTime = 0; audio.play().catch(() => {}); }
}

audio.addEventListener("play", () => { updatePlayIcon(); persist(true); });
audio.addEventListener("pause", () => { updatePlayIcon(); persist(true); });
audio.addEventListener("ended", () => { if (player.queue.length > 1) step(1); else updatePlayIcon(); });
audio.addEventListener("error", () => { if (player.current) toast(`Cannot play “${player.current.title}” (the file may have been moved or deleted).`, { level: "error" }); });
audio.addEventListener("loadedmetadata", () => { $("#player-duration").textContent = fmtTime(audio.duration); });
audio.addEventListener("timeupdate", () => {
  if (!player.seeking && audio.duration) $("#player-seek").value = String(Math.round((audio.currentTime / audio.duration) * 1000));
  $("#player-time").textContent = fmtTime(audio.currentTime);
  persist();
});
$("#player-toggle").addEventListener("click", togglePlay);
$("#player-prev").addEventListener("click", () => step(-1));
$("#player-next").addEventListener("click", () => step(1));
const seek = $("#player-seek");
seek.addEventListener("pointerdown", () => { player.seeking = true; });
seek.addEventListener("change", () => { if (audio.duration) audio.currentTime = (Number(seek.value) / 1000) * audio.duration; player.seeking = false; });
const volume = $("#player-volume");
volume.value = localStorage.getItem("elvin.media.volume") || "90";
audio.volume = Number(volume.value) / 100;
volume.addEventListener("input", () => { audio.volume = Number(volume.value) / 100; localStorage.setItem("elvin.media.volume", volume.value); });
$("#player-close").addEventListener("click", () => { audio.pause(); audio.removeAttribute("src"); audio.load(); player.current = null; bar.classList.add("hidden"); persist(true); updatePlayIcon(); });
if ("mediaSession" in navigator) {
  navigator.mediaSession.setActionHandler?.("play", () => audio.play());
  navigator.mediaSession.setActionHandler?.("pause", () => audio.pause());
  navigator.mediaSession.setActionHandler?.("nexttrack", () => step(1));
  navigator.mediaSession.setActionHandler?.("previoustrack", () => step(-1));
}

async function restorePlayer() {
  const wanted = new URLSearchParams(location.search).get("play");
  if (wanted) {
    try {
      const item = await api.get(`/api/media/items/${Number(wanted)}`);
      if (item.kind === "music") playItem(item);
      else openItem(item);
      return;
    } catch { /* ignore a stale link */ }
  }
  try {
    const saved = JSON.parse(sessionStorage.getItem(PLAYER_KEY) || "null");
    if (saved?.item?.url) {
      playItem(saved.item, { fromQueue: true, startAt: saved.time || 0, autoplay: false });
      $("#player-time").textContent = fmtTime(saved.time || 0);
    }
  } catch { sessionStorage.removeItem(PLAYER_KEY); }
}

/* ------------------------------------------------------------------ item dialogs */
function youtubeFrame(item) {
  if (!config.youtube_embeds || !item.embed_url) return null;
  return el("iframe", { src: playerUrl(item.embed_url), title: item.title, class: "w-full aspect-video rounded-xl border border-line", allow: "encrypted-media; picture-in-picture", allowfullscreen: true, referrerpolicy: "strict-origin-when-cross-origin" });
}

function openVideo(item) {
  if (item.file_id) {
    const video = el("video", { src: item.url, controls: true, class: "w-full max-h-[65vh] rounded-xl bg-black", preload: "metadata" });
    audio.pause();
    dialog({ title: item.title, body: video, wide: true, actions: [{ label: "Close", value: false, kind: "ghost" }] }).then(() => video.pause());
    api.post(`/api/media/items/${item.id}/play`, {}).catch(() => {});
    return;
  }
  const frame = youtubeFrame(item);
  const url = item.external_url || item.url;
  if (!frame) { window.open(url, "_blank", "noopener"); return; }
  audio.pause();
  dialog({ title: item.title, body: el("div", { class: "space-y-2" }, frame, el("a", { title: "Watch it on YouTube in a new tab", href: url, target: "_blank", rel: "noopener", class: "text-xs text-brand-400 underline", text: "Open on YouTube" })), wide: true,
    actions: [{ label: "Close", value: false, kind: "ghost" }] }).then(() => frame.remove());
}

function moodToggles(selected) {
  const chosen = new Set(selected || []);
  const wrap = el("div", { class: "flex flex-wrap gap-1.5" });
  MOODS.forEach((m) => {
    const b = el("button", { title: `Mark it as ${m}, so the mood companion can suggest it`, type: "button", class: "chip aria-pressed:border-brand-500 aria-pressed:text-ink aria-pressed:bg-brand-500/10", "aria-pressed": String(chosen.has(m)), text: m });
    b.addEventListener("click", () => {
      if (chosen.has(m)) chosen.delete(m); else if (chosen.size < 6) chosen.add(m);
      b.setAttribute("aria-pressed", String(chosen.has(m)));
    });
    wrap.append(b);
  });
  return { node: wrap, values: () => [...chosen] };
}

async function openItem(item) {
  let fresh = item;
  try { fresh = await api.get(`/api/media/items/${item.id}`); } catch { /* use what we have */ }
  const preview = el("div", { class: "rounded-xl overflow-hidden bg-surface-2 grid place-items-center" });
  if (fresh.kind === "image") preview.append(el("img", { src: fresh.url, alt: fresh.title, class: "max-h-[55vh] w-auto" }));
  else if (fresh.kind === "music") {
    const play = el("button", { title: "Play it here while you use other pages", type: "button", class: "btn btn-primary my-4" }, fillIcon(ICON.play, "size-4"), "Play in the player");
    play.addEventListener("click", () => playItem(fresh, { startAt: 0 }));
    preview.append(el("div", { class: "flex flex-col items-center p-4" }, fresh.thumb ? el("img", { src: fresh.thumb, alt: "", class: "size-48 rounded-xl object-cover" }) : kindIcon("music"), play));
  } else if (fresh.file_id) {
    preview.append(el("video", { src: fresh.url, controls: true, class: "w-full max-h-[50vh] bg-black", preload: "metadata" }));
  } else {
    preview.append(youtubeFrame(fresh) || el("a", { title: "Open the original in a new tab", href: fresh.external_url || fresh.url, target: "_blank", rel: "noopener", class: "block p-6 text-center" },
      fresh.thumb ? el("img", { src: fresh.thumb, alt: "", class: "mx-auto rounded-lg mb-2" }) : null, el("span", { class: "text-brand-400 underline", text: "Open on YouTube" })));
  }
  const title = el("input", { class: "input mt-1", value: fresh.title, maxlength: "200", "aria-label": "Title" });
  title.value = fresh.title;
  const tags = el("input", { title: "Words to find it again, separated by commas", class: "input mt-1", maxlength: "300", placeholder: "comma separated", "aria-label": "Tags" });
  tags.value = (fresh.tags || []).join(", ");
  const moods = moodToggles(fresh.moods);
  const facts = [];
  const meta = fresh.meta || {};
  if (meta.width) facts.push(`${meta.width}×${meta.height}`);
  if (meta.duration) facts.push(typeof meta.duration === "number" ? fmtTime(meta.duration) : meta.duration);
  if (meta.bpm) facts.push(`${meta.bpm} bpm`);
  if (meta.key) facts.push(meta.key);
  if (meta.seed) facts.push(`seed ${meta.seed}`);
  if (fresh.size) facts.push(fmtBytes(fresh.size));
  facts.push(`${fresh.plays || 0} plays`);
  facts.push(timeAgo(fresh.created_at));
  const body = el("div", { class: "space-y-3" }, preview,
    el("div", { class: "text-xs text-ink-faint", text: facts.join(" · ") }),
    fresh.prompt ? el("div", { class: "rounded-xl bg-surface-2 p-2.5 text-xs text-ink-muted whitespace-pre-wrap" }, el("span", { class: "font-medium text-ink", text: "Prompt: " }), fresh.prompt) : null,
    meta.lyrics ? el("details", { class: "text-xs" }, el("summary", { title: "Show the words of the song", class: "cursor-pointer text-ink-muted", text: "Lyrics" }), el("pre", { class: "mt-1 whitespace-pre-wrap font-sans text-ink-muted", text: meta.lyrics })) : null,
    el("label", { class: "block" }, el("span", { class: "label", text: "Title" }), title),
    el("div", {}, el("span", { class: "label block mb-1", text: "Moods" }), moods.node),
    el("label", { class: "block" }, el("span", { class: "label", text: "Tags" }), tags),
    fresh.download_url ? el("a", { title: "Save a copy on this device", href: fresh.download_url, class: "inline-flex items-center gap-1.5 text-xs text-brand-400 underline", download: "", text: "Download the file" }) : null,
    el("p", { class: "text-[11px] text-ink-faint", text: fresh.source === "generated" ? "AI-generated - it may be inaccurate or resemble existing works." : "Only share media you own or have permission to use." }));
  const choice = await dialog({ title: fresh.title, body, wide: true, actions: [
    { label: "Remove", value: "remove", kind: "danger" },
    { label: fresh.favorite ? "Unfavourite" : "Favourite", value: "fav" },
    { label: "Close", value: false, kind: "ghost" },
    { label: "Save", value: "save", kind: "primary" }] });
  body.querySelectorAll("video").forEach((v) => v.pause());
  try {
    if (choice === "save") {
      await api.patch(`/api/media/items/${fresh.id}`, { title: title.value.trim() || fresh.title, moods: moods.values(), tags: tags.value.split(",").map((t) => t.trim()).filter(Boolean) });
      toast("Saved", { level: "success", timeout: 1500 });
    } else if (choice === "fav") {
      await toggleFavorite(fresh);
    } else if (choice === "remove") {
      const ok = await confirmDialog("Remove from the library?", `“${fresh.title}” will disappear from the media library on every device.${fresh.file_id ? " The file itself stays in Files, where you can delete it." : ""}`, { danger: true, okLabel: "Remove" });
      if (ok) {
        await api.del(`/api/media/items/${fresh.id}`);
        if (player.current?.id === fresh.id) $("#player-close").click();
        toast("Removed from the library", { level: "success" });
      }
    }
  } catch (e) { toast(e.message, { level: "error" }); }
}

/* ------------------------------------------------------------------ upload */
function uploadBody() {
  const file = el("input", { title: "Choose a picture, music or video file", type: "file", class: "block w-full text-sm file:mr-3 file:rounded-lg file:border-0 file:bg-brand-500 file:px-3 file:py-1.5 file:text-white", accept: "image/png,image/jpeg,image/gif,image/webp,audio/*,video/mp4,video/webm,video/quicktime,video/x-msvideo", "aria-label": "File" });
  const title = el("input", { title: "How it is called in your library", class: "input mt-1", maxlength: "200", placeholder: "defaults to the file name", "aria-label": "Title" });
  const tags = el("input", { title: "Words to find it again, separated by commas", class: "input mt-1", maxlength: "300", placeholder: "comma separated", "aria-label": "Tags" });
  const moods = moodToggles([]);
  const rights = el("input", { type: "checkbox", class: "accent-brand-500 size-4 mt-0.5 shrink-0" });
  const node = el("div", { class: "space-y-3" },
    el("label", { class: "block" }, el("span", { class: "label block mb-1", text: `File (images, music or video, up to ${config.limits?.upload_mb || 25} MB)` }), file),
    el("label", { class: "block" }, el("span", { class: "label", text: "Title" }), title),
    el("div", {}, el("span", { class: "label block mb-1", text: "Moods (helps the mood companion)" }), moods.node),
    el("label", { class: "block" }, el("span", { class: "label", text: "Tags" }), tags),
    el("label", { class: "flex items-start gap-2 text-sm text-ink" }, rights, el("span", { text: "I own this media or have permission to use it." })),
    el("p", { class: "text-[11px] text-ink-faint", text: "Every upload is virus-scanned (ClamAV) and stored in your workspace; it is refused when the scanner is unreachable." }));
  return { node, file, title, tags, moods, rights };
}

async function sendUpload(f, form) {
  const title = form.title.value.trim();
  const moods = form.moods.values();
  const tags = form.tags.value.split(",").map((t) => t.trim()).filter(Boolean);
  if (filesUpload) {
    try {
      const fd = new FormData();
      fd.append("files", f, f.name);
      const res = await api.post("/api/files/upload", fd);
      const stored = (res.files || [])[0];
      if (!stored) {
        const why = res.rejected?.[0]?.reason || res.rejected?.[0]?.error || "the file was refused";
        throw new Error(`Upload refused: ${why}`);
      }
      return await api.post("/api/media/items", { file_id: stored.id, rights: true, title: title || undefined, moods, tags });
    } catch (e) {
      if (e.status !== 404 && e.status !== 405) throw e; // the Files module is missing: use the media upload
    }
  }
  const fd = new FormData();
  fd.append("file", f, f.name);
  fd.append("rights", "true");
  fd.append("title", title);
  fd.append("moods", moods.join(","));
  fd.append("tags", tags.join(","));
  return api.post("/api/media/upload", fd);
}

async function openUpload(form = uploadBody()) {
  const choice = await dialog({ title: "Upload media", body: form.node, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Upload", value: "upload", kind: "primary" }] });
  if (choice !== "upload") return;
  const f = form.file.files?.[0];
  if (!f) { toast("Choose a file first.", { level: "warn" }); openUpload(form); return; }
  if (!form.rights.checked) { toast("Please confirm that you own the media or have permission to use it.", { level: "warn" }); openUpload(form); return; }
  const done = toast(`Uploading ${f.name} - it is virus-scanned first…`, { level: "info", timeout: 0 });
  try {
    const item = await sendUpload(f, form);
    toast(`“${item.title}” is in your library.`, { level: "success" });
  } catch (e) {
    toast(e.message, { level: "error", title: "Upload failed" });
  } finally { done?.(); }
}
$("#upload-btn").addEventListener("click", () => openUpload());

/* ------------------------------------------------------------------ create forms + live jobs */
const jobs = new Map();

function trackJob(id, title, kind, local = false) {
  if (jobs.has(id)) { if (local) jobs.get(id).local = true; return; }
  const fill = el("i", { class: "block h-full w-[4%] rounded-full bg-gradient-to-r from-brand-400 to-accent transition-all duration-500" });
  const line = el("div", { class: "text-[11.5px] text-ink-muted truncate", text: "Queued…" });
  const cancel = el("button", { title: "Stop making it", type: "button", class: "btn-ghost btn-xs", text: "Stop" });
  cancel.addEventListener("click", async () => { try { await api.post(`/api/jobs/${id}/cancel`, {}); line.textContent = "Stopping…"; } catch (e) { toast(e.message, { level: "error" }); } });
  const row = el("li", { class: "rounded-xl border border-line bg-surface-2/40 p-2.5 space-y-1.5 animate-rise" },
    el("div", { class: "flex items-center gap-2" }, el("span", { class: "pulse-dot", dataset: { state: "busy" } }), el("span", { class: "text-sm font-medium truncate flex-1", text: title || kind }), cancel),
    el("span", { class: "block h-1.5 rounded-full bg-surface-3 overflow-hidden" }, fill), line);
  $("#jobs-list").prepend(row);
  $("#jobs-card").classList.remove("hidden");
  jobs.set(id, { row, fill, line, kind, local });
}

function finishJob(id, data) {
  const job = jobs.get(id);
  if (!job) return;
  job.fill.style.width = "100%";
  job.row.querySelector(".pulse-dot").dataset.state = data.status === "succeeded" ? "idle" : "down";
  job.row.querySelector("button")?.remove();
  const result = data.result || {};
  if (data.status === "succeeded") {
    job.line.textContent = result.message || "Done";
    if (job.kind === "mood.today") renderPlan(result);
    else if (job.local) toast(result.message || "Done - it is in your library.", { level: result.errors?.length ? "warn" : "success", title: "Media ready" });
  } else if (data.status === "cancelled") {
    job.line.textContent = "Stopped";
  } else {
    job.line.textContent = data.error || "Failed";
    job.line.classList.add("text-bad");
    if (job.local) toast(data.error || "The job failed", { level: "error", title: "Generation failed" });
  }
  setTimeout(() => {
    job.row.remove();
    jobs.delete(id);
    if (!jobs.size) $("#jobs-card").classList.add("hidden");
  }, data.status === "succeeded" ? 6000 : 15000);
}

on("job.start", (d) => { if (MEDIA_JOB.test(d.kind || "")) trackJob(d.job_id, d.title, d.kind); });
on("job.progress", (d) => {
  const job = jobs.get(d.job_id);
  if (!job) return;
  job.fill.style.width = `${Math.max(4, Math.round((d.progress || 0) * 100))}%`;
  if (d.message) job.line.textContent = d.message;
});
on("terminal", (line) => {
  const job = line.job_id && jobs.get(line.job_id);
  if (job && ["step", "warn", "error"].includes(line.level)) job.line.textContent = line.message;
});
on("job.done", (d) => finishJob(d.job_id, d));

async function submitJob(button, url, body, title, kind) {
  if (!shellState.queue.accepting) { toast("The AI queue is full - try again when a worker is free.", { level: "warn" }); return null; }
  button.dataset.localBusy = "1";
  button.disabled = true;
  try {
    const res = await api.post(url, body);
    trackJob(res.job_id, title, kind, true);
    toast("Queued - you can keep browsing; the GPU is handed over automatically.", { level: "info", timeout: 3000 });
    return res;
  } catch (e) {
    toast(e.message, { level: e.status === 429 ? "warn" : "error", title: e.status === 503 ? "Not installed" : "Could not start" });
    return null;
  } finally {
    delete button.dataset.localBusy;
    button.disabled = !shellState.queue.accepting;
  }
}

function selectTab(name) {
  $$(".create-tab").forEach((t) => t.setAttribute("aria-selected", String(t.dataset.tab === name)));
  $$(".create-panel").forEach((p) => p.classList.toggle("hidden", p.dataset.panel !== name));
}
$$(".create-tab").forEach((t) => t.addEventListener("click", () => selectTab(t.dataset.tab)));

const ideas = ["a calm lofi track with matching cover art", "a watercolour fox in a misty forest", "an upbeat 30 second jingle for a podcast intro", "a slide background about Mars"];
$("#smart-ideas").replaceChildren(...ideas.map((t) => {
  const b = el("button", { title: "Use this idea", type: "button", class: "chip", text: t });
  b.addEventListener("click", () => { $("#smart-request").value = t; $("#smart-request").focus(); });
  return b;
}));

$("#form-smart").addEventListener("submit", async (e) => {
  e.preventDefault();
  const request = $("#smart-request").value.trim();
  if (request.length < 3) return;
  const button = e.submitter || $("#form-smart [type=submit]");
  if (await submitJob(button, "/api/media/generate/auto", { request }, `Create: ${request.slice(0, 48)}`, "media.auto")) $("#smart-request").value = "";
});

$$(".aspect-shape").forEach((s) => {
  const w = Number(s.dataset.w);
  const h = Number(s.dataset.h);
  const scale = 22 / Math.max(w, h);
  s.style.width = `${Math.round(w * scale)}px`;
  s.style.height = `${Math.round(h * scale)}px`;
});
$$(".aspect-opt").forEach((b) => b.addEventListener("click", () => $$(".aspect-opt").forEach((o) => o.setAttribute("aria-checked", String(o === b)))));

$("#form-image").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  const prompt = form.prompt.value.trim();
  if (prompt.length < 3) return;
  const aspect = $(".aspect-opt[aria-checked=true]")?.dataset.aspect || "square";
  const body = { prompt, aspect, count: Number(form.count.value) || 1, purpose: form.purpose.value || undefined };
  const button = e.submitter || form.querySelector("[type=submit]");
  if (await submitJob(button, "/api/media/generate/image", body, `Image: ${prompt.slice(0, 48)}`, "media.image")) form.prompt.value = "";
});

const durationRange = $("#duration-range");
const showDuration = () => { $("#duration-label").textContent = fmtTime(Number(durationRange.value)).replace(/^0:/, "") + (Number(durationRange.value) < 60 ? " s" : ""); };
durationRange.addEventListener("input", showDuration);
showDuration();

$("#form-music").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  const prompt = form.prompt.value.trim();
  if (prompt.length < 3) return;
  const lyrics = form.lyrics.value.trim();
  const body = { prompt, lyrics, duration: Number(form.duration.value), instrumental: lyrics ? false : form.instrumental.checked, with_cover: !!form.with_cover?.checked };
  const button = e.submitter || form.querySelector("[type=submit]");
  if (await submitJob(button, "/api/media/generate/music", body, `Music: ${prompt.slice(0, 48)}`, "media.music")) form.prompt.value = "";
});

/* ------------------------------------------------------------------ mood companion */
let moodTarget = "";

function suggestionRow(item) {
  const play = el("button", { type: "button", class: "btn-icon size-8 shrink-0 bg-brand-500/15 text-brand-400", "aria-label": `Play ${item.title}` }, fillIcon(ICON.play, "size-4"));
  play.addEventListener("click", () => playItem(item));
  return el("div", { class: "flex items-center gap-2.5 rounded-xl px-2 py-1.5 hover:bg-surface-2 transition" },
    item.thumb ? el("img", { src: item.thumb, alt: "", class: "size-9 rounded-lg object-cover", loading: "lazy" }) : el("span", { class: "size-9 rounded-lg grid place-items-center bg-surface-3 text-ink-faint" }, kindIcon(item.kind)),
    el("div", { class: "min-w-0 flex-1" }, el("div", { class: "text-sm truncate", text: item.title }), el("div", { class: "text-[11px] text-ink-faint truncate", text: (item.moods || []).join(", ") })),
    play);
}

function videoRow(v) {
  const save = el("button", { title: "Keep the link in your library", type: "button", class: "btn-ghost btn-xs", text: "Save" });
  save.addEventListener("click", async () => {
    try {
      await api.post("/api/media/items", { youtube: { video_id: v.video_id, title: v.title, channel: v.channel || "", duration: v.duration || "" }, moods: moodTarget ? [moodTarget === "uplifting" ? "uplifting" : moodTarget] : [] });
      save.textContent = "Saved";
      save.disabled = true;
    } catch (e) { toast(e.message, { level: "error" }); }
  });
  const watch = el("button", { title: "Watch this video", type: "button", class: "btn-ghost btn-xs", text: config.youtube_embeds ? "Watch" : "Open" });
  watch.addEventListener("click", () => openVideo({ title: v.title, embed_url: v.embed_url, external_url: v.url, url: v.url }));
  return el("div", { class: "flex items-center gap-2.5 rounded-xl p-1.5 hover:bg-surface-2 transition" },
    el("img", { src: v.thumb, alt: "", class: "w-24 aspect-video rounded-lg object-cover bg-surface-3", loading: "lazy" }),
    el("div", { class: "min-w-0 flex-1" }, el("div", { class: "text-[13px] leading-snug line-clamp-2", text: v.title }),
      el("div", { class: "text-[11px] text-ink-faint truncate", text: [v.channel, v.duration].filter(Boolean).join(" · ") })),
    el("div", { class: "flex flex-col" }, watch, save));
}

async function loadSuggestions(target, withVideos = false) {
  moodTarget = target;
  $$(".mood-target").forEach((b) => b.classList.toggle("!border-brand-500", b.dataset.target === target));
  const libraryBox = $("#mood-library");
  if (!withVideos) libraryBox.replaceChildren(el("div", { class: "skeleton h-10" }));
  try {
    const r = await api.get(`/api/mood/suggestions${qs({ mood: target, youtube: withVideos ? "true" : undefined, limit: 4 })}`);
    if (!withVideos) {
      libraryBox.replaceChildren(...(r.library.length ? r.library.slice(0, 4).map(suggestionRow) : [el("p", { class: "text-xs text-ink-faint", text: `Nothing ${r.label} in your library yet - find videos below or generate a track.` })]));
    }
    if (withVideos) {
      $("#mood-youtube-note").textContent = r.youtube_error ? r.youtube_error : (r.careful ? "careful mode: intense content filtered" : "");
      $("#mood-videos").replaceChildren(...r.videos.map(videoRow));
      if (!r.videos.length && !r.youtube_error) $("#mood-youtube-note").textContent = "No videos found.";
    }
  } catch (e) {
    (withVideos ? $("#mood-youtube-note") : libraryBox).textContent = e.message;
  }
}

async function loadMood() {
  try {
    const m = await api.get("/api/mood/current");
    const line = $("#mood-line");
    if (m.mood?.label) line.textContent = `You seemed ${m.mood.label} ${timeAgo(m.mood.since)} - ${m.why}.`;
    else line.textContent = "No recent mood noted. Pick the kind of media you would like:";
    if (m.careful) line.append(el("span", { class: "badge badge-brand ml-1", text: "careful mode" }));
    loadSuggestions(m.target);
  } catch (e) { $("#mood-line").textContent = e.message; }
}

function renderPlan(result) {
  const box = $("#day-plan");
  box.classList.remove("hidden");
  setMarkdown(box, result.markdown || "No plan could be made.");
  box.scrollIntoView({ behavior: smooth(), block: "nearest" });
}

$$(".mood-target").forEach((b) => b.addEventListener("click", () => { $("#mood-videos").replaceChildren(); $("#mood-youtube-note").textContent = ""; loadSuggestions(b.dataset.target); }));
$("#mood-youtube").addEventListener("click", async (e) => {
  const button = e.currentTarget;
  button.disabled = true;
  $("#mood-youtube-note").textContent = "Searching YouTube…";
  await loadSuggestions(moodTarget || "calm", true);
  button.disabled = false;
});
$("#plan-day").addEventListener("click", async (e) => {
  const res = await submitJob(e.currentTarget, "/api/mood/today", {}, "Plan my day", "mood.today");
  if (res) $("#day-plan").classList.add("hidden");
});
onSync("memory", debounce(loadMood, 1500));

/* ------------------------------------------------------------------ filters wiring */
$$(".kind-opt").forEach((b) => b.addEventListener("click", () => {
  filters.kind = b.dataset.kind || "";
  filters.source = b.dataset.source || "";
  filters.favorite = b.dataset.favorite || "";
  applyFilters(true);
}));
$("#mood-filter").addEventListener("change", (e) => { filters.mood = e.target.value; applyFilters(true); });
$("#media-search").addEventListener("input", debounce((e) => { filters.q = e.target.value.trim().slice(0, 100); applyFilters(false); }, 300));
window.addEventListener("popstate", (e) => {
  if (e.state?.filters) Object.assign(filters, e.state.filters); else readUrl();
  syncFilterUi();
  list.setParams(listParams()); // the player keeps playing: only the list changes
});
window.addEventListener("pagehide", () => persist(true));

/* ------------------------------------------------------------------ right-click menus (menus.js) */

function download(url) {
  const a = el("a", { href: url, download: "" });
  document.body.append(a);
  a.click();
  a.remove();
}

function generateItem(kind) {
  const feature = config[kind] || {};
  const label = kind === "image" ? "Generate image…" : "Generate music…";
  if (!feature.available) {
    const why = String(feature.reason || (kind === "image" ? "FLUX is not installed" : "ACE-Step is not installed"));
    return { label, icon: kind === "image" ? "sparkles" : "music", disabled: true, reason: `${why.charAt(0).toUpperCase()}${why.slice(1)}.` };
  }
  return { label, icon: kind === "image" ? "sparkles" : "music", action: () => {
    selectTab(kind);
    $("#create-tabs").scrollIntoView({ behavior: smooth(), block: "center" });
    $(kind === "image" ? "#image-prompt" : "#music-prompt").focus({ preventScroll: true });
  } };
}

async function removeItem(item) {
  const ok = await confirmDialog("Remove from the library?", `“${item.title}” will disappear from the media library on every device.${item.file_id ? " The file itself stays in Files, where you can delete it." : ""}`, { danger: true, okLabel: "Remove" });
  if (!ok) return;
  try {
    await api.del(`/api/media/items/${item.id}`);
    if (player.current?.id === item.id) $("#player-close").click();
    toast("Removed from the library", { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); }
}

async function deleteFile(item) {
  const ok = await confirmDialog(`Delete “${item.title}”?`, "The file goes to the recycle bin on every device (restorable from the Files page) and leaves the media library.", { danger: true, okLabel: "Move to recycle bin" });
  if (!ok) return;
  try {
    if (player.current?.id === item.id) $("#player-close").click();
    await api.del(`/api/files/${item.file_id}`);
    await api.del(`/api/media/items/${item.id}`).catch(() => {});
    toast("Moved to the recycle bin", { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); }
}

function itemMenu(item) {
  const playable = item.kind === "music" || item.kind === "video" || (item.kind === "link" && !!item.embed_url);
  const playing = player.current?.id === item.id && !audio.paused;
  return [
    playable ? { label: playing ? "Pause" : "Play", icon: playing ? "pause" : "play", action: () => playItem(item) } : { label: "View", icon: "eye", action: () => openItem(item) },
    playable ? { label: "Details…", icon: "info", action: () => openItem(item) } : null,
    { label: "Favourite", icon: "heart", checked: !!item.favorite, action: () => toggleFavorite(item) },
    "-",
    item.download_url ? { label: "Download", icon: "download", action: () => download(item.download_url) } : null,
    item.file_id ? { label: "Show in Files", icon: "folder", href: `/files?open=${item.file_id}` } : null,
    item.source === "youtube" && item.external_url ? { label: "Open on YouTube", icon: "open", href: item.external_url, newTab: true } : null,
    { label: "Copy link", icon: "link", action: () => copyText(item.source === "youtube" ? item.external_url : `${location.origin}${pagePath}?play=${item.id}`, "Link") },
    "-",
    { label: "Remove from library…", icon: "x", danger: true, action: () => removeItem(item) },
    item.file_id ? { label: "Delete file…", icon: "trash", danger: true, action: () => deleteFile(item) } : null,
  ];
}

contextMenu(grid, "[data-id]", (node) => { const item = shown.get(Number(node.dataset.id)); return item ? itemMenu(item) : null; },
  { title: (node) => shown.get(Number(node.dataset.id))?.title || "" });
contextMenu($("#media-root"), null, (root, e) => (e.target.closest("[data-id], form, #mood-card, #jobs-card") ? null : [
  generateItem("image"), generateItem("music"),
  { label: "Upload media…", icon: "upload", action: () => openUpload() },
  "-",
  { label: "Refresh", icon: "refresh", action: () => list.reload() },
]), { title: "Media" });

/* ------------------------------------------------------------------ boot */
syncFilterUi();
history.replaceState({ filters: { ...filters } }, "", location.href);
restorePlayer();
loadMood();
api.get("/api/jobs?status=queued,running&limit=20").then((page) => {
  page.items.filter((j) => MEDIA_JOB.test(j.kind)).reverse().forEach((j) => {
    trackJob(j.id, j.title, j.kind);
    jobs.get(j.id).fill.style.width = `${Math.max(4, Math.round((j.progress || 0) * 100))}%`;
  });
}).catch(() => {});
