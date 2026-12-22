/*! Elvin Ace - charts/jobs.js: follow a queued job from a page (streamed text, progress, steps, result) and keep
    AI buttons in sync with the queue guard. Works on every device: events come over Socket.IO, with a polling
    fallback when the socket is down. */
import { api } from "../core/api.js";
import { on } from "../core/realtime.js";
import { state } from "../core/shell.js";

const FINAL = new Set(["succeeded", "failed", "cancelled", "dead"]);

export function watchJob(jobId, { onDelta, onProgress, onStep, onDone, pollMs = 4000 } = {}) {
  let finished = false;
  const offs = [
    on("job.delta", (e) => { if (e.job_id === jobId) onDelta?.(e.delta || ""); }),
    on("job.progress", (e) => { if (e.job_id === jobId) onProgress?.(e.progress ?? 0, e.message || ""); }),
    on("terminal", (l) => { if (l.job_id === jobId && (l.level === "step" || l.level === "warn" || l.level === "ok")) onStep?.(l.message, l.level); }),
    on("job.done", (e) => { if (e.job_id === jobId) finish(e); }),
  ];
  const timer = setInterval(async () => {
    try {
      const j = await api.get(`/api/jobs/${encodeURIComponent(jobId)}`);
      if (FINAL.has(j.status)) finish({ job_id: jobId, status: j.status, result: j.result, error: j.error });
    } catch { /* keep waiting */ }
  }, pollMs);
  function stop() { finished = true; clearInterval(timer); offs.forEach((off) => off()); }
  async function finish(e) {
    if (finished) return;
    stop();
    let res = e;
    if (e.status === "succeeded" && !e.result) {
      try { const j = await api.get(`/api/jobs/${encodeURIComponent(jobId)}`); res = { ...e, result: j.result }; } catch { /* ignore */ }
    }
    onDone?.(res);
  }
  return stop;
}

/** Promise flavour: resolves with the job result, rejects with an Error carrying the job's error text. */
export function jobResult(jobId, handlers = {}) {
  return new Promise((resolve, reject) => {
    watchJob(jobId, { ...handlers, onDone: (e) => (e.status === "succeeded" ? resolve(e.result || {}) : reject(new Error(e.error || `The job ${e.status}.`))) });
  });
}

/** Mark an AI button busy locally; the shell's queue guard keeps it disabled while the queue is full. */
export function aiBusy(button, busyOn, label = null) {
  if (!button) return;
  button.dataset.localBusy = busyOn ? "1" : "0";
  if (busyOn) {
    if (!button.dataset.idleHtml) button.dataset.idleHtml = button.innerHTML;
    if (label) button.textContent = label;
  } else if (button.dataset.idleHtml) {
    button.innerHTML = button.dataset.idleHtml;
    delete button.dataset.idleHtml;
  }
  button.disabled = busyOn || state.queue?.accepting === false;
}

/** A thin progress bar + status line element that follows a job. */
export function progressLine() {
  const bar = document.createElement("div");
  bar.className = "h-full rounded-full bg-gradient-to-r from-brand-500 to-accent transition-all duration-500";
  bar.style.width = "4%";
  const track = document.createElement("div");
  track.className = "h-1.5 rounded-full bg-surface-3 overflow-hidden";
  track.append(bar);
  const text = document.createElement("p");
  text.className = "text-xs text-ink-muted truncate";
  const root = document.createElement("div");
  root.className = "space-y-1.5 animate-fade";
  root.append(track, text);
  return {
    root,
    set(value, message) {
      if (typeof value === "number") bar.style.width = `${Math.max(4, Math.min(100, Math.round(value * 100)))}%`;
      if (message) text.textContent = message;
    },
  };
}
