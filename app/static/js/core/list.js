/*! Elvin Ace - list.js: AJAX pagination ("load more" + infinite scroll) that stays live across devices.
    const list = liveList({ container, url: "/api/notes", render: (item) => Node, entity: "note", params: {} });
    Server endpoints answer { items, next_offset } (app/core/guards.py:page). ``empty`` may be a function of the
    current params ("Nothing unread" for a filter). */
import { api, qs } from "./api.js";
import { el } from "./ui.js";
import { onSync } from "./realtime.js";

export function liveList({ container, url, render, entity = null, params = {}, limit = 30, empty = "Nothing here yet.",
  onLoaded = null, key = (item) => item.id }) {
  let offset = 0;
  let next = 0;
  let loading = false;
  let run = 0; // a newer reload (another filter, a live update) overtakes the request that is still on its way
  let current = { ...params };
  const items = new Map();
  const listEl = el("div", { class: "contents" });
  // Both are below the rows and never a scroll anchor: otherwise the browser kept them in view when rows came in above
  // them - the list jumped past the new rows and, with the marker still visible, never loaded another page.
  const more = el("button", { title: "Show more items", class: "btn btn-sm mx-auto my-3 hidden [overflow-anchor:none]", type: "button" }, "Load more");
  const sentinel = el("div", { class: "h-1 [overflow-anchor:none]" });
  const emptyEl = el("div", { class: "empty hidden" });
  container.replaceChildren(listEl, emptyEl, more, sentinel);

  /* live = a refresh of what is shown (sync event, reload()): the rows stay until the new ones are here - no flash of
     placeholders, no jump to the top - and as many rows as were loaded come back. */
  async function load(reset = false, live = false) {
    if (!reset && (loading || next === null)) return;
    const mine = ++run;
    const keep = live && items.size > 0;
    loading = true;
    if (reset && !keep) { offset = 0; next = 0; items.clear(); listEl.replaceChildren(...skeletons()); }
    try {
      const page = await api.get(url + qs({ ...current, offset: reset ? 0 : next, limit: keep ? Math.min(100, Math.max(limit, items.size)) : limit }));
      if (mine !== run) return;
      const known = new Set(keep ? items.keys() : []);
      if (reset) { items.clear(); listEl.replaceChildren(); }
      for (const item of page.items || []) {
        const node = render(item);
        if (!node) continue;
        const k = String(key(item));
        node.dataset.key = k;
        if (known.has(k)) node.style.animation = "none"; // a refresh: only rows that are really new slide in
        items.get(k)?.node.remove(); // rows moved meanwhile (a new one came in on top): never the same row twice
        items.set(k, { item, node });
        listEl.append(node);
      }
      offset = reset ? 0 : next;
      next = page.next_offset ?? null;
      more.classList.toggle("hidden", next === null);
      emptyEl.textContent = typeof empty === "function" ? empty(current) : empty;
      emptyEl.classList.toggle("hidden", items.size > 0);
      onLoaded?.(page, items);
      if (next !== null) { io.unobserve(sentinel); io.observe(sentinel); } // still in view (short rows, a tall screen): go on
    } catch (e) {
      if (reset && !keep && mine === run) listEl.replaceChildren(el("div", { class: "alert alert-error m-3", text: `Could not load: ${e.message}` }));
    } finally {
      if (mine === run) loading = false;
    }
  }

  function skeletons() {
    return [1, 2, 3].map(() => el("div", { class: "skeleton h-12 m-2" }));
  }

  more.addEventListener("click", () => load(false));
  const io = new IntersectionObserver((entries) => {
    if (entries.some((e) => e.isIntersecting) && next !== null && items.size) load(false);
  }, { root: null, rootMargin: "200px" });
  io.observe(sentinel);

  let pending = null;
  const unsub = entity ? onSync(entity, () => { clearTimeout(pending); pending = setTimeout(() => load(true, true), 250); }) : () => {};
  load(true);
  return {
    reload: () => load(true, true),
    setParams: (p) => { current = { ...params, ...p }; return load(true); },
    items,
    destroy: () => { io.disconnect(); unsub(); },
  };
}
