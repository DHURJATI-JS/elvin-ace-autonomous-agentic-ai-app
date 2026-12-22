/*! Elvin Ace - browser_tools.js: "Hide element" and focus mode of the built-in browser.
    Hide element: while it is on, a click in the page view does not reach the page but asks the server which element is
    there (POST /api/browser/tabs/{id}/pick); the matches are outlined, "Larger" / "Smaller" move to the box around it,
    and "Hide this" / "Hide similar" save a rule for the site (/api/browser/element-rules) that every tab follows at
    once. Focus mode: one switch plus switches per site (browser settings, "focus"). Both show in the status bar. */
import { api, qs } from "../core/api.js";
import { $, confirmDialog, el, svgIcon, toast } from "../core/ui.js";
import { onSync } from "../core/realtime.js";

const TRASH = "M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13";
const isWeb = (url) => /^https?:\/\//i.test(url || "");
const hostOf = (url) => { try { return new URL(url).hostname.toLowerCase(); } catch { return ""; } };
const covers = (site, host) => host === site || host.endsWith(`.${site}`);
const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

export function pageTools({ activeTab, canInput, call, overlay, overlayRect, setStatus, showPanel }) {
  const view = $("#bv-viewport");
  const card = $("#bv-picker");
  let picking = false;
  let found = null; // the last answer of /pick
  let at = null; // where the user clicked
  let ticket = 0;
  let rules = [];
  let counts = []; // [{site, total, enabled}]
  let focus = null; // {enabled, version, note, sites: [{id, name, hosts, features: [{key, name, help, on}]}]}
  const host = () => { const t = activeTab(); return t && isWeb(t.url) ? hostOf(t.url) : ""; };

  /* ---------------------------------------------------------- picking an element */
  function outline(option, similar = false) {
    overlay.querySelectorAll(".bvt-target").forEach((n) => n.remove());
    for (const box of option?.boxes || []) {
      const r = overlayRect(box);
      const node = el("div", { class: `bvt-target ${similar ? "is-similar" : ""}` });
      Object.assign(node.style, { left: `${r.left}px`, top: `${r.top}px`, width: `${r.width}px`, height: `${r.height}px` });
      overlay.append(node);
    }
  }
  function drawCard(message = "") {
    const option = found && (found.this || found.similar);
    $("#bv-picker-title").textContent = message || (!found ? "Click the part of the page you want to hide"
      : found.element.text ? `“${found.element.text.slice(0, 70)}${found.element.text.length > 70 ? "…" : ""}”` : `A part without text (${found.element.tag})`);
    const detail = $("#bv-picker-detail");
    const big = found && found.covers > 0.6;
    detail.textContent = !found ? (activeTab()?.private ? "A rule made in a private tab is kept, with the name of its site. Esc cancels."
      : "Nothing is hidden until you confirm. Scrolling still works; Esc cancels.")
      : !option ? found.note : big ? "Careful: this covers most of the page." : `${option.selector} · ${plural(option.count, "match", "matches")} on this page`;
    detail.title = option?.selector || "";
    detail.classList.toggle("truncate", Boolean(option && !big)); // a long selector is cut, a sentence never
    detail.classList.toggle("text-warn", Boolean(big));
    const hide = $("#bv-pick-hide");
    hide.classList.toggle("hidden", !found?.this);
    const similar = $("#bv-pick-similar");
    similar.classList.toggle("hidden", !found?.similar);
    similar.textContent = found?.similar ? `Hide similar (${found.similar.count})` : "";
    similar.title = found?.similar ? `Hide all ${found.similar.count} like this one, here and on every page of ${found.site}` : "";
    $("#bv-pick-larger").classList.toggle("hidden", !found);
    $("#bv-pick-larger").disabled = !found?.element.larger;
    $("#bv-pick-smaller").classList.toggle("hidden", !found);
    $("#bv-pick-smaller").disabled = !found?.element.up;
    card.classList.toggle("is-top", Boolean(at && at.y > (activeTab()?.viewport?.height || 800) / 2));
  }
  async function look(up = 0) {
    const t = activeTab();
    if (!t || !at) return;
    const mine = ticket += 1;
    drawCard("Looking at what is there…");
    const res = await call(() => api.post(`/api/browser/tabs/${t.id}/pick`, { x: at.x, y: at.y, up }));
    if (mine !== ticket || !picking) return;
    found = res;
    outline(res && (res.this || res.similar || { boxes: [res.element.box] }), Boolean(res && !res.this && res.similar));
    drawCard();
  }
  function start() {
    const t = activeTab();
    if (!t || !isWeb(t.url)) { toast("Open a web page first - elements are hidden per web site.", { level: "warn" }); return; }
    if (!canInput()) { toast("The AI is driving this tab - press “Take over” first.", { level: "warn" }); return; }
    picking = true;
    found = null;
    at = null;
    view.classList.add("is-picking");
    $("#bv-hide").setAttribute("aria-pressed", "true");
    card.classList.remove("hidden");
    drawCard();
  }
  function stop() {
    picking = false;
    found = null;
    ticket += 1;
    outline(null);
    view.classList.remove("is-picking");
    $("#bv-hide").setAttribute("aria-pressed", "false");
    card.classList.add("hidden");
  }
  /* Every input event of the page view passes here first; true = it must not reach the page. */
  function event(e) {
    if (!picking) return false;
    if (e.kind === "wheel") { if (found) { found = null; ticket += 1; outline(null); drawCard(); } return false; }
    if (e.kind === "key" && e.key === "Escape") stop();
    else if (e.kind === "down" || e.kind === "click") { at = { x: e.x, y: e.y }; look(0); }
    return true;
  }
  async function hide(kind) {
    const t = activeTab();
    const option = found?.[kind];
    if (!t || !option) return;
    const rule = await call(() => api.post("/api/browser/element-rules", { tab: t.id, selector: option.selector, label: found.element.text || "", kind }));
    if (!rule) return;
    stop();
    toast(`${plural(option.count, "element")} hidden on every page of ${rule.site}.`, { level: "success", timeout: 7000, action: { label: "Undo", run: () => remove(rule.id) } });
  }
  async function remove(id) { if (await call(() => api.del(`/api/browser/element-rules/${id}`))) setStatus("The element is back"); }
  async function undo() {
    const mine = rules.filter((r) => covers(r.site, host()));
    const newest = (list) => list.reduce((a, b) => (!a || b.id > a.id ? b : a), null);
    const last = newest(mine) || newest(rules);
    if (!last) return;
    const res = await call(() => api.post(`/api/browser/element-rules/undo${qs({ site: last.site })}`, {}));
    if (res) setStatus(`Back on ${res.removed.site}: ${res.removed.label || res.removed.selector}`);
  }
  $("#bv-hide").addEventListener("click", () => (picking ? stop() : start()));
  $("#bv-hide-start").addEventListener("click", () => start());
  $("#bv-hide-undo").addEventListener("click", undo);
  $("#bv-pick-hide").addEventListener("click", () => hide("this"));
  $("#bv-pick-similar").addEventListener("click", () => hide("similar"));
  $("#bv-pick-cancel").addEventListener("click", stop);
  $("#bv-pick-larger").addEventListener("click", () => look((found?.element.up || 0) + 1));
  $("#bv-pick-smaller").addEventListener("click", () => look(Math.max(0, (found?.element.up || 0) - 1)));
  for (const [id, kind] of [["#bv-pick-hide", "this"], ["#bv-pick-similar", "similar"]]) { // point at a button: see what it would hide
    $(id).addEventListener("pointerenter", () => found?.[kind] && outline(found[kind], kind === "similar"));
    $(id).addEventListener("focus", () => found?.[kind] && outline(found[kind], kind === "similar"));
  }

  /* ---------------------------------------------------------- the rules */
  function toggle(checked, label, onChange) {
    const box = el("input", { type: "checkbox", role: "switch", class: "sr-only", "aria-label": label });
    box.checked = checked;
    box.addEventListener("change", () => onChange(box.checked, box));
    return el("span", { class: "flex shrink-0" }, box, el("span", { class: "bvs-track", "aria-hidden": "true" }));
  }
  function ruleRow(r) {
    const name = r.label || r.selector;
    const drop = el("button", { class: "btn-icon size-7 hover:text-bad", type: "button", title: "Delete this rule: the element shows again", "aria-label": `Delete the rule for ${name}` }, svgIcon(TRASH, "size-3.5"));
    drop.addEventListener("click", async () => {
      if (await confirmDialog("Delete this rule?", `“${name}” shows again on ${r.site}.`, { danger: true, okLabel: "Delete" })) remove(r.id);
    });
    return el("div", { class: "bvt-rule" },
      el("label", { class: "flex min-w-0 flex-1 cursor-pointer items-center gap-2.5", title: `${r.enabled ? "Hidden" : "Shown"} - click to ${r.enabled ? "show it again" : "hide it"}\n${r.selector}` },
        toggle(r.enabled, `Hide ${name}`, async (on, box) => { if (!(await call(() => api.patch(`/api/browser/element-rules/${r.id}`, { enabled: on })))) box.checked = !on; }),
        el("span", { class: `min-w-0 flex-1 ${r.enabled ? "" : "opacity-60"}` },
          el("span", { class: "block truncate text-[13px] text-ink", text: r.label || (r.kind === "similar" ? "Similar elements" : "Element without text") }),
          el("span", { class: "block truncate font-mono text-[11px] text-ink-faint", text: r.selector }))),
      drop);
  }
  function renderRules() {
    const here = host();
    const bySite = new Map();
    for (const r of rules) bySite.set(r.site, [...(bySite.get(r.site) || []), r]);
    const order = [...bySite.keys()].sort((a, b) => covers(b, here) - covers(a, here) || a.localeCompare(b));
    $("#bv-rules").replaceChildren(...(order.length ? order.map((site) => el("section", { class: "bvt-group" },
      el("h3", { class: "flex items-center gap-2 text-[12.5px] font-medium text-ink" }, el("span", { class: "min-w-0 truncate", text: site }),
        covers(site, here) ? el("span", { class: "badge badge-brand px-1.5 py-0 text-[10px]", text: "this site" }) : null),
      bySite.get(site).map(ruleRow))) : [el("div", { class: "empty py-8 text-sm", text: "Nothing is hidden yet." })]));
    $("#bv-hide-undo").disabled = !rules.length;
    const n = counts.filter((c) => covers(c.site, here)).reduce((sum, c) => sum + c.enabled, 0);
    const chip = $("#bv-hidden-chip");
    chip.classList.toggle("hidden", !here || !n);
    $("#bv-hidden-n").textContent = String(n);
    chip.title = `${n === 1 ? "1 rule hides" : `${n} rules hide`} elements on ${here.replace(/^www\./, "")} - click to see or change them`;
  }
  async function loadRules() {
    const all = [];
    for (let offset = 0, i = 0; offset !== null && i < 10; i += 1) {
      const page = await api.get(`/api/browser/element-rules${qs({ limit: 200, offset })}`).catch(() => null);
      if (!page) return;
      all.push(...page.items);
      counts = page.sites;
      offset = page.next_offset ?? null;
    }
    rules = all;
    renderRules();
  }
  onSync("browser_element_rule", loadRules);
  $("#bv-hidden-chip").addEventListener("click", () => showPanel("blocker"));

  /* ---------------------------------------------------------- focus mode */
  const siteHere = () => focus?.sites.find((s) => s.hosts.some((h) => covers(h, host())));
  async function saveFocus(change) {
    const res = await call(() => api.patch("/api/browser/settings", { focus: change }));
    if (res) applyFocus(res.focus);
    else renderFocus();
    return res;
  }
  function applyFocus(state) {
    if (!focus || !state) return;
    focus.enabled = state.enabled;
    for (const s of focus.sites) for (const f of s.features) f.on = Boolean(state.features[f.key]);
    renderFocus();
  }
  function renderFocus() {
    if (!focus) return;
    const site = siteHere();
    const active = site ? site.features.filter((f) => f.on).length : 0;
    const btn = $("#bv-focus");
    btn.setAttribute("aria-pressed", String(focus.enabled));
    btn.title = focus.enabled ? "Focus mode is on: distracting parts of some sites are hidden - click to turn it off (Alt+U)" : "Focus mode: hide feeds, recommendations, Shorts and Reels (Alt+U)";
    const chip = $("#bv-focus-chip");
    chip.classList.toggle("hidden", !focus.enabled);
    $("#bv-focus-n").textContent = active ? String(active) : "";
    $("#bv-focus-n").classList.toggle("hidden", !active);
    chip.title = !site ? "Focus mode is on - it has nothing to hide on this site. Click for the switches" : `Focus mode hides ${plural(active, "thing")} on ${site.name} - click to change that`;
    $("#bv-focus-main").checked = focus.enabled;
    const box = $("#bv-focus-sites");
    const opened = new Set([...box.querySelectorAll("details[open]")].map((d) => d.dataset.site));
    const first = !box.childElementCount;
    const sites = [...focus.sites].sort((a, b) => (b === site) - (a === site));
    box.replaceChildren(...sites.map((s, i) => {
      const node = el("details", { class: "bvt-group", dataset: { site: s.id } },
        el("summary", { class: "flex cursor-pointer items-center gap-2 text-[13px] font-medium text-ink", title: `Show or hide the switches for ${s.name}` }, el("span", { class: "flex-1", text: s.name }),
          s === site ? el("span", { class: "badge badge-brand px-1.5 py-0 text-[10px]", text: "this site" }) : null,
          el("span", { class: "text-[11px] font-normal text-ink-faint", text: `${s.features.filter((f) => f.on).length} of ${s.features.length}` })),
        el("div", { class: `mt-1.5 space-y-0.5 ${focus.enabled ? "" : "opacity-60"}` }, s.features.map((f) => el("label", { class: "bvt-rule cursor-pointer" },
          el("span", { class: "min-w-0 flex-1" }, el("span", { class: "block text-[13px] text-ink", text: f.name }), el("span", { class: "block text-[11px] leading-snug text-ink-faint", text: f.help })),
          toggle(f.on, `Hide ${f.name} on ${s.name}`, (on) => saveFocus({ features: { [f.key]: on } }))))));
      node.open = opened.has(s.id) || (first && (s === site || (!site && i === 0)));
      return node;
    }));
    $("#bv-focus-note").textContent = `${focus.note} Rules version ${focus.version}.`;
  }
  async function toggleFocus(on = !focus?.enabled) {
    if (!focus) return;
    if (await saveFocus({ enabled: on })) setStatus(on ? (siteHere() ? `Focus mode is on: ${siteHere().name} is calmer now` : "Focus mode is on") : "Focus mode is off");
  }
  $("#bv-focus").addEventListener("click", () => toggleFocus());
  $("#bv-focus-more").addEventListener("click", () => showPanel("focus"));
  $("#bv-focus-chip").addEventListener("click", () => showPanel("focus"));
  $("#bv-focus-main").addEventListener("change", (e) => toggleFocus(e.target.checked));
  onSync("browser_settings", ({ data }) => { if (data?.focus) applyFocus(data.focus); });

  /* ---------------------------------------------------------- remembered ways through websites */
  const GOALS = { find: "to find something", open: "to open a page", setting: "to a setting", account: "to your account" };
  const HINTS_SHOWN = 15;
  function hintRow(h, after) {
    const way = (h.path.length ? h.path : Object.values(h.landmarks)).join(" → ");
    const drop = el("button", { class: "btn-icon size-7 hover:text-bad", type: "button", title: "Forget this: next time the AI looks for the way afresh", "aria-label": `Forget the way through ${h.site}` }, svgIcon(TRASH, "size-3.5"));
    drop.addEventListener("click", async () => { if (await call(() => api.del(`/api/browser/site-hints/${h.id}`))) after(); });
    return el("div", { class: "bvt-rule" },
      el("span", { class: "min-w-0 flex-1", title: way },
        el("span", { class: "block truncate text-[13px] text-ink", text: `${h.site} · ${GOALS[h.goal_kind] || "to a page"}` }),
        el("span", { class: "line-clamp-2 block text-[11px] text-ink-faint", text: way })),
      drop);
  }
  async function loadHints(shown = HINTS_SHOWN) {
    const items = (await api.get("/api/browser/site-hints").catch(() => null))?.items;
    if (!items) return;
    const more = el("button", { class: "btn-ghost btn-xs", type: "button", title: "Show more remembered ways" }, `Show more (${items.length - shown})`);
    more.addEventListener("click", () => loadHints(shown + HINTS_SHOWN));
    $("#bv-hints").replaceChildren(...(items.length ? items.slice(0, shown).map((h) => hintRow(h, () => loadHints(shown))) : [el("p", { class: "text-[12px] text-ink-faint", text: "Nothing is remembered yet." })]),
      ...(items.length > shown ? [more] : []));
  }

  async function load() {
    loadRules();
    const settings = await api.get("/api/browser/settings").catch(() => null);
    focus = settings?.focus_catalog || null;
    renderFocus();
  }
  /* The tab or its address changed. */
  function onTab() {
    if (picking) stop();
    renderRules();
    renderFocus();
  }
  return { picking: () => picking, event, start, stop, toggle: () => (picking ? stop() : start()), toggleFocus, onTab, load, loadHints };
}
