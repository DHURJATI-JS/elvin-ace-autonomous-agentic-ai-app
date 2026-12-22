/*! Elvin Ace - api.js: fetch wrapper (CSRF header, idempotency key per action, JSON, readable errors). */
const meta = (name) => document.querySelector(`meta[name="${name}"]`)?.getAttribute("content") ?? "";
const CSRF = meta("csrf-token");
const CSRF_HEADER = meta("csrf-header") || "X-CSRF-Token";

export class ApiError extends Error {
  constructor(status, detail, body) {
    super(detail || `HTTP ${status}`);
    this.status = status;
    this.body = body;
  }
}

export const newKey = () => (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(16).slice(2)}`);

function detailOf(body, status) {
  if (!body) return `HTTP ${status}`;
  if (Array.isArray(body.detail)) return body.detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
  return body.detail || body.error || `HTTP ${status}`;
}

export async function request(method, url, data, { idempotent = true, raw = false, signal, headers = {} } = {}) {
  const opts = { method, credentials: "same-origin", headers: { Accept: "application/json", ...headers }, signal };
  if (method !== "GET" && method !== "HEAD") {
    opts.headers[CSRF_HEADER] = CSRF;
    if (idempotent) opts.headers["X-Idempotency-Key"] = typeof idempotent === "string" ? idempotent : newKey();
    if (data instanceof FormData) opts.body = data;
    else if (data !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(data);
    }
  }
  const res = await fetch(url, opts);
  if (raw) return res;
  let body = null;
  const text = await res.text();
  try { body = text ? JSON.parse(text) : null; } catch { body = { detail: text.slice(0, 300) }; }
  if (!res.ok) throw new ApiError(res.status, detailOf(body, res.status), body);
  return body;
}

export const api = {
  get: (url, opts) => request("GET", url, undefined, opts),
  post: (url, data, opts) => request("POST", url, data, opts),
  put: (url, data, opts) => request("PUT", url, data, opts),
  patch: (url, data, opts) => request("PATCH", url, data, opts),
  del: (url, data, opts) => request("DELETE", url, data, opts),
  csrf: () => CSRF,
  csrfHeader: () => CSRF_HEADER,
};

export function qs(params) {
  const p = new URLSearchParams();
  Object.entries(params || {}).forEach(([k, v]) => { if (v !== undefined && v !== null && v !== "") p.set(k, v); });
  const s = p.toString();
  return s ? `?${s}` : "";
}
