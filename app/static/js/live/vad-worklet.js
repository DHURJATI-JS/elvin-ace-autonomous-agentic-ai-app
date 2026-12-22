/*! Elvin Ace - live/vad-worklet.js: the live-talk microphone + voice-activity detection as an AudioWorklet.
    Ported from NEURONYX (worklets/mic-processor.js + the VAD / double-talk detection of live-core.js) and moved
    onto the audio thread:
    * input 0 = the microphone, input 1 = the AI's own playback (far-end reference, sample-aligned with the mic);
    * 16 kHz mono 20 ms frames (box-filter decimation) with their RMS;
    * adaptive VAD: noise floor, 60 ms onset, 800 ms hang-over, 300 ms pre-roll, 25 s cap, 360 ms minimum;
    * while the AI is audible: barge-in detection - the mic level is compared with the AI's predicted echo (learned
      coupling + delay, envelope correlation), so the AI's own voice coming back through the speakers never counts
      as the user (modes: smart = talk over it, ignore = mic ignored while it speaks, headphones = instant);
    * push-to-talk.
    Main thread -> {type: enable | mode | duplex | latency | playback | ptt | false-alarm | drop}
    Worklet -> {type: ready | level | speech | utterance (Float32Array, transferred) | blip | discarded | coupling} */
const FRAME_MS = 20;
const PRE_ROLL_FRAMES = 15; // 300 ms kept from before speech started
const START_FRAMES = 3; // 60 ms above the threshold starts an utterance
const HANGOVER_FRAMES = 40; // 800 ms of silence ends it
const MAX_FRAMES = Math.round(25000 / FRAME_MS);
const OVERLAP_MAX_FRAMES = Math.round(8000 / FRAME_MS); // talking over the AI: at most 8 s per utterance
const MIN_VOICED_FRAMES = 18; // shorter blips (~360 ms) are not speech
const BARGE_WINDOW = 24; // talking over the AI is judged on the last 480 ms ...
const BARGE_IN_FRAMES = 13; // ... more than half of it clearly above the AI's predicted echo
const HEADPHONE_BARGE_FRAMES = 8; // headphones: no echo to rule out, 160 ms of speech is enough
const ECHO_TAIL_MS = 650; // the room / output buffer still echoes the AI for a moment after playback
const ENV_FRAMES = 64; // 1.28 s of mic + speaker level history
const CORR_FRAMES = 20; // 400 ms window for the envelope correlation
const BASE_LAG_FRAMES = 15; // echo delays searched: 0..300 ms (+ the output latency)
const WARMUP_MS = 600; // the browser's echo canceller re-converges whenever the AI starts talking
const FIRST_WARMUP_MS = 1400; // ... and needs longer the very first time
const FAST_LEARN_MS = 2000; // people rarely interrupt in the first two seconds: learn the echo quickly then
const DUPLEX = ["smart", "ignore", "headphones"];

const clampCoupling = (value) => Math.min(12, Math.max(0.01, Number(value) || 1.2));

function pushCapped(list, value, cap) {
  list.push(value);
  if (list.length > cap) list.shift();
}

function concatFrames(frames) {
  let total = 0;
  for (const f of frames) total += f.length;
  const out = new Float32Array(total);
  let pos = 0;
  for (const f of frames) {
    out.set(f, pos);
    pos += f.length;
  }
  return out;
}

class ElvinVadProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const o = (options && options.processorOptions) || {};
    this.targetRate = o.targetRate || 16000;
    this.ratio = sampleRate / this.targetRate;
    this.frameSize = Math.round((this.targetRate * FRAME_MS) / 1000);
    this.frame = new Float32Array(this.frameSize);
    this.filled = 0;
    this.acc = 0;
    this.count = 0;
    this.phase = 0;
    this.farSum = 0;
    this.farCount = 0;
    this.frames = 0;
    this.enabled = true;
    this.mode = o.mode === "ptt" ? "ptt" : "vad";
    this.duplex = DUPLEX.includes(o.duplex) ? o.duplex : "smart";
    this.latencyMs = Number(o.latencyMs) || 0; // output + base latency of the context
    this.outputLatencyMs = Number(o.outputLatencyMs) || 0;
    this.coupling = clampCoupling(o.coupling); // learned: mic level of the AI's echo / speaker level
    this.postedCoupling = this.coupling;
    this.lastCouplingPost = 0;
    this.noise = 0.004;
    this.above = 0;
    this.silence = 0;
    this.inSpeech = false;
    this.ptt = false;
    this.preRoll = [];
    this.chunks = [];
    this.voiced = 0;
    this.micLevel = 0;
    this.echoLag = 5; // learned echo delay in frames (~100 ms)
    this.bargeMargin = 1; // grows after false alarms (self-healing)
    this.micEnv = [];
    this.farEnv = [];
    this.micLog = [];
    this.farLog = [];
    this.bargeFrames = [];
    this.onsetFrames = [];
    this.evidence = [];
    this.speaking = false; // the main thread says the AI is playing (also covers the browser voice)
    this.playbackStartedAt = 0;
    this.playbackEndedAt = -1e9;
    this.warmupMs = FIRST_WARMUP_MS;
    this.playedOnce = false;
    this.utteranceOverlap = false;
    this.utteranceBarge = false;
    this.port.onmessage = (event) => this.onMessage(event.data || {});
    this.port.postMessage({ type: "ready", sampleRate, frameSize: this.frameSize });
  }

  now() {
    return currentTime * 1000;
  }

  // ------------------------------------------------------------ control
  onMessage(msg) {
    switch (msg.type) {
      case "enable":
        this.enabled = !!msg.value;
        if (!this.enabled) this.dropUtterance();
        break;
      case "mode":
        this.mode = msg.mode === "ptt" ? "ptt" : "vad";
        this.dropUtterance();
        break;
      case "duplex":
        this.duplex = DUPLEX.includes(msg.duplex) ? msg.duplex : "smart";
        this.above = 0;
        this.bargeFrames = [];
        this.evidence = [];
        if (this.duplex === "ignore" && this.inSpeech && this.utteranceOverlap) this.discardUtterance("mode");
        break;
      case "latency":
        this.latencyMs = Number(msg.latencyMs) || 0;
        this.outputLatencyMs = Number(msg.outputLatencyMs) || 0;
        break;
      case "playback":
        this.onPlayback(!!msg.playing);
        break;
      case "ptt":
        if (msg.down) this.pttDown();
        else this.pttUp();
        break;
      case "false-alarm":
        this.falseAlarm();
        break;
      case "drop":
        this.dropUtterance();
        break;
      default:
        break;
    }
  }

  onPlayback(playing) {
    const now = this.now();
    if (playing) {
      if (!this.speaking) {
        // the AI starts talking: the echo canceller needs a moment, so barge-in demands more for a bit
        this.playbackStartedAt = now;
        this.warmupMs = this.playedOnce ? WARMUP_MS : FIRST_WARMUP_MS;
        this.playedOnce = true;
        if (this.duplex === "ignore" && this.inSpeech && this.mode !== "ptt") this.discardUtterance("ai_speaking");
      }
      this.speaking = true;
      this.preRoll = []; // the AI's voice must never leak into the next utterance's pre-roll
    } else {
      if (this.speaking) this.playbackEndedAt = now;
      this.speaking = false;
      this.preRoll = [];
      this.above = 0;
      this.evidence = [];
    }
  }

  // ------------------------------------------------------------- audio
  process(inputs) {
    const mic = inputs[0];
    if (!mic || !mic[0]) return true;
    const left = mic[0];
    const right = mic[1];
    const far = inputs[1] && inputs[1][0];
    for (let i = 0; i < left.length; i += 1) {
      const sample = right ? (left[i] + right[i]) * 0.5 : left[i];
      if (far) this.farSum += far[i] * far[i];
      this.farCount += 1;
      this.acc += sample;
      this.count += 1;
      this.phase += 1;
      if (this.phase >= this.ratio) {
        this.phase -= this.ratio;
        this.frame[this.filled] = this.acc / this.count;
        this.filled += 1;
        this.acc = 0;
        this.count = 0;
        if (this.filled === this.frameSize) {
          let energy = 0;
          for (let j = 0; j < this.frameSize; j += 1) energy += this.frame[j] * this.frame[j];
          const rms = Math.sqrt(energy / this.frameSize);
          const farRms = this.farCount ? Math.sqrt(this.farSum / this.farCount) : 0;
          this.farSum = 0;
          this.farCount = 0;
          const pcm = this.frame;
          this.frame = new Float32Array(this.frameSize);
          this.filled = 0;
          this.onFrame(rms, farRms, pcm);
        }
      }
    }
    return true;
  }

  // --------------------------------------------------------------- VAD
  onFrame(rms, far, pcm) {
    this.micLevel = this.micLevel * 0.7 + Math.min(1, rms * 12) * 0.3;
    this.frames += 1;
    if (this.frames % 2 === 0) this.port.postMessage({ type: "level", mic: this.micLevel, far: Math.min(1, far * 6) });
    if (!this.enabled) return;
    const now = this.now();
    if (this.mode === "ptt") {
      pushCapped(this.preRoll, pcm, PRE_ROLL_FRAMES);
      if (this.ptt) {
        this.chunks.push(pcm);
        this.voiced += 1;
        if (this.chunks.length > MAX_FRAMES) this.pttUp();
      }
      return;
    }
    this.trackLevels(rms, far);
    const threshold = Math.max(0.012, this.noise * 3.2);
    const audible = this.aiAudible(now);
    if (audible && this.duplex === "ignore") {
      // strict half-duplex: every voice is ignored while the AI is audible (and during its echo tail)
      this.above = 0;
      this.bargeFrames = [];
      this.preRoll = [];
      if (this.inSpeech) this.discardUtterance("ai_speaking");
      return;
    }
    // the AI's echo can be in the mic: while it plays, and in the echo tail until the echo has died away
    const echoNow = audible && (this.speaking || this.predictedEcho() >= threshold * 0.25);
    if (!this.inSpeech && echoNow) {
      this.detectBargeIn(rms, pcm, threshold, now);
      return;
    }
    if (!this.inSpeech) {
      pushCapped(this.preRoll, pcm, PRE_ROLL_FRAMES);
      if (rms > threshold) this.above += 1;
      else {
        this.above = 0;
        this.noise = this.noise * 0.97 + rms * 0.03;
      }
      if (this.above >= START_FRAMES) {
        this.inSpeech = true;
        this.utteranceOverlap = audible; // started in the AI's echo tail: double-checked on the transcript
        this.utteranceBarge = false;
        this.chunks = this.preRoll.slice();
        this.preRoll = [];
        this.silence = 0;
        this.voiced = this.above;
        this.above = 0;
        this.port.postMessage({ type: "speech", active: true });
      }
      return;
    }
    this.chunks.push(pcm);
    let talking = rms >= threshold * 0.75;
    if (this.utteranceOverlap && echoNow && this.duplex !== "headphones") {
      // the AI is still audible (lowered): its echo must not keep the utterance open, only a clear voice does.
      // No learning here: with the AI lowered your voice dominates the mic and would look like a louder echo.
      talking = this.echoView(rms, threshold, now).clearVoice;
    }
    if (!talking) this.silence += 1;
    else {
      this.silence = 0;
      this.voiced += 1;
    }
    const cap = this.utteranceOverlap ? OVERLAP_MAX_FRAMES : MAX_FRAMES;
    if (this.silence >= HANGOVER_FRAMES || this.chunks.length >= cap) this.endUtterance(now);
  }

  aiAudible(now) {
    return this.speaking || now - this.playbackEndedAt < ECHO_TAIL_MS + this.latencyMs;
  }

  endUtterance(now) {
    const keep = this.chunks.length - Math.max(0, this.silence - 8);
    const frames = this.chunks.slice(0, keep);
    const voiced = this.voiced;
    const barge = this.utteranceBarge;
    const overlap = this.utteranceOverlap || this.aiAudible(now);
    this.inSpeech = false;
    this.chunks = [];
    this.silence = 0;
    this.voiced = 0;
    this.utteranceOverlap = false;
    this.utteranceBarge = false;
    this.port.postMessage({ type: "speech", active: false });
    if (voiced < MIN_VOICED_FRAMES) {
      this.port.postMessage({ type: "blip", barge });
      return;
    }
    this.sendUtterance(frames, { overlap, barge, ptt: false });
  }

  sendUtterance(frames, meta) {
    const pcm = concatFrames(frames);
    if (!pcm.length) return;
    this.port.postMessage({ type: "utterance", pcm, seconds: pcm.length / this.targetRate, ...meta }, [pcm.buffer]);
  }

  discardUtterance(reason) {
    const voiced = this.voiced;
    this.dropUtterance();
    this.port.postMessage({ type: "speech", active: false });
    if (voiced >= MIN_VOICED_FRAMES) this.port.postMessage({ type: "discarded", reason });
  }

  dropUtterance() {
    this.inSpeech = false;
    this.ptt = false;
    this.chunks = [];
    this.silence = 0;
    this.voiced = 0;
    this.above = 0;
    this.utteranceOverlap = false;
    this.utteranceBarge = false;
  }

  // ------------------------------------------------------- push-to-talk
  pttDown() {
    if (!this.enabled) return;
    const audible = this.aiAudible(this.now());
    this.ptt = true;
    this.inSpeech = false;
    this.utteranceOverlap = audible;
    this.chunks = audible ? [] : this.preRoll.slice(); // the pre-roll would contain the AI's echo
    this.voiced = 0;
    this.port.postMessage({ type: "speech", active: true, ptt: true });
  }

  pttUp() {
    if (!this.ptt) return;
    this.ptt = false;
    const frames = this.chunks;
    const overlap = this.utteranceOverlap;
    this.chunks = [];
    this.utteranceOverlap = false;
    this.port.postMessage({ type: "speech", active: false, ptt: true });
    if (this.voiced < MIN_VOICED_FRAMES / 2) {
      this.port.postMessage({ type: "blip", ptt: true });
      return;
    }
    this.sendUtterance(frames, { overlap, barge: false, ptt: true });
  }

  // ------------------------------------------------ double-talk detection
  trackLevels(mic, far) {
    pushCapped(this.micEnv, mic, ENV_FRAMES);
    pushCapped(this.farEnv, far, ENV_FRAMES);
    pushCapped(this.micLog, Math.log(mic + 1e-4), ENV_FRAMES);
    pushCapped(this.farLog, Math.log(far + 1e-4), ENV_FRAMES);
  }

  maxLag() {
    return Math.min(ENV_FRAMES - CORR_FRAMES - 1, BASE_LAG_FRAMES + Math.round(this.outputLatencyMs / FRAME_MS));
  }

  // How closely the mic level follows the AI's (delayed) speaker level over the last 400 ms:
  // rho near 1 = the mic hears the AI's echo, near 0 = something else (the user).
  echoMatch() {
    const n = this.micLog.length;
    let best = { rho: 0, lag: Math.round(this.echoLag), valid: false };
    if (n < CORR_FRAMES + 2) return best;
    const maxLag = this.maxLag();
    for (let lag = 0; lag <= maxLag && n - CORR_FRAMES - lag >= 0; lag += 1) {
      let sx = 0;
      let sy = 0;
      let sxx = 0;
      let syy = 0;
      let sxy = 0;
      for (let i = n - CORR_FRAMES; i < n; i += 1) {
        const x = this.micLog[i];
        const y = this.farLog[i - lag];
        sx += x;
        sy += y;
        sxx += x * x;
        syy += y * y;
        sxy += x * y;
      }
      const vx = sxx - (sx * sx) / CORR_FRAMES;
      const vy = syy - (sy * sy) / CORR_FRAMES;
      if (vx < 1e-6 || vy < 0.05) continue; // the AI's level barely moves: nothing to compare with
      const rho = (sxy - (sx * sy) / CORR_FRAMES) / Math.sqrt(vx * vy);
      if (!best.valid || rho > best.rho) best = { rho, lag, valid: true };
    }
    return best;
  }

  // Spread of the mic / speaker level ratio at the echo delay over the last 400 ms: small when the mic hears
  // nothing but a scaled copy of the AI, large when another voice (the user) is mixed in.
  ratioStats(lag) {
    const n = this.micEnv.length;
    const logs = [];
    for (let i = Math.max(lag, n - CORR_FRAMES); i < n; i += 1) {
      const far = this.farEnv[i - lag];
      if (far < 0.01) continue;
      logs.push(Math.log(Math.max(this.micEnv[i] - this.noise, 1e-4) / far));
    }
    if (logs.length < 8) return null;
    logs.sort((a, b) => a - b);
    const median = logs[Math.floor(logs.length / 2)];
    let spread = 0;
    for (const value of logs) spread += Math.abs(value - median);
    return { median, spread: spread / logs.length };
  }

  // Learn how loud the AI's echo is - only from "pure echo" frames, never from frames that look like the user.
  learnEcho(stats, pure, lag, early) {
    const ratio = Math.exp(stats.median);
    if (pure) {
      const rate = ratio > this.coupling ? (early ? 0.2 : 0.04) : 0.05;
      this.coupling = clampCoupling(this.coupling + (ratio - this.coupling) * rate);
      this.echoLag = this.echoLag * 0.8 + lag * 0.2;
    } else if (ratio < this.coupling * 0.5) {
      // the AI is loud but the mic stays quiet: the echo canceller removes more than assumed
      this.coupling = clampCoupling(this.coupling * 0.99 + ratio * 0.01);
    }
    this.postCoupling(false);
  }

  // How the current mic level relates to the AI's echo. voice = more in the mic than the echo explains.
  // Without a valid echo model yet nothing counts as voice: the AI's own first syllables never interrupt it.
  echoView(rms, threshold, now) {
    const match = this.echoMatch();
    const lag = match.valid ? match.lag : Math.round(this.echoLag);
    const stats = this.ratioStats(lag);
    const predicted = this.predictedEcho();
    const model = match.valid && !!stats;
    const known = model || predicted < threshold * 0.25;
    const pure = model && match.rho >= 0.85 && stats.spread <= 0.25;
    const mismatch = model && (match.rho < 0.7 || stats.spread > 0.35);
    const since = now - this.playbackStartedAt;
    const warming = this.speaking && since < this.warmupMs;
    const residual = Math.sqrt(Math.max(0, rms * rms - predicted * predicted)); // independent signals add in power
    const early = since < FAST_LEARN_MS;
    const factor = mismatch && !early ? 0.7 : 1.4;
    const needed = Math.max(threshold * 1.5, predicted * factor * this.bargeMargin * (warming ? 1.8 : 1));
    const clear = Math.max(threshold * 1.5, predicted * 1.4 * this.bargeMargin);
    return { stats, lag, pure, early, voice: known && !pure && residual > needed, clearVoice: known && !pure && residual > clear };
  }

  // the mic level the AI's own voice is expected to produce right now
  predictedEcho() {
    const n = this.farEnv.length;
    const lag = Math.round(this.echoLag);
    let peak = 0;
    for (let k = Math.max(0, lag - 2); k <= lag + 2; k += 1) {
      const i = n - 1 - k;
      if (i >= 0) peak = Math.max(peak, this.farEnv[i]);
    }
    return this.coupling * peak;
  }

  // The AI is audible: is the mic hearing only its echo, or the user talking over it?
  detectBargeIn(rms, pcm, threshold, now) {
    pushCapped(this.onsetFrames, pcm, 4);
    let evidence = false;
    let needed = BARGE_IN_FRAMES;
    if (this.duplex === "headphones") {
      evidence = rms > Math.max(threshold * 1.8, 0.02);
      needed = HEADPHONE_BARGE_FRAMES;
    } else {
      const view = this.echoView(rms, threshold, now);
      evidence = view.voice;
      if (!evidence && this.above === 0 && view.stats) this.learnEcho(view.stats, view.pure, view.lag, view.early);
    }
    // speech over the AI is patchy (its loud syllables mask parts of it): count evidence in a sliding window
    pushCapped(this.evidence, evidence ? 1 : 0, BARGE_WINDOW);
    let count = 0;
    for (const hit of this.evidence) count += hit;
    if (count === 0) this.bargeFrames = [];
    else {
      if (!this.bargeFrames.length) this.bargeFrames = this.onsetFrames.slice(0, -1); // keep the first word's start
      this.bargeFrames.push(pcm);
      if (this.bargeFrames.length > BARGE_WINDOW + 4) this.bargeFrames.shift();
    }
    this.above = count;
    if (count < needed) return;
    this.evidence = [];
    this.inSpeech = true;
    this.utteranceOverlap = true;
    this.utteranceBarge = this.speaking;
    this.chunks = this.bargeFrames; // only frames where the user clearly spoke over the AI
    this.bargeFrames = [];
    this.silence = 0;
    this.voiced = this.above;
    this.above = 0;
    this.port.postMessage({ type: "speech", active: true, barge: true, speaking: this.speaking, soft: this.duplex === "smart" });
  }

  // a "barge-in" that was the AI's own voice: demand more evidence next time
  falseAlarm() {
    this.bargeMargin = Math.min(2.6, this.bargeMargin * 1.3);
    this.coupling = clampCoupling(this.coupling * 1.35);
    this.postCoupling(true);
  }

  postCoupling(force) {
    const now = this.now();
    if (!force && (now - this.lastCouplingPost < 2000 || Math.abs(this.coupling - this.postedCoupling) < 0.02)) return;
    this.lastCouplingPost = now;
    this.postedCoupling = this.coupling;
    this.port.postMessage({ type: "coupling", value: this.coupling });
  }
}

registerProcessor("elvin-vad", ElvinVadProcessor);
