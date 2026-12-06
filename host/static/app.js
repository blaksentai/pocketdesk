/* PocketDesk mobile client */
(() => {
"use strict";

const $ = (id) => document.getElementById(id);
const store = {
  get(k, d) { try { const v = localStorage.getItem("pd." + k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { localStorage.setItem("pd." + k, JSON.stringify(v)); },
  del(k) { localStorage.removeItem("pd." + k); },
};

const S = {                        // persisted settings
  quality: store.get("quality", "auto"),
  fps: store.get("fps", 20),
  speed: store.get("speed", 1.0),
  natural: store.get("natural", true),
  mode: store.get("mode", "trackpad"),
  monitor: store.get("monitor", 1),
  relay: store.get("relay", ""),
  relayToken: store.get("relayToken", ""),
};
const save = (k, v) => { S[k] = v; store.set(k, v); };

let token = store.get("token", "") || sessionStorage.getItem("pd.token") || "";
function setToken(t, stay) {
  token = t;
  store.del("token"); sessionStorage.removeItem("pd.token");
  if (!t) return;
  if (stay) store.set("token", t); else sessionStorage.setItem("pd.token", t);
}
let info = null;
let ws = null, wsOpen = false, reconnectTimer = null, offlineTimer = null;
let bitmap = null, meta = null, view = null;      // view = logical rect of the frame
let cursor = null, cursorLocalUntil = 0;           // normalized cursor within view
// Trackpad moves not yet confirmed by the PC. The phone shows: PC's real position + these,
// so it keeps correcting itself while you move instead of drifting until you stop.
let moveSeq = 0, pendingMoves = [];
function applyServerCursor(c, s) {
  if (!c) return false;
  if (typeof s === "number") pendingMoves = pendingMoves.filter((p) => p.seq > s);
  else if (Date.now() > cursorLocalUntil) pendingMoves = [];   // older agent without move numbers
  else return false;
  if (Date.now() < cursorLocalUntil && !pendingMoves.length && typeof s !== "number") return false;
  let x = c[0], y = c[1];
  for (const p of pendingMoves) { x = clamp(x + p.dx, 0, 1); y = clamp(y + p.dy, 0, 1); }
  cursor = [x, y];
  return true;
}
let windowMode = null;
let frames = 0, fpsShown = 0, lastRtt = 0;

// ------------------------------------------------------------------ utils
function toast(msg, ms = 2200) {
  const t = $("toast"); t.textContent = msg; t.classList.remove("hidden");
  clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.add("hidden"), ms);
}
function show(id) {
  for (const s of ["login", "offline", "viewer"]) $(s).classList.toggle("hidden", s !== id);
}
async function api(path, opts = {}) {
  const r = await fetch(path, {
    ...opts,
    headers: { "Content-Type": "application/json", Authorization: "Bearer " + token, ...(opts.headers || {}) },
  });
  if (r.status === 401 && path !== "/api/login") { setToken(""); if (ws) { ws.onclose = null; ws.close(); } start(); throw new Error("Signed out"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || r.statusText);
  return data;
}
const haptic = (ms = 10) => navigator.vibrate && navigator.vibrate(ms);
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));

// keep layout in sync with the on-screen keyboard
function syncViewport() {
  const h = window.visualViewport ? window.visualViewport.height : window.innerHeight;
  document.documentElement.style.setProperty("--vh", h + "px");
  resizeCanvas();
}
(window.visualViewport || window).addEventListener("resize", syncViewport);
window.addEventListener("orientationchange", () => setTimeout(syncViewport, 300));
document.addEventListener("gesturestart", (e) => e.preventDefault());

// ------------------------------------------------------------------ login
$("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("loginError").textContent = "";
  try {
    const pw = $("password").value;
    await passwordLogin(pw, $("stay").checked);
    // Offer to save it in the phone's password manager (Chrome/Android Credential Management API;
    // iOS Keychain and other managers pick it up from the form's autocomplete fields)
    if ($("stay").checked && window.PasswordCredential) {
      try { await navigator.credentials.store(new PasswordCredential({ id: "PocketDesk", password: pw, name: "PocketDesk" })); } catch {}
    }
    $("password").value = "";
    start();
  } catch (err) {
    $("loginError").textContent = err.message === "Failed to fetch" ? "Can't reach your computer." : err.message;
  }
});

async function passwordLogin(pw, stay) {
  const r = await fetch("/api/login", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ password: pw }),
  });
  const d = await r.json();
  if (!r.ok) throw new Error(d.error || "Login failed");
  setToken(d.token, stay);
  store.set("stay", stay);
}
// When the session expires, sign back in with the password the phone saved, without asking.
let silentTried = false;
async function silentLogin() {
  if (silentTried || !window.PasswordCredential || !store.get("stay", true)) return false;
  silentTried = true;
  try {
    const c = await navigator.credentials.get({ password: true, mediation: "silent" });
    if (c && c.password) { await passwordLogin(c.password, true); return true; }
  } catch {}
  return false;
}
$("stay").checked = store.get("stay", true);

function logout() {
  setToken("");
  if (navigator.credentials && navigator.credentials.preventSilentAccess) navigator.credentials.preventSilentAccess().catch(() => {});
  if (ws) ws.close();
  closeSheets(); show("login");
}
$("logoutBtn").onclick = logout;

// ------------------------------------------------------------------ boot
async function start() {
  clearTimeout(offlineTimer);
  if (!token && !(await silentLogin())) { show("login"); return; }
  try {
    info = await api("/api/info");
  } catch (e) {
    if (token) goOffline();
    return;
  }
  show("viewer");
  syncViewport();
  updateModeBtn();
  connect();
}

// ------------------------------------------------------------------ websocket
function wantedDim() {
  const st = $("stage").getBoundingClientRect();
  const d = Math.max(st.width, st.height) * (window.devicePixelRatio || 1) * Math.min(zoom, 3);
  return clamp(Math.ceil(d / 128) * 128, 640, 2560);
}
let lastDimSent = 0;
function sendDim(force) {
  const d = wantedDim();
  if (force || Math.abs(d - lastDimSent) / (lastDimSent || 1) > 0.15) { lastDimSent = d; send({ t: "cfg", dim: d }); }
}

function connect() {
  clearTimeout(reconnectTimer);
  if (ws) { ws.onclose = null; ws.close(); }
  setStatus("Connecting…", "");
  $("spinner").classList.remove("hidden");
  const url = (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws";
  ws = new WebSocket(url);
  ws.binaryType = "arraybuffer";
  ws.onopen = () => {
    wsOpen = true;
    lastDimSent = wantedDim();
    ws.send(JSON.stringify({ t: "auth", token, monitor: S.monitor, quality: S.quality, fps: S.fps, dim: lastDimSent }));
    setStatus(info.hostname, "ok");
  };
  ws.onmessage = onMessage;
  ws.onclose = (e) => {
    wsOpen = false;
    if (e.code === 4001) { logout(); return; }
    setStatus("Reconnecting…", "bad");
    reconnectTimer = setTimeout(async () => {
      try { info = await api("/api/info"); connect(); } catch { goOffline(); }
    }, 1500);
  };
}
function send(obj) { if (wsOpen) ws.send(JSON.stringify(obj)); }

async function onMessage(ev) {
  if (typeof ev.data !== "string") {
    const m = meta; meta = null;
    if (!m) return;
    try {
      const bmp = await createImageBitmap(new Blob([ev.data], { type: "image/jpeg" }));
      send({ t: "ack" });
      if (bitmap) bitmap.close();
      bitmap = bmp;
      const changed = !view || Math.abs(view.width / view.height - m.view.width / m.view.height) > 0.01;
      view = m.view;
      if (!(Date.now() < tapPlacedUntil)) applyServerCursor(m.cursor, m.seq);
      if (changed) resetView();
      setLocked(!!m.locked);
      $("spinner").classList.add("hidden");
      frames++; lastRtt = m.rtt;
      draw();
    } catch { send({ t: "ack" }); }
    return;
  }
  const m = JSON.parse(ev.data);
  if (m.t === "frame") meta = m;
  else if (m.t === "cursor") { if (!(Date.now() < tapPlacedUntil) && applyServerCursor(m.cursor, m.seq)) { followCursor(); draw(); } }
  else if (m.t === "window_closed") { setWindowMode(null); toast("That window was closed"); }
  else if (m.t === "error") toast(m.msg);
}

setInterval(() => {
  fpsShown = frames; frames = 0;
  if (wsOpen && info) setStatus(`${windowMode ? "" : info.hostname + " · "}${fpsShown > 1 ? fpsShown + " fps · " : ""}${lastRtt} ms`, "ok");
}, 1000);

let statusFade;
function setStatus(text, cls) {
  $("statusText").textContent = text;
  $("dot").className = "dot " + (cls || "");
  $("status").classList.remove("faded");
  clearTimeout(statusFade);
  statusFade = setTimeout(() => $("status").classList.add("faded"), 4000);
}

// ------------------------------------------------------------------ rendering & view transform
const canvas = $("canvas"), ctx = canvas.getContext("2d");
let stageW = 0, stageH = 0, dpr = 1;
let zoom = 1, ox = 0, oy = 0;          // zoom relative to "fit"; offset of content in CSS px
let zoomPreset = "fit";                // fit | fill | follow

function resizeCanvas() {
  const r = $("stage").getBoundingClientRect();
  dpr = window.devicePixelRatio || 1;
  stageW = r.width; stageH = r.height;
  canvas.width = Math.round(stageW * dpr); canvas.height = Math.round(stageH * dpr);
  constrain(); draw();
}
const baseScale = () => view ? Math.min(stageW / view.width, stageH / view.height) : 1;
const scale = () => baseScale() * zoom;

function constrain() {
  if (!view) return;
  const w = view.width * scale(), h = view.height * scale();
  ox = w <= stageW ? (stageW - w) / 2 : clamp(ox, stageW - w, 0);
  oy = h <= stageH ? (stageH - h) / 2 : clamp(oy, stageH - h, 0);
}
function resetView() { applyZoomPreset(zoomPreset, true); }

function applyZoomPreset(p, silent) {
  zoomPreset = p;
  if (!view) return;
  const fillZoom = Math.max(stageW / view.width, stageH / view.height) / baseScale();
  if (p === "fit") zoom = 1;
  else if (p === "fill") zoom = fillZoom;
  else zoom = Math.max(2.2, fillZoom);
  if (p === "follow" || p === "fill") centerOnCursor(); else constrain();
  $("zoomBtn").querySelector("span").textContent = { fit: "Fit", fill: "Fill", follow: "Zoom" }[p];
  $("zoomBtn").classList.toggle("on", p !== "fit");
  if (!silent) toast({ fit: "Whole screen", fill: "Fill phone · drag with two fingers to pan", follow: "Zoomed · view follows the pointer" }[p]);
  sendDim();
  draw();
}
function centerOnCursor() {
  if (!cursor) { constrain(); return; }
  const s = scale();
  ox = stageW / 2 - cursor[0] * view.width * s;
  oy = stageH / 2 - cursor[1] * view.height * s;
  constrain();
}
// keep the pointer inside the comfortable middle of the phone screen when zoomed
function followCursor() {
  if (!view || !cursor || zoom <= 1.01) return;
  const s = scale();
  const cx = ox + cursor[0] * view.width * s, cy = oy + cursor[1] * view.height * s;
  const mx = stageW * 0.22, my = stageH * 0.22;
  if (cx < mx) ox += mx - cx; else if (cx > stageW - mx) ox -= cx - (stageW - mx);
  if (cy < my) oy += my - cy; else if (cy > stageH - my) oy -= cy - (stageH - my);
  constrain();
}
// screen point (CSS px in stage) <-> normalized view coords
function toNorm(px, py) {
  const s = scale();
  return [clamp((px - ox) / (view.width * s), 0, 1), clamp((py - oy) / (view.height * s), 0, 1)];
}

let drawQueued = false;
function draw() {
  if (drawQueued) return;
  drawQueued = true;
  requestAnimationFrame(() => {
    drawQueued = false;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.fillStyle = "#000"; ctx.fillRect(0, 0, canvas.width, canvas.height);
    if (!bitmap || !view) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const s = scale();
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = zoom > 1.5 ? "medium" : "high";
    ctx.drawImage(bitmap, ox, oy, view.width * s, view.height * s);
    if (cursor) drawCursor(ox + cursor[0] * view.width * s, oy + cursor[1] * view.height * s);
  });
}
function drawCursor(x, y) {
  const k = S.mode === "trackpad" ? 1.15 : 0.9;
  ctx.save();
  ctx.translate(x, y); ctx.scale(k, k);
  ctx.beginPath();
  ctx.moveTo(0, 0); ctx.lineTo(0, 17); ctx.lineTo(4.5, 13); ctx.lineTo(7.5, 20); ctx.lineTo(10.5, 19);
  ctx.lineTo(7.5, 12); ctx.lineTo(13, 12); ctx.closePath();
  ctx.fillStyle = "#fff"; ctx.strokeStyle = "#000"; ctx.lineWidth = 1.4; ctx.lineJoin = "round";
  ctx.shadowColor = "#0008"; ctx.shadowBlur = 3;
  ctx.fill(); ctx.shadowBlur = 0; ctx.stroke();
  ctx.restore();
}

// ------------------------------------------------------------------ gestures
// Trackpad mode: 1-finger drag = move pointer, tap = click, 2-finger tap = right-click,
//   long-press then drag = click-and-drag, 2-finger drag = scroll, pinch = zoom.
// Touch mode: tap = click where you tap, long-press = drag from there, 2-finger tap = right-click
//   at that spot, 1-finger drag = pan (when zoomed), 2-finger drag = scroll, pinch = zoom.
const stage = $("stage");
const pts = new Map();
let g = null;   // current gesture
const TAP_MS = 280, LONG_MS = 450, SLOP = 9;

stage.addEventListener("pointerdown", (e) => {
  if (!view) return;
  stage.setPointerCapture(e.pointerId);
  const r = stage.getBoundingClientRect();
  const p = { x: e.clientX - r.left, y: e.clientY - r.top, t: performance.now() };
  pts.set(e.pointerId, { ...p, sx: p.x, sy: p.y, lx: p.x, ly: p.y });
  $("status").classList.add("faded");

  if (pts.size === 1) {
    g = { kind: "pending", t0: p.t, x0: p.x, y0: p.y, maxPts: 1 };
    g.long = setTimeout(() => {
      if (g && g.kind === "pending") {
        g.kind = "drag"; haptic(25);
        if (S.mode === "touch") { const [nx, ny] = toNorm(p.x, p.y); setLocalCursor(nx, ny); send({ t: "move", x: nx, y: ny }); }
        send({ t: "btn", b: "left", a: "down" });
      }
    }, LONG_MS);
  } else if (pts.size === 2 && g && (g.kind === "pending" || g.kind === "move")) {
    clearTimeout(g.long);
    const [a, b] = [...pts.values()];
    g = {
      kind: "two", t0: g.t0, maxPts: 2, moved: false,
      d0: Math.hypot(a.x - b.x, a.y - b.y), m0: { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 },
      z0: zoom, ox0: ox, oy0: oy, scrollAcc: 0, scrollAccX: 0, lastMid: null,
    };
  } else if (g) {
    g.maxPts = Math.max(g.maxPts, pts.size);
  }
});

stage.addEventListener("pointermove", (e) => {
  const p0 = pts.get(e.pointerId);
  if (!p0 || !g) return;
  const r = stage.getBoundingClientRect();
  const x = e.clientX - r.left, y = e.clientY - r.top, now = performance.now();
  const dx = x - p0.lx, dy = y - p0.ly, dt = Math.max(1, now - (p0.lt || now - 16));
  p0.lx = x; p0.ly = y; p0.lt = now; p0.x = x; p0.y = y;

  if (g.kind === "pending" && Math.hypot(x - g.x0, y - g.y0) > SLOP) { clearTimeout(g.long); g.kind = "move"; }

  if (g.kind === "move" || g.kind === "drag") {
    if (S.mode === "trackpad") {
      relMove(dx, dy, dt);
    } else if (g.kind === "drag") {
      const [nx, ny] = toNorm(x, y); setLocalCursor(nx, ny); send({ t: "move", x: nx, y: ny });
    } else { // touch mode pan
      ox += dx; oy += dy; constrain(); draw();
    }
  } else if (g.kind === "two" && pts.size >= 2) {
    const [a, b] = [...pts.values()];
    const d = Math.hypot(a.x - b.x, a.y - b.y), m = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
    if (!g.moved) {
      if (Math.abs(d / g.d0 - 1) > 0.12) { g.moved = "pinch"; }
      else if (Math.hypot(m.x - g.m0.x, m.y - g.m0.y) > 12) { g.moved = "scroll"; g.lastMid = m; }
    }
    if (g.moved === "pinch") {
      const nz = clamp(g.z0 * d / g.d0, 1, 8);
      // keep the content point under the initial midpoint under the current midpoint
      const cx = (g.m0.x - g.ox0) / g.z0, cy = (g.m0.y - g.oy0) / g.z0;
      zoom = nz; ox = m.x - cx * nz; oy = m.y - cy * nz;
      zoomPreset = zoom > 1.01 ? "custom" : "fit";
      constrain(); draw();
    } else if (g.moved === "scroll") {
      const sdy = m.y - g.lastMid.y, sdx = m.x - g.lastMid.x; g.lastMid = m;
      const dir = S.natural ? 1 : -1;
      g.scrollAcc += sdy * dir; g.scrollAccX += sdx * dir;
      const STEP = 22;
      const sy = Math.trunc(g.scrollAcc / STEP), sx = Math.trunc(g.scrollAccX / STEP);
      if (sy || sx) {
        g.scrollAcc -= sy * STEP; g.scrollAccX -= sx * STEP;
        send({ t: "scroll", dx: -sx, dy: sy });
      }
    }
  }
});

function endPointer(e) {
  const p0 = pts.get(e.pointerId);
  if (!p0) return;
  pts.delete(e.pointerId);
  if (!g) return;
  const dur = performance.now() - g.t0;
  if (pts.size > 0) return; // wait until all fingers are up
  clearTimeout(g.long);
  if (g.kind === "pending" && dur < TAP_MS + 200) {
    if (S.mode === "trackpad") send({ t: "btn", b: "left", a: "click" });
    else { const [nx, ny] = toNorm(p0.x, p0.y); setLocalCursor(nx, ny); send({ t: "btn", b: "left", a: "click", x: nx, y: ny }); }
    haptic(8);
  } else if (g.kind === "drag") {
    send({ t: "btn", b: "left", a: "up" });
  } else if (g.kind === "two" && !g.moved && dur < 400) {
    if (g.maxPts >= 3) send({ t: "btn", b: "middle", a: "click" });
    else if (S.mode === "touch") {
      const [nx, ny] = toNorm(g.m0.x, g.m0.y); setLocalCursor(nx, ny);
      send({ t: "btn", b: "right", a: "click", x: nx, y: ny });
    } else send({ t: "btn", b: "right", a: "click" });
    haptic(15);
  } else if (g.kind === "two" && g.moved === "pinch") {
    sendDim();
    $("zoomBtn").classList.toggle("on", zoom > 1.01);
    $("zoomBtn").querySelector("span").textContent = zoom > 1.01 ? Math.round(zoom * 10) / 10 + "×" : "Fit";
  }
  g = null;
}
stage.addEventListener("pointerup", endPointer);
stage.addEventListener("pointercancel", endPointer);
stage.addEventListener("contextmenu", (e) => e.preventDefault());
// desktop browser convenience: wheel = scroll
stage.addEventListener("wheel", (e) => { e.preventDefault(); send({ t: "scroll", dx: 0, dy: -Math.sign(e.deltaY) * 2 }); }, { passive: false });

let tapPlacedUntil = 0;  // touch mode: briefly trust where the finger put the pointer
function setLocalCursor(nx, ny, absolute = true) {
  cursor = [nx, ny]; cursorLocalUntil = Date.now() + 400;
  if (absolute) tapPlacedUntil = Date.now() + 300;
  followCursor(); draw();
}
function relMove(dx, dy, dt) {
  if (!view) return;
  const speed = Math.hypot(dx, dy) / dt;                 // px per ms
  const accel = 1 + Math.min(1.5, speed * 0.5);
  const k = S.speed * accel;
  const s = view.width * scale();
  const ndx = dx * k / s, ndy = dy * k / (view.height * scale());
  if (cursor) setLocalCursor(clamp(cursor[0] + ndx, 0, 1), clamp(cursor[1] + ndy, 0, 1), false);
  const seq = ++moveSeq;
  pendingMoves.push({ seq, dx: ndx, dy: ndy });
  if (pendingMoves.length > 300) pendingMoves.shift();
  send({ t: "rel", dx: ndx, dy: ndy, seq });
}

// ------------------------------------------------------------------ keyboard
const kb = $("kbInput");
const SENT = "  ";   // sentinel so Backspace on "empty" still produces an input event
let kbPrev = SENT, composing = false;
function resetKb() { kb.value = SENT; kbPrev = SENT; try { kb.setSelectionRange(SENT.length, SENT.length); } catch {} }
resetKb();

kb.addEventListener("compositionstart", () => composing = true);
kb.addEventListener("compositionend", () => { composing = false; onKbInput(); });
kb.addEventListener("input", () => onKbInput());
kb.addEventListener("keydown", (e) => {
  const special = { ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right", Escape: "esc", Tab: "tab" };
  if (special[e.key]) { e.preventDefault(); pressKey(special[e.key]); }
});
function onKbInput() {
  const cur = kb.value;
  let p = 0; while (p < kbPrev.length && p < cur.length && kbPrev[p] === cur[p]) p++;
  const removed = kbPrev.length - p, added = cur.slice(p);
  for (let i = 0; i < removed; i++) pressKey("backspace");
  if (added) {
    const parts = added.split("\n");
    parts.forEach((part, i) => {
      if (part) typeText(part);
      if (i < parts.length - 1) pressKey("enter");
    });
  }
  kbPrev = cur;
  if (!composing && (cur.length > 40 || !cur.startsWith(SENT) || added.includes("\n"))) resetKb();
}
function typeText(text) {
  const mods = activeMods();
  if (mods.length) { for (const ch of text) send({ t: "key", k: ch.toLowerCase(), mods }); releaseMods(); }
  else send({ t: "text", s: text });
}
function pressKey(k) { send({ t: "key", k, mods: activeMods() }); releaseMods(); }

let kbOpen = false;
function toggleKeyboard() {
  if (kbOpen) { kb.blur(); return; }
  kb.style.pointerEvents = "auto"; resetKb(); kb.focus({ preventScroll: true });
}
kb.addEventListener("focus", () => { kbOpen = true; tb("keyboard").classList.add("on"); });
kb.addEventListener("blur", () => { kbOpen = false; kb.style.pointerEvents = "none"; tb("keyboard").classList.remove("on"); });

// ---- special keys bar with sticky modifiers (tap = once, double-tap = lock)
const MODS = [["ctrl", "Ctrl"], ["alt", "Alt"], ["shift", "Shift"], ["cmd", "Win/⌘"]];
const modState = {}; // name -> 0 off | 1 once | 2 locked
const KEYS = [
  ["esc", "Esc"], ["tab", "Tab"], ["enter", "⏎"], ["backspace", "⌫"], ["delete", "Del"],
  ["left", "←"], ["up", "↑"], ["down", "↓"], ["right", "→"], ["home", "Home"], ["end", "End"],
  ["page_up", "PgUp"], ["page_down", "PgDn"], ["space", "Space"],
  ...Array.from({ length: 12 }, (_, i) => ["f" + (i + 1), "F" + (i + 1)]), ["print_screen", "PrtSc"],
];
const SHORTCUTS = () => {
  const mac = info && info.platform === "Darwin";
  const C = mac ? "cmd" : "ctrl";
  return [
    ["Copy", ["c", [C]]], ["Paste", ["v", [C]]], ["Cut", ["x", [C]]], ["Undo", ["z", [C]]],
    ["Select all", ["a", [C]]], ["Save", ["s", [C]]], ["Find", ["f", [C]]],
    mac ? ["App switch", ["tab", ["cmd"]]] : ["App switch", ["tab", ["alt"]]],
    mac ? ["Mission Ctrl", ["up", ["ctrl"]]] : ["Desktop", ["d", ["cmd"]]],
    mac ? ["Spotlight", ["space", ["cmd"]]] : ["Start", ["cmd", []]],
    mac ? ["Force quit", ["esc", ["cmd", "alt"]]] : ["Task Mgr", ["esc", ["ctrl", "shift"]]],
    ["Close", mac ? ["w", ["cmd"]] : ["f4", ["alt"]]],
  ];
};
function buildKeys() {
  const modRow = $("modRow"), keyRow = $("keyRow");
  modRow.innerHTML = ""; keyRow.innerHTML = "";
  for (const [k, label] of MODS) {
    const b = el("button", "key", label); b.dataset.mod = k;
    let lastTap = 0;
    b.onclick = () => {
      const now = Date.now();
      modState[k] = now - lastTap < 350 ? 2 : (modState[k] ? 0 : 1);
      lastTap = now; paintMods(); haptic(6);
    };
    modRow.appendChild(b);
  }
  const pw = el("button", "key sc", "🔑 Password");
  pw.onclick = () => typeSavedPassword(false);
  modRow.appendChild(pw);
  if (info.unlock_service) {
    const cad = el("button", "key sc", "Ctrl+Alt+Del");
    cad.onclick = () => api("/api/cad", { method: "POST", body: "{}" }).catch((e) => toast(e.message));
    modRow.appendChild(cad);
  }
  for (const [label, [k, mods]] of SHORTCUTS()) {
    const b = el("button", "key sc", label);
    b.onclick = () => { send({ t: "key", k, mods }); haptic(6); };
    modRow.appendChild(b);
  }
  for (const [k, label] of KEYS) {
    const b = el("button", "key", label);
    b.onclick = () => { pressKey(k); haptic(6); };
    keyRow.appendChild(b);
  }
}
function activeMods() { return Object.keys(modState).filter((k) => modState[k]); }
function releaseMods() { for (const k in modState) if (modState[k] === 1) modState[k] = 0; paintMods(); }
function paintMods() {
  document.querySelectorAll("[data-mod]").forEach((b) => {
    b.classList.toggle("on", modState[b.dataset.mod] === 1);
    b.classList.toggle("locked", modState[b.dataset.mod] === 2);
  });
}
function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }

// ------------------------------------------------------------------ computer sign-in (saved OS password)
let locked = false;
function setLocked(v) {
  if (v === locked) return;
  locked = v;
  $("lockBar").classList.toggle("hidden", !v);
  if (v) $("unlockBtn").textContent = info && info.signin && info.signin.saved ? "Unlock" : "Save password to unlock";
}
async function typeSavedPassword(unlock) {
  if (!info.signin || !info.signin.saved) { openSettings(); $("osUser").focus(); toast("Save your computer's password first"); return; }
  try {
    await api("/api/signin/type", { method: "POST", body: JSON.stringify({ unlock, enter: true }) });
    toast(unlock ? "Unlocking…" : "Password typed"); haptic(12);
  } catch (e) { toast(e.message); }
}
$("unlockBtn").onclick = () => typeSavedPassword(true);

async function refreshSignin() {
  try {
    const s = await api("/api/signin");
    info.signin = s; info.autologon = s.autologon;
    const isWin = info.platform === "Windows";
    $("signinTitle").textContent = isWin ? "Windows sign-in" : info.platform === "Darwin" ? "Mac sign-in" : "Computer sign-in";
    $("signinState").textContent = s.saved
      ? `✓ Saved${s.username ? " for " + s.username : ""} · protected by ${s.protected_by}`
      : s.unreadable ? "⚠ The saved sign-in can't be decrypted any more. Save it again." : "Nothing saved yet.";
    if (s.username && !$("osUser").value) $("osUser").value = s.username;
    $("signinClear").classList.toggle("hidden", !s.saved);
    $("autologonBox").classList.toggle("hidden", !s.autologon.supported);
    $("setAutologon").checked = s.autologon.enabled;
    $("setAutologon").disabled = !s.saved || !s.autologon.admin;
    $("autologonNote").textContent = !s.autologon.admin
      ? "PocketDesk needs to run as administrator to change this (use autostart\\windows-install.bat or the unlock service)."
      : "Needs your real Windows / Microsoft account password (not a PIN). Asks for your PocketDesk password above.";
  } catch (e) { $("signinState").textContent = e.message; }
}
$("signinSave").onclick = async () => {
  $("signinMsg").textContent = "";
  try {
    const d = await api("/api/signin", { method: "POST", body: JSON.stringify({
      username: $("osUser").value.trim(), password: $("osPass").value, pocketdesk_password: $("osConfirm").value }) });
    $("osPass").value = ""; $("osConfirm").value = "";
    $("signinMsg").textContent = "Saved ✓ (" + d.protected_by + ")";
    refreshSignin();
  } catch (e) { $("signinMsg").textContent = e.message; }
};
$("signinClear").onclick = async () => {
  if (!confirm("Remove the saved sign-in from your computer?")) return;
  try { await api("/api/signin", { method: "DELETE" }); $("osUser").value = ""; refreshSignin(); $("signinMsg").textContent = "Removed"; }
  catch (e) { $("signinMsg").textContent = e.message; }
};
$("setAutologon").onchange = async (e) => {
  const enabled = e.target.checked;
  if (!$("osConfirm").value) { e.target.checked = !enabled; $("signinMsg").textContent = "Enter your PocketDesk password above to change this."; $("osConfirm").focus(); return; }
  try {
    await api("/api/signin/autologon", { method: "POST", body: JSON.stringify({ enabled, pocketdesk_password: $("osConfirm").value }) });
    $("osConfirm").value = "";
    $("signinMsg").textContent = enabled ? "Windows will now sign in automatically after a restart ✓" : "Automatic sign-in turned off";
  } catch (err) { e.target.checked = !enabled; $("signinMsg").textContent = err.message; }
  refreshSignin();
};

// ------------------------------------------------------------------ toolbar
const tb = (act) => document.querySelector(`#toolbar [data-act="${act}"]`);
document.querySelectorAll("#toolbar button").forEach((b) => b.addEventListener("click", () => {
  haptic(5);
  const act = b.dataset.act;
  if (act === "mode") { save("mode", S.mode === "trackpad" ? "touch" : "trackpad"); updateModeBtn(); draw(); toast(S.mode === "trackpad" ? "Trackpad: drag to move the pointer, tap to click" : "Touch: tap exactly where you want to click"); }
  else if (act === "keyboard") toggleKeyboard();
  else if (act === "keys") {
    if (!$("keysBar").dataset.built) { buildKeys(); $("keysBar").dataset.built = 1; }
    const open = $("keysBar").classList.toggle("hidden") === false;
    b.classList.toggle("on", open);
    // shrink the screen area so the keys bar never hides part of the desktop
    $("stage").style.bottom = open ? `calc(var(--tb) + var(--safe-b) + ${$("keysBar").offsetHeight}px)` : "";
    resizeCanvas();
  }
  else if (act === "zoom") applyZoomPreset({ fit: "fill", fill: "follow", follow: "fit", custom: "fit" }[zoomPreset]);
  else if (act === "apps") openApps();
  else if (act === "power") openPower();
  else if (act === "settings") openSettings();
}));
function updateModeBtn() {
  const b = $("modeBtn");
  b.querySelector("span").textContent = S.mode === "trackpad" ? "Trackpad" : "Touch";
  b.querySelector("svg").innerHTML = S.mode === "trackpad"
    ? '<rect x="3" y="4" width="18" height="14" rx="2"/><path d="M3 14h18M12 14v4"/>'
    : '<path d="M9 11V5a2 2 0 0 1 4 0v6M13 10a2 2 0 0 1 4 0v4a7 7 0 0 1-7 7h-.5a6 6 0 0 1-5-2.7L3 15.5a1.8 1.8 0 0 1 3-2l3 3.5"/>';
}

// ------------------------------------------------------------------ sheets
function openSheet(id) {
  closeSheets(true);
  $("toast").classList.add("hidden");
  $("scrim").classList.remove("hidden"); $(id).classList.remove("hidden");
}
function closeSheets(keepScrim) {
  document.querySelectorAll(".sheet").forEach((s) => s.classList.add("hidden"));
  if (!keepScrim) $("scrim").classList.add("hidden");
}
$("scrim").onclick = () => closeSheets();
document.querySelectorAll("[data-close]").forEach((b) => b.onclick = () => closeSheets());

// ---- apps (window-at-a-time mode)
async function openApps() {
  openSheet("sheet-apps");
  const chips = $("monitorChips"); chips.innerHTML = "";
  (info.monitors || []).forEach((m, i) => {
    const c = el("button", "chip" + (S.monitor === i + 1 && !windowMode ? " on" : ""), `Screen ${i + 1} · ${m.width}×${m.height}`);
    c.onclick = () => { save("monitor", i + 1); send({ t: "cfg", monitor: i + 1 }); setWindowMode(null, true); closeSheets(); };
    chips.appendChild(c);
  });
  const list = $("appList");
  if (!info.windows) {
    list.innerHTML = `<p class="muted small">Window switching isn't available on this computer${info.platform === "Linux" ? " (install wmctrl)" : info.platform === "Darwin" ? " (pip install pyobjc-framework-Quartz)" : ""}.</p>`;
    return;
  }
  list.innerHTML = '<p class="muted small">Loading…</p>';
  try {
    const { windows } = await api("/api/windows");
    list.innerHTML = "";
    if (!windows.length) list.innerHTML = '<p class="muted small">No windows found.</p>';
    for (const w of windows) {
      const b = el("button", windowMode && windowMode.id === w.id ? "on" : "");
      b.appendChild(el("b", null, w.title));
      b.appendChild(el("span", null, `${w.app ? w.app + " · " : ""}${w.width}×${w.height}`));
      b.onclick = () => { send({ t: "window", id: w.id, maximize: true }); setWindowMode(w); closeSheets(); };
      list.appendChild(b);
    }
  } catch (e) { list.innerHTML = `<p class="error">${e.message}</p>`; }
}
function setWindowMode(w, silent) {
  windowMode = w;
  if (!w && !silent) send({ t: "window", id: null });
  $("exitWindow").classList.toggle("hidden", !w);
  $("windowName").textContent = w ? (w.app || w.title).slice(0, 28) : "";
  applyZoomPreset("fit", true);
}
$("exitWindow").onclick = () => setWindowMode(null);

// ---- power
const PWR = {
  shutdown: ["Shut down", '<path d="M12 2v10M18.4 6.6a9 9 0 1 1-12.8 0"/>', "red", true],
  restart: ["Restart", '<path d="M21 12a9 9 0 1 1-3-6.7L21 8M21 3v5h-5"/>', "", true],
  sleep: ["Sleep", '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>', "", false],
  hibernate: ["Hibernate", '<path d="M12 2v20M2 12h20M5 5l14 14M19 5L5 19"/>', "", false],
  lock: ["Lock", '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>', "", true],
  logout: ["Sign out", '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/>', "", true],
};
function openPower() {
  openSheet("sheet-power");
  const grid = $("powerGrid"); grid.innerHTML = "";
  for (const a of ["shutdown", "restart", "sleep", "hibernate", "lock", "logout"]) {
    if (!info.power.includes(a)) continue;
    const [label, icon, cls] = PWR[a];
    const b = el("button", "pbtn " + cls); b.innerHTML = `<svg viewBox="0 0 24 24">${icon}</svg>`; b.appendChild(el("span", null, label));
    b.onclick = () => confirmPower(a, label);
    grid.appendChild(b);
  }
  if (info.can_unlock) {
    const ub = el("button", "pbtn"); ub.innerHTML = '<svg viewBox="0 0 24 24"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 7.8-1.3"/></svg>';
    ub.appendChild(el("span", null, "Unlock")); ub.appendChild(el("small", null, info.signin && info.signin.saved ? "types saved password" : "save password first"));
    ub.onclick = () => { closeSheets(); typeSavedPassword(true); };
    grid.appendChild(ub);
  }
  const wake = el("button", "pbtn green"); wake.innerHTML = '<svg viewBox="0 0 24 24"><path d="M12 2v10M18.4 6.6a9 9 0 1 1-12.8 0"/></svg>';
  wake.appendChild(el("span", null, "Power on")); wake.appendChild(el("small", null, S.relay ? "via wake relay" : "set up relay first"));
  wake.onclick = () => S.relay ? wakeHost() : openSettings();
  grid.appendChild(wake);
  $("powerNote").textContent = info.can_unlock ? ""
    : info.platform === "Windows"
      ? "To unlock Windows from your phone, install the PocketDesk unlock service (see README)."
      : "macOS doesn't let apps control its lock screen, so unlock your Mac in person.";
}
function confirmPower(a, label) {
  openSheet("sheet-confirm");
  $("confirmTitle").textContent = label + "?";
  const msgs = {
    shutdown: S.relay ? "You can power it back on with the wake relay." : "You won't be able to turn it back on remotely until a wake relay is set up.",
    restart: "PocketDesk reconnects once your computer is back and signed in.",
    lock: info.can_unlock ? "Unlock it again from Power → Unlock." : info.platform === "Windows"
      ? "Windows won't let PocketDesk see the lock screen unless the unlock service is installed (see README), so you'd need to unlock it in person."
      : "You'll need to unlock it in person.",
    logout: "Unsaved work in open apps may be lost.",
  };
  $("confirmMsg").textContent = msgs[a] || "";
  $("confirmYes").textContent = label + " now";
  $("confirmYes").onclick = () => { closeSheets(); doPower(a); };
}
async function doPower(a) {
  try {
    await api("/api/power", { method: "POST", body: JSON.stringify({ action: a }) });
    toast(PWR[a][0] + " sent");
    if (["shutdown", "sleep", "hibernate"].includes(a)) setTimeout(goOffline, 4000);
  } catch (e) { toast(e.message); }
}

// ---- settings
function openSettings() {
  openSheet("sheet-settings");
  $("setQuality").value = String(S.quality);
  $("setFps").value = String(S.fps);
  $("setSpeed").value = S.speed;
  $("setNatural").checked = S.natural;
  $("setRelay").value = S.relay;
  $("macHint").textContent = info && info.mac ? `This computer's MAC address: ${info.mac}` : "";
  $("relayLinkStatus").textContent = S.relayToken ? "Relay linked ✓" : "";
  $("logoutBtn").classList.toggle("hidden", !token);
  $("signinMsg").textContent = "";
  if (token && info) refreshSignin();
}
$("setQuality").onchange = (e) => { const v = e.target.value === "auto" ? "auto" : +e.target.value; save("quality", v); send({ t: "cfg", quality: v }); };
$("setFps").onchange = (e) => { save("fps", +e.target.value); send({ t: "cfg", fps: +e.target.value }); };
$("setSpeed").oninput = (e) => save("speed", +e.target.value);
$("setNatural").onchange = (e) => save("natural", e.target.checked);
$("relayLogin").onclick = async () => {
  const url = $("setRelay").value.trim().replace(/\/+$/, "");
  if (!url) { save("relay", ""); save("relayToken", ""); $("relayLinkStatus").textContent = "Relay removed"; return; }
  const pw = prompt("Wake relay password");
  if (pw == null) return;
  try {
    const r = await fetch(url + "/api/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ password: pw }) });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "Login failed");
    save("relay", url); save("relayToken", d.token);
    $("relayLinkStatus").textContent = "Relay linked ✓";
  } catch (e) {
    $("relayLinkStatus").textContent = (e.message === "Failed to fetch" || e.name === "TypeError")
      ? "Couldn't reach the relay. Check the address (it must be https:// if this page is)." : e.message;
  }
};

// ------------------------------------------------------------------ offline + Wake-on-LAN
function goOffline() {
  if (ws) { ws.onclose = null; ws.close(); wsOpen = false; }
  closeSheets(); show("offline");
  $("wakeBtn").classList.toggle("hidden", !S.relay);
  $("offlineMsg").textContent = S.relay
    ? "It may be shut down, asleep, or disconnected. Tap Power on to wake it."
    : "It may be shut down, asleep, or disconnected. Set up a wake relay to power it on remotely.";
  pollOffline();
}
async function relayFetch(path, opts = {}) {
  const r = await fetch(S.relay + path, { ...opts, headers: { "Content-Type": "application/json", Authorization: "Bearer " + S.relayToken } });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || r.statusText);
  return d;
}
async function pollOffline() {
  clearTimeout(offlineTimer);
  if ($("offline").classList.contains("hidden")) return;
  try {
    const r = await fetch("/api/info", { headers: { Authorization: "Bearer " + token } });
    if (r.ok) { toast("Your computer is back online"); start(); return; }
  } catch {}
  if (S.relay) {
    try {
      const st = await relayFetch("/api/status");
      $("relayStatus").textContent = st.online ? "Relay: computer is on — waiting for PocketDesk to start…" : "Relay: computer is off";
    } catch (e) { $("relayStatus").textContent = "Relay unreachable: " + e.message; }
  }
  offlineTimer = setTimeout(pollOffline, 4000);
}
async function wakeHost() {
  try {
    await relayFetch("/api/wake", { method: "POST", body: "{}" });
    toast("Wake signal sent — this can take a minute", 4000);
    haptic(30);
    if (!$("viewer").classList.contains("hidden")) goOffline();
    $("offlineTitle").textContent = "Waking up…";
  } catch (e) { toast("Wake failed: " + e.message, 4000); }
}
$("wakeBtn").onclick = wakeHost;
$("retryBtn").onclick = () => { $("offlineTitle").textContent = "Computer is offline"; start(); };
$("offlineSettings").onclick = openSettings;

// ------------------------------------------------------------------ PWA
if ("serviceWorker" in navigator && window.isSecureContext) navigator.serviceWorker.register("sw.js").catch(() => {});

start();
})();
