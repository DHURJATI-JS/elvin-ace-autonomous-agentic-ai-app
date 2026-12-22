/*! Elvin Ace - chat-export.js: download a chat as Markdown, plain text or JSON (GET /api/chats/{id}/export).
    Used by the Ctrl+K action "Export this chat" (palette.js), the terminal's `export` command (core/terminal.js)
    and the chat page - a button or menu item there only needs:
        import { chooseExport, exportChat } from "../chat-export.js";
        chooseExport(chatId);            // asks Markdown / text / JSON, then downloads
        exportChat(chatId, "md");        // downloads right away
    The file comes from the server (decrypted for you only) and is saved by the browser: nothing else is stored. */
import { api } from "./core/api.js";
import { dialog, el, toast } from "./core/ui.js";

export function chatIdFromPath(path = location.pathname) {
  const m = /^\/chat\/(\d+)\/?$/.exec(path || "");
  return m ? Number(m[1]) : null;
}

function filenameFrom(res, fallback) {
  const m = /filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") || "");
  return m ? m[1] : fallback;
}

/** Download a same-origin URL as a file (errors become an Error with the server's message). */
export async function downloadFile(url, fallbackName = "download") {
  const res = await api.get(url, { raw: true });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try { detail = (await res.json()).detail || detail; } catch { /* not JSON */ }
    throw new Error(typeof detail === "string" ? detail : `HTTP ${res.status}`);
  }
  const href = URL.createObjectURL(await res.blob());
  const name = filenameFrom(res, fallbackName);
  const a = el("a", { href, download: name, class: "hidden" });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(href), 15000);
  return name;
}

export async function exportChat(chatId, fmt = "md") {
  const name = await downloadFile(`/api/chats/${encodeURIComponent(chatId)}/export?format=${encodeURIComponent(fmt)}`,
    `chat-${chatId}.${fmt}`);
  toast(`Saved ${name}`, { level: "success", title: "Chat exported" });
  return name;
}

export async function chooseExport(chatId = chatIdFromPath()) {
  if (!chatId) { toast("Open a chat first - then export it.", { level: "info" }); return null; }
  const fmt = await dialog({
    title: "Export this chat",
    message: "Download the whole conversation. It is decrypted for you only and saved by your browser; pictures and attachments are listed by name.",
    actions: [{ label: "Cancel", value: null, kind: "ghost" }, { label: "JSON", value: "json" }, { label: "Plain text", value: "txt" },
      { label: "Markdown", value: "md", kind: "primary" }],
  });
  if (!fmt) return null;
  try { return await exportChat(chatId, fmt); } catch (e) { toast(e.message, { level: "error", title: "Export failed" }); return null; }
}
