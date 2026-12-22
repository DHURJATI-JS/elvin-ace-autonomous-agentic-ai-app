/*! Elvin Ace - scheduled_card.js: the chat card for an action the AI scheduled ("run ipconfig on my PC in 5 minutes").
    Title, a live status badge, when / where, the summary and the steps, Cancel while it has not run yet (confirmed
    first), Review & approve while a risky one waits for approval, and a link to the Scheduled page.
    chat.js: if (card.type === "scheduled_task") container.append(scheduledTaskCard(card));
    The /scheduled page shares the status labels (statusInfo). */
import { api } from "../core/api.js";
import { confirmDialog, el, toast } from "../core/ui.js";
import { onSync } from "../core/realtime.js";
import { showApproval } from "../core/shell.js";

const STATUS = {
  pending_approval: ["waiting for approval", "badge-warn"],
  scheduled: ["scheduled", "badge-brand"],
  running: ["running", "badge-warn"],
  done: ["done", "badge-ok"],
  failed: ["failed", "badge-bad"],
  missed: ["missed", "badge-bad"],
  cancelled: ["cancelled", ""],
  deleted: ["removed", ""],
};
const CANCELLABLE = new Set(["scheduled", "pending_approval"]);
const UNFINISHED = new Set(["scheduled", "pending_approval", "running"]);
const latest = new Map();   // task id -> newest status seen, so a card rendered later starts current
const checked = new Set();  // task ids whose stored card status was re-checked with the server (once per page)

/** [label, badge tone class] of a scheduled-task status. */
export function statusInfo(status) {
  return STATUS[status] || [String(status || "unknown").replace(/_/g, " "), ""];
}

function paint(badge, status) {
  const [label, tone] = statusInfo(status);
  badge.className = `badge ${tone}`.trim();
  badge.textContent = label;
}

const taskUrl = (id, tail = "") => `/api/scheduled/${encodeURIComponent(id)}${tail}`;

/** Show a task's new status on every rendered card of it (live sync, a re-check or after Cancel). */
function setStatus(id, status, whenText = null) {
  if (id === undefined || id === null || !status) return;
  latest.set(String(id), status);
  document.querySelectorAll(`[data-scheduled-task="${CSS.escape(String(id))}"]`).forEach((node) => {
    const badge = node.querySelector("[data-sched-status]");
    if (badge) paint(badge, status);
    const when = node.querySelector("[data-sched-when]");
    if (when && whenText) when.textContent = `When: ${whenText}`;
    if (!CANCELLABLE.has(status)) node.querySelector("[data-sched-cancel]")?.remove();
    if (status !== "pending_approval") node.querySelector("[data-sched-approve]")?.remove();
  });
}

async function cancelTask(card, btn) {
  const what = card.title || "this action";
  const ok = await confirmDialog("Cancel this scheduled action?",
    `“${what}”${card.when_text ? ` (${card.when_text})` : ""}${card.device ? ` on ${card.device}` : ""} will not run.`,
    { danger: true, okLabel: "Cancel action", cancelLabel: "Keep it" });
  if (!ok) return;
  btn.disabled = true;
  try {
    const item = await api.post(taskUrl(card.task_id, "/cancel"), {});
    setStatus(card.task_id, item?.status || "cancelled", item?.when_text || null);
    toast(`“${what}” will not run.`, { title: "Cancelled", level: "success", timeout: 3000 });
  } catch (e) {
    toast(e.message, { level: "error", title: "Not cancelled" });
    if (e.status === 409 || e.status === 404) {  // it already ran / was cancelled elsewhere: show what it is now
      api.get(taskUrl(card.task_id)).then((t) => setStatus(card.task_id, t?.status)).catch(() => setStatus(card.task_id, "deleted"));
    }
  } finally {
    btn.disabled = false;
  }
}

async function reviewApproval(card, btn) {
  btn.disabled = true;
  try {
    const page = await api.get("/api/approvals?status=pending&limit=50");
    const a = (page.items || []).find((x) => x.id === (card.approval_ref ?? card.approval_id));
    if (a) { await showApproval(a); return; }
    toast("This approval request is no longer pending.", { level: "info" });
    const t = await api.get(taskUrl(card.task_id)).catch(() => null);
    if (t) setStatus(card.task_id, t.status, t.when_text);
  } catch (e) {
    toast(e.message, { level: "error" });
  } finally {
    btn.disabled = false;
  }
}

/** The chat card of a scheduled action: {type: "scheduled_task", task_id, title, summary, when_text, device, status,
    approval_id, steps: [{label}]}. Returns a DOM node. */
export function scheduledTaskCard(card) {
  const id = card.task_id;
  const hasId = id !== undefined && id !== null;
  const status = (hasId && latest.get(String(id))) || card.status || "scheduled";
  const badge = el("span", { class: "badge", dataset: { schedStatus: "1" } });
  paint(badge, status);
  const steps = (card.steps || []).filter((s) => s && (s.label || s.tool));

  const actions = el("div", { class: "mt-2 flex flex-wrap items-center gap-2" });
  if (hasId && status === "pending_approval" && (card.approval_ref ?? card.approval_id)) {
    const b = el("button", { class: "btn btn-primary btn-xs", type: "button", dataset: { schedApprove: "1" }, text: "Review & approve",
      title: "Open the approval request - this action is scheduled only after you approve it" });
    b.addEventListener("click", () => reviewApproval(card, b));
    actions.append(b);
  }
  if (hasId && CANCELLABLE.has(status)) {
    const b = el("button", { class: "btn-ghost btn-xs text-bad", type: "button", dataset: { schedCancel: "1" }, text: "Cancel",
      title: "Cancel this scheduled action" });
    b.addEventListener("click", () => cancelTask(card, b));
    actions.append(b);
  }
  actions.append(el("a", { class: "ml-auto text-xs text-brand-400 hover:underline", href: hasId ? `/scheduled?task=${encodeURIComponent(id)}` : "/scheduled",
    title: "Open the Scheduled page - every scheduled action with its result and run log", text: "All scheduled" }));

  const node = el("div", { class: "mt-2 card p-3 border-l-4 border-l-brand-500", dataset: hasId ? { scheduledTask: id } : undefined },
    el("div", { class: "flex flex-wrap items-center gap-2" },
      el("span", { class: "font-medium text-sm break-words", text: `🕒 ${card.title || "Scheduled action"}` }), badge),
    card.when_text ? el("div", { class: "mt-1 text-[13px]", dataset: { schedWhen: "1" }, text: `When: ${card.when_text}` }) : null,
    card.device ? el("div", { class: "text-[13px]", text: `Where: ${card.device}` }) : null,
    card.summary ? el("div", { class: "mt-1 text-xs text-ink-muted line-clamp-4 break-words", text: card.summary }) : null,
    steps.length ? el("details", { class: "mt-1 text-xs" },
      el("summary", { class: "cursor-pointer text-ink-muted", title: "Show the steps this action runs",
        text: `${steps.length} step${steps.length === 1 ? "" : "s"}` }),
      el("ol", { class: "mt-1 list-decimal pl-5 space-y-0.5" }, steps.map((s) => el("li", { class: "break-words", text: s.label || s.tool })))) : null,
    actions);

  // A card stored with an unfinished status may be old: ask the server once what the task is now.
  if (hasId && UNFINISHED.has(status) && !checked.has(String(id))) {
    checked.add(String(id));
    api.get(taskUrl(id)).then((t) => { if (t?.status) setStatus(id, t.status, t.when_text); })
      .catch((e) => { if (e.status === 404) setStatus(id, "deleted"); });
  }
  return node;
}

onSync("scheduled_task", ({ action, id, data }) => {
  const tid = data?.id ?? id;
  if (action === "delete") setStatus(tid, "deleted");
  else if (data?.status) setStatus(tid, data.status, data.when_text || null);
});
