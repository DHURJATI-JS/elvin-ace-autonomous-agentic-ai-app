/*! Elvin Ace - login-stress.js: the latency chart of the public stress-test summary (/stress). Its numbers come from
    the page itself (#stress-chart-data: aggregate values only - no endpoints). One log-scale axis; each run is a
    row with a neutral p50-to-p99 track and dots for p50, p95 and p99 (legend + tooltip; the runs table below is the
    chart's table view). Validated palette (the same three slots as /results), redrawn when the theme changes. */
const SERIES = { light: ["#257de0", "#f47230", "#00b894"], dark: ["#338ced", "#e76624", "#00a888"] };
const TRACK = { light: "#cfd2dd", dark: "#343a4d" };
const KEYS = ["p50", "p95", "p99"];

const canvas = document.getElementById("stress-chart");
const wrap = document.getElementById("stress-chart-wrap");
const source = document.getElementById("stress-chart-data");
let chart = null;

/** 96 ms · 1.5 s · 10 s */
const ms = (v) => (v >= 1000 ? `${Number((v / 1000).toFixed(1))} s` : `${Math.round(v)} ms`);
const clip = (text, max) => (text.length > max ? `${text.slice(0, max - 1).trimEnd()}…` : text);
const positive = (v) => (Number(v) > 0 ? Number(v) : null);
const when = (() => {
  let format = null;
  try {
    format = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  } catch { /* very old browser: the ISO date below */ }
  return (iso) => {
    const date = new Date(iso || "");
    if (Number.isNaN(date.getTime())) return "";
    return format ? format.format(date) : date.toISOString().slice(0, 16).replace("T", " ");
  };
})();

function decades(min, max) {
  const out = [];
  for (let v = min; v <= max * 1.0001; v *= 10) out.push(v);
  return out;
}

function readRuns() {
  try {
    const runs = JSON.parse(source?.textContent || "[]");
    return Array.isArray(runs) ? runs : [];
  } catch {
    return [];
  }
}

function draw() {
  const runs = readRuns();
  if (!canvas || !wrap || !runs.length || typeof window.Chart !== "function") return;
  const css = getComputedStyle(document.documentElement);
  const ink = css.getPropertyValue("--ink-muted").trim() || "#7a8095";
  const line = css.getPropertyValue("--line").trim() || "#d9dbe5";
  const surface = css.getPropertyValue("--s1").trim() || "#ffffff";
  const mode = document.documentElement.classList.contains("dark") ? "dark" : "light";
  const values = runs.flatMap((r) => KEYS.map((k) => positive(r[k]))).filter((v) => v !== null);
  const min = 10 ** Math.floor(Math.log10(Math.min(...values, 10)));
  const max = 10 ** Math.ceil(Math.log10(Math.max(...values, 100)));
  const font = { family: getComputedStyle(document.body).fontFamily, size: 12 };
  const still = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  wrap.style.height = `${Math.max(190, runs.length * 46 + 84)}px`; // rows + legend + axis band, never a nested scroll

  const dots = KEYS.map((key, i) => ({
    type: "line", label: key, data: runs.map((r) => positive(r[key])), showLine: false, order: 1,
    pointRadius: 5, pointHoverRadius: 7, pointHitRadius: 12, pointBorderWidth: 2, pointBorderColor: surface,
    pointBackgroundColor: SERIES[mode][i], borderColor: SERIES[mode][i], backgroundColor: SERIES[mode][i],
  }));
  const track = {
    type: "bar", label: "p50 to p99", order: 2, data: runs.map((r) => [positive(r.p50), positive(r.p99)]),
    backgroundColor: TRACK[mode], borderRadius: 4, borderSkipped: false, barThickness: 6,
  };

  const dates = runs.map((r) => when(r.at));
  chart?.destroy();
  chart = new window.Chart(canvas, {
    data: { labels: runs.map((r, i) => dates[i] || r.name), datasets: [track, ...dots] },
    options: {
      indexAxis: "y", responsive: true, maintainAspectRatio: false, animation: still ? false : { duration: 450 },
      // A resize - or a re-attach after the canvas had no width - redraws at once instead of replaying the entrance.
      transitions: { resize: { animation: { duration: 0 } }, attach: { animation: { duration: 0 } } },
      interaction: { mode: "index", axis: "y", intersect: false },
      scales: {
        x: {
          type: "logarithmic", min, max, grid: { color: line }, border: { display: false },
          ticks: { color: ink, font, callback: (v) => ms(v) },
          afterBuildTicks: (axis) => { axis.ticks = decades(min, max).map((value) => ({ value })); },
          title: { display: true, text: "Response time (log scale)", color: ink, font },
        },
        y: {
          grid: { display: false }, border: { color: line },
          ticks: {
            color: ink, font, autoSkip: false,
            callback(value) {
              const run = runs[value];
              if (!run) return "";
              return this.chart.width < 560 ? dates[value] : [clip(run.name, 30), dates[value]];
            },
          },
        },
      },
      plugins: {
        legend: {
          position: "top", align: "start",
          labels: { color: ink, font, usePointStyle: true, pointStyle: "circle", boxWidth: 8, boxHeight: 8,
            filter: (item) => item.datasetIndex > 0 },
        },
        tooltip: {
          filter: (item) => item.datasetIndex > 0,
          callbacks: {
            title: (items) => {
              const i = items.length ? items[0].dataIndex : -1;
              return runs[i] ? [runs[i].name, dates[i]].filter(Boolean) : "";
            },
            label: (ctx) => ` ${ctx.dataset.label}: ${ms(ctx.parsed.x)}`,
          },
        },
      },
    },
  });
}

draw();
document.addEventListener("elvin:theme", draw);
new MutationObserver(draw).observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
