/*! Elvin Ace - chat-details.js: "Chat details" - exactly what was asked in a chat, and a summary whose depth the
    reader chooses with a slider (GET /api/chats/{id}/details?context=1-10). */
import { api, ApiError } from "./core/api.js";
import { el, dialog, timeAgo, debounce } from "./core/ui.js";
import { setMarkdown } from "./core/md.js";

const LEVELS = ["", "latest question only", "latest question and its topic", "recent messages", "recent messages", "recent messages",
  "more recent messages", "more recent messages", "whole chat in detail", "whole chat in detail", "whole chat, most detailed"];
const WHO = { client: "external app", admin: "you", assistant: "Elvin" };
let last = 3;

function requestItem(r) {
  return el("li", { class: "rounded-xl border border-line p-2.5" },
    el("div", { class: "mb-1 text-[11px] text-ink-faint", title: new Date(r.at).toLocaleString(), text: `#${r.message_id} · ${WHO[r.author] || r.author} · ${timeAgo(r.at)}` }),
    el("div", { class: "whitespace-pre-wrap break-words text-sm", text: r.text }));
}

function show(box, d, error = "") {
  const summary = el("div", { class: "prose-chat text-sm" });
  if (d.summary) setMarkdown(summary, d.summary);
  const covers = `Covers ${d.covers.messages} of ${d.covers.of} messages${d.truncated ? " - the chat is long, so parts of it were left out" : ""}.`;
  box.replaceChildren(
    error ? el("div", { class: "alert alert-warn text-sm", text: `${error} What was asked is below, exactly as written.` }) : "",
    d.topic ? el("p", { class: "text-sm" }, el("span", { class: "text-ink-muted", text: "Current topic: " }), el("strong", { text: d.topic })) : "",
    d.summary ? summary : "",
    d.open_points?.length ? el("div", {}, el("h3", { class: "text-sm font-semibold", text: "Still open" }),
      el("ul", { class: "list-disc pl-5 text-sm" }, d.open_points.map((p) => el("li", { text: p })))) : "",
    el("h3", { class: "text-sm font-semibold", text: `What was asked (${d.requests.length})` }),
    el("ol", { class: "space-y-2" }, d.requests.map(requestItem)),
    d.files?.length ? el("p", { class: "text-xs text-ink-muted", text: `Files: ${d.files.join(", ")}` }) : "",
    el("p", { class: "text-xs text-ink-faint", text: covers }));
}

export async function openChatDetails(chatId, title = "Chat") {
  const box = el("div", { class: "space-y-3", "aria-live": "polite" });
  const label = el("span", { class: "text-xs text-ink-muted" });
  const slider = el("input", { type: "range", min: 1, max: 10, step: 1, class: "flex-1 accent-brand-500", "aria-label": "How much of the chat the summary covers (1 = latest question, 10 = whole chat in detail)", title: "1 = the latest question only, 10 = the whole chat in detail" });
  slider.value = last;
  let run = 0;
  const load = async () => {
    const mine = ++run;
    label.textContent = `${slider.value} · ${LEVELS[slider.value]}`;
    box.replaceChildren(...[1, 2, 3].map(() => el("div", { class: "skeleton h-10" })));
    let d = null;
    let error = "";
    try { d = await api.get(`/api/chats/${chatId}/details?context=${slider.value}`); } catch (e) {
      if (e instanceof ApiError && e.body?.partial) { d = e.body.partial; error = e.message; } else error = e.message;
    }
    if (mine !== run) return; // the slider moved on meanwhile
    if (d) show(box, d, error); else box.replaceChildren(el("div", { class: "alert alert-error text-sm", text: error }));
  };
  slider.addEventListener("input", () => { last = Number(slider.value); label.textContent = `${slider.value} · ${LEVELS[slider.value]}`; });
  slider.addEventListener("change", debounce(load, 150));
  const shown = dialog({ title: `Chat details: ${title}`, wide: true,
    body: el("div", { class: "space-y-3" },
      el("label", { class: "flex flex-wrap items-center gap-3" }, el("span", { class: "label", text: "Context" }), slider, label), box),
    actions: [{ label: "Close", value: true }] });
  load();
  return shown;
}
