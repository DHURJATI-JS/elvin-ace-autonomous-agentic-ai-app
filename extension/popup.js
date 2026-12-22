/* Elvin Ace Connector - popup / options page: pair with the app, show the connection, summarize or scan the page. */
const ext = globalThis.browser ?? globalThis.chrome;
const $ = (id) => document.getElementById(id);
const LABELS = { connected: "Connected to Elvin Ace", connecting: "Connecting…", disconnected: "Disconnected", error: "Cannot connect",
  revoked: "Removed in the app - pair again", unpaired: "Not paired yet", idle: "Starting…" };

async function ask(type, extra = {}) {
  const res = await ext.runtime.sendMessage({ type, ...extra });
  if (!res || !res.ok) throw new Error(res?.error || "no answer from the extension");
  return res.result;
}
function showError(e) {
  const box = $("error");
  box.textContent = e ? String(e.message || e) : "";
  box.hidden = !e;
}
async function refresh() {
  let st;
  try { st = await ask("status"); } catch (e) { showError(e); return; }
  const status = $("status");
  status.dataset.state = st.state;
  status.textContent = `${LABELS[st.state] || st.state}${st.detail ? ` - ${st.detail}` : ""}`;
  $("paired").hidden = !st.paired;
  $("pairing").hidden = st.paired;
  $("server-label").textContent = st.server;
  $("name-label").textContent = st.name || "(unnamed)";
  $("enabled").checked = st.enabled;
  $("summarize").disabled = st.state !== "connected";
}
function out(text) { const box = $("out"); box.hidden = false; box.textContent = text; }

$("pair-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  showError(null);
  const btn = e.submitter;
  if (btn) btn.disabled = true;
  try {
    const res = await ask("pair", { server: $("server").value, code: $("code").value, name: $("name").value });
    out(`Paired as “${res.name}”.`);
  } catch (err) { showError(err); } finally { if (btn) btn.disabled = false; refresh(); }
});
$("token-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  showError(null);
  try { await ask("set-token", { server: $("t-server").value, token: $("t-token").value }); $("t-token").value = ""; } catch (err) { showError(err); }
  refresh();
});
$("enabled").addEventListener("change", async (e) => { try { await ask("enable", { enabled: e.target.checked }); } catch (err) { showError(err); } setTimeout(refresh, 600); });
$("unpair").addEventListener("click", async () => {
  if (!window.confirmUnpair) { window.confirmUnpair = true; $("unpair").textContent = "Click again to unpair"; setTimeout(() => { window.confirmUnpair = false; $("unpair").textContent = "Unpair this browser"; }, 4000); return; }
  try { await ask("unpair"); } catch (err) { showError(err); }
  refresh();
});
$("summarize").addEventListener("click", async () => {
  showError(null);
  out("Asking Elvin Ace… (the page text is sent to your own app only)");
  try { const r = await ask("summarize"); out(r.summary || "(empty summary)"); } catch (err) { $("out").hidden = true; showError(err); }
});
$("scan").addEventListener("click", async () => {
  showError(null);
  try {
    const r = await ask("scan");
    const c = r.counts || {};
    out(`${c.total} clickables (${c.visible} on screen, ${c.both} confirmed by source+DOM, ${c.source_only} only in the source)\n\n`
      + r.elements.slice(0, 25).map((e) => `#${e.id} ${e.kind}: ${e.text || e.href || ""}`).join("\n"));
  } catch (err) { showError(err); }
});
refresh();
setInterval(refresh, 2500);
