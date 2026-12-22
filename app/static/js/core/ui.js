/*! Elvin Ace - ui.js: dialogs (never alert/confirm), toasts, DOM helpers, formatting. */

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k === "dataset") Object.assign(node.dataset, v);
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

export function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

const ICONS = {
  info: "M12 8h.01M11 12h1v4h1M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z",
  success: "m5 12 5 5L20 7",
  warn: "M12 9v4M12 17h.01M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z",
  error: "M12 8v4M12 16h.01M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z",
  urgent: "M12 9v4M12 17h.01M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z",
};
const TONE = { info: "text-brand-400", success: "text-ok", warn: "text-warn", error: "text-bad", urgent: "text-bad" };

export function svgIcon(path, cls = "size-5") {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.9");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("class", cls);
  const p = document.createElementNS(ns, "path");
  p.setAttribute("d", path);
  svg.append(p);
  return svg;
}

export function toast(message, { level = "info", title = "", timeout = 4500, action = null } = {}) {
  const root = document.getElementById("toasts");
  if (!root) return;
  const node = el("div", { class: "toast", role: level === "error" || level === "urgent" ? "alert" : "status" },
    el("span", { class: `mt-0.5 ${TONE[level] || TONE.info}` }, svgIcon(ICONS[level] || ICONS.info, "size-5")),
    el("div", { class: "min-w-0 flex-1" },
      title ? el("div", { class: "font-medium text-ink", text: title }) : null,
      el("div", { class: "text-ink-muted break-words", text: message }),
      action ? el("button", { title: action.label, class: "mt-1.5 text-brand-400 text-xs font-medium", onclick: () => { action.run(); close(); } }, action.label) : null),
    el("button", { title: "Close this message", class: "text-ink-faint hover:text-ink", "aria-label": "Dismiss", onclick: () => close() }, "✕"));
  function close() {
    node.classList.add("is-leaving");
    setTimeout(() => node.remove(), 300);
  }
  root.append(node);
  if (timeout) setTimeout(close, timeout);
  return close;
}

/**
 * Promise-based dialog matching the UI. Returns the value of the clicked action (or null on Esc/backdrop).
 * dialog({ title, message | body (Node), tone, actions: [{label, value, kind: "primary"|"danger"|"ghost", title, aside}],
 *          input: {label, type, placeholder, value, required}, confirmText: "CONFIRM" })
 * dismissable: "escape" lets only the Esc key close it (a click beside it does not). aside: the button stands on the left.
 * The returned promise also has close(value = null): closes this dialog from code and resolves with value.
 * returnConfirm: true resolves the approving action with {value, confirm} (the typed word) even without an input,
 * so the server can check it itself.
 */
export function dialog({ title = "", message = "", body = null, tone = "info", actions = null, input = null,
  confirmText = null, wide = false, dismissable = true, returnConfirm = false } = {}) {
  let closeThis = () => {};
  const buttons = new Map(); // value -> its button
  const shown = new Promise((resolve) => {
    const root = document.getElementById("dialog-root") || document.body;
    const prevFocus = document.activeElement;
    let field = null;
    let confirmField = null;
    const acts = actions || [{ label: "OK", value: true, kind: "primary" }];
    const backdrop = el("div", { class: "dialog-backdrop" });
    const box = el("div", { class: `dialog ${wide ? "max-w-3xl" : ""}`, role: "dialog", "aria-modal": "true", "aria-label": title || "Dialog" });
    const head = el("div", { class: "dialog-head" },
      el("span", { class: `mt-0.5 ${TONE[tone] || TONE.info}` }, svgIcon(ICONS[tone] || ICONS.info, "size-6")),
      el("div", { class: "min-w-0" }, el("h2", { class: "text-base font-semibold text-ink", text: title })));
    const content = el("div", { class: "dialog-body" });
    if (message) content.append(el("p", { class: "whitespace-pre-line", text: message }));
    if (body) content.append(body);
    if (input) {
      field = el(input.type === "textarea" ? "textarea" : "input", {
        class: "input mt-3", type: input.type && input.type !== "textarea" ? input.type : undefined,
        placeholder: input.placeholder || "", "aria-label": input.label || "value", rows: input.type === "textarea" ? 4 : undefined,
        autocomplete: input.type === "password" ? "current-password" : "off",
      });
      field.value = input.value || "";
      if (input.label) content.append(el("label", { class: "label block mt-3", text: input.label }));
      content.append(field);
    }
    if (confirmText) {
      confirmField = el("input", { title: `Type ${confirmText} to confirm`, class: "input mt-2", placeholder: confirmText, "aria-label": `Type ${confirmText}` });
      content.append(el("p", { class: "mt-3 text-xs", text: `Type ${confirmText} to continue.` }), confirmField);
    }
    const foot = el("div", { class: "dialog-foot" });
    let done = false;
    const finish = (value) => {
      if (done) return;
      done = true;
      document.removeEventListener("keydown", onKey, true);
      backdrop.remove();
      if (prevFocus && prevFocus.focus) prevFocus.focus();
      resolve(value);
    };
    closeThis = (value = null) => finish(value);
    for (const a of acts) {
      const cls = a.kind === "danger" ? "btn btn-danger" : a.kind === "primary" ? "btn btn-primary" : "btn";
      const b = el("button", { class: a.aside ? `${cls} mr-auto` : cls, type: "button", title: a.title || undefined }, a.label);
      buttons.set(a.value, b);
      b.addEventListener("click", () => {
        if (a.value !== false && a.value !== null && a.value !== undefined && a.kind !== "ghost") {
          if (input?.required && field && !field.value.trim()) { field.focus(); field.classList.add("ring-4", "ring-bad/20"); return; }
          if (confirmText && confirmField && confirmField.value.trim().toUpperCase() !== confirmText.toUpperCase()) {
            confirmField.focus(); confirmField.classList.add("ring-4", "ring-bad/20"); return;
          }
        }
        if ((field || (returnConfirm && confirmField)) && a.value === true) {
          finish({ value: field ? field.value : null, confirm: confirmField?.value || "" });
        }
        else finish(a.value);
      });
      foot.append(b);
    }
    box.append(head, content, foot);
    backdrop.append(box);
    if (dismissable === true) backdrop.addEventListener("mousedown", (e) => { if (e.target === backdrop) finish(null); });
    function onKey(e) {
      if (e.key === "Escape" && dismissable) { e.stopPropagation(); finish(null); }
      if (e.key === "Enter" && field && field.tagName === "INPUT") { e.preventDefault(); foot.querySelector(".btn-primary, .btn-danger")?.click(); }
    }
    document.addEventListener("keydown", onKey, true);
    root.append(backdrop);
    setTimeout(() => (field || confirmField || foot.querySelector(".btn-primary, .btn-danger, .btn"))?.focus(), 30);
  });
  shown.close = (value = null) => closeThis(value);
  shown.enable = (value, on) => { const b = buttons.get(value); if (b) b.disabled = !on; }; // e.g. nothing is ticked
  return shown;
}

export async function confirmDialog(title, message, { danger = false, okLabel = "Continue", cancelLabel = "Cancel", confirmText = null } = {}) {
  const r = await dialog({ title, message, tone: danger ? "warn" : "info", confirmText,
    actions: [{ label: cancelLabel, value: false, kind: "ghost" }, { label: okLabel, value: true, kind: danger ? "danger" : "primary" }] });
  return r === true;
}

export async function promptDialog(title, { label = "", value = "", placeholder = "", type = "text", okLabel = "Save", message = "" } = {}) {
  const r = await dialog({ title, message, input: { label, value, placeholder, type, required: true },
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: okLabel, value: true, kind: "primary" }] });
  return r && typeof r === "object" ? r.value : null;
}

export function timeAgo(iso) {
  if (!iso) return "";
  const t = typeof iso === "number" ? iso * 1000 : Date.parse(iso);
  const s = Math.round((Date.now() - t) / 1000);
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  if (s < 7 * 86400) return `${Math.round(s / 86400)} d ago`;
  return new Date(t).toLocaleDateString();
}

export function fmtBytes(n) {
  if (!n) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(u.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
  return `${(n / 1024 ** i).toFixed(i ? 1 : 0)} ${u[i]}`;
}

export function debounce(fn, ms = 250) {
  let t;
  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
}

/** A button at work: disabled, with a spinner - over its own text (same size, nothing moves), or in front of ``label``. */
export function busy(button, on = true, label = null) {
  if (!button) return;
  if (on) {
    button.dataset.label = button.innerHTML;
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    if (label) button.replaceChildren(el("span", { class: "spin", "aria-hidden": "true" }), label);
    else button.classList.add("is-busy");
  } else {
    button.disabled = false;
    button.removeAttribute("aria-busy");
    button.classList.remove("is-busy");
    if (button.dataset.label) button.innerHTML = button.dataset.label;
  }
}

/** scrollIntoView({ behavior: smooth() }): jumps instead for people who asked their device for less motion. */
export const smooth = () => (matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth");

/** Text colour that stays readable on a colour picked by the user (project icons): white, or ink on light colours. */
export function inkOn(color) {
  const m = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(color || "");
  if (!m) return "#ffffff";
  const [r, g, b] = m.slice(1).map((h) => { const v = parseInt(h, 16) / 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.3 ? "#14161f" : "#ffffff";
}

/** Disclaimer helper: a short muted notice element for feature pages. */
/** A project's colour behind its letter, a little darker: the default violet had 4.3:1 under white, now 5:1. */
export function badgeColor(color) {
  return `color-mix(in srgb, ${/^#[0-9a-f]{6}$/i.test(color || "") ? color : "#7c5cff"} 90%, black)`;
}

export function disclaimer(text) {
  return el("p", { class: "text-[11.5px] text-ink-faint leading-snug", text });
}
