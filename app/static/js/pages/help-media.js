/*! Elvin Ace - help-media.js: videos, images and in-page links on the Docs page (/help). app/services/docs_media.py turns
    ![Title](media/clip.webm) - or docs/media/..., as README.md writes it for GitHub - into the plain link
    [Title](/help/media/clip.webm?embed=1), which core/md.js renders like any link (without JavaScript it still opens
    the file). Loaded after help.js, this module swaps each such link for a muted <video controls> (.webm/.mp4) or a
    lazy <img> (.gif/.webp/.png/.jpg/.jpeg), built with DOM APIs only (never innerHTML); a paragraph holding nothing
    but such links becomes one <figure> per file, captioned with its title. GET /help/media/<name> serves the files to
    signed-in users (Range requests, so videos can seek). */

const PREFIX = "/help/media/";
const VIDEO = new Set(["webm", "mp4"]);
const IMAGE = new Set(["gif", "webp", "png", "jpg", "jpeg"]);

/** { kind, src, title } for an embed link (same-origin /help/media/... with ?embed), else null. */
function embedOf(node) {
  if (!(node instanceof HTMLAnchorElement)) return null;
  let url;
  try { url = new URL(node.getAttribute("href") || "", location.origin); } catch { return null; }
  // The URL parser has already resolved "..", "%2e%2e" and friends: what is left must still be under /help/media/.
  if (url.origin !== location.origin || !url.pathname.startsWith(PREFIX) || !url.searchParams.has("embed")) return null;
  const file = url.pathname.slice(PREFIX.length).split("/").pop() || "";
  const ext = file.includes(".") ? file.slice(file.lastIndexOf(".") + 1).toLowerCase() : "";
  const kind = VIDEO.has(ext) ? "video" : IMAGE.has(ext) ? "img" : null;
  if (!kind) return null;
  return { kind, src: url.pathname, title: node.textContent.trim() || file };
}

function mediaElement({ kind, src, title }) {
  const media = document.createElement(kind);
  if (kind === "video") {
    for (const name of ["controls", "muted", "playsinline"]) media.setAttribute(name, "");
    media.muted = true;
    media.preload = "metadata";
    media.setAttribute("aria-label", title);
    media.className = "block aspect-video w-full max-w-full h-auto rounded-xl border border-line bg-black";
  } else {
    media.alt = title;
    media.loading = "lazy";
    media.decoding = "async";
    media.className = "block max-w-full h-auto rounded-xl border border-line";
  }
  media.src = src;
  return media;
}

function figure(spec) {
  const fig = document.createElement("figure");
  fig.className = "my-4";
  const caption = document.createElement("figcaption");
  caption.className = "mt-1.5 text-xs text-ink-faint";
  caption.textContent = spec.title;
  fig.append(mediaElement(spec), caption);
  return fig;
}

const isBlank = (n) => n.nodeName === "BR" || (n.nodeType === Node.TEXT_NODE && !n.nodeValue.trim());

export function embedMedia(root) {
  if (!root) return;
  for (const link of root.querySelectorAll('a[href^="/help/media/"]')) {
    const spec = embedOf(link);
    if (!spec || !link.isConnected) continue; // already replaced together with its paragraph
    const p = link.parentElement;
    const nodes = p && p.tagName === "P" ? [...p.childNodes] : [];
    if (nodes.length && nodes.every((n) => isBlank(n) || embedOf(n))) {
      p.replaceWith(...nodes.filter((n) => !isBlank(n)).map((n) => figure(embedOf(n))));
    } else {
      link.replaceWith(mediaElement(spec));
    }
  }
}

/** In-page links: the server writes "[Limits](#limits)" as "/help/<doc>#limits" (md.js renders only "/" links). A
    link to the document on screen becomes "#limits" again, without target=_blank, so help.js scrolls to the section
    in place (its click handler takes every a[href^="#"] whose heading exists). */
export function localAnchors(root, slug) {
  if (!root || !slug) return;
  const here = `/help/${slug}`;
  for (const a of root.querySelectorAll(`a[href^="${here}#"]`)) {
    let url;
    try { url = new URL(a.getAttribute("href") || "", location.origin); } catch { continue; }
    if (url.origin !== location.origin || url.pathname !== here || !url.hash) continue;
    a.setAttribute("href", url.hash);
    a.removeAttribute("target");
    a.removeAttribute("rel");
  }
}

const content = document.getElementById("doc-content");
const slug = document.getElementById("help-page")?.dataset.doc || "";
if (content) {
  const run = () => { embedMedia(content); localAnchors(content, slug); };
  run();
  // help.js renders the document once, at load; should it ever render again, handle the new links too.
  new MutationObserver(run).observe(content, { childList: true });
}
