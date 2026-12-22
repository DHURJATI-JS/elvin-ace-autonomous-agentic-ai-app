/*! Elvin Ace - code-recent.js: "Recent projects" in the sidebar - the 10 most recently used projects (coding
    tasks, versions, runs, edits), with an archive button. Live on every device (Socket.IO sync). */
import { api } from "../core/api.js";
import { $, confirmDialog, debounce, el, svgIcon, toast } from "../core/ui.js";
import { onSync } from "../core/realtime.js";

const box = $("#recent-projects");
const list = $("#recent-projects-list");
const ARCHIVE_ICON = "M4 7h16M5 7v11a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V7M4 4h16v3H4zM10 12h4";

async function archive(p) {
  const ok = await confirmDialog(`Archive ${p.name}?`, "It leaves this list and the Code hub. Nothing is deleted - find it again under Archived on the Code page.", { okLabel: "Archive" });
  if (!ok) return;
  try {
    await api.patch(`/api/projects/${p.id}`, { archived: true });
    toast(`${p.name} archived.`, { level: "success" });
    load();
  } catch (e) { toast(e.message, { level: "error", title: "Not archived" }); }
}

function item(p) {
  const here = location.pathname === p.url || location.pathname.startsWith(`${p.url}/`);
  const dot = el("span", { class: "size-2.5 shrink-0 rounded-full" });
  dot.style.background = /^#[0-9a-f]{6}$/i.test(p.color || "") ? p.color : "#7c5cff";
  const link = el("a", { href: p.url, class: `nav-link pr-8 ${here ? "is-active" : ""}`, title: p.name }, dot,
    el("span", { class: "truncate", text: p.name }),
    p.active ? el("span", { class: "ml-auto size-1.5 shrink-0 rounded-full bg-brand-400 animate-pulse", title: "Elvin is working on it" }) : null);
  const btn = el("button", { type: "button", class: "absolute right-1.5 top-1/2 -translate-y-1/2 grid place-items-center size-6 rounded-md text-ink-faint hover:text-ink hover:bg-surface-2 opacity-0 group-hover:opacity-100 focus:opacity-100 transition", title: `Archive ${p.name}`, "aria-label": `Archive ${p.name}`, onclick: () => archive(p) }, svgIcon(ARCHIVE_ICON, "size-3.5"));
  return el("li", { class: "relative group" }, link, btn);
}

async function load() {
  try {
    const data = await api.get("/api/code/recent-projects");
    const items = data.items || [];
    list.replaceChildren(...items.map(item));
    box.classList.toggle("hidden", !items.length);
  } catch { /* the block is optional: keep what is shown */ }
}

if (box && list) {
  const reload = debounce(load, 1500);
  ["project", "code_task", "code_version", "code_run"].forEach((entity) => onSync(entity, reload));
  load();
}
