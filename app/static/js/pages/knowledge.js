/*! Elvin Ace - knowledge page: learned techniques by domain (paginated, live), provenance + trust, review
    (approve/reject), teaching, editing, deleting and a "test a message" matcher. */
import { api } from "../core/api.js";
import { $, busy, confirmDialog, debounce, dialog, el, toast, timeAgo } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { onSync } from "../core/realtime.js";
import { contextMenu, copyText } from "../menus.js";

const filters = { domain: "", status: "", source_kind: "", q: "" };
const SEVERITY = { low: "", medium: "badge-warn", high: "badge-bad", critical: "badge-bad" };
const STATUS = { active: "badge-ok", pending: "badge-brand", rejected: "" };
const SOURCE = { builtin: "built-in", trusted_feed: "trusted feed", user: "taught by you", ai: "AI-inferred" };

function trustBar(trust) {
  const outer = el("div", { class: "h-1.5 w-20 rounded-full bg-surface-3 overflow-hidden", title: `trust ${trust}` });
  const inner = el("div", { class: `h-full rounded-full ${trust >= 0.7 ? "bg-ok" : trust >= 0.5 ? "bg-warn" : "bg-bad"}` });
  inner.style.width = `${Math.round(Math.max(0, Math.min(1, trust)) * 100)}%`;
  outer.append(inner);
  return outer;
}

function list(label, values, mono = false) {
  if (!values?.length) return null;
  return el("div", { class: "text-xs" }, el("span", { class: "text-ink-faint", text: `${label}: ` }),
    ...values.slice(0, 12).map((v) => el("span", { class: `chip mr-1 mb-1 max-w-full ${mono ? "font-mono break-all" : ""}`, text: v })));
}

function sourceRef(ref) {
  if (!ref) return null;
  if (/^https?:\/\//i.test(ref)) return el("a", { title: "Read the source in a new tab", class: "text-brand-400 underline break-all", href: ref, target: "_blank", rel: "noopener noreferrer nofollow", text: ref });
  return el("span", { class: "break-words", text: ref });
}

const shown = new Map(); // id -> technique of a rendered card (right-click menus)

function card(item) {
  shown.set(item.id, item);
  const ind = item.indicators || {};
  const node = el("article", { class: "card p-4 space-y-2.5 animate-rise" },
    el("div", { class: "flex flex-wrap items-center gap-1.5" },
      el("h4", { class: "font-medium mr-1", text: item.title }),
      el("span", { class: "badge badge-brand", text: item.domain }),
      el("span", { class: `badge ${STATUS[item.status] || ""}`, text: item.status }),
      el("span", { class: `badge ${SEVERITY[item.severity] || ""}`, text: item.severity }),
      item.score !== undefined ? el("span", { class: "badge", text: `relevance ${item.score}` }) : null),
    el("p", { class: "text-sm text-ink-muted", text: item.description }),
    list("Phrases", ind.phrases), list("Patterns", ind.patterns, true), list("Signals", ind.signals),
    el("div", { class: "flex flex-wrap items-center gap-x-4 gap-y-1 text-[11.5px] text-ink-faint" },
      el("span", { class: "flex items-center gap-1.5" }, "trust", trustBar(item.trust), el("span", { class: "tabular-nums", text: item.trust.toFixed(2) })),
      el("span", { text: `source: ${SOURCE[item.source_kind] || item.source_kind}` }),
      item.source_ref ? el("span", { class: "min-w-0" }, "ref: ", sourceRef(item.source_ref)) : null,
      el("span", { text: item.times_matched ? `matched ${item.times_matched}× · last ${timeAgo(item.last_matched_at)}` : "no matches yet" }),
      item.created_at ? el("span", { text: `added ${timeAgo(item.created_at)}` }) : null));
  const actions = el("div", { class: "flex flex-wrap gap-1.5 pt-1" });
  if (item.status !== "active") actions.append(btn("Approve", () => review(item, "approve"), "btn btn-sm btn-primary"));
  if (item.status !== "rejected") actions.append(btn("Reject", () => review(item, "reject"), "btn btn-sm"));
  actions.append(btn("Edit", () => edit(item), "btn-ghost btn-xs"));
  if (item.source_kind !== "builtin") actions.append(btn("Delete…", () => remove(item), "btn-ghost btn-xs text-bad"));
  node.append(actions);
  return node;
}

function btn(label, fn, cls) {
  const b = el("button", { class: cls, type: "button", text: label });
  b.addEventListener("click", async () => { busy(b, true); try { await fn(); } finally { busy(b, false); } });
  return b;
}

async function review(item, action) {
  try {
    await api.post(`/api/knowledge/${item.id}/review`, { action });
    toast(action === "approve" ? `“${item.title}” is now active` : `“${item.title}” rejected`, { level: "success" });
  } catch (e) { toast(e.message, { level: "error" }); }
}

async function remove(item) {
  if (!(await confirmDialog(`Delete “${item.title}”?`, "This technique will no longer be used by the guards, on every device. This cannot be undone.", { danger: true, okLabel: "Delete" }))) return;
  try { await api.del(`/api/knowledge/${item.id}`); toast("Deleted", { level: "success" }); } catch (e) { toast(e.message, { level: "error" }); }
}

function field(label, node) {
  return el("label", { class: "block space-y-1" }, el("span", { class: "label", text: label }), node);
}

const lines = (text) => text.split(/\n+/).map((s) => s.trim()).filter(Boolean);

function form(item = {}) {
  const ind = item.indicators || {};
  const f = {
    domain: el("input", { title: "The kind of technique. One word is enough", class: "input", value: item.domain || "scam", maxlength: "32", placeholder: "scam, manipulation, phishing, spam…" }),
    title: el("input", { class: "input", value: item.title || "", maxlength: "200", placeholder: "Short name of the technique" }),
    description: el("textarea", { title: "What the trick does and how you notice it", class: "input min-h-[90px] py-2", maxlength: "4000", placeholder: "How it works and how to recognise it" }),
    phrases: el("textarea", { title: "Sentences that show up in such messages", class: "input min-h-[70px] py-2", placeholder: "One typical phrase per line" }),
    patterns: el("textarea", { title: "For experts: patterns that match such messages. Each one is checked for safety", class: "input min-h-[60px] py-2 font-mono text-xs", placeholder: "Optional regex patterns, one per line (checked for safety)" }),
    severity: el("select", { title: "How much harm it can do", class: "input" }, ["low", "medium", "high", "critical"].map((s) => el("option", { value: s, text: s }))),
    source: el("input", { title: "A web address with more about it", class: "input", maxlength: "500", placeholder: "Optional link to where you learned it" }),
  };
  f.description.value = item.description || "";
  f.phrases.value = (ind.phrases || []).join("\n");
  f.patterns.value = (ind.patterns || []).join("\n");
  f.severity.value = item.severity || "medium";
  if (item.id) f.domain.disabled = true;
  const body = el("div", { class: "space-y-3" },
    el("div", { class: "grid gap-3 sm:grid-cols-2" }, field("Domain", f.domain), field("Severity", f.severity)),
    field("Title", f.title), field("Description", f.description), field("Typical phrases", f.phrases),
    field("Patterns (regex)", f.patterns), item.id ? null : field("Source", f.source));
  const values = () => ({
    domain: f.domain.value.trim().toLowerCase(), title: f.title.value.trim(), description: f.description.value.trim(),
    severity: f.severity.value, source_ref: f.source.value.trim(),
    indicators: { phrases: lines(f.phrases.value), patterns: lines(f.patterns.value), examples: ind.examples || [], signals: ind.signals || [] },
  });
  return { body, values };
}

async function teach() {
  const { body, values } = form();
  const ok = await dialog({ title: "Teach a technique", body, wide: true, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Save", value: true, kind: "primary" }] });
  if (ok !== true) return;
  try {
    const res = await api.post("/api/knowledge", values());
    toast(res.message || "Saved", { level: "success" });
    if (res.rejected_patterns?.length) toast(`Unsafe patterns were skipped: ${res.rejected_patterns.join("; ")}`, { level: "warn", timeout: 8000 });
  } catch (e) { toast(e.message, { level: "error" }); }
}

async function edit(item) {
  const { body, values } = form(item);
  const ok = await dialog({ title: `Edit “${item.title}”`, body, wide: true, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Save", value: true, kind: "primary" }] });
  if (ok !== true) return;
  const v = values();
  try {
    const res = await api.patch(`/api/knowledge/${item.id}`, { title: v.title, description: v.description, severity: v.severity, indicators: v.indicators });
    toast("Saved", { level: "success" });
    if (res.rejected_patterns?.length) toast(`Unsafe patterns were skipped: ${res.rejected_patterns.join("; ")}`, { level: "warn", timeout: 8000 });
  } catch (e) { toast(e.message, { level: "error" }); }
}

async function loadDomains() {
  try {
    const res = await api.get("/api/knowledge/domains");
    const chip = (label, value, count) => {
      const b = el("button", { title: value ? `Show only techniques about ${value}` : "Show the techniques of every topic", class: `chip ${filters.domain === value ? "border-brand-500/60 text-ink" : ""}`, type: "button" },
        el("span", { text: label }), el("span", { class: "font-semibold tabular-nums", text: String(count) }));
      b.addEventListener("click", () => { filters.domain = value; items.setParams(filters); loadDomains(); });
      return b;
    };
    $("#k-domains").replaceChildren(chip("all", "", res.total), ...res.domains.map((d) => chip(d.domain, d.domain, d.total)));
    const banner = $("#pending-banner");
    banner.classList.toggle("hidden", !res.pending);
    banner.textContent = res.pending ? `${res.pending} technique(s) wait for your review - approve the ones you trust, reject the rest.` : "";
  } catch { /* offline */ }
}

async function runTest() {
  const text = $("#test-text").value.trim();
  const out = $("#test-results");
  if (!text) return toast("Paste a message first", { level: "warn" });
  const b = $("#test-btn");
  busy(b, true, "Checking…");
  try {
    const res = await api.post("/api/knowledge/match", { text });
    out.replaceChildren(el("div", { class: `text-sm font-medium ${res.items.length ? "text-warn" : "text-ok"}`, text: res.verdict }),
      ...res.items.map((h) => el("div", { class: "rounded-xl border border-line p-2.5 space-y-1" },
        el("div", { class: "flex items-center gap-1.5" }, el("span", { class: "font-medium text-sm", text: h.title }),
          el("span", { class: "badge badge-brand", text: h.domain }), el("span", { class: `badge ${h.score >= 0.6 ? "badge-bad" : "badge-warn"}`, text: `score ${h.score}` })),
        h.matched.phrases.length ? el("div", { class: "text-[11.5px] text-ink-muted", text: `phrases: ${h.matched.phrases.join(", ")}` }) : null,
        h.matched.patterns.length ? el("div", { class: "text-[11.5px] text-ink-muted break-all font-mono", text: `patterns: ${h.matched.patterns.length}` }) : null,
        h.matched.semantic ? el("div", { class: "text-[11.5px] text-ink-muted", text: `semantic similarity ${h.matched.semantic}` }) : null)));
  } catch (e) { toast(e.message, { level: "error" }); }
  finally { busy(b, false); }
}

const items = liveList({ container: $("#k-list"), url: "/api/knowledge", render: card, entity: "knowledge", params: filters, limit: 20, empty: "No techniques match these filters." });

$("#k-search").addEventListener("input", debounce((e) => { filters.q = e.target.value.trim(); items.setParams(filters); }, 300));
$("#k-status").addEventListener("change", (e) => { filters.status = e.target.value; items.setParams(filters); });
$("#k-source").addEventListener("change", (e) => { filters.source_kind = e.target.value; items.setParams(filters); });
$("#teach-btn").addEventListener("click", teach);
$("#test-btn").addEventListener("click", runTest);
onSync("knowledge", debounce(loadDomains, 400));
loadDomains();

/* ------------------------------------------------------------------ right-click menus (menus.js) */
contextMenu($("#k-list"), "[data-key]", (node) => {
  const item = shown.get(Number(node.dataset.key));
  if (!item) return null;
  const link = /^https?:\/\//i.test(item.source_ref || "") ? item.source_ref : null;
  const text = [item.title, item.description, ...(item.indicators?.phrases || []).map((p) => `“${p}”`)].filter(Boolean).join("\n");
  return [
    { label: "Active (used by the guards)", icon: "pin", checked: item.status === "active",
      action: () => review(item, item.status === "active" ? "reject" : "approve") },
    item.status === "pending" ? { label: "Reject", icon: "x", action: () => review(item, "reject") } : null,
    { label: "Edit…", icon: "edit", action: () => edit(item) },
    { label: "Copy text", icon: "copy", action: () => copyText(text, "Technique") },
    link ? { label: "Open the source", icon: "open", href: link, newTab: true } : null,
    "-",
    { label: "Delete…", icon: "trash", danger: true, disabled: item.source_kind === "builtin", reason: "Built-in techniques cannot be deleted - reject it instead.", action: () => remove(item) },
  ];
}, { title: (node) => shown.get(Number(node.dataset.key))?.title || "Technique" });
contextMenu($("#k-list"), null, (root, e) => (e.target.closest("[data-key]") ? null : [
  { label: "Teach a technique…", icon: "plus", action: teach },
  { label: "Test a message", icon: "shield", action: () => { $("#test-text").scrollIntoView({ block: "center" }); $("#test-text").focus(); } },
  "-",
  { label: "Refresh", icon: "refresh", action: () => { items.reload(); loadDomains(); } },
]), { title: "Knowledge" });
