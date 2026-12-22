/*! Elvin Ace - live/echo.js: echo guard + voice commands for live talk (ported from NEURONYX services/echo.py and
    services/intents.py, which ran on its server; here the browser checks against exactly what it played).
    On loudspeakers the microphone can hear the AI's own voice; speech-to-text would then turn its words into a
    "user" utterance and the AI would answer itself. Every voice transcript is compared with the AI's recent speech:
    * both sides normalised alike (case, contractions, small numbers spelled out, fillers dropped, plural "s");
    * aligned with a fuzzy longest-common-subsequence (one edit allowed for words of six letters or more);
    * recorded while the AI was audible (overlap): judged leniently; otherwise only a near word-for-word repeat is
      echo, so a user who quotes the AI is still heard;
    * echo + the user's words: the echo part is cut out and the rest kept when it carries meaning;
    * "mm-hmm" / "okay" while the AI talks is a backchannel: it never stops the AI. Typed text is never filtered. */
const WINDOW_MS = 45000; // sentences are remembered this long after they were last heard playing
const RECENT_MS = 10000; // for one-word transcripts only the last few seconds count
const MAX_HEARD = 120;
const MAX_STREAM = 400;

const FILLERS = new Set(["uh", "um", "umm", "uhm", "uhh", "erm", "er", "hmm", "hm", "mm", "mmm", "ah"]);
const STOP_WORDS = new Set(["a", "an", "the", "and", "or", "but", "so", "to", "of", "in", "on", "at", "for", "with", "by",
  "from", "is", "am", "are", "was", "were", "be", "been", "it", "its", "i", "me", "my", "you", "your", "we", "us", "he",
  "she", "they", "them", "this", "that", "there", "here", "do", "did", "does", "have", "has", "had", "will", "would",
  "can", "could", "just", "like", "well", "then", "too", "very", "really", "please", "yeah", "yes", "ok", "okay", "oh",
  "now", "also", "about", "what", "how", "not"]);
const COMMAND_WORDS = new Set(["stop", "wait", "pause", "cancel", "hold", "quiet", "enough", "silence", "shush", "no", "elvin"]);
const BACKCHANNELS = new Set(["mm", "mmm", "hmm", "hm", "mhm", "mmhmm", "uh", "huh", "uhhuh", "um", "ah", "oh", "aha", "yeah",
  "yep", "ok", "okay", "right", "sure", "cool", "nice", "wow", "alright", "i", "see", "got", "it", "gotcha"]);
const CONTRACTIONS = {
  "it's": ["it", "is"], "that's": ["that", "is"], "what's": ["what", "is"], "there's": ["there", "is"], "here's": ["here", "is"],
  "let's": ["let", "us"], "i'm": ["i", "am"], "you're": ["you", "are"], "we're": ["we", "are"], "they're": ["they", "are"],
  "i've": ["i", "have"], "you've": ["you", "have"], "we've": ["we", "have"], "i'll": ["i", "will"], "you'll": ["you", "will"],
  "we'll": ["we", "will"], "it'll": ["it", "will"], "i'd": ["i", "would"], "you'd": ["you", "would"], "don't": ["do", "not"],
  "doesn't": ["does", "not"], "didn't": ["did", "not"], "can't": ["can", "not"], "cannot": ["can", "not"], "won't": ["will", "not"],
  "isn't": ["is", "not"], "aren't": ["are", "not"], "wasn't": ["was", "not"], "weren't": ["were", "not"],
  "shouldn't": ["should", "not"], "wouldn't": ["would", "not"], "couldn't": ["could", "not"], "haven't": ["have", "not"],
  "hasn't": ["has", "not"],
};
const ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
  "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"];
const TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"];
const ALIASES = { elvis: "elvin", elven: "elvin", alvin: "elvin", elvan: "elvin" };
const CANCEL_PHRASES = [["cancel"], ["stop"], ["never", "mind"], ["nevermind"], ["forget", "it"], ["don't", "do", "it"],
  ["do", "not", "do", "it"], ["no", "thanks"], ["scratch", "that"], ["abort"], ["decline"], ["reject"], ["deny"], ["no"],
  ["nope"], ["don't"]];

function spellNumber(value) {
  const n = Number(value);
  if (!Number.isInteger(n) || n < 0 || n > 99) return [value];
  if (n < 20) return [ONES[n]];
  return n % 10 ? [TENS[Math.floor(n / 10)], ONES[n % 10]] : [TENS[n / 10]];
}

/** Raw words of a text: [{raw, norm: [tokens...]}] (lower case, contractions expanded, numbers spelled). */
export function analyse(text) {
  const out = [];
  const source = String(text || "").replace(/[’‘]/g, "'");
  for (const raw of source.split(/\s+/)) {
    const word = raw.toLowerCase().replace(/^[^\p{L}\p{N}']+|[^\p{L}\p{N}']+$/gu, "").replace(/^'+|'+$/g, "");
    if (!word) continue;
    let norm;
    if (CONTRACTIONS[word]) norm = CONTRACTIONS[word];
    else if (/^\d+$/.test(word)) norm = spellNumber(word);
    else if (/^\d+(am|pm)$/.test(word)) norm = [...spellNumber(word.slice(0, -2)), word.slice(-2)];
    else {
      const parts = word.split(/[^\p{L}\p{N}']+/u).filter(Boolean);
      norm = parts.map((p) => ALIASES[p] || p);
    }
    norm = norm.filter((t) => !FILLERS.has(t)).map((t) => (t.length > 3 && t.endsWith("s") && !t.endsWith("ss") ? t.slice(0, -1) : t));
    out.push({ raw, norm });
  }
  return out;
}

export function tokens(text) {
  return analyse(text).flatMap((w) => w.norm);
}

function editDistanceAtMostOne(a, b) {
  if (a === b) return true;
  if (Math.abs(a.length - b.length) > 1) return false;
  let i = 0;
  let j = 0;
  let edits = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) { i += 1; j += 1; continue; }
    edits += 1;
    if (edits > 1) return false;
    if (a.length > b.length) i += 1;
    else if (b.length > a.length) j += 1;
    else { i += 1; j += 1; }
  }
  return edits + (a.length - i) + (b.length - j) <= 1;
}

function same(a, b) {
  if (a === b) return true;
  return a.length >= 6 && b.length >= 6 && editDistanceAtMostOne(a, b);
}

/** Fuzzy LCS: which transcript token indexes are matched (in order) by the stream, and where in the stream. */
function align(heard, stream) {
  const n = heard.length;
  const m = stream.length;
  const dp = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1));
  for (let i = 1; i <= n; i += 1) {
    for (let j = 1; j <= m; j += 1) {
      dp[i][j] = same(heard[i - 1], stream[j - 1]) ? dp[i - 1][j - 1] + 1 : Math.max(dp[i - 1][j], dp[i][j - 1]);
    }
  }
  const pairs = [];
  let i = n;
  let j = m;
  while (i > 0 && j > 0) {
    if (same(heard[i - 1], stream[j - 1]) && dp[i][j] === dp[i - 1][j - 1] + 1) {
      pairs.push([i - 1, j - 1]);
      i -= 1;
      j -= 1;
    } else if (dp[i - 1][j] >= dp[i][j - 1]) i -= 1;
    else j -= 1;
  }
  return pairs.reverse();
}

/** Longest run of transcript tokens matched back to back (allowing one skipped word on either side). */
function bestRun(pairs) {
  let best = { start: 0, end: -1, length: 0 };
  let start = 0;
  for (let k = 1; k <= pairs.length; k += 1) {
    const broken = k === pairs.length || pairs[k][0] - pairs[k - 1][0] > 2 || pairs[k][1] - pairs[k - 1][1] > 2;
    if (broken) {
      const length = k - start;
      if (length > best.length) best = { start, end: k - 1, length };
      start = k;
    }
  }
  return best;
}

export function isBackchannel(text) {
  const words = tokens(text);
  return words.length > 0 && words.length <= 4 && words.every((w) => BACKCHANNELS.has(w));
}

/** Short utterances that mean "cancel / decline" ("cancel", "no", "never mind", "don't do it", "decline"...). */
export function isCancel(text) {
  const words = analyse(text).map((w) => w.raw.toLowerCase().replace(/[^\p{L}']/gu, "")).filter(Boolean);
  if (!words.length || words.length > 6) return false;
  return CANCEL_PHRASES.some((phrase) => {
    for (let i = 0; i + phrase.length <= words.length; i += 1) {
      if (phrase.every((p, k) => words[i + k] === p)) return true;
    }
    return false;
  });
}

export class EchoGuard {
  constructor() {
    this.items = []; // {key, tokens, at}
  }

  /** A sentence started playing (or is still playing): remember it. */
  spoken(text, key = text) {
    const now = performance.now();
    const found = this.items.find((item) => item.key === key);
    if (found) found.at = now;
    else this.items.push({ key, tokens: tokens(text), at: now });
    this.items = this.items.filter((item) => now - item.at < WINDOW_MS).slice(-40);
  }

  clear() {
    this.items = [];
  }

  /**
   * Judge a voice transcript. Returns {echo, text, stripped, backchannel, command}:
   * echo = drop it (it was the AI); text = what the user said (echo cut out); stripped = part of it was echo.
   */
  check(transcript, { overlap = false } = {}) {
    const words = analyse(transcript);
    const heard = words.flatMap((w) => w.norm).slice(0, MAX_HEARD);
    const command = heard.length <= 6 && heard.some((t) => COMMAND_WORDS.has(t));
    const result = { echo: false, text: String(transcript || "").trim(), stripped: false, command,
      backchannel: overlap && isBackchannel(transcript) };
    if (!heard.length) return { ...result, echo: false, text: "" };
    const now = performance.now();
    const recent = this.items.filter((item) => now - item.at < WINDOW_MS);
    if (!recent.length) return result;
    const stream = recent.flatMap((item) => item.tokens).slice(-MAX_STREAM);
    if (heard.length === 1) {
      // one word: echo only if the AI just said it and it is not a command ("stop!")
      const lately = this.items.filter((item) => now - item.at < RECENT_MS).flatMap((item) => item.tokens);
      if (overlap && !command && lately.some((t) => same(t, heard[0]))) return { ...result, echo: true };
      return result;
    }
    const pairs = align(heard, stream);
    const run = bestRun(pairs);
    const matched = pairs.length;
    const contiguous = run.length >= matched - 1;
    if (overlap ? matched >= Math.max(2, Math.ceil(heard.length * 0.6)) && run.length >= 2
      : heard.length >= 3 && matched >= Math.ceil(heard.length * 0.9) && contiguous) {
      return { ...result, echo: true };
    }
    if (overlap && run.length >= 4) {
      // echo + the user's own words: cut the echoed run out, keep the rest if it carries meaning
      const cut = new Set(pairs.slice(run.start, run.end + 1).map((p) => p[0]));
      const kept = [];
      let index = 0;
      for (const word of words) {
        const ids = word.norm.map(() => index++);
        if (!ids.length || ids.some((id) => !cut.has(id))) kept.push(word);
      }
      const content = kept.flatMap((w) => w.norm).filter((t) => !STOP_WORDS.has(t));
      const keptCommand = kept.some((w) => w.norm.some((t) => COMMAND_WORDS.has(t)));
      if (content.length >= 2 || keptCommand) return { ...result, text: kept.map((w) => w.raw).join(" "), stripped: true };
      return { ...result, echo: true };
    }
    return result;
  }
}
