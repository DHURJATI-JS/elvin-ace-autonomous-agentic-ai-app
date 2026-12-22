/*! Elvin Ace - boot.js: loaded on every page. Starts the realtime connection, the shell and the terminal,
    and replaces the old data-confirm forms with UI dialogs. Page modules are loaded by their templates. */
import { initShell } from "./shell.js";
import { initTerminal } from "./terminal.js";
import { confirmDialog } from "./ui.js";
import "../palette.js"; // Ctrl+K command palette, "?" shortcuts, g+letter navigation, settings sync
import "./tooltips.js"; // styled tooltips for every [title] element (hover / keyboard focus, never touch)

initShell();
initTerminal();

// <form data-confirm="Question?"> asks with a UI dialog (never window.confirm), then submits once.
document.addEventListener("submit", async (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  if (event.defaultPrevented) return; // handled by page JS (AJAX): never disable its buttons
  if (form.dataset.confirm && form.dataset.confirmed !== "1") {
    event.preventDefault();
    const ok = await confirmDialog(form.dataset.confirmTitle || "Are you sure?", form.dataset.confirm, { danger: true, okLabel: form.dataset.confirmOk || "Yes" });
    if (ok) { form.dataset.confirmed = "1"; form.requestSubmit(); }
    return;
  }
  form.querySelectorAll("button[type=submit], button:not([type])").forEach((b) => { b.disabled = true; });
});
window.addEventListener("pageshow", (e) => {
  if (e.persisted) document.querySelectorAll("form button[disabled]").forEach((b) => { b.disabled = false; });
});
