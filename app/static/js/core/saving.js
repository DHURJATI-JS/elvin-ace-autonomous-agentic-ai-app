/*! Elvin Ace - saving.js: one way to save a setting, the same everywhere.
    const { ok, value, error } = await saving(control, () => api.put(url, body), { saved: "Saved", undo: () => { ... } });
    The answer appears next to the control: "Saving…" with a small spinner (only when it takes longer than a blink), then a
    short "Saved" check, or the error. It floats above the page: nothing moves, nothing reloads. ``undo`` puts the control
    back when the server refused; a second save of the same control replaces the first one's answer. Never throws. */
import { el, svgIcon } from "./ui.js";

export const TIMES = { blink: 120, saved: 1500, error: 9000 };
const CHECK = "m5 12 5 5L20 7";
const WARN = "M12 8v4M12 16h.01M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z";
const states = new WeakMap(); // control -> { turn, chip, timer, box }

/** What the answer is shown next to: a tick box with its text, the whole group of a segmented control, else the control. */
function anchorOf(control) {
  if (control.matches("input[type=checkbox], input[type=radio]")) return control.closest("label") || control;
  if (control.matches("[role=radio], [aria-pressed]")) return control.closest("[role=radiogroup], [role=group]") || control;
  return control;
}

function place(chip, box) {
  const gap = 8;
  const { offsetWidth: w, offsetHeight: h } = chip;
  let x = box.right + gap;
  let y = box.top + (box.height - h) / 2;
  if (x + w > innerWidth - gap) { // no room on the right: below the control's right end, or above it
    x = Math.max(gap, Math.min(box.right, innerWidth - gap) - w);
    y = box.bottom + 6 + h > innerHeight ? box.top - h - 6 : box.bottom + 6;
  }
  chip.style.left = `${Math.round(x)}px`;
  chip.style.top = `${Math.round(Math.max(gap, Math.min(y, innerHeight - h - gap)))}px`;
}

function hide(state) {
  clearTimeout(state.timer);
  state.chip?.remove();
  state.chip = null;
}

function show(state, anchor, kind, text) {
  hide(state);
  if (anchor.isConnected) state.box = anchor.getBoundingClientRect(); // a list may have drawn the control again meanwhile
  const sign = kind === "saving" ? el("span", { class: "spin", "aria-hidden": "true" }) : svgIcon(kind === "saved" ? CHECK : WARN, "size-3.5 shrink-0");
  state.chip = el("div", { class: "save-chip", role: kind === "error" ? "alert" : "status", dataset: { state: kind } }, sign, el("span", { text }));
  document.body.append(state.chip);
  if (state.box) place(state.chip, state.box);
  if (kind !== "saving") state.timer = setTimeout(() => hide(state), kind === "error" ? TIMES.error : TIMES.saved);
}

export async function saving(control, work, { saved = "Saved", anchor = null, undo = null } = {}) {
  const state = states.get(control) || { turn: 0, chip: null, timer: 0, box: null };
  states.set(control, state);
  const turn = ++state.turn;
  const at = anchor || anchorOf(control);
  const isButton = control.matches("button");
  const hadFocus = control === document.activeElement;
  hide(state);
  state.box = at.getBoundingClientRect();
  const late = setTimeout(() => show(state, at, "saving", "Saving…"), TIMES.blink);
  control.setAttribute("aria-busy", "true");
  if (isButton) control.disabled = true;
  let result;
  try { result = { ok: true, value: await (typeof work === "function" ? work() : work) }; } catch (error) { result = { ok: false, error }; }
  clearTimeout(late);
  if (turn !== state.turn) return result; // a newer save of this control is on its way: it answers
  control.removeAttribute("aria-busy");
  if (isButton) {
    control.disabled = false;
    if (hadFocus && document.activeElement === document.body) control.focus({ preventScroll: true });
  }
  if (result.ok) show(state, at, "saved", (typeof saved === "function" ? saved(result.value) : saved) || "Saved");
  else {
    undo?.(result.error);
    show(state, at, "error", result.error?.message || "Not saved");
  }
  return result;
}
