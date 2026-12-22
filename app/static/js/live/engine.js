/*! Elvin Ace - live/engine.js: the live-talk audio engine (ported from NEURONYX live-core.js; NEURONYX streamed
    audio over its own WebSocket, Elvin Ace uses its voice API instead):
    * microphone -> AudioWorklet VAD (live/vad-worklet.js, loaded same-origin from /static) -> 16 kHz WAV utterance
      -> POST /api/voice/transcribe (Whisper turbo); 503 -> the browser's SpeechRecognition; neither -> type instead;
    * speech out: sentences are synthesized two at a time (POST /api/voice/speak: cloned character voice -> Kokoro)
      and played in order through Web Audio; 503 -> the browser's speechSynthesis for the rest of the reply;
    * barge-in by mode ("mic while Elvin speaks"): smart = the AI first gets quieter and stops only once the transcript
      proves it was the user (echo guard), ignore = the mic is ignored while it speaks, headphones = instant stop;
      a confirmed barge-in stops playback AND drops every queued sentence;
    * push-to-talk or open mic, mute, captions-only output, levels for the visualizer.
    Events (onEvent(type, data)): state, ready, stt, tts, worklet, speech, interim, utterance, transcript, playback,
    barge_in, barge_cancelled, interrupted, discarded, echo_hint, error. */
import { api } from "../core/api.js";
import { isMuted, onMute } from "../core/mute.js";
import { encodeWav, fetchSpeech, getVoiceStatus, micProblem, pickBrowserVoice, recognitionClass, speakableText,
  transcribeWav } from "../voice.js";
import { EchoGuard } from "./echo.js";

const TARGET_RATE = 16000;
const DUCK_GAIN = 0.18; // the AI's volume while the transcript decides whether that was the user
const VERDICT_TIMEOUT_MS = 9000; // stop waiting for that verdict and restore the volume
const ECHO_TAIL_MS = 650;
const TTS_PARALLEL = 2; // sentences synthesized ahead of playback
export const MIC_MODES = ["vad", "ptt"];
export const MIC_MODE_LABELS = { vad: "open mic (hands-free)", ptt: "push-to-talk" };
export const DUPLEX_MODES = ["smart", "ignore", "headphones"];
export const DUPLEX_LABELS = {
  smart: "talk over Elvin (echo-filtered)",
  ignore: "ignore every voice while Elvin speaks",
  headphones: "headphones (instant interrupt)",
};

/** Small localStorage wrapper for the live-talk preferences ("elvin:live:<key>"). */
export const prefs = {
  get(key, fallback = null) {
    try {
      const raw = localStorage.getItem(`elvin:live:${key}`);
      return raw === null ? fallback : JSON.parse(raw);
    } catch { return fallback; }
  },
  set(key, value) {
    try { localStorage.setItem(`elvin:live:${key}`, JSON.stringify(value)); } catch { /* private mode */ }
  },
};

/* --------------------------------------------------------------------------------- speech out */
class SpeechQueue {
  constructor(engine) {
    this.engine = engine;
    this.items = []; // {seq, key, text, speech, state: queued|synth|ready|browser, buffer, ctrl}
    this.seq = 0;
    this.current = null;
    this.generation = 0;
    this.inflight = 0;
    this.ended = true;
    this.browserOnly = false;
    this.voice = null;
  }

  get busy() { return !!this.current || this.items.length > 0; }

  begin() {
    this.stop();
    this.ended = false;
    this.browserOnly = !this.engine.serverVoice; // no server voice configured at all: the browser speaks
  }

  add(text, key = "") {
    const speech = speakableText(text);
    if (!speech) return;
    this.seq += 1;
    this.items.push({ seq: this.seq, key: key || `s${this.seq}`, text, speech, state: "queued", buffer: null, ctrl: null });
    this.ended = false;
    this.schedule();
    this.pump();
  }

  finish() {
    this.ended = true;
    this.pump();
  }

  schedule() {
    for (const item of this.items) {
      if (this.inflight >= TTS_PARALLEL) break;
      if (item.state !== "queued") continue;
      if (this.browserOnly) item.state = "browser";
      else this.synth(item);
    }
  }

  async synth(item) {
    const generation = this.generation;
    item.state = "synth";
    item.ctrl = new AbortController();
    this.inflight += 1;
    try {
      const res = await fetchSpeech(item.speech, { chatId: this.engine.chatId(), signal: item.ctrl.signal });
      if (generation !== this.generation) return;
      item.buffer = await this.engine.ctx.decodeAudioData(res.bytes.slice(0));
      item.state = "ready";
      this.engine.ttsInfo(res.engine, res.note);
    } catch (err) {
      if (generation !== this.generation || err?.name === "AbortError") return;
      item.state = "browser";
      if (!err?.status || err.status === 503 || err.status >= 500) {
        this.browserOnly = true; // no server voice: the rest of this reply uses the browser voice
        this.engine.ttsUnavailable(err);
      }
    } finally {
      if (generation === this.generation) {
        this.inflight = Math.max(0, this.inflight - 1);
        this.schedule();
        this.pump();
      }
    }
  }

  pump() {
    if (this.current) return;
    const item = this.items[0];
    if (!item) {
      if (this.ended) this.engine.onPlayback(false);
      return;
    }
    if (item.state === "queued" || item.state === "synth") return; // still synthesizing: keep the order
    this.items.shift();
    const generation = this.generation;
    const done = () => {
      if (generation !== this.generation) return;
      this.current = null;
      this.pump();
    };
    this.engine.onPlayback(true, item);
    if (item.state === "ready" && item.buffer) {
      const source = this.engine.ctx.createBufferSource();
      source.buffer = item.buffer;
      source.connect(this.engine.duck);
      source.addEventListener("ended", done);
      this.current = { stop: () => { try { source.stop(); } catch { /* ended */ } } };
      source.start();
    } else if ("speechSynthesis" in window) {
      const utter = new SpeechSynthesisUtterance(item.speech);
      if (this.voice) utter.voice = this.voice;
      utter.addEventListener("end", done);
      utter.addEventListener("error", done);
      this.current = { stop: () => window.speechSynthesis.cancel(), browser: true };
      window.speechSynthesis.speak(utter);
    } else {
      done();
    }
  }

  stop() {
    this.generation += 1;
    for (const item of this.items) item.ctrl?.abort();
    if (this.current) { try { this.current.stop(); } catch { /* already stopped */ } }
    if ("speechSynthesis" in window) window.speechSynthesis.cancel();
    this.current = null;
    this.items = [];
    this.inflight = 0;
    this.ended = true;
    this.engine.onPlayback(false);
  }
}

/* --------------------------------------------------------------------------------- the engine */
export class LiveEngine {
  constructor({ mode = "vad", duplex = "smart", chatId = () => null, onEvent = () => {} } = {}) {
    this.mode = MIC_MODES.includes(mode) ? mode : "vad";
    this.duplex = DUPLEX_MODES.includes(duplex) ? duplex : "smart";
    this.chatId = chatId;
    this.onEvent = onEvent;
    this.state = "idle";
    this.stopped = true;
    this.muted = false;
    this.voiceOut = true;
    this.thinking = false;
    this.sttMode = "none";
    this.serverVoice = true; // Kokoro configured or a cloned voice available (otherwise the browser speaks)
    this.ttsEngine = "";
    this.ctx = null;
    this.stream = null;
    this.node = null;
    this.workletLoaded = false;
    this.micLevel = 0;
    this.farLevel = 0;
    this.hearing = false;
    this.transcribing = 0;
    this.sttQueue = Promise.resolve();
    this.uid = 0;
    this.soft = null; // a soft barge-in waiting for the transcript's verdict: {uid, timer}
    this.ducked = false;
    this.synthPaused = false;
    this.wasPlaying = false;
    this.playbackEndedAt = -1e9;
    this.falseAlarms = [];
    this.recognizer = null;
    this.recognizerPaused = false;
    this.pttActive = false;
    this.pttReleasedAt = -1e9;
    this.echo = new EchoGuard();
    this.speech = null;
  }

  emit(type, data = {}) {
    try { this.onEvent(type, data); } catch (err) { console.error(err); }
  }

  setState(state) {
    if (this.state === state) return;
    this.state = state;
    this.emit("state", { state });
  }

  restingState() {
    if (this.stopped) return "idle";
    if (this.muted) return "muted";
    if (this.speaking) return "speaking";
    if (this.hearing) return "hearing";
    if (this.transcribing) return "transcribing";
    if (this.thinking) return "thinking";
    return "listening";
  }

  settle() { this.setState(this.restingState()); }

  get speaking() { return !!this.speech && this.speech.busy; }

  aiAudible() {
    if (this.speaking) return true;
    const latency = this.ctx ? ((this.ctx.outputLatency || 0) + (this.ctx.baseLatency || 0)) * 1000 : 0;
    return performance.now() - this.playbackEndedAt < ECHO_TAIL_MS + latency;
  }

  /* ------------------------------------------------------------------------------ start / stop */
  async start() {
    if (!this.stopped) return;
    this.stopped = false;
    this.setState("connecting");
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) {
      this.emit("error", { code: "audio", message: "This browser has no Web Audio - live talk cannot run here." });
      this.stop();
      return;
    }
    this.ctx = new Ctx({ latencyHint: "interactive" });
    if (this.ctx.state === "suspended") await this.ctx.resume().catch(() => {});
    this.duck = this.ctx.createGain(); // lowered while the transcript decides whether the user talked over the AI
    this.outGain = this.ctx.createGain(); // "voice on / captions only"
    this.outGain.gain.value = this.voiceOut ? 1 : 0;
    this.outAnalyser = this.ctx.createAnalyser();
    this.outAnalyser.fftSize = 1024;
    this.scratch = new Float32Array(this.outAnalyser.fftSize);
    this.duck.connect(this.outGain);
    this.outGain.connect(this.outAnalyser);
    this.outAnalyser.connect(this.ctx.destination);
    this.speech = new SpeechQueue(this);
    this.offMute = onMute((muted) => { if (muted) this.speech?.stop(); }); // global mute: silent at once
    if ("speechSynthesis" in window) {
      this.speech.voice = pickBrowserVoice();
      window.speechSynthesis.addEventListener?.("voiceschanged", () => { if (this.speech) this.speech.voice = pickBrowserVoice(); });
    }
    const status = await getVoiceStatus(true);
    if (this.stopped) return; // ended before it really started: never open the microphone
    const whisper = !!status?.stt?.available;
    this.sttMode = whisper ? "server" : recognitionClass() ? "browser" : "none";
    this.emit("stt", { mode: this.sttMode, reason: whisper ? "" : status?.stt?.reason || "Whisper turbo is not installed" });
    this.serverVoice = !!(status?.kokoro?.configured || status?.voice?.available);
    if (whisper) api.post("/api/voice/warm", {}).catch(() => {}); // load Whisper / the voice runtime now
    let micOk = false;
    const problem = micProblem();
    if (problem && !problem.startsWith("This browser cannot record")) {
      this.emit("error", { code: "mic", message: problem });
    } else {
      try {
        await this.openMic();
        micOk = true;
      } catch (err) {
        this.emit("error", { code: "mic", message: micErrorText(err) });
      }
    }
    if (this.stopped) return; // stopped while the permission prompt was open
    if (this.sttMode === "browser") this.startRecognizer();
    if (this.sttMode === "none") {
      this.emit("error", { code: "no_stt", message: "No speech recognition is available (Whisper turbo is offline and this browser has none) - type your message instead." });
    }
    this.settle();
    this.emit("ready", { stt: this.sttMode, mic: micOk, worklet: this.workletLoaded, tts: this.serverVoice ? "server" : "browser" });
  }

  async openMic() {
    if (!navigator.mediaDevices?.getUserMedia) throw new Error("This browser cannot record audio here (HTTPS or localhost is required).");
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    if (this.stopped) { this.stream.getTracks().forEach((t) => t.stop()); return; }
    const source = this.ctx.createMediaStreamSource(this.stream);
    if (!this.ctx.audioWorklet) throw new Error("This browser has no AudioWorklet (voice detection cannot run).");
    // Same-origin module from /static: allowed by the strict CSP ('strict-dynamic' trusts it via this nonce'd script).
    await this.ctx.audioWorklet.addModule(new URL("./vad-worklet.js", import.meta.url).href);
    if (this.stopped || !this.ctx) return; // ended while the module loaded
    this.workletLoaded = true;
    this.emit("worklet", { loaded: true });
    const latencyMs = ((this.ctx.outputLatency || 0) + (this.ctx.baseLatency || 0)) * 1000;
    this.node = new AudioWorkletNode(this.ctx, "elvin-vad", {
      numberOfInputs: 2, numberOfOutputs: 1, outputChannelCount: [1],
      processorOptions: { targetRate: TARGET_RATE, mode: this.mode, duplex: this.duplex, coupling: prefs.get("coupling", 1.2),
        latencyMs, outputLatencyMs: (this.ctx.outputLatency || 0) * 1000 },
    });
    this.node.port.onmessage = (event) => this.onWorklet(event.data || {});
    source.connect(this.node, 0, 0); // input 0: the microphone
    this.outGain.connect(this.node, 0, 1); // input 1: what the AI is saying right now (echo reference)
    const sink = this.ctx.createGain();
    sink.gain.value = 0;
    this.node.connect(sink);
    sink.connect(this.ctx.destination);
    if (this.muted) this.applyMute();
  }

  stop() {
    this.stopped = true;
    if (this.soft) clearTimeout(this.soft.timer);
    this.soft = null;
    clearTimeout(this.resumeTimer);
    this.offMute?.();
    this.speech?.stop();
    if (this.recognizer) {
      const rec = this.recognizer;
      this.recognizer = null;
      try { rec.abort(); } catch { /* ignore */ }
    }
    this.stream?.getTracks().forEach((t) => t.stop());
    this.ctx?.close().catch(() => {});
    this.stream = null;
    this.node = null;
    this.ctx = null;
    this.speech = null;
    this.hearing = false;
    this.pttActive = false;
    this.setState("idle");
  }

  /* ------------------------------------------------------------------------------ worklet events */
  onWorklet(msg) {
    switch (msg.type) {
      case "level":
        this.micLevel = msg.mic;
        this.farLevel = msg.far;
        break;
      case "coupling":
        prefs.set("coupling", msg.value); // the room / speakers rarely change between sessions
        break;
      case "speech":
        if (msg.active) {
          this.hearing = true;
          if (msg.barge && this.speaking) {
            if (this.duplex === "headphones") this.bargeIn("voice");
            else if (this.duplex === "smart") this.softBargeIn();
          }
          this.setState("hearing");
        } else {
          this.hearing = false;
          this.settle();
        }
        this.emit("speech", { active: !!msg.active, barge: !!msg.barge, ptt: !!msg.ptt });
        break;
      case "blip":
        if (this.soft && msg.barge) this.resolveSoft(false, "blip");
        this.settle();
        break;
      case "discarded":
        this.emit("discarded", { reason: msg.reason });
        break;
      case "utterance":
        this.onUtterance(msg);
        break;
      default:
        break;
    }
  }

  onUtterance(msg) {
    if (this.muted || this.stopped) return;
    if (this.sttMode !== "server") {
      if (this.soft && msg.barge) this.armVerdictTimer(); // the browser recognizer delivers the words
      this.settle();
      return;
    }
    this.uid += 1;
    const meta = { uid: this.uid, overlap: !!msg.overlap || this.aiAudible(), barge: !!msg.barge, ptt: !!msg.ptt, seconds: msg.seconds };
    if (this.soft && msg.barge) {
      this.soft.uid = meta.uid;
      this.armVerdictTimer();
    }
    const wav = encodeWav(msg.pcm, TARGET_RATE);
    this.emit("utterance", meta);
    this.sttQueue = this.sttQueue.then(() => this.transcribe(wav, meta));
  }

  async transcribe(wav, meta) {
    if (this.stopped) return;
    this.transcribing += 1;
    this.settle();
    try {
      const res = await transcribeWav(wav);
      this.handleTranscript(res?.text || "", { ...meta, source: "whisper" });
    } catch (err) {
      if (this.soft && this.soft.uid === meta.uid) this.resolveSoft(false, "error");
      if (err?.status === 503 && this.sttMode === "server") {
        this.sttMode = recognitionClass() ? "browser" : "none";
        this.emit("stt", { mode: this.sttMode, reason: err.message, lost: true });
        if (this.sttMode === "browser") this.startRecognizer();
      } else {
        this.emit("error", { code: "stt", message: `Transcription failed: ${err?.message || err}` });
      }
    } finally {
      this.transcribing = Math.max(0, this.transcribing - 1);
      this.settle();
    }
  }

  /* Every voice transcript (Whisper or the browser): echo guard, backchannels, barge-in verdict. */
  handleTranscript(raw, meta) {
    const text = String(raw || "").trim();
    const mine = !!this.soft && this.soft.uid === meta.uid;
    if (!text) {
      if (mine) this.resolveSoft(false, "empty");
      this.emit("transcript", { empty: true, ...meta });
      return;
    }
    const overlap = !!meta.overlap || this.aiAudible();
    if (overlap && this.duplex === "ignore" && !meta.ptt) {
      if (mine) this.resolveSoft(false, "ignored");
      this.emit("transcript", { ignored: true, why: "ai_speaking", text, ...meta });
      return;
    }
    const verdict = this.echo.check(text, { overlap });
    if (verdict.echo) {
      if (mine) this.resolveSoft(false, "echo");
      this.emit("transcript", { ignored: true, why: "echo", text, ...meta });
      return;
    }
    if (overlap && this.speaking && verdict.backchannel && !verdict.command) {
      if (mine) this.resolveSoft(false, "backchannel");
      this.emit("transcript", { ignored: true, why: "backchannel", text, ...meta });
      return;
    }
    if (mine) this.resolveSoft(true, "accepted");
    else if (this.speaking && this.duplex !== "ignore") this.bargeIn("transcript"); // the user really spoke over it
    this.emit("transcript", { ...meta, text: verdict.text, stripped: verdict.stripped, overlap });
  }

  /* ------------------------------------------------------------------------------ barge-in */
  softBargeIn() {
    if (this.soft) return;
    this.soft = { uid: null, timer: null };
    this.setDucked(true);
    if (this.sttMode === "browser" && this.recognizer) this.pauseRecognizer(false); // it must hear the user now
    this.emit("barge_in", { soft: true });
  }

  armVerdictTimer() {
    if (!this.soft) return;
    clearTimeout(this.soft.timer);
    this.soft.timer = setTimeout(() => this.resolveSoft(false, "timeout"), VERDICT_TIMEOUT_MS);
  }

  resolveSoft(accepted, why = "") {
    const soft = this.soft;
    if (!soft) return;
    clearTimeout(soft.timer);
    this.soft = null;
    if (accepted) {
      this.speech?.stop(); // it was the user: stop speaking and drop every queued sentence
      this.setDucked(false);
      this.emit("barge_in", { confirmed: true, why });
      return;
    }
    this.setDucked(false);
    if (this.speaking && this.recognizer) this.pauseRecognizer(true);
    if (why === "echo" || why === "blip") this.falseAlarm();
    this.emit("barge_cancelled", { reason: why });
  }

  /** Hard barge-in: stop playback now and cancel the remaining speech queue. */
  bargeIn(why = "voice") {
    if (this.soft) {
      clearTimeout(this.soft.timer);
      this.soft = null;
    }
    this.speech?.stop();
    this.setDucked(false);
    this.emit("barge_in", { confirmed: true, hard: true, why });
  }

  falseAlarm() {
    this.node?.port.postMessage({ type: "false-alarm" });
    const now = performance.now();
    this.falseAlarms = this.falseAlarms.filter((at) => now - at < 120000);
    this.falseAlarms.push(now);
    if (this.falseAlarms.length >= 3) {
      this.falseAlarms = [];
      this.emit("echo_hint", {});
    }
  }

  setDucked(on) {
    this.ducked = on;
    if (this.duck && this.ctx) {
      const now = this.ctx.currentTime;
      const gain = this.duck.gain;
      gain.cancelScheduledValues(now);
      gain.setValueAtTime(gain.value, now);
      gain.linearRampToValueAtTime(on ? DUCK_GAIN : 1, now + (on ? 0.08 : 0.3));
    }
    if (!("speechSynthesis" in window)) return;
    try {
      if (on && this.speech?.current?.browser) {
        window.speechSynthesis.pause(); // the browser voice cannot be made quieter mid-sentence
        this.synthPaused = true;
      } else if (!on && this.synthPaused) {
        window.speechSynthesis.resume();
        this.synthPaused = false;
      }
    } catch { /* speech synthesis state race */ }
  }

  /* ------------------------------------------------------------------------------ playback */
  onPlayback(playing, item = null) {
    if (playing) {
      if (!this.wasPlaying) this.node?.port.postMessage({ type: "playback", playing: true });
      this.wasPlaying = true;
      if (item) {
        this.echo.spoken(item.speech, item.key);
        this.emit("playback", { playing: true, text: item.text, seq: item.seq });
      }
      if (!this.soft) this.pauseRecognizer(true);
      this.settle();
      return;
    }
    if (!this.wasPlaying) return;
    this.wasPlaying = false;
    this.playbackEndedAt = performance.now();
    this.node?.port.postMessage({ type: "playback", playing: false });
    clearTimeout(this.resumeTimer);
    this.resumeTimer = setTimeout(() => { // the browser recognizer resumes only after the echo tail
      if (!this.speaking && !this.muted && !this.stopped) this.pauseRecognizer(false);
    }, ECHO_TAIL_MS);
    if (this.ducked && !this.soft) this.setDucked(false);
    this.emit("playback", { playing: false });
    this.settle();
  }

  /** A new reply starts: anything still queued from the previous one is dropped. */
  beginReply() {
    if (!this.speech) return;
    if (this.soft) this.resolveSoft(false, "superseded");
    this.speech.begin();
    this.setDucked(false);
  }

  /** Queue one sentence of the reply (it is synthesized ahead and played in order). */
  say(text, key = "") {
    if (!this.speech || !this.voiceOut || this.stopped || isMuted()) return;
    this.speech.add(text, key);
  }

  endReply() { this.speech?.finish(); }

  ttsInfo(engine, note) {
    if (engine !== this.ttsEngine) {
      this.ttsEngine = engine;
      this.emit("tts", { engine, note });
    }
  }

  ttsUnavailable(err) {
    if (this.ttsEngine !== "browser") this.emit("tts", { engine: "browser", note: err?.message || "no server voice is reachable" });
    this.ttsEngine = "browser";
  }

  /** Esc / the stop button: stop speaking now, whatever the mode. */
  interrupt() {
    if (this.soft) {
      clearTimeout(this.soft.timer);
      this.soft = null;
    }
    const was = this.speaking;
    this.speech?.stop();
    this.setDucked(false);
    if (was) this.emit("interrupted", {});
  }

  /* ------------------------------------------------------------------------------ controls */
  setThinking(on) {
    this.thinking = !!on;
    this.settle();
  }

  setMode(mode) {
    this.mode = MIC_MODES.includes(mode) ? mode : "vad";
    this.pttActive = false;
    this.node?.port.postMessage({ type: "mode", mode: this.mode });
    this.settle();
  }

  setDuplex(duplex) {
    this.duplex = DUPLEX_MODES.includes(duplex) ? duplex : "smart";
    this.node?.port.postMessage({ type: "duplex", duplex: this.duplex });
    if (this.duplex !== "smart" && this.soft) this.resolveSoft(false, "mode");
  }

  pttDown() {
    if (this.stopped || this.muted || this.pttActive) return;
    if (this.soft) this.resolveSoft(false, "ptt");
    if (this.speaking) this.bargeIn("ptt"); // pressing the button is a deliberate interruption, in every mode
    this.pttActive = true;
    this.node?.port.postMessage({ type: "ptt", down: true });
    if (this.recognizer) this.pauseRecognizer(false);
    this.hearing = true;
    this.setState("hearing");
  }

  pttUp() {
    if (!this.pttActive) return;
    this.pttActive = false;
    this.pttReleasedAt = performance.now();
    this.node?.port.postMessage({ type: "ptt", down: false });
    this.hearing = false;
    this.settle();
  }

  setMuted(muted) {
    this.muted = !!muted;
    this.applyMute();
    if (this.muted && this.soft) this.resolveSoft(false, "muted");
    this.pauseRecognizer(this.muted);
    if (this.muted) this.hearing = false;
    this.settle();
  }

  applyMute() {
    this.node?.port.postMessage({ type: "enable", value: !this.muted });
    this.stream?.getAudioTracks().forEach((track) => { track.enabled = !this.muted; });
  }

  setVoiceOutput(on) {
    this.voiceOut = !!on;
    if (this.outGain) this.outGain.gain.value = this.voiceOut ? 1 : 0;
    if (!this.voiceOut) this.speech?.stop();
  }

  /** {mic, out} 0..1 for the visualizer. */
  levels() {
    let out = 0;
    if (this.speaking) {
      if (this.speech?.current?.browser) out = 0.35 + 0.2 * Math.abs(Math.sin(performance.now() / 180));
      else if (this.outAnalyser && this.scratch) {
        this.outAnalyser.getFloatTimeDomainData(this.scratch);
        let sum = 0;
        for (let i = 0; i < this.scratch.length; i += 1) sum += this.scratch[i] * this.scratch[i];
        out = Math.min(1, Math.sqrt(sum / this.scratch.length) * 6);
      }
    }
    return { mic: this.muted ? 0 : this.micLevel, out };
  }

  /* ------------------------------------------------------------------------------ browser speech fallback */
  startRecognizer() {
    const Recognition = recognitionClass();
    if (!Recognition) {
      this.sttMode = "none";
      return;
    }
    if (this.recognizer) return;
    this.sttMode = "browser";
    const rec = new Recognition();
    rec.continuous = true;
    rec.interimResults = true;
    rec.lang = document.documentElement.lang && document.documentElement.lang !== "en" ? document.documentElement.lang : navigator.language || "en-US";
    rec.addEventListener("result", (event) => {
      for (let i = event.resultIndex; i < event.results.length; i += 1) {
        const result = event.results[i];
        const text = (result[0]?.transcript || "").trim();
        if (!text) continue;
        if (!result.isFinal) {
          this.emit("interim", { text });
          continue;
        }
        if (this.mode === "ptt" && !this.pttActive && performance.now() - this.pttReleasedAt > 2000) continue;
        const overlap = this.aiAudible() || !!this.soft;
        if (overlap && this.duplex === "ignore") continue; // the AI is still audible: ignored
        if (this.speaking && this.duplex === "headphones") this.bargeIn("voice");
        this.uid += 1;
        if (this.soft) {
          this.soft.uid = this.uid; // smart: the transcript decides whether the AI stops
          this.armVerdictTimer();
        }
        this.handleTranscript(text, { uid: this.uid, overlap, source: "browser", ptt: this.mode === "ptt" });
      }
    });
    rec.addEventListener("end", () => {
      if (!this.stopped && !this.recognizerPaused && this.recognizer === rec) {
        try { rec.start(); } catch { /* already started */ }
      }
    });
    rec.addEventListener("error", (event) => {
      if (event.error === "not-allowed" || event.error === "service-not-allowed") {
        this.recognizer = null;
        this.sttMode = "none";
        this.emit("error", { code: "no_stt", message: "The browser refused its speech recognition - type your message instead." });
      } else if (event.error === "network") {
        this.emit("error", { code: "stt", message: "The browser's speech recognition could not reach its online service." });
      }
    });
    this.recognizer = rec;
    this.recognizerPaused = false;
    try { rec.start(); } catch { /* ignore */ }
    this.emit("stt", { mode: "browser" });
  }

  pauseRecognizer(paused) {
    if (!this.recognizer) return;
    this.recognizerPaused = paused;
    try {
      if (paused) this.recognizer.abort();
      else this.recognizer.start();
    } catch { /* state race */ }
  }
}

function micErrorText(err) {
  const name = err?.name || "";
  if (name === "NotAllowedError" || name === "SecurityError") return "Microphone access was blocked. Allow the microphone for this site to talk (typing still works).";
  if (name === "NotFoundError" || name === "OverconstrainedError") return "No microphone was found - type your message instead.";
  if (name === "NotReadableError") return "The microphone is busy in another app.";
  return err?.message || "The microphone could not be started.";
}
