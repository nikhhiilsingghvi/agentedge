// 3D hardware bench for the AgentEdge demo. createStage(el) returns show(state).
import * as THREE from "three";
import { OrbitControls } from "three/addons/OrbitControls.js";
import { RoundedBoxGeometry } from "three/addons/RoundedBoxGeometry.js";
import { RoomEnvironment } from "three/addons/RoomEnvironment.js";
import { CSS2DRenderer, CSS2DObject } from "three/addons/CSS2DRenderer.js";

const C = { ok: 0x3ddc97, warn: 0xf5b544, bad: 0xff5c6c, info: 0x55c7f7, accent: 0x7aa2ff, off: 0x3a4357 };
const STATUS = { OK: C.ok, WARN: C.warn, FAULT: C.bad, FAILED: C.bad, SUBSTITUTE: C.info };
const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
const V = (x, y, z) => new THREE.Vector3(x, y, z);
const clamp = THREE.MathUtils.clamp;

// ── materials and textures ───────────────────────────────────────────────────
const mat = (color, o = {}) => new THREE.MeshStandardMaterial({ color, roughness: 0.5, metalness: 0.05, ...o });
const metal = (color = 0xc9d1de, o = {}) => mat(color, { metalness: 0.95, roughness: 0.3, ...o });
const plastic = (color, o = {}) => new THREE.MeshPhysicalMaterial({ color, roughness: 0.35, clearcoat: 0.7, clearcoatRoughness: 0.25, ...o });
const gold = () => metal(0xe8b94f, { roughness: 0.25 });

function canvasTexture(w, h, draw) {
  const c = document.createElement("canvas"); c.width = w; c.height = h;
  draw(c.getContext("2d"), w, h);
  const t = new THREE.CanvasTexture(c); t.colorSpace = THREE.SRGBColorSpace; t.anisotropy = 8;
  return t;
}
let seed = 7;
const rnd = () => ((seed = (seed * 16807) % 2147483647) / 2147483647);
const text = (g, s, x, y, px, color = "#f2f5ff", weight = 600) => {
  g.fillStyle = color; g.font = `${weight} ${px}px Bahnschrift, "Segoe UI", sans-serif`;
  g.textAlign = "center"; g.textBaseline = "middle"; g.fillText(s, x, y);
};
// printed circuit board: solder mask, copper traces, vias, pads and silkscreen
function pcbTexture(w, d, base, trace, labels = []) {
  const S = 220;
  return canvasTexture(Math.round(w * S), Math.round(d * S), (g, W, H) => {
    g.fillStyle = base; g.fillRect(0, 0, W, H);
    g.strokeStyle = trace; g.lineWidth = 3; g.lineJoin = "round";
    for (let i = 0; i < w * d * 16; i++) {
      let x = rnd() * W, y = rnd() * H; g.beginPath(); g.moveTo(x, y);
      for (let k = 0; k < 3; k++) {
        const len = 20 + rnd() * 90, dir = Math.floor(rnd() * 8) * (Math.PI / 4);
        x += Math.cos(dir) * len; y += Math.sin(dir) * len; g.lineTo(x, y);
      }
      g.stroke();
      g.fillStyle = "#c9a64b"; g.beginPath(); g.arc(x, y, 4, 0, 7); g.fill();
      g.fillStyle = "#3a2f10"; g.beginPath(); g.arc(x, y, 1.6, 0, 7); g.fill();
    }
    for (let i = 0; i < w * d * 10; i++) {   // small parts' pads and outlines
      const x = rnd() * (W - 30), y = rnd() * (H - 20);
      g.fillStyle = "#d9dee8"; g.fillRect(x, y, 7, 10); g.fillRect(x + 17, y, 7, 10);
      g.strokeStyle = "rgba(255,255,255,.5)"; g.lineWidth = 1.5; g.strokeRect(x - 3, y - 3, 30, 16);
    }
    g.strokeStyle = "rgba(255,255,255,.75)"; g.lineWidth = 4; g.strokeRect(8, 8, W - 16, H - 16);
    labels.forEach(([s, x, y, px]) => text(g, s, x * W, y * H, px * S));
  });
}
const chipTexture = (lines, bg = "#17191f") => canvasTexture(256, 256, (g) => {
  g.fillStyle = bg; g.fillRect(0, 0, 256, 256);
  lines.forEach((s, i) => text(g, s, 128, 128 + (i - (lines.length - 1) / 2) * 44, 32, "#aab2c2"));
  g.fillStyle = "#59606d"; g.beginPath(); g.arc(28, 228, 9, 0, 7); g.fill();
});

// ── geometry helpers ─────────────────────────────────────────────────────────
function add(parent, geo, material, x = 0, y = 0, z = 0, shadow = true) {
  const m = new THREE.Mesh(geo, material);
  m.position.set(x, y, z); m.castShadow = shadow; m.receiveShadow = true;
  parent.add(m); return m;
}
const box = (p, w, h, d, m, x, y, z, r = 0.02) => add(p, new RoundedBoxGeometry(w, h, d, 2, Math.min(r, w / 2.1, h / 2.1, d / 2.1)), m, x, y, z);
const cyl = (p, r, h, m, x, y, z, seg = 32) => add(p, new THREE.CylinderGeometry(r, r, h, seg), m, x, y, z);
const flat = (p, w, d, tex, x, y, z, o = {}) => {       // textured face lying on top of a part
  const m = add(p, new THREE.PlaneGeometry(w, d), mat(0xffffff, { map: tex, roughness: 0.55, ...o }), x, y, z, false);
  m.rotation.x = -Math.PI / 2; return m;
};
function group(parent, x, y, z) { const g = new THREE.Group(); g.position.set(x, y, z); parent.add(g); return g; }
function board(p, w, d, base, trace, labels) {
  box(p, w, 0.09, d, mat(base, { roughness: 0.6 }), 0, 0, 0, 0.03);
  flat(p, w - 0.03, d - 0.03, pcbTexture(w, d, base, trace, labels), 0, 0.047, 0);
}
function header(p, n, x, y, z, along = "x", pitch = 0.12) {
  const w = n * pitch;
  box(p, along === "x" ? w : 0.13, 0.11, along === "x" ? 0.13 : w, mat(0x0d0e11), x, y + 0.05, z);
  for (let i = 0; i < n; i++) {
    const o = -w / 2 + pitch / 2 + i * pitch;
    box(p, 0.035, 0.3, 0.035, gold(), x + (along === "x" ? o : 0), y + 0.2, z + (along === "x" ? 0 : o), 0.005);
  }
}
function screw(p, x, y, z, r = 0.08) {
  cyl(p, r, 0.05, metal(), x, y, z, 16);
  box(p, r * 1.5, 0.012, r * 0.28, mat(0x30343d), x, y + 0.028, z);
}

export function createStage(host) {
  const meshTexture = canvasTexture(256, 256, (g) => {
    g.fillStyle = "#8d94a3"; g.fillRect(0, 0, 256, 256);
    g.fillStyle = "#20232b";
    for (let y = 0; y < 18; y++) for (let x = 0; x < 18; x++) g.fillRect(x * 15 + (y % 2) * 7, y * 15, 8, 8);
  });
  const boardTexture = canvasTexture(720, 440, (g, W, H) => {   // solderless breadboard
    g.fillStyle = "#e9e6dc"; g.fillRect(0, 0, W, H);
    g.fillStyle = "#cfccc2"; g.fillRect(0, H / 2 - 12, W, 24);
    g.fillStyle = "#4a4a46";
    for (let x = 20; x < W - 10; x += 22) for (let y = 70; y < H - 60; y += 22)
      if (Math.abs(y + 4 - H / 2) > 22) g.fillRect(x, y, 8, 8);
    [[24, "#d0483e"], [46, "#3b68c9"], [H - 46, "#d0483e"], [H - 24, "#3b68c9"]].forEach(([y, c]) => {
      g.fillStyle = c; g.fillRect(20, y, W - 40, 3);
      g.fillStyle = "#4a4a46"; for (let x = 30; x < W - 30; x += 22) g.fillRect(x, y + 6, 7, 7);
    });
  });
  const matTexture = canvasTexture(1024, 640, (g, W, H) => {   // anti-static work mat
    g.fillStyle = "#1b2a3f"; g.fillRect(0, 0, W, H);
    for (let i = 0; i < 26000; i++) { g.fillStyle = `rgba(255,255,255,${rnd() * 0.05})`; g.fillRect(rnd() * W, rnd() * H, 2, 2); }
    g.strokeStyle = "rgba(160,190,240,.09)"; g.lineWidth = 1.5;
    for (let x = 0; x <= W; x += 48) { g.beginPath(); g.moveTo(x, 0); g.lineTo(x, H); g.stroke(); }
    for (let y = 0; y <= H; y += 48) { g.beginPath(); g.moveTo(0, y); g.lineTo(W, y); g.stroke(); }
  });
  const glowMap = canvasTexture(128, 128, (g) => {
    const r = g.createRadialGradient(64, 64, 0, 64, 64, 64);
    r.addColorStop(0, "rgba(255,255,255,1)"); r.addColorStop(0.25, "rgba(255,255,255,.5)"); r.addColorStop(1, "rgba(255,255,255,0)");
    g.fillStyle = r; g.fillRect(0, 0, 128, 128);
  });
  function glow(parent, color, size, x = 0, y = 0, z = 0) {
    const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: glowMap, color, blending: THREE.AdditiveBlending, depthWrite: false, transparent: true }));
    s.scale.setScalar(size); s.position.set(x, y, z); parent.add(s); return s;
  }
  function label(parent, x, y, z) {
    const el = document.createElement("div"); el.className = "tag";
    const o = new CSS2DObject(el); o.position.set(x, y, z); parent.add(o);
    const set = (title, detail = "", color) => {
      const html = `<b>${title}</b>${detail ? `<i>${detail}</i>` : ""}`;
      if (el.innerHTML !== html) el.innerHTML = html;
      el.style.setProperty("--c", color == null ? "rgba(255,255,255,.14)" : "#" + color.toString(16).padStart(6, "0"));
    };
    set.obj = o; return set;
  }

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(28, 1, 0.1, 300);
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 1.75));
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  host.append(renderer.domElement);
  const labels = new CSS2DRenderer();
  labels.domElement.className = "labels";
  host.append(labels.domElement);
  scene.environment = new THREE.PMREMGenerator(renderer).fromScene(new RoomEnvironment(), 0.04).texture;
  scene.environmentIntensity = 0.6;

  const sun = new THREE.DirectionalLight(0xfff3e0, 2.1);
  sun.position.set(-7, 13, 7); sun.castShadow = true;
  sun.shadow.mapSize.set(2048, 2048); sun.shadow.radius = 3; sun.shadow.bias = -0.0002; sun.shadow.normalBias = 0.02;
  Object.assign(sun.shadow.camera, { left: -13, right: 13, top: 11, bottom: -11 });
  const rim = new THREE.DirectionalLight(0x7aa2ff, 0.9); rim.position.set(9, 6, -10);
  scene.add(sun, rim, new THREE.HemisphereLight(0xb8c8ff, 0x0b0f1a, 0.4));

  box(scene, 19.6, 0.3, 11.4, mat(0x10172a, { roughness: 0.8 }), 0.9, -0.26, -0.3, 0.12);
  flat(scene, 19.3, 11.1, matTexture, 0.9, -0.105, -0.3, { roughness: 0.85 });

  // ── Raspberry Pi 4 Model B ────────────────────────────────────────────────
  const pi = group(scene, -0.9, 0.1, 0.5);
  board(pi, 4.6, 3.1, "#11663f", "#1d8a55", [["Raspberry Pi 4 Model B", 0.34, 0.8, 0.17], ["DSI", 0.08, 0.3, 0.1], ["CSI", 0.55, 0.62, 0.1], ["USB-C", 0.14, 0.93, 0.09]]);
  const socMat = metal(0xb9c0cc, { emissive: 0x000000, roughness: 0.35 });
  box(pi, 0.86, 0.13, 0.86, socMat, -0.55, 0.11, 0.05, 0.05);
  flat(pi, 0.7, 0.7, chipTexture(["BROADCOM", "BCM2711"], "#9aa1ae"), -0.55, 0.177, 0.05, { metalness: 0.6, roughness: 0.35, transparent: true, opacity: 0.85 });
  box(pi, 0.62, 0.11, 0.72, mat(0x15171c), 0.4, 0.1, 0.05);
  flat(pi, 0.6, 0.7, chipTexture(["LPDDR4", "4GB"]), 0.4, 0.157, 0.05);
  box(pi, 0.72, 0.14, 0.6, metal(0xd5dae3, { roughness: 0.45 }), -1.65, 0.11, -0.55);       // wireless module can
  [-0.85, 0.02].forEach((z, i) => {                                                       // USB stacks
    box(pi, 0.95, 0.62, 0.62, metal(0xc7ced9), 1.95, 0.36, z, 0.03);
    [0.2, 0.52].forEach((y) => box(pi, 0.03, 0.13, 0.46, mat(i ? 0x14151a : 0x1f6fe0), 2.43, y, z));
  });
  box(pi, 1.1, 0.56, 0.7, metal(0xb9c0cc), 1.88, 0.33, 1.0, 0.03);                        // ethernet
  box(pi, 0.03, 0.34, 0.42, mat(0x14151a), 2.44, 0.3, 1.0);
  box(pi, 0.42, 0.16, 0.34, metal(), -1.65, 0.12, 1.45);                                   // USB-C power
  [-0.95, -0.35].forEach((x) => box(pi, 0.34, 0.13, 0.3, metal(), x, 0.11, 1.47));         // micro HDMI
  cyl(pi, 0.15, 0.4, mat(0x15171c), 0.85, 0.2, 1.45).rotation.x = Math.PI / 2;            // audio jack
  [[-2.02, -0.0, 0.14, 0.9], [0.3, 0.85, 0.9, 0.14]].forEach(([x, z, w, d]) => box(pi, w, 0.12, d, mat(0xe8e4d8), x, 0.1, z));
  box(pi, 2.9, 0.12, 0.29, mat(0x0d0e11), -0.6, 0.11, -1.32);                              // 40-pin GPIO
  for (let i = 0; i < 20; i++) for (let j = 0; j < 2; j++) box(pi, 0.035, 0.28, 0.035, gold(), -1.95 + i * 0.142, 0.3, -1.39 + j * 0.14, 0.005);
  [[-2.1, -1.35], [-2.1, 1.35], [1.2, -1.35], [1.2, 1.35]].forEach(([x, z]) => add(pi, new THREE.TorusGeometry(0.11, 0.035, 8, 24), gold(), x, 0.055, z, false).rotateX(Math.PI / 2));
  const actLed = add(pi, new THREE.BoxGeometry(0.07, 0.05, 0.11), mat(0x3ddc97, { emissive: 0x3ddc97 }), -2.15, 0.08, 0.95, false);
  const socGlow = glow(pi, C.accent, 2.4, -0.55, 0.42, 0.05);
  const piTag = label(pi, -0.3, 1.25, -0.4);

  // ── conveyor, motor and the parts that watch it ───────────────────────────
  const conveyor = group(scene, 4.9, 0, -3.3);
  [-0.82, 0.82].forEach((z) => box(conveyor, 6.0, 0.34, 0.12, metal(0x7b8498), 0, 0.62, z));
  [-2.7, 2.7].forEach((x) => [-0.82, 0.82].forEach((z) => box(conveyor, 0.14, 0.55, 0.14, metal(0x565f73), x, 0.19, z)));
  const beltTex = canvasTexture(512, 128, (g, W, H) => {
    g.fillStyle = "#17191e"; g.fillRect(0, 0, W, H);
    g.fillStyle = "#262a32"; for (let x = 0; x < W; x += 32) g.fillRect(x, 0, 12, H);
  });
  beltTex.wrapS = THREE.RepeatWrapping; beltTex.repeat.x = 2;
  box(conveyor, 5.6, 0.14, 1.46, mat(0x15171b, { roughness: 0.85 }), 0, 0.64, 0);
  flat(conveyor, 5.6, 1.44, beltTex, 0, 0.714, 0, { roughness: 0.9 });
  const rollers = [-2.8, 2.8].map((x) => {
    const r = group(conveyor, x, 0.6, 0);
    cyl(r, 0.2, 1.56, metal(), 0, 0, 0).rotation.x = Math.PI / 2;
    box(r, 0.3, 0.07, 0.07, mat(0x30343d), 0, 0, 0.8);
    return r;
  });
  const parcel = group(conveyor, 0, 0.72, 0);
  box(parcel, 0.85, 0.66, 0.85, mat(0xb08653, { roughness: 0.85 }), 0, 0.33, 0, 0.04);
  box(parcel, 0.87, 0.012, 0.2, mat(0xd9bd8c), 0, 0.665, 0);

  const motor = group(scene, 7.7, 0, -1.75);
  box(motor, 1.7, 0.2, 1.3, metal(0x394155), 0, 0.02, 0);
  [-0.68, 0.68].forEach((x) => [-0.48, 0.48].forEach((z) => screw(motor, x, 0.15, z)));
  const body = group(motor, 0, 0.78, 0);
  cyl(body, 0.58, 1.25, metal(0x3f4a63, { roughness: 0.45 }), 0, 0, 0.05, 48).rotation.x = Math.PI / 2;
  for (let i = 0; i < 20; i++) {            // cooling fins
    const a = (i / 20) * Math.PI * 2;
    if (Math.abs(a - Math.PI / 2) < 0.45) continue;
    box(body, 0.05, 0.13, 1.0, metal(0x4a5672), Math.cos(a) * 0.61, Math.sin(a) * 0.61, 0.05).rotation.z = a + Math.PI / 2;
  }
  [-0.64, 0.74].forEach((z) => (cyl(body, 0.62, 0.16, metal(0x252b3a), 0, 0, z, 48).rotation.x = Math.PI / 2));
  cyl(body, 0.12, 1.0, metal(), 0, 0, -1.15).rotation.x = Math.PI / 2;    // drive shaft to the roller
  box(body, 0.42, 0.22, 0.4, metal(0x252b3a), 0.62, 0.3, 0.1);           // terminal box
  const fan = group(body, 0, 0, 0.92);
  cyl(fan, 0.15, 0.2, metal(0x7aa2ff), 0, 0, 0).rotation.x = Math.PI / 2;
  for (let i = 0; i < 7; i++) { const a = group(fan, 0, 0, 0); a.rotation.z = (i / 7) * Math.PI * 2; box(a, 0.2, 0.38, 0.03, metal(0xdfe6f5), 0, 0.3, 0).rotation.y = 0.5; }
  [0.26, 0.56].forEach((r) => add(body, new THREE.TorusGeometry(r, 0.014, 8, 64), metal(), 0, 0, 1.04, false));
  for (let i = 0; i < 4; i++) box(body, 1.12, 0.018, 0.018, metal(), 0, 0, 1.04).rotation.z = (i * Math.PI) / 4;
  const motorGlow = glow(body, C.bad, 3.2, 0, 0, 0.2);
  const motorTag = label(motor, 1.25, 1.35, 0.5);

  // ── sensors ────────────────────────────────────────────────────────────────
  const sensors = {};
  function sensor(id, name, unit, parent, x, y, z, ledAt, tagAt, build) {
    const g = group(parent, x, y, z);
    const anim = build(g) || (() => {});
    const led = add(g, new THREE.BoxGeometry(0.11, 0.07, 0.08), mat(C.off, { emissive: C.off }), ...ledAt, false);
    const halo = glow(g, C.ok, 0.6, ledAt[0], ledAt[1] + 0.05, ledAt[2]);
    sensors[id] = { g, led, halo, anim, name, unit, tag: label(g, ...tagAt) };
  }
  sensor("dht22", "Temperature", "°C", scene, -6.6, 0.05, -2.5, [-0.55, 0.09, 0.4], [0, 1.55, 0], (g) => {
    board(g, 1.4, 1.1, "#15335c", "#1f4a82", [["DHT22", 0.5, 0.88, 0.14]]);
    box(g, 0.8, 0.95, 0.36, plastic(0xf2f4f8), 0, 0.55, -0.1, 0.07);
    const slots = canvasTexture(256, 300, (c, W, H) => {
      c.fillStyle = "#f2f4f8"; c.fillRect(0, 0, W, H); c.fillStyle = "#6d7587";
      for (let y = 30; y < H - 60; y += 34) for (let x = 26; x < W - 40; x += 44) c.fillRect(x, y, 30, 18);
      text(c, "AM2302", W / 2, H - 30, 30, "#4a5164");
    });
    add(g, new THREE.PlaneGeometry(0.72, 0.85), mat(0xffffff, { map: slots }), 0, 0.55, 0.085, false);
    header(g, 4, 0, 0.04, 0.33);
    const heat = [0, 1, 2].map(() => glow(g, C.bad, 0.55));
    return (t, live, v) => heat.forEach((h, i) => {          // shimmer grows with temperature
      const k = (t * 0.45 + i / 3) % 1, hot = clamp(((v ?? 0) - 45) / 25, 0, 1);
      h.visible = live && hot > 0; h.position.set(Math.sin(t * 2 + i * 2) * 0.18, 1.1 + k * 0.9, -0.1); h.material.opacity = hot * (1 - k);
    });
  });
  sensor("ina219", "Motor current", "A", scene, -6.6, 0.05, 0.1, [-0.56, 0.09, 0.42], [0, 1.0, 0], (g) => {
    board(g, 1.45, 1.15, "#43227a", "#5c35a0", [["INA219", 0.72, 0.62, 0.13], ["VIN+ VIN-", 0.32, 0.4, 0.09]]);
    box(g, 0.62, 0.34, 0.34, plastic(0x1f9d63), -0.28, 0.22, -0.33, 0.03);
    [-0.42, -0.14].forEach((x) => screw(g, x, 0.41, -0.33, 0.085));
    box(g, 0.36, 0.09, 0.3, mat(0x14161b), 0.3, 0.09, 0.02);
    flat(g, 0.34, 0.28, chipTexture(["INA", "219B"]), 0.3, 0.138, 0.02);
    for (let i = 0; i < 4; i++) [-0.19, 0.19].forEach((z) => box(g, 0.035, 0.02, 0.09, metal(), 0.18 + i * 0.08, 0.06, 0.02 + z));
    box(g, 0.42, 0.11, 0.2, metal(0x2b2e36), 0.05, 0.1, -0.34);
    flat(g, 0.34, 0.16, chipTexture(["R100"], "#22252d"), 0.05, 0.157, -0.34);
    header(g, 6, 0, 0.04, 0.45);
  });
  sensor("mq135", "Gas index", "ppm", scene, -6.6, 0.05, 2.7, [-0.55, 0.09, 0.4], [0, 1.35, 0], (g) => {
    board(g, 1.5, 1.15, "#14161d", "#262a36", [["MQ-135", 0.2, 0.12, 0.12]]);
    cyl(g, 0.45, 0.12, plastic(0xe08a2c), 0.05, 0.1, -0.05);
    cyl(g, 0.4, 0.4, metal(0xd5dbe6, { roughness: 0.25 }), 0.05, 0.36, -0.05, 40);
    cyl(g, 0.32, 0.05, mat(0xffffff, { map: meshTexture, metalness: 0.7, roughness: 0.45 }), 0.05, 0.58, -0.05, 40);
    add(g, new THREE.TorusGeometry(0.36, 0.045, 10, 48), metal(), 0.05, 0.57, -0.05, false).rotateX(Math.PI / 2);
    box(g, 0.24, 0.17, 0.24, plastic(0x1f6fe0), -0.55, 0.13, -0.25);
    screw(g, -0.55, 0.24, -0.25, 0.08);
    header(g, 4, 0.05, 0.04, 0.47);
    const puffs = Array.from({ length: 12 }, () => glow(g, 0xa7bddf, 0.3));
    return (t, live, v) => puffs.forEach((p, i) => {          // more gas, more particles
      const k = (t * 0.22 + i / 12) % 1;
      p.visible = live && i < clamp((v ?? 0) / 55, 2, 12);
      p.position.set(0.05 + Math.sin(i * 2.4 + t) * 0.45 * k, 0.7 + k * 1.2, -0.05 + Math.cos(i * 1.7 + t) * 0.4 * k);
      p.material.opacity = 0.5 * (1 - k);
    });
  });
  sensor("hcsr04", "Distance", "cm", conveyor, -3.45, 0.05, 0, [0.06, 1.55, 0.72], [-0.3, 2.15, 0.2], (g) => {
    box(g, 0.12, 0.6, 0.3, mat(0x2a2f3b), -0.12, 0.3, 0);                 // stand
    const head = group(g, 0, 1.1, 0); head.rotation.y = Math.PI / 2;      // faces along the belt
    box(head, 1.75, 0.85, 0.09, mat("#1557b0"), 0, 0, 0, 0.03);
    add(head, new THREE.PlaneGeometry(1.72, 0.82), mat(0xffffff, { map: pcbTexture(1.75, 0.85, "#1557b0", "#2470d4", [["HC-SR04", 0.5, 0.1, 0.11], ["VCC Trig Echo Gnd", 0.5, 0.9, 0.07]]) }), 0, 0, 0.047, false);
    [-0.52, 0.52].forEach((x) => {
      cyl(head, 0.33, 0.34, metal(0xd5dbe6), x, 0, 0.22, 40).rotation.x = Math.PI / 2;
      add(head, new THREE.CircleGeometry(0.27, 40), mat(0xffffff, { map: meshTexture, metalness: 0.5, roughness: 0.6 }), x, 0, 0.392, false);
      add(head, new THREE.TorusGeometry(0.3, 0.028, 10, 40), metal(), x, 0, 0.39, false);
    });
    box(head, 0.24, 0.13, 0.09, metal(), 0, 0.22, 0.09);
    for (let i = 0; i < 4; i++) box(head, 0.035, 0.035, 0.28, gold(), -0.18 + i * 0.12, -0.36, -0.15, 0.005);
    const rings = [0, 1, 2].map(() => add(g, new THREE.TorusGeometry(0.3, 0.014, 8, 40), new THREE.MeshBasicMaterial({ color: C.info, transparent: true }), 0.5, 1.1, 0, false));
    rings.forEach((r) => (r.rotation.y = Math.PI / 2));
    return (t, live, v) => rings.forEach((r, i) => {          // ping travels as far as the parcel
      const k = (t * 0.8 + i / 3) % 1, reach = clamp((v ?? 30) * 0.1, 0.3, 4.6);
      r.visible = live; r.position.x = 0.45 + k * reach; r.scale.setScalar(0.5 + k * 1.1); r.material.opacity = 0.9 * (1 - k);
    });
  });
  sensor("mpu6050", "Vibration", "g", body, -0.02, 0.68, -0.05, [-0.22, 0.09, 0.22], [-1.3, 1.0, 0], (g) => {
    board(g, 0.66, 0.82, "#1557b0", "#2470d4", [["GY-521", 0.5, 0.88, 0.09]]);
    box(g, 0.24, 0.08, 0.24, mat(0x14161b), 0.02, 0.08, -0.02);
    flat(g, 0.22, 0.22, chipTexture(["MPU", "6050"]), 0.02, 0.123, -0.02);
    header(g, 8, 0.27, 0.04, 0, "z", 0.09);
    [-0.33, 0.33].forEach((z) => screw(g, -0.23, 0.07, z, 0.05));
  });

  // ── relay module ───────────────────────────────────────────────────────────
  const relay = group(scene, 3.3, 0.05, -0.9);
  board(relay, 1.95, 1.25, "#123a2b", "#1d5a42", [["1-CHANNEL RELAY", 0.62, 0.9, 0.1]]);
  box(relay, 0.92, 0.72, 0.72, plastic(0x2f7df6, { transparent: true, opacity: 0.42, depthWrite: false }), -0.05, 0.41, -0.05, 0.05);
  flat(relay, 0.82, 0.62, canvasTexture(256, 200, (g) => { text(g, "SONGLE", 128, 46, 40); text(g, "SRD-05VDC-SL-C", 128, 100, 26); text(g, "10A 250VAC", 128, 150, 26); }), -0.05, 0.775, -0.05, { transparent: true });
  cyl(relay, 0.16, 0.36, metal(0xc97b3a, { roughness: 0.4 }), -0.3, 0.24, -0.05);
  cyl(relay, 0.045, 0.34, gold(), 0.24, 0.23, -0.05);
  const arm = group(relay, -0.22, 0.47, -0.05);
  box(arm, 0.5, 0.05, 0.13, gold(), 0.25, 0, 0);
  box(relay, 0.3, 0.34, 0.95, plastic(0x1f9d63), 0.78, 0.22, -0.02);
  [-0.3, 0, 0.3].forEach((z) => screw(relay, 0.78, 0.41, z, 0.085));
  header(relay, 3, -0.78, 0.04, 0.05, "z");
  const relayLed = add(relay, new THREE.BoxGeometry(0.11, 0.06, 0.08), mat(C.off, { emissive: C.off }), -0.6, 0.09, 0.45, false);
  const relayTag = label(relay, 0, 1.35, 0);

  // ── breadboard: LEDs with resistors, and the buzzer ────────────────────────
  const bb = group(scene, 4.3, 0.05, 1.9);
  box(bb, 3.7, 0.22, 2.3, plastic(0xe9e6dc, { clearcoat: 0.3 }), 0, 0.07, 0, 0.05);
  flat(bb, 3.62, 2.22, boardTexture, 0, 0.183, 0);
  const lamps = [["led_grn:ON", C.ok, "GREEN"], ["led_yel:ON", C.warn, "YELLOW"], ["led_red:ON", C.bad, "RED"]].map(([key, color, name], i) => {
    const x = -1.3 + i * 0.68;
    const m = plastic(color, { emissive: color, emissiveIntensity: 0, transparent: true, opacity: 0.75, roughness: 0.15 });
    cyl(bb, 0.2, 0.05, m, x, 0.42, -0.45); cyl(bb, 0.17, 0.2, m, x, 0.54, -0.45);
    add(bb, new THREE.SphereGeometry(0.17, 32, 16, 0, Math.PI * 2, 0, Math.PI / 2), m, x, 0.64, -0.45);
    [-0.07, 0.07].forEach((o) => cyl(bb, 0.015, 0.24, metal(), x + o, 0.29, -0.45, 8));
    const res = group(bb, x, 0.3, 0.3);                  // 330 Ω: orange, orange, brown, gold
    cyl(res, 0.075, 0.42, mat(0xd8b98a), 0, 0, 0, 16).rotation.x = Math.PI / 2;
    [[-0.13, 0xe2761b], [-0.05, 0xe2761b], [0.03, 0x6b4423], [0.14, 0xc9a227]].forEach(([z, c]) => (cyl(res, 0.079, 0.035, mat(c), 0, 0, z, 16).rotation.x = Math.PI / 2));
    [-0.3, 0.3].forEach((z) => cyl(res, 0.013, 0.22, metal(), 0, -0.06, z, 8));
    cyl(res, 0.013, 0.6, metal(), 0, 0.02, 0, 8).rotation.x = Math.PI / 2;
    const light = new THREE.PointLight(color, 0, 5, 1.7); light.position.set(x, 0.85, -0.45); bb.add(light);
    return { key, m, light, halo: glow(bb, color, 1.5, x, 0.68, -0.45), name, color };
  });
  const buzzer = group(bb, 1.12, 0.18, -0.15);
  cyl(buzzer, 0.45, 0.42, plastic(0x131419), 0, 0.23, 0, 48);
  const buzzTop = cyl(buzzer, 0.1, 0.03, mat(0x030305), 0, 0.455, 0);
  flat(buzzer, 0.2, 0.2, canvasTexture(64, 64, (g) => text(g, "+", 32, 32, 56, "#c9d1de")), -0.24, 0.446, 0, { transparent: true });
  const waves = [0, 1, 2].map(() => {
    const r = add(buzzer, new THREE.TorusGeometry(0.45, 0.02, 8, 64), new THREE.MeshBasicMaterial({ color: C.warn, transparent: true }), 0, 0.5, 0, false);
    r.rotation.x = Math.PI / 2; return r;
  });
  const ledTag = label(bb, -0.6, 1.45, -0.45);
  const buzzTag = label(bb, 1.3, 1.25, -0.2);

  // ── alert record (BLE alerts are only logged in Phase I) ───────────────────
  const consoleUnit = group(scene, 8.2, 0.05, 1.9);
  box(consoleUnit, 0.9, 0.1, 0.7, metal(0x2a3040), 0, 0, 0);
  box(consoleUnit, 0.16, 0.5, 0.1, metal(0x2a3040), 0, 0.3, -0.05);
  const slab = group(consoleUnit, 0, 0.95, 0); slab.rotation.x = -0.3; slab.rotation.y = -0.25;
  box(slab, 1.75, 1.15, 0.11, plastic(0x14171f), 0, 0, 0, 0.05);
  const screens = [false, true].map((alert) => canvasTexture(680, 430, (g, w, h) => {
    g.fillStyle = "#0b1120"; g.fillRect(0, 0, w, h);
    if (alert) { g.fillStyle = "#a82438"; g.fillRect(0, 110, w, 200); }
    text(g, "alert log", w / 2, 60, 46, "#8d97ae");
    text(g, alert ? "ble:ALERT" : "no alerts", w / 2, 195, 92);
    text(g, alert ? "recorded, not transmitted" : "BLE is log-only", w / 2, 272, 40, "#dbe2f2", 400);
  }));
  const screen = add(slab, new THREE.PlaneGeometry(1.64, 1.04), new THREE.MeshBasicMaterial({ map: screens[0], toneMapped: false }), 0, 0, 0.058, false);
  const alertTag = label(consoleUnit, 0, 2.0, 0);

  // ── safety lock ────────────────────────────────────────────────────────────
  const lock = group(scene, -0.6, 2.3, -1.2);
  const lockMat = metal(0xf2c14e, { emissive: 0x000000 });
  box(lock, 0.66, 0.54, 0.28, lockMat, 0, 0, 0, 0.08);
  cyl(lock, 0.07, 0.3, mat(0x1b1d24), 0, 0.02, 0).rotation.x = Math.PI / 2;
  const shackle = group(lock, -0.19, 0.27, 0);
  add(shackle, new THREE.TorusGeometry(0.19, 0.055, 12, 32, Math.PI), lockMat, 0.19, 0.12, 0);
  [0, 0.38].forEach((x) => cyl(shackle, 0.055, 0.17, lockMat, x, 0.04, 0));
  const lockTag = label(lock, 0, 0.85, 0);

  // ── jumper wires and data pulses ───────────────────────────────────────────
  const wires = {};
  function wire(key, a, b, signal, { lift = 1.1, power = true, thick = 0.028 } = {}) {
    const side = b.clone().sub(a).cross(V(0, 1, 0)).normalize().multiplyScalar(0.085);
    const colors = power ? [[0xd8433b, -1], [0x1a1c22, 0], [signal, 1]] : [[signal, 0]];
    const middle = [], spark = glow(scene, C.bad, 0.9);
    let curve;
    for (const [color, o] of colors) {
      const from = a.clone().addScaledVector(side, o), to = b.clone().addScaledVector(side, o);
      const mid = from.clone().lerp(to, 0.5); mid.y += lift + o * 0.06;
      const cur = new THREE.QuadraticBezierCurve3(from, mid, to);
      if (o === (power ? 1 : 0)) curve = cur;
      const m = plastic(color, { roughness: 0.45 });
      [[0, 0.42], [0.42, 0.58], [0.58, 1]].forEach(([s, e], seg) => {
        const pts = Array.from({ length: 15 }, (_, i) => cur.getPoint(s + ((e - s) * i) / 14));
        const tube = add(scene, new THREE.TubeGeometry(new THREE.CatmullRomCurve3(pts), 20, thick, 8), m);
        if (seg === 1) middle.push(tube);
      });
      [from, to].forEach((p) => box(scene, 0.075, 0.19, 0.075, mat(0x111216), p.x, p.y - 0.03, p.z, 0.008));  // connector shells
    }
    spark.position.copy(curve.getPoint(0.5)); spark.visible = false;
    const dots = [0, 1, 2].map(() => glow(scene, C.accent, 0.42));
    dots.forEach((d) => (d.visible = false));
    wires[key] = { curve, middle, dots, spark };
  }
  const gpio = (i) => V(-2.8 + i * 0.27, 0.55, -0.82);
  wire("dht22", V(-6.6, 0.36, -2.17), gpio(0), 0xf2c14e, { lift: 1.5 });
  wire("ina219", V(-6.6, 0.36, 0.55), gpio(1), 0x8a6cc4, { lift: 1.2 });
  wire("mq135", V(-6.55, 0.36, 3.17), V(-3.0, 0.25, 1.0), 0x3fae8a, { lift: 1.0 });
  wire("hcsr04", V(1.2, 0.85, -3.3), gpio(5), 0x4d9bff, { lift: 1.2 });
  wire("mpu6050", V(8.0, 1.62, -1.8), gpio(8), 0x55c7f7, { lift: 2.3 });
  wire("relay", V(0.45, 0.55, -0.82), V(2.52, 0.35, -0.85), 0xe2761b, { lift: 0.8 });
  wire("led", V(0.9, 0.3, 1.1), V(2.75, 0.3, 1.5), 0x5abf6e, { lift: 0.9, power: false });
  wire("buzzer", V(0.9, 0.3, 0.55), V(5.4, 0.3, 1.2), 0xf2c14e, { lift: 1.3, power: false });
  wire("alert", V(1.45, 0.5, 1.5), V(7.9, 0.25, 2.3), 0x7a5fae, { lift: 0.7, power: false, thick: 0.045 });
  wire("power", V(4.1, 0.4, -0.95), V(8.35, 1.05, -1.7), 0xd8433b, { lift: 1.0, power: false, thick: 0.06 });

  // ── camera ─────────────────────────────────────────────────────────────────
  const controls = new OrbitControls(camera, renderer.domElement);
  Object.assign(controls, { enableDamping: true, enablePan: false, minPolarAngle: 0.25, maxPolarAngle: 1.35, minDistance: 10, maxDistance: 55 });
  // target, viewing direction, half-width of the bench that must stay visible
  const VIEWS = {
    all: [V(0.9, 0.2, -0.2), V(0, 1.05, 1), 9.3], think: [V(-0.8, 0.6, 0), V(0.05, 1, 1), 4.6], act: [V(4.0, 0.4, 0), V(0.12, 0.95, 1), 6.0],
  };
  const FOCUS = { dht22: V(-5.2, 0.4, -1.8), ina219: V(-5.2, 0.4, 0.2), mq135: V(-5.0, 0.4, 2.2), hcsr04: V(3.0, 0.6, -2.6), mpu6050: V(6.6, 0.9, -1.6) };
  let goal = null, view = "";
  function frame(name) {
    const [target, dir, half] = VIEWS[name] ?? [FOCUS[name], V(0.05, 0.95, 1), 4.2];
    const dist = half / (Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)) * camera.aspect);
    goal = { target: target.clone(), pos: target.clone().addScaledVector(dir.clone().normalize(), Math.max(dist, 12)) };
  }
  controls.addEventListener("start", () => (goal = null));

  function resize() {
    const w = host.clientWidth, h = host.clientHeight;
    if (!w || !h) return;
    camera.aspect = w / h; camera.updateProjectionMatrix();
    renderer.setSize(w, h); labels.setSize(w, h);
    view = "";
  }
  new ResizeObserver(resize).observe(host);

  // ── state → hardware ───────────────────────────────────────────────────────
  let S = null, speed = 9, spin = 0, t = 0, parcelX = 0.4;
  const clock = new THREE.Clock();
  camera.position.set(0, 30, 40); resize();

  function pulses(key, mode) {
    const w = wires[key];
    w.dots.forEach((d, i) => {
      d.visible = !!mode && !calm;
      if (!d.visible) return;
      let k = (t * 0.55 + i / 3) % 1;
      if (mode === "back") k = 1 - k;
      if (mode === "held") k = 0.14 + i * 0.09;                  // deferred: queued on the wire
      d.position.copy(w.curve.getPoint(k));
      d.material.color.set(mode === "held" ? C.warn : mode === "back" ? C.ok : C.accent);
      d.material.opacity = mode === "held" ? 0.55 + 0.45 * Math.sin(t * 5 + i) : 1;
    });
  }

  renderer.setAnimationLoop(() => {
    const elapsed = clock.getDelta(), dt = Math.min(elapsed, 0.05); t += dt;
    if (!S) return;
    // stages: 0 ready, 1 acquire, 2 recover, 3 plan, 4 validate, 5 execute, 6 verify, 7 log, 8 result
    const { step, data, status, values, id: taskId } = S, rec = data.record;

    const failed = rec.recovery_records.map((r) => r.sensor_id);
    const want = step === 2 && failed.length === 1 ? failed[0] : step === 3 || step === 4 ? "think" : step === 5 || step === 6 ? "act" : "all";
    const key = `${want}|${taskId}|${step}`;
    if (key !== view) { view = key; frame(want); if (calm) { camera.position.copy(goal.pos); controls.target.copy(goal.target); } }
    const glide = 1 - Math.exp(-3 * elapsed);                  // same speed whatever the frame rate
    if (goal) { camera.position.lerp(goal.pos, glide); controls.target.lerp(goal.target, glide); }
    controls.update();

    const done = step >= 5 ? rec.executed_actions : [];
    const held = step >= 5 ? data.exec.step_results.filter((r) => r.outcome === "SKIPPED").map((r) => r.action_key) : [];
    const on = (a) => done.includes(a);
    const records = Object.fromEntries(rec.recovery_records.map((r) => [r.sensor_id, r]));

    for (const [id, s] of Object.entries(sensors)) {
      const st = status[id], color = STATUS[st] ?? C.off, broken = st === "FAILED", v = values[id];
      s.led.material.color.set(color); s.led.material.emissive.set(color);
      s.halo.material.color.set(color); s.halo.visible = !!st;
      s.halo.material.opacity = broken || st === "FAULT" ? 0.5 + 0.5 * Math.sin(t * 9) : 0.8;
      s.anim(t, step >= 1 && !broken, v);
      s.tag(s.name, broken ? "NO DATA" : v == null ? id.toUpperCase() : `${v.toFixed(2)} ${s.unit}${st !== "OK" ? " · " + st : ""}`, st && st !== "OK" ? color : null);
      const w = wires[id], unplugged = broken && records[id]?.failure_type === "DISCONNECT";
      w.middle.forEach((m) => (m.visible = !unplugged));
      w.spark.visible = broken; w.spark.material.opacity = Math.random() > 0.55 ? 1 : 0.2;
      pulses(id, !broken && (step === 1 || (step === 2 && records[id])) ? "go" : null);
    }

    const signal = (wireKey, actions) => {
      const sent = actions.some(on), waiting = actions.some((a) => held.includes(a));
      pulses(wireKey, step === 5 && sent ? "go" : step === 6 && sent ? "back" : waiting ? "held" : null);
    };
    signal("relay", ["relay:OFF"]); signal("buzzer", ["buzzer:ON"]);
    signal("led", ["led_grn:ON", "led_yel:ON", "led_red:ON"]); signal("alert", ["ble:ALERT"]);

    const stopped = on("relay:OFF");
    const g = rec.sensor_values.mpu6050 ?? 0;                 // shake follows the measured vibration
    const amp = !stopped && step >= 1 && g >= 1.5 && !calm ? clamp((g - 1) * 0.016, 0, 0.06) : 0;
    speed += ((stopped ? 0 : 9) - speed) * Math.min(1, dt * 1.6);
    spin += speed * dt;
    if (!calm) {
      fan.rotation.z = -spin; rollers.forEach((r) => (r.rotation.z = -spin * 0.5)); beltTex.offset.x = -spin * 0.035;
    }
    body.position.set(Math.sin(t * 71) * amp, 0.78 + Math.sin(t * 93) * amp * 0.8, 0);
    motorGlow.visible = !stopped && step >= 1 && g >= 3; motorGlow.material.opacity = 0.35 + 0.2 * Math.sin(t * 8);
    motorTag("Motor + conveyor", stopped ? "STOPPED" : amp ? "VIBRATING" : "RUNNING", stopped ? 0xaeb8cc : amp ? (g >= 3 ? C.bad : C.warn) : C.ok);

    // the parcel sits at the measured distance from the ultrasonic sensor
    const dist = values.hcsr04 ?? rec.sensor_values.hcsr04 ?? 30;
    parcelX += (clamp(-2.65 + dist * 0.11, -2.3, 2.3) - parcelX) * Math.min(1, dt * 3);
    parcel.position.x = parcelX;

    pulses("power", !stopped && step >= 1 ? "go" : null);
    wires.power.middle.forEach((m) => (m.visible = !stopped));
    arm.rotation.z += ((stopped ? 0.5 : -0.06) - arm.rotation.z) * Math.min(1, dt * 9);
    relayLed.material.color.set(stopped ? C.info : C.ok); relayLed.material.emissive.set(stopped ? C.info : C.ok);
    relayTag("Relay (simulated)", stopped ? "OPEN · power cut" : "CLOSED", stopped ? C.info : null);

    const buzz = on("buzzer:ON");
    buzzTop.position.y = 0.455 + (buzz && !calm ? Math.abs(Math.sin(t * 40)) * 0.03 : 0);
    waves.forEach((w, i) => {
      const k = (t * 1.1 + i / 3) % 1;
      w.visible = buzz; w.position.y = 0.5 + k * 0.55; w.scale.setScalar(0.5 + k * 1.4); w.material.opacity = 1 - k;
    });
    buzzTag("Buzzer", buzz ? "SOUNDING" : held.includes("buzzer:ON") ? "DEFERRED" : "off", buzz ? C.warn : null);

    let lit = null;
    lamps.forEach((l) => {
      const isOn = on(l.key), pulse = l.key === "led_red:ON" && !calm ? 0.65 + 0.35 * Math.sin(t * 9) : 1;
      l.m.emissiveIntensity = isOn ? 2.4 * pulse : 0; l.m.opacity = isOn ? 0.97 : 0.55;
      l.light.intensity = isOn ? 6 * pulse : 0; l.halo.visible = isOn; l.halo.material.opacity = 0.7 * pulse;
      if (isOn) lit = l;
    });
    ledTag("Status LEDs · 330 Ω", lit ? `${lit.name} on` : held.some((a) => a.startsWith("led")) ? "DEFERRED" : "off", lit?.color);

    const alert = on("ble:ALERT");
    screen.material.map = screens[alert ? 1 : 0];
    alertTag("Operator alert", alert ? "logged (BLE not sent)" : held.includes("ble:ALERT") ? "DEFERRED" : "none", alert ? C.bad : null);

    const hot = data.load === "CRITICAL";
    socMat.emissive.set(hot ? 0x8a1420 : step === 3 || step === 4 ? 0x27408f : 0x000000);
    socGlow.material.color.set(hot ? C.bad : C.accent);
    socGlow.visible = step >= 1; socGlow.material.opacity = (hot ? 0.55 : step === 3 ? 0.7 : 0.18) + 0.1 * Math.sin(t * (step === 3 ? 8 : 3));
    actLed.visible = step === 0 || Math.sin(t * (step >= 3 ? 22 : 6)) > 0;
    piTag(hot ? "Raspberry Pi 4 · overloaded" : "Raspberry Pi 4", `RAM ${data.ram}% · CPU ${data.cpu}%`, hot ? C.bad : null);

    lock.visible = lockTag.obj.visible = step >= 4;
    lock.position.y = 2.3 + (calm ? 0 : Math.sin(t * 1.6) * 0.08);
    lock.rotation.y = calm ? 0 : Math.sin(t * 0.7) * 0.35;
    lockMat.color.set(data.lock ? 0xf2c14e : C.bad); lockMat.emissive.set(data.lock ? 0x3a2a00 : 0x45060d);
    shackle.rotation.y += ((data.lock ? 0 : 2.2) - shackle.rotation.y) * Math.min(1, dt * 4);
    shackle.position.y = 0.27 + (data.lock ? 0 : 0.14);
    lockTag(data.lock ? "Safety lock ON" : "Safety lock OFF", "", data.lock ? C.warn : C.bad);

    renderer.render(scene, camera);
    labels.render(scene, camera);
  });

  return (state) => { S = state; };
}
