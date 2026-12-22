/*! Elvin Ace - live/visuals.js: canvas visuals for live talk (ported from NEURONYX orb.js + ambient.js).
    * Orb: a breathing blob around the character portrait that reacts to the microphone (listening / hearing) and to
      the AI's voice (speaking); its colour shows the state. Pure canvas 2D, pauses while the tab is hidden,
      calmer with prefers-reduced-motion.
    * startAmbient: drifting nodes linked by faint edges (the "neural field"), the 2D fallback of immersive mode.
    Both follow the app theme (html.dark) live. */
const DARK = {
  idle: [124, 92, 255], connecting: [107, 113, 137], listening: [34, 211, 238], hearing: [34, 197, 94],
  transcribing: [245, 158, 11], thinking: [157, 139, 255], speaking: [236, 72, 153], muted: [107, 113, 137],
  error: [239, 68, 68],
};
const LIGHT = {
  idle: [104, 69, 240], connecting: [84, 91, 112], listening: [8, 145, 178], hearing: [21, 128, 61],
  transcribing: [180, 83, 9], thinking: [85, 50, 214], speaking: [190, 24, 93], muted: [84, 91, 112],
  error: [185, 28, 28],
};

const isDark = () => document.documentElement.classList.contains("dark");
const reducedMotion = () => !!window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

/** Calls fn() whenever the theme class of <html> changes. Returns an unsubscribe function. */
export function onThemeChange(fn) {
  const observer = new MutationObserver(() => fn(isDark()));
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
  return () => observer.disconnect();
}

export const STATE_COLORS = { dark: DARK, light: LIGHT };

export class Orb {
  constructor(canvas, { levels = null, name = "Ace", photoUrl = null } = {}) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.levels = levels;
    this.palette = isDark() ? DARK : LIGHT;
    this.state = "idle";
    this.color = [...this.palette.idle];
    this.target = [...this.palette.idle];
    this.level = 0;
    this.reduced = reducedMotion();
    this.particles = Array.from({ length: this.reduced ? 0 : 70 }, () => ({
      angle: Math.random() * Math.PI * 2,
      radius: 1.35 + Math.random() * 1.1,
      speed: (0.0006 + Math.random() * 0.0018) * (Math.random() < 0.5 ? -1 : 1),
      size: 0.6 + Math.random() * 1.6,
      phase: Math.random() * Math.PI * 2,
    }));
    this.setCharacter({ name, photoUrl });
    this.offTheme = onThemeChange((dark) => {
      this.palette = dark ? DARK : LIGHT;
      this.target = this.palette[this.state] || this.palette.idle;
    });
    this.running = true;
    this.draw = this.draw.bind(this);
    this.resize = this.resize.bind(this);
    this.observer = new ResizeObserver(this.resize);
    this.observer.observe(canvas);
    this.onVisibility = () => {
      if (!document.hidden && this.running) {
        cancelAnimationFrame(this.frame);
        this.frame = requestAnimationFrame(this.draw);
      }
    };
    document.addEventListener("visibilitychange", this.onVisibility);
    this.resize();
    this.frame = requestAnimationFrame(this.draw);
  }

  setCharacter({ name = "Ace", photoUrl = null } = {}) {
    this.name = name || "Ace";
    this.photo = null;
    if (photoUrl) {
      const img = new Image();
      img.decoding = "async";
      img.addEventListener("load", () => { this.photo = img; });
      img.src = photoUrl;
    }
  }

  setState(state) {
    this.state = state;
    this.target = this.palette[state] || this.palette.idle;
  }

  resize() {
    const rect = this.canvas.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.width = Math.max(1, rect.width);
    this.height = Math.max(1, rect.height);
    this.canvas.width = Math.floor(this.width * dpr);
    this.canvas.height = Math.floor(this.height * dpr);
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  currentLevel() {
    if (!this.levels) return 0;
    const { mic, out } = this.levels();
    if (this.state === "speaking") return out;
    if (this.state === "hearing" || this.state === "listening") return mic;
    return 0;
  }

  draw(time) {
    if (!this.running || document.hidden) return;
    this.frame = requestAnimationFrame(this.draw);
    const ctx = this.ctx;
    const w = this.width;
    const h = this.height;
    const cx = w / 2;
    const cy = h * 0.46;
    const R = Math.max(36, Math.min(w, h) * 0.17);
    const t = time / 1000;
    for (let i = 0; i < 3; i += 1) this.color[i] += (this.target[i] - this.color[i]) * 0.06;
    const raw = this.currentLevel();
    this.level += (raw - this.level) * (raw > this.level ? 0.35 : 0.08);
    const level = this.reduced ? this.level * 0.4 : this.level;
    const [r, g, b] = this.color.map((v) => Math.round(v));
    const dark = this.palette === DARK;
    ctx.clearRect(0, 0, w, h);

    const glow = ctx.createRadialGradient(cx, cy, R * 0.6, cx, cy, R * (2.6 + level * 1.4));
    glow.addColorStop(0, `rgba(${r},${g},${b},${(dark ? 0.22 : 0.16) + level * 0.25})`);
    glow.addColorStop(0.5, `rgba(${r},${g},${b},${0.06 + level * 0.08})`);
    glow.addColorStop(1, `rgba(${r},${g},${b},0)`);
    ctx.fillStyle = glow;
    ctx.fillRect(0, 0, w, h);

    const spin = this.state === "thinking" ? 4 : this.state === "speaking" ? 2 : 1;
    for (const p of this.particles) {
      p.angle += p.speed * spin * 16;
      const wobble = 1 + 0.05 * Math.sin(t * 1.3 + p.phase) + level * 0.25;
      const px = cx + Math.cos(p.angle) * R * p.radius * wobble;
      const py = cy + Math.sin(p.angle) * R * p.radius * wobble * 0.92;
      ctx.fillStyle = `rgba(${r},${g},${b},${0.25 + 0.35 * Math.abs(Math.sin(t + p.phase))})`;
      ctx.beginPath();
      ctx.arc(px, py, p.size, 0, Math.PI * 2);
      ctx.fill();
    }

    ctx.lineWidth = 1.2;
    for (let i = 0; i < 3; i += 1) {
      const radius = R * (1.32 + i * 0.16);
      const rot = (this.reduced ? 0 : t) * (0.15 + i * 0.07) * (i % 2 ? -1 : 1) * spin;
      ctx.strokeStyle = `rgba(${r},${g},${b},${0.32 - i * 0.08})`;
      ctx.setLineDash([4 + i * 3, 10 + i * 6]);
      ctx.beginPath();
      ctx.arc(cx, cy, radius, rot, rot + Math.PI * (1.4 + 0.25 * i));
      ctx.stroke();
    }
    ctx.setLineDash([]);

    const amp = 0.025 + level * 0.16;
    ctx.beginPath();
    for (let i = 0; i <= 120; i += 1) {
      const a = (i / 120) * Math.PI * 2;
      const wave = 0.55 * Math.sin(3 * a + t * 1.4) + 0.3 * Math.sin(5 * a - t * 1.9) + 0.15 * Math.sin(8 * a + t * 2.6);
      const rr = R * (1.08 + amp * wave);
      const x = cx + Math.cos(a) * rr;
      const y = cy + Math.sin(a) * rr;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.closePath();
    const fill = ctx.createRadialGradient(cx, cy, R * 0.2, cx, cy, R * 1.25);
    fill.addColorStop(0, `rgba(${r},${g},${b},0.05)`);
    fill.addColorStop(1, `rgba(${r},${g},${b},${0.28 + level * 0.3})`);
    ctx.fillStyle = fill;
    ctx.fill();
    ctx.shadowColor = `rgba(${r},${g},${b},0.9)`;
    ctx.shadowBlur = 18 + level * 30;
    ctx.strokeStyle = `rgba(${r},${g},${b},0.85)`;
    ctx.lineWidth = 2;
    ctx.stroke();
    ctx.shadowBlur = 0;

    ctx.save();
    ctx.beginPath();
    ctx.arc(cx, cy, R * 0.92, 0, Math.PI * 2);
    ctx.clip();
    if (this.photo) {
      const img = this.photo;
      const scale = Math.max((R * 1.84) / img.width, (R * 1.84) / img.height);
      ctx.drawImage(img, cx - (img.width * scale) / 2, cy - (img.height * scale) / 2, img.width * scale, img.height * scale);
    } else {
      const bg = ctx.createLinearGradient(cx - R, cy - R, cx + R, cy + R);
      bg.addColorStop(0, dark ? "#0f1118" : "#ffffff");
      bg.addColorStop(1, dark ? `rgb(${r >> 2},${g >> 2},${b >> 2})` : `rgb(${235 + (r >> 4)},${235 + (g >> 4)},${235 + (b >> 4)})`);
      ctx.fillStyle = bg;
      ctx.fillRect(cx - R, cy - R, R * 2, R * 2);
      ctx.fillStyle = `rgba(${r},${g},${b},0.95)`;
      ctx.font = `600 ${Math.round(R * 0.46)}px "Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(this.name.slice(0, 3).toUpperCase(), cx, cy);
    }
    ctx.restore();
    ctx.strokeStyle = `rgba(${r},${g},${b},0.6)`;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.arc(cx, cy, R * 0.92, 0, Math.PI * 2);
    ctx.stroke();
  }

  destroy() {
    this.running = false;
    cancelAnimationFrame(this.frame);
    this.offTheme();
    this.observer.disconnect();
    document.removeEventListener("visibilitychange", this.onVisibility);
  }
}

/** Ambient "neural field" on a canvas that fills its parent. Returns a stop function. */
export function startAmbient(canvas, { density = 0.000045 } = {}) {
  if (!canvas?.getContext) return () => {};
  const ctx = canvas.getContext("2d");
  const reduced = reducedMotion();
  let palette = isDark() ? { link: [124, 92, 255], alpha: 0.18, node: [34, 211, 238] } : { link: [104, 69, 240], alpha: 0.22, node: [8, 145, 178] };
  const offTheme = onThemeChange((dark) => {
    palette = dark ? { link: [124, 92, 255], alpha: 0.18, node: [34, 211, 238] } : { link: [104, 69, 240], alpha: 0.22, node: [8, 145, 178] };
  });
  let width = 0;
  let height = 0;
  let nodes = [];
  let frame = 0;
  let running = true;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);

  function resize() {
    const rect = canvas.getBoundingClientRect();
    width = Math.max(1, rect.width);
    height = Math.max(1, rect.height);
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const count = Math.max(18, Math.min(90, Math.floor(width * height * density)));
    nodes = Array.from({ length: count }, () => ({
      x: Math.random() * width, y: Math.random() * height,
      vx: (Math.random() - 0.5) * (reduced ? 0.04 : 0.18), vy: (Math.random() - 0.5) * (reduced ? 0.04 : 0.18),
      r: 0.6 + Math.random() * 1.4, phase: Math.random() * Math.PI * 2,
    }));
  }

  function draw(time) {
    if (!running) return;
    frame = requestAnimationFrame(draw);
    ctx.clearRect(0, 0, width, height);
    const [r, g, b] = palette.link;
    const [nr, ng, nb] = palette.node;
    for (let i = 0; i < nodes.length; i += 1) {
      const n = nodes[i];
      n.x += n.vx;
      n.y += n.vy;
      if (n.x < -20) n.x = width + 20;
      if (n.x > width + 20) n.x = -20;
      if (n.y < -20) n.y = height + 20;
      if (n.y > height + 20) n.y = -20;
      for (let j = i + 1; j < nodes.length; j += 1) {
        const m = nodes[j];
        const dist = Math.hypot(n.x - m.x, n.y - m.y);
        if (dist < 130) {
          ctx.strokeStyle = `rgba(${r},${g},${b},${(1 - dist / 130) * palette.alpha})`;
          ctx.lineWidth = 0.6;
          ctx.beginPath();
          ctx.moveTo(n.x, n.y);
          ctx.lineTo(m.x, m.y);
          ctx.stroke();
        }
      }
      ctx.fillStyle = `rgba(${nr},${ng},${nb},${0.45 + 0.35 * Math.sin(time / 1400 + n.phase)})`;
      ctx.beginPath();
      ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  const observer = new ResizeObserver(resize);
  observer.observe(canvas);
  const onVisibility = () => {
    if (document.hidden) {
      running = false;
      cancelAnimationFrame(frame);
    } else if (!running) {
      running = true;
      frame = requestAnimationFrame(draw);
    }
  };
  document.addEventListener("visibilitychange", onVisibility);
  resize();
  frame = requestAnimationFrame(draw);
  return () => {
    running = false;
    cancelAnimationFrame(frame);
    offTheme();
    observer.disconnect();
    document.removeEventListener("visibilitychange", onVisibility);
  };
}
