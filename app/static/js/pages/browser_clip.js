/*! Elvin Ace - browser_clip.js: copy and paste between the page in the built-in browser and the user's own clipboard.
    - Right-click, or a long press on a touch screen (it selects the word under the finger), opens a menu: Copy, Cut,
      Paste, Select all, a link's address, the picture itself or its address. Ctrl+C / X / V work as everywhere
      (browser.js relays them through the browser's own copy and paste events).
    - The Clipboard API needs https or localhost. On other devices of the home network copying uses the browser's own
      copy command, and Paste opens a small field: the user pastes there and the text goes on to the page.
    - Text is pasted only when the user asks for it and only into the field they focused in the page. It goes straight
      to that page: never to the AI, never to a log. */
import { api, qs } from "../core/api.js";
import { dialog, el, toast } from "../core/ui.js";
import { on } from "../core/realtime.js";
import { copyText, openMenu } from "../menus.js";

export function pageClipboard({ canvas, activeTab, canInput, input, point, openUrl, focusPage, picking, maxPaste }) {
  const canUse = (what) => window.isSecureContext && typeof navigator.clipboard?.[what] === "function";

  /* ---------------------------------------------------------- paste */
  function paste(text) {
    if (!text) { toast("The clipboard holds no text.", { level: "info", timeout: 2500 }); return; }
    input({ kind: "paste", text: text.slice(0, maxPaste), cut: text.length > maxPaste });
    focusPage();
  }
  on("browser.paste", (r) => {
    if (!r || r.tab !== activeTab()?.id) return;
    if (!r.ok) toast("Click into a text field of the page first, then paste.", { level: "warn" });
    else if (r.cut) toast(`Only the first ${r.chars.toLocaleString()} characters were pasted.`, { level: "warn", title: "Long text" });
  });
  async function pasteFromClipboard() {
    let hint = "Press and hold the field below (or press Ctrl+V) to paste. Over http:// only you can read your clipboard, not the app.";
    if (canUse("readText")) {
      try { paste(await navigator.clipboard.readText()); return; } catch {
        hint = "Your browser did not allow reading the clipboard. Allow it for this site (the icon beside the address), or paste into the field below.";
      }
    }
    const field = el("textarea", { class: "input mt-3", rows: 3, placeholder: "Paste here", "aria-label": "Paste here", autocomplete: "off", spellcheck: "false" });
    const asked = dialog({ title: "Paste into the page", body: el("div", {}, el("p", { text: hint }), field), actions: [{ label: "Cancel", value: false, kind: "ghost" }] });
    const take = (text) => { field.value = ""; asked.close(true); paste(text); };
    field.addEventListener("paste", (e) => { const text = e.clipboardData?.getData("text"); if (text) { e.preventDefault(); take(text); } });
    field.addEventListener("input", (e) => { if (/paste|insertText|insertReplacement/i.test(e.inputType || "insertText") && field.value.length > 1) take(field.value); }); // a keyboard's clipboard strip
    setTimeout(() => field.focus(), 60);
  }

  /* ---------------------------------------------------------- copy */
  async function copyPicture(at, address) {
    const url = `/api/browser/tabs/${activeTab()?.id}/image${qs({ x: Math.round(at.x), y: Math.round(at.y) })}`;
    if (canUse("write") && window.ClipboardItem) {
      try {
        const png = fetch(url, { credentials: "same-origin" }).then((r) => { if (!r.ok) throw new Error("no picture"); return r.blob(); });
        await navigator.clipboard.write([new window.ClipboardItem({ "image/png": png })]);
        toast("Picture copied.", { level: "success", timeout: 1800 });
        return;
      } catch { /* not a picture the clipboard takes, or not allowed: its address instead */ }
    }
    if (!/^https?:/i.test(address)) { toast("This picture can't be copied here.", { level: "warn" }); return; }
    if (await copyText(address, "The picture's address", { quiet: true })) {
      toast(window.isSecureContext ? "This picture can't be copied itself, so its address was copied." : "The picture's address was copied. Copying the picture itself needs https:// or localhost.", { level: "info" });
    }
  }
  async function selectAll(touch) {
    input({ kind: "key", key: "Control+a" });
    if (!touch) return;
    await new Promise((r) => { setTimeout(r, 350); });
    const info = await look({ x: 1, y: 1 }, false);
    if (info?.text) toast("Everything on the page is selected.", { level: "info", timeout: 8000, action: { label: "Copy", run: () => copyText(info.text) } });
  }

  /* ---------------------------------------------------------- the menu */
  const look = (at, word) => api.post(`/api/browser/tabs/${activeTab()?.id}/clip`, { x: Math.max(0, at.x), y: Math.max(0, at.y), word }).catch((e) => { toast(e.message, { level: "error", title: "Browser" }); return null; });
  canvas.addEventListener("contextmenu", async (e) => {
    e.preventDefault();
    const t = activeTab();
    if (!t || picking()) return;
    const touch = !!e.elvinTouch || COARSE.matches;
    const at = point(e);
    const where = [e.clientX, e.clientY];
    if (!canInput()) { toast("The AI is driving this tab - press “Take over” to use it yourself.", { level: "warn" }); return; }
    const info = await look(at, touch);
    if (!info || activeTab()?.id !== t.id) return;
    const field = info.editable;
    const why = "Click into a text field of the page first";
    openMenu([
      info.text ? { label: "Copy", icon: "copy", hint: "Ctrl+C", action: () => copyText(info.text) } : null,
      info.text && field ? { label: "Cut", icon: "cut", hint: "Ctrl+X", action: async () => { if (await copyText(info.text)) input({ kind: "key", key: "Delete" }); } } : null,
      { label: "Paste", icon: "paste", hint: "Ctrl+V", disabled: !field, reason: field ? "" : why, action: pasteFromClipboard },
      { label: "Select all", icon: "select", hint: "Ctrl+A", action: () => selectAll(touch) },
      info.link ? "-" : null,
      info.link ? { label: "Copy link address", icon: "link", action: () => copyText(info.link, "Link address") } : null,
      /^https?:/i.test(info.link) ? { label: "Open link in a new tab", icon: "open", action: () => openUrl(info.link) } : null,
      info.has_image ? "-" : null,
      info.has_image ? { label: "Copy picture", icon: "image", action: () => copyPicture(at, info.image) } : null,
      /^https?:/i.test(info.image) ? { label: "Copy picture address", icon: "link", action: () => copyText(info.image, "Picture address") } : null,
    ], where[0], where[1], { trigger: canvas, title: info.text ? `“${info.text.replace(/\s+/g, " ").slice(0, 40)}${info.text.length > 40 ? "…" : ""}”` : "", touch });
  });
  return { paste, pasteFromClipboard };
}
const COARSE = window.matchMedia("(pointer: coarse)");
