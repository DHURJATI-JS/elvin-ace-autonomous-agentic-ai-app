/*! Elvin Ace - planner pages: /planner (new trip / day / study / business plans + live list), /planner/<id>
    (visual plan: timeline cards, budget chart, checklist, places, sources - editable, exportable) and /estimator
    (drawing -> clarifying questions -> low/likely/high cost with sources; receipts -> spreadsheet). */
import { api } from "../core/api.js";
import { $, confirmDialog, debounce, dialog, el, timeAgo, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { onSync } from "../core/realtime.js";
import { setMarkdown } from "../core/md.js";
import { toggleTerminal } from "../core/terminal.js";
import { fmt, renderSpec } from "../charts/render.js";
import { aiBusy, progressLine, watchJob } from "../charts/jobs.js";
import { pickFiles } from "../charts/files.js";
import { saving } from "../core/saving.js";

const KIND = { trip: "Trip", day: "Day plan", study: "Study plan", business: "Business plan", estimate: "Estimate" };
const CATEGORY = { sight: "Sight", food: "Food", transport: "Transport", lodging: "Stay", activity: "Activity", shopping: "Shopping", other: "Other" };
const money = (v, cur) => (v === null || v === undefined ? "–" : fmt(v, { format: "currency", currency: cur || "USD", decimals: v >= 100 ? 0 : 2 }));

function safeLink(url, text, cls = "text-brand-400 underline underline-offset-2") {
  if (!/^https?:\/\//i.test(url || "")) return el("span", { text });
  return el("a", { href: url, target: "_blank", rel: "noopener noreferrer nofollow", class: cls, text });
}

function runJob({ jobId, statusRoot, button, label, onSuccess }) {
  const line = progressLine();
  statusRoot.replaceChildren(line.root);
  line.set(0.04, label);
  watchJob(jobId, {
    onProgress: (p, m) => line.set(p, m),
    onStep: (m) => line.set(undefined, m),
    onDone: (e) => {
      if (button) aiBusy(button, false);
      if (e.status !== "succeeded") {
        statusRoot.replaceChildren(el("div", { class: "alert alert-error", text: e.error || "The job failed - nothing was saved." }));
        return;
      }
      statusRoot.replaceChildren();
      onSuccess?.(e.result || {});
    },
  });
}

/* =============================================================== /planner (list + forms) */
function planCard(p) {
  let detail = KIND[p.kind] || p.kind;
  if (p.kind === "trip") detail = `${p.days} day${p.days === 1 ? "" : "s"} · ${p.destination || ""}${p.budget_total ? ` · ${money(p.budget_total, p.currency)}` : ""}`;
  return el("a", { href: p.url, class: "card card-hover p-4 flex flex-col gap-2 animate-rise" },
    el("div", { class: "flex items-center gap-2" }, el("span", { class: "badge badge-brand", text: KIND[p.kind] || p.kind }),
      el("span", { class: "ml-auto text-[11px] text-ink-faint", text: timeAgo(p.updated_at) })),
    el("h3", { class: "font-medium leading-snug line-clamp-2", text: p.title }),
    p.summary ? el("p", { class: "text-sm text-ink-muted line-clamp-3", text: p.summary.replace(/[*_`#]{1,3}/g, "") }) : null, // Markdown marks: the card shows plain text
    el("div", { class: "mt-auto text-[11.5px] text-ink-faint truncate", text: detail }));
}

function initPlannerList() {
  const list = liveList({ container: $("#plan-list"), url: "/api/plans", render: planCard, entity: "plan", limit: 24,
    empty: "No plans yet - plan a trip above." });
  const params = { kind: "", q: "" };
  $("#plan-kind").addEventListener("change", (e) => { params.kind = e.target.value; list.setParams(params); });
  $("#plan-search").addEventListener("input", debounce((e) => { params.q = e.target.value.trim(); list.setParams(params); }, 300));
  const status = $("#planner-status");
  const done = (r) => status.replaceChildren(el("div", { class: "alert alert-success flex items-center gap-3" },
    el("span", { class: "flex-1", text: `Ready: ${r.title}${r.missing_days?.length ? ` (open days: ${r.missing_days.join(", ")})` : ""}` }),
    el("a", { title: "Open the finished plan", class: "btn btn-primary btn-sm", href: r.url, text: "Open plan" })));

  $("#trip-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    e.stopPropagation();
    const f = new FormData(e.currentTarget);
    const body = {
      destination: String(f.get("destination") || "").trim(), days: Number(f.get("days") || 3),
      travelers: Number(f.get("travelers") || 1), currency: String(f.get("currency") || "USD").trim().toUpperCase(),
      interests: String(f.get("interests") || "").split(",").map((s) => s.trim()).filter(Boolean).slice(0, 10),
      pace: String(f.get("pace") || "balanced"), notes: String(f.get("notes") || "").trim(),
    };
    if (f.get("start_date")) body.start_date = String(f.get("start_date"));
    if (f.get("budget")) body.budget = Number(f.get("budget"));
    const btn = $("#trip-run");
    aiBusy(btn, true, "Planning…");
    try {
      const { job_id } = await api.post("/api/plans/trip", body);
      toggleTerminal(true);
      runJob({ jobId: job_id, statusRoot: status, button: btn, label: `Planning ${body.days} days in ${body.destination}…`, onSuccess: done });
    } catch (err) { aiBusy(btn, false); toast(err.message, { level: "error", timeout: 7000 }); }
  });

  $("#generic-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    e.stopPropagation();
    const f = new FormData(e.currentTarget);
    const body = { kind: String(f.get("kind")), brief: String(f.get("brief") || "").trim() };
    if (f.get("days")) body.days = Number(f.get("days"));
    const btn = $("#generic-run");
    aiBusy(btn, true, "Planning…");
    try {
      const { job_id } = await api.post("/api/plans/generic", body);
      toggleTerminal(true);
      runJob({ jobId: job_id, statusRoot: status, button: btn, label: `Making a ${KIND[body.kind].toLowerCase()}…`, onSuccess: done });
    } catch (err) { aiBusy(btn, false); toast(err.message, { level: "error", timeout: 7000 }); }
  });
}

/* =============================================================== /planner/<id> (view + edit) */
function input(obj, key, { type = "text", cls = "", placeholder = "", rows = 0, number = false } = {}) {
  const node = rows ? el("textarea", { class: `input ${cls}`, rows, placeholder }) : el("input", { class: `input h-8 text-sm ${cls}`, type, placeholder });
  node.value = obj[key] === null || obj[key] === undefined ? "" : String(obj[key]);
  node.addEventListener("input", () => {
    if (number) { const v = node.value.trim(); obj[key] = v === "" ? null : Number(v); }
    else obj[key] = node.value;
  });
  return node;
}

function linesInput(obj, key, placeholder) {
  const node = el("textarea", { title: "One entry per line", class: "input text-sm", rows: 4, placeholder });
  node.value = (obj[key] || []).join("\n");
  node.addEventListener("input", () => { obj[key] = node.value.split("\n").map((s) => s.trim()).filter(Boolean); });
  return node;
}

function initPlanView(root) {
  const planId = Number(root.dataset.planId);
  let data = null;
  let draft = null;
  let editing = false;
  let charts = null;
  const savePacking = debounce(async (key, items) => {
    try { await api.patch(`/api/plans/${planId}`, { plan: { [key]: items } }); } catch (e) { toast(e.message, { level: "error" }); }
  }, 450);

  async function load() {
    try { data = await api.get(`/api/plans/${planId}`); }
    catch (e) { $("#plan-timeline").replaceChildren(el("div", { class: "alert alert-error", text: e.message })); return; }
    render();
  }

  const P = () => (editing ? draft : data.plan);

  function renderHeader() {
    const p = P();
    $("#plan-kind-badge").textContent = KIND[data.kind] || data.kind;
    $("#plan-meta").textContent = `Updated ${timeAgo(data.updated_at)}${p.provider ? ` · ${p.provider}` : ""}`;
    const titleBox = $("#plan-title");
    if (editing) titleBox.replaceChildren(input(draft, "title", { cls: "text-lg font-semibold h-10" }));
    else { titleBox.textContent = data.title; document.title = `${data.title} · Elvin Ace`; }
    ["#plan-save", "#plan-cancel", "#plan-edit-banner"].forEach((s) => $(s).classList.toggle("hidden", !editing));
    $("#plan-edit").classList.toggle("hidden", editing);
  }

  function renderTiles() {
    const p = P();
    const cur = p.currency || "USD";
    const tile = (label, value, extra) => el("div", { class: "rounded-xl border border-line bg-surface-1/80 px-3 py-2 min-w-0" },
      el("div", { class: "text-[11px] text-ink-faint", text: label }), el("div", { class: "text-[15px] font-semibold truncate", text: value }), extra || null);
    const tiles = [];
    if (data.kind === "trip") {
      const days = p.days || [];
      const inp = p.inputs || {};
      tiles.push(tile("Destination", inp.destination || "–"));
      tiles.push(tile("Days", String(days.length) + (days[0]?.date ? ` · from ${days[0].date}` : "")));
      tiles.push(tile("Travellers", String(inp.travelers || 1)));
      tiles.push(tile("Estimated total", money(p.budget_total, cur), p.over_budget ? el("span", { class: "badge badge-warn mt-1", text: `over your ${money(p.user_budget, cur)}` }) : null));
    } else {
      tiles.push(tile("Kind", KIND[data.kind] || data.kind));
      tiles.push(tile("Sections", String((p.sections || []).length)));
      tiles.push(tile("Checklist", `${(p.checklist || []).filter((c) => c.done).length}/${(p.checklist || []).length} done`));
      tiles.push(tile("Budget", p.budget?.length ? money(p.budget_total, cur) : "–"));
    }
    $("#plan-tiles").replaceChildren(...tiles);
  }

  function renderSummary() {
    const box = $("#plan-summary");
    const p = P();
    if (editing) box.replaceChildren(el("label", { class: "label", text: "Summary" }), input(draft, "summary", { rows: 4 }));
    else { box.replaceChildren(el("div", { class: "prose-chat" })); setMarkdown(box.firstChild, p.summary || "_No summary._"); }
  }

  function itemRow(item, list, idx, cur, rerender) {
    if (editing) {
      const remove = el("button", { title: "Remove this entry from the plan", class: "btn-ghost btn-xs text-bad", type: "button", text: "Remove" });
      remove.addEventListener("click", () => { list.splice(idx, 1); rerender(); });
      return el("div", { class: "rounded-xl border border-line p-2.5 space-y-1.5 bg-surface-0/40" },
        el("div", { class: "grid gap-1.5 grid-cols-[90px_minmax(0,1fr)_110px]" },
          input(item, "time", { placeholder: "09:00" }), input(item, "title", { placeholder: "What" }), input(item, "cost", { type: "number", placeholder: `Cost ${cur}`, number: true })),
        el("div", { class: "grid gap-1.5 grid-cols-[minmax(0,1fr)_auto]" }, input(item, "location", { placeholder: "Where" }), remove),
        input(item, "description", { rows: 2, placeholder: "Details" }));
    }
    const link = item.link ? safeLink(item.link, item.source ? `source [${item.source}]` : "look up", "text-[11.5px] text-brand-400 underline underline-offset-2") : null;
    return el("li", { class: "relative pl-5" },
      el("span", { class: "absolute left-0 top-2 size-2 rounded-full bg-brand-500", "aria-hidden": "true" }),
      el("div", { class: "flex flex-wrap items-baseline gap-x-2 gap-y-0.5" },
        item.time ? el("span", { class: "font-mono text-xs text-ink-faint", text: item.time }) : null,
        el("span", { class: "font-medium", text: item.title }),
        item.category ? el("span", { class: "badge", text: CATEGORY[item.category] || item.category }) : null,
        item.duration ? el("span", { class: "text-xs text-ink-faint", text: item.duration }) : null,
        item.cost ? el("span", { class: "ml-auto text-xs tabular-nums text-ink-muted", text: money(item.cost, cur) }) : null),
      item.location ? el("div", { class: "text-xs text-ink-muted", text: item.location }) : null,
      item.description ? el("p", { class: "text-sm text-ink-muted mt-0.5", text: item.description }) : null,
      link);
  }

  function renderTimeline() {
    const p = P();
    const cur = p.currency || "USD";
    const box = $("#plan-timeline");
    const groups = data.kind === "trip" ? (p.days || []) : (p.sections || []);
    const rerender = () => renderTimeline();
    box.replaceChildren(...groups.map((g, gi) => {
      const items = g.items || (g.items = []);
      const head = data.kind === "trip"
        ? el("div", { class: "flex flex-wrap items-baseline gap-2" },
          el("span", { class: "text-xs font-semibold uppercase tracking-wider text-brand-400", text: `Day ${g.day ?? gi + 1}` }),
          g.date ? el("span", { class: "text-xs text-ink-faint", text: `${g.weekday || ""} ${g.date}` }) : null,
          editing ? input(g, "theme", { cls: "flex-1 min-w-[160px]", placeholder: "Theme of the day" }) : el("h4", { class: "font-semibold", text: g.theme || "" }),
          !editing && g.cost ? el("span", { class: "ml-auto text-xs tabular-nums text-ink-muted", text: money(g.cost, cur) }) : null)
        : el("div", { class: "flex flex-wrap items-baseline gap-2" },
          editing ? input(g, "title", { cls: "flex-1", placeholder: "Section" }) : el("h4", { class: "font-semibold", text: g.title }),
          editing ? input(g, "when", { cls: "w-40", placeholder: "When" }) : (g.when ? el("span", { class: "text-xs text-ink-faint", text: g.when }) : null));
      const body = editing ? el("div", { class: "space-y-2" }, ...items.map((it, i) => itemRow(it, items, i, cur, rerender)))
        : el("ol", { class: "space-y-3 border-l border-line ml-1 pl-3" }, ...items.map((it, i) => itemRow(it, items, i, cur, rerender)));
      const footer = [];
      if (g.note && !editing) footer.push(el("p", { class: "text-xs text-warn", text: g.note }));
      if (editing) {
        const add = el("button", { title: "Add an entry to this day or section", class: "btn-ghost btn-xs", type: "button", text: "+ Add item" });
        add.addEventListener("click", () => { items.push({ time: "", title: "New item", description: "", location: "", cost: null, category: "other" }); rerender(); });
        const removeGroup = el("button", { title: "Remove it with everything in it", class: "btn-ghost btn-xs text-bad", type: "button", text: data.kind === "trip" ? "Remove day" : "Remove section" });
        removeGroup.addEventListener("click", () => {
          groups.splice(gi, 1);
          if (data.kind === "trip") groups.forEach((d, i) => { d.day = i + 1; });
          rerender();
        });
        footer.push(el("div", { class: "flex gap-2" }, add, removeGroup));
      }
      return el("article", { class: "card p-4 space-y-3 animate-rise" }, head, items.length || editing ? body : el("p", { class: "text-sm text-ink-faint", text: "Nothing planned yet." }), ...footer);
    }));
    if (editing) {
      const addGroup = el("button", { title: "Add an empty one at the end", class: "btn btn-sm", type: "button", text: data.kind === "trip" ? "+ Add a day" : "+ Add a section" });
      addGroup.addEventListener("click", () => {
        if (data.kind === "trip") groups.push({ day: groups.length + 1, theme: "", items: [] });
        else groups.push({ title: "New section", when: "", items: [] });
        rerender();
      });
      box.append(addGroup);
    }
  }

  async function renderBudget() {
    const p = P();
    const cur = p.currency || "USD";
    const table = $("#plan-budget-table");
    const budget = p.budget || (p.budget = []);
    if (editing) {
      const rows = budget.map((b, i) => {
        const rm = el("button", { title: "Remove this line from the budget", class: "btn-ghost btn-xs text-bad", type: "button", text: "Remove" });
        rm.addEventListener("click", () => { budget.splice(i, 1); renderBudget(); });
        return el("div", { class: "grid gap-1.5 grid-cols-[minmax(0,1fr)_120px_minmax(0,1fr)_auto]" },
          input(b, "category", { placeholder: "Category" }), input(b, "amount", { type: "number", number: true, placeholder: cur }), input(b, "note", { placeholder: "Note" }), rm);
      });
      const add = el("button", { title: "Add a cost to the budget", class: "btn-ghost btn-xs", type: "button", text: "+ Add budget line" });
      add.addEventListener("click", () => { budget.push({ category: "Other", amount: 0, note: "" }); renderBudget(); });
      table.replaceChildren(el("div", { class: "space-y-1.5" }, ...rows, add));
      return;
    }
    table.replaceChildren(budget.length ? el("table", { class: "w-full text-sm" },
      el("thead", {}, el("tr", { class: "text-left text-ink-muted" }, el("th", { class: "py-1 font-medium", text: "Category" }), el("th", { class: "py-1 font-medium text-right", text: "Amount" }), el("th", { class: "py-1 pl-3 font-medium", text: "Note" }))),
      el("tbody", {}, ...budget.map((b) => el("tr", { class: "border-t border-line" }, el("td", { class: "py-1", text: b.category }), el("td", { class: "py-1 text-right tabular-nums", text: money(b.amount, cur) }), el("td", { class: "py-1 pl-3 text-ink-muted", text: b.note || "" })))),
      el("tfoot", {}, el("tr", { class: "border-t border-line font-semibold" }, el("td", { class: "py-1", text: "Total" }), el("td", { class: "py-1 text-right tabular-nums", text: money(p.budget_total, cur) }), el("td"))))
      : el("p", { class: "text-sm text-ink-faint", text: "No budget." }));
    charts?.destroy();
    charts = null;
    const chartBox = $("#plan-budget-chart");
    chartBox.replaceChildren();
    const link = $("#plan-viz-link");
    if (p.viz_id) {
      link.href = `/charts/${p.viz_id}`;
      link.classList.remove("hidden");
      try { const viz = await api.get(`/api/viz/${p.viz_id}`); charts = renderSpec(chartBox, viz.chart, { height: "h-64" }); } catch { /* chart deleted */ }
    } else link.classList.add("hidden");
  }

  function renderChecklist() {
    const p = P();
    const key = data.kind === "trip" ? "packing" : "checklist";
    $("#checklist-title").textContent = data.kind === "trip" ? "Packing checklist" : "Checklist";
    const items = p[key] || (p[key] = []);
    const box = $("#plan-checklist");
    box.replaceChildren(...items.map((c, i) => {
      const box2 = el("input", { title: "Tick it off", type: "checkbox", class: "size-4 accent-brand-500 mt-0.5" });
      box2.checked = !!c.done;
      box2.addEventListener("change", () => {
        c.done = box2.checked;
        if (!editing) savePacking(key, items);
      });
      if (editing) {
        const rm = el("button", { title: "Remove this line", class: "btn-ghost btn-xs text-bad", type: "button", text: "×", "aria-label": "Remove" });
        rm.addEventListener("click", () => { items.splice(i, 1); renderChecklist(); });
        return el("div", { class: "flex items-center gap-2" }, box2, input(c, "text"), rm);
      }
      return el("label", { class: "flex items-start gap-2 text-sm cursor-pointer" }, box2, el("span", { class: c.done ? "line-through text-ink-faint" : "", text: c.text }));
    }));
    if (!items.length && !editing) box.append(el("p", { class: "text-sm text-ink-faint", text: "Nothing to check." }));
    if (editing) {
      const add = el("button", { title: "Add a line to the list", class: "btn-ghost btn-xs", type: "button", text: "+ Add" });
      add.addEventListener("click", () => { items.push({ text: "", done: false }); renderChecklist(); });
      box.append(add);
    }
  }

  function renderPlaces() {
    const p = P();
    const box = $("#plan-places");
    if (data.kind !== "trip") {
      $("#places-title").textContent = "Milestones";
      const ms = p.milestones || (p.milestones = []);
      box.replaceChildren(...ms.map((m) => editing
        ? el("div", { class: "space-y-1" }, input(m, "title"), el("div", { class: "grid grid-cols-2 gap-1.5" }, input(m, "when", { placeholder: "When" }), input(m, "metric", { placeholder: "Metric" })))
        : el("div", { class: "text-sm" }, el("div", { class: "font-medium", text: m.title }), el("div", { class: "text-xs text-ink-muted", text: [m.when, m.metric].filter(Boolean).join(" · ") }))));
      if (!ms.length) box.append(el("p", { class: "text-sm text-ink-faint", text: "No milestones." }));
      return;
    }
    $("#places-title").textContent = "Places";
    const locs = p.locations || (p.locations = []);
    box.replaceChildren(...locs.map((l, i) => {
      if (editing) {
        const rm = el("button", { title: "Remove this place", class: "btn-ghost btn-xs text-bad", type: "button", text: "×", "aria-label": "Remove" });
        rm.addEventListener("click", () => { locs.splice(i, 1); renderPlaces(); });
        return el("div", { class: "space-y-1" }, el("div", { class: "flex gap-1.5" }, input(l, "name"), rm), input(l, "description", { placeholder: "Why go" }));
      }
      return el("div", { class: "text-sm" }, safeLink(l.link, l.name, "font-medium text-ink hover:text-brand-400 underline-offset-2 hover:underline"),
        l.description ? el("p", { class: "text-xs text-ink-muted", text: l.description }) : null);
    }));
    if (editing) {
      const add = el("button", { title: "Add a place", class: "btn-ghost btn-xs", type: "button", text: "+ Add place" });
      add.addEventListener("click", () => { locs.push({ name: "", description: "" }); renderPlaces(); });
      box.append(add);
    } else if (!locs.length) box.append(el("p", { class: "text-sm text-ink-faint", text: "No places listed." }));
  }

  function renderExtra() {
    const p = P();
    const cur = p.currency || "USD";
    const box = $("#plan-extra");
    const blocks = [];
    const lists = data.kind === "trip" ? [["transport", "Getting around"], ["tips", "Tips"]] : [["risks", "Risks"], ["tips", "Tips"]];
    for (const [key, title] of lists) {
      const values = p[key] || (p[key] = []);
      if (!values.length && !editing) continue;
      blocks.push(el("div", { class: "space-y-1" }, el("h4", { class: "text-sm font-semibold", text: title }),
        editing ? linesInput(p, key, "One per line") : el("ul", { class: "list-disc pl-5 text-sm text-ink-muted space-y-0.5" }, ...values.map((v) => el("li", { text: v })))));
    }
    if (data.kind === "trip" && (p.lodging || []).length && !editing) {
      blocks.push(el("div", { class: "space-y-1" }, el("h4", { class: "text-sm font-semibold", text: "Where to stay" }),
        ...p.lodging.map((l) => {
          const info = [l.area, l.price_per_night ? `~${money(l.price_per_night, cur)}/night` : "", l.note].filter(Boolean).join(" · ");
          return el("div", { class: "text-sm" }, safeLink(l.link, l.name, "font-medium hover:underline"),
            info ? el("span", { class: "text-xs text-ink-muted", text: ` - ${info}` }) : null);
        })));
    }
    box.replaceChildren(...(blocks.length ? blocks : [el("p", { class: "text-sm text-ink-faint", text: "No extra notes." })]));
  }

  function renderSources() {
    const box = $("#plan-sources");
    const sources = data.sources || [];
    box.replaceChildren(...sources.map((s) => el("li", {}, safeLink(s.url, s.title || s.url), s.snippet ? el("p", { class: "text-xs text-ink-faint line-clamp-2", text: s.snippet }) : null)));
    if (!sources.length) box.replaceChildren(el("li", { class: "list-none -ml-5 text-sm text-ink-faint", text: "No web sources (planned from general knowledge)." }));
  }

  function renderNotes() {
    const box = $("#plan-notes");
    if (editing) box.replaceChildren(input(draft, "notes", { rows: 4, placeholder: "Your own notes" }));
    else box.textContent = P().notes || "No notes yet - use Edit to add some.";
  }

  function render() {
    renderHeader(); renderTiles(); renderSummary(); renderTimeline(); renderBudget(); renderChecklist(); renderPlaces(); renderExtra(); renderSources(); renderNotes();
  }

  $("#plan-edit").addEventListener("click", () => { draft = structuredClone(data.plan); draft.title = data.title; editing = true; render(); });
  $("#plan-cancel").addEventListener("click", () => { editing = false; draft = null; render(); });
  $("#plan-save").addEventListener("click", async (e) => {
    if (data.kind === "trip") (draft.days || []).forEach((d, i) => { d.day = i + 1; });
    const { ok, value } = await saving(e.currentTarget, () => api.patch(`/api/plans/${planId}`, { title: draft.title, plan: draft }), { saved: "Saved on every device" });
    if (!ok) return;
    data = value;
    editing = false; draft = null;
    render();
  });
  $("#plan-delete").addEventListener("click", async () => {
    if (!(await confirmDialog("Delete this plan?", "The plan, its budget chart and any questions asked about that chart are deleted on every device.", { danger: true, okLabel: "Delete" }))) return;
    try { await api.del(`/api/plans/${planId}`); location.href = "/planner"; } catch (err) { toast(err.message, { level: "error" }); }
  });
  $("#plan-export").addEventListener("click", async (e) => {
    const mdUrl = `/api/plans/${planId}/markdown`;
    if (root.dataset.office !== "true") {
      const r = await dialog({ title: "Office suite not available", message: "The document editor is not installed on this app yet. Download the plan as Markdown instead?", actions: [{ label: "Cancel", value: null, kind: "ghost" }, { label: "Download Markdown", value: "md", kind: "primary" }] });
      if (r === "md") location.href = mdUrl;
      return;
    }
    const btn = e.currentTarget;
    aiBusy(btn, true, "Exporting…");
    try {
      const { job_id } = await api.post(`/api/plans/${planId}/export`, {});
      watchJob(job_id, {
        onDone: (ev) => {
          aiBusy(btn, false);
          if (ev.status !== "succeeded") { toast(ev.error || "Export failed", { level: "error" }); return; }
          const art = (ev.result.artifacts || [])[0];
          toast("Document created", { level: "success", action: art?.url ? { label: "Open", run: () => { location.href = art.url; } } : null });
        },
      });
    } catch (err) { aiBusy(btn, false); toast(err.message, { level: "error" }); }
  });
  onSync("plan", ({ action, id }) => {
    if (id !== planId) return;
    if (action === "delete") { toast("This plan was deleted on another device.", { level: "warn" }); setTimeout(() => { location.href = "/planner"; }, 1200); }
    else if (!editing) load();
    else toast("This plan changed on another device - saving will replace those changes.", { level: "warn" });
  });
  load();
}

/* =============================================================== /estimator */
function initEstimator(root) {
  const maxReceipts = Number(root.dataset.maxReceipts || 30);
  let drawing = null;
  let receipts = [];
  let shown = null;
  let viewCharts = null;
  const view = $("#estimate-view");

  $("#pick-drawing").addEventListener("click", async () => {
    const files = await pickFiles({ purpose: "drawing", title: "Choose a drawing", hint: "Images (PNG/JPG/WebP) or PDF drawings - the first pages are read." });
    if (!files) return;
    drawing = files[0];
    $("#drawing-name").textContent = drawing.name;
  });

  async function showEstimate(id) {
    shown = id;
    history.replaceState(null, "", `/estimator?estimate=${id}`);
    view.classList.remove("hidden");
    view.replaceChildren(el("div", { class: "skeleton h-40" }));
    let d;
    try { d = await api.get(`/api/plans/${id}`); } catch (e) { view.replaceChildren(el("div", { class: "alert alert-error", text: e.message })); return; }
    const p = d.plan || {};
    const cur = p.currency || "USD";
    const del = el("button", { title: "Delete this estimate (asks first)", class: "btn-ghost btn-xs text-bad", type: "button", text: "Delete" });
    del.addEventListener("click", async () => {
      if (!(await confirmDialog("Delete this estimate?", "The estimate and its chart (with stored questions) are deleted on every device.", { danger: true, okLabel: "Delete" }))) return;
      try { await api.del(`/api/plans/${id}`); view.classList.add("hidden"); shown = null; history.replaceState(null, "", "/estimator"); } catch (e) { toast(e.message, { level: "error" }); }
    });
    const head = el("div", { class: "flex flex-wrap items-center gap-2" },
      el("span", { class: p.status === "ready" ? "badge badge-ok" : "badge badge-warn", text: p.status === "ready" ? "Estimate ready" : "Needs your answers" }),
      el("h3", { class: "font-semibold", text: d.title }),
      el("span", { class: "text-xs text-ink-faint", text: `${p.file || ""} · quantity ${p.quantity || 1} · ${timeAgo(d.updated_at)}` }),
      el("span", { class: "flex-1" }), del);
    const understanding = p.understanding || {};
    const parts = [head];
    if (understanding.summary) parts.push(el("p", { class: "text-sm text-ink-muted", text: understanding.summary }));
    if (p.status === "needs_clarification") {
      const answers = {};
      const form = el("form", { class: "space-y-3" },
        el("p", { class: "text-sm", text: "The AI is not sure about a few things. Answer what you can, then run the estimate again:" }),
        ...(p.questions || []).map((q) => {
          const box = el("input", { title: "Your answer makes the estimate more exact", class: "input", maxlength: 500, placeholder: "Your answer" });
          box.addEventListener("input", () => { answers[q] = box.value; });
          return el("label", { class: "block space-y-1" }, el("span", { class: "label", text: q }), box);
        }));
      const send = el("button", { title: "Estimate again with your answers", class: "btn btn-primary btn-sm", type: "submit", "data-ai-send": "", text: "Submit answers" });
      const anyway = el("button", { title: "Go on without the answers. The range gets wider", class: "btn btn-sm", type: "button", "data-ai-send": "", text: "Estimate anyway" });
      const status = el("div");
      form.append(el("div", { class: "flex gap-2" }, send, anyway), status);
      const submit = async (force, btn) => {
        aiBusy(btn, true, "Estimating…");
        try {
          const { job_id } = await api.post(`/api/estimates/${id}/answers`, { answers, force });
          toggleTerminal(true);
          runJob({ jobId: job_id, statusRoot: status, button: btn, label: "Re-estimating with your answers…", onSuccess: () => showEstimate(id) });
        } catch (err) { aiBusy(btn, false); toast(err.message, { level: "error" }); }
      };
      form.addEventListener("submit", (e) => { e.preventDefault(); e.stopPropagation(); submit(false, send); });
      anyway.addEventListener("click", () => submit(true, anyway));
      if ((p.components || []).length) parts.push(el("p", { class: "text-xs text-ink-faint", text: `Components found so far: ${p.components.map((c) => c.name).join(", ")}` }));
      parts.push(form);
      view.replaceChildren(...parts);
      return;
    }
    const t = p.totals || {};
    const u = p.per_assembly || {};
    const tile = (label, value, sub) => el("div", { class: "rounded-xl border border-line bg-surface-0/50 px-3 py-2" },
      el("div", { class: "text-[11px] text-ink-faint", text: label }), el("div", { class: "text-lg font-semibold", text: value }), sub ? el("div", { class: "text-[11px] text-ink-faint", text: sub }) : null);
    parts.push(el("div", { class: "grid gap-2 grid-cols-3" },
      tile("Low", money(t.low, cur), `${money(u.low, cur)} per assembly`), tile("Likely", money(t.likely, cur), `${money(u.likely, cur)} per assembly`), tile("High", money(t.high, cur), `${money(u.high, cur)} per assembly`)));
    if (p.no_web_evidence) parts.push(el("div", { class: "alert alert-warn", text: "No web prices were found - these ranges come from general knowledge and are rough." }));
    const chartBox = el("div", { class: "space-y-4" });
    parts.push(chartBox);
    const sourcesById = Object.fromEntries((d.sources || []).map((s) => [s.n, s]));
    parts.push(el("div", { class: "overflow-x-auto rounded-xl border border-line" }, el("table", { class: "w-full text-sm" },
      el("thead", {}, el("tr", { class: "text-left text-ink-muted bg-surface-2" }, ...["Component", "Low", "Likely", "High", "Basis", "Sources"].map((h) => el("th", { class: "px-2.5 py-1.5 font-medium", text: h })))),
      el("tbody", {}, ...(p.items || []).map((it) => el("tr", { class: "border-t border-line align-top" },
        el("td", { class: "px-2.5 py-1.5 font-medium", text: it.name }),
        el("td", { class: "px-2.5 py-1.5 tabular-nums", text: money(it.low, cur) }), el("td", { class: "px-2.5 py-1.5 tabular-nums font-semibold", text: money(it.likely, cur) }),
        el("td", { class: "px-2.5 py-1.5 tabular-nums", text: money(it.high, cur) }), el("td", { class: "px-2.5 py-1.5 text-ink-muted", text: it.basis || "" }),
        el("td", { class: "px-2.5 py-1.5 whitespace-nowrap" }, ...(it.sources || []).map((n) => safeLink(sourcesById[n]?.url, `[${n}] `)))))))));
    if ((p.assumptions || []).length) parts.push(el("div", { class: "space-y-1" }, el("h4", { class: "text-sm font-semibold", text: "Assumptions" }), el("ul", { class: "list-disc pl-5 text-sm text-ink-muted" }, ...p.assumptions.map((a) => el("li", { text: a })))));
    if (p.labor_note) parts.push(el("p", { class: "text-sm text-ink-muted", text: p.labor_note }));
    if ((d.sources || []).length) parts.push(el("details", { class: "text-sm" }, el("summary", { title: "Where the prices come from", class: "cursor-pointer font-semibold", text: `Sources (${d.sources.length})` }),
      el("ol", { class: "list-decimal pl-5 mt-2 space-y-1" }, ...d.sources.map((s) => el("li", {}, safeLink(s.url, s.title || s.url), el("span", { class: "text-xs text-ink-faint", text: ` - ${s.component}${s.prices?.length ? ` · prices seen: ${s.prices.join(", ")}` : ""}` }))))));
    if (p.viz_id) parts.push(el("a", { title: "Open the costs as a chart and ask questions", class: "text-sm text-brand-400 underline underline-offset-2", href: `/charts/${p.viz_id}`, text: "Ask AI about this estimate" }));
    view.replaceChildren(...parts);
    viewCharts?.destroy();
    if (p.viz_id) { try { const viz = await api.get(`/api/viz/${p.viz_id}`); viewCharts = renderSpec(chartBox, viz.chart, { height: "h-72" }); } catch { /* chart gone */ } }
  }

  $("#estimate-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (!drawing) { toast("Choose a drawing first.", { level: "warn" }); return; }
    const btn = $("#estimate-run");
    aiBusy(btn, true, "Estimating…");
    try {
      const { job_id } = await api.post("/api/estimates", { file_id: drawing.id, currency: ($("#est-currency").value || "USD").trim().toUpperCase(),
        quantity: Number($("#est-quantity").value || 1), notes: $("#est-notes").value.trim() });
      toggleTerminal(true);
      runJob({ jobId: job_id, statusRoot: $("#estimate-status"), button: btn, label: `Reading ${drawing.name}…`, onSuccess: (r) => showEstimate(r.estimate_id) });
    } catch (err) { aiBusy(btn, false); toast(err.message, { level: "error", timeout: 7000 }); }
  });

  liveList({ container: $("#estimate-list"), url: "/api/plans", params: { kind: "estimate" }, entity: "plan", limit: 12, empty: "No estimates yet.",
    render: (p) => {
      const node = el("button", { title: "Open this estimate", type: "button", class: "card card-hover p-4 text-left flex flex-col gap-1.5 animate-rise" },
        el("div", { class: "flex items-center gap-2" }, el("span", { class: p.status === "ready" ? "badge badge-ok" : "badge badge-warn", text: p.status === "ready" ? "ready" : "questions" }),
          el("span", { class: "ml-auto text-[11px] text-ink-faint", text: timeAgo(p.updated_at) })),
        el("span", { class: "font-medium line-clamp-2", text: p.title }),
        el("span", { class: "text-xs text-ink-muted", text: p.totals ? `${money(p.totals.low, p.currency)} - ${money(p.totals.high, p.currency)}` : `${(p.questions || []).length} open question(s)` }));
      node.addEventListener("click", () => showEstimate(p.id));
      return node;
    } });
  onSync("plan", ({ action, id }) => { if (id === shown) { if (action === "delete") { view.classList.add("hidden"); shown = null; } else showEstimate(id); } });
  const wanted = Number(new URLSearchParams(location.search).get("estimate"));
  if (wanted) showEstimate(wanted);

  /* receipts */
  const filesBox = $("#receipt-files");
  const runBtn = $("#receipts-run");
  function renderReceiptFiles() {
    filesBox.replaceChildren(...receipts.map((f, i) => {
      const x = el("button", { title: `Remove ${f.name}`, type: "button", class: "text-ink-faint hover:text-bad", "aria-label": `Remove ${f.name}`, text: "×" });
      x.addEventListener("click", () => { receipts.splice(i, 1); renderReceiptFiles(); });
      return el("span", { class: "chip" }, el("span", { class: "max-w-[160px] truncate", text: f.name }), x);
    }));
    runBtn.dataset.localBusy = receipts.length ? "0" : "1";
    runBtn.disabled = !receipts.length;
  }
  renderReceiptFiles();
  $("#pick-receipts").addEventListener("click", async () => {
    const files = await pickFiles({ purpose: "receipt", title: "Choose receipts", multiple: true, max: maxReceipts });
    if (!files) return;
    const known = new Set(receipts.map((f) => f.id));
    receipts = [...receipts, ...files.filter((f) => !known.has(f.id))].slice(0, maxReceipts);
    renderReceiptFiles();
  });
  runBtn.addEventListener("click", async () => {
    if (!receipts.length) return;
    aiBusy(runBtn, true, "Reading receipts…");
    const result = $("#receipts-result");
    result.replaceChildren();
    try {
      const { job_id } = await api.post("/api/receipts/sheet", { file_ids: receipts.map((f) => f.id) });
      toggleTerminal(true);
      runJob({ jobId: job_id, statusRoot: $("#receipts-status"), button: runBtn, label: `Reading ${receipts.length} receipt(s)…`, onSuccess: (r) => {
        result.replaceChildren(
          el("div", { class: "alert alert-success flex flex-wrap items-center gap-2" },
            el("span", { class: "flex-1", text: `Saved ${r.file.path} - ${r.receipts} receipt(s), total ${fmt(r.total, { decimals: 2 })}` }),
            el("a", { title: "Save the table as an Excel file", class: "btn btn-primary btn-sm", href: r.file.download_url, text: "Download .xlsx" }),
            r.viz_id ? el("a", { title: "Show the receipts as a chart", class: "btn btn-sm", href: `/charts/${r.viz_id}`, text: "Chart" }) : null),
          el("div", { class: "overflow-x-auto rounded-xl border border-line" }, el("table", { class: "w-full text-sm" },
            el("thead", {}, el("tr", { class: "text-left text-ink-muted bg-surface-2" }, ...["Date", "Merchant", "Category", "Total"].map((h) => el("th", { class: "px-2.5 py-1.5 font-medium", text: h })))),
            el("tbody", {}, ...(r.rows || []).map((row) => el("tr", { class: "border-t border-line" }, el("td", { class: "px-2.5 py-1", text: row.date || "–" }), el("td", { class: "px-2.5 py-1", text: row.merchant }),
              el("td", { class: "px-2.5 py-1", text: row.category }), el("td", { class: "px-2.5 py-1 tabular-nums", text: `${fmt(row.total, { decimals: 2 })} ${row.currency || ""}` })))))),
          (r.warnings || []).length ? el("ul", { class: "text-xs text-warn list-disc pl-5" }, ...r.warnings.map((w) => el("li", { text: w }))) : null);
        receipts = [];
        renderReceiptFiles();
      } });
    } catch (err) { aiBusy(runBtn, false); toast(err.message, { level: "error", timeout: 7000 }); }
  });
}

/* =============================================================== boot */
const page = document.body.dataset.page;
if (page === "planner") initPlannerList();
else if (page === "plan") initPlanView($("#plan-view"));
else if (page === "estimator") initEstimator($("#estimator-root"));
