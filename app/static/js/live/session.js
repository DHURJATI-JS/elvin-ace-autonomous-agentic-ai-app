/*! Elvin Ace - live/session.js: one live-talk conversation over the normal chat pipeline.
    * a live session is an ordinary chat ("Live talk · <date>"), so it is stored, searchable and synced like any chat;
    * every turn is POST /api/chats/{id}/messages ({content, effort, images: [data URLs]}) - pictures go through the
      chat's own image handling (scan / re-encode), never a second upload path;
    * the reply streams from Socket.IO job.delta; it is split into sentences while it streams and each sentence is
      handed to the engine (synthesized two at a time, played in order);
    * barge-in / stop: the remaining speech is dropped and the reply's job is stopped (POST /api/chats/{id}/stop),
      the partial text is kept like in chat;
    * follow-up jobs of the same chat (e.g. "planner.continue" after an approval) are spoken too.
    Events (onEvent): chat, sent, reply_start, delta, step, provider, reply_done, stopped, error. */
import { api } from "../core/api.js";
import { on, onSync } from "../core/realtime.js";
import { state as shellState } from "../core/shell.js";
import { SentenceStream } from "../voice.js";
import { prefs } from "./engine.js";

const REPLY_KINDS = new Set(["chat.turn", "planner.continue"]);
export const PICTURE_QUESTION = "What do you see in this picture?";

export class LiveSession {
  constructor({ engine, onEvent = () => {}, effort = "medium" } = {}) {
    this.engine = engine;
    this.onEvent = onEvent;
    this.effort = effort;
    this.chatId = null;
    this.characterId = null;
    this.replies = new Map(); // job id -> {jobId, messageId, text, sentences, n, interrupted, done}
    this.current = null; // the reply being spoken
    this.offs = [];
  }

  emit(type, data = {}) {
    try { this.onEvent(type, data); } catch (err) { console.error(err); }
  }

  /* ------------------------------------------------------------------------------ the chat */
  /** Continue the last live chat if it still exists. */
  async restore() {
    const id = Number(prefs.get("chat", 0));
    if (!id) return null;
    try {
      const chat = await api.get(`/api/chats/${id}`);
      this.chatId = chat.id;
      this.characterId = chat.character_id || null;
      this.emit("chat", { chat });
      return chat;
    } catch {
      prefs.set("chat", null);
      return null;
    }
  }

  async ensureChat() {
    if (this.chatId) return this.chatId;
    const stamp = new Date().toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
    const chat = await api.post("/api/chats", { title: `Live talk · ${stamp}`, effort: this.effort });
    this.chatId = chat.id;
    prefs.set("chat", chat.id);
    if (this.characterId) await this.setCharacter(this.characterId).catch(() => {});
    this.emit("chat", { chat, created: true });
    return chat.id;
  }

  /** Start a fresh conversation (the old one stays in Chat). */
  newConversation() {
    this.stopReply({ quiet: true });
    this.chatId = null;
    this.replies.clear();
    prefs.set("chat", null);
    this.emit("chat", { chat: null });
  }

  async setCharacter(id) {
    this.characterId = id ? Number(id) : null;
    if (!this.chatId) return;
    await api.patch(`/api/chats/${this.chatId}`, { set_character: true, character_id: this.characterId });
  }

  /* ------------------------------------------------------------------------------ realtime */
  attach() {
    if (this.offs.length) return;
    const mine = (d) => !!this.chatId && Number(d?.chat_id) === Number(this.chatId);
    this.offs.push(on("job.start", (d) => {
      if (!mine(d) || !REPLY_KINDS.has(d.kind)) return;
      this.track(d.job_id);
      this.engine.setThinking(true);
    }));
    this.offs.push(on("job.delta", (d) => { if (mine(d)) this.onDelta(d); }));
    this.offs.push(on("job.done", (d) => { if (mine(d)) this.onDone(d); }));
    this.offs.push(on("job.provider", (d) => { if (mine(d)) this.emit("provider", d); }));
    this.offs.push(on("terminal", (line) => {
      if (line?.job_id && this.replies.has(line.job_id) && ["step", "warn", "error"].includes(line.level)) {
        this.emit("step", { jobId: line.job_id, message: line.message, level: line.level });
      }
    }));
    this.offs.push(onSync("message", (msg) => { // follow-up messages (after an approval) announce their job
      const m = msg.data;
      if (msg.action === "create" && m && mine(m) && m.role === "assistant" && m.job_id) this.track(m.job_id, m.id);
    }));
  }

  detach() {
    this.offs.forEach((off) => off());
    this.offs = [];
  }

  track(jobId, messageId = null) {
    let reply = this.replies.get(jobId);
    if (!reply) {
      reply = { jobId, messageId, text: "", sentences: new SentenceStream(28), n: 0, interrupted: false, done: false };
      this.replies.set(jobId, reply);
      if (this.replies.size > 40) this.replies.delete(this.replies.keys().next().value);
    } else if (messageId && !reply.messageId) reply.messageId = messageId;
    return reply;
  }

  running() {
    return [...this.replies.values()].some((r) => !r.done);
  }

  /* ------------------------------------------------------------------------------ turns */
  /** Send what the user said or typed (+ pictures as data URLs). Resolves the tracked reply. */
  async send(text, { images = [], source = "voice" } = {}) {
    const pictures = (images || []).filter((u) => typeof u === "string" && u.startsWith("data:image/")).slice(0, 6);
    const content = String(text || "").trim() || (pictures.length ? PICTURE_QUESTION : "");
    if (!content) return null;
    if (!shellState.queue.accepting) {
      const err = new Error("The AI queue is full - your words were not sent. Try again in a moment.");
      err.status = 429;
      throw err;
    }
    if (this.current && !this.current.done) await this.stopReply({ quiet: true }); // a new turn replaces the old reply
    else if (this.engine.speaking) this.engine.interrupt();
    await this.ensureChat();
    const res = await api.post(`/api/chats/${this.chatId}/messages`, { content, effort: this.effort, images: pictures });
    const reply = this.track(res.job_id, res.assistant_message?.id);
    this.engine.setThinking(true);
    this.emit("sent", { text: content, source, images: pictures, message: res.user_message, jobId: res.job_id });
    return reply;
  }

  onDelta(d) {
    const reply = this.track(d.job_id);
    if (reply.interrupted || reply.done) return;
    if (this.current !== reply) {
      this.current = reply;
      this.engine.beginReply();
      this.emit("reply_start", { jobId: reply.jobId });
    }
    reply.text += d.delta || "";
    this.emit("delta", { jobId: reply.jobId, text: reply.text });
    for (const sentence of reply.sentences.feed(d.delta || "")) this.say(reply, sentence);
  }

  say(reply, sentence) {
    reply.n += 1;
    this.engine.say(sentence, `${reply.jobId}:${reply.n}`);
  }

  async onDone(d) {
    if (!REPLY_KINDS.has(d.kind) && !this.replies.has(d.job_id)) return;
    const reply = this.track(d.job_id);
    if (reply.done) return;
    // Reconcile with the stored message: planner answers can be written without deltas, claims can be corrected.
    let final = null;
    try {
      const page = await api.get(`/api/chats/${this.chatId}/messages?limit=8`);
      final = page.items.find((m) => (reply.messageId ? m.id === reply.messageId : m.job_id === reply.jobId && m.role === "assistant")) || null;
    } catch { /* offline: speak what streamed */ }
    if (final && !reply.messageId) reply.messageId = final.id;
    const content = final?.content || "";
    if (!reply.interrupted && content && content !== reply.text) {
      if (content.startsWith(reply.text)) {
        if (this.current !== reply) {
          this.current = reply;
          this.engine.beginReply();
          this.emit("reply_start", { jobId: reply.jobId });
        }
        const extra = content.slice(reply.text.length);
        reply.text = content;
        this.emit("delta", { jobId: reply.jobId, text: reply.text });
        for (const sentence of reply.sentences.feed(extra)) this.say(reply, sentence);
      } else {
        reply.text = content; // corrected after streaming: shown, not spoken again
        this.emit("delta", { jobId: reply.jobId, text: reply.text, corrected: true });
      }
    }
    if (!reply.interrupted && this.current === reply) {
      for (const sentence of reply.sentences.flush()) this.say(reply, sentence);
      this.engine.endReply();
    }
    reply.done = true;
    this.engine.setThinking(this.running());
    this.emit("reply_done", { jobId: reply.jobId, text: reply.text, status: d.status, error: d.error, message: final,
      interrupted: reply.interrupted });
  }

  /**
   * Stop the AI: drop the remaining speech now and stop generating (the partial reply is kept, like Stop in chat).
   * Used for barge-in, Esc / the stop button, and before a new turn.
   */
  async stopReply({ quiet = false } = {}) {
    this.engine.interrupt();
    const active = [...this.replies.values()].filter((r) => !r.done);
    for (const reply of active) reply.interrupted = true;
    if (this.current) this.current.interrupted = true;
    if (active.length && this.chatId) {
      try { await api.post(`/api/chats/${this.chatId}/stop`, {}); } catch { /* already finished */ }
    }
    this.engine.setThinking(false);
    if (!quiet) this.emit("stopped", { replies: active.length });
  }

  /** The user barged in (confirmed): the rest of this reply is not spoken and its generation stops. */
  async bargedIn() {
    const reply = this.current;
    if (!reply || reply.interrupted) return;
    reply.interrupted = true;
    if (!reply.done && this.chatId) {
      try { await api.post(`/api/chats/${this.chatId}/stop`, {}); } catch { /* finished meanwhile */ }
    }
  }
}
