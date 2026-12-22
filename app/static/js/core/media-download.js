/*! Elvin Ace - media-download.js: a download link on every content picture and video.
    * Appears at the picture's corner on hover, or when a video gets the keyboard focus; on touch the photo viewer and
      the video player offer Download. A real <a href download>: "copy link" and middle click work too.
    * Which pictures count (not icons, avatars, logos, tiny ones, [data-no-viewer]) is decided by photo-viewer.js.
    * Another site's file opens in a new tab: browsers ignore `download` across sites. */
import { el, svgIcon } from "./ui.js";
import { fullSource, isContentImage, nameFromUrl, sameOrigin } from "./photo-viewer.js";

const ICON = "M12 4v11m0 0-4-4m4 4 4-4M5 20h14";
const GAP = 8;
const SIZE = 36;
let link = null;
let media = null;
let timer = 0;

function srcOf(node) {
  if (node instanceof HTMLVideoElement) {
    return node.srcObject ? "" : node.currentSrc || node.getAttribute("src") || node.querySelector("source")?.src || "";
  }
  return fullSource(node, node.closest("a[href]"));
}

function wanted(node) {
  if (!(node instanceof Element) || node.closest("[data-no-viewer], [data-no-download], .pv-root")) return false;
  if (node instanceof HTMLVideoElement) return !!srcOf(node);
  return node instanceof HTMLImageElement && isContentImage(node);
}

function build() {
  link = el("a", { class: "fixed grid place-items-center size-9 rounded-full bg-black/55 text-white shadow-lg backdrop-blur hover:bg-brand-500 focus-visible:ring-2 ring-brand-400 transition-opacity", rel: "noopener" }, svgIcon(ICON, "size-4"));
  link.style.zIndex = "2147483000"; // above dialogs: the link belongs to a picture inside one
  link.addEventListener("pointerenter", () => clearTimeout(timer));
  link.addEventListener("pointerleave", () => hideSoon());
  link.addEventListener("click", (e) => e.stopPropagation()); // never opens the viewer or a card behind it
  document.body.append(link);
}

function place() {
  const r = media.getBoundingClientRect();
  if (r.width < 48 || r.height < 48 || r.bottom < 0 || r.top > innerHeight) { hide(); return; }
  const top = Math.max(GAP, Math.min(r.top + GAP, innerHeight - SIZE - GAP));
  link.style.left = `${Math.max(GAP, Math.min(r.right, innerWidth) - SIZE - GAP)}px`;
  link.style.top = `${top}px`;
}

function show(node) {
  const src = srcOf(node);
  if (!src) return;
  if (!link) build();
  clearTimeout(timer);
  media = node;
  const video = node instanceof HTMLVideoElement;
  const own = sameOrigin(src) || src.startsWith("blob:") || src.startsWith("data:");
  const name = node.dataset.viewerName || node.getAttribute("title") || nameFromUrl(src);
  link.href = src;
  link.hidden = false;
  link.classList.remove("hidden");
  if (own) { link.setAttribute("download", name); link.removeAttribute("target"); }
  else { link.removeAttribute("download"); link.target = "_blank"; }
  const what = video ? "video" : "picture";
  link.title = own ? `Download this ${what}` : `Open this ${what} (from another site) to save it`;
  link.setAttribute("aria-label", link.title);
  place();
}

function hide() {
  if (link) { link.hidden = true; link.classList.add("hidden"); }
  media = null;
}

function hideSoon() {
  clearTimeout(timer);
  timer = setTimeout(hide, 220);
}

document.addEventListener("pointerover", (e) => {
  if (e.pointerType === "touch") return;
  if (link && link.contains(e.target)) return;
  if (media && e.target === media) { clearTimeout(timer); return; }
  if (wanted(e.target)) show(e.target);
  else if (media) hideSoon();
}, { passive: true });
document.addEventListener("focusin", (e) => { if (e.target instanceof HTMLVideoElement && wanted(e.target)) show(e.target); });
document.addEventListener("scroll", () => { if (media) place(); }, { capture: true, passive: true });
window.addEventListener("resize", () => { if (media) place(); }, { passive: true });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && media) hide(); });
