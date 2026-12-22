/*! Elvin Ace - the failure playbook on the Memory page: the rules Elvin concluded from its failures (cause, exact
    instruction, uses, success rate) with a switch per rule. Live: an outcome on any device updates the list. */
import { api } from "../core/api.js";
import { $, el, timeAgo, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { saving } from "../core/saving.js";

const section = $("#playbook");
const ORIGIN = { builtin: "built in", training: "learned in training", user: "learned here", import: "from training data" };

function rateText(rule) {
  if (rule.success_rate !== null) return `worked ${rule.successes} of ${rule.tries} times (${rule.success_rate}%)`;
  if (rule.evidence.tries) return `the fix worked ${rule.evidence.successes} of ${rule.evidence.tries} times before`;
  return "no outcome yet";
}

function statusBadge(rule) {
  if (!rule.enabled) return el("span", { class: "badge", text: "switched off" });
  if (rule.status === "demoted") return el("span", { class: "badge badge-warn", text: "paused: it stopped working",
    title: "Elvin uses it again when its fix works again - or switch it off and on to give it another try." });
  return el("span", { class: "badge badge-ok", text: "in use" });
}

function row(rule) {
  const box = el("input", { title: "Switch this rule on or off", type: "checkbox", class: "accent-brand-500" });
  box.checked = rule.enabled;
  box.addEventListener("change", () => saving(box, () => api.patch(`/api/playbook/rules/${rule.id}`, { enabled: box.checked }),
    { saved: box.checked ? "Elvin follows this rule again" : "Elvin no longer follows this rule", undo: () => { box.checked = !box.checked; } }));
  const used = rule.uses ? `used ${rule.uses} time${rule.uses === 1 ? "" : "s"}${rule.last_used_at ? `, last ${timeAgo(rule.last_used_at)}` : ""}` : "not used yet";
  return el("div", { class: "py-3 space-y-1" },
    el("div", { class: "flex flex-wrap items-center gap-2" },
      el("code", { class: "text-xs break-words min-w-0", text: rule.signature }),
      el("span", { class: "badge", text: ORIGIN[rule.origin] || rule.origin }), statusBadge(rule),
      el("label", { class: "ml-auto flex items-center gap-1.5 text-xs text-ink-muted" }, box, "use this rule")),
    el("p", { class: "text-sm" }, el("span", { class: "text-ink-muted", text: "Why: " }), rule.cause),
    el("p", { class: "text-sm" }, el("span", { class: "text-ink-muted", text: "What Elvin does: " }), rule.instruction),
    el("p", { class: "text-xs text-ink-faint", text: `${rule.tool} · ${used} · ${rateText(rule)}` }));
}

async function init() {
  try { await api.get("/api/playbook/rules?limit=1"); } catch { return; } // an older server: the section stays hidden
  section.classList.remove("hidden");
  liveList({ container: $("#playbook-list"), url: "/api/playbook/rules", render: row, entity: "playbook", limit: 10,
    empty: "No rules yet.",
    onLoaded: (page) => {
      const s = page.stats || {};
      $("#playbook-stats").textContent = `${s.failures || 0} failed steps in ${s.days || 30} days, ${s.fixed || 0} fixed · `
        + `${s.learned_rules || 0} rule${s.learned_rules === 1 ? "" : "s"} learned`;
    } });
}
if (section) init();
