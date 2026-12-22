/*! Elvin Ace - question_card.js: the poll card of a clarifying question (meta.question, app/services/clarify.py).
    Elvin asks one short question when it cannot decide and a wrong guess would matter: pick one of the 2-4 answers, or
    "Other" and write your own, then Send. The answer becomes your message and the task goes on from where it stopped.
    Arrow keys move between the answers, Enter sends. Answering in the chat box ("the office one") works as well.
    chat.js: if (meta.question) container.append(questionCard(meta.question, { chatId, messageId, onAnswered })); */
import { api } from "../core/api.js";
import { el, toast } from "../core/ui.js";
import { state as shellState } from "../core/shell.js";

const MAX_CHARS = 1000; // clarify.ANSWER_CHARS
const OTHER = "other";
const open = new Map(); // question id -> its card: a repaint of the message keeps what was picked or typed
const PICKED = ["border-brand-500", "bg-brand-500/10"];
const PLAIN = "border-line"; // (never together with PICKED: it comes later in the style sheet and would win)
const ROW = "flex items-start gap-2 rounded-xl border p-3";

function optionText(label, description) {
  return el("span", { class: "min-w-0 flex-1" },
    el("span", { class: "block text-[13px] font-medium break-words", text: label }),
    description ? el("span", { class: "block text-xs text-ink-muted break-words", text: description }) : null);
}

function shell(tag, attrs, badgeText, badgeTone, ...children) {
  return el(tag, { class: "mt-2 card p-3 border-l-4 border-l-brand-500", ...attrs },
    el("div", { class: "flex flex-wrap items-center gap-2" },
      el("span", { class: "font-medium text-sm", text: "Your answer" }),
      el("span", { class: `badge ${badgeTone}`.trim(), role: "status", text: badgeText })),
    ...children);
}

/* Answered (here, on another device or in the chat box) or no longer needed: what was offered and what it was. */
function closedCard(question) {
  const answer = question.answer || {};
  const dropped = question.status === "dropped";
  const rows = (question.options || []).map((o) => {
    const chosen = !dropped && o.id === answer.option;
    return el("div", { class: `${ROW} ${chosen ? PICKED.join(" ") : `${PLAIN} opacity-60`}`, title: chosen ? "Your answer" : "Not chosen" },
      el("span", { class: "size-4 shrink-0 text-brand-400", "aria-hidden": "true", text: chosen ? "✓" : "" }), optionText(o.label, o.description));
  });
  const own = !dropped && !answer.option && answer.text
    ? el("div", { class: `${ROW} ${PICKED.join(" ")}`, title: "Your answer, in your own words" },
      el("span", { class: "size-4 shrink-0 text-brand-400", "aria-hidden": "true", text: "✓" }), optionText(answer.text, "in your own words")) : null;
  return shell("div", { dataset: { question: question.id } }, dropped ? "not needed any more" : "answered", dropped ? "" : "badge-ok",
    el("div", { class: "mt-2 space-y-1.5" }, rows, own));
}

function openCard(question, { chatId, messageId, onAnswered }) {
  const name = `question-${question.id}`;
  const own = el("textarea", { class: "input w-full resize-y", rows: "2", maxlength: String(MAX_CHARS), "aria-label": "Your own answer",
    placeholder: "Write your answer, or explain what you want…", title: "Your own answer - Enter sends it, Shift+Enter starts a new line" });
  const ownBox = el("div", { class: "mt-2 hidden" }, own);
  const radio = (value) => el("input", { type: "radio", name, value, class: "mt-0.5 size-4 shrink-0 cursor-pointer accent-brand-500" });
  const row = (value, label, description, title) => el("label", { class: `${ROW} ${PLAIN} cursor-pointer transition hover:bg-surface-2`, title },
    radio(value), optionText(label, description));
  const list = el("fieldset", { class: "mt-2 space-y-1.5" },
    el("legend", { class: "sr-only", text: question.text }),
    (question.options || []).map((o) => row(o.id, o.label, o.description, `Answer “${o.label}”${o.description ? ` - ${o.description}` : ""}`)),
    row(OTHER, "Other", "Write your own answer or explain it", "None of these: write your own answer"));
  const sendTitle = "Send your answer - Elvin carries on with what you asked for";
  const sendBtn = el("button", { class: "btn btn-primary btn-sm", type: "submit", dataset: { aiSend: "", title: sendTitle }, title: sendTitle,
    text: "Send answer" });
  sendBtn.disabled = !shellState.queue.accepting;
  const node = shell("form", { dataset: { question: question.id }, "aria-label": `Elvin asks: ${question.text}` }, "waiting for you", "badge-warn",
    list, ownBox,
    el("div", { class: "mt-2 flex flex-wrap items-center gap-2" }, sendBtn,
      el("span", { class: "text-[11px] text-ink-faint", text: "or just answer in the chat box" })));

  const chosen = () => list.querySelector("input:checked")?.value || "";
  const refresh = () => {
    list.querySelectorAll("label").forEach((label) => {
      const { checked } = label.querySelector("input");
      PICKED.forEach((name) => label.classList.toggle(name, checked));
      label.classList.toggle(PLAIN, !checked);
    });
    ownBox.classList.toggle("hidden", chosen() !== OTHER);
  };
  list.addEventListener("change", () => { refresh(); if (chosen() === OTHER) own.focus(); });
  own.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); node.requestSubmit(); }
  });

  node.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (sendBtn.dataset.localBusy) return;
    const value = chosen();
    const text = own.value.trim();
    if (!value) { toast("Pick an answer first, or choose Other and write your own.", { level: "warn" }); list.querySelector("input")?.focus(); return; }
    if (value === OTHER && !text) { toast("Write your answer first.", { level: "warn" }); own.focus(); return; }
    if (!shellState.queue.accepting) { toast("The AI queue is full - send your answer as soon as a worker is free.", { level: "warn", title: "Busy" }); return; }
    sendBtn.dataset.localBusy = "1"; // (shell.js keeps it disabled while the answer is on its way)
    sendBtn.disabled = true;
    try {
      const res = await api.post(`/api/chats/${chatId}/messages/${messageId}/answer`, value === OTHER ? { text } : { option: value });
      open.delete(question.id);
      if (node.isConnected) node.replaceWith(closedCard(res.question));
      onAnswered?.(res);
    } catch (err) {
      toast(err.message, { level: err.status === 429 ? "warn" : "error", title: err.status === 429 ? "Busy" : "Not sent" });
    } finally {
      delete sendBtn.dataset.localBusy;
      sendBtn.disabled = !shellState.queue.accepting;
    }
  });
  return node;
}

/** The card of ``meta.question`` (public part: id, text, why, options, status, answer). Returns a DOM node. */
export function questionCard(question, options) {
  if (question.status !== "open") { open.delete(question.id); return closedCard(question); }
  if (!open.has(question.id)) open.set(question.id, openCard(question, options));
  return open.get(question.id);
}

/** For the user's message that answers a question: a small note that says which one (null for other messages). */
export function answerNote(meta) {
  const asked = meta?.answer_to?.question;
  return asked ? el("span", { class: "min-w-0 opacity-70 break-words", title: `Your answer to “${asked}”`, text: `↩ ${asked}` }) : null;
}
