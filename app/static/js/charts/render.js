/*! Elvin Ace - charts/render.js: turns the server's declarative chart spec ({charts: [...]}) into Chart.js charts.
    Theme-aware (validated categorical palette, light + dark steps, re-rendered when the theme flips), one axis per
    chart, thin marks, legends only for 2+ series, crosshair tooltips, reference lines and an accessible table view.
    Labels and values always go through textContent (they can come from files, feeds or the AI). */
import { el } from "../core/ui.js";

const PALETTE = {
  light: ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"],
  dark: ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"],
};
export const STATUS = { good: "#0aac23", warning: "#fbb315", serious: "#f18a59", critical: "#dc3c3d" };
const reduceMotion = () => window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

export function isDark() { return document.documentElement.classList.contains("dark"); }

function cssVar(name, fallback) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}

export function theme() {
  const dark = isDark();
  return {
    dark,
    series: dark ? PALETTE.dark : PALETTE.light,
    text: cssVar("--ink", dark ? "#e9ebf3" : "#14161f"),
    muted: cssVar("--ink-muted", dark ? "#a1a7bb" : "#545b70"),
    grid: dark ? "#232838" : "#e7e8ef",
    axis: dark ? "#3a4052" : "#c2c4cc",
    surface: cssVar("--s1", dark ? "#0f1118" : "#ffffff"),
    up: dark ? "#53c556" : "#006c10",
    down: STATUS.critical,
  };
}

export function alpha(hex, a) {
  const n = parseInt(String(hex).replace("#", ""), 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
}

/** Number formatting by the chart's format (number | integer | currency | percent). */
export function fmt(value, chart = {}, { compact = false } = {}) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "–";
  const v = Number(value);
  const opts = {};
  if (compact && Math.abs(v) >= 10000) { opts.notation = "compact"; opts.maximumFractionDigits = 1; }
  else if (chart.format === "integer") opts.maximumFractionDigits = 0;
  else if (chart.decimals !== undefined && chart.decimals !== null) { opts.maximumFractionDigits = chart.decimals; opts.minimumFractionDigits = compact ? 0 : Math.min(chart.decimals, 2); }
  else opts.maximumFractionDigits = Math.abs(v) >= 1000 ? 0 : Math.abs(v) >= 1 ? 2 : 4;
  if (chart.format === "currency" && /^[A-Z]{3}$/.test(chart.currency || "")) {
    try { return new Intl.NumberFormat(undefined, { style: "currency", currency: chart.currency, ...opts }).format(v); } catch { /* unknown code */ }
  }
  const text = new Intl.NumberFormat(undefined, opts).format(v);
  return chart.format === "percent" ? `${text}%` : text;
}

/* ---------------------------------------------------------------- inline plugins */
const crosshair = {
  id: "elvinCrosshair",
  afterDatasetsDraw(chart) {
    const active = chart.tooltip?.getActiveElements?.() || [];
    if (!active.length || chart.config.type !== "line") return;
    const { ctx, chartArea } = chart;
    const x = active[0].element.x;
    ctx.save();
    ctx.strokeStyle = chart.options.plugins.elvinTheme?.axis || "#999";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, chartArea.top);
    ctx.lineTo(x, chartArea.bottom);
    ctx.stroke();
    ctx.restore();
  },
};

const references = {
  id: "elvinRefs",
  afterDatasetsDraw(chart, _args, opts) {
    const lines = opts?.lines || [];
    if (!lines.length) return;
    const horizontal = chart.options.indexAxis === "y";
    const scale = horizontal ? chart.scales.x : chart.scales.y;
    if (!scale) return;
    const { ctx, chartArea } = chart;
    ctx.save();
    ctx.setLineDash([6, 4]);
    ctx.lineWidth = 1.5;
    ctx.strokeStyle = opts.color;
    ctx.fillStyle = opts.color;
    ctx.font = "11px system-ui, 'Segoe UI', sans-serif";
    for (const line of lines) {
      const p = scale.getPixelForValue(line.value);
      if (!Number.isFinite(p)) continue;
      ctx.beginPath();
      if (horizontal) { ctx.moveTo(p, chartArea.top); ctx.lineTo(p, chartArea.bottom); }
      else { ctx.moveTo(chartArea.left, p); ctx.lineTo(chartArea.right, p); }
      ctx.stroke();
      const text = `${line.label} ${line.text}`;
      if (horizontal) ctx.fillText(text, Math.min(p + 4, chartArea.right - ctx.measureText(text).width), chartArea.top + 10);
      else ctx.fillText(text, Math.max(chartArea.left + 4, chartArea.right - ctx.measureText(text).width - 2), p - 4);
    }
    ctx.restore();
  },
};

/* ---------------------------------------------------------------- spec -> Chart.js config */
export function buildConfig(spec) {
  const T = theme();
  const kind = spec.type;
  const base = kind === "area" ? "line" : kind === "histogram" ? "bar" : kind;
  const radial = base === "pie" || base === "doughnut";
  const horizontal = !!spec.horizontal && base === "bar";
  let seriesIndex = 0;
  const datasets = (spec.datasets || []).map((ds) => {
    const role = ds.role || "series";
    const colorIdx = ds.color ?? (role === "series" ? seriesIndex : 0);
    if (role === "series") seriesIndex += 1;
    const c = T.series[colorIdx % T.series.length];
    const out = { label: ds.label || "", data: ds.data || [], hidden: !!ds.hidden, _spec: ds, _color: c };
    if (radial) {
      out.backgroundColor = (spec.labels || []).map((_, i) => T.series[i % T.series.length]);
      out.borderColor = T.surface;
      out.borderWidth = 2;
      out.hoverOffset = 6;
      return out;
    }
    const markType = ds.kind || base;
    if (markType === "line" || base === "scatter") {
      if (ds.kind) out.type = ds.kind;
      const n = (ds.data || []).length;
      out.borderColor = role === "band" ? alpha(c, 0.45) : role === "muted" ? T.muted : c;
      out.backgroundColor = role === "band" ? alpha(c, 0.14) : alpha(c, 0.10);
      out.borderWidth = role === "band" ? 1 : 2;
      out.pointRadius = base === "scatter" ? 4 : (role === "series" && n <= 24 ? 3 : 0);
      out.pointHoverRadius = 5;
      out.pointBackgroundColor = c;
      out.pointBorderColor = T.surface;
      out.pointBorderWidth = 2;
      out.pointHitRadius = 12;
      out.tension = base === "scatter" ? 0 : 0.15;
      out.borderCapStyle = "round";
      out.borderJoinStyle = "round";
      out.spanGaps = true;
      out.fill = ds.fill !== undefined ? ds.fill : kind === "area" ? "origin" : false;
      if (ds.dashed) out.borderDash = [6, 4];
      if (base === "scatter") out.showLine = false;
    } else {
      out.backgroundColor = c;
      out.hoverBackgroundColor = alpha(c, 0.82);
      out.borderSkipped = "start";
      out.borderRadius = kind === "histogram" ? 2 : 4;
      out.maxBarThickness = 24;
      if (kind === "histogram") {
        out.barPercentage = 1; out.categoryPercentage = 1; out.borderWidth = 1; out.borderColor = T.surface;
        out.maxBarThickness = undefined;
      }
      if (ds.stack) out.stack = ds.stack;
    }
    return out;
  });
  const legendItems = datasets.filter((d) => d._spec?.legend !== false).length;
  const showLegend = radial || legendItems >= 2;
  const valueAxis = { color: T.muted, callback: (v) => fmt(v, spec, { compact: true }) };
  const gridLine = { color: T.grid, lineWidth: 1, drawTicks: false };
  const axisTitle = (text) => ({ display: !!text, text: text || "", color: T.muted, font: { size: 11.5 } });
  const scales = {};
  if (!radial) {
    const catAxis = { grid: { display: false }, border: { color: T.axis }, ticks: { color: T.muted, maxTicksLimit: horizontal ? 30 : 9, autoSkipPadding: 12, maxRotation: 0 } };
    const valAxis = { grid: gridLine, border: { display: false }, ticks: valueAxis, beginAtZero: base === "bar" || !!spec.begin_at_zero };
    if (base === "scatter") {
      scales.x = { type: "linear", grid: gridLine, border: { color: T.axis }, ticks: valueAxis, title: axisTitle(spec.x_title) };
      scales.y = { type: "linear", grid: gridLine, border: { display: false }, ticks: valueAxis, title: axisTitle(spec.y_title) };
    } else if (horizontal) {
      scales.y = { ...catAxis, title: axisTitle(spec.x_title) };
      scales.x = { ...valAxis, title: axisTitle(spec.y_title) };
    } else {
      scales.x = { ...catAxis, title: axisTitle(spec.x_title) };
      scales.y = { ...valAxis, title: axisTitle(spec.y_title) };
    }
    if (spec.stacked) { scales.x.stacked = true; scales.y.stacked = true; }
  }
  return {
    type: base,
    data: { labels: base === "scatter" ? undefined : spec.labels || [], datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: reduceMotion() ? false : { duration: 450 },
      indexAxis: horizontal ? "y" : "x",
      interaction: base === "scatter" || radial ? { mode: "nearest", intersect: radial } : { mode: "index", intersect: false },
      layout: { padding: { top: 6, right: 8 } },
      scales,
      plugins: {
        elvinTheme: { axis: T.axis },
        elvinRefs: { lines: (spec.reference || []).map((r) => ({ ...r, text: fmt(r.value, spec) })), color: T.muted },
        legend: {
          display: showLegend, position: "top", align: "start",
          labels: {
            color: T.muted, boxWidth: 14, boxHeight: 8, usePointStyle: true, padding: 14, pointStyle: "rectRounded",
            filter: (item, data) => item.datasetIndex === undefined || data.datasets[item.datasetIndex]?._spec?.legend !== false,
            // swatches in the series colour (Chart.js would take the point ring colour, which is the surface)
            ...(radial ? {} : {
              generateLabels(chart) {
                const items = window.Chart.defaults.plugins.legend.labels.generateLabels(chart);
                for (const item of items) {
                  const ds = chart.data.datasets[item.datasetIndex];
                  if (!ds?._color) continue;
                  item.fillStyle = ds._spec?.role === "band" ? alpha(ds._color, 0.4) : ds._color;
                  item.strokeStyle = ds._color;
                  item.lineWidth = 0;
                  item.pointStyle = ds._spec?.dashed ? "dash" : "rectRounded";
                  item.fontColor = T.muted;
                }
                return items;
              },
            }),
          },
        },
        tooltip: {
          backgroundColor: T.dark ? "rgba(29,33,48,.96)" : "rgba(20,22,31,.94)", titleColor: "#e9ebf3", bodyColor: "#e9ebf3",
          padding: 10, cornerRadius: 10, boxPadding: 4, usePointStyle: true,
          callbacks: {
            labelColor(ctx) {
              if (radial) {
                const bg = ctx.dataset.backgroundColor;
                const c = Array.isArray(bg) ? bg[ctx.dataIndex % bg.length] : bg;
                return { borderColor: c, backgroundColor: c };
              }
              const c = ctx.dataset._color || T.muted;
              return { borderColor: c, backgroundColor: c, borderWidth: 2 };
            },
            labelPointStyle() { return { pointStyle: base === "line" ? "line" : "rectRounded", rotation: 0 }; },
            label(ctx) {
              const ds = ctx.dataset._spec || {};
              const name = radial ? ctx.label : (ds.tooltip_label || ds.label || "");
              if (base === "scatter") return `${name}: (${fmt(ctx.parsed.x, spec)}, ${fmt(ctx.parsed.y, spec)})`;
              const v = radial ? ctx.parsed : horizontal ? ctx.parsed.x : ctx.parsed.y;
              return `${fmt(v, spec)}  ${name}`;
            },
          },
        },
      },
    },
    plugins: [crosshair, references],
  };
}

/* ---------------------------------------------------------------- table view */
export function tableFor(spec, maxRows = 500) {
  const head = el("tr");
  const body = el("tbody");
  const datasets = spec.datasets || [];
  if (spec.type === "scatter") {
    head.append(el("th", { text: "Series" }), el("th", { text: spec.x_title || "x" }), el("th", { text: spec.y_title || "y" }));
    let n = 0;
    for (const ds of datasets) for (const p of ds.data || []) {
      if (n++ >= maxRows) break;
      body.append(el("tr", {}, el("td", { text: ds.label || "" }), el("td", { text: fmt(p.x, spec) }), el("td", { text: fmt(p.y, spec) })));
    }
  } else {
    head.append(el("th", { text: spec.x_title || "Label" }), ...datasets.map((d) => el("th", { class: "text-right!", text: d.tooltip_label || d.label || "" })));
    (spec.labels || []).slice(0, maxRows).forEach((lab, i) => {
      body.append(el("tr", {}, el("td", { text: String(lab ?? "") }), ...datasets.map((d) => el("td", { class: "text-right", text: fmt((d.data || [])[i], spec) }))));
    });
  }
  const total = spec.type === "scatter" ? datasets.reduce((n, d) => n + (d.data || []).length, 0) : (spec.labels || []).length;
  return el("div", { class: "overflow-auto max-h-80 rounded-xl border border-line" },
    el("table", { class: "w-full text-[12.5px] tabular-nums [&_th]:text-left [&_th]:font-medium [&_th]:text-ink-muted [&_th]:px-2.5 [&_th]:py-1.5 [&_th]:sticky [&_th]:top-0 [&_th]:bg-surface-2 [&_td]:px-2.5 [&_td]:py-1 [&_tr]:border-b [&_tr]:border-line" },
      el("caption", { class: "sr-only", text: spec.title || "Chart data" }), el("thead", {}, head), body),
    total > maxRows ? el("p", { class: "text-xs text-ink-faint p-2", text: `Showing ${maxRows} of ${total} rows.` }) : null);
}

function describe(spec) {
  const series = (spec.datasets || []).filter((d) => d.legend !== false).map((d) => d.label).filter(Boolean);
  const n = spec.type === "scatter" ? (spec.datasets?.[0]?.data || []).length : (spec.labels || []).length;
  return `${spec.title || "Chart"}: ${spec.type} chart with ${n} points${series.length ? `, series ${series.join(", ")}` : ""}. Use the table button for the values.`;
}

/* ---------------------------------------------------------------- render */
const live = new Set();
let observer = null;

function ensureObserver() {
  if (observer) return;
  observer = new MutationObserver(() => { for (const c of live) c.restyle(); });
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
}

/** Render every chart of ``spec`` into ``container``. Returns { destroy() }. */
export function renderSpec(container, spec, { height = "h-72", showTitles = true } = {}) {
  container.replaceChildren();
  const instances = [];
  if (typeof window.Chart !== "function") {
    container.append(el("div", { class: "alert alert-warn", text: "Chart.js did not load - showing the data tables instead." }));
  }
  for (const chartSpec of spec?.charts || []) {
    const canvas = el("canvas", { role: "img", "aria-label": describe(chartSpec) });
    const wrap = el("div", { class: `relative ${height}` }, canvas);
    const tableWrap = el("div", { class: "hidden" });
    const toggle = el("button", { title: "Show the numbers as a table, or the chart again", class: "btn-ghost btn-xs shrink-0", type: "button", "aria-expanded": "false", text: "Table" });
    toggle.addEventListener("click", () => {
      const open = tableWrap.classList.toggle("hidden") === false;
      toggle.setAttribute("aria-expanded", String(open));
      toggle.textContent = open ? "Chart" : "Table";
      wrap.classList.toggle("hidden", open);
      if (open && !tableWrap.childElementCount) tableWrap.append(tableFor(chartSpec));
    });
    const section = el("section", { class: "space-y-2 animate-fade" },
      el("div", { class: "flex items-start gap-2" },
        el("div", { class: "min-w-0 flex-1" },
          showTitles && chartSpec.title ? el("h3", { class: "text-sm font-semibold text-ink", text: chartSpec.title }) : null,
          chartSpec.subtitle ? el("p", { class: "text-xs text-ink-muted", text: chartSpec.subtitle }) : null),
        toggle),
      wrap, tableWrap,
      chartSpec.note ? el("p", { class: "text-[11.5px] text-ink-faint", text: chartSpec.note }) : null);
    container.append(section);
    if (typeof window.Chart !== "function") { toggle.click(); toggle.disabled = true; continue; }
    const inst = { chart: new window.Chart(canvas, buildConfig(chartSpec)), spec: chartSpec, canvas };
    inst.restyle = () => { inst.chart.destroy(); inst.chart = new window.Chart(canvas, buildConfig(chartSpec)); };
    instances.push(inst);
    live.add(inst);
  }
  ensureObserver();
  return {
    destroy() { for (const i of instances) { i.chart.destroy(); live.delete(i); } },
    instances,
  };
}

/** Tiny trend line for watchlist cards (no axes, no tooltip). */
export function sparkline(canvas, values, { up = true } = {}) {
  if (typeof window.Chart !== "function" || !values?.length) return null;
  const make = () => {
    const T = theme();
    const color = T.series[0]; // neutral series colour: the coloured delta text carries direction (with ▲/▼)
    void up;
    return new window.Chart(canvas, {
      type: "line",
      data: { labels: values.map((_, i) => i), datasets: [{ data: values, borderColor: color, borderWidth: 1.6, pointRadius: 0, tension: 0.25, fill: "origin", backgroundColor: alpha(color, 0.08) }] },
      options: { responsive: true, maintainAspectRatio: false, animation: false, events: [], plugins: { legend: { display: false }, tooltip: { enabled: false } }, scales: { x: { display: false }, y: { display: false } } },
    });
  };
  const inst = { chart: make() };
  inst.restyle = () => { inst.chart.destroy(); inst.chart = make(); };
  live.add(inst);
  ensureObserver();
  return { destroy() { inst.chart.destroy(); live.delete(inst); } };
}
