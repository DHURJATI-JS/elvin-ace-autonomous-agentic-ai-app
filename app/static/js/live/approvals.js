/*! Elvin Ace - live/approvals.js: the 5-second voice Accept / Decline layer of live talk (NEURONYX: a spoken task
    waits 5 s - "cancel" drops it - then an app-like Accept / Decline popup opens).
    When an approval for the live chat arrives, the live page asks first: a 5 s countdown with Accept / Decline and a
    spoken "cancel" / "no". After 5 s without a decision the shell's standard approval dialog (core/shell.js
    showApproval) takes over. It is an extra UX layer only - it never replaces the server-side approval:
    * every decision is POST /api/approvals/{id}, checked by the server (password / CONFIRM when required);
    * approvals that need a password or CONFIRM are always accepted in the standard dialog;
    * nothing is ever approved by a timeout or by voice (voice can only decline).
    The shell asks this module first through deferApproval() (core/shell.js), so load order does not matter. */
import { api } from "../core/api.js";
import { on } from "../core/realtime.js";
import { deferApproval, showApproval } from "../core/shell.js";

export const VOICE_WINDOW_MS = 5000;
let owner = null;
const claimed = new Map(); // approval id -> {approval, timer, handedOver}

/**
 * The live page takes the approvals of its chat: claimApprovals({chatId: () => id, onPrompt(a, {deadline}),
 * onSettled(a), always: () => bool}). always() = claim even while the tab is hidden (an XR session is presenting).
 * Returns a function that releases the claim.
 */
export function claimApprovals({ chatId, onPrompt, onSettled = () => {}, always = () => false, waitMs = VOICE_WINDOW_MS }) {
  const mine = { chatId, onPrompt, onSettled, always, waitMs };
  owner = mine;
  return () => { if (owner === mine) owner = null; };
}

function settled(a) {
  const entry = claimed.get(a.id);
  if (!entry) return;
  clearTimeout(entry.timer);
  claimed.delete(a.id);
  try { owner?.onSettled(a); } catch (err) { console.error(err); }
}

/** Called by the shell for every new pending approval: true = the live page asks first (the shell waits). */
function claim(a) {
  if (!a || !a.id) return false;
  if (claimed.has(a.id)) return true; // already in the live window: no second dialog for a repeated event
  if (!owner) return false;
  const chatId = Number(owner.chatId?.() || 0);
  if (!chatId || Number(a.chat_id) !== chatId) return false;
  if (document.visibilityState !== "visible" && !owner.always()) return false; // hidden tab: the shell notifies
  const approval = { ...a };
  claimed.set(approval.id, { approval, timer: setTimeout(() => handOver(approval.id), owner.waitMs), handedOver: false });
  try {
    owner.onPrompt(approval, { deadline: performance.now() + owner.waitMs, waitMs: owner.waitMs });
  } catch (err) {
    console.error(err);
    handOver(approval.id);
  }
  return true;
}
deferApproval(claim);

on("approval", (a) => {
  if (a && a.id && a.status !== "pending" && claimed.has(a.id)) settled(a); // decided here, elsewhere, or expired
});

/** The standard approval dialog, now (it handles password / CONFIRM and retries). */
export function handOver(id) {
  const entry = claimed.get(id);
  if (!entry || entry.handedOver) return;
  clearTimeout(entry.timer);
  entry.handedOver = true;
  showApproval(entry.approval);
}

/** Is this approval still waiting for a decision on this page? */
export function isClaimed(id) { return claimed.has(id); }

/**
 * Decide from the live window (a click, or a spoken "cancel" for approve=false). Approving something that needs a
 * password or CONFIRM opens the standard dialog instead. Resolves {ok, status?, reason?, message?}.
 */
export async function decide(id, approve) {
  const entry = claimed.get(id);
  if (!entry) return { ok: false, reason: "gone" };
  const a = entry.approval;
  if (approve && (a.requires_password || a.double_confirm)) {
    handOver(id);
    return { ok: false, reason: "dialog" };
  }
  clearTimeout(entry.timer);
  try {
    const res = await api.post(`/api/approvals/${id}`, { approve: !!approve, password: "", confirm_text: "" });
    settled({ ...a, ...res });
    return { ok: true, status: res.status };
  } catch (err) {
    if (err.status === 409 || err.status === 404) {
      settled({ ...a, status: "gone" });
      return { ok: false, reason: "gone", message: err.message };
    }
    handOver(id); // anything else: the standard dialog takes over, nothing was decided
    return { ok: false, reason: "error", message: err.message };
  }
}
