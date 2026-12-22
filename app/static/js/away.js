/*! Elvin Ace - away.js: "finished while you were away" (NEURONYX parity). Started by core/shell.js on every page.
    The tab reports itself (POST /api/away/seen) when it loads, when it becomes visible again and once a minute while
    it stays visible; the server keeps "last seen" per browser. After 10+ minutes away (a hidden tab, a closed one,
    a sleeping laptop, a new login) the answer carries ONE summary - finished / failed jobs, approvals waiting,
    unread notifications - shown here as a single tray (never a flood of toasts). */
import { api } from "./core/api.js";
import { el, timeAgo } from "./core/ui.js";

const HEARTBEAT_MS = 60000;
let timer = null;
let pending = false;
let tray = null;
let hooks = {};

function awayFor(seconds) {
  const m = Math.round((seconds || 0) / 60);
  if (m < 60) return `${m} min`;
  const h = Math.round(m / 6) / 10;
  return h < 48 ? `${h} h` : `${Math.round(h / 24)} days`;
}

export function closeTray() {
  tray?.remove();
  tray = null;
}

function line(icon, tone, title, sub, href) {
  const label = href ? el("a", { href, class: "text-ink hover:underline break-words", text: title }) : el("span", { class: "text-ink break-words", text: title });
  return el("li", { class: "flex gap-2" },
    el("span", { class: `w-4 shrink-0 text-center ${tone}`, "aria-hidden": "true", text: icon }),
    el("div", { class: "min-w-0" }, label, sub ? el("div", { class: "text-xs text-ink-faint break-words", text: sub }) : null));
}

function section(heading, items) {
  return el("div", { class: "space-y-1.5" },
    el("div", { class: "text-[11px] font-semibold uppercase tracking-[.1em] text-ink-faint", text: heading }),
    el("ul", { class: "space-y-1.5" }, items));
}

export function showSummary(s) {
  if (!s) return;
  closeTray();
  const parts = [];
  const { jobs, approvals, notifications } = s;
  if (jobs && (jobs.succeeded || jobs.failed)) {
    const head = [jobs.succeeded ? `${jobs.succeeded} finished` : "", jobs.failed ? `${jobs.failed} failed` : ""].filter(Boolean).join(" · ");
    parts.push(section(`Background work: ${head}`, jobs.items.map((j) => line(j.status === "succeeded" ? "✓" : "✗",
      j.status === "succeeded" ? "text-ok" : "text-bad", j.title,
      [j.error, j.finished_at ? timeAgo(j.finished_at) : ""].filter(Boolean).join(" · "), j.chat_id ? `/chat/${j.chat_id}` : null))));
  }
  if (approvals?.pending) {
    const review = el("button", { title: "Open the decisions that wait for you", type: "button", class: "btn-ghost btn-xs", text: "Review now" });
    review.addEventListener("click", () => { closeTray(); hooks.reviewApprovals?.(); });
    parts.push(el("div", { class: "space-y-1.5" },
      section(`${approvals.pending} waiting for your approval`, approvals.items.map((a) => line("⏳", "text-warn", a.title, `risk: ${a.risk}`, null))),
      review));
  }
  if (notifications?.unread) {
    const markRead = el("button", { title: "Mark every notification as read", type: "button", class: "btn-ghost btn-xs", text: "Mark all read" });
    markRead.addEventListener("click", async () => {
      try { await api.post("/api/notifications/read", {}); markRead.textContent = "All read ✓"; markRead.disabled = true; } catch { /* offline */ }
    });
    parts.push(el("div", { class: "space-y-1.5" },
      section(`${notifications.unread} new notification(s)`, notifications.items.map((n) => line("•", n.level === "urgent" ? "text-bad" : "text-brand-400",
        n.title, n.body || "", n.link || null))),
      markRead));
  }
  if (!parts.length) return;
  const close = el("button", { title: "Close this summary", type: "button", class: "btn-icon ml-auto size-8", "aria-label": "Dismiss", text: "✕" });
  close.addEventListener("click", closeTray);
  const bell = el("button", { title: "Open the notifications panel", type: "button", class: "btn btn-sm", text: "Open notifications" });
  bell.addEventListener("click", () => { closeTray(); document.querySelector('[data-action="toggle-notifications"]')?.click(); });
  const ok = el("button", { title: "Close this summary", type: "button", class: "btn btn-primary btn-sm", text: "Got it" });
  ok.addEventListener("click", closeTray);
  tray = el("section", { id: "away-tray", class: "fixed z-[65] right-3 top-16 w-[min(400px,calc(100vw-24px))] card p-0 shadow-2xl animate-pop",
    role: "dialog", "aria-modal": "false", "aria-labelledby": "away-title" },
  el("div", { class: "flex items-center gap-2 px-4 pt-3 pb-1" },
    el("h2", { id: "away-title", class: "text-sm font-semibold text-ink", text: "Finished while you were away" }),
    el("span", { class: "text-xs text-ink-faint", text: `· ${awayFor(s.away_s)}` }), close),
  el("div", { class: "px-4 pb-3 pt-1 space-y-3 max-h-[60vh] overflow-y-auto text-sm scrollbar-thin" }, parts),
  el("div", { class: "flex flex-wrap justify-end gap-2 px-4 py-2.5 border-t border-line bg-surface-2/50" }, bell, ok));
  tray.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.stopPropagation(); closeTray(); } });
  document.body.append(tray);
}

async function ping(reason) {
  if (pending) return;
  pending = true;
  try {
    const res = await api.post("/api/away/seen", { reason });
    if (res?.summary) showSummary(res.summary);
  } catch { /* offline or signed out: the next ping catches up */ } finally { pending = false; }
}

function beat(on) {
  clearInterval(timer);
  timer = on ? setInterval(() => { if (document.visibilityState === "visible") ping("heartbeat"); }, HEARTBEAT_MS) : null;
}

export function initAway(options = {}) {
  // Not before the legal notice is accepted / while the file check holds the app (nothing can be written there).
  if (!document.body.dataset.user || /^\/(legal|integrity)(\/|$)/.test(location.pathname)) return;
  hooks = options;
  const fromLogin = /\/(auth\/login|legal)(\b|$)/.test(document.referrer || "");
  if (document.visibilityState === "visible") { ping(fromLogin ? "login" : "load"); beat(true); }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") { ping("visible"); beat(true); } else beat(false);
  });
}
