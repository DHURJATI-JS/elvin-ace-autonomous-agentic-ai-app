/*! Elvin Ace - Settings › Location & currency: the detected or chosen location ("Detect again" re-runs the offline
    detection: memories, Windows region, time zone), the price currency (Auto follows the country) and the status of
    the daily exchange rates. Changes sync to every device. */
import { api } from "../core/api.js";
import { $, el, timeAgo, toast } from "../core/ui.js";
import { onSync } from "../core/realtime.js";
import { saving } from "../core/saving.js";

const section = $("#location");
let opts = { countries: [], timezones: [], currencies: [], zones_by_country: {} };
let last = null;

function fillCountries() {
  $("#loc-country").replaceChildren(el("option", { value: "", text: "- choose your country -" }),
    ...opts.countries.map((c) => el("option", { value: c.code, text: `${c.name} (${c.code})` })));
}

function fillZones(cc, selected) {
  const own = opts.zones_by_country[cc] || [];
  const list = own.length ? own : opts.timezones;
  const sel = $("#loc-tz");
  sel.replaceChildren(...list.map((z) => el("option", { value: z, text: z.replace(/_/g, " ") })));
  if (selected && !list.includes(selected)) sel.prepend(el("option", { value: selected, text: selected.replace(/_/g, " ") }));
  sel.value = selected || list[0] || "";
}

function fillCurrencies(d) {
  const sel = $("#loc-currency");
  const auto = d?.currency?.mode === "auto" ? `Auto (${d.currency.code})` : `Auto (${d?.local_currency || "from your country"})`;
  sel.replaceChildren(el("option", { value: "auto", text: auto }), ...opts.currencies.map((c) => el("option", { value: c, text: c })));
  if (d) sel.value = d.currency.mode === "auto" ? "auto" : d.currency.code;
}

function render(d) {
  last = d;
  const loc = d.location || {};
  $("#loc-country").value = loc.country || "";
  fillZones(loc.country, loc.timezone);
  $("#loc-region").value = loc.region || "";
  $("#loc-city").value = loc.city || "";
  const badge = $("#loc-source");
  badge.className = `badge ${loc.known ? (loc.mode === "manual" ? "badge-ok" : "badge-brand") : "badge-warn"}`;
  badge.textContent = !loc.known ? "Not set - Global sections only" : loc.mode === "manual" ? "Set by you" : `Auto · from ${loc.source_label}`;
  badge.title = loc.detected_at ? `${loc.mode === "manual" ? "Saved" : "Detected"} ${timeAgo(loc.detected_at)}` : "";
  fillCurrencies(d);
  const fx = d.fx || {};
  const sources = (fx.sources || []).map((s) => s.name).join(", ");
  $("#fx-status").textContent = fx.available
    ? `Exchange rates as of ${fx.as_of || "?"}${fx.stale ? " (cached - offline or out of date)" : ""} · ${fx.count} currencies${sources ? ` · ${sources}` : ""}`
    : "No exchange rates downloaded yet - they arrive with the daily update or “Update exchange rates”.";
  $("#loc-disclaimer").textContent = d.disclaimer || "";
}

async function load() {
  try { render(await api.get("/api/settings/location")); } catch (e) { toast(e.message, { level: "error", title: "Location" }); }
}

async function init() {
  try { opts = await api.get("/api/settings/location/options"); } catch (e) { toast(e.message, { level: "error", title: "Location" }); }
  fillCountries();
  await load();
  $("#loc-country").addEventListener("change", (e) => fillZones(e.target.value, null));
  $("#loc-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    e.stopPropagation();
    const country = $("#loc-country").value;
    if (!country) { $("#loc-country").focus(); return; }
    const { ok, value } = await saving(e.submitter || $("#loc-form [type=submit], #loc-form button"), () => api.put("/api/settings/location",
      { country, region: $("#loc-region").value.trim(), city: $("#loc-city").value.trim(), timezone: $("#loc-tz").value }),
    { saved: (r) => `Saved: ${r.location.label}. “Update now” on the News page fetches local items` });
    if (ok) render(value);
  });
  $("#loc-detect").addEventListener("click", async () => {
    try {
      const r = await api.post("/api/settings/location/detect", {});
      render(r);
      toast(r.location.known ? `Detected: ${r.location.label} (from ${r.location.source_label}).` : "Nothing found - choose your country.", { level: r.location.known ? "success" : "warn" });
    } catch (err) { toast(err.message, { level: "error" }); }
  });
  $("#loc-currency").addEventListener("change", async ({ target }) => {
    const { ok, value } = await saving(target, () => api.put("/api/settings/currency", { code: target.value }),
      { saved: (r) => `Saved: prices in ${r.currency.code}`, undo: () => { if (last) fillCurrencies(last); } });
    if (ok) render(value);
  });
  $("#fx-refresh").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const r = await api.post("/api/settings/currency/rates", {});
      render(r);
      toast(r.ok ? "Exchange rates updated." : r.error || "Exchange rates could not be downloaded.", { level: r.ok ? "success" : "warn" });
    } catch (err) { toast(err.message, { level: "error" }); } finally { btn.disabled = false; }
  });
  onSync("location", ({ data }) => { if (data?.location) render(data); });
}

if (section) init();
