/*! Elvin Ace - charts/files.js: pick workspace files (paginated + search) or upload new ones (virus-scanned on the
    server) for the insights tools: spreadsheets, chart images, drawings, receipts. */
import { api, qs } from "../core/api.js";
import { debounce, dialog, el, fmtBytes, timeAgo, toast } from "../core/ui.js";

const ACCEPT = {
  sheet: ".xlsx,.xlsm,.csv,.tsv",
  image: ".png,.jpg,.jpeg,.webp,.bmp,.gif,.pdf",
  drawing: ".png,.jpg,.jpeg,.webp,.bmp,.gif,.pdf",
  receipt: ".png,.jpg,.jpeg,.webp,.bmp,.gif,.pdf",
};

export async function uploadFile(file, purpose) {
  const form = new FormData();
  form.append("file", file);
  form.append("purpose", purpose);
  return api.post("/api/data/upload", form);
}

/**
 * pickFiles({ purpose, title, multiple, max }) -> Promise<[{id, name, ...}] | null>
 * Shows the workspace files that fit the purpose with search + "load more", and an upload button.
 */
export function pickFiles({ purpose = "sheet", title = "Choose a file", multiple = false, max = 30, hint = "" } = {}) {
  const selected = new Map();
  let offset = 0;
  let next = 0;
  let query = "";
  const list = el("div", { class: "space-y-1.5 max-h-[46vh] overflow-y-auto pr-1", role: "listbox", "aria-multiselectable": multiple ? "true" : "false" });
  const more = el("button", { title: "Show more files", class: "btn btn-sm w-full hidden", type: "button", text: "Load more" });
  const search = el("input", { title: "Find a file by name", class: "input", type: "search", placeholder: "Search files…", "aria-label": "Search files" });
  const input = el("input", { title: "Choose a file from this device", class: "hidden", type: "file", accept: ACCEPT[purpose] || "", multiple: multiple ? true : undefined });
  const uploadBtn = el("button", { title: "Upload from this device. Files are virus-scanned first", class: "btn btn-sm", type: "button", text: multiple ? "Upload files" : "Upload a file" });
  const count = el("span", { class: "text-xs text-ink-faint" });
  let confirmRef = null;

  function row(f) {
    const box = el("input", { title: "Choose this file", type: multiple ? "checkbox" : "radio", name: "pick-file", class: "size-4 accent-brand-500" });
    box.checked = selected.has(f.id);
    const node = el("label", { class: "flex items-center gap-3 rounded-xl border border-line bg-surface-0/50 px-3 py-2 cursor-pointer hover:border-brand-500/40", role: "option" },
      box,
      el("span", { class: "min-w-0 flex-1" },
        el("span", { class: "block text-sm font-medium truncate", text: f.name }),
        el("span", { class: "block text-[11.5px] text-ink-faint truncate", text: `${f.path} · ${fmtBytes(f.size)} · ${timeAgo(f.updated_at)}` })),
      f.scan_status === "clean" ? el("span", { class: "badge badge-ok", text: "scanned" }) : null);
    box.addEventListener("change", () => {
      if (!multiple) selected.clear();
      if (box.checked) {
        if (selected.size >= max) { box.checked = false; toast(`At most ${max} files.`, { level: "warn" }); return; }
        selected.set(f.id, f);
      } else selected.delete(f.id);
      count.textContent = selected.size ? `${selected.size} selected` : "";
      if (confirmRef) confirmRef.disabled = selected.size === 0;
    });
    return node;
  }

  async function load(reset) {
    if (reset) { offset = 0; next = 0; list.replaceChildren(el("div", { class: "skeleton h-12" })); }
    if (next === null) return;
    try {
      const page = await api.get(`/api/data/files${qs({ purpose, q: query, offset: reset ? 0 : next, limit: 20 })}`);
      if (reset) list.replaceChildren();
      for (const f of page.items) list.append(row(f));
      if (!list.childElementCount) list.append(el("p", { class: "empty py-8", text: "No matching files yet - upload one." }));
      offset = reset ? 0 : next;
      next = page.next_offset ?? null;
      more.classList.toggle("hidden", next === null);
    } catch (e) {
      list.replaceChildren(el("div", { class: "alert alert-error", text: `Could not load files: ${e.message}` }));
    }
  }

  more.addEventListener("click", () => load(false));
  search.addEventListener("input", debounce(() => { query = search.value.trim(); load(true); }, 300));
  uploadBtn.addEventListener("click", () => input.click());
  input.addEventListener("change", async () => {
    const files = Array.from(input.files || []);
    if (!files.length) return;
    uploadBtn.disabled = true;
    uploadBtn.textContent = "Uploading…";
    for (const file of files.slice(0, max)) {
      try {
        const f = await uploadFile(file, purpose);
        if (!multiple) selected.clear();
        selected.set(f.id, f);
        toast(`Uploaded ${f.name}`, { level: "success" });
      } catch (e) { toast(`${file.name}: ${e.message}`, { level: "error", timeout: 8000 }); }
    }
    input.value = "";
    uploadBtn.disabled = false;
    uploadBtn.textContent = multiple ? "Upload files" : "Upload a file";
    count.textContent = selected.size ? `${selected.size} selected` : "";
    if (confirmRef) confirmRef.disabled = selected.size === 0;
    load(true);
  });

  const body = el("div", { class: "space-y-3" },
    hint ? el("p", { class: "text-xs text-ink-muted", text: hint }) : null,
    el("div", { class: "flex gap-2" }, search, uploadBtn, input),
    list, more, count,
    el("p", { class: "text-[11px] text-ink-faint", text: "Uploads are virus-scanned and stored in your workspace folder." }));
  load(true);
  const result = dialog({ title, body, wide: true, actions: [{ label: "Cancel", value: null, kind: "ghost" }, { label: multiple ? "Use selected files" : "Use this file", value: "ok", kind: "primary" }] });
  setTimeout(() => {
    confirmRef = Array.from(document.querySelectorAll(".dialog-foot .btn-primary")).pop() || null;
    if (confirmRef) confirmRef.disabled = selected.size === 0;
  }, 40);
  return result.then((v) => (v === "ok" && selected.size ? Array.from(selected.values()) : null));
}
