/*! Elvin Ace - link_previews.js: what the links of a finished reply lead to, shown under its text.
    - a card for a web page: title, site, short description, picture;
    - a player for a video. YouTube, Vimeo and Dailymotion show a poster first: nothing is loaded from the video's site
      until it is pressed, then its official player opens (a YouTube short is 9:16, a start time is kept). A direct
      .mp4 / .webm plays in the app's own player (with the download link of core/media-download.js);
    - "Show preview" for a link the server does not read on its own (app/services/link_previews.py says which and why).
    The server picks the links and reads the pages, without cookies or anything about the user; this page only talks to
    it. Titles and texts come from the web and are only ever set as text. Previews are asked for when a reply comes into
    view and stay when it is drawn again, so a video keeps playing. Switch: Settings -> Links and videos. */
import { api } from "../core/api.js";
import { el, fmtBytes, svgIcon, toast } from "../core/ui.js";
import { onSync } from "../core/realtime.js";
import { isMuted, mutedNotice, onMute, playerUrl } from "../core/mute.js";

/* The same hosts as VIDEO_PLAYERS in app/core/security_headers.py: the page's policy refuses every other frame. */
const PLAYER = /^https:\/\/(?:www\.youtube-nocookie\.com\/embed\/|player\.vimeo\.com\/video\/|geo\.dailymotion\.com\/player\.html\?)/;
const PLAY = "M8 5v14l11-7z";
const STOP = "M6 6l12 12M18 6L6 18";
const LINK = { target: "_blank", rel: "noopener noreferrer nofollow" };
const replies = new WeakMap(); // row of a reply -> {entry, chatId, id, sig, box, asked}
const CLOSE = "lp:close"; // sent to a player box: back to its poster
let off = false; // switched off in the settings: nothing is asked for

const isWeb = (url) => /^https?:\/\//i.test(url || "");
const clock = (s) => (s >= 3600 ? `${Math.floor(s / 3600)}:${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}` : `${Math.floor(s / 60)}`) + `:${String(s % 60).padStart(2, "0")}`;

/* ------------------------------------------------------------ the parts */
function image(item, onGone) {
  const img = el("img", { src: item.image, alt: "", loading: "lazy", decoding: "async" });
  img.addEventListener("error", () => onGone(img));
  return img;
}

/* The page can give itself any name: its real address is always there, and first. */
const siteOf = (item) => [...new Set([item.domain || item.site, item.site])].filter(Boolean).join(" · ");

function title(item) {
  return el("a", { class: "lp-title", href: item.url, ...LINK, title: `Open ${item.url.length > 200 ? `${item.url.slice(0, 200)}…` : item.url} in a new tab`, text: item.title || item.site });
}

function pageCard(item) {
  const pic = item.image ? el("span", { class: "lp-pic" }, image(item, () => pic.remove())) : null;
  return el("a", { class: "lp-card", href: item.url, ...LINK, title: `${item.title}\n${item.url}`.slice(0, 400), dataset: { noViewer: "", preview: "page" } },
    el("span", { class: "lp-text" }, el("span", { class: "lp-site", text: siteOf(item) }), el("span", { class: "lp-title", text: item.title }),
      item.text ? el("span", { class: "lp-desc", text: item.text }) : null), pic);
}

/* A link the AI wrote itself: its address may carry something, so the user decides whether the page is read. */
function askCard(item, state) {
  const show = el("button", { class: "btn btn-sm", type: "button", title: `Read ${item.site} once on this computer and show its title and picture here`, text: "Show preview" });
  const card = el("div", { class: "lp-card lp-ask", dataset: { preview: "ask" } },
    el("span", { class: "lp-text" }, el("span", { class: "lp-site", text: item.site }), el("span", { class: "lp-desc lp-url", text: item.url })), show);
  show.addEventListener("click", async () => {
    show.disabled = true;
    try {
      const { item: found } = await api.post(`/api/chats/${state.chatId}/messages/${state.id}/links/${item.key}`, {});
      if (found) { card.replaceWith(preview(found, state)); hideChips(state); return; }
      show.replaceWith(el("span", { class: "lp-desc", text: "This page gives no preview." }));
    } catch (e) { show.disabled = false; toast(e.message, { level: "error" }); }
  });
  return card;
}

/* The address of the player, silent while the sound is off on this device (YouTube also follows the switch later). */
function address(item) {
  const url = new URL(playerUrl(item.embed));
  if (isMuted() && !url.hostname.includes("youtube")) url.searchParams.set(url.hostname.includes("vimeo") ? "muted" : "mute", url.hostname.includes("vimeo") ? "1" : "true");
  return url.href;
}

function playerBox(item) {
  const label = `Play “${item.title}” (${item.site})`;
  const stage = el("div", { class: "lp-stage" });
  const stop = el("button", { class: "lp-stop", type: "button", hidden: true, title: "Stop the video and close its player", "aria-label": "Close the player" }, svgIcon(STOP, "size-3.5"));
  const poster = el("button", { class: "lp-poster", type: "button", title: `${label} - its player is loaded from ${item.site} when you press play`, "aria-label": label },
    item.image ? image(item, (img) => img.remove()) : null, el("span", { class: "lp-play", "aria-hidden": "true" }, svgIcon(PLAY, "size-6")),
    item.start ? el("span", { class: "lp-time", text: `from ${clock(item.start)}` }) : null);
  const close = () => { stop.hidden = true; stage.replaceChildren(poster); };
  poster.addEventListener("click", () => {
    if (!PLAYER.test(item.embed || "")) return;
    const frame = el("iframe", { class: "lp-frame", src: address(item), title: `${item.title} - ${item.site} player`, allow: "autoplay; encrypted-media; picture-in-picture", allowfullscreen: true, referrerpolicy: "strict-origin-when-cross-origin" });
    stage.replaceChildren(frame);
    stop.hidden = false;
    frame.focus({ preventScroll: true });
    if (isMuted()) mutedNotice();
  });
  stop.addEventListener("click", () => { close(); poster.focus({ preventScroll: true }); });
  stage.append(poster);
  stage.addEventListener(CLOSE, close);
  return el("figure", { class: "lp-video", dataset: { noViewer: "", preview: "player", shape: item.tall ? "tall" : "wide", video: item.video } }, stage,
    el("figcaption", { class: "lp-caption" }, el("span", { class: "lp-text" }, title(item), el("span", { class: "lp-site", text: [item.site, item.author].filter(Boolean).join(" · ") })), stop));
}

/* The same <video> as on the Files page: the app's mute switch and its download link work on it. */
function fileBox(item) {
  const video = el("video", { class: "lp-file", src: item.src, controls: true, preload: "metadata", playsinline: true, "aria-label": item.title || "Video", dataset: { viewerName: item.title || "video" } });
  const box = el("figure", { class: "lp-video", dataset: { preview: "file", shape: "free" } }, video,
    el("figcaption", { class: "lp-caption" }, el("span", { class: "lp-text" }, title(item), el("span", { class: "lp-site", text: [item.site, fmtBytes(item.size)].filter(Boolean).join(" · ") }))));
  video.addEventListener("error", () => video.replaceWith(el("p", { class: "lp-note", text: "This video cannot be played here. Open it on its site:" })));
  return box;
}

function preview(item, state) {
  if (item.kind === "player") return playerBox(item);
  if (item.kind === "file") return fileBox(item);
  return item.kind === "ask" ? askCard(item, state) : pageCard(item);
}

/* ------------------------------------------------------------ under a reply */
/* What a tool found is listed as chips too: the same page or video is not shown twice. */
function hideChips(state) {
  if (!state.box) return;
  const videos = [...state.box.querySelectorAll("[data-video]")].map((box) => box.dataset.video);
  const pages = [...state.box.querySelectorAll("a.lp-card")].map((card) => card.href);
  for (const chip of state.entry.artifacts.querySelectorAll("a.chip[href]")) {
    if (pages.includes(chip.href) || videos.some((id) => chip.href.includes(id))) chip.hidden = true;
  }
}

function show(state, items) {
  const pane = document.getElementById("messages");
  const stick = pane && pane.scrollTop + pane.clientHeight >= pane.scrollHeight - 80;
  state.box?.remove();
  state.box = items.length ? el("div", { class: "lp", dataset: { previews: items.length } }, items.map((item) => preview(item, state))) : null;
  if (state.box) state.entry.artifacts.before(state.box);
  hideChips(state);
  if (stick) pane.scrollTop = pane.scrollHeight;
}

async function load(state) {
  if (off || state.asked) return;
  state.asked = true;
  let answer = null;
  try { answer = await api.get(`/api/chats/${state.chatId}/messages/${state.id}/links`); } catch { // the links stay links
    if (!state.again) setTimeout(() => { state.asked = false; load(state); }, 2500); // once more: it may be saved only now
    state.again = true;
    return;
  }
  if (answer.enabled === false) { off = true; return; }
  if (replies.get(state.entry.row) === state && state.entry.row.isConnected) show(state, answer.items || []);
}

const watcher = new IntersectionObserver((seen) => {
  for (const { isIntersecting, target } of seen) {
    if (!isIntersecting) continue;
    watcher.unobserve(target);
    const state = replies.get(target);
    if (state) load(state);
  }
}, { root: document.getElementById("messages"), rootMargin: "300px" });

/** Called each time a reply is drawn (chat.js paint): shows its previews once it is finished. */
export function linkPreviews(entry, chatId) {
  const { row } = entry;
  const links = (entry.meta.artifacts || []).filter((a) => a.type === "link" && isWeb(a.url)).map((a) => a.url);
  const cited = (entry.meta.sources || []).filter((s) => isWeb(s?.url)).map((s) => s.url);
  const ready = (entry.status === "done" || entry.status === "stopped") && (/https?:\/\//i.test(entry.text) || links.length || cited.length);
  const sig = ready ? JSON.stringify([entry.text, links, cited]) : "";
  const old = replies.get(row);
  if ((old?.sig || "") === sig) { if (old) hideChips(old); return; } // unchanged: a video plays on
  old?.box?.remove();
  watcher.unobserve(row);
  replies.delete(row);
  if (!sig) return;
  replies.set(row, { entry, chatId, id: Number(row.dataset.id), sig, box: null, asked: false });
  watcher.observe(row);
}

/* ------------------------------------------------------------ switches */
onSync("settings", ({ data }) => {
  if (typeof data?.link_previews !== "boolean") return;
  off = !data.link_previews;
  for (const row of document.querySelectorAll(".msg-row[data-id]")) {
    const state = replies.get(row);
    if (!state) continue;
    state.box?.remove();
    Object.assign(state, { box: null, asked: false });
    watcher.unobserve(row);
    if (!off) watcher.observe(row); // told again whether it is in view
  }
});

/* "Mute stops everything that plays": core/mute.js tells YouTube's player; the others go back to their poster. */
onMute((muted) => {
  if (!muted) return;
  for (const frame of document.querySelectorAll(".lp-stage > iframe")) if (!frame.src.includes("youtube")) frame.parentElement.dispatchEvent(new Event(CLOSE));
});
