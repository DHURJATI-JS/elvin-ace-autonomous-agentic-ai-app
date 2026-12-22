/*! Elvin Ace - joining a chat reply that is already streaming: its text and its steps timeline
    (pure helpers, no DOM: tested with node). */

/* Deltas carry no offsets. ``base`` is what the server has saved (a prefix of the reply), ``live`` the deltas this
   page received since it started listening (a later slice of the same reply). Returns {text, skip}: the reply so far
   and how many characters of the NEXT deltas ``base`` already holds (it can be ahead of the deltas seen here) - or
   null while the two do not overlap yet (the saved copy is older than the first delta seen here: ask again). */
export function mergeStream(base, live) {
  const saved = base || "";
  if (!live) return { text: saved, skip: 0 };
  // 1) the saved copy holds everything seen here (it may be ahead): find ``live`` inside it, latest place first
  if (saved.length >= live.length) {
    const probe = live.slice(0, Math.min(16, live.length));
    for (let at = saved.lastIndexOf(probe); at !== -1; at = at ? saved.lastIndexOf(probe, at - 1) : -1) {
      if (saved.startsWith(live, at)) return { text: saved, skip: saved.length - at - live.length };
    }
  }
  // 2) the saved copy ends inside ``live``: the longest overlap of its end with the start of ``live``
  const least = Math.min(8, live.length);
  const last = saved.charAt(saved.length - 1);
  for (let k = Math.min(saved.length, live.length); k >= least && k > 0; k -= 1) {
    if (live.charAt(k - 1) === last && saved.endsWith(live.slice(0, k))) return { text: saved + live.slice(k), skip: 0 };
  }
  return null;
}

/* Drop the part of a delta that the merged text already holds; returns [rest of the delta, skip left]. */
export function skipKnown(delta, skip) {
  if (!skip || skip <= 0) return [delta, 0];
  const cut = Math.min(skip, delta.length);
  return [delta.slice(cut), skip - cut];
}

/* ------------------------------------------------------------ steps timeline ({level, text} lines) */
/* Lines compare by level + text; the server collapses spaces and cuts long lines, so only their start counts. */
export const stepKey = (line) => `${line?.level}|${String(line?.text ?? "").split(/\s+/).filter(Boolean).join(" ").slice(0, 160)}`;

function sameRun(keys, at, run, length) {
  for (let i = 0; i < length; i += 1) if (keys[at + i] !== run[i]) return false;
  return true;
}

/* The steps of a reply this page joins while it runs. ``saved``: every line the server had logged when it answered
   (oldest first); ``live``: the lines this page received live since just before it asked (in order, they may
   overlap ``saved``). Returns {lines, pending}: the timeline without duplicates, and the saved lines whose live
   events may still be on their way (a line is saved before it is sent) - skipPending drops those when they come. */
export function mergeSteps(saved = [], live = []) {
  const s = saved.map(stepKey);
  const b = live.map(stepKey);
  if (!b.length) return { lines: saved.slice(), pending: saved.slice(-1) };
  // 1) the live lines continue the saved ones: the longest end of ``saved`` that starts ``live``
  for (let k = Math.min(s.length, b.length); k > 0; k -= 1) {
    if (sameRun(s, s.length - k, b, k)) return { lines: saved.concat(live.slice(k)), pending: [] };
  }
  // 2) every live line is saved already and more saved lines follow them: their events are still on the way
  for (let at = s.length - b.length; at >= 0; at -= 1) {
    if (sameRun(s, at, b, b.length)) return { lines: saved.slice(), pending: saved.slice(at + b.length) };
  }
  // 3) no overlap: the live lines came after everything saved
  return { lines: saved.concat(live), pending: [] };
}

/* A live line the merged timeline already holds? Returns [skip it, the pending lines left]. */
export function skipPending(line, pending) {
  if (pending?.length && stepKey(pending[0]) === stepKey(line)) return [true, pending.slice(1)];
  return [false, []];
}
