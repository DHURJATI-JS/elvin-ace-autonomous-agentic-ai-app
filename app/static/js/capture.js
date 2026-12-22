/*! Elvin Ace - capture.js: camera snapshots and screenshots for live talk and the chat composer (ported from
    NEURONYX picture-tray.js cameraSnapshot + screenshot.js).
    Every function resolves a data URL ("data:image/jpeg;base64,..." / "data:image/png;base64,...") or null when the
    user cancels. Nothing is uploaded here: send the data URL in the chat's images field
    (POST /api/chats/{id}/messages {content, images: [dataUrl]}) so it goes through the chat's own image checks.
    Exports:
      takePhoto({maxSize=1280, type="image/jpeg", quality=0.88, facingMode="user"})      camera preview dialog
      takeScreenshot({maxSize=1600, type="image/png", quality=0.92, annotate=true})        capture -> area -> annotate
      annotateImage(source, {title, maxSize, type, quality})  the editor for any picture (data URL, Blob/File, canvas, img)
      imageToDataUrl(fileOrBlob, {maxSize=1280, type="image/jpeg", quality=0.86})          a picked / pasted picture
      cameraProblem(), screenCaptureProblem()                 "" when usable here, else a readable reason
    Annotate editor: rectangle R, arrow A, pen P, text T, highlight H, pixelate B (the pixels are really destroyed in
    the exported picture), crop C; six colours, three widths, Ctrl+Z / Ctrl+Y, Enter = use it, Esc = cancel;
    Copy (Ctrl+C) / Download keep the annotated picture on this device (nothing is uploaded).
    CSP: no inline styles or handlers; previews are <canvas> / data: images (img-src 'self' data:). */
import { confirmDialog, dialog, el, promptDialog, toast } from "./core/ui.js";

const TOOLS = [
  { id: "rect", glyph: "▭", name: "Rectangle", key: "r" },
  { id: "arrow", glyph: "↗", name: "Arrow", key: "a" },
  { id: "pen", glyph: "✎", name: "Pen", key: "p" },
  { id: "text", glyph: "T", name: "Text", key: "t" },
  { id: "highlight", glyph: "▬", name: "Highlight", key: "h" },
  { id: "blur", glyph: "▦", name: "Pixelate (redact)", key: "b" },
  { id: "crop", glyph: "⌗", name: "Crop", key: "c" },
];
const COLORS = ["#ef4444", "#f59e0b", "#22c55e", "#22d3ee", "#ffffff", "#111111"];
const WIDTHS = [2, 4, 8];
// A PNG data URL larger than this (~1.9 MB of picture) is re-encoded as JPEG, so six pictures stay well inside the
// chat's per-message cap (LIMITS["chat_pictures_total_mb"], 16 MB).
const MAX_DATA_URL = 2.5 * 1024 * 1024;
let busy = false;

/* ------------------------------------------------------------------------------ checks */
function policyAllows(feature) {
  const policy = document.permissionsPolicy || document.featurePolicy;
  try { return !policy || policy.allowsFeature(feature); } catch { return true; }
}

export function cameraProblem() {
  if (!window.isSecureContext) return "The camera only works over HTTPS or on this computer (localhost).";
  if (!policyAllows("camera")) return "The camera is switched off by this app's Permissions-Policy (it needs camera=(self)).";
  if (!navigator.mediaDevices?.getUserMedia) return "This browser cannot use a camera here.";
  return "";
}

export function screenCaptureProblem() {
  if (!window.isSecureContext) return "Screenshots only work over HTTPS or on this computer (localhost).";
  if (!policyAllows("display-capture")) return "Screen capture is switched off by this app's Permissions-Policy (it needs display-capture=(self)).";
  if (!navigator.mediaDevices?.getDisplayMedia) return "This browser cannot capture the screen (most phones cannot) - attach a picture instead.";
  return "";
}

function cameraErrorText(err) {
  const name = err?.name || "";
  if (name === "NotAllowedError" || name === "SecurityError") return "Camera access was blocked - allow the camera for this site.";
  if (name === "NotFoundError" || name === "OverconstrainedError") return "No camera was found.";
  if (name === "NotReadableError") return "The camera is busy in another app.";
  return `The camera could not be started: ${err?.message || err}`;
}

/* ------------------------------------------------------------------------------ canvas helpers */
function canvasOf(width, height) {
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(width));
  canvas.height = Math.max(1, Math.round(height));
  return canvas;
}

/** A copy of `source` no larger than maxSize on its longest side. */
function scaled(source, maxSize) {
  const w = source.width || source.videoWidth;
  const h = source.height || source.videoHeight;
  const scale = maxSize ? Math.min(1, maxSize / Math.max(w, h)) : 1;
  const out = canvasOf(w * scale, h * scale);
  const ctx = out.getContext("2d");
  ctx.imageSmoothingQuality = "high";
  ctx.drawImage(source, 0, 0, out.width, out.height);
  return out;
}

function toDataUrl(canvas, { maxSize = 1600, type = "image/png", quality = 0.92 } = {}) {
  const out = scaled(canvas, maxSize);
  let url = out.toDataURL(type, quality);
  if (type === "image/png" && url.length > MAX_DATA_URL) url = out.toDataURL("image/jpeg", 0.9);
  return url;
}

async function toCanvas(source) {
  if (source instanceof HTMLCanvasElement) return source;
  let bitmap = source;
  if (typeof source === "string") {
    const img = new Image();
    img.decoding = "async";
    img.src = source;
    await img.decode();
    bitmap = img;
  } else if (source instanceof Blob) bitmap = await createImageBitmap(source);
  const canvas = canvasOf(bitmap.naturalWidth || bitmap.width, bitmap.naturalHeight || bitmap.height);
  canvas.getContext("2d").drawImage(bitmap, 0, 0);
  if (bitmap.close) bitmap.close();
  return canvas;
}

/** A picked / pasted / dropped picture as a data URL (scaled down, re-encoded: metadata is not carried over). */
export async function imageToDataUrl(file, { maxSize = 1280, type = "image/jpeg", quality = 0.86 } = {}) {
  const bitmap = await createImageBitmap(file);
  try {
    return scaled(bitmap, maxSize).toDataURL(type, quality);
  } finally {
    bitmap.close?.();
  }
}

/* ------------------------------------------------------------------------------ camera */
/** Camera preview dialog: capture (Space / Enter / the button), switch camera, Esc cancels. */
export async function takePhoto({ maxSize = 1280, type = "image/jpeg", quality = 0.88, facingMode = "user" } = {}) {
  const problem = cameraProblem();
  if (problem) {
    toast(problem, { level: "warn", title: "Camera" });
    return null;
  }
  let stream = null;
  let facing = facingMode;
  let closed = false;
  const video = el("video", { class: "block w-full max-h-[52vh] rounded-xl bg-black object-contain", playsinline: true, muted: true, autoplay: true, "aria-label": "Camera preview" });
  video.muted = true; // the property (not only the attribute) lets autoplay start
  const note = el("p", { class: "text-xs text-ink-muted", role: "status", text: "Starting the camera…" });
  const capture = el("button", { title: "Take the picture", type: "button", class: "btn btn-primary", disabled: true }, "Capture");
  const flip = el("button", { title: "Use the other camera", type: "button", class: "btn" }, "Switch camera");
  const body = el("div", { class: "space-y-3", dataset: { capture: "camera" } }, video, note,
    el("div", { class: "flex flex-wrap items-center gap-2" }, flip, capture),
    el("p", { class: "text-[11px] text-ink-faint leading-snug", text: "Space or Enter takes the picture · Esc cancels. The picture stays in this browser until you send it - the chat checks every picture again." }));
  const shown = dialog({ title: "Camera snapshot", body, wide: true, actions: [{ label: "Cancel", value: null, kind: "ghost" }] });

  const stopTracks = () => {
    stream?.getTracks().forEach((t) => t.stop());
    stream = null;
  };
  async function start() {
    stopTracks();
    capture.disabled = true;
    note.hidden = false;
    note.textContent = "Starting the camera…";
    try {
      stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: facing, width: { ideal: 1920 }, height: { ideal: 1080 } }, audio: false });
      if (closed) { stopTracks(); return; }
      video.classList.toggle("-scale-x-100", facing === "user"); // a mirror-like preview; the photo is not mirrored
      video.srcObject = stream;
      await video.play().catch(() => {});
      // offer "capture" only once a real frame is on screen (a click right away would grab a black picture)
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      if (closed || !video.videoWidth) return;
      note.hidden = true;
      capture.disabled = false;
      if (!body.contains(document.activeElement) || document.activeElement === flip) capture.focus();
    } catch (err) {
      note.hidden = false;
      note.textContent = cameraErrorText(err);
    }
  }
  function snap() {
    if (!stream || capture.disabled || !video.videoWidth || video.readyState < 2) return;
    const frame = canvasOf(video.videoWidth, video.videoHeight);
    frame.getContext("2d").drawImage(video, 0, 0);
    shown.close(scaled(frame, maxSize).toDataURL(type, quality));
  }
  function onKey(event) {
    if (event.key !== " " && event.key !== "Enter") return;
    const target = event.target;
    if (target instanceof HTMLButtonElement && target !== capture) return; // that button's own action
    event.preventDefault();
    event.stopImmediatePropagation();
    snap();
  }
  capture.addEventListener("click", snap);
  flip.addEventListener("click", () => {
    facing = facing === "user" ? "environment" : "user";
    start();
  });
  document.addEventListener("keydown", onKey, true);
  start();
  const value = await shown;
  closed = true;
  document.removeEventListener("keydown", onKey, true);
  stopTracks();
  video.srcObject = null;
  return typeof value === "string" ? value : null;
}

/* ------------------------------------------------------------------------------ screenshot */
async function captureScreen() {
  const stream = await navigator.mediaDevices.getDisplayMedia({
    video: { displaySurface: "browser", frameRate: 5 }, audio: false,
    preferCurrentTab: true, selfBrowserSurface: "include", surfaceSwitching: "exclude",
  });
  try {
    const video = el("video", { playsinline: true, muted: true });
    video.muted = true;
    video.srcObject = stream;
    await video.play();
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const canvas = canvasOf(video.videoWidth, video.videoHeight);
    canvas.getContext("2d").drawImage(video, 0, 0);
    return canvas;
  } finally {
    stream.getTracks().forEach((t) => t.stop());
  }
}

function overlay(label) {
  const root = el("div", { class: "capture-overlay fixed inset-0 z-[58] flex flex-col bg-surface-0/95 backdrop-blur-sm animate-fade", role: "dialog", "aria-modal": "true", "aria-label": label, tabindex: "-1" });
  document.body.append(root);
  return root;
}

/** Drag to pick an area of the capture (Enter / the button = the whole picture, Esc = cancel). */
export function selectRegion(canvas) {
  return new Promise((resolve) => {
    const root = overlay("Select an area");
    const view = canvasOf(1, 1);
    view.className = "block cursor-crosshair touch-none rounded-lg shadow-2xl";
    const box = el("div", { class: "pointer-events-none absolute hidden border-2 border-dashed border-accent bg-accent/10" });
    const frame = el("div", { class: "relative" }, view, box);
    const whole = el("button", { title: "Take everything, without cropping", type: "button", class: "btn btn-primary btn-sm" }, "Use the whole picture");
    const cancel = el("button", { title: "Close without a picture", type: "button", class: "btn btn-sm" }, "Cancel");
    root.append(
      el("div", { class: "flex flex-wrap items-center gap-2 border-b border-line px-4 py-2.5" },
        el("span", { class: "text-sm font-medium", text: "Screenshot" }),
        el("span", { class: "text-xs text-ink-muted", text: "Drag to select an area · Enter = the whole picture · Esc cancels" }),
        el("span", { class: "ml-auto flex gap-2" }, cancel, whole)),
      el("div", { class: "grid min-h-0 flex-1 place-items-center overflow-hidden p-4" }, frame));
    let fit = 1;
    let start = null;
    let done = false;
    const prevFocus = document.activeElement;
    function layout() {
      const area = frame.parentElement.getBoundingClientRect();
      fit = Math.min((area.width - 32) / canvas.width, (area.height - 32) / canvas.height, 1);
      view.width = Math.max(1, Math.round(canvas.width * fit));
      view.height = Math.max(1, Math.round(canvas.height * fit));
      view.getContext("2d").drawImage(canvas, 0, 0, view.width, view.height);
    }
    function finish(result) {
      if (done) return;
      done = true;
      document.removeEventListener("keydown", onKey, true);
      window.removeEventListener("resize", layout);
      root.remove();
      prevFocus?.focus?.();
      resolve(result);
    }
    function point(event) {
      const rect = view.getBoundingClientRect();
      return [Math.max(0, Math.min(view.width, event.clientX - rect.left)), Math.max(0, Math.min(view.height, event.clientY - rect.top))];
    }
    function onKey(event) {
      if (document.querySelector(".dialog-backdrop")) return;
      if (event.key === "Escape") finish(null);
      else if (event.key === "Enter" && !(event.target instanceof HTMLButtonElement)) finish(canvas);
      else return;
      event.preventDefault();
      event.stopImmediatePropagation();
    }
    view.addEventListener("pointerdown", (event) => {
      start = point(event);
      view.setPointerCapture(event.pointerId);
    });
    view.addEventListener("pointermove", (event) => {
      if (!start) return;
      const [x, y] = point(event);
      box.style.left = `${Math.min(x, start[0])}px`;
      box.style.top = `${Math.min(y, start[1])}px`;
      box.style.width = `${Math.abs(x - start[0])}px`;
      box.style.height = `${Math.abs(y - start[1])}px`;
      box.classList.remove("hidden");
    });
    view.addEventListener("pointerup", (event) => {
      if (!start) return;
      const [x, y] = point(event);
      const [x0, y0] = start;
      start = null;
      if (Math.abs(x - x0) < 8 || Math.abs(y - y0) < 8) {
        box.classList.add("hidden");
        return;
      }
      const out = canvasOf(Math.abs(x - x0) / fit, Math.abs(y - y0) / fit);
      out.getContext("2d").drawImage(canvas, Math.min(x0, x) / fit, Math.min(y0, y) / fit, out.width, out.height, 0, 0, out.width, out.height);
      finish(out);
    });
    whole.addEventListener("click", () => finish(canvas));
    cancel.addEventListener("click", () => finish(null));
    document.addEventListener("keydown", onKey, true);
    window.addEventListener("resize", layout);
    requestAnimationFrame(layout);
    whole.focus();
  });
}

/** Capture the screen / a window / this tab (the browser asks every time), pick an area, annotate. */
export async function takeScreenshot({ maxSize = 1600, type = "image/png", quality = 0.92, annotate = true, title = "Screenshot" } = {}) {
  const problem = screenCaptureProblem();
  if (problem) {
    toast(problem, { level: "warn", title: "Screenshot" });
    return null;
  }
  if (busy) return null;
  busy = true;
  try {
    let shot;
    try {
      shot = await captureScreen();
    } catch (err) {
      if (err?.name === "NotAllowedError" || err?.name === "AbortError") toast("Screenshot cancelled.", { level: "info", timeout: 1800 });
      else toast(err?.message || String(err), { level: "error", title: "Screenshot" });
      return null;
    }
    const area = await selectRegion(shot);
    if (!area) return null;
    busy = false;
    return annotate ? await annotateImage(area, { title, maxSize, type, quality }) : toDataUrl(area, { maxSize, type, quality });
  } finally {
    busy = false;
  }
}

/* ------------------------------------------------------------------------------ annotate */
const norm = (op) => ({ x: Math.min(op.x0, op.x1), y: Math.min(op.y0, op.y1), w: Math.abs(op.x1 - op.x0), h: Math.abs(op.y1 - op.y0) });

/* Pixelate = redact: the area is rebuilt from big blocks, so the exported picture no longer has its pixels. */
function pixelate(ctx, op) {
  const r = norm(op);
  if (r.w < 2 || r.h < 2) return;
  const block = Math.max(10, Math.round(Math.max(r.w, r.h) / 16));
  const small = canvasOf(Math.max(1, r.w / block), Math.max(1, r.h / block));
  const sctx = small.getContext("2d");
  sctx.imageSmoothingEnabled = false;
  sctx.drawImage(ctx.canvas, r.x, r.y, r.w, r.h, 0, 0, small.width, small.height);
  ctx.save();
  ctx.imageSmoothingEnabled = false;
  ctx.drawImage(small, 0, 0, small.width, small.height, r.x, r.y, r.w, r.h);
  ctx.restore();
}

function drawOp(ctx, op) {
  ctx.save();
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  ctx.strokeStyle = op.color;
  ctx.fillStyle = op.color;
  ctx.lineWidth = op.width;
  if (op.type === "rect") {
    const r = norm(op);
    ctx.strokeRect(r.x, r.y, r.w, r.h);
  } else if (op.type === "highlight") {
    const r = norm(op);
    ctx.globalAlpha = 0.35;
    ctx.fillRect(r.x, r.y, r.w, r.h);
  } else if (op.type === "arrow") {
    const angle = Math.atan2(op.y1 - op.y0, op.x1 - op.x0);
    const head = op.width * 4 + 10;
    ctx.beginPath();
    ctx.moveTo(op.x0, op.y0);
    ctx.lineTo(op.x1, op.y1);
    ctx.lineTo(op.x1 - head * Math.cos(angle - 0.45), op.y1 - head * Math.sin(angle - 0.45));
    ctx.moveTo(op.x1, op.y1);
    ctx.lineTo(op.x1 - head * Math.cos(angle + 0.45), op.y1 - head * Math.sin(angle + 0.45));
    ctx.stroke();
  } else if (op.type === "pen" && op.points.length > 1) {
    ctx.beginPath();
    ctx.moveTo(op.points[0][0], op.points[0][1]);
    for (const [x, y] of op.points.slice(1)) ctx.lineTo(x, y);
    ctx.stroke();
  } else if (op.type === "text") {
    ctx.font = `600 ${op.size}px "Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif`;
    ctx.textBaseline = "top";
    ctx.lineWidth = Math.max(3, op.size / 6);
    ctx.strokeStyle = op.color === "#111111" ? "#ffffff" : "#000000";
    ctx.strokeText(op.text, op.x, op.y);
    ctx.fillText(op.text, op.x, op.y);
  } else if (op.type === "blur") {
    pixelate(ctx, op);
  }
  ctx.restore();
}

function cropOf(ops) {
  const last = [...ops].reverse().find((op) => op.type === "crop");
  return last ? norm(last) : null;
}

/** The final picture: every annotation flattened into the pixels, then cropped. */
export function flatten(base, ops) {
  const work = canvasOf(base.width, base.height);
  const ctx = work.getContext("2d");
  ctx.drawImage(base, 0, 0);
  for (const op of ops) if (op.type !== "crop") drawOp(ctx, op);
  const crop = cropOf(ops);
  if (!crop || crop.w < 4 || crop.h < 4) return work;
  const out = canvasOf(crop.w, crop.h);
  out.getContext("2d").drawImage(work, crop.x, crop.y, crop.w, crop.h, 0, 0, crop.w, crop.h);
  return out;
}

/** The annotate editor for any picture. Resolves the annotated data URL, or null (cancelled). */
export async function annotateImage(source, { title = "Annotate", maxSize = 1600, type = "image/png", quality = 0.92 } = {}) {
  let base;
  try {
    base = await toCanvas(source);
  } catch (err) {
    toast(`That picture could not be opened: ${err?.message || err}`, { level: "error" });
    return null;
  }
  return new Promise((resolve) => {
    const state = { tool: "rect", color: COLORS[0], width: WIDTHS[1], ops: [], undone: [], draft: null };
    const root = overlay(title);
    const stage = canvasOf(1, 1);
    stage.className = "block cursor-crosshair touch-none rounded-lg shadow-2xl";
    const ctx = stage.getContext("2d");
    const prevFocus = document.activeElement;
    let scale = 1;
    let done = false;
    const toolButtons = TOOLS.map((tool) => el("button", { type: "button", class: "btn-icon size-9 text-base", title: `${tool.name} (${tool.key.toUpperCase()})`, "aria-label": tool.name, "aria-pressed": "false", dataset: { tool: tool.id } }, tool.glyph));
    const colorButtons = COLORS.map((color) => {
      const b = el("button", { type: "button", class: "size-7 rounded-full border-2 border-line", title: color, "aria-label": `Colour ${color}`, "aria-pressed": "false" });
      b.style.background = color;
      return b;
    });
    const widthButtons = WIDTHS.map((width) => {
      const bar = el("span", { class: "block w-5 rounded-full bg-current" });
      bar.style.height = `${width}px`;
      return el("button", { type: "button", class: "btn-icon size-8", title: `Line ${width}px`, "aria-label": `Line width ${width}`, "aria-pressed": "false" }, bar);
    });
    const undoBtn = el("button", { type: "button", class: "btn-ghost btn-xs", title: "Undo (Ctrl+Z)" }, "↶ Undo");
    const redoBtn = el("button", { type: "button", class: "btn-ghost btn-xs", title: "Redo (Ctrl+Y)" }, "↷ Redo");
    const size = el("span", { class: "text-xs tabular-nums text-ink-faint" });
    const useBtn = el("button", { title: "Attach the picture with your marks", type: "button", class: "btn btn-primary btn-sm" }, "Use picture");
    const cancelBtn = el("button", { title: "Close and throw the picture away", type: "button", class: "btn btn-sm" }, "Cancel");
    const copyBtn = el("button", { type: "button", class: "btn-ghost btn-xs", title: "Copy the annotated picture (Ctrl+C)" }, "Copy");
    const downloadBtn = el("button", { type: "button", class: "btn-ghost btn-xs", title: "Download the annotated picture" }, "Download");
    const area = el("div", { class: "grid min-h-0 flex-1 place-items-center overflow-hidden p-3" }, stage);
    root.append(
      el("div", { class: "flex flex-wrap items-center gap-2 border-b border-line px-3 py-2" },
        el("span", { class: "text-sm font-medium", text: title }), size,
        el("span", { class: "ml-auto flex items-center gap-1" }, undoBtn, redoBtn)),
      el("div", { class: "flex flex-wrap items-center gap-1.5 border-b border-line px-3 py-1.5", role: "toolbar", "aria-label": "Annotation tools" },
        ...toolButtons, el("span", { class: "mx-1 h-6 w-px bg-line" }), ...colorButtons, el("span", { class: "mx-1 h-6 w-px bg-line" }), ...widthButtons),
      area,
      el("div", { class: "flex flex-wrap items-center gap-2 border-t border-line px-3 py-2" },
        el("span", { class: "text-[11.5px] text-ink-faint", text: "Pixelated areas are destroyed in the picture you send · R A P T H B C tools · Ctrl+Z / Ctrl+Y · Enter uses it" }),
        el("span", { class: "ml-auto flex flex-wrap items-center gap-2" }, copyBtn, downloadBtn, cancelBtn, useBtn)));

    function fit() {
      const room = area.getBoundingClientRect();
      scale = Math.min((room.width - 24) / base.width, (room.height - 24) / base.height, 1);
      stage.width = Math.max(1, Math.round(base.width * scale));
      stage.height = Math.max(1, Math.round(base.height * scale));
      render();
    }
    function render() {
      const picture = canvasOf(base.width, base.height);
      const pctx = picture.getContext("2d");
      pctx.drawImage(base, 0, 0);
      const ops = state.draft ? [...state.ops, state.draft] : state.ops;
      for (const op of ops) if (op.type !== "crop") drawOp(pctx, op);
      ctx.clearRect(0, 0, stage.width, stage.height);
      ctx.drawImage(picture, 0, 0, stage.width, stage.height);
      const crop = cropOf(ops);
      if (crop) { // dim everything outside the crop
        ctx.save();
        ctx.fillStyle = "rgba(0, 0, 0, 0.55)";
        ctx.beginPath();
        ctx.rect(0, 0, stage.width, stage.height);
        ctx.rect(crop.x * scale, crop.y * scale, crop.w * scale, crop.h * scale);
        ctx.fill("evenodd");
        ctx.strokeStyle = "#22d3ee";
        ctx.setLineDash([6, 4]);
        ctx.strokeRect(crop.x * scale, crop.y * scale, crop.w * scale, crop.h * scale);
        ctx.restore();
      }
      const out = crop || { w: base.width, h: base.height };
      size.textContent = `${Math.round(out.w)} × ${Math.round(out.h)}`;
      undoBtn.disabled = !state.ops.length;
      redoBtn.disabled = !state.undone.length;
    }
    function refreshBar() {
      toolButtons.forEach((b) => {
        const on = b.dataset.tool === state.tool;
        b.setAttribute("aria-pressed", String(on));
        b.classList.toggle("bg-brand-500/20", on);
        b.classList.toggle("text-ink", on);
      });
      colorButtons.forEach((b, i) => {
        const on = COLORS[i] === state.color;
        b.setAttribute("aria-pressed", String(on));
        b.classList.toggle("ring-2", on);
        b.classList.toggle("ring-brand-500", on);
      });
      widthButtons.forEach((b, i) => {
        const on = WIDTHS[i] === state.width;
        b.setAttribute("aria-pressed", String(on));
        b.classList.toggle("bg-brand-500/20", on);
      });
      stage.classList.toggle("cursor-text", state.tool === "text");
      stage.classList.toggle("cursor-crosshair", state.tool !== "text");
    }
    const commit = (op) => { state.ops.push(op); state.undone = []; render(); };
    const undo = () => { if (state.ops.length) { state.undone.push(state.ops.pop()); render(); } };
    const redo = () => { if (state.undone.length) { state.ops.push(state.undone.pop()); render(); } };
    const point = (event) => {
      const rect = stage.getBoundingClientRect();
      return [(event.clientX - rect.left) / scale, (event.clientY - rect.top) / scale];
    };

    stage.addEventListener("pointerdown", async (event) => {
      const [x, y] = point(event);
      if (state.tool === "text") {
        const text = await promptDialog("Add text", { label: "Text", okLabel: "Add" });
        if (text && text.trim()) commit({ type: "text", x, y, text: text.trim().slice(0, 200), color: state.color, size: Math.round((14 + state.width * 3) / Math.max(scale, 0.25)), width: state.width });
        return;
      }
      stage.setPointerCapture(event.pointerId);
      const width = state.width / Math.max(scale, 0.25); // the same visual width whatever the zoom
      state.draft = state.tool === "pen" ? { type: "pen", points: [[x, y]], color: state.color, width }
        : { type: state.tool, x0: x, y0: y, x1: x, y1: y, color: state.color, width };
    });
    stage.addEventListener("pointermove", (event) => {
      if (!state.draft) return;
      const [x, y] = point(event);
      if (state.draft.type === "pen") state.draft.points.push([x, y]);
      else Object.assign(state.draft, { x1: x, y1: y });
      render();
    });
    stage.addEventListener("pointerup", () => {
      const op = state.draft;
      state.draft = null;
      if (!op) return;
      const tiny = op.type === "pen" ? op.points.length < 2 : Math.abs(op.x1 - op.x0) < 3 && Math.abs(op.y1 - op.y0) < 3;
      if (tiny) render();
      else commit(op);
    });

    function close(value) {
      if (done) return;
      done = true;
      document.removeEventListener("keydown", onKey, true);
      window.removeEventListener("resize", fit);
      root.remove();
      prevFocus?.focus?.();
      resolve(value);
    }
    const use = () => close(toDataUrl(flatten(base, state.ops), { maxSize, type, quality }));
    // Copy / download stay on this device (no upload): the flattened picture, pixelated areas already destroyed.
    const pngBlob = () => new Promise((ok, fail) => flatten(base, state.ops).toBlob((b) => (b ? ok(b) : fail(new Error("could not encode the picture"))), "image/png"));
    async function copy() {
      try {
        if (!navigator.clipboard?.write || !window.ClipboardItem || !window.isSecureContext) throw new Error("copying pictures needs HTTPS or localhost - use Download");
        await navigator.clipboard.write([new window.ClipboardItem({ "image/png": await pngBlob() })]);
        toast("Copied to the clipboard.", { level: "success", timeout: 1800 });
      } catch (err) {
        toast(err?.message || String(err), { level: "warn", title: "Copy" });
      }
    }
    function download() {
      const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
      const link = el("a", { href: flatten(base, state.ops).toDataURL("image/png"), download: `screenshot-${stamp}.png`, class: "hidden" });
      document.body.append(link);
      link.click();
      link.remove();
    }
    async function cancel() {
      if (state.ops.length && !(await confirmDialog("Discard this picture?", "Your annotations will be lost.", { danger: true, okLabel: "Discard" }))) return;
      close(null);
    }
    function onKey(event) {
      if (document.querySelector(".dialog-backdrop")) return; // a text prompt / confirm dialog has the keyboard
      const mod = event.ctrlKey || event.metaKey;
      const key = event.key.toLowerCase();
      let handled = true;
      if (event.key === "Escape") cancel();
      else if (event.key === "Enter" && !(event.target instanceof HTMLButtonElement)) use();
      else if (mod && key === "z" && !event.shiftKey) undo();
      else if (mod && (key === "y" || (key === "z" && event.shiftKey))) redo();
      else if (mod && key === "c" && !window.getSelection()?.toString()) copy();
      else if (!mod && !event.altKey && TOOLS.some((t) => t.key === key)) {
        state.tool = TOOLS.find((t) => t.key === key).id;
        refreshBar();
      } else handled = false;
      if (handled) {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    }
    toolButtons.forEach((b) => b.addEventListener("click", () => { state.tool = b.dataset.tool; refreshBar(); }));
    colorButtons.forEach((b, i) => b.addEventListener("click", () => { state.color = COLORS[i]; refreshBar(); }));
    widthButtons.forEach((b, i) => b.addEventListener("click", () => { state.width = WIDTHS[i]; refreshBar(); }));
    undoBtn.addEventListener("click", undo);
    redoBtn.addEventListener("click", redo);
    useBtn.addEventListener("click", use);
    cancelBtn.addEventListener("click", cancel);
    copyBtn.addEventListener("click", copy);
    downloadBtn.addEventListener("click", download);
    document.addEventListener("keydown", onKey, true);
    window.addEventListener("resize", fit);
    refreshBar();
    requestAnimationFrame(fit);
    root.focus();
  });
}
