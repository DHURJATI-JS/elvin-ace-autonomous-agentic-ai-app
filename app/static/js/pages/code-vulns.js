/*! Elvin Ace - code-vulns.js: Vuln Scan - OSV.dev findings per dependency, the smallest upgrade that fixes every
    advisory with a diff preview and one-click fix (permission dialog), or a vetted alternative. */
import { api } from "../core/api.js";
import { $, dialog, el, timeAgo, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { onSync } from "../core/realtime.js";
import { page, renderDiff, sevBadge, statusBadge, toastError } from "./code-common.js";

const P = page();
const state = { scanId: null, scan: null };

function scanRow(s) {
  const c = s.counts || {};
  const row = el("button", { type: "button", class: "w-full text-left rounded-xl px-2.5 py-2 hover:bg-surface-2 transition", role: "listitem", dataset: { id: String(s.id) } },
    el("div", { class: "flex items-center gap-2" }, el("span", { class: "text-sm", text: `Scan #${s.id}` }), statusBadge(s.status),
      el("span", { class: "ml-auto text-[11px] text-ink-faint", text: timeAgo(s.created_at) })),
    el("div", { class: "text-[11px] text-ink-faint", text: s.status === "done" ? `${c.dependencies || 0} deps · ${c.vulnerable || 0} vulnerable · ${c.malicious || 0} malicious · ${c.missing || 0} missing` : s.error || "" }));
  if (s.id === state.scanId) row.classList.add("bg-surface-2");
  row.addEventListener("click", () => openScan(s.id));
  return row;
}

function findingCard(f, index) {
  const advisories = el("ul", { class: "mt-1 space-y-0.5 text-xs" }, (f.advisories || []).slice(0, 8).map((a) =>
    el("li", { class: "flex flex-wrap items-center gap-1.5" }, sevBadge(a.severity),
      a.url ? el("a", { title: "Read the advisory in a new tab", href: a.url, target: "_blank", rel: "noopener noreferrer", class: "text-brand-400 underline font-mono", text: a.id }) : el("span", { class: "font-mono", text: a.id }),
      el("span", { class: "text-ink-muted break-words", text: a.summary }))));
  const actions = el("div", { class: "mt-2 flex flex-wrap gap-2" });
  if (f.fixable && f.fix_version) {
    const btn = el("button", { title: "Write the safe version into the manifest, after you approve the change", type: "button", class: "btn btn-primary btn-sm" }, `Fix: upgrade to ${f.fix_version}`);
    btn.addEventListener("click", () => fix(index, f));
    actions.append(btn);
  }
  return el("div", { class: "rounded-xl border border-line p-3 animate-rise" },
    el("div", { class: "flex flex-wrap items-center gap-2" },
      el("span", { class: "font-mono text-sm", text: `${f.name}${f.version ? " " + f.version : ""}` }),
      el("span", { class: "badge", text: f.ecosystem }), statusBadge(f.status), f.severity && f.severity !== "unknown" ? sevBadge(f.severity) : null,
      el("span", { class: "ml-auto text-[11px] text-ink-faint font-mono", text: f.manifest })),
    f.note ? el("div", { class: "mt-1 text-sm text-ink-muted", text: f.note }) : null,
    f.alternative ? el("div", { class: "mt-1 text-xs", text: `Alternative: ${f.alternative}` }) : null,
    f.advisories?.length ? advisories : null, actions);
}

async function fix(index, f) {
  let preview;
  try { preview = await api.get(`/api/code/vulnscans/${state.scanId}/fix/${index}`); } catch (e) { toastError(e); return; }
  const ok = await dialog({ title: `Upgrade ${f.name} to ${f.fix_version}?`, wide: true, tone: "info",
    body: el("div", { class: "space-y-2" }, el("p", { class: "text-sm", text: `The smallest version that fixes all ${f.advisories.length} advisories. This diff will be shown again in the permission dialog:` }), renderDiff(preview.diff)),
    actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Request the fix", value: true, kind: "primary" }] });
  if (ok !== true) return;
  try { const r = await api.post(`/api/code/vulnscans/${state.scanId}/fix/${index}`, {}); toast(r.message, { level: "info" }); } catch (e) { toastError(e); }
}

function renderFindings() {
  const box = $("#findings");
  const s = state.scan;
  if (!s) return;
  const filter = $("#filter").value;
  const c = s.counts || {};
  $("#scan-head").replaceChildren(el("div", { class: "flex flex-wrap items-center gap-2" },
    el("span", { class: "font-medium text-ink", text: `Scan #${s.id}` }), statusBadge(s.status),
    el("span", { class: "text-xs", text: s.status === "done" ? `${c.dependencies || 0} dependencies from ${s.manifests.length} file(s) · ${c.ok || 0} clean` : s.error || "running…" })));
  const items = (s.findings || []).map((f, i) => [f, i]).filter(([f]) => !filter || f.status === filter);
  box.replaceChildren(...(items.length ? items.map(([f, i]) => findingCard(f, i)) : [el("div", { class: "empty py-10", text: s.status === "done" ? "No findings - every dependency is clean (or nothing matched the filter)." : "Scanning…" })]));
}

async function openScan(id) {
  state.scanId = id;
  document.querySelectorAll("#scans [data-id]").forEach((r) => r.classList.toggle("bg-surface-2", Number(r.dataset.id) === id));
  try { state.scan = await api.get(`/api/code/vulnscans/${id}`); renderFindings(); } catch (e) { toastError(e); }
}

$("#filter").addEventListener("change", renderFindings);
$("#btn-scan").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  try { const s = await api.post(`/api/code/projects/${P.projectId}/vulnscans`, {}); toast("Scanning on OSV.dev…", { level: "info" }); openScan(s.id); } catch (err) { toastError(err); } finally { btn.disabled = false; }
});
onSync("code_vulnscan", ({ id }) => { if (id === state.scanId) openScan(id); });
liveList({ container: $("#scans"), url: `/api/code/projects/${P.projectId}/vulnscans`, render: scanRow, entity: "code_vulnscan", limit: 20,
  empty: "No scans yet.", onLoaded: (p) => { if (!state.scanId && p.items?.length) openScan(p.items[0].id); } });
