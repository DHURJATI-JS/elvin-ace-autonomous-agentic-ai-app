/*! Elvin Ace - office/charts.js: Chart.js wrapper shared by sheets (charts from ranges) and slides (chart elements).
    Chart.js is the UMD build loaded by the template (/static/vendor/chart.umd.min.js -> window.Chart).
    chart = { kind, title, labels: [...], series: [{ name, data: [...] }], palette, stacked, legend, trend } */
import { META } from "./common.js";
import { isErr, parseRange, refStr } from "./formula.js";

export const KIND_LABELS = {
  bar: "Columns", hbar: "Bars (horizontal)", stacked: "Stacked columns", line: "Line", area: "Area", pie: "Pie",
  doughnut: "Doughnut", radar: "Radar", polar: "Polar area", scatter: "Scatter (X / Y)", combo: "Combo (columns + line)",
};
const PIE_LIKE = new Set(["pie", "doughnut", "polar"]);
const CARTESIAN = new Set(["bar", "hbar", "stacked", "line", "area", "scatter", "combo"]);

export const isDark = () => document.documentElement.classList.contains("dark");

export function alpha(color, a) {
  const m = /^#([0-9a-f]{6}|[0-9a-f]{3})(?![0-9a-f])/i.exec(color || "");
  if (!m) return color;
  let h = m[1];
  if (h.length === 3) h = h.split("").map((c) => c + c).join("");
  const n = parseInt(h, 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
}

export function paletteColors(name, theme = null) {
  if ((name === "theme" || !name) && theme?.accent?.length) return [...theme.accent, ...(META.palettes?.[theme.palette || "brand"] || [])];
  return META.palettes?.[name] || META.palettes?.brand || ["#7c5cff", "#22d3ee", "#f472b6", "#f59e0b", "#22c55e", "#3b82f6", "#ef4444", "#a3e635"];
}

/** Least-squares straight line through the numeric points (null where the input is null). */
export function linearTrend(ys) {
  const pts = ys.map((y, i) => [i, y]).filter(([, y]) => typeof y === "number" && Number.isFinite(y));
  if (pts.length < 2) return ys.map(() => null);
  const n = pts.length;
  const sx = pts.reduce((a, [x]) => a + x, 0);
  const sy = pts.reduce((a, [, y]) => a + y, 0);
  const sxx = pts.reduce((a, [x]) => a + x * x, 0);
  const sxy = pts.reduce((a, [x, y]) => a + x * y, 0);
  const den = n * sxx - sx * sx;
  const slope = den ? (n * sxy - sx * sy) / den : 0;
  const icept = (sy - slope * sx) / n;
  return ys.map((_, i) => Math.round((icept + slope * i) * 1e6) / 1e6);
}

const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : typeof v === "boolean" ? Number(v) : null);
const label = (v) => (v === null || v === undefined ? "" : isErr(v) ? v.code : String(v));

/** Turn a sheet range into chart data. values = { "A1": computedValue }. series "cols": each column after the first is
    a series (first row = names); "rows": each row after the first is a series (first column = names). */
export function chartFromRange(values, rangeText, { series = "cols" } = {}) {
  let c1; let r1; let c2; let r2;
  try { [c1, r1, c2, r2] = parseRange(rangeText); } catch { return { labels: [], series: [] }; }
  const get = (c, r) => values[refStr(c, r)] ?? null;
  const byCols = series !== "rows";
  const outer = byCols ? [c1, c2] : [r1, r2];
  const inner = byCols ? [r1, r2] : [c1, c2];
  const at = (o, i) => (byCols ? get(o, i) : get(i, o));
  // header line (series names) and label line (categories) are detected from the content
  const firstOuterNumeric = (() => { for (let i = inner[0]; i <= inner[1]; i += 1) { if (num(at(outer[0], i)) === null && at(outer[0], i) !== null) return false; } return true; })();
  const headerNumeric = (() => { for (let o = outer[0] + 1; o <= outer[1]; o += 1) { if (num(at(o, inner[0])) === null && at(o, inner[0]) !== null) return false; } return true; })();
  const hasLabels = outer[1] > outer[0] && !firstOuterNumeric;
  const hasHeader = inner[1] > inner[0] && !headerNumeric;
  const start = hasHeader ? inner[0] + 1 : inner[0];
  const labels = [];
  for (let i = start; i <= inner[1]; i += 1) labels.push(hasLabels ? label(at(outer[0], i)) : String(i - start + 1));
  const out = [];
  for (let o = hasLabels ? outer[0] + 1 : outer[0]; o <= outer[1] && out.length < 16; o += 1) {
    const data = [];
    for (let i = start; i <= inner[1]; i += 1) data.push(num(at(o, i)));
    out.push({ name: hasHeader ? label(at(o, inner[0])) : `Series ${out.length + 1}`, data });
  }
  return { labels: labels.slice(0, 1000), series: out };
}

/** Chart.js config for a chart spec. opts: { theme, dark, animate, compact, textColor } */
export function chartConfig(chart, { theme = null, dark = isDark(), animate = true, compact = false, textColor = null } = {}) {
  const kind = chart?.kind || "bar";
  const colors = paletteColors(chart?.palette || "theme", theme);
  const ink = textColor || (theme ? (theme.text || (dark ? "#e5e7eb" : "#374151")) : (dark ? "#d4d7e3" : "#3f4555"));
  const grid = dark || theme?.dark ? "rgba(255,255,255,.10)" : "rgba(15,23,42,.10)";
  const series = (chart?.series || []).filter((s) => Array.isArray(s.data));
  const labels = (chart?.labels || []).map((l) => (l === null || l === undefined ? "" : String(l)));
  const fontSize = compact ? 10 : 12;
  let type = kind;
  if (kind === "hbar" || kind === "stacked" || kind === "combo") type = "bar";
  else if (kind === "area") type = "line";
  else if (kind === "polar") type = "polarArea";
  const datasets = [];
  if (PIE_LIKE.has(kind)) {
    const s = series[0] || { name: "", data: [] };
    datasets.push({ label: s.name || "", data: s.data.map((v) => v ?? 0), backgroundColor: labels.map((_, i) => (kind === "polar" ? alpha(colors[i % colors.length], 0.72) : colors[i % colors.length])),
      borderColor: theme?.dark || dark ? "rgba(0,0,0,.35)" : "#ffffff", borderWidth: 2, hoverOffset: 10 });
  } else if (kind === "scatter") {
    series.forEach((s, i) => {
      const pts = s.data.map((y, k) => ({ x: Number(labels[k]), y })).filter((p) => Number.isFinite(p.x) && typeof p.y === "number");
      datasets.push({ label: s.name || `Series ${i + 1}`, data: pts, backgroundColor: alpha(colors[i % colors.length], 0.8), borderColor: colors[i % colors.length], pointRadius: compact ? 3 : 5, pointHoverRadius: 7 });
    });
  } else {
    series.forEach((s, i) => {
      const c = colors[i % colors.length];
      const isLineInCombo = kind === "combo" && series.length > 1 && i === series.length - 1;
      const ds = { label: s.name || `Series ${i + 1}`, data: s.data, backgroundColor: kind === "area" ? alpha(c, 0.22) : (type === "line" || isLineInCombo ? c : alpha(c, 0.85)),
        borderColor: c, borderWidth: type === "line" || isLineInCombo ? 2.5 : 0, borderRadius: type === "bar" && !isLineInCombo ? 6 : 0,
        tension: 0.35, fill: kind === "area" ? "origin" : false, pointRadius: compact ? 0 : 3, pointHoverRadius: 6, spanGaps: true };
      if (isLineInCombo) Object.assign(ds, { type: "line", yAxisID: "y", order: 0 });
      if (kind === "radar") Object.assign(ds, { backgroundColor: alpha(c, 0.18), borderWidth: 2, pointRadius: compact ? 0 : 3 });
      datasets.push(ds);
    });
    if (chart?.trend && series[0] && CARTESIAN.has(kind) && kind !== "scatter") {
      datasets.push({ type: "line", label: `${series[0].name || "Series 1"} trend`, data: linearTrend(series[0].data), borderColor: ink, borderDash: [6, 5], borderWidth: 1.6, pointRadius: 0, fill: false, order: -1, backgroundColor: "transparent", isTrend: true });
    }
  }
  const showLegend = chart?.legend !== false && (datasets.length > 1 || PIE_LIKE.has(kind));
  const options = {
    responsive: true, maintainAspectRatio: false, color: ink,
    animation: animate ? { duration: 650, easing: "easeOutQuart" } : false,
    plugins: {
      legend: { display: showLegend, position: PIE_LIKE.has(kind) ? "right" : "bottom", labels: { color: ink, boxWidth: 12, boxHeight: 12, usePointStyle: true, font: { size: fontSize },
        sort: (a, b, data) => Number(!!data.datasets[a.datasetIndex]?.isTrend) - Number(!!data.datasets[b.datasetIndex]?.isTrend) } },
      title: { display: !!chart?.title, text: chart?.title || "", color: ink, font: { size: compact ? 12 : 15, weight: "600" }, padding: { bottom: compact ? 4 : 10 } },
      tooltip: { enabled: !compact },
    },
    layout: { padding: compact ? 4 : 8 },
  };
  if (CARTESIAN.has(kind)) {
    const stacked = kind === "stacked" || !!chart?.stacked;
    const axis = (extra = {}) => ({ stacked, grid: { color: grid }, ticks: { color: ink, font: { size: fontSize }, maxRotation: 45 }, border: { color: grid }, ...extra });
    options.scales = { x: axis(kind === "scatter" ? { type: "linear" } : {}), y: axis({ beginAtZero: true }) };
    if (kind === "hbar") options.indexAxis = "y";
  } else if (kind === "radar" || kind === "polar") {
    options.scales = { r: { grid: { color: grid }, angleLines: { color: grid }, pointLabels: { color: ink, font: { size: fontSize } }, ticks: { color: ink, backdropColor: "transparent", font: { size: fontSize - 2 } } } };
  }
  return { type: kind === "scatter" ? "scatter" : type, data: { labels: kind === "scatter" ? undefined : labels, datasets }, options };
}

/** Draw (or redraw) a chart on a canvas. Returns the Chart instance (null when Chart.js is unavailable). */
export function renderChart(canvas, chart, opts = {}) {
  const ChartJs = window.Chart;
  if (!ChartJs) {
    const ctx = canvas.getContext("2d");
    if (ctx) { ctx.font = "13px system-ui"; ctx.fillStyle = "#888"; ctx.fillText("Charts need Chart.js", 12, 24); }
    return null;
  }
  const prev = ChartJs.getChart(canvas);
  if (prev) prev.destroy();
  return new ChartJs(canvas, chartConfig(chart, opts));
}

/** Chart -> PNG data URL (e.g. for a document image). Draws off-screen at the given size. */
export async function chartImage(chart, { width = 960, height = 540, theme = null, background = "#ffffff" } = {}) {
  if (!window.Chart) return null;
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const holder = document.createElement("div");
  holder.style.position = "fixed";
  holder.style.left = "-10000px";
  holder.style.width = `${width}px`;
  holder.style.height = `${height}px`;
  holder.append(canvas);
  document.body.append(holder);
  const cfg = chartConfig(chart, { theme, dark: false, animate: false });
  cfg.options.responsive = false;
  cfg.options.devicePixelRatio = 1;
  cfg.plugins = [{ id: "bg", beforeDraw: (c) => { const ctx = c.ctx; ctx.save(); ctx.fillStyle = background; ctx.fillRect(0, 0, c.width, c.height); ctx.restore(); } }];
  const inst = new window.Chart(canvas, cfg);
  const url = canvas.toDataURL("image/png");
  inst.destroy();
  holder.remove();
  return url;
}
