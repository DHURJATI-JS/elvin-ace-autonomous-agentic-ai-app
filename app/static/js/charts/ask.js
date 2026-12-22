/*! Elvin Ace - charts/ask.js: the "Ask AI" box of a visualization. Questions and answers are stored with the chart
    (until it is deleted), answers stream live to every open device. */
import { api, qs } from "../core/api.js";
import { confirmDialog, el, timeAgo, toast } from "../core/ui.js";
import { on, onSync } from "../core/realtime.js";
import { setMarkdown } from "../core/md.js";
import { aiBusy } from "./jobs.js";

export function mountAsk({ root, vizId, limit = 200, suggestions = [] }) {
  const items = new Map(); // question id -> {data, node, answerEl, statusEl, text}
  const jobs = new Map(); // job id -> question id
  let next = 0;
  const list = el("div", { class: "space-y-3", "aria-live": "polite" });
  const more = el("button", { title: "Show older questions and answers", class: "btn btn-sm hidden", type: "button", text: "Load more questions" });
  const empty = el("p", { class: "text-sm text-ink-faint", text: "No questions yet - ask anything about this chart's data." });
  const box = el("textarea", { title: "Ask anything about the numbers of this chart", class: "input min-h-[76px]", rows: 3, maxlength: 2000, placeholder: "Ask about this data… e.g. Which month grew fastest?", "aria-label": "Question about the chart" });
  const send = el("button", { title: "Send the question. The answer uses only this chart's numbers", class: "btn btn-primary btn-sm", type: "submit", "data-ai-send": "", text: "Ask AI" });
  const counter = el("span", { class: "text-[11px] text-ink-faint" });
  const chips = el("div", { class: "flex flex-wrap gap-1.5" }, ...suggestions.map((s) => {
    const c = el("button", { title: "Use this question", class: "chip", type: "button", text: s });
    c.addEventListener("click", () => { box.value = s; box.focus(); });
    return c;
  }));
  const form = el("form", { class: "space-y-2" }, chips, box, el("div", { class: "flex items-center gap-2" }, counter, el("span", { class: "flex-1" }), send));
  root.replaceChildren(list, empty, more, form);

  function setCount() { counter.textContent = `${items.size}/${limit} stored`; empty.classList.toggle("hidden", items.size > 0); }

  function render(entry) {
    const { data } = entry;
    entry.statusEl.replaceChildren();
    if (data.status === "pending" || (data.status === "streaming" && !entry.text)) {
      entry.statusEl.append(el("span", { class: "typing", "aria-label": "AI is answering" }, el("span"), el("span"), el("span")));
    }
    if (data.status === "error") entry.statusEl.append(el("span", { class: "badge badge-warn", text: "not answered" }));
    const text = entry.text || data.answer || "";
    setMarkdown(entry.answerEl, text);
  }

  function add(data, { prepend = false } = {}) {
    if (items.has(data.id)) { update(data); return; }
    const answerEl = el("div", { class: "prose-chat text-[14px]" });
    const statusEl = el("div", { class: "mt-1" });
    const del = el("button", { title: "Delete this question and its answer", class: "btn-ghost btn-xs text-ink-faint", type: "button", "aria-label": "Delete this question", text: "Delete" });
    const node = el("article", { class: "rounded-2xl border border-line bg-surface-0/40 p-3 space-y-2 animate-rise" },
      el("div", { class: "flex items-start gap-2" },
        el("p", { class: "flex-1 font-medium text-ink whitespace-pre-line", text: data.question }),
        el("span", { class: "text-[11px] text-ink-faint shrink-0", text: timeAgo(data.created_at) }), del),
      answerEl, statusEl);
    const entry = { data, node, answerEl, statusEl, text: "" };
    del.addEventListener("click", async () => {
      if (!(await confirmDialog("Delete this question?", "The question and its answer are removed on every device.", { danger: true, okLabel: "Delete" }))) return;
      try { await api.del(`/api/viz/${vizId}/questions/${data.id}`); } catch (e) { toast(e.message, { level: "error" }); }
    });
    items.set(data.id, entry);
    if (data.job_id) jobs.set(data.job_id, data.id);
    if (prepend) list.prepend(node); else list.append(node);
    render(entry);
    setCount();
  }

  function update(data) {
    const entry = items.get(data.id);
    if (!entry) return;
    entry.data = { ...entry.data, ...data };
    if (data.job_id) jobs.set(data.job_id, data.id);
    if (data.status === "done" || data.status === "error") entry.text = "";
    render(entry);
  }

  async function load(reset) {
    if (next === null) return;
    try {
      const page = await api.get(`/api/viz/${vizId}/questions${qs({ offset: reset ? 0 : next, limit: 30 })}`);
      page.items.forEach((q) => add(q));
      next = page.next_offset ?? null;
      more.classList.toggle("hidden", next === null);
    } catch (e) { list.append(el("div", { class: "alert alert-error", text: `Could not load questions: ${e.message}` })); }
    setCount();
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    e.stopPropagation();
    const question = box.value.trim();
    if (question.length < 2) { box.focus(); return; }
    aiBusy(send, true, "Asking…");
    try {
      const q = await api.post(`/api/viz/${vizId}/questions`, { question });
      add(q);
      box.value = "";
      q.job_id && jobs.set(q.job_id, q.id);
    } catch (err) { toast(err.message, { level: "error", timeout: 7000 }); }
    finally { aiBusy(send, false); }
  });
  box.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) form.requestSubmit(); });
  more.addEventListener("click", () => load(false));

  const offs = [
    onSync("vizq", ({ action, id, data }) => {
      if (action === "delete") {
        const entry = items.get(id);
        if (entry) { entry.node.remove(); items.delete(id); setCount(); }
        return;
      }
      if (!data || data.viz_id !== vizId) return;
      if (action === "create") add(data); else update(data);
    }),
    on("job.delta", ({ job_id, delta }) => {
      const qid = jobs.get(job_id);
      const entry = qid && items.get(qid);
      if (!entry) return;
      entry.text += delta || "";
      entry.data.status = "streaming";
      render(entry);
    }),
  ];
  load(true);
  return { destroy: () => offs.forEach((off) => off()) };
}
