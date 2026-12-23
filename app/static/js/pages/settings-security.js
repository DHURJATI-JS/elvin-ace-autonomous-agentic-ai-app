/*! Elvin Ace - Settings › Security of Elvin itself: the last check of Elvin's own packages for known vulnerabilities
    (OSV.dev, only names and versions are sent), "Check now", and for each finding its advisories and how to fix it. */
import { api } from "../core/api.js";
import { $, el, timeAgo, toast } from "../core/ui.js";

const BADGE = { ok: ["badge badge-ok", "No known vulnerability"], found: ["badge badge-bad", "Vulnerabilities found"],
  incomplete: ["badge badge-warn", "Partly checked"], error: ["badge badge-warn", "Could not check"] };
const SEVERITY = { critical: "badge badge-bad", high: "badge badge-bad", medium: "badge badge-warn", low: "badge",
  unknown: "badge" };

function finding(f) {
  const advisories = f.advisories.map((a) => el("a", { href: a.url, target: "_blank", rel: "noopener noreferrer",
    class: "underline", title: a.summary || a.id, text: (a.aliases || []).find((x) => x.startsWith("CVE-")) || a.id }));
  const ids = advisories.flatMap((a, i) => (i ? [", ", a] : [a]));
  return el("li", { class: "py-2 space-y-1" }, [
    el("div", { class: "flex flex-wrap items-center gap-2" }, [
      el("span", { class: SEVERITY[f.severity] || "badge", text: f.malicious ? "malicious" : f.severity }),
      el("strong", { text: `${f.name} ${f.version}` }),
      el("span", { class: "text-ink-faint text-xs", text: f.where }),
    ]),
    el("div", { class: "text-xs text-ink-muted" }, "Advisories: ", ids),
    el("div", { class: "text-xs", text: f.fix ? `Fixed in ${f.fix}. ${f.how}` : f.how }),
  ]);
}

function render(data) {
  const r = data?.result;
  const every = data?.every_hours;
  $("#audit-every").textContent = every > 0 ? `It checks every ${every} hours and when you press "Check now".`
    : 'It checks only when you press "Check now" (LIMIT_SELF_AUDIT_HOURS=0).';
  const badge = $("#audit-badge");
  if (!r) {
    badge.className = "badge";
    badge.textContent = "Not checked yet";
    $("#audit-summary").textContent = "";
    $("#audit-findings").replaceChildren();
    return;
  }
  const [cls, label] = BADGE[r.status] || BADGE.error;
  badge.className = cls;
  badge.textContent = label;
  $("#audit-summary").textContent = `${r.summary} Checked ${timeAgo(r.checked_at)}.`;
  $("#audit-findings").replaceChildren(...(r.findings || []).map(finding));
}

async function load() {
  try {
    render(await api.get("/api/settings/security"));
  } catch (e) {
    $("#audit-summary").textContent = `The last check could not be read: ${e.message}`;
  }
}

$("#audit-run")?.addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  btn.disabled = true;
  btn.textContent = "Checking…";
  try {
    const out = await api.post("/api/settings/security/check", {});
    await load();
    toast(out.result.summary, { level: out.result.status === "found" ? "warn" : "info" });
  } catch (e) {
    toast(e.message, { level: "warn" });
  } finally {
    btn.disabled = false;
    btn.textContent = "Check now";
  }
});

if ($("#security")) load();
