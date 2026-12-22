/*! Elvin Ace - live talk page (NEURONYX "Live talk", rebuilt on Elvin's voice + chat APIs):
    orb visualizer with listening / hearing / thinking / speaking states, transcript, open mic or push-to-talk,
    "mic while Elvin speaks" modes, barge-in, sentence-by-sentence speech, camera snapshots / screenshots / pictures
    for the AI, and the 5-second voice Accept / Decline window in front of every approval of this conversation.
    Audio: js/live/engine.js · conversation: js/live/session.js · approvals: js/live/approvals.js. */
import { api } from "../core/api.js";
import { $, el, toast } from "../core/ui.js";
import { setMarkdown } from "../core/md.js";
import { labelDefaultVoice, speakableText } from "../voice.js";
import { imageToDataUrl, takePhoto, takeScreenshot } from "../capture.js";
import { DUPLEX_LABELS, DUPLEX_MODES, LiveEngine, MIC_MODE_LABELS, prefs } from "../live/engine.js";
import { LiveSession } from "../live/session.js";
import { claimApprovals, decide, handOver } from "../live/approvals.js";
import { isCancel } from "../live/echo.js";
import { Orb } from "../live/visuals.js";

const root = $("#live-root");
const config = JSON.parse(root.dataset.config || "{}");
const els = {
  canvas: $("#live-orb"), state: $("#live-state"), start: $("#live-start"), startOn: $("#live-start-on"), startOff: $("#live-start-off"),
  stop: $("#live-stop"), mute: $("#live-mute"), ptt: $("#live-ptt"), conn: $("#live-conn-text"), connDot: $("#live-conn-dot"),
  stt: $("#live-stt"), tts: $("#live-tts"), model: $("#live-model"), userCaption: $("#live-user-caption"), aiCaption: $("#live-ai-caption"),
  log: $("#live-log"), openChat: $("#live-open-chat"), newChat: $("#live-new"), mode: $("#live-mode"), duplex: $("#live-duplex"),
  voiceOut: $("#live-voice-out"), effort: $("#live-effort"), character: $("#live-character"), form: $("#live-type"), text: $("#live-text"),
  camera: $("#live-camera"), screenshot: $("#live-screenshot"), attach: $("#live-attach"), file: $("#live-file"), pictures: $("#live-pictures"),
  pictureHint: $("#live-picture-hint"), ask: $("#live-ask"), stage: $("#live-stage"),
  approval: $("#live-approval"), ring: $("#live-ring"), approvalTitle: $("#live-approval-title"), approvalSummary: $("#live-approval-summary"),
  approvalRisk: $("#live-approval-risk"), approvalKind: $("#live-approval-kind"), approvalSeconds: $("#live-approval-seconds"),
  approvalHint: $("#live-approval-hint"), approvalAccept: $("#live-approval-accept"), approvalDecline: $("#live-approval-decline"),
  approvalReview: $("#live-approval-review"),
};
const STATE_TEXT = {
  idle: "Press start (or S) and allow the microphone",
  connecting: "Starting the microphone…",
  listening: "Listening - just talk",
  hearing: "Hearing you…",
  transcribing: "Transcribing…",
  thinking: "Thinking…",
  muted: "Microphone muted (M to unmute)",
  error: "Something went wrong",
};
const SPEAKING_TEXT = {
  smart: "Speaking - talk over me to interrupt",
  ignore: "Speaking - your mic is ignored until I finish (Esc stops me)",
  headphones: "Speaking - just talk to interrupt",
};
const RISK_BADGE = { low: "badge-ok", medium: "badge-warn", high: "badge-bad", critical: "badge-bad" };
const MAX_PICTURES = Number(config.limits?.images_per_turn) || 6;
const CIRCUMFERENCE = 125.66;
const isTyping = (t) => !!t && (t.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName));

let engine = null;
let session = null;
let pictures = []; // [{id, url}]
let aiItem = null;
let stepText = "";
let characters = [];
let lastKey = null;
let ttsWarned = false;

/* ------------------------------------------------------------------------------ settings */
els.mode.value = MIC_MODE_LABELS[prefs.get("mode", "vad")] ? prefs.get("mode", "vad") : "vad";
els.duplex.value = DUPLEX_MODES.includes(prefs.get("duplex", "smart")) ? prefs.get("duplex", "smart") : "smart";
els.voiceOut.value = prefs.get("voice", "on") === "off" ? "off" : "on";
if ((config.efforts || []).includes(prefs.get("effort", ""))) els.effort.value = prefs.get("effort", "medium");

const orb = new Orb(els.canvas, { levels: () => (engine ? engine.levels() : { mic: 0, out: 0 }) });

function makeEngine() {
  return new LiveEngine({ mode: els.mode.value, duplex: els.duplex.value, chatId: () => session?.chatId, onEvent: onEngine });
}
engine = makeEngine();
session = new LiveSession({ engine, onEvent: onSession, effort: els.effort.value });
session.attach();

/* ------------------------------------------------------------------------------ transcript */
function log(kind, text, { images = [] } = {}) {
  const cls = {
    user: "ml-6 rounded-xl rounded-tr-sm bg-brand-500/12 px-3 py-2 text-ink",
    ai: "mr-6 rounded-xl rounded-tl-sm border border-line bg-surface-2/60 px-3 py-2 text-ink",
    sys: "text-[11.5px] text-ink-faint",
  }[kind];
  const item = el("li", { class: cls, dataset: { kind } });
  const body = el("div", { class: kind === "ai" ? "prose-chat !text-[13px]" : "whitespace-pre-wrap break-words" });
  if (kind === "ai") setMarkdown(body, text);
  else body.textContent = text;
  item.append(body);
  if (images.length) {
    item.append(el("div", { class: "mt-1.5 flex flex-wrap gap-1.5" },
      images.map((url) => el("img", { src: url, alt: "Picture sent to the AI", class: "size-12 rounded-md border border-line object-cover" }))));
  }
  els.log.append(item);
  while (els.log.childElementCount > 200) els.log.firstElementChild.remove();
  els.log.scrollTop = els.log.scrollHeight;
  return { item, body };
}

function setAiText(text) {
  const plain = speakableText(text);
  els.aiCaption.textContent = plain.length > 420 ? `…${plain.slice(-420)}` : plain;
  if (aiItem) setMarkdown(aiItem.body, text || "…");
  els.log.scrollTop = els.log.scrollHeight;
}

/* ------------------------------------------------------------------------------ state */
function setConn(state) {
  const live = !["idle", "connecting", "error"].includes(state);
  els.conn.textContent = state === "idle" ? "offline" : state === "connecting" ? "starting…" : "live";
  els.connDot.dataset.state = live ? (state === "speaking" || state === "thinking" ? "busy" : "idle") : "down";
}

function showState(state) {
  orb.setState(state);
  root.dataset.state = state;
  setConn(state);
  let text = state === "speaking" ? SPEAKING_TEXT[els.duplex.value] : STATE_TEXT[state] || state;
  if (state === "listening" && els.mode.value === "ptt") text = "Hold Space or the button to talk";
  if (state === "thinking" && stepText) text = `Thinking… ${stepText}`;
  els.state.textContent = text;
}

function setControls(live) {
  els.startOn.classList.toggle("hidden", live);
  els.startOff.classList.toggle("hidden", !live);
  els.start.setAttribute("aria-label", live ? "End live talk" : "Start live talk");
  els.start.classList.toggle("ring-4", live);
  els.start.classList.toggle("ring-brand-500/30", live);
  els.mute.disabled = !live;
  els.stop.disabled = !live;
  els.ptt.disabled = !live;
  els.ptt.classList.toggle("hidden", els.mode.value !== "ptt");
}

function setMuteButton(muted) {
  els.mute.setAttribute("aria-pressed", String(muted));
  els.mute.lastElementChild.textContent = muted ? "Unmute" : "Mute";
  els.mute.classList.toggle("text-bad", muted);
}

/* ------------------------------------------------------------------------------ engine events */
function onEngine(type, msg) {
  switch (type) {
    case "state":
      showState(msg.state);
      break;
    case "ready":
      log("sys", msg.mic ? `Live talk started - ${msg.stt === "server" ? "Whisper turbo" : msg.stt === "browser" ? "the browser's speech recognition" : "no speech recognition (type instead)"} is listening.` : "Live talk started without a microphone - type to talk.");
      if (msg.worklet) root.dataset.worklet = "loaded";
      break;
    case "worklet":
      root.dataset.worklet = "loaded";
      break;
    case "stt":
      els.stt.textContent = `speech-to-text: ${msg.mode === "server" ? "Whisper" : msg.mode === "browser" ? "browser" : "none"}`;
      els.stt.classList.toggle("badge-warn", msg.mode !== "server");
      if (msg.mode === "browser" && msg.lost) {
        toast("Whisper turbo is unavailable - the browser's speech recognition is listening now. Please say that again.", { level: "warn", title: "Speech recognition" });
        log("sys", "Whisper turbo went offline - switched to the browser's speech recognition (say that again).");
      } else if (msg.mode === "none" && msg.lost) {
        toast("Whisper turbo is unavailable and this browser has no speech recognition - type instead.", { level: "warn" });
      }
      break;
    case "tts":
      els.tts.textContent = `voice: ${msg.engine === "kokoro" ? "Kokoro" : msg.engine === "clone" ? "cloned" : msg.engine}`;
      els.tts.classList.toggle("badge-warn", msg.engine === "browser");
      if (msg.engine === "browser" && !ttsWarned) {
        ttsWarned = true;
        toast("No server voice is reachable - the browser voice speaks instead.", { level: "info", timeout: 3500 });
      }
      break;
    case "interim":
      els.userCaption.textContent = msg.text;
      break;
    case "speech":
      if (msg.active && !els.userCaption.textContent) els.userCaption.textContent = "…";
      break;
    case "transcript":
      onTranscript(msg);
      break;
    case "barge_in":
      if (msg.soft) els.state.textContent = "You're talking over me - lowering my voice…";
      else if (msg.confirmed) {
        els.aiCaption.textContent = "";
        session.bargedIn();
        log("sys", "(interrupted)");
      }
      break;
    case "barge_cancelled":
      if (msg.reason === "echo") log("sys", "(false alarm: that was my own voice - carrying on)");
      break;
    case "discarded":
      log("sys", "(ignored what you said while Elvin was speaking)");
      break;
    case "echo_hint":
      log("sys", "Elvin keeps hearing its own voice through your speakers. Use headphones, or set “mic while Elvin speaks” to “ignore every voice” (D).");
      toast("Elvin hears itself - try headphones or “ignore every voice” (D).", { level: "warn", timeout: 7000 });
      break;
    case "error":
      if (msg.code === "mic" || msg.code === "no_stt") log("sys", msg.message);
      toast(msg.message || "Live talk error", { level: msg.code === "stt" ? "error" : "warn", title: "Live talk" });
      break;
    default:
      break;
  }
}

/* Everything the user said (already echo-checked by the engine). */
async function onTranscript(msg) {
  if (msg.empty) {
    if (engine.state === "listening") els.state.textContent = "Didn't catch that - try again";
    els.userCaption.textContent = "";
    return;
  }
  if (msg.ignored) {
    if (msg.why === "echo") log("sys", `(ignored “${msg.text.slice(0, 60)}” - that was Elvin's own voice through the speakers)`);
    else if (msg.why === "ai_speaking") log("sys", "(mic ignored while Elvin was speaking)");
    else if (msg.why === "backchannel") els.state.textContent = `Heard “${msg.text}” - carrying on`;
    els.userCaption.textContent = "";
    return;
  }
  const text = msg.text.trim();
  els.userCaption.textContent = text;
  if (asking && isCancel(text)) { // a spoken "cancel" / "no" declines the waiting approval (voice never approves)
    log("user", text);
    declinePrompt("by voice");
    return;
  }
  if (isCancel(text) && (msg.overlap || session.running())) {
    log("user", text);
    await session.stopReply();
    return;
  }
  await sendTurn(text, "voice");
}

async function sendTurn(text, source) {
  const images = pictures.map((p) => p.url);
  try {
    await session.send(text, { images, source });
    pictures = [];
    renderPictures();
    return true;
  } catch (err) {
    const busy = err.status === 429;
    toast(err.message, { level: busy ? "warn" : "error", title: busy ? "Busy" : "Not sent" });
    log("sys", `Not sent: ${err.message}`);
    return false;
  }
}

/* ------------------------------------------------------------------------------ session events */
function onSession(type, msg) {
  switch (type) {
    case "chat":
      els.openChat.href = msg.chat ? `/chat/${msg.chat.id}` : "/chat";
      if (msg.created) log("sys", "New conversation - it is saved in Chat like any other.");
      break;
    case "sent":
      log("user", msg.text, { images: msg.images });
      break;
    case "reply_start":
      stepText = "";
      els.aiCaption.textContent = "";
      aiItem = log("ai", "…");
      break;
    case "delta":
      if (!aiItem) aiItem = log("ai", "…");
      setAiText(msg.text);
      break;
    case "step":
      stepText = msg.message ? `· ${msg.message.slice(0, 80)}` : "";
      if (engine.state === "thinking") showState("thinking");
      break;
    case "provider":
      els.model.classList.remove("hidden");
      els.model.textContent = { gateway: "Gemma · gateway", docker_gemma: "Gemma · Docker", claude: "Claude" }[msg.provider] || msg.provider || "model";
      els.model.classList.toggle("badge-warn", !!msg.fallback);
      break;
    case "reply_done":
      stepText = "";
      if (!aiItem && !msg.text && msg.status === "failed") { // failed before a single word streamed
        log("sys", `⚠ ${msg.error || "The reply failed - try again."}`);
        toast(msg.error || "The reply failed - try again.", { level: "error", title: "Live talk" });
      }
      if (aiItem && !msg.text) aiItem.body.textContent = msg.status === "failed" ? `(the reply failed: ${msg.error || "error"})` : "(no answer)";
      if (aiItem && msg.interrupted) aiItem.item.append(el("div", { class: "mt-1 text-[11px] text-ink-faint", text: "(interrupted)" }));
      aiItem = null;
      break;
    case "stopped":
      log("sys", "(stopped)");
      break;
    default:
      break;
  }
}

/* ------------------------------------------------------------------------------ start / stop */
async function startSession() {
  if (!engine.stopped) return;
  setControls(true);
  setMuteButton(false);
  engine.setVoiceOutput(els.voiceOut.value !== "off");
  try {
    await engine.start();
  } catch (err) {
    toast(err.message || String(err), { level: "error", title: "Live talk" });
    endSession();
  }
}

function endSession() {
  hidePrompt();
  engine.stop();
  setControls(false);
  showState("idle");
  els.userCaption.textContent = "";
}

const toggleSession = () => (engine.stopped ? startSession() : endSession());

function toggleMute() {
  if (engine.stopped) return;
  engine.setMuted(!engine.muted);
  setMuteButton(engine.muted);
}

function stopTalking() {
  session.stopReply();
}

function setMode(mode, announce = false) {
  els.mode.value = mode === "ptt" ? "ptt" : "vad";
  prefs.set("mode", els.mode.value);
  engine.setMode(els.mode.value);
  els.ptt.classList.toggle("hidden", els.mode.value !== "ptt");
  showState(engine.state);
  if (announce) toast(`Microphone: ${MIC_MODE_LABELS[els.mode.value]}`, { level: "info", timeout: 2200 });
}

function setDuplex(mode, announce = false) {
  els.duplex.value = DUPLEX_MODES.includes(mode) ? mode : "smart";
  prefs.set("duplex", els.duplex.value);
  engine.setDuplex(els.duplex.value);
  if (engine.state === "speaking") showState("speaking");
  if (announce) toast(`Mic while Elvin speaks: ${DUPLEX_LABELS[els.duplex.value]}`, { level: "info", timeout: 2600 });
}

function setVoice(on, announce = false) {
  els.voiceOut.value = on ? "on" : "off";
  prefs.set("voice", els.voiceOut.value);
  engine.setVoiceOutput(on);
  if (announce) toast(on ? "Elvin speaks its replies" : "Captions only", { level: "info", timeout: 2000 });
}

/* ------------------------------------------------------------------------------ pictures */
function renderPictures() {
  els.pictures.replaceChildren(...pictures.map((p) => {
    const remove = el("button", { type: "button", class: "absolute -right-1.5 -top-1.5 grid size-5 place-items-center rounded-full bg-surface-3 text-[11px] text-ink shadow hover:bg-bad hover:text-white", "aria-label": "Remove this picture" }, "✕");
    remove.addEventListener("click", () => {
      pictures = pictures.filter((x) => x.id !== p.id);
      renderPictures();
    });
    return el("div", { class: "relative" }, el("img", { src: p.url, alt: "Picture for the AI", class: "size-16 rounded-lg border border-line object-cover" }), remove);
  }));
  const any = pictures.length > 0;
  els.pictures.classList.toggle("hidden", !any);
  els.pictures.classList.toggle("flex", any);
  els.pictureHint.classList.toggle("hidden", !any);
  els.pictureHint.classList.toggle("flex", any);
}

const pictureBytes = (url) => Math.floor((url.length - url.indexOf(",") - 1) * 0.75); // decoded size of a data URL

function addPicture(url) {
  if (!url) return false;
  if (pictures.length >= MAX_PICTURES) {
    toast(`At most ${MAX_PICTURES} pictures per message.`, { level: "warn" });
    return false;
  }
  const mb = 1024 * 1024;
  const perPicture = (Number(config.limits?.picture_mb) || 8) * mb;
  const perMessage = (Number(config.limits?.pictures_total_mb) || 16) * mb;
  if (pictureBytes(url) > perPicture || pictures.reduce((sum, p) => sum + pictureBytes(p.url), pictureBytes(url)) > perMessage) {
    toast(`Pictures may be at most ${perPicture / mb} MB each and ${perMessage / mb} MB together - send these first.`, { level: "warn" });
    return false;
  }
  pictures.push({ id: `${Date.now()}-${Math.random()}`, url });
  renderPictures();
  return true;
}

async function addFiles(files) {
  const list = [...(files || [])].filter((f) => f.type?.startsWith("image/") && f.size < 20e6);
  for (const file of list.slice(0, MAX_PICTURES - pictures.length)) {
    try { addPicture(await imageToDataUrl(file)); } catch { toast(`“${file.name}” could not be read as a picture.`, { level: "warn" }); }
  }
}

async function camera() {
  const url = await takePhoto();
  if (url && addPicture(url)) toast("The AI sees it with the next thing you say or type.", { level: "info", timeout: 2400 });
}

async function screenshot() {
  const url = await takeScreenshot({ title: "Screenshot for the AI" });
  if (url && addPicture(url)) toast("The AI sees it with the next thing you say or type.", { level: "info", timeout: 2400 });
}

/* ------------------------------------------------------------------------------ approvals (5-second window) */
let asking = null; // {approval, deadline, waitMs, frame}
const waiting = [];

function showPrompt(approval, { deadline, waitMs }) {
  if (asking) { waiting.push({ approval, deadline, waitMs }); return; }
  asking = { approval, deadline, waitMs, frame: 0 };
  els.approvalTitle.textContent = approval.title || "Approval needed";
  els.approvalSummary.textContent = speakableText(approval.summary || "").slice(0, 280);
  els.approvalRisk.textContent = `risk: ${approval.risk || "medium"}`;
  els.approvalRisk.className = `badge ${RISK_BADGE[approval.risk] || "badge-warn"}`;
  els.approvalKind.textContent = approval.kind || "";
  els.approvalKind.classList.toggle("hidden", !approval.kind);
  const typed = approval.requires_password || approval.double_confirm;
  els.approvalAccept.textContent = typed ? "Accept…" : "Accept";
  els.approvalAccept.title = typed ? "This one needs your password / CONFIRM: the approval dialog opens" : "Approve and run it";
  els.approval.classList.remove("hidden");
  log("sys", `⚑ Approval needed: ${approval.title}. Say “cancel” to decline.`);
  if (engine.voiceOut && !engine.stopped && !session.running()) { // a running reply announces it itself
    engine.say("This needs your approval.", `approval:${approval.id}`);
    engine.endReply();
  }
  const tick = () => {
    if (!asking || asking.approval.id !== approval.id) return;
    const left = Math.max(0, asking.deadline - performance.now());
    els.approvalSeconds.textContent = (left / 1000).toFixed(1);
    els.ring.setAttribute("stroke-dashoffset", String(CIRCUMFERENCE * (1 - left / asking.waitMs)));
    if (left > 0) asking.frame = requestAnimationFrame(tick);
    else hidePrompt(); // the standard approval dialog has taken over (approvals.js)
  };
  tick();
}

function hidePrompt() {
  if (asking) cancelAnimationFrame(asking.frame);
  asking = null;
  els.approval.classList.add("hidden");
  const next = waiting.shift();
  if (next) showPrompt(next.approval, { deadline: Math.max(next.deadline, performance.now() + 1500), waitMs: next.waitMs });
}

async function declinePrompt(how = "") {
  if (!asking) return;
  const { approval } = asking;
  hidePrompt();
  if (how) log("sys", `(declining ${how})`);
  const res = await decide(approval.id, false);
  if (res.reason === "gone") log("sys", `“${approval.title}” was already decided.`);
}

async function acceptPrompt() {
  if (!asking) return;
  const { approval } = asking;
  hidePrompt();
  const res = await decide(approval.id, true); // password / CONFIRM approvals open the standard dialog instead
  if (res.reason === "error") toast(res.message || "The approval failed - the dialog asks again.", { level: "error" });
}

claimApprovals({
  chatId: () => session.chatId,
  onPrompt: showPrompt,
  onSettled: (a) => {
    if (asking?.approval.id === a.id) hidePrompt();
    const i = waiting.findIndex((w) => w.approval.id === a.id);
    if (i >= 0) waiting.splice(i, 1);
    if (["approved", "executed"].includes(a.status)) log("sys", `✓ Approved: ${a.title}`);
    else if (a.status === "declined") log("sys", `✕ Declined: ${a.title} - nothing was done.`);
    else if (a.status === "failed") log("sys", `✓ Approved: ${a.title} (but it failed - see Chat).`);
    else if (a.status === "expired") log("sys", `“${a.title}” expired.`);
  },
});

/* ------------------------------------------------------------------------------ characters + history */
async function loadCharacters() {
  try {
    const page = await api.get("/api/characters?limit=100");
    characters = page.items || [];
    els.character.append(...characters.map((c) => el("option", { value: String(c.id), text: c.name })));
    labelDefaultVoice(els.character, characters);
  } catch { /* characters module unavailable */ }
}

function applyCharacter(id) {
  const c = characters.find((x) => x.id === Number(id));
  els.character.value = c ? String(c.id) : "";
  orb.setCharacter({ name: c ? c.name : "Ace", photoUrl: c?.avatar_url || null });
}

async function loadHistory() {
  const chat = await session.restore();
  if (!chat) return;
  applyCharacter(chat.character_id);
  try {
    const page = await api.get(`/api/chats/${chat.id}/messages?limit=6`);
    for (const m of page.items) {
      if (m.role === "user") log("user", m.content, { images: m.meta?.images || [] });
      else if (m.role === "assistant" && m.content) log("ai", m.content);
    }
    if (page.items.length) log("sys", `Continuing “${chat.title}”. Press New for a fresh conversation.`);
  } catch { /* fine without history */ }
}

/* ------------------------------------------------------------------------------ wiring */
els.start.addEventListener("click", toggleSession);
els.stop.addEventListener("click", stopTalking);
els.mute.addEventListener("click", toggleMute);
els.mode.addEventListener("change", () => setMode(els.mode.value));
els.duplex.addEventListener("change", () => setDuplex(els.duplex.value));
els.voiceOut.addEventListener("change", () => setVoice(els.voiceOut.value !== "off"));
els.effort.addEventListener("change", () => {
  session.effort = els.effort.value;
  prefs.set("effort", els.effort.value);
});
els.character.addEventListener("change", async () => {
  applyCharacter(els.character.value);
  try { await session.setCharacter(els.character.value ? Number(els.character.value) : null); } catch (err) { toast(err.message, { level: "error" }); }
});
els.newChat.addEventListener("click", () => {
  session.newConversation();
  els.log.replaceChildren();
  els.aiCaption.textContent = "";
  els.userCaption.textContent = "";
  log("sys", "A new conversation starts with the next thing you say.");
});
els.form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = els.text.value.trim();
  if (!text && !pictures.length) return;
  els.text.value = "";
  if (!(await sendTurn(text, "typed"))) els.text.value = text;
});
els.ask.addEventListener("click", () => sendTurn(els.text.value.trim(), "typed").then((ok) => { if (ok) els.text.value = ""; }));
els.camera.addEventListener("click", camera);
els.screenshot.addEventListener("click", screenshot);
els.attach.addEventListener("click", () => els.file.click());
els.file.addEventListener("change", () => {
  addFiles(els.file.files);
  els.file.value = "";
});
els.approvalAccept.addEventListener("click", acceptPrompt);
els.approvalDecline.addEventListener("click", () => declinePrompt());
els.approvalReview.addEventListener("click", () => {
  if (!asking) return;
  const id = asking.approval.id;
  hidePrompt();
  handOver(id);
});
// push-to-talk: hold the button (pointer) or Space
const pttDown = (event) => {
  event.preventDefault();
  if (els.mode.value === "ptt") engine.pttDown();
  els.ptt.setAttribute("aria-pressed", "true");
};
const pttUp = () => {
  if (els.mode.value === "ptt") engine.pttUp();
  els.ptt.setAttribute("aria-pressed", "false");
};
els.ptt.addEventListener("pointerdown", pttDown);
els.ptt.addEventListener("pointerup", pttUp);
els.ptt.addEventListener("pointerleave", pttUp);
els.ptt.addEventListener("pointercancel", pttUp);
els.stage.addEventListener("dragover", (event) => {
  if ([...(event.dataTransfer?.types || [])].includes("Files")) event.preventDefault();
});
els.stage.addEventListener("drop", (event) => {
  if (!event.dataTransfer?.files?.length) return;
  event.preventDefault();
  addFiles(event.dataTransfer.files);
});
document.addEventListener("paste", (event) => {
  const files = [...(event.clipboardData?.files || [])].filter((f) => f.type.startsWith("image/"));
  if (files.length) {
    event.preventDefault();
    addFiles(files);
  }
});

function onKey(event) {
  if (event.defaultPrevented || document.querySelector(".dialog-backdrop, .capture-overlay, #shortcut-sheet")) return;
  const key = event.key.toLowerCase();
  if (event.altKey && event.shiftKey && !event.ctrlKey && !event.metaKey && key === "s") {
    event.preventDefault();
    screenshot();
    return;
  }
  if (event.altKey && !event.shiftKey && !event.ctrlKey && !event.metaKey && key === "a") { // works while typing too
    event.preventDefault();
    els.file.click();
    return;
  }
  if (event.ctrlKey || event.metaKey || event.altKey) return;
  if (event.key === "Escape") {
    if (engine.speaking || session.running()) {
      event.preventDefault();
      stopTalking();
    }
    return;
  }
  const typing = isTyping(event.target);
  if (event.code === "Space") {
    const onButton = event.target instanceof HTMLButtonElement && event.target !== els.ptt;
    if (typing || onButton || els.mode.value !== "ptt" || engine.stopped) return;
    event.preventDefault();
    if (!event.repeat) {
      engine.pttDown();
      els.ptt.setAttribute("aria-pressed", "true");
    }
    return;
  }
  if (typing) return;
  const now = Date.now();
  const previous = lastKey;
  lastKey = { key, at: now };
  if (previous && (previous.key === "g" || previous.key === "t") && now - previous.at < 1200) return; // "g x" / "t t" belong to the palette
  const actions = {
    s: toggleSession,
    m: toggleMute,
    d: () => setDuplex(DUPLEX_MODES[(DUPLEX_MODES.indexOf(els.duplex.value) + 1) % DUPLEX_MODES.length], true),
    p: () => setMode(els.mode.value === "ptt" ? "vad" : "ptt", true),
    v: () => setVoice(els.voiceOut.value === "off", true),
    c: camera,
    "/": () => els.text.focus(),
  };
  const action = actions[key];
  if (!action) return;
  event.preventDefault();
  action();
}
document.addEventListener("keydown", onKey);
document.addEventListener("keyup", (event) => {
  if (event.code === "Space" && els.mode.value === "ptt" && !engine.stopped) {
    engine.pttUp();
    els.ptt.setAttribute("aria-pressed", "false");
  }
});
window.addEventListener("pagehide", () => {
  engine.stop();
  session.detach();
  orb.destroy();
});

setControls(false);
showState("idle");
els.stt.textContent = `speech-to-text: ${config.stt?.available ? "Whisper" : "browser / typing"}`;
els.stt.classList.toggle("badge-warn", !config.stt?.available);
els.tts.textContent = `voice: ${config.kokoro?.configured ? "Kokoro" : "browser"}`;
els.tts.classList.toggle("badge-warn", !config.kokoro?.configured && !config.voice?.available);
loadCharacters().then(loadHistory);
