/*! Elvin Ace - realtime.js: one Socket.IO connection per tab + a small event bus.
    Server events: queue, terminal, notify, approval, sync, presence, job.start/progress/delta/provider/done, ... */
const handlers = new Map();
let socket = null;
let connected = false;

export function on(event, fn) {
  if (!handlers.has(event)) handlers.set(event, new Set());
  handlers.get(event).add(fn);
  return () => handlers.get(event)?.delete(fn);
}

export function emitLocal(event, data) {
  handlers.get(event)?.forEach((fn) => { try { fn(data); } catch (e) { console.error(e); } });
}

/** onSync("chat", fn) - fn({action, id, data}) whenever any device changes that entity. */
export function onSync(entity, fn) {
  return on("sync", (msg) => { if (!entity || msg.entity === entity) fn(msg); });
}

export function isConnected() { return connected; }

export function send(event, data) {
  return new Promise((resolve) => {
    if (!socket) return resolve(null);
    socket.timeout(8000).emit(event, data, (err, res) => resolve(err ? null : res));
  });
}

/** Fire and forget, without waiting for an answer: pointer moves, frame acknowledgements. */
export function sendFast(event, data) { if (socket && connected) socket.emit(event, data); }

export function connect() {
  if (socket || typeof window.io !== "function") return socket;
  socket = window.io({ path: "/socket.io", transports: ["websocket", "polling"], reconnectionDelayMax: 8000 });
  socket.on("connect", () => { connected = true; emitLocal("connection", { connected: true }); });
  socket.on("disconnect", () => { connected = false; emitLocal("connection", { connected: false }); });
  socket.on("connect_error", () => { connected = false; emitLocal("connection", { connected: false }); });
  socket.onAny((event, data) => emitLocal(event, data));
  return socket;
}
