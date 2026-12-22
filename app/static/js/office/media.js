/*! Elvin Ace - office/media.js: image picker (workspace images, search, upload, drag & drop) and FLUX generation.
    pickImage({ title }) -> { url, id, name, width, height } | null
    generateFlux({ aspect, purpose, prompt, count }) -> { file_id, url, width, height } | null - up to 4 candidates are
      painted one after another, shown as they arrive (office.flux.candidate events) and the user picks one.
    fluxGate(button) disables a FLUX button with the reason when the image runtime is unavailable. */
import { api } from "../core/api.js";
import { on } from "../core/realtime.js";
import { dialog, el, toast } from "../core/ui.js";
import { PAGE, cleanJobError, officeApi, watchJob } from "./common.js";
import { icon } from "./menus.js";

const ACCEPT = "image/png,image/jpeg,image/gif,image/webp,image/bmp";

function naturalSize(url, timeout = 6000) {
  return new Promise((resolve) => {
    const img = new Image();
    const done = (w, h) => { clearTimeout(timer); resolve({ width: w, height: h }); };
    const timer = setTimeout(() => done(0, 0), timeout);
    img.onload = () => done(img.naturalWidth, img.naturalHeight);
    img.onerror = () => done(0, 0);
    img.src = url;
  });
}

/** A modal built from the app's dialog classes that can be closed from code. */
function modal({ title, body, footer = null, wide = true }) {
  let resolveFn;
  const result = new Promise((r) => { resolveFn = r; });
  const prevFocus = document.activeElement;
  const backdrop = el("div", { class: "dialog-backdrop" });
  const closeBtn = el("button", { title: "Close without choosing a picture", type: "button", class: "btn-icon", "aria-label": "Close" }, icon("close", "size-5"));
  const box = el("div", { class: `dialog${wide ? " md-wide" : ""}`, role: "dialog", "aria-modal": "true", "aria-label": title },
    el("div", { class: "dialog-head items-center" }, el("h2", { class: "text-base font-semibold text-ink flex-1", text: title }), closeBtn),
    el("div", { class: "dialog-body md-body" }, body),
    footer ? el("div", { class: "dialog-foot" }, footer) : null);
  const onKey = (e) => { if (e.key === "Escape") { e.stopPropagation(); close(null); } };
  function close(value) {
    document.removeEventListener("keydown", onKey, true);
    backdrop.remove();
    if (prevFocus?.focus) prevFocus.focus({ preventScroll: true });
    resolveFn(value);
  }
  closeBtn.addEventListener("click", () => close(null));
  backdrop.addEventListener("mousedown", (e) => { if (e.target === backdrop) close(null); });
  document.addEventListener("keydown", onKey, true);
  backdrop.append(box);
  (document.getElementById("dialog-root") || document.body).append(backdrop);
  return { close, result, box };
}

/** Insert an image: pick one from the workspace (images, backgrounds, screenshots) or upload a new one. */
export async function pickImage({ title = "Insert image" } = {}) {
  const grid = el("div", { class: "md-grid", role: "list" });
  const search = el("input", { title: "Find a picture by name", class: "input h-9 md-search", placeholder: "Search images…", "aria-label": "Search images", maxlength: "100" });
  const file = el("input", { title: "Choose a picture from this device", type: "file", accept: ACCEPT, class: "hidden", "aria-label": "Upload image" });
  const upload = el("button", { title: "Upload a picture from this device", type: "button", class: "btn btn-primary btn-sm" }, icon("upload", "size-4"), "Upload image");
  const more = el("button", { title: "Show more pictures", type: "button", class: "btn btn-sm hidden", text: "Load more" });
  const status = el("div", { class: "md-status" });
  const drop = el("div", { class: "md-drop" }, icon("image", "size-6"), el("span", { text: "Drop a picture here to upload it" }));
  const body = el("div", { class: "md-picker" },
    el("div", { class: "md-toolbar" }, search, upload, file),
    status, grid, more, drop);
  const m = modal({ title, body });
  let offset = 0;
  let q = "";
  let busy = false;

  async function choose(item) {
    status.textContent = "Loading…";
    const size = await naturalSize(item.url);
    m.close({ url: item.url, id: item.id, name: item.name, width: item.width || size.width, height: item.height || size.height });
  }

  async function load(reset) {
    if (busy) return;
    busy = true;
    if (reset) { offset = 0; grid.replaceChildren(...[1, 2, 3, 4, 5, 6].map(() => el("div", { class: "skeleton md-skel" }))); }
    try {
      const page = await officeApi.media(offset, q);
      if (reset) grid.replaceChildren();
      for (const item of page.items) {
        const img = el("img", { src: item.url, alt: item.name, loading: "lazy", draggable: "false" });
        const tile = el("button", { type: "button", class: "md-item", role: "listitem", title: item.prompt ? `${item.name}\n${item.prompt}` : item.name },
          el("span", { class: "md-thumb" }, img),
          el("span", { class: "md-name", text: item.name }),
          el("span", { class: "md-folder", text: item.folder }));
        tile.addEventListener("click", () => choose(item));
        grid.append(tile);
      }
      if (reset && !page.items.length) grid.append(el("div", { class: "empty md-empty", text: q ? "No image matches your search." : "No images in the workspace yet - upload one." }));
      offset = page.next_offset ?? offset;
      more.classList.toggle("hidden", page.next_offset === null || page.next_offset === undefined);
    } catch (e) {
      grid.replaceChildren(el("div", { class: "alert alert-error", text: `Could not load images: ${e.message}` }));
    } finally {
      busy = false;
    }
  }

  async function doUpload(f) {
    if (!f) return;
    if (!/^image\/(png|jpeg|gif|webp|bmp)$/.test(f.type)) { toast("Choose a PNG, JPEG, GIF, WebP or BMP image.", { level: "warn" }); return; }
    upload.disabled = true;
    status.textContent = `Uploading ${f.name}… (virus scan included)`;
    try {
      const res = await officeApi.upload(f);
      m.close({ url: res.url, id: res.id, name: res.name, width: res.width, height: res.height });
    } catch (e) {
      status.textContent = "";
      toast(e.message, { level: "error", title: "Upload failed" });
    } finally {
      upload.disabled = false;
    }
  }

  let t = null;
  search.addEventListener("input", () => { clearTimeout(t); t = setTimeout(() => { q = search.value.trim(); load(true); }, 250); });
  upload.addEventListener("click", () => file.click());
  file.addEventListener("change", () => doUpload(file.files?.[0]));
  more.addEventListener("click", () => load(false));
  m.box.addEventListener("dragover", (e) => { e.preventDefault(); m.box.classList.add("is-drop"); });
  m.box.addEventListener("dragleave", (e) => { if (!m.box.contains(e.relatedTarget)) m.box.classList.remove("is-drop"); });
  m.box.addEventListener("drop", (e) => { e.preventDefault(); m.box.classList.remove("is-drop"); doUpload(e.dataTransfer?.files?.[0]); });
  setTimeout(() => search.focus(), 40);
  load(true);
  return m.result;
}

/** Upload an image file directly (paste / drop onto an editor). */
export async function uploadImage(f) {
  const res = await officeApi.upload(f);
  return { url: res.url, id: res.id, name: res.name, width: res.width, height: res.height };
}

export const fluxAvailable = () => PAGE.flux === "1";
export const fluxReason = () => PAGE.fluxReason || "the FLUX image runtime is not installed on this computer";

/** Disable a FLUX button (with the reason as its tooltip) when FLUX is unavailable. Returns the node to insert. */
export function fluxGate(button) {
  if (fluxAvailable()) return button;
  button.disabled = true;
  button.removeAttribute("data-ai-send");
  const why = `FLUX unavailable: ${fluxReason()}`;
  button.title = why;
  button.setAttribute("aria-label", why);
  return el("span", { class: "o-flux-off", title: why }, button);
}

const STYLES = {
  background: ["soft abstract gradient", "minimal geometric shapes", "calm watercolor wash", "dark tech grid with glow", "blurred city lights bokeh", "paper texture, subtle"],
  image: ["flat vector illustration", "photorealistic", "isometric 3D render", "watercolor painting", "line art icon", "cinematic lighting"],
};

const COUNTS = [1, 2, 4];

/** Ask FLUX for a background (or picture): the user describes it and chooses 1, 2 or 4 candidates (4 by default, like
    NEURONYX); they are painted one after another and the user picks one. Resolves with { file_id, url, width, height }. */
export async function generateFlux({ aspect = "16:9", purpose = "background", prompt = "", count = 4 } = {}) {
  if (!fluxAvailable()) {
    await dialog({ title: "FLUX is not available", tone: "warn",
      message: `Image generation (FLUX) is not available on this computer:\n${fluxReason()}.\n\nEverything else in the office suite keeps working.` });
    return null;
  }
  const input = el("textarea", { title: "Describe the picture FLUX should make", class: "input", rows: "3", maxlength: "600", placeholder: purpose === "background" ? "e.g. deep blue ocean waves at dusk, calm" : "e.g. a friendly robot reading a book" });
  input.value = prompt || "";
  const chips = el("div", { class: "o-chipbar" });
  for (const s of STYLES[purpose] || STYLES.image) {
    const c = el("button", { title: "Use this idea", type: "button", class: "o-chip", text: s });
    c.addEventListener("click", () => { input.value = input.value.trim() ? `${input.value.trim()}, ${s}` : s; input.focus(); });
    chips.append(c);
  }
  let n = COUNTS.includes(count) ? count : 4;
  const seg = el("div", { class: "fx-count", role: "radiogroup", "aria-label": "Number of candidates" });
  for (const k of COUNTS) {
    const b = el("button", { type: "button", role: "radio", text: String(k), title: `${k} candidate${k > 1 ? "s" : ""}`, "aria-pressed": String(k === n), "aria-checked": String(k === n) });
    b.addEventListener("click", () => {
      n = k;
      for (const x of seg.children) { const on = Number(x.textContent) === n; x.setAttribute("aria-pressed", String(on)); x.setAttribute("aria-checked", String(on)); }
    });
    seg.append(b);
  }
  const what = purpose === "background" ? "background" : "picture";
  const body = el("div", { class: "space-y-3" },
    el("p", { class: "text-xs", text: `FLUX paints ${aspect} ${what} candidates on this computer, one after another (the GPU is handed over while it paints); each one is shown as soon as it is ready and you pick the one you like. Every candidate is kept in the workspace images folder.` }),
    input, chips,
    el("div", { class: "flex items-center gap-2 text-xs" }, el("span", { text: "Candidates" }), seg),
    el("p", { class: "o-disclaimer", text: "AI-generated content may be inaccurate or unexpected - review it before presenting." }));
  setTimeout(() => input.focus(), 50);
  const ok = await dialog({ title: purpose === "background" ? "Generate a background with FLUX" : "Generate a picture with FLUX", body, wide: true,
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Generate", value: true, kind: "primary" }] });
  const text = input.value.trim();
  if (ok !== true) return null;
  if (text.length < 3) { toast("Describe the picture in a few words.", { level: "warn" }); return null; }
  let job;
  try {
    job = await officeApi.background({ prompt: text, aspect, purpose, count: n });
  } catch (e) {
    toast(e.message, { level: "error", title: e.status === 503 ? "FLUX unavailable" : "Could not start FLUX" });
    return null;
  }
  return pickCandidate({ jobId: job.job_id, count: n, aspect, prompt: text });
}

/** The candidates of a FLUX job, shown as they arrive; resolves with the chosen one (null when closed). */
export function pickCandidate({ jobId, count, aspect = "16:9", prompt = "" }) {
  const portrait = aspect === "portrait" || aspect === "a4";
  const got = new Map();
  const tiles = [];
  const grid = el("div", { class: `fx-grid${count === 1 ? " is-one" : ""}`, role: "list" });
  const status = el("div", { class: "fx-status", role: "status", "aria-live": "polite", text: "Starting FLUX… (the GPU is handed over first)" });
  let m = null;
  for (let i = 0; i < count; i += 1) {
    const thumb = el("span", { class: `fx-thumb is-wait${portrait ? " is-portrait" : ""}`, text: `Candidate ${i + 1}` });
    const label = el("span", { class: "fx-label", text: i === 0 ? "Painting…" : "Waiting…" });
    const tile = el("button", { title: "Use this picture", type: "button", class: "fx-tile", role: "listitem", "aria-label": `Candidate ${i + 1}` }, thumb, label);
    tile.disabled = true;
    tile.addEventListener("click", () => { const c = got.get(i); if (c) m.close(c); });
    grid.append(tile);
    tiles.push({ tile, thumb, label });
  }
  const body = el("div", { class: "space-y-3" },
    el("p", { class: "text-xs text-ink-muted", text: prompt ? `“${prompt.slice(0, 160)}”` : "" }),
    status, grid,
    el("p", { class: "o-disclaimer", text: "AI-generated pictures may be inaccurate or unexpected. Candidates you do not pick stay in the workspace images folder." }));
  m = modal({ title: count > 1 ? "Pick a FLUX candidate" : "FLUX picture", body });
  let done = false;
  const show = (c) => {
    const i = Number(c?.index);
    if (!c || !Number.isInteger(i) || got.has(i) || !tiles[i]) return;
    const item = { file_id: c.file_id, url: c.url || `/api/office/media/${c.file_id}`, width: c.width || 0, height: c.height || 0 };
    got.set(i, item);
    const t = tiles[i];
    t.thumb.classList.remove("is-wait");
    t.thumb.replaceChildren(el("img", { src: item.url, alt: `FLUX candidate ${i + 1}`, draggable: "false" }));
    t.label.textContent = `Candidate ${i + 1} · click to use it`;
    t.tile.disabled = false;
    if (tiles[i + 1] && !got.has(i + 1)) tiles[i + 1].label.textContent = "Painting…";
    status.textContent = got.size < count ? `${got.size} of ${count} ready - pick one now or wait for the rest.` : "All candidates are ready - pick one.";
    if (count === 1) m.close(item);
  };
  const off = on("office.flux.candidate", (d) => { if (d?.job_id === jobId) show(d); });
  watchJob(jobId, { onStep: (msg) => { if (!done && got.size < count && msg) status.textContent = msg; } }).then((res) => {
    done = true;
    off();
    for (const c of res.result?.candidates || []) show(c);
    const missing = tiles.filter((_, i) => !got.has(i));
    for (const t of missing) { t.thumb.classList.remove("is-wait"); t.thumb.textContent = "Not painted"; t.label.textContent = "Failed"; t.tile.classList.add("is-failed"); }
    if (res.status !== "succeeded") {
      const why = cleanJobError(res.result?.error || res.error) || "FLUX could not paint the picture.";
      status.textContent = why;
      if (!got.size) toast(why, { level: "error", title: "No picture" });
    } else if (missing.length) status.textContent = `${got.size} of ${count} candidates could be painted - pick one.`;
  });
  return m.result.then((value) => {
    off();
    if (!done && got.size < count) api.post(`/api/jobs/${jobId}/cancel`, {}).catch(() => {});  // stop painting the rest
    if (value) toast("FLUX picture placed.", { level: "success" });
    return value;
  });
}
