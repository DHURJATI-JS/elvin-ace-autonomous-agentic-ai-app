/*! Elvin Ace - immersive live talk (ported from NEURONYX pages/immersive.js): a WebXR room for headsets such as
    Quest 3 - "immersive-vr" and "immersive-ar" (passthrough) - with the voice-reactive orb, floating transcript,
    persona and status panels, and 3D Accept / Decline buttons for approvals. Hold the trigger (or pinch) to talk.
    * WebXR is offered only when navigator.xr reports support (secure page + headset);
    * desktop without a headset: the same scene as a drag-to-orbit 3D view;
    * no WebGL: the 2D ambient view (live/visuals.js) - voice still works.
    three.js r187 (MIT) is vendored same-origin in /static/vendor/three and loaded only when WebGL is available.
    Voice + conversation are the live-talk modules (js/live/engine.js, session.js, approvals.js). */
import { api } from "../core/api.js";
import { $, el, toast } from "../core/ui.js";
import { labelDefaultVoice, speakableText } from "../voice.js";
import { DUPLEX_LABELS, DUPLEX_MODES, LiveEngine, prefs } from "../live/engine.js";
import { LiveSession } from "../live/session.js";
import { claimApprovals, decide } from "../live/approvals.js";
import { isCancel } from "../live/echo.js";
import { Orb, onThemeChange, startAmbient } from "../live/visuals.js";

const root = $("#xr-root");
const els = {
  host: $("#xr-host"), ambient: $("#xr-ambient"), orb2d: $("#xr-orb"), conn: $("#xr-conn-text"), dot: $("#xr-conn-dot"),
  support: $("#xr-support"), state: $("#xr-state"), duplex: $("#xr-duplex"), character: $("#xr-character"), https: $("#xr-https"),
  voice: $("#xr-voice"), vr: $("#xr-enter-vr"), ar: $("#xr-enter-ar"), talk: $("#xr-talk"), stop: $("#xr-stop"),
};
const STATE_HEX = {
  idle: 0x7c5cff, connecting: 0x6b7189, listening: 0x22d3ee, hearing: 0x22c55e, transcribing: 0xf59e0b,
  thinking: 0x9d8bff, speaking: 0xec4899, muted: 0x6b7189, error: 0xef4444,
};
const FONT = '"Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif';
const secure = window.isSecureContext;
const isTyping = (t) => !!t && (t.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName));

let state = "idle";
let scene3d = null; // the three.js scene API, or null (2D fallback)
let characters = [];
let character = null;
let xrSession = null;
const lines = [];

/* ------------------------------------------------------------------------------ voice */
const engine = new LiveEngine({ mode: prefs.get("mode", "vad") === "ptt" ? "ptt" : "vad", duplex: prefs.get("duplex", "smart"),
  chatId: () => session.chatId, onEvent: onEngine });
const session = new LiveSession({ engine, onEvent: onSession, effort: prefs.get("effort", "medium") });
session.attach();
els.duplex.value = engine.duplex;

function addLine(who, text) {
  lines.push({ who, text });
  if (lines.length > 60) lines.shift();
  scene3d?.dirty("transcript");
}

function setConn() {
  const live = !engine.stopped;
  els.conn.textContent = live ? `voice on · ${engine.sttMode === "server" ? "Whisper" : engine.sttMode}` : "voice off";
  els.dot.dataset.state = live ? "idle" : "down";
}

function onEngine(type, msg) {
  switch (type) {
    case "state":
      state = msg.state;
      root.dataset.state = state;
      els.state.textContent = state;
      els.state.classList.toggle("hidden", state === "idle");
      scene3d?.dirty("status");
      orb2d?.setState(state);
      setConn();
      break;
    case "ready":
      setConn();
      els.talk.disabled = false;
      els.stop.disabled = false;
      if (msg.worklet) root.dataset.worklet = "loaded";
      addLine("sys", msg.mic ? "Voice is on - hold the trigger (or Space) to talk." : "No microphone - voice output only.");
      break;
    case "transcript":
      if (msg.ignored || msg.empty) {
        if (msg.why === "echo") addLine("sys", "(ignored Elvin's own echo)");
        return;
      }
      onHeard(msg);
      break;
    case "interim":
      els.state.textContent = `“${msg.text.slice(0, 60)}”`;
      break;
    case "barge_in":
      if (msg.confirmed) {
        session.bargedIn();
        addLine("sys", "(interrupted)");
      }
      break;
    case "echo_hint":
      addLine("sys", "Elvin hears itself - use headphones or the “ignore every voice” mic mode (D).");
      break;
    case "stt":
      setConn();
      if (msg.lost) addLine("sys", "Whisper went offline - say that again (browser recognition).");
      break;
    case "error":
      addLine("sys", msg.message || "error");
      toast(msg.message || "Voice error", { level: "warn", title: "Immersive" });
      break;
    default:
      break;
  }
}

async function onHeard(msg) {
  const text = msg.text.trim();
  if (pending && isCancel(text)) {
    addLine("user", text);
    decideApproval(false);
    return;
  }
  if (isCancel(text) && (msg.overlap || session.running())) {
    addLine("user", text);
    await session.stopReply();
    return;
  }
  try {
    await session.send(text, { source: "voice" });
  } catch (err) {
    addLine("sys", `Not sent: ${err.message}`);
  }
}

function onSession(type, msg) {
  switch (type) {
    case "sent":
      addLine("user", msg.text);
      break;
    case "reply_start":
      addLine("ai", "…");
      break;
    case "delta": {
      const last = lines[lines.length - 1];
      const plain = speakableText(msg.text);
      if (last && last.who === "ai") last.text = plain;
      else addLine("ai", plain);
      scene3d?.dirty("transcript");
      break;
    }
    case "reply_done":
      if (msg.interrupted) addLine("sys", "(interrupted)");
      else if (msg.status === "failed" && !msg.text) addLine("sys", msg.error || "The reply failed - try again.");
      break;
    default:
      break;
  }
}

async function startVoice() {
  if (!engine.stopped) return;
  if (!secure) {
    toast("Voice needs a secure page (HTTPS or localhost).", { level: "warn" });
    return;
  }
  els.voice.lastElementChild.textContent = "Stop voice";
  await engine.start();
}

function stopVoice() {
  engine.stop();
  els.voice.lastElementChild.textContent = "Start voice";
  els.talk.disabled = true;
  els.stop.disabled = true;
  setConn();
}

function talkDown() {
  if (engine.stopped) return;
  if (engine.mode !== "ptt") engine.setMode("ptt");
  engine.pttDown();
}
const talkUp = () => engine.pttUp();

function setDuplex(mode, announce = false) {
  const next = DUPLEX_MODES.includes(mode) ? mode : "smart";
  els.duplex.value = next;
  prefs.set("duplex", next);
  engine.setDuplex(next);
  if (announce) addLine("sys", `Mic while Elvin speaks: ${DUPLEX_LABELS[next]}`);
}

/* ------------------------------------------------------------------------------ approvals in 3D */
let pending = null; // {approval, deadline, waitMs, note}

function showApprovalPanel(approval, { deadline, waitMs }) {
  pending = { approval, deadline, waitMs, note: "" };
  addLine("sys", `Approval needed: ${approval.title} - say “cancel” to decline.`);
  scene3d?.dirty("action");
}

async function decideApproval(approve) {
  if (!pending) return;
  const { approval } = pending;
  const res = await decide(approval.id, approve);
  if (res.reason === "dialog") {
    pending.note = "Needs your password / CONFIRM: take the headset off and use the dialog on the screen.";
    scene3d?.dirty("action");
  } else if (res.reason === "error") {
    pending.note = res.message || "That failed - the dialog on the screen asks again.";
    scene3d?.dirty("action");
  }
}

/* ------------------------------------------------------------------------------ the 3D scene */
function webglAvailable() {
  try {
    const canvas = document.createElement("canvas");
    return !!(canvas.getContext("webgl2") || canvas.getContext("webgl"));
  } catch {
    return false;
  }
}

function wrap(ctx, text, maxWidth) {
  const out = [];
  for (const paragraph of String(text || "").split("\n")) {
    let line = "";
    for (const word of paragraph.split(" ")) {
      const probe = line ? `${line} ${word}` : word;
      if (ctx.measureText(probe).width > maxWidth && line) {
        out.push(line);
        line = word;
      } else line = probe;
    }
    out.push(line);
  }
  return out;
}

function startScene(THREE) {
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.xr.enabled = true;
  renderer.xr.setReferenceSpaceType("local-floor");
  renderer.domElement.classList.add("block", "h-full", "w-full", "touch-none");
  renderer.domElement.setAttribute("aria-hidden", "true");
  els.host.append(renderer.domElement);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(60, 1, 0.05, 200);
  camera.position.set(0, 1.6, 1.6);
  const background = new THREE.Color();
  scene.add(new THREE.HemisphereLight(0x9d8bff, 0x06070b, 0.9));
  const orbLight = new THREE.PointLight(0x7c5cff, 6, 6, 1.6);
  orbLight.position.set(0, 1.55, -1.2);
  scene.add(orbLight);

  let floor = null;
  const starGeometry = new THREE.BufferGeometry();
  const starPositions = new Float32Array(1600 * 3);
  for (let i = 0; i < 1600; i += 1) {
    const theta = Math.random() * Math.PI * 2;
    const phi = Math.acos(2 * Math.random() - 1);
    const radius = 30 + Math.random() * 40;
    starPositions[i * 3] = radius * Math.sin(phi) * Math.cos(theta);
    starPositions[i * 3 + 1] = Math.abs(radius * Math.cos(phi)) * 0.8 + 2;
    starPositions[i * 3 + 2] = radius * Math.sin(phi) * Math.sin(theta);
  }
  starGeometry.setAttribute("position", new THREE.BufferAttribute(starPositions, 3));
  const starMaterial = new THREE.PointsMaterial({ color: 0x9d8bff, size: 0.09, transparent: true, opacity: 0.8 });
  const stars = new THREE.Points(starGeometry, starMaterial);
  scene.add(stars);

  function applyTheme() {
    const dark = document.documentElement.classList.contains("dark");
    // passthrough (MR): the real room is the background - no sky, fog, floor or stars
    const passthrough = !!xrSession?.environmentBlendMode && xrSession.environmentBlendMode !== "opaque";
    background.setHex(dark ? 0x06070b : 0xe9ebf3);
    scene.background = passthrough ? null : background;
    scene.fog = passthrough ? null : new THREE.FogExp2(background.getHex(), 0.045);
    if (floor) {
      scene.remove(floor);
      floor.geometry.dispose();
      floor.material.dispose();
    }
    floor = new THREE.GridHelper(40, 60, dark ? 0x7c5cff : 0x6845f0, dark ? 0x232838 : 0xc4c8d8);
    floor.material.transparent = true;
    floor.material.opacity = 0.55;
    floor.visible = !passthrough;
    scene.add(floor);
    stars.visible = !passthrough;
    starMaterial.color.setHex(dark ? 0x9d8bff : 0x6845f0);
  }
  applyTheme();
  const offTheme = onThemeChange(applyTheme);

  // orb ------------------------------------------------------------------------------
  const orb = new THREE.Group();
  orb.position.set(0, 1.5, -1.2);
  scene.add(orb);
  const coreGeometry = new THREE.IcosahedronGeometry(0.22, 4);
  const basePositions = coreGeometry.attributes.position.array.slice();
  const coreMaterial = new THREE.MeshStandardMaterial({ color: 0x7c5cff, emissive: 0x7c5cff, emissiveIntensity: 0.7, roughness: 0.35, metalness: 0.15 });
  orb.add(new THREE.Mesh(coreGeometry, coreMaterial));
  const shell = new THREE.Mesh(new THREE.IcosahedronGeometry(0.3, 1), new THREE.MeshBasicMaterial({ color: 0x22d3ee, wireframe: true, transparent: true, opacity: 0.25 }));
  orb.add(shell);
  const rings = [0, 1, 2].map((i) => {
    const ring = new THREE.Mesh(new THREE.TorusGeometry(0.38 + i * 0.07, 0.003, 8, 128), new THREE.MeshBasicMaterial({ color: 0x22d3ee, transparent: true, opacity: 0.5 - i * 0.12 }));
    ring.rotation.set(Math.PI / 2 + i * 0.5, i * 0.7, 0);
    orb.add(ring);
    return ring;
  });

  // canvas panels ----------------------------------------------------------------------
  function panel(width, height, px = 1024) {
    const canvas = document.createElement("canvas");
    canvas.width = px;
    canvas.height = Math.round((px * height) / width);
    const texture = new THREE.CanvasTexture(canvas);
    texture.colorSpace = THREE.SRGBColorSpace;
    texture.anisotropy = 4;
    const mesh = new THREE.Mesh(new THREE.PlaneGeometry(width, height), new THREE.MeshBasicMaterial({ map: texture, transparent: true, depthWrite: false }));
    const p = { canvas, ctx: canvas.getContext("2d"), texture, mesh, dirty: true };
    p.frame = (title) => {
      const { ctx } = p;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.fillStyle = "rgba(15,17,24,0.88)";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.strokeStyle = "rgba(124,92,255,0.85)";
      ctx.lineWidth = 4;
      ctx.strokeRect(2, 2, canvas.width - 4, canvas.height - 4);
      ctx.fillStyle = "rgba(29,33,48,0.95)";
      ctx.fillRect(4, 4, canvas.width - 8, 54);
      ctx.fillStyle = "#b6a7ff";
      ctx.font = `600 28px ${FONT}`;
      ctx.textBaseline = "middle";
      ctx.textAlign = "left";
      ctx.fillText(title, 22, 32);
      return 78;
    };
    p.update = () => {
      texture.needsUpdate = true;
      p.dirty = false;
    };
    return p;
  }

  function button(label, color) {
    const p = panel(0.3, 0.1, 384);
    const draw = (hover) => {
      const { ctx, canvas } = p;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.fillStyle = hover ? color : "rgba(15,17,24,0.92)";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.strokeStyle = color;
      ctx.lineWidth = 8;
      ctx.strokeRect(4, 4, canvas.width - 8, canvas.height - 8);
      ctx.fillStyle = hover ? "#08090e" : color;
      ctx.font = `700 46px ${FONT}`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(label, canvas.width / 2, canvas.height / 2 + 2);
      p.update();
    };
    draw(false);
    p.mesh.userData.button = { draw, hover: false };
    return p;
  }

  const transcript = panel(1.0, 0.62);
  transcript.mesh.position.set(0.95, 1.45, -1.05);
  transcript.mesh.rotation.y = -0.55;
  scene.add(transcript.mesh);
  const card = panel(0.55, 0.7, 768);
  card.mesh.position.set(-0.92, 1.45, -1.05);
  card.mesh.rotation.y = 0.55;
  scene.add(card.mesh);
  const statusPanel = panel(0.8, 0.09, 1024);
  statusPanel.mesh.position.set(0, 1.9, -1.2);
  scene.add(statusPanel.mesh);
  const actionGroup = new THREE.Group();
  actionGroup.position.set(0, 0.98, -0.95);
  actionGroup.rotation.x = -0.35;
  scene.add(actionGroup);
  const actionPanel = panel(0.9, 0.42);
  actionGroup.add(actionPanel.mesh);
  const acceptBtn = button("ACCEPT", "#22c55e");
  acceptBtn.mesh.position.set(0.2, -0.28, 0.01);
  const declineBtn = button("DECLINE", "#ef4444");
  declineBtn.mesh.position.set(-0.2, -0.28, 0.01);
  actionGroup.add(acceptBtn.mesh, declineBtn.mesh);
  actionGroup.visible = false;
  const buttons = [acceptBtn.mesh, declineBtn.mesh];
  let photo = null;

  function drawTranscript() {
    const top = transcript.frame("Transcript");
    const { ctx, canvas } = transcript;
    ctx.font = `26px ${FONT}`;
    ctx.textBaseline = "top";
    const rendered = [];
    for (const item of lines.slice(-10)) {
      const who = item.who === "user" ? "you" : item.who === "ai" ? (character ? character.name : "Elvin") : "·";
      for (const line of wrap(ctx, `${who}: ${item.text}`, canvas.width - 50)) rendered.push({ line, who: item.who });
    }
    const visible = rendered.slice(-Math.floor((canvas.height - top - 10) / 34));
    visible.forEach((item, i) => {
      ctx.fillStyle = item.who === "user" ? "#b6a7ff" : item.who === "ai" ? "#e9ebf3" : "#f5c26b";
      ctx.fillText(item.line, 24, top + i * 34);
    });
    transcript.update();
  }

  function drawCard() {
    const top = card.frame("Persona");
    const { ctx, canvas } = card;
    const size = canvas.width - 120;
    ctx.save();
    ctx.beginPath();
    ctx.arc(canvas.width / 2, top + size / 2 + 10, size / 2, 0, Math.PI * 2);
    ctx.clip();
    if (photo) {
      const scale = Math.max(size / photo.width, size / photo.height);
      ctx.drawImage(photo, canvas.width / 2 - (photo.width * scale) / 2, top + 10 + size / 2 - (photo.height * scale) / 2, photo.width * scale, photo.height * scale);
    } else {
      const g = ctx.createLinearGradient(0, top, canvas.width, top + size);
      g.addColorStop(0, "#7c5cff");
      g.addColorStop(1, "#22d3ee");
      ctx.fillStyle = g;
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.fillStyle = "#ffffff";
      ctx.font = `700 120px ${FONT}`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText((character ? character.name : "Ace").slice(0, 3).toUpperCase(), canvas.width / 2, top + size / 2 + 10);
    }
    ctx.restore();
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    ctx.fillStyle = "#e9ebf3";
    ctx.font = `700 46px ${FONT}`;
    ctx.fillText(character ? character.name : "Elvin Ace", canvas.width / 2, top + size + 30);
    ctx.fillStyle = "#a1a7bb";
    ctx.font = `26px ${FONT}`;
    ctx.fillText(character ? character.voice_label || "" : "default voice", canvas.width / 2, top + size + 90);
    ctx.textAlign = "left";
    card.update();
  }

  function drawStatus() {
    const { ctx, canvas } = statusPanel;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = "rgba(8,9,14,0.78)";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = `#${(STATE_HEX[state] || 0x7c5cff).toString(16).padStart(6, "0")}`;
    ctx.font = `600 44px ${FONT}`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    let label = `[ ${state} ]`;
    if (pending) {
      const left = Math.max(0, (pending.deadline - performance.now()) / 1000);
      label = left > 0 ? `approval: say “cancel” to decline · ${left.toFixed(1)} s` : "approval: accept or decline below";
    }
    ctx.fillText(label.length > 48 ? `${label.slice(0, 47)}…` : label, canvas.width / 2, canvas.height / 2);
    statusPanel.update();
  }

  function drawAction() {
    const a = pending?.approval;
    const top = actionPanel.frame(a ? `Approval · ${a.kind || "action"} · risk ${a.risk || "medium"}` : "Approval");
    const { ctx, canvas } = actionPanel;
    ctx.font = `28px ${FONT}`;
    ctx.textBaseline = "top";
    ctx.fillStyle = "#e9ebf3";
    const body = a ? [a.title, speakableText(a.summary || "").slice(0, 240), pending.note].filter(Boolean).join("\n") : "";
    wrap(ctx, body, canvas.width - 50).slice(0, 7).forEach((line, i) => ctx.fillText(line, 24, top + i * 36));
    ctx.fillStyle = "#f5c26b";
    ctx.font = `22px ${FONT}`;
    ctx.fillText("AI & speech can be wrong - review before accepting", 24, canvas.height - 40);
    actionPanel.update();
    actionGroup.visible = !!a;
  }

  function setCharacter(c) {
    photo = null;
    if (c?.avatar_url) {
      const img = new Image();
      img.addEventListener("load", () => {
        photo = img;
        card.dirty = true;
      });
      img.src = c.avatar_url;
    }
    card.dirty = true;
  }

  // interaction ------------------------------------------------------------------------
  const raycaster = new THREE.Raycaster();
  const tempMatrix = new THREE.Matrix4();
  const pressable = () => buttons.filter((b) => b.visible && actionGroup.visible);
  function intersect(controller) {
    tempMatrix.identity().extractRotation(controller.matrixWorld);
    raycaster.ray.origin.setFromMatrixPosition(controller.matrixWorld);
    raycaster.ray.direction.set(0, 0, -1).applyMatrix4(tempMatrix);
    const hits = raycaster.intersectObjects(pressable(), false);
    return hits.length ? hits[0].object : null;
  }
  const controllers = [0, 1].map((index) => {
    const controller = renderer.xr.getController(index);
    const ray = new THREE.Line(new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(0, 0, 0), new THREE.Vector3(0, 0, -1)]),
      new THREE.LineBasicMaterial({ color: 0x22d3ee, transparent: true, opacity: 0.7 }));
    ray.scale.z = 3;
    controller.add(ray);
    controller.addEventListener("selectstart", () => {
      const hit = intersect(controller);
      if (hit) controller.userData.pressed = hit;
      else {
        controller.userData.talking = true;
        talkDown();
      }
    });
    controller.addEventListener("selectend", () => {
      if (controller.userData.pressed) {
        const pressed = controller.userData.pressed;
        controller.userData.pressed = null;
        if (intersect(controller) === pressed) decideApproval(pressed === acceptBtn.mesh);
      } else if (controller.userData.talking) {
        controller.userData.talking = false;
        talkUp();
      }
    });
    scene.add(controller);
    return controller;
  });
  function setHover(mesh, hover) {
    const data = mesh.userData.button;
    if (data.hover !== hover) {
      data.hover = hover;
      data.draw(hover);
    }
  }

  // desktop orbit + click
  let yaw = 0;
  let pitch = 0.05;
  let distance = 2.8;
  const target = new THREE.Vector3(0, 1.45, -1.2);
  const pointer = new THREE.Vector2(-9, -9);
  let dragging = null;
  const canvas = renderer.domElement;
  canvas.addEventListener("pointerdown", (event) => {
    dragging = { x: event.clientX, y: event.clientY, moved: false };
    canvas.setPointerCapture(event.pointerId);
  });
  canvas.addEventListener("pointermove", (event) => {
    const rect = canvas.getBoundingClientRect();
    pointer.set(((event.clientX - rect.left) / rect.width) * 2 - 1, -((event.clientY - rect.top) / rect.height) * 2 + 1);
    if (!dragging) return;
    const dx = event.clientX - dragging.x;
    const dy = event.clientY - dragging.y;
    if (Math.abs(dx) + Math.abs(dy) > 3) dragging.moved = true;
    yaw -= dx * 0.005;
    pitch = Math.max(-0.6, Math.min(0.8, pitch + dy * 0.004));
    dragging.x = event.clientX;
    dragging.y = event.clientY;
  });
  canvas.addEventListener("pointerup", () => {
    if (dragging && !dragging.moved) {
      raycaster.setFromCamera(pointer, camera);
      const hits = raycaster.intersectObjects(pressable(), false);
      if (hits.length) decideApproval(hits[0].object === acceptBtn.mesh);
    }
    dragging = null;
  });
  canvas.addEventListener("wheel", (event) => {
    event.preventDefault();
    distance = Math.max(1.4, Math.min(7, distance + event.deltaY * 0.002));
  }, { passive: false });

  function resize() {
    const rect = els.host.getBoundingClientRect();
    renderer.setSize(Math.max(1, rect.width), Math.max(1, rect.height), false);
    camera.aspect = Math.max(1, rect.width) / Math.max(1, rect.height);
    camera.updateProjectionMatrix();
  }
  const observer = new ResizeObserver(resize);
  observer.observe(els.host);
  resize();

  // render loop -------------------------------------------------------------------------
  const color = new THREE.Color(0x7c5cff);
  const targetColor = new THREE.Color(0x7c5cff);
  let level = 0;
  let lastPanels = 0;
  const clock = new THREE.Clock();
  const dirty = { transcript: true, status: true, action: true };
  renderer.setAnimationLoop(() => {
    const t = clock.getElapsedTime();
    const levels = engine.levels();
    const raw = state === "speaking" ? levels.out : state === "hearing" || state === "listening" ? levels.mic : 0;
    level += (raw - level) * (raw > level ? 0.35 : 0.08);
    targetColor.setHex(STATE_HEX[state] || 0x7c5cff);
    color.lerp(targetColor, 0.08);
    coreMaterial.emissive.copy(color);
    coreMaterial.emissiveIntensity = 0.55 + level * 1.6;
    orbLight.color.copy(color);
    orbLight.intensity = 4 + level * 14;
    const positions = coreGeometry.attributes.position.array;
    const amp = 0.04 + level * 0.28;
    for (let i = 0; i < positions.length; i += 3) {
      const x = basePositions[i];
      const y = basePositions[i + 1];
      const z = basePositions[i + 2];
      const wave = Math.sin(x * 9 + t * 1.6) * 0.5 + Math.sin(y * 11 - t * 2.1) * 0.3 + Math.sin(z * 13 + t * 2.7) * 0.2;
      const s = 1 + amp * wave;
      positions[i] = x * s;
      positions[i + 1] = y * s;
      positions[i + 2] = z * s;
    }
    coreGeometry.attributes.position.needsUpdate = true;
    coreGeometry.computeVertexNormals();
    const spin = state === "thinking" ? 3 : 1;
    shell.rotation.y += 0.002 * spin;
    shell.rotation.x += 0.001 * spin;
    rings.forEach((ring, i) => { ring.rotation.z += (0.003 + i * 0.002) * spin * (i % 2 ? -1 : 1); });
    orb.position.y = 1.5 + Math.sin(t * 0.8) * 0.03;
    stars.rotation.y += 0.00015;
    if (!renderer.xr.isPresenting) {
      const cosPitch = Math.cos(pitch);
      camera.position.set(target.x + Math.sin(yaw) * distance * cosPitch, target.y + Math.sin(pitch) * distance, target.z + Math.cos(yaw) * distance * cosPitch);
      camera.lookAt(target);
      raycaster.setFromCamera(pointer, camera);
      const hits = raycaster.intersectObjects(pressable(), false);
      buttons.forEach((b) => setHover(b, hits.length > 0 && hits[0].object === b));
    } else {
      const hovered = new Set(controllers.map((c) => intersect(c)).filter(Boolean));
      buttons.forEach((b) => setHover(b, hovered.has(b)));
    }
    if (t - lastPanels > 0.1) {
      lastPanels = t;
      if (dirty.transcript) { dirty.transcript = false; drawTranscript(); }
      if (card.dirty) drawCard();
      if (dirty.status || pending) { dirty.status = false; drawStatus(); }
      if (dirty.action) { dirty.action = false; drawAction(); }
    }
    renderer.render(scene, camera);
  });

  return {
    renderer,
    setCharacter,
    applyTheme,
    dirty: (what) => { dirty[what] = true; if (what === "action") dirty.status = true; },
    dispose() {
      offTheme();
      renderer.setAnimationLoop(null);
      observer.disconnect();
      renderer.dispose();
    },
  };
}

/* ------------------------------------------------------------------------------ XR */
async function enterXR(mode) {
  if (!scene3d) return;
  try {
    if (engine.stopped) await startVoice(); // the microphone prompt appears on the page, not inside the headset
    const xr = await navigator.xr.requestSession(mode, { optionalFeatures: ["local-floor", "bounded-floor", "hand-tracking", "layers"] });
    xrSession = xr;
    engine.setMode("ptt"); // in the headset: hold the trigger / pinch to talk
    xr.addEventListener("end", () => {
      xrSession = null;
      engine.setMode(prefs.get("mode", "vad") === "ptt" ? "ptt" : "vad");
      scene3d.applyTheme();
    });
    await scene3d.renderer.xr.setSession(xr);
    scene3d.applyTheme(); // passthrough: no background / floor
  } catch (err) {
    const again = err?.name === "SecurityError" || err?.name === "NotAllowedError";
    toast(again ? "The headset needs a fresh click: press the button again." : `Could not start XR: ${err?.message || err}`, { level: "warn", title: "Immersive" });
  }
}

async function setupXR() {
  if (!scene3d) {
    els.support.textContent = "3D unavailable - 2D view";
    return;
  }
  if (!secure) {
    els.support.textContent = "WebXR needs HTTPS - desktop 3D";
    return;
  }
  if (!navigator.xr) {
    els.support.textContent = "WebXR not available - desktop 3D";
    return;
  }
  const [vr, ar] = await Promise.all([
    navigator.xr.isSessionSupported("immersive-vr").catch(() => false),
    navigator.xr.isSessionSupported("immersive-ar").catch(() => false),
  ]);
  els.vr.classList.toggle("hidden", !vr);
  els.ar.classList.toggle("hidden", !ar);
  els.support.textContent = vr || ar ? `WebXR: ${[vr ? "VR" : "", ar ? "passthrough" : ""].filter(Boolean).join(" + ")}` : "WebXR: no headset - desktop 3D";
  root.dataset.xr = vr || ar ? "supported" : "none";
}

/* ------------------------------------------------------------------------------ boot */
let orb2d = null;
let stopAmbient = null;

async function boot() {
  if (webglAvailable()) {
    try {
      const THREE = await import("/static/vendor/three/three.module.min.js");
      scene3d = startScene(THREE);
      root.dataset.view = "3d";
    } catch (err) {
      console.warn("3D view unavailable, using the 2D view", err);
      scene3d = null;
    }
  }
  if (!scene3d) {
    root.dataset.view = "2d";
    els.ambient.classList.remove("hidden");
    els.orb2d.classList.remove("hidden");
    stopAmbient = startAmbient(els.ambient);
    orb2d = new Orb(els.orb2d, { levels: () => engine.levels() });
  }
  await setupXR();
  if (scene3d) {
    claimApprovals({
      chatId: () => session.chatId,
      onPrompt: showApprovalPanel,
      onSettled: (a) => {
        if (pending?.approval.id === a.id) {
          pending = null;
          scene3d?.dirty("action");
        }
        addLine("sys", ["approved", "executed"].includes(a.status) ? `Approved: ${a.title}` : `${a.title}: ${a.status}`);
      },
      always: () => !!scene3d?.renderer.xr.isPresenting, // in the headset the tab may count as hidden
    });
  }
  try {
    const page = await api.get("/api/characters?limit=100");
    characters = page.items || [];
    els.character.append(...characters.map((c) => el("option", { value: String(c.id), text: c.name })));
    labelDefaultVoice(els.character, characters);
  } catch { /* no characters module */ }
  const chat = await session.restore();
  if (chat?.character_id) {
    character = characters.find((c) => c.id === chat.character_id) || null;
    els.character.value = character ? String(character.id) : "";
  }
  scene3d?.setCharacter(character);
  orb2d?.setCharacter({ name: character?.name || "Ace", photoUrl: character?.avatar_url || null });
  addLine("sys", "Welcome to immersive live talk. Start voice and talk.");
}

els.voice.addEventListener("click", () => (engine.stopped ? startVoice() : stopVoice()));
els.vr.addEventListener("click", () => enterXR("immersive-vr"));
els.ar.addEventListener("click", () => enterXR("immersive-ar"));
els.stop.addEventListener("click", () => session.stopReply());
els.talk.addEventListener("pointerdown", (event) => { event.preventDefault(); talkDown(); });
els.talk.addEventListener("pointerup", talkUp);
els.talk.addEventListener("pointerleave", talkUp);
els.talk.addEventListener("pointercancel", talkUp);
els.duplex.addEventListener("change", () => setDuplex(els.duplex.value));
els.character.addEventListener("change", async () => {
  character = characters.find((c) => c.id === Number(els.character.value)) || null;
  scene3d?.setCharacter(character);
  orb2d?.setCharacter({ name: character?.name || "Ace", photoUrl: character?.avatar_url || null });
  try { await session.setCharacter(character ? character.id : null); } catch (err) { toast(err.message, { level: "error" }); }
});
document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || document.querySelector(".dialog-backdrop, #shortcut-sheet")) return;
  if (event.key === "Escape") {
    if (engine.speaking || session.running()) {
      event.preventDefault();
      session.stopReply();
    }
    return;
  }
  if (isTyping(event.target) || event.target instanceof HTMLButtonElement) return;
  if (event.code === "Space" && !engine.stopped) {
    event.preventDefault();
    if (!event.repeat) talkDown();
  } else if (event.key.toLowerCase() === "d") {
    setDuplex(DUPLEX_MODES[(DUPLEX_MODES.indexOf(els.duplex.value) + 1) % DUPLEX_MODES.length], true);
  }
});
document.addEventListener("keyup", (event) => { if (event.code === "Space") talkUp(); });
window.addEventListener("pagehide", () => {
  xrSession?.end().catch(() => {});
  engine.stop();
  session.detach();
  scene3d?.dispose();
  orb2d?.destroy();
  stopAmbient?.();
});
if (!secure) els.https.classList.remove("hidden");
boot();
