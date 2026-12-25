/* PocketDesk mobile client */
(() => {
"use strict";

const $ = (id) => document.getElementById(id);
const store = {
  get(k, d) { try { const v = localStorage.getItem("pd." + k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { localStorage.setItem("pd." + k, JSON.stringify(v)); },
  del(k) { localStorage.removeItem("pd." + k); },
};

// a computer with a mouse or touchpad (touchscreen laptops included), not a phone or tablet
const IS_PHONE = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent)
  || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);   // iPads say they're Macs
const HAS_MOUSE = !IS_PHONE && matchMedia("(any-pointer: fine)").matches;
const S = {                        // persisted settings
  quality: store.get("quality", "auto"),
  fps: store.get("fps", 20),
  speed: store.get("speed", 1.0),
  natural: store.get("natural", true),
  autoKb: store.get("autoKb", true),
  clipSync: store.get("clipSync", true), // copy on one, paste on the other   // open the keyboard by itself when a tap lands in a text box
  // a computer with a mouse starts in desktop mode; phones and tablets in trackpad mode
  mode: store.get("mode", HAS_MOUSE ? "desktop" : "trackpad"),
  monitor: store.get("monitor", 1),
  relay: store.get("relay", ""),
  relayToken: store.get("relayToken", ""),
};
const save = (k, v) => { S[k] = v; store.set(k, v); };

// ---- looks: Day, Dark, Night, or by the clock; and a colour scheme
const mins = (hhmm) => { const [h, m] = String(hhmm || "0:0").split(":").map(Number); return (h || 0) * 60 + (m || 0); };
function lookNow() {
  const look = store.get("look", "dark");
  if (look !== "clock") return look;
  const d = new Date(), now = d.getHours() * 60 + d.getMinutes();
  const day = mins(store.get("dayFrom", "07:00")), night = mins(store.get("nightFrom", "19:00"));
  const isDay = day <= night ? now >= day && now < night : now >= day || now < night;
  return isDay ? "day" : "night";
}
let themeStage = "#000", themeAccent = "#4c8dff";
function applyTheme() {
  const root = document.documentElement;
  root.dataset.look = lookNow(); root.dataset.accent = store.get("accent", "blue");
  const cs = getComputedStyle(root);
  themeStage = cs.getPropertyValue("--stage").trim() || "#000";
  themeAccent = cs.getPropertyValue("--accent-base").trim() || "#4c8dff";
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = cs.getPropertyValue("--bg").trim() || "#0b0d12";
  try { draw(); } catch {}   // (at startup the screen isn't set up yet)
}
applyTheme();
setInterval(() => { if (store.get("look", "dark") === "clock" && document.documentElement.dataset.look !== lookNow()) applyTheme(); }, 30000);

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
let lastTap = null;                                // where you last tapped (normalized), to keep in sight while typing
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
  const ctl = new AbortController();
  const timer = opts.timeout && setTimeout(() => ctl.abort(), opts.timeout);
  let r;
  try {
    r = await fetch(path, {
      ...opts, signal: ctl.signal,
      headers: { "Content-Type": "application/json", Authorization: "Bearer " + token, ...(opts.headers || {}) },
    });
  } catch (e) {
    throw new Error(ctl.signal.aborted ? "Your computer didn't answer in time. Try again." : "Can't reach your computer.");
  } finally { clearTimeout(timer); }
  if (r.status === 401 && path !== "/api/login") { setToken(""); if (ws) { ws.onclose = null; ws.close(); } start(); throw new Error("Signed out"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || r.statusText);
  return data;
}
const haptic = (ms = 10) => navigator.vibrate && navigator.vibrate(ms);
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));

// keep layout in sync with the on-screen keyboard
// (if the browser slides the page up for the keyboard instead of resizing it, follow the slide)
let lastVh = 0;
function syncViewport() {
  const vv = window.visualViewport;
  const h = vv ? vv.height : window.innerHeight;
  document.documentElement.style.setProperty("--vh", h + "px");
  document.documentElement.style.setProperty("--vt", (vv ? Math.max(0, vv.offsetTop) : 0) + "px");
  const shrank = lastVh && h < lastVh * 0.85;   // the keyboard opened
  const grew = lastVh && h > lastVh * 1.15;     // ...or closed
  lastVh = h;
  if (shrank && kbOpen) kbShown = true;
  // the keyboard was put away (back button, its own hide key): stop typing too, so Type shows off
  // and one press brings it back
  if (grew && kbShown && kbOpen) kb.blur();
  resizeCanvas();
  // keep what you're typing in sight: the spot you last tapped (usually the text box)
  const spot = S.mode === "trackpad" ? cursor : lastTap;
  if (shrank && kbOpen && spot && view && zoom > 1.01) {
    const s = scale();
    ox = stageW / 2 - spot[0] * view.width * s;
    oy = stageH * 0.6 - spot[1] * view.height * s;
    constrain(); draw();
  }
}
(window.visualViewport || window).addEventListener("resize", syncViewport);
if (window.visualViewport) window.visualViewport.addEventListener("scroll", syncViewport);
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
    start().then(handleShared);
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
    info = await api("/api/info", { timeout: 8000 });
  } catch (e) {
    if (token) goOffline(e);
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
  ws.onopen = async () => {
    const canVideo = (await h264Ready) && store.get("engine", "video") === "video";
    wsOpen = true;
    lastDimSent = wantedDim();
    resetDecoder();
    const video = store.get("videoMode", false);
    ws.send(JSON.stringify({ t: "auth", token, monitor: S.monitor, quality: S.quality, video,
      fps: video ? (canVideo ? 60 : 30) : S.fps, dim: lastDimSent, codecs: canVideo ? ["h264"] : [], clip: S.clipSync }));
    setStatus(info.hostname, "ok");
  };
  ws.onmessage = onMessage;
  ws.onclose = (e) => {
    wsOpen = false;
    clipConnLost();
    // signed out only when the computer says the sign-in is no longer valid; not when this phone
    // was paused in the background and didn't finish connecting in time (an older computer used
    // the same code for that, with "auth required")
    if (e.code === 4001 && e.reason !== "auth required") { logout(); return; }
    setStatus("Reconnecting…", "bad");
    reconnectTimer = setTimeout(reconnectWhenVisible, 1500);
  };
}
async function reconnectWhenVisible() {
  if (document.hidden) {   // in the background: connect when you come back, not while paused
    document.addEventListener("visibilitychange", reconnectWhenVisible, { once: true });
    return;
  }
  if (wsOpen || (ws && ws.readyState === 0) || !$("login").classList.contains("hidden")) return;
  try { info = await api("/api/info", { timeout: 8000 }); connect(); } catch { goOffline(); }
}
const INPUT_TYPES = new Set(["touch", "btn", "move", "rel", "scroll", "scroll.smooth", "key", "text"]);
let interactUntil = 0;   // while you're touching or typing, show frames at once instead of smoothing
function send(obj) {
  if (!wsOpen) return;
  if (INPUT_TYPES.has(obj.t) && !(obj.t === "key" && !obj.k)) {
    if (performance.now() > interactUntil) flushPlayout();
    interactUntil = performance.now() + 2000;
  }
  ws.send(JSON.stringify(obj));
}

// ------------------------------------------------------------------ smooth video (H.264 via WebCodecs)
// The PC sends H.264 video when the phone can decode it; otherwise separate JPEG pictures.
const h264Ready = (async () => {
  try {
    return !!window.VideoDecoder && (await VideoDecoder.isConfigSupported({ codec: "avc1.640028", optimizeForLatency: true })).supported;
  } catch { return false; }
})();
let streamCodec = "jpeg", decoder = null, decCodec = null, decMeta = [], keyAskedAt = 0;
function askKey() { if (Date.now() - keyAskedAt > 1000) { keyAskedAt = Date.now(); send({ t: "key" }); } }
function resetDecoder() {
  if (decoder) { try { decoder.close(); } catch {} }
  decoder = null; decCodec = null;
  if (decMeta.length) { send({ t: "ack", n: decMeta.length }); decMeta = []; }
  while (playQ.length) playQ.shift().frame.close();
}
function handleVideo(m, data) {
  const codec = m.codec || "avc1.640028";
  if (!decoder || decCodec !== codec || decoder.state === "closed") {
    if (!m.key) { send({ t: "ack", q: m.q }); askKey(); return; }  // can only start from a keyframe
    resetDecoder();
    decoder = new VideoDecoder({
      output: onVideoFrame,
      error: (e) => { console.warn("video decoder:", e); resetDecoder(); askKey(); },
    });
    decoder.configure({ codec, optimizeForLatency: true });
    decCodec = codec;
  }
  decMeta.push(m);
  try {
    decoder.decode(new EncodedVideoChunk({ type: m.key ? "key" : "delta", timestamp: Math.round(performance.now() * 1000), data }));
  } catch (e) { console.warn(e); resetDecoder(); askKey(); }
}
function onVideoFrame(frame) {
  const m = decMeta.shift();
  send({ t: "ack", q: m ? m.q : null });  // confirmed once decoded, so the PC never gets ahead of what this phone can decode
  if (m && m.ts < stillTs) { frame.close(); return; }   // older than the sharp still on screen
  if (store.get("videoMode", false) && m && m.ts) { bufferFrame(frame, m); return; }
  flushPlayout();
  showFrame(frame, m);
}
function showFrame(frame, m) {
  if (bitmap) bitmap.close();
  bitmap = frame;
  if (m) applyFrameMeta(m);
  draw();
}

// Video mode: a small playout buffer, like streaming apps use. Frames are shown at the pace the PC
// captured them, delayed just enough to cover recent Wi-Fi jitter (up to 0.35 s), so hiccups in
// the connection don't show up as stutter.
const playQ = [];
let offs = [], playDelay = 60, curDelay = 60, delayCalcAt = 0, pumping = false;
function bufferFrame(frame, m) {
  const now = performance.now(), off = now - m.ts;   // arrival time relative to capture (+ clock offset)
  offs.push({ t: now, off });
  while (offs.length && now - offs[0].t > 8000) offs.shift();
  if (now - delayCalcAt > 500) {
    // Wi-Fi stalls are rare but long, so cover the worst one of the last 8 seconds (max 0.35 s)
    delayCalcAt = now;
    let base = Infinity, worst = 0;
    for (const o of offs) base = Math.min(base, o.off);
    for (const o of offs) worst = Math.max(worst, o.off - base);
    playDelay = clamp(worst + 15, 30, 350);
    playQ.base = base;
  }
  if (playQ.base === undefined) playQ.base = off;
  playQ.push({ frame, m });
  while (playQ.length > 30) { const old = playQ.shift(); old.frame.close(); }
  if (!pumping) { pumping = true; requestAnimationFrame(pump); }
}
function pump() {
  const now = performance.now();
  let due = null;
  // interacting: no delay. Afterwards ease back to the smoothing delay a few ms per frame (unnoticeable)
  const want = now < interactUntil ? 0 : playDelay;
  curDelay = want < curDelay ? want : Math.min(want, curDelay + 3);
  while (playQ.length && playQ[0].m.ts + playQ.base + curDelay <= now) {
    if (due) due.frame.close();       // running behind: skip to the newest frame that's due
    due = playQ.shift();
  }
  if (due) showFrame(due.frame, due.m);
  if (playQ.length) requestAnimationFrame(pump); else pumping = false;
}
function flushPlayout() {
  if (!playQ.length) return;
  const last = playQ.pop();
  while (playQ.length) playQ.shift().frame.close();
  showFrame(last.frame, last.m);
}
function applyFrameMeta(m) {
  const changed = !view || Math.abs(view.width / view.height - m.view.width / m.view.height) > 0.01;
  view = m.view;
  if (!(Date.now() < tapPlacedUntil)) applyServerCursor(m.cursor, m.seq);
  if (changed) resetView();
  setLocked(!!m.locked);
  $("spinner").classList.add("hidden");
  frames++; lastRtt = m.rtt;
}

let jpegSeq = 0, jpegShown = 0, lastStats = null, stillTs = 0;
const ENCODERS = { h264_nvenc: "NVIDIA graphics", h264_qsv: "Intel graphics (Quick Sync)", h264_amf: "AMD graphics",
  h264_mf: "Windows Media Foundation", h264_videotoolbox: "Apple VideoToolbox", libx264: "the processor (x264)",
  "libx264-fast": "the processor (x264, fastest setting)" };
const CONVS = { opencv: " with OpenCV", pyav: " without OpenCV", installing: ", installing OpenCV…" };
function showStreamInfo() {
  const el = $("streamInfo"), m = lastStats;
  if (!el) return;
  if (!m || m.codec !== "h264") { el.textContent = streamCodec === "h264" ? "" : "Now: pictures (JPEG)."; return; }
  let size = m.size ? `${m.size[0]}×${m.size[1]}` : "";
  if (m.size && m.screen) size += Math.max(...m.size) >= Math.max(...m.screen) - 2 ? " (the screen's full resolution)" : ` (screen is ${m.screen[0]}×${m.screen[1]}${m.full_note ? "; " + m.full_note + ", sharp when still" : ""})`;
  el.textContent = `Now: H.264 ${size} at up to ${m.fps} fps, encoded by ${ENCODERS[m.encoder] || m.encoder || "…"}${m.enc_note ? ` (Intel encoder not used: ${m.enc_note})` : ""}, ` +
    (m.capture === "gpu"
      ? `captured + resized on the graphics chip · capture ${m.cap_ms} ms + encode ${m.enc_ms} ms per frame · `
      : `captured with ${m.capture === "dxgi" ? "DXGI" : "GDI"}${m.gpu_note ? ` (graphics chip not used: ${m.gpu_note})` : ""} · capture ${m.cap_ms} ms + encode ${m.enc_ms} ms${m.scale_ms != null ? ` (resize ${m.scale_ms}${CONVS[m.conv] || ""}${m.conv === "opencv" && m.conv_info ? `, ${m.conv_info}` : ""})` : ""} per frame · `) +
    `${(m.kbps / 1000).toFixed(1)} Mbit/s · ${fpsShown} fps arriving · network delay ${Math.round(netDelay)} ms` +
    (m.cpu != null ? ` · computer's processor ${m.cpu}% busy` +
      (m.own_cpu != null ? ` (PocketDesk ${m.own_cpu}%, everything else ${Math.max(0, m.cpu - m.own_cpu)}%)` : "") : "");
}
// How long frames spend on the network: arrival time minus the PC's send time, less the smallest
// such gap in the last 10 s (that absorbs the two clocks' difference). Measured here so a busy PC,
// slow to read confirmations, isn't mistaken for a congested connection.
const transits = [];
let netDelay = 0;
function networkDelay(m) {
  if (m.st == null) return null;
  const now = performance.now(), tr = now - m.st;
  transits.push([now, tr]);
  while (transits.length && transits[0][0] < now - 10000) transits.shift();
  let base = Infinity;
  for (const x of transits) base = Math.min(base, x[1]);
  const q = Math.max(0, tr - base);
  netDelay = 0.9 * netDelay + 0.1 * q;
  return Math.round(q);
}
async function onMessage(ev) {
  if (typeof ev.data !== "string") {
    const m = meta; meta = null;
    if (!m) return;
    if (m.fmt === "h264") { m.q = networkDelay(m); handleVideo(m, ev.data); return; }
    const id = ++jpegSeq;
    if (m.still) {  // sharp picture of a screen that stopped changing: older video frames mustn't cover it
      stillTs = m.ts;
      while (playQ.length) playQ.shift().frame.close();
    }
    try {
      const bmp = await createImageBitmap(new Blob([ev.data], { type: "image/jpeg" }));
      send({ t: "ack" });
      if (id < jpegShown) { bmp.close(); return; }  // a newer picture already finished decoding
      jpegShown = id;
      if (bitmap) bitmap.close();
      bitmap = bmp;
      applyFrameMeta(m);
      draw();
    } catch { send({ t: "ack" }); }
    return;
  }
  const m = JSON.parse(ev.data);
  if (m.t === "frame") meta = m;
  else if (m.t === "cursor") { if (!(Date.now() < tapPlacedUntil) && applyServerCursor(m.cursor, m.seq)) { followCursor(); draw(); } }
  else if (m.t === "lockstate") setLocked(m.locked);
  else if (m.t === "codec") { streamCodec = m.codec; if (m.codec !== "h264") resetDecoder(); }
  else if (m.t === "stats") { lastStats = m; showStreamInfo(); }
  else if (m.t === "window_closed") { setWindowMode(null); toast("That window was closed"); }
  else if (m.t === "error") toast(m.msg);
  else if (m.t === "textfocus") onTextFocus(m.on);
  else if (m.t === "clip") onPcClip(m.text);
  else if (m.t === "clipack") onClipAck(m);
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
  if (!silent && p !== "fit" && touchy() && !store.get("zoomHint", false)) {
    store.set("zoomHint", true); toast("Zoomed in: swipe to scroll, two fingers to move around", 4000);
  }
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
let loupe = null;   // magnifier above the finger while long-pressing / dragging in touch mode
function drawLoupe(x, y, s) {
  const R = 58, L = Math.max(s * 2.5, s + 1.5);   // radius and magnified scale
  let cy = y - R - 46;
  if (cy - R < 4) cy = y + R + 46;                // no room above the finger: show it below
  const cx = clamp(x, R + 4, stageW - R - 4);
  const px = (x - ox) / s, py = (y - oy) / s;     // the point under the finger, in screen pixels
  ctx.save();
  ctx.beginPath(); ctx.arc(cx, cy, R, 0, Math.PI * 2); ctx.closePath();
  ctx.fillStyle = "#000"; ctx.fill(); ctx.clip();
  ctx.imageSmoothingQuality = "high";
  ctx.drawImage(bitmap, cx - px * L, cy - py * L, view.width * L, view.height * L);
  ctx.strokeStyle = "rgba(255,59,48,.9)"; ctx.lineWidth = 1.5;
  ctx.beginPath(); ctx.moveTo(cx - 10, cy); ctx.lineTo(cx + 10, cy); ctx.moveTo(cx, cy - 10); ctx.lineTo(cx, cy + 10); ctx.stroke();
  ctx.restore();
  ctx.beginPath(); ctx.arc(cx, cy, R, 0, Math.PI * 2);
  ctx.strokeStyle = "#fffd"; ctx.lineWidth = 2.5; ctx.shadowColor = "#000a"; ctx.shadowBlur = 6; ctx.stroke(); ctx.shadowBlur = 0;
}
function draw() {
  if (drawQueued) return;
  drawQueued = true;
  requestAnimationFrame(() => {
    drawQueued = false;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.fillStyle = themeStage; ctx.fillRect(0, 0, canvas.width, canvas.height);
    if (!bitmap || !view) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const s = scale();
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = zoom > 1.5 ? "medium" : "high";
    ctx.drawImage(bitmap, ox, oy, view.width * s, view.height * s);
    if (cursor && S.mode === "trackpad") drawCursor(ox + cursor[0] * view.width * s, oy + cursor[1] * view.height * s);
    if (ripple) {
      const k = (performance.now() - ripple.t) / 350;
      ctx.beginPath(); ctx.arc(ripple.x, ripple.y, 14 + 18 * k, 0, Math.PI * 2);
      ctx.globalAlpha = Math.max(0, 0.9 * (1 - k)); ctx.strokeStyle = themeAccent; ctx.lineWidth = 3; ctx.stroke(); ctx.globalAlpha = 1;
    }
    if (loupe) drawLoupe(loupe.x, loupe.y, s);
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
// Touch mode works like a touchscreen: one finger taps, drags and swipes directly on the PC
//   (real touch input on Windows; press, drag, release with the mouse elsewhere), press-and-hold =
//   right-click, 2-finger tap = right-click, pinch = zoom the view, 2-finger drag = pan the view
//   when zoomed in (scroll the PC when not).
const stage = $("stage");
const pts = new Map();
let g = null;   // current gesture
// fingers in desktop mode (a touchscreen laptop) work as in touch mode; the mouse is handled apart
function touchy() { return S.mode === "touch" || S.mode === "desktop"; }
const TAP_MS = 280, LONG_MS = 450, SLOP = 9;

// ------------------------------------------------------------------ desktop mode
// Using PocketDesk from another computer: the mouse is the PC's mouse (hover, click, right-click,
// drag, wheel) and the keyboard types straight through. Registered before the touch gestures, which
// it takes over for mouse input.
const desk = { moveRaf: 0, pending: null, buttons: new Set(), keys: new Map(), wheel: { x: 0, y: 0 } };
const BTN = ["left", "middle", "right"];
const isDesk = (e) => S.mode === "desktop" && e.pointerType === "mouse";
function deskPos(e) {
  const r = stage.getBoundingClientRect();
  return toNorm(e.clientX - r.left, e.clientY - r.top);
}
function deskFlushMove() {
  desk.moveRaf = 0;
  if (!desk.pending) return;
  const [x, y] = desk.pending; desk.pending = null;
  cursor = [x, y]; send({ t: "move", x, y });
}
stage.addEventListener("pointerdown", (e) => {
  // on a computer, the first time a mouse is used on the picture: switch to desktop mode, once
  if (e.pointerType === "mouse" && !IS_PHONE && S.mode !== "desktop" && !store.get("deskOffered", false)) {
    store.set("deskOffered", true); save("mode", "desktop"); updateModeBtn(); draw(); armIdle();
    toast("Desktop mode: your mouse and keyboard now control the PC directly. The mode button switches back.", 5000);
  }
  if (!isDesk(e) || !view) return;
  e.stopImmediatePropagation(); e.preventDefault();
  stage.setPointerCapture(e.pointerId);
  const b = BTN[e.button]; if (!b) return;
  const [x, y] = deskPos(e); desk.pending = null;
  cursor = [x, y]; send({ t: "move", x, y }); send({ t: "btn", b, a: "down" }); desk.buttons.add(b);
  $("status").classList.add("faded");
});
stage.addEventListener("pointermove", (e) => {
  if (!isDesk(e) || !view) return;
  e.stopImmediatePropagation();
  desk.pending = deskPos(e);                       // at most one move per screen refresh
  if (!desk.moveRaf) desk.moveRaf = requestAnimationFrame(deskFlushMove);
});
function deskUp(e) {
  if (!isDesk(e) || !view) return;
  e.stopImmediatePropagation();
  const b = BTN[e.button];
  if (e.type === "pointercancel") { for (const x of desk.buttons) send({ t: "btn", b: x, a: "up" }); desk.buttons.clear(); return; }
  if (!b || !desk.buttons.has(b)) return;
  if (desk.pending) deskFlushMove();
  send({ t: "btn", b, a: "up" }); desk.buttons.delete(b);
}
stage.addEventListener("pointerup", deskUp);
stage.addEventListener("pointercancel", deskUp);
stage.addEventListener("wheel", (e) => {
  if (S.mode !== "desktop") return;
  e.stopImmediatePropagation(); e.preventDefault();
  const unit = e.deltaMode === 1 ? 3 : e.deltaMode === 2 ? 0.1 : 100;   // pixels, lines or pages per notch
  desk.wheel.x += e.deltaX / unit; desk.wheel.y += -e.deltaY / unit;
  if (Math.abs(desk.wheel.x) >= 0.05 || Math.abs(desk.wheel.y) >= 0.05) {
    send({ t: "scroll", dx: +desk.wheel.x.toFixed(3), dy: +desk.wheel.y.toFixed(3), smooth: true });
    desk.wheel = { x: 0, y: 0 };
  }
}, { passive: false });

// keyboard: physical keys by position (e.code), so Shift, Ctrl and Alt combine on the PC itself
const CODE_KEYS = {
  Enter: "enter", NumpadEnter: "enter", Backspace: "backspace", Tab: "tab", Escape: "esc", Space: "space",
  ArrowLeft: "left", ArrowRight: "right", ArrowUp: "up", ArrowDown: "down", Delete: "delete", Insert: "insert",
  Home: "home", End: "end", PageUp: "page_up", PageDown: "page_down", CapsLock: "caps_lock",
  ShiftLeft: "shift", ShiftRight: "shift_r", ControlLeft: "ctrl", ControlRight: "ctrl_r",
  AltLeft: "alt", AltRight: "alt_gr", MetaLeft: "cmd", MetaRight: "cmd_r", ContextMenu: "menu",
  PrintScreen: "print_screen", Pause: "pause", ScrollLock: "scroll_lock", NumLock: "num_lock",
  Minus: "-", Equal: "=", BracketLeft: "[", BracketRight: "]", Backslash: "\\", Semicolon: ";", Quote: "'",
  Backquote: "`", Comma: ",", Period: ".", Slash: "/", IntlBackslash: "\\",
  NumpadAdd: "+", NumpadSubtract: "-", NumpadMultiply: "*", NumpadDivide: "/", NumpadDecimal: ".",
};
function codeToKey(code) {
  if (CODE_KEYS[code]) return CODE_KEYS[code];
  let m = /^Key([A-Z])$/.exec(code); if (m) return m[1].toLowerCase();
  m = /^(?:Digit|Numpad)([0-9])$/.exec(code); if (m) return m[1];
  m = /^F([0-9]{1,2})$/.exec(code); if (m) return "f" + m[1];
  return null;
}
// In every mode, not just desktop mode: a real keyboard (a laptop's own, or one paired with a
// phone) types straight onto the PC. On-screen keyboards only type into a focused text field, which
// is left to the Type keyboard below.
const deskTyping = (e) => {
  if (!view || !ws || ws.readyState !== 1) return false;
  const t = e.target;
  if (t && (t.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName))) return false;
  return !document.querySelector(".sheet:not(.hidden)");
};
// Full screen (laptops): the browser then lets the page have the system keys, so Win+V, Win+E,
// Alt+Tab and the Windows key itself go to the PC instead of this device. Holding Esc leaves.
const canLockKeys = !!(navigator.keyboard && navigator.keyboard.lock && document.documentElement.requestFullscreen)
  && matchMedia("(pointer: fine)").matches;
if (canLockKeys) $("fsBtn").classList.remove("hidden");
function toggleFullscreen() {
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  else document.documentElement.requestFullscreen({ navigationUI: "hide" }).catch((e) => toast("Couldn't go full screen: " + e.message));
}
document.addEventListener("fullscreenchange", () => {
  const on = !!document.fullscreenElement;
  $("fsBtn").classList.toggle("on", on);
  $("fsBtn").querySelector("span").textContent = on ? "Exit full" : "Full screen";
  if (!navigator.keyboard || !navigator.keyboard.lock) return;
  if (on) {
    navigator.keyboard.lock().then(() => {
      if (!store.get("fsHint", false)) { store.set("fsHint", true); toast("Full screen: Windows keys like Win+V now go to the PC. Hold Esc to leave.", 5000); }
    }).catch(() => {});
  } else navigator.keyboard.unlock();
});
// The Windows key is held back until we know it's for the PC. This device's own Windows takes
// combinations like Win+V (its clipboard history) or Win+D before the browser sees the second key;
// passing the lone Windows key on would open the PC's Start menu, which then takes the paste.
// So: a key pressed with it sends both; let go with nothing else pressed and this window still
// focused sends a Windows key press (Start); this window losing focus meanwhile sends nothing.
// This device's Windows takes only the press of the second key; its release still arrives here. A
// release without a press, with the Windows key held or just let go, means the same: send nothing
// (its clipboard panel can open without this window losing focus).
let winHeld = null;   // { code, k, used }
let winTap = null;    // a lone press let go, waiting to be sent: call it to drop it
function flushWin() {
  if (!winHeld || winHeld.used) return;
  winHeld.used = true; desk.keys.set(winHeld.code, winHeld.k); send({ t: "key", k: winHeld.k, a: "down", mods: [] });
}
window.addEventListener("blur", () => { if (winHeld && !winHeld.used) winHeld = null; }, true);
document.addEventListener("keydown", (e) => {
  if (!deskTyping(e) || e.isComposing) return;
  const k = codeToKey(e.code); if (!k) return;
  if (e.code === "MetaLeft" || e.code === "MetaRight") {
    e.preventDefault();
    if (!e.repeat && !winHeld) winHeld = { code: e.code, k, used: false };
    return;
  }
  flushWin();
  if (S.clipSync && isPasteKey(e)) { if (!e.repeat) startPaste(e, k); return; }   // see "copy and paste"
  e.preventDefault();                               // keep Ctrl+S, F5, Tab… for the PC, not this browser
  desk.keys.set(e.code, k); send({ t: "key", k, a: "down", mods: [] });
});
document.addEventListener("keyup", (e) => {
  if (e.code !== "MetaLeft" && e.code !== "MetaRight" && !desk.keys.has(e.code)) {
    const took = (winHeld && !winHeld.used) || winTap;
    if (winHeld && !winHeld.used) winHeld = null;
    if (winTap) winTap();
    if (took && e.code === "KeyV") winPanelOpened();     // this device's clipboard panel is open
  }
  if (winHeld && e.code === winHeld.code) {
    const w = winHeld; winHeld = null;
    if (!w.used) {
      // a lone press opens Start on the PC, but this device's Windows may have taken a combination
      // (Win+V opens its clipboard panel as the key is let go): wait a moment, and send nothing if
      // this window lost focus meanwhile
      let lost = false;
      const onBlur = () => { lost = true; };
      window.addEventListener("blur", onBlur, { once: true });
      winTap = onBlur;
      setTimeout(() => {
        if (winTap === onBlur) winTap = null;
        window.removeEventListener("blur", onBlur);
        if (!lost && document.hasFocus() && !document.hidden) send({ t: "key", k: w.k, mods: [] });
      }, 350);
      return;
    }
  }
  const k = desk.keys.get(e.code); if (!k) return;
  e.preventDefault(); desk.keys.delete(e.code); send({ t: "key", k, a: "up", mods: [] });
});
// ---- copy and paste between this device and the PC
// Copying on the PC: the PC sends the text over and it goes on this device's clipboard.
// Pasting (Ctrl+V, Shift+Insert): the browser's own paste hands over this device's clipboard
// (no permission needed); it goes on the PC's clipboard first, then the PC gets Ctrl+V.
let clipFromPC = null, clipPending = null, pasteWait = null;
// every text sent to the PC gets an answer: kept, refused (with why), or none at all
let clipSeq = 0, clipLast = null;      // clipLast: {text, at, how, state: "sending"|"ok"|"fail"|"noreply", err}
function sendClip(text, how) {
  const id = ++clipSeq;
  clipLast = { id, text, at: Date.now(), how, state: "sending" };
  send({ t: "clip", text, id });
  clipFromPC = text;
  setTimeout(() => { if (clipLast && clipLast.id === id && clipLast.state === "sending") { clipLast.state = "noreply"; clipReport(); } }, 6000);
  clipReport();
}
function onClipAck(m) {
  if (!clipLast || m.id !== clipLast.id) return;
  clipLast.state = m.ok ? "ok" : "fail"; clipLast.err = m.err;
  clipReport();
  if (!m.ok) toast("The PC couldn't take what you copied: " + (m.err || "unknown reason"), 6000);
}
function clipReport() {
  const el = document.querySelectorAll(".clipLast");
  if (!clipLast) { el.forEach((e) => e.textContent = clipReadNote()); return; }
  const t = clipLast.text.length > 40 ? clipLast.text.slice(0, 40) + "…" : clipLast.text;
  const secs = Math.round((Date.now() - clipLast.at) / 1000);
  const when = secs < 60 ? secs + " s ago" : Math.round(secs / 60) + " min ago";
  const res = { sending: "sending…", ok: "the PC has it ✓", fail: "the PC refused it: " + (clipLast.err || "unknown"),
    noreply: "the PC didn't answer (it may need updating, or the connection dropped)" }[clipLast.state];
  el.forEach((e) => e.textContent = `Last sent from this device (${clipLast.how}, ${when}): "${t}". ${res}` + (clipReadNote() ? " " + clipReadNote() : ""));
}
// the connection dropped before the PC answered: send that copy again once reconnected
function clipConnLost() {
  if (!clipLast || clipLast.state !== "sending") return;
  clipLast.state = "noreply"; lastLocalClip = null; clipFromPC = null;
}
const clipNorm = (t) => t.replace(/\r\n/g, "\n");   // Windows' line ends differ from the PC's answer
let clipReadErr = null;
function clipReadNote() { return clipReadErr && clipReadState === "granted" ? "Reading this device's clipboard failed: " + clipReadErr : ""; }
// Recent copies: the PC keeps the last 50 things copied on it or pasted onto it (shared by every
// device that connects); several can be pasted onto the PC at once.
let chItems = [], chInfo = [], chNow = 0, chPicked = [];      // picked: indexes into the list, in the order they were tapped
store.del("clipHist");                 // an earlier version kept the list on this device
function chList() { return chItems; }
async function loadClipHist() {
  try {
    const d = await api("/api/cliphist", { timeout: 25000 });
    chItems = d.items || []; chInfo = d.info || []; chNow = d.now || Date.now();
    const ago = (ms) => ms < 90e3 ? "just now" : ms < 90 * 60e3 ? Math.round(ms / 60e3) + " min ago"
      : ms < 36 * 3600e3 ? Math.round(ms / 3600e3) + " h ago" : Math.round(ms / 86400e3) + " days ago";
    chInfo.ago = ago;
    $("chStatus").textContent = d.win_read_at == null ? (d.windows_history ? "" : "Windows' clipboard history: not read yet")
      : `Windows' clipboard history: ${d.win_read} text entries read ${ago(chNow - d.win_read_at)}` +
        (d.win_read ? `, the newest copied ${ago(chNow - d.win_newest)}` : "") +
        (d.win_other ? ` (${d.win_other} more aren't text, e.g. pictures)` : "") + (d.win_total != null ? ` · ${d.win_total} in all` : "");
    const w = d.windows_history;
    $("chWinOff").classList.toggle("hidden", !w || w === "Success" || w === "unsupported");
    $("chWinOff").textContent = w === "ClipboardHistoryDisabled"
      ? "Older copies appear here too once clipboard history is on for the PC: in Windows Settings, System, Clipboard, turn on Clipboard history."
      : `Couldn't read the PC's own clipboard history (${w}), so only copies made since PocketDesk started are here.`;
  } catch {}
  chPicked = []; renderClipHist();
}
// Copy helper: a small background program for a Windows laptop PocketDesk is used from, which
// sends everything copied there to Recent copies, even with PocketDesk closed (see copyhelper.py)
const viewerIsWindows = /Win/.test(navigator.platform || navigator.userAgent) && !/Android|iPhone|iPad/.test(navigator.userAgent);
async function loadHelper() {
  let d;
  try { d = await api("/api/helper", { timeout: 15000 }); } catch { return; }
  const hs = d.helpers || [];
  $("chHelper").classList.toggle("hidden", !viewerIsWindows && !hs.length);
  $("chHelperGet").classList.toggle("hidden", !viewerIsWindows);
  $("chHelperGet").textContent = hs.length ? "Set up the copy helper again" : "Get the copy helper for this laptop";
  $("chHelperRemove").classList.toggle("hidden", !hs.length);
  const seen = hs.filter((h) => h.last).sort((a, b) => b.last - a.last)[0];
  const ago = (s) => s < 90 ? "just now" : s < 5400 ? Math.round(s / 60) + " min ago" : Math.round(s / 3600) + " h ago";
  $("chHelperState").textContent = !hs.length
    ? "Copy helper: not set up. With it, everything you copy on this laptop shows up here, even while PocketDesk is closed, not just the latest copy."
    : seen ? `Copy helper: on. Last heard from ${ago(d.now - seen.last)}` + (seen.count ? `, ${seen.count} cop${seen.count === 1 ? "y" : "ies"} received since the PC started.` : ".")
    : "Copy helper: set up, but not heard from since the PC started. On the laptop, open the downloaded file once (or sign out and in).";
}
$("chHelperGet").onclick = async () => {
  const b = $("chHelperGet"); b.disabled = true;
  try {
    const r = await fetch("/api/helper/installer", { method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer " + token },
      body: JSON.stringify({ url: location.origin, name: "laptop set up " + new Date().toLocaleDateString() }) });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.statusText);
    const blob = await r.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob); a.download = "PocketDesk copy helper.cmd";
    document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    toast("Downloaded. Open \"PocketDesk copy helper.cmd\" from Downloads to set it up (if Windows asks, choose Keep, then Run).", 9000);
    setTimeout(loadHelper, 1500);
  } catch (e) { toast("Couldn't get the helper: " + e.message, 5000); }
  b.disabled = false;
};
$("chHelperRemove").onclick = async () => {
  if (!confirm("Stop every copy helper? Copies from those laptops stop arriving here until the helper is set up again.")) return;
  try { await api("/api/helper", { method: "DELETE" }); toast("Copy helpers stopped. To remove one from a laptop: Start menu, Remove PocketDesk copy helper.", 6000); } catch (e) { toast(e.message); }
  loadHelper();
};
function addClipHist(text) {
  if (typeof text !== "string" || !text.trim() || text.length > 20000) return;
  const keep = chItems.map((t, i) => [t, chInfo[i]]).filter(([t]) => t !== text);
  const ago = chInfo.ago;
  chItems = [text, ...keep.map((k) => k[0])].slice(0, 50);
  chInfo = [{ ts: chNow, src: "pd" }, ...keep.map((k) => k[1])].slice(0, 50);
  chInfo.ago = ago; chPicked = [];
  if (!$("sheet-cliphist").classList.contains("hidden")) renderClipHist();
}
function renderClipHist() {
  const list = chList(), box = $("chList");
  box.textContent = "";
  $("chEmpty").classList.toggle("hidden", list.length > 0);
  $("chActions").classList.toggle("hidden", !list.length);
  $("chSepRow").classList.toggle("hidden", chPicked.length < 2);
  list.forEach((t, i) => {
    const b = document.createElement("button");
    const n = chPicked.indexOf(i);
    b.className = "ch-item" + (n >= 0 ? " on" : "");
    const badge = document.createElement("span"); badge.className = "ch-n"; badge.textContent = n >= 0 ? n + 1 : "";
    const txt = document.createElement("span"); txt.className = "ch-t"; txt.textContent = t.length > 300 ? t.slice(0, 300) + "…" : t;
    const col = document.createElement("span"); col.className = "ch-col"; col.append(txt);
    const inf = chInfo[i];
    if (inf && chInfo.ago) {
      const when = document.createElement("span"); when.className = "ch-when";
      when.textContent = (inf.ts ? "copied " + chInfo.ago(chNow - inf.ts) : "copied earlier") + (inf.src === "win" ? " · from Windows' history" : inf.src === "dev" ? " · from the copy helper" : "");
      col.append(when);
    }
    b.append(badge, col);
    b.onclick = () => { const j = chPicked.indexOf(i); if (j >= 0) chPicked.splice(j, 1); else chPicked.push(i); renderClipHist(); };
    box.append(b);
  });
  $("chPaste").disabled = !chPicked.length;
  $("chPaste").textContent = chPicked.length > 1 ? `Paste ${chPicked.length} on the PC` : "Paste on the PC";
}
function onPcClip(text) {
  if (typeof text !== "string") return;
  addClipHist(text);
  clipFromPC = text; clipPending = text; writeLocalClip();
}
// Text from the PC that arrived while this window was in the background waits in clipPending. If
// something was copied on this device meanwhile, that copy is the one wanted: keep it and send it
// to the PC, rather than writing the PC's older text over it (which stays in Recent copies).
async function newerLocalClip() {
  if (clipReadState !== "granted" || lastLocalClip == null) return false;
  try {
    const t = await navigator.clipboard.readText();
    return !!t && clipNorm(t) !== clipNorm(lastLocalClip);
  } catch { return false; }
}
async function writeLocalClip() {
  const text = clipPending;
  if (text == null || !navigator.clipboard || !navigator.clipboard.writeText) return;
  try {
    if (await newerLocalClip()) {
      if (clipPending === text) clipPending = null;
      syncLocalClip();
      return;
    }
    if (clipPending !== text) return;      // another call handled it while this one was reading
    await navigator.clipboard.writeText(text);
    lastLocalClip = text;
    if (clipPending === text) clipPending = null;
    if (!store.get("clipHint", false)) { store.set("clipHint", true); toast("Copied on your PC, so it's on this device's clipboard too. Paste works both ways.", 4500); }
  } catch {}   // this page isn't focused yet: tried again on the next touch, click or key
}
for (const ev of ["pointerdown", "keydown", "focus"]) window.addEventListener(ev, () => { if (clipPending != null) writeLocalClip(); }, true);

// Copying on this device: once allowed, PocketDesk looks at this device's clipboard while its
// window is in front and sends anything new to the PC's clipboard (and its Recent copies), so
// Ctrl+V, right-click Paste and Recent copies all have it, without waiting for a paste.
let lastLocalClip = null, clipReadState = "unknown";
async function clipReadPermission() {
  try {
    const st = await navigator.permissions.query({ name: "clipboard-read" });
    clipReadState = st.state;
    st.onchange = () => { clipReadPermission().then((x) => { if (x === "granted") syncLocalClip(); }); };
  }
  catch { clipReadState = "unsupported"; }
  const canRead = !!(navigator.clipboard && navigator.clipboard.readText);
  document.querySelectorAll(".clipAllow").forEach((b) => b.classList.toggle("hidden", !canRead || (clipReadState !== "prompt" && clipReadState !== "unsupported")));
  // say plainly whether this device's copies reach the PC by themselves, and if not, why
  const msg = !S.clipSync ? "This device's copies: not sent (sharing copy and paste is off in Settings)."
    : !canRead ? "This device's copies: this browser can't read the clipboard, so paste with Ctrl+V to send one."
    : clipReadState === "granted" ? "This device's copies: sent to the PC by themselves while PocketDesk is in front ✓"
    : clipReadState === "denied" ? "This device's copies: blocked by the browser. Click the icon left of the address (or the app's ⋯ menu > App info), allow Clipboard, then reload."
    : "This device's copies: not allowed yet. Click the button above and choose Allow.";
  document.querySelectorAll(".clipState").forEach((el) => el.textContent = msg);
  return clipReadState;
}
async function syncLocalClip(force) {
  if (!S.clipSync || !wsOpen || document.hidden || !document.hasFocus() || clipPending != null) return;
  if (!force && clipReadState !== "granted") return;
  let text;
  try { text = await navigator.clipboard.readText(); }
  catch (e) { const was = clipReadErr; clipReadErr = (e && (e.message || e.name)) || "unknown"; if (was !== clipReadErr) clipReport(); return; }
  if (clipReadErr) { clipReadErr = null; clipReport(); }
  if (typeof text !== "string" || !text || clipPending != null) return;
  if (lastLocalClip != null && clipNorm(text) === clipNorm(lastLocalClip)) return;
  lastLocalClip = text;
  if ((clipFromPC != null && clipNorm(text) === clipNorm(clipFromPC)) || text.length > 512 * 1024) return;   // came from the PC, or too big
  sendClip(text, "copied");
  addClipHist(text);
}
clipReadPermission().then((st) => { if (st === "granted") syncLocalClip(); });
// not decided yet: ask once, at the first click or tap into PocketDesk (the browser needs one)
window.addEventListener("pointerdown", async () => {
  if (clipReadState !== "prompt" || !S.clipSync || !wsOpen || store.get("clipAsked", false)) return;
  store.set("clipAsked", true);
  await syncLocalClip(true);
  clipReadPermission();
}, true);
window.addEventListener("focus", () => setTimeout(syncLocalClip, 150));
document.addEventListener("visibilitychange", () => { if (!document.hidden) setTimeout(syncLocalClip, 150); });
setInterval(syncLocalClip, 1500);
document.addEventListener("click", async (e) => {
  if (!e.target.closest(".clipAllow")) return;
  await syncLocalClip(true);                // asking for it shows the browser's permission prompt
  if ((await clipReadPermission()) === "granted") toast("Done: what you copy here now goes to the PC by itself", 3500);
  else if (clipReadState === "denied") toast("Blocked in this browser: allow Clipboard in the site settings (the icon left of the address)", 5000);
});
// Cmd+V pastes only on a Mac; on Windows that's the Windows key, and Win+V is clipboard history
const viewerIsMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
const isPasteKey = (e) => (e.code === "KeyV" && (e.ctrlKey || (e.metaKey && viewerIsMac)) && !e.altKey) || (e.code === "Insert" && e.shiftKey && !e.ctrlKey);
// Picking an item in this device's Win+V panel puts it on the clipboard and has Windows press
// Ctrl+V, which can arrive before this window has focus back and be lost. So after the panel
// opens: if the clipboard changes and no paste follows within half a second, paste it on the PC.
let winPanel = null;     // { at, base, changedAt }
function winPanelOpened() {
  if (!S.clipSync || clipReadState !== "granted" || lastLocalClip == null) return;
  winPanel = { at: performance.now(), base: lastLocalClip, changedAt: 0 };
}
setInterval(async () => {
  const w = winPanel;
  if (!w) return;
  if (performance.now() - w.at > 30000) { winPanel = null; return; }   // closed without picking
  if (!wsOpen || document.hidden || !document.hasFocus()) return;
  let t;
  try { t = await navigator.clipboard.readText(); } catch { return; }
  if (winPanel !== w || !t || clipNorm(t) === clipNorm(w.base) || t.length > 512 * 1024) return;
  if (!w.changedAt) { w.changedAt = performance.now(); return; }
  if (performance.now() - w.changedAt < 500) return;
  winPanel = null;
  lastLocalClip = t;
  sendClip(t, "Win+V");
  addClipHist(t);
  send({ t: "key", k: "v", mods: ["ctrl"] });
}, 250);
function startPaste(e, k) {
  winPanel = null;      // a real paste arrived: nothing to make up for
  if (pasteWait) return;
  // the PC is Windows or Linux: a Mac's Cmd+V means Ctrl+V there
  const need = [(e.ctrlKey || (e.metaKey && info && info.platform !== "Darwin")) && "ctrl", e.shiftKey && "shift",
    e.metaKey && info && info.platform === "Darwin" && "cmd"].filter(Boolean);
  pasteWait = { k, need, timer: setTimeout(pasteFallback, 250) };
}
async function pasteFallback() {   // no paste event (unusual): ask for the clipboard instead
  let text = null;
  try { text = await Promise.race([navigator.clipboard.readText(), new Promise((r) => setTimeout(() => r(null), 2000))]); } catch {}
  finishPaste(text);
}
document.addEventListener("paste", (e) => {
  if (!pasteWait) return;
  e.preventDefault();
  finishPaste(e.clipboardData ? e.clipboardData.getData("text/plain") : null);
});
function finishPaste(text) {
  if (!pasteWait) return;
  const { k, need, timer } = pasteWait; clearTimeout(timer); pasteWait = null;
  if (text && text.length <= 512 * 1024) sendClip(text, "pasted");
  if (text) addClipHist(text);
  const held = new Set(desk.keys.values());
  const isHeld = (m) => held.has(m) || held.has(m + "_r");
  if (need.every(isHeld)) { send({ t: "key", k, a: "down", mods: [] }); send({ t: "key", k, a: "up", mods: [] }); }
  else send({ t: "key", k, mods: need });   // let go of Ctrl already: press it along with the key
}
function deskReleaseAll() {   // the window lost focus mid-press: don't leave keys or buttons held on the PC
  if (winHeld && !winHeld.used) winHeld = null;
  for (const k of desk.keys.values()) send({ t: "key", k, a: "up", mods: [] });
  for (const b of desk.buttons) send({ t: "btn", b, a: "up" });
  desk.keys.clear(); desk.buttons.clear();
}
window.addEventListener("blur", deskReleaseAll);
document.addEventListener("visibilitychange", () => { if (document.hidden) deskReleaseAll(); });

stage.addEventListener("pointerdown", (e) => {
  if (!view) return;
  stopGlide();
  stage.setPointerCapture(e.pointerId);
  const r = stage.getBoundingClientRect();
  const p = { x: e.clientX - r.left, y: e.clientY - r.top, t: performance.now() };
  pts.set(e.pointerId, { ...p, sx: p.x, sy: p.y, lx: p.x, ly: p.y });
  $("status").classList.add("faded");

  if (pts.size === 1 && touchy()) {
    // Like a phone: tap = click, swipe = scroll (with momentum), long-press then drag = select or
    // move things, long-press and let go = right-click.
    stopFling();
    g = { kind: "tpend", t0: p.t, x0: p.x, y0: p.y, maxPts: 1 };
    touchRipple(p.x, p.y);
    g.long = setTimeout(() => { if (g && g.kind === "tpend") { g.kind = "hold"; haptic(25); touchRipple(g.x0, g.y0); loupe = { x: g.x0, y: g.y0 }; draw(); } }, LONG_MS);
  } else if (pts.size === 1) {
    g = { kind: "pending", t0: p.t, x0: p.x, y0: p.y, maxPts: 1 };
    g.long = setTimeout(() => {
      if (g && g.kind === "pending") {
        g.kind = "drag"; haptic(25);
        if (touchy()) { const [nx, ny] = toNorm(p.x, p.y); setLocalCursor(nx, ny); send({ t: "move", x: nx, y: ny }); }
        send({ t: "btn", b: "left", a: "down" });
      }
    }, LONG_MS);
  } else if (pts.size === 2 && g && ["pending", "move", "tpend", "swipe", "hold", "done"].includes(g.kind)) {
    clearTimeout(g.long); clearTimeout(g.start); loupe = null;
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
  if (g.kind === "tpend" && Math.hypot(x - g.x0, y - g.y0) > SLOP) {
    clearTimeout(g.long);
    // swipe: scroll what's under the finger (zoomed in too: two fingers move around the picture)
    g.kind = "swipe"; g.axis = Math.abs(x - g.x0) > 2 * Math.abs(y - g.y0) ? "x" : "y"; g.samples = [];
    const [nx, ny] = toNorm(g.x0, g.y0); send({ t: "move", x: nx, y: ny });
  }
  if (g.kind === "hold" && Math.hypot(x - g.x0, y - g.y0) > SLOP) {  // long-press then drag
    const [nx, ny] = toNorm(g.x0, g.y0);
    setLocalCursor(nx, ny); send({ t: "move", x: nx, y: ny }); send({ t: "btn", b: "left", a: "down" });
    g.kind = "drag";
  }
  if (g.kind === "swipe") {
    swipeScroll(g.axis === "x" ? dx : 0, g.axis === "y" ? dy : 0);
    g.samples.push({ t: now, dx, dy }); while (g.samples.length && now - g.samples[0].t > 100) g.samples.shift();
    return;
  }
  if (g.kind === "pan") { ox += dx; oy += dy; constrain(); draw(); return; }
  if (g.kind === "move" || g.kind === "drag") {
    if (S.mode === "trackpad") {
      relMove(dx, dy, dt);
    } else if (g.kind === "drag") {
      const [nx, ny] = toNorm(x, y); setLocalCursor(nx, ny); send({ t: "move", x: nx, y: ny });
      loupe = { x: clamp(x, 0, stageW), y: clamp(y, 0, stageH) }; draw();
      edgeScroll(x, y);
    } else { // touch mode pan
      ox += dx; oy += dy; constrain(); draw();
    }
  } else if (g.kind === "two" && pts.size >= 2) {
    const [a, b] = [...pts.values()];
    const d = Math.hypot(a.x - b.x, a.y - b.y), m = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
    if (!g.moved) {
      // touch mode, zoomed in: two fingers move around and zoom together, like a map
      if (touchy() && g.z0 > 1.01 && (Math.abs(d / g.d0 - 1) > 0.05 || Math.hypot(m.x - g.m0.x, m.y - g.m0.y) > 8)) g.moved = "pinch";
      else if (Math.abs(d / g.d0 - 1) > 0.12) { g.moved = "pinch"; }
      else if (Math.hypot(m.x - g.m0.x, m.y - g.m0.y) > 12) { g.moved = "scroll"; g.lastMid = m; }
    }
    if (g.moved === "pinch") {
      const nz = clamp(g.z0 * d / g.d0, 1, 8);
      // keep the content point under the initial midpoint under the current midpoint
      const cx = (g.m0.x - g.ox0) / g.z0, cy = (g.m0.y - g.oy0) / g.z0;
      zoom = nz; ox = m.x - cx * nz; oy = m.y - cy * nz;
      (g.mids || (g.mids = [])).push({ t: now, x: m.x, y: m.y, z: nz });
      while (g.mids.length > 1 && now - g.mids[0].t > 100) g.mids.shift();
      zoomPreset = zoom > 1.01 ? "custom" : "fit";
      if (zoom > 1.01 && touchy() && !store.get("zoomHint", false)) {
        store.set("zoomHint", true); toast("Zoomed in: swipe to scroll, two fingers to move around", 4000);
      }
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

// ---- zoomed in: dragging near an edge scrolls the view along; a flick of two fingers glides on
const EDGE = 56;                      // px from the edge where dragging starts scrolling the view
let edgeRaf = 0, edgeAt = null, glideRaf = 0;
function edgeSpeed(c, len) {          // px per ms: faster the closer to the edge
  if (c < EDGE) return 0.15 + 0.85 * (1 - Math.max(0, c) / EDGE);
  if (c > len - EDGE) return -(0.15 + 0.85 * (1 - Math.max(0, len - c) / EDGE));
  return 0;
}
function edgeScroll(x, y) {
  edgeAt = { x, y };
  if (!edgeRaf && zoom > 1.01) { let last = performance.now(); edgeRaf = requestAnimationFrame(function step(now) {
    edgeRaf = 0;
    if (!g || g.kind !== "drag" || !touchy() || !edgeAt || zoom <= 1.01) return;
    const vx = edgeSpeed(edgeAt.x, stageW), vy = edgeSpeed(edgeAt.y, stageH);
    if (!vx && !vy) return;
    const dt = Math.min(50, now - last); last = now;
    const bx = ox, by = oy;
    ox += vx * dt; oy += vy * dt; constrain();
    if (ox !== bx || oy !== by) {     // the picture moved under the finger: the pointer follows it
      const [nx, ny] = toNorm(edgeAt.x, edgeAt.y); setLocalCursor(nx, ny); send({ t: "move", x: nx, y: ny });
      draw();
    }
    edgeRaf = requestAnimationFrame(step);
  }); }
}
function glideAfterPan(mids, z0) {
  if (!mids || mids.length < 2 || zoom <= 1.01) return;
  const a = mids[0], b = mids[mids.length - 1], span = b.t - a.t;
  // each finger reports its move separately, so one sample can catch the zoom half-updated:
  // judge by whichever of the last two is steadier
  const zEnd = Math.min(...mids.slice(-2).map((q) => Math.abs(q.z / z0 - 1)));
  if (span < 20 || performance.now() - b.t > 80 || zEnd > 0.08) return;  // a zoom, not a flick
  let vx = (b.x - a.x) / span, vy = (b.y - a.y) / span;
  if (Math.hypot(vx, vy) < 0.3) return;
  let last = performance.now();
  glideRaf = requestAnimationFrame(function step(now) {
    const dt = Math.min(50, now - last); last = now;
    const k = Math.pow(0.995, dt); vx *= k; vy *= k;
    const bx = ox, by = oy;
    ox += vx * dt; oy += vy * dt; constrain(); draw();
    if (ox === bx && oy === by) vx = vy = 0;       // reached the edge
    glideRaf = Math.hypot(vx, vy) > 0.02 ? requestAnimationFrame(step) : 0;
  });
}
function stopGlide() { if (glideRaf) cancelAnimationFrame(glideRaf); glideRaf = 0; }

function endPointer(e) {
  const p0 = pts.get(e.pointerId);
  if (!p0) return;
  pts.delete(e.pointerId);
  if (loupe) { loupe = null; draw(); }
  if (!g) return;
  const dur = performance.now() - g.t0;
  if (pts.size > 0) return; // wait until all fingers are up
  clearTimeout(g.long); clearTimeout(g.start);
  if (g.kind === "tpend") {                       // a tap
    const [nx, ny] = toNorm(g.x0, g.y0);
    lastTap = [nx, ny];
    const tf = askTextFocus(e);
    if (nativeTouch()) { send({ t: "touch", a: "down", x: nx, y: ny }); send({ t: "touch", a: "up", x: nx, y: ny, ...tf }); }
    else send({ t: "btn", b: "left", a: "click", x: nx, y: ny, ...tf });
    haptic(8); g = null; return;
  }
  if (g.kind === "hold") {                        // long-press and let go: right-click (Copy, Paste…)
    const [nx, ny] = toNorm(g.x0, g.y0); setLocalCursor(nx, ny);
    send({ t: "btn", b: "right", a: "click", x: nx, y: ny });
    g = null; return;
  }
  if (g.kind === "swipe") {                       // keep gliding after a flick, like a phone
    const ss = g.samples, span = ss.length ? performance.now() - ss[0].t : 0;
    if (span > 0 && performance.now() - ss[ss.length - 1].t < 60) {
      const vx = ss.reduce((a, q) => a + q.dx, 0) / span, vy = ss.reduce((a, q) => a + q.dy, 0) / span;
      if (Math.hypot(vx, vy) > 0.35) fling(g.axis === "x" ? vx : 0, g.axis === "y" ? vy : 0);
    }
    g = null; return;
  }
  if (g.kind === "pan") { g = null; return; }
  if (g.kind === "done") { g = null; return; }
  if (g.kind === "pending" && dur < TAP_MS + 200) {
    const tf = askTextFocus(e);
    if (S.mode === "trackpad") send({ t: "btn", b: "left", a: "click", ...tf });
    else { const [nx, ny] = toNorm(p0.x, p0.y); setLocalCursor(nx, ny); send({ t: "btn", b: "left", a: "click", x: nx, y: ny, ...tf }); }
    haptic(8);
  } else if (g.kind === "drag") {
    send({ t: "btn", b: "left", a: "up" });
  } else if (g.kind === "two" && !g.moved && dur < 400) {
    if (g.maxPts >= 3) send({ t: "btn", b: "middle", a: "click" });
    else if (touchy()) {
      const [nx, ny] = toNorm(g.m0.x, g.m0.y); setLocalCursor(nx, ny);
      send({ t: "btn", b: "right", a: "click", x: nx, y: ny });
    } else send({ t: "btn", b: "right", a: "click" });
    haptic(15);
  } else if (g.kind === "two" && g.moved === "pinch") {
    glideAfterPan(g.mids, g.z0);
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

function nativeTouch() { return info && info.touch === "native"; }
// Finger movement -> wheel notches, so the page moves about as far as the finger did.
// (One notch scrolls roughly 100 pixels of the PC's screen.)
let swipeAcc = { x: 0, y: 0 };
function swipeScroll(dx, dy) {
  const pxPerNotch = clamp(100 * scale(), 6, 60);
  swipeAcc.x += -dx / pxPerNotch; swipeAcc.y += dy / pxPerNotch;   // phones scroll "naturally"
  if (Math.abs(swipeAcc.x) >= 0.05 || Math.abs(swipeAcc.y) >= 0.05) {
    send({ t: "scroll", dx: +swipeAcc.x.toFixed(3), dy: +swipeAcc.y.toFixed(3), smooth: true });
    swipeAcc = { x: 0, y: 0 };
  }
}
let flingRaf = 0;
function fling(vx, vy) {
  let last = performance.now();
  const step = (now) => {
    const dt = Math.min(50, now - last); last = now;
    const k = Math.pow(0.996, dt);                 // friction
    vx *= k; vy *= k;
    swipeScroll(vx * dt, vy * dt);
    flingRaf = Math.hypot(vx, vy) > 0.03 ? requestAnimationFrame(step) : 0;
  };
  flingRaf = requestAnimationFrame(step);
}
function stopFling() { if (flingRaf) cancelAnimationFrame(flingRaf); flingRaf = 0; swipeAcc = { x: 0, y: 0 }; }
let ripple = null;
function touchRipple(x, y) { ripple = { x, y, t: performance.now() }; animateRipple(); }
function animateRipple() {
  draw();
  if (ripple && performance.now() - ripple.t < 350) requestAnimationFrame(animateRipple);
  else { ripple = null; draw(); }
}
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

let kbOpen = false, kbShown = false, kbAuto = false;   // kbAuto: opened by tapping a text box, not by Type
// While typing, tapping the picture (say, the next text box) mustn't take focus from the hidden
// text field, or the phone's keyboard closes and Type has to be pressed again each time.
stage.addEventListener("touchstart", (e) => { if (kbOpen) e.preventDefault(); }, { passive: false });
stage.addEventListener("mousedown", (e) => { if (kbOpen) e.preventDefault(); });
// Where the browser lets the page say when the keyboard shows (Chrome and Edge, on Android and
// Windows), PocketDesk decides: up when a tap lands in one of the PC's text boxes, down when it
// doesn't. Otherwise the keyboard follows focus as usual.
const VK = navigator.virtualKeyboard;
if (VK) kb.setAttribute("virtualkeyboardpolicy", "manual");
function vkShow() { try { VK && VK.show(); } catch {} }
function openKeyboard() {
  if (!kbOpen) { kb.style.pointerEvents = "auto"; resetKb(); kb.focus({ preventScroll: true }); }
  vkShow();
}
function toggleKeyboard() {
  if (kbOpen) { kb.blur(); return; }
  kbAuto = false; openKeyboard();
}
// finger taps (not the mouse: a computer with a mouse has its own keyboard) ask the PC afterwards
// whether they landed in a text box
// (only where the page can raise the keyboard by itself: elsewhere it'd focus with no keyboard)
function askTextFocus(e) { return S.autoKb && VK && e && e.pointerType !== "mouse" ? { tf: 1 } : {}; }
function onTextFocus(on) {
  if (!S.autoKb || !VK) return;
  if (on) { if (!kbOpen) kbAuto = true; openKeyboard(); }
  else if (kbOpen && kbAuto) kb.blur();     // tapped outside any text box; one opened with Type stays
}
kb.addEventListener("focus", () => { kbOpen = true; document.body.classList.add("typing"); tb("keyboard").classList.add("on"); });
kb.addEventListener("blur", () => { kbOpen = false; kbShown = false; kbAuto = false; document.body.classList.remove("typing"); kb.style.pointerEvents = "none"; tb("keyboard").classList.remove("on"); });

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
  if (!v) return;
  const service = info && info.unlock_service;
  $("lockText").textContent = service ? "🔒 Your computer is locked" :
    "🔒 Your computer is locked. Windows doesn't let PocketDesk see or use the lock screen without the unlock service.";
  $("unlockBtn").textContent = !service ? "How to set it up" :
    info.signin && info.signin.saved ? "Unlock" : "Save password to unlock";
}
async function typeSavedPassword(unlock) {
  if (!info.signin || !info.signin.saved) { openSettings(); $("osUser").focus(); toast("Save your computer's password first"); return; }
  try {
    await api("/api/signin/type", { method: "POST", body: JSON.stringify({ unlock, enter: true }) });
    toast(unlock ? "Unlocking…" : "Password typed"); haptic(12);
  } catch (e) { toast(e.message); }
}
$("unlockBtn").onclick = () => {
  if (info && info.unlock_service) { typeSavedPassword(true); return; }
  alert("To unlock your computer from your phone, PocketDesk needs its unlock service.\n\n" +
    "On the computer (in person this once): run install-windows.bat again, press Enter to keep your " +
    "settings, and answer Y to \"Also let PocketDesk unlock the Windows lock screen\".\n\n" +
    "Then, in Settings > Windows sign-in, save your account password (not your PIN). After that, " +
    "the Unlock button here types it for you.");
};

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
  if (act === "mode") {
    const order = !IS_PHONE ? ["desktop", "touch", "trackpad"] : ["trackpad", "touch"];
    save("mode", order[(order.indexOf(S.mode) + 1) % order.length]); updateModeBtn(); draw(); armIdle();
    toast({ trackpad: "Trackpad: drag to move the pointer, tap to click",
      touch: "Touch: tap to click · swipe to scroll · hold, then drag to select · hold to right-click",
      desktop: "Desktop: your mouse and keyboard control the PC directly" }[S.mode], 3000);
  }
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
  else if (act === "settings") openSheet("sheet-more");
  else if (act === "fullscreen") toggleFullscreen();
}));
function updateModeBtn() {
  const b = $("modeBtn");
  b.querySelector("span").textContent = { trackpad: "Trackpad", desktop: "Desktop" }[S.mode] || "Touch";
  stage.classList.toggle("desk", S.mode === "desktop");
  b.querySelector("svg").innerHTML = S.mode === "trackpad"
    ? '<rect x="3" y="4" width="18" height="14" rx="2"/><path d="M3 14h18M12 14v4"/>'
    : S.mode === "desktop" ? '<rect x="2" y="4" width="20" height="13" rx="2"/><path d="M8 21h8M12 17v4"/>'
    : '<path d="M9 11V5a2 2 0 0 1 4 0v6M13 10a2 2 0 0 1 4 0v4a7 7 0 0 1-7 7h-.5a6 6 0 0 1-5-2.7L3 15.5a1.8 1.8 0 0 1 3-2l3 3.5"/>';
}

// ------------------------------------------------------------------ sheets
function openSheet(id) {
  closeSheets(true);
  if (id === "sheet-cliphist") { chPicked = []; renderClipHist(); loadClipHist(); loadHelper(); }
  if (id === "sheet-cliphist" || id === "sheet-clipboard") { clipReadPermission(); clipReport(); }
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
      b.appendChild(el("span", null, `${w.app ? w.app + " · " : ""}${w.minimized ? "minimized" : w.width + "×" + w.height}`));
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
// Windows' own Task view (Win+Tab) and Show desktop (Win+D): reach any window, even over a full-screen video
$("taskView").onclick = () => { if (windowMode) setWindowMode(null); send({ t: "key", k: "tab", mods: ["win"] }); closeSheets(); toast("Tap the window you want", 2000); };
$("showDesktop").onclick = () => { if (windowMode) setWindowMode(null); send({ t: "key", k: "d", mods: ["win"] }); closeSheets(); };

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
  $("setEngine").value = store.get("engine", "video");
  showStreamInfo();
  $("setSpeed").value = S.speed;
  $("setNatural").checked = S.natural;
  $("setAutoKb").checked = S.autoKb;
  $("setClipSync").checked = S.clipSync;
  $("setRelay").value = S.relay;
  $("macHint").textContent = info && info.mac ? `This computer's MAC address: ${info.mac}` : "";
  $("relayLinkStatus").textContent = S.relayToken ? "Relay linked ✓" : "";
  $("logoutBtn").classList.toggle("hidden", !token);
  $("signinMsg").textContent = "";
  if (token && info) { refreshSignin(); refreshUpdate(); }
}

// ------------------------------------------------------------------ updates
const fmtDate = (iso) => new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
$("setAutoUpdate").onchange = async (e) => {
  try {
    await api("/api/update/auto", { method: "POST", body: JSON.stringify({ auto: e.target.checked }) });
    toast(e.target.checked ? "Updates will install by themselves when you're not using PocketDesk" : "Automatic updates off");
  } catch (err) { toast(err.message); e.target.checked = !e.target.checked; }
};
function showUpdate(d) {
  if ("auto" in d) $("setAutoUpdate").checked = !!d.auto;
  const cur = d.installed, nw = d.latest;
  let msg = cur ? `Installed: ${cur.message} (${fmtDate(cur.date)}).` : "Installed version unknown (set up from a ZIP).";
  if (d.error) msg += " " + d.error;
  else if (d.available) msg += ` New: ${nw.message} (${fmtDate(nw.date)}).`;
  else msg += " You're up to date.";
  $("updState").textContent = msg;
  $("updApply").classList.toggle("hidden", !!d.error || !d.available);
  $("updTokenClear").classList.toggle("hidden", !d.has_token);
  if (d.error && !d.has_token) $("updTokenBox").open = true;
}
async function refreshUpdate() {
  $("updState").textContent = "Checking GitHub…";
  $("updApply").classList.add("hidden");
  try { showUpdate(await api("/api/update", { timeout: 45000 })); } catch (e) { $("updState").textContent = e.message; }
}
$("updCheck").onclick = refreshUpdate;
async function saveUpdToken(t) {
  $("updState").textContent = "Checking GitHub…";
  try { showUpdate(await api("/api/update", { method: "POST", body: JSON.stringify({ token: t }), timeout: 45000 })); $("updToken").value = ""; }
  catch (e) { $("updState").textContent = e.message; }
}
$("updTokenSave").onclick = () => { const t = $("updToken").value.trim(); if (t) saveUpdToken(t); };
$("updTokenClear").onclick = () => saveUpdToken("");
$("updApply").onclick = async () => {
  $("updApply").disabled = true;
  $("updState").textContent = "Downloading and installing… (this can take a minute)";
  try {
    await api("/api/update/apply", { method: "POST", body: "{}", timeout: 600000 });
  } catch (e) { $("updState").textContent = e.message; $("updApply").disabled = false; return; }
  $("updState").textContent = "Installed. PocketDesk is restarting…";
  await new Promise((r) => setTimeout(r, 4000));
  for (let i = 0; i < 60; i++) {  // wait for the new version to answer, then load it
    try { const r = await fetch("/api/info", { headers: { Authorization: "Bearer " + token }, cache: "no-store" }); if (r.ok) { location.reload(); return; } } catch {}
    await new Promise((r) => setTimeout(r, 1500));
  }
  $("updState").textContent = "PocketDesk hasn't come back yet. If it doesn't, restart your computer.";
  $("updApply").disabled = false;
};
// Mention new versions once a day, without being asked
async function updateNudge() {
  if (Date.now() - store.get("updChecked", 0) < 86400000) return;
  try {
    const d = await api("/api/update", { timeout: 45000 });
    store.set("updChecked", Date.now());
    if (d.available && d.installed) toast("A PocketDesk update is available: More › Settings › Updates", 5000);
  } catch {}
}
$("setQuality").onchange = (e) => { const v = e.target.value === "auto" ? "auto" : +e.target.value; save("quality", v); send({ t: "cfg", quality: v }); paintQuality(); };
$("setFps").onchange = (e) => { save("fps", +e.target.value); send({ t: "cfg", fps: +e.target.value }); };
$("setEngine").onchange = (e) => {
  store.set("engine", e.target.value);
  connect();  // the stream type is chosen when connecting
  toast(e.target.value === "video" ? "Smooth video on" : "Pictures mode on");
};
$("setSpeed").oninput = (e) => save("speed", +e.target.value);
$("setNatural").onchange = (e) => save("natural", e.target.checked);
$("setAutoKb").onchange = (e) => save("autoKb", e.target.checked);
function paintLooks() {
  const look = store.get("look", "dark");
  document.querySelectorAll("#lookBtns [data-look]").forEach((b) => b.classList.toggle("on", b.dataset.look === look));
  document.querySelectorAll("#swatches [data-accent]").forEach((b) => b.classList.toggle("on", b.dataset.accent === store.get("accent", "blue")));
  $("clockBox").classList.toggle("hidden", look !== "clock");
  $("dayFrom").value = store.get("dayFrom", "07:00"); $("nightFrom").value = store.get("nightFrom", "19:00");
  if (look === "clock") $("clockNote").textContent = `Now: ${lookNow() === "day" ? "Day" : "Night"}. Switches by this device's clock.`;
}
document.querySelectorAll("#lookBtns [data-look]").forEach((b) => b.onclick = () => { store.set("look", b.dataset.look); applyTheme(); paintLooks(); haptic(6); });
document.querySelectorAll("#swatches [data-accent]").forEach((b) => b.onclick = () => { store.set("accent", b.dataset.accent); applyTheme(); paintLooks(); haptic(6); });
for (const id of ["dayFrom", "nightFrom"]) $(id).onchange = (e) => { if (e.target.value) { store.set(id, e.target.value); applyTheme(); paintLooks(); } };
paintLooks();
$("setClipSync").onchange = (e) => { save("clipSync", e.target.checked); send({ t: "cfg", clip: e.target.checked }); };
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
function goOffline(err) {
  if (ws) { ws.onclose = null; ws.close(); wsOpen = false; }
  closeSheets(); show("offline");
  // after Try again: show "Checking…" for a moment at least, so the tap visibly did something
  const retried = Date.now() - retryAt < 15000;
  setTimeout(() => {
    $("retryBtn").disabled = false; $("retryBtn").textContent = "Try again";
    if (retried) toast("Still can't reach your computer", 2000);
  }, retried ? Math.max(0, 900 - (Date.now() - retryAt)) : 0);
  retryAt = 0;
  // say what actually went wrong: often it's this device that lost the way there, not the computer
  const why = err && err.message;
  $("offlineWhy").classList.toggle("hidden", !why);
  if (why) $("offlineWhy").textContent = (/reach/i.test(why)
    ? `This device couldn't reach ${location.hostname}. If you're using Tailscale, open the Tailscale app here and check it's connected (toggle it off and on), then try again.`
    : /in time/i.test(why) ? `${location.hostname} didn't answer within 8 seconds. It may be busy or waking up.`
    : `Details: ${why}`);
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
let retryAt = 0;
$("retryBtn").onclick = () => {
  retryAt = Date.now();
  $("offlineTitle").textContent = "Computer is offline";
  $("retryBtn").disabled = true; $("retryBtn").textContent = "Checking…";
  start();
};
$("offlineSettings").onclick = openSettings;

// ------------------------------------------------------------------ More menu
document.querySelectorAll("[data-open]").forEach((b) => b.addEventListener("click", () => {
  const w = b.dataset.open;
  if (w === "files") openFiles();
  else if (w === "media") openMedia();
  else if (w === "clipboard") openSheet("sheet-clipboard");
  else if (w === "cliphist") openSheet("sheet-cliphist");
  else if (w === "power") openPower();
  else openSettings();
}));
const fmtSize = (n) => n < 1024 ? n + " B" : n < 1048576 ? (n / 1024).toFixed(0) + " KB"
  : n < 1073741824 ? (n / 1048576).toFixed(1) + " MB" : (n / 1073741824).toFixed(2) + " GB";

// ------------------------------------------------------------------ files
let curDir = null, destDir = null, inboxDir = null;
async function openFiles() {
  openSheet("sheet-files");
  try {
    const d = await api("/api/files/places");
    inboxDir = d.inbox;
    if (!destDir) setDest(d.inbox, d.inbox.split(/[\\/]/).filter(Boolean).slice(-2).join(" › "));
    const chips = $("placeChips"); chips.innerHTML = "";
    for (const p of d.places) {
      const c = el("button", "chip", p.name);
      c.onclick = () => browse(p.path);
      chips.appendChild(c);
    }
    if (!curDir) browse(d.inbox); else browse(curDir);
  } catch (e) { $("fileList").innerHTML = `<p class="error">${e.message}</p>`; }
}
function setDest(path, label) { destDir = path; $("destName").textContent = label || path; }
async function browse(path) {
  const list = $("fileList");
  list.innerHTML = '<p class="muted small">Loading…</p>';
  try {
    const d = await api("/api/files/list?path=" + encodeURIComponent(path));
    curDir = d.path;
    $("curPath").textContent = d.path;
    $("upDir").disabled = !d.parent;
    $("upDir").onclick = () => d.parent && browse(d.parent);
    list.innerHTML = "";
    if (!d.items.length) list.innerHTML = '<p class="muted small">This folder is empty.</p>';
    for (const it of d.items.slice(0, 500)) {
      const b = el("button");
      b.appendChild(el("span", "ic", it.dir ? "📁" : fileIcon(it.name)));
      const meta = el("span", "meta");
      meta.appendChild(el("b", null, it.name));
      meta.appendChild(el("span", null, it.dir ? "Folder" : `${fmtSize(it.size)} · ${new Date(it.mtime * 1000).toLocaleDateString()}`));
      b.appendChild(meta);
      b.onclick = () => it.dir ? browse(it.path) : fileActions(it);
      list.appendChild(b);
    }
    if (d.items.length > 500) list.appendChild(el("p", "muted small", `…and ${d.items.length - 500} more`));
  } catch (e) { list.innerHTML = `<p class="error">${e.message}</p>`; }
}
function fileIcon(n) {
  const x = n.split(".").pop().toLowerCase();
  if (["jpg", "jpeg", "png", "gif", "heic", "webp", "bmp"].includes(x)) return "🖼";
  if (["mp4", "mov", "mkv", "avi", "webm"].includes(x)) return "🎬";
  if (["mp3", "wav", "flac", "m4a", "aac", "ogg"].includes(x)) return "🎵";
  if (["pdf"].includes(x)) return "📕";
  if (["zip", "rar", "7z"].includes(x)) return "🗜";
  if (["doc", "docx", "txt", "rtf", "odt", "md"].includes(x)) return "📄";
  if (["xls", "xlsx", "csv"].includes(x)) return "📊";
  return "📄";
}
$("destHere").onclick = () => { if (curDir) { setDest(curDir); toast("Files will be sent to " + curDir); } };

function fileActions(it) {
  openSheet("sheet-fileaction");
  $("faName").textContent = it.name;
  $("faInfo").textContent = `${fmtSize(it.size)} · ${it.path}`;
  $("faShare").classList.toggle("hidden", !(navigator.canShare && it.size < 60 * 1048576));
  $("faDownload").onclick = async () => {
    try {
      const d = await api("/api/files/link", { method: "POST", body: JSON.stringify({ path: it.path }) });
      const a = document.createElement("a"); a.href = d.url; a.download = d.name;
      document.body.appendChild(a); a.click(); a.remove();
      toast("Downloading " + d.name);
    } catch (e) { toast(e.message); }
  };
  $("faShare").onclick = async () => {
    try {
      toast("Getting the file…");
      const d = await api("/api/files/link", { method: "POST", body: JSON.stringify({ path: it.path }) });
      const blob = await (await fetch(d.url)).blob();
      const file = new File([blob], d.name, { type: blob.type || "application/octet-stream" });
      if (!navigator.canShare({ files: [file] })) throw new Error("Your phone can't share this kind of file");
      await navigator.share({ files: [file], title: d.name });
    } catch (e) { if (e.name !== "AbortError") toast(e.message); }
  };
  $("faOpen").onclick = async () => {
    try { await api("/api/files/open", { method: "POST", body: JSON.stringify({ path: it.path }) }); toast("Opened on your PC"); closeSheets(); }
    catch (e) { toast(e.message); }
  };
}

function uploadFile(file, dir) {
  return new Promise((resolve) => {
    const row = el("div", "upl");
    const label = el("div", null, `${file.name} · ${fmtSize(file.size)}`);
    const bar = el("div", "bar"); const fill = el("i"); bar.appendChild(fill);
    row.appendChild(label); row.appendChild(bar);
    $("uploads").prepend(row);
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/files/upload?dir=${encodeURIComponent(dir || "")}&name=${encodeURIComponent(file.name)}`);
    xhr.setRequestHeader("Authorization", "Bearer " + token);
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) fill.style.width = (100 * e.loaded / e.total).toFixed(0) + "%"; };
    xhr.onload = () => {
      let d = {}; try { d = JSON.parse(xhr.responseText); } catch {}
      if (xhr.status === 200) {
        row.classList.add("done"); fill.style.width = "100%";
        label.textContent = `✓ ${file.name} → ${d.path}`;
        const open = el("button", "link small", "Open on PC");
        open.onclick = () => api("/api/files/open", { method: "POST", body: JSON.stringify({ path: d.path }) })
          .then(() => toast("Opened on your PC")).catch((e) => toast(e.message));
        row.appendChild(open);
        resolve(d.path);
      } else { row.classList.add("fail"); label.textContent = `✗ ${file.name}: ${d.error || xhr.statusText}`; resolve(null); }
    };
    xhr.onerror = () => { row.classList.add("fail"); label.textContent = `✗ ${file.name}: connection lost`; resolve(null); };
    xhr.send(file);
  });
}
async function uploadAll(files, dir) {
  let ok = 0;
  for (const f of files) if (await uploadFile(f, dir)) ok++;
  if (files.length) toast(`${ok} of ${files.length} sent to your PC`);
  if (curDir && curDir === (dir || inboxDir)) browse(curDir);
}
$("fileInput").onchange = (e) => { uploadAll([...e.target.files], destDir); e.target.value = ""; };
$("camInput").onchange = (e) => { uploadAll([...e.target.files], destDir); e.target.value = ""; };

// ------------------------------------------------------------------ share from other apps (Android share sheet)
async function handleShared() {
  const q = new URLSearchParams(location.search);
  if (!q.has("shared") && !q.has("pending") && !q.has("share_failed")) return;
  history.replaceState(null, "", location.pathname);
  if (q.has("share_failed")) {
    toast(q.get("share_failed") === "offline" ? "Couldn't send it: your PC isn't reachable" : "Couldn't send it to your PC. Try again.", 5000);
    return;
  }
  if (!token) { toast("Sign in, then share it again", 5000); return; }
  try {
    let files = [], data = {};
    if (q.has("pending")) {  // the PC already has it; accept it into the inbox
      data = await api("/api/share/claim", { method: "POST", body: JSON.stringify({ id: q.get("pending") }) });
      files = data.files || [];
    } else {  // older app version: the service worker stashed it on the phone
      const cache = await caches.open("pocketdesk-share");
      const res = await cache.match("/shared-data");
      if (!res) return;
      data = await res.json();
      const blobs = [];
      for (let i = 0; i < (data.files || 0); i++) {
        const r = await cache.match("/shared-file-" + i);
        if (r) blobs.push(new File([await r.blob()], decodeURIComponent(r.headers.get("X-Name") || "shared-" + i), { type: r.headers.get("Content-Type") || "" }));
      }
      await Promise.all((await cache.keys()).map((k) => cache.delete(k)));
      if (blobs.length) { await openFiles(); await uploadAll(blobs, null); return; }
    }
    const text = [data.title, data.text, data.url].filter(Boolean).join("\n").trim();
    if (files.length) {
      curDir = data.inbox;
      await openFiles();
      toast(files.length === 1 ? `Saved ${files[0].name} to your PC` : `Saved ${files.length} files to your PC`, 4000);
    } else if (text) {
      const link = (data.url || (text.match(/https?:\/\/\S+/) || [])[0]);
      await api("/api/clipboard", { method: "POST", body: JSON.stringify({ text }) });
      openSheet("sheet-clipboard"); $("clipText").value = text;
      toast(link ? "Link copied to the PC's clipboard" : "Copied to the PC's clipboard");
    }
  } catch (e) { toast("Couldn't receive the shared item: " + e.message, 5000); }
}

// ------------------------------------------------------------------ clipboard
$("chPaste").onclick = () => {
  const list = chList(), parts = chPicked.map((i) => list[i]).filter((t) => t != null);
  if (!parts.length) return;
  const text = parts.join($("chSep").checked ? "\n" : "");
  closeSheets(); chPicked = [];
  // onto the PC's clipboard, then Ctrl+V (the PC handles messages in order)
  sendClip(text, "Recent copies");
  send({ t: "key", k: "v", mods: [info && info.platform === "Darwin" ? "cmd" : "ctrl"] });
  toast(parts.length > 1 ? `Pasted ${parts.length} entries` : "Pasted", 1500); haptic(10);
};
$("chOpen").onclick = () => openSheet("sheet-cliphist");
$("chClear").onclick = async () => {
  try { await api("/api/cliphist", { method: "DELETE" }); chItems = []; chPicked = []; renderClipHist(); }
  catch (e) { toast(e.message); }
};
$("clipHistory").onclick = () => { closeSheets(); send({ t: "key", k: "v", mods: ["cmd"] }); };
$("clipGet").onclick = async () => {
  try { const d = await api("/api/clipboard"); $("clipText").value = d.text; toast(d.text ? "Got the PC's clipboard" : "The PC's clipboard is empty"); }
  catch (e) { toast(e.message); }
};
$("clipSend").onclick = async () => {
  try { await api("/api/clipboard", { method: "POST", body: JSON.stringify({ text: $("clipText").value }) }); toast("On the PC's clipboard ✓"); haptic(10); }
  catch (e) { toast(e.message); }
};
$("clipPastePhone").onclick = async () => {
  try { $("clipText").value = await navigator.clipboard.readText(); }
  catch { toast("Long-press the box and choose Paste"); $("clipText").focus(); }
};
$("clipCopyPhone").onclick = async () => {
  try { await navigator.clipboard.writeText($("clipText").value); toast("Copied to your phone ✓"); }
  catch { $("clipText").select(); toast("Long-press the text and choose Copy"); }
};

// ------------------------------------------------------------------ media, volume, sound
async function openMedia() {
  openSheet("sheet-media");
  const caps = info.media || {};
  $("volBox").classList.toggle("hidden", !caps.volume);
  $("soundRow").classList.toggle("hidden", !caps.audio);
  $("soundNote").textContent = caps.audio
    ? "Uses about 1.5 MB per minute. On iPhone, turn the ring/silent switch off."
    : info.platform === "Darwin" ? "macOS doesn't let apps capture its sound, so this isn't available on a Mac."
    : "Install the 'soundcard' package on the PC to hear its sound here.";
  $("setSound").checked = !!audio;
  $("setVideo").checked = !!store.get("videoMode", false);
  if (caps.volume) refreshVolume();
}
document.querySelectorAll("[data-media]").forEach((b) => b.onclick = async () => {
  haptic(10);
  try { await api("/api/media", { method: "POST", body: JSON.stringify({ key: b.dataset.media }) }); }
  catch (e) { toast(e.message); }
});
function showVolume(d) {
  $("volume").value = d.volume; $("volText").textContent = d.muted ? "muted" : d.volume + "%";
  $("muteBtn").innerHTML = d.muted ? MUTED_ICON : SOUND_ICON;
  $("muteBtn").dataset.muted = d.muted ? "1" : "";
}
async function refreshVolume() { try { showVolume(await api("/api/volume")); } catch (e) { $("volText").textContent = "?"; } }
let volTimer = null;
$("volume").oninput = (e) => {
  $("volText").textContent = e.target.value + "%";
  clearTimeout(volTimer);
  volTimer = setTimeout(async () => {
    try { showVolume(await api("/api/volume", { method: "POST", body: JSON.stringify({ volume: +e.target.value, muted: false }) })); }
    catch (err) { toast(err.message); }
  }, 120);
};
$("muteBtn").onclick = async () => {   // (icons below)
  try { showVolume(await api("/api/volume", { method: "POST", body: JSON.stringify({ muted: !$("muteBtn").dataset.muted }) })); }
  catch (e) { toast(e.message); }
};
$("setVideo").onchange = (e) => {
  store.set("videoMode", e.target.checked);
  store.set("playerBar", e.target.checked); paintPlayerBar();
  const fps = streamCodec === "h264" ? 60 : 30;
  send({ t: "cfg", fps: e.target.checked ? fps : S.fps, quality: S.quality, video: e.target.checked });
  toast(e.target.checked ? `Video mode on: up to ${fps} frames per second` : "Video mode off");
};

const SOUND_ICON = '<svg viewBox="0 0 24 24" class="line"><path d="M11 5 6 9H3v6h3l5 4zM15.5 8.5a5 5 0 0 1 0 7M18.5 5.5a9 9 0 0 1 0 13"/></svg>';
const MUTED_ICON = '<svg viewBox="0 0 24 24" class="line"><path d="M11 5 6 9H3v6h3l5 4zM16 9l6 6M22 9l-6 6"/></svg>';
$("muteBtn").innerHTML = SOUND_ICON;
// On-screen player controls: skip, play/pause, volume, full screen, captions for whatever is playing
let pbStep = store.get("pbStep", 10);
function paintPlayerBar() {
  const on = store.get("playerBar", true), mini = store.get("pbMini", false);
  $("playerBar").classList.toggle("hidden", !on);
  $("playerBar").classList.toggle("mini", on && mini);
  $("pbPill").classList.toggle("hidden", !on || !mini);
  $("pbExtra").classList.toggle("hidden", !store.get("pbExtra", false));
  $("pbExtraBtn").classList.toggle("on", store.get("pbExtra", false));
  placeEl($("playerBar"), store.get("pbPos", null)); placeEl($("pbPill"), store.get("pbPillPos", null));
  document.querySelectorAll("[data-step]").forEach((b) => b.classList.toggle("on", +b.dataset.step === pbStep));
  $("setPlayerBar").checked = !$("playerBar").classList.contains("hidden");
  $("setPlayerKind").value = store.get("playerKind", "5");
}
// how a player skips: plain arrows (5 s or 10 s a press), or VLC's modifier jumps
function skipKeys(sec) {
  const kind = store.get("playerKind", "5");
  if (kind === "vlc") {
    if (sec >= 300) return { mods: ["ctrl", "alt"], n: Math.round(sec / 300) };  // 5 min jumps
    if (sec >= 60) return { mods: ["ctrl"], n: Math.round(sec / 60) };            // 1 min
    if (sec >= 10) return { mods: ["alt"], n: Math.round(sec / 10) };             // 10 s
    return { mods: ["shift"], n: 1 };                                             // 3 s
  }
  return { mods: [], n: Math.max(1, Math.round(sec / +kind)) };
}
const fmtStep = (s) => s >= 3600 ? s / 3600 + " h" : s >= 60 ? s / 60 + " min" : s + " s";
function skip(dir) {
  const { mods, n } = skipKeys(pbStep);
  send({ t: "key", k: dir < 0 ? "left" : "right", mods, n });
  if (n > 40) toast(`Skipping ${dir < 0 ? "back" : "ahead"} ${fmtStep(pbStep)}…`, 1500);
}
const pbMedia = (key) => api("/api/media", { method: "POST", body: JSON.stringify({ key }) })
  .then(() => { if (key.startsWith("volume") && !$("sheet-media").classList.contains("hidden")) refreshVolume(); })
  .catch((e) => toast(e.message));
document.querySelectorAll("[data-step]").forEach((b) => b.onclick = () => {
  pbStep = +b.dataset.step; store.set("pbStep", pbStep); haptic(6); paintPlayerBar();
});
document.querySelectorAll("[data-pb]").forEach((b) => b.onclick = () => {
  haptic(8);
  const a = b.dataset.pb;
  if (a === "back") skip(-1);
  else if (a === "fwd") skip(1);
  else if (a === "play") pbMedia("play_pause");
  else if (a === "volup") pbMedia("volume_up");
  else if (a === "voldown") pbMedia("volume_down");
  else if (a === "goto") openGoto();
  else if (a === "speed") openSpeed();
  else if (a === "quality") openQuality();
  else if (a === "full") send({ t: "key", k: "f", mods: [] });
  else if (a === "cc") send({ t: "key", k: "c", mods: [] });
  else if (a === "min") setMini(true);
  else if (a === "extra") { store.set("pbExtra", !store.get("pbExtra", false)); paintPlayerBar(); }
  else if (a === "hide") { store.set("playerBar", false); paintPlayerBar(); toast("Player controls hidden · turn them back on in Media", 3000); }
});
// Go to a time: type digits like a microwave (6 3 3 3 0 -> 6:33:30), or drag the slider.
// The PC moves the player there through Windows' media controls (Chrome, Edge, Media Player…).
let gtDigits = "", gtInfo = null, gtAt = 0, gtTimer = null, gtSliding = false;
const hms = (t) => {
  t = Math.max(0, Math.round(t)); const h = Math.floor(t / 3600), m = Math.floor(t / 60) % 60, s = t % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(s).padStart(2, "0");
};
function gtValue() {
  const d = gtDigits.padStart(6, "0");
  return +d.slice(0, -4) * 3600 + +d.slice(-4, -2) * 60 + +d.slice(-2);
}
function appName(id) {
  const k = (id || "").toLowerCase();
  for (const [re, n] of [[/chrome/, "Chrome"], [/msedge|edge/, "Edge"], [/firefox/, "Firefox"], [/zunemusic|zunevideo|mediaplayer/, "Media Player"],
    [/spotify/, "Spotify"], [/vlc/, "VLC"], [/netflix/, "Netflix"], [/brave/, "Brave"], [/opera/, "Opera"]]) if (re.test(k)) return n;
  return (id || "").split("!").pop().replace(/\.exe$/i, "") || "The player";
}
function gtLive() {   // position now, moving on while it plays
  if (!gtInfo || !gtInfo.ok) return 0;
  const p = gtInfo.position + (gtInfo.playing ? (performance.now() - gtAt) / 1000 : 0);
  return gtInfo.duration ? Math.min(p, gtInfo.duration) : p;
}
function paintGoto() {
  const d = gtDigits.padStart(6, "0"), unset = d.length - gtDigits.length;   // leading digits not typed yet
  const parts = [d.slice(0, -4), d.slice(-4, -2), d.slice(-2)], units = ["h", "m", "s"];
  let i = 0, html = "";
  parts.forEach((p, j) => {
    for (const ch of p) html += `<span class="${i++ < unset ? "unset" : ""}">${ch}</span>`;
    html += `<span class="unit">${units[j]}</span>`;
  });
  $("gtDisplay").innerHTML = html;
  const v = gtValue(), info = gtInfo && gtInfo.ok ? gtInfo : null;
  const past = info && info.duration > 0 && v > info.duration;
  $("gtGo").disabled = !gtDigits || past || (info && !info.can_seek);
  $("gtGo").textContent = past ? `Past the end (${hms(info.duration)})` : gtDigits ? `Go to ${hms(v)}` : "Go";
  if (info && !gtSliding) {
    $("gtScrub").classList.toggle("hidden", !(info.duration > 0 && info.can_seek));
    $("gtSlider").max = Math.max(1, Math.round(info.duration)); $("gtSlider").value = Math.round(gtLive());
    $("gtPos").textContent = hms(gtLive()); $("gtDur").textContent = hms(info.duration);
  }
}
function gtExplain(r) {
  const who = appName(r.app);
  return {
    nothing_playing: "Nothing is playing on the PC right now. Start the video, then try again.",
    cannot_seek: `${who} isn't letting Windows jump to a time. Use Rewind and Forward instead.`,
    refused: `${who} didn't accept the jump. Use Rewind and Forward instead.`,
    installing: "Setting this up on your PC, one time only (about a minute)…",
    missing: "Couldn't set up jumping to a time on the PC. Update PocketDesk and try again.",
    unsupported: "Jumping to a time works with Windows PCs only.",
  }[r.error] || "Couldn't reach the PC's media controls" + (r.detail ? ": " + r.detail : ".");
}
function showNow(r) {
  gtInfo = r; gtAt = performance.now();
  if (r.ok) {
    const what = [r.title, appName(r.app)].filter(Boolean).join(" · ");
    $("gtNow").textContent = (r.playing ? "▶ " : r.paused ? "⏸ " : "") + what + (r.duration ? `  ·  ${hms(r.position)} of ${hms(r.duration)}` : "");
    if (!r.can_seek) $("gtNow").textContent += "  —  " + gtExplain({ ...r, error: "cannot_seek" });
  } else $("gtNow").textContent = gtExplain(r);
  paintGoto();
}
async function refreshNow() {
  try { showNow(await api("/api/media/now")); } catch (e) { $("gtNow").textContent = e.message; }
}
function openGoto() {
  gtDigits = ""; gtInfo = null; $("gtNow").textContent = "Checking what's playing…"; $("gtScrub").classList.add("hidden");
  openSheet("sheet-goto"); paintGoto(); refreshNow();
  clearInterval(gtTimer);
  gtTimer = setInterval(() => {
    if ($("sheet-goto").classList.contains("hidden")) { clearInterval(gtTimer); return; }
    if (gtInfo && gtInfo.error === "installing") refreshNow();
    else paintGoto();
  }, 1000);
}
async function gotoTime(secs) {
  haptic(10);
  $("gtNow").textContent = `Jumping to ${hms(secs)}…`;
  try {
    const r = await api("/api/media/seek", { method: "POST", body: JSON.stringify({ seconds: secs }) });
    if (r.ok) { showNow(r); toast(`Jumped to ${hms(secs)}`); closeSheets(); }
    else { showNow(r); if (!r.title && !r.app) $("gtNow").textContent = gtExplain(r); }
  } catch (e) { $("gtNow").textContent = e.message; }
}
document.querySelectorAll("[data-gt]").forEach((b) => b.onclick = () => {
  haptic(5);
  const k = b.dataset.gt;
  if (k === "back") gtDigits = gtDigits.slice(0, -1);
  else if (k === "clear") gtDigits = "";
  else if (gtDigits.length < 7 && !(gtDigits === "" && k === "0")) gtDigits += k;
  paintGoto();
});
$("gtGo").onclick = () => gotoTime(gtValue());
$("gtSlider").oninput = (e) => { gtSliding = true; $("gtPos").textContent = hms(+e.target.value); };
$("gtSlider").onchange = (e) => { gtSliding = false; gotoTime(+e.target.value); };
// Playback speed: through Windows' media controls when the player allows it, otherwise the
// player's own keys (YouTube: Shift+> / Shift+< in 0.25 steps up to 2×; VLC: = then ] / [ in 0.1 steps).
const RATES = [0.25, 0.5, 0.75, 1, 1.25, 1.5, 1.75, 2, 2.5, 3, 4];
let curRate = 1, rateInfo = null;
const fmtRate = (r) => (Math.round(r * 100) / 100) + "×";
function paintRate() {
  $("pbRate").textContent = fmtRate(curRate);
  document.querySelectorAll("[data-rate]").forEach((b) => b.classList.toggle("on", Math.abs(+b.dataset.rate - curRate) < 0.01));
}
function rateByKeys(r) {
  const kind = store.get("playerKind", "5");
  if (kind === "10") return "Netflix, Prime Video and Disney+ have no speed keys: use the speed button in the player itself.";
  if (kind === "vlc") {
    send({ t: "key", k: "=", mods: [] });
    const n = Math.round(Math.abs(r - 1) / 0.1);
    if (n) send({ t: "key", k: r > 1 ? "]" : "[", mods: [], n });
    return null;
  }
  if (r > 2) return "YouTube's speed keys stop at 2×. For more, the player itself has to allow it (⚙ → Playback speed → Custom).";
  send({ t: "key", k: ",", mods: ["shift"], n: 8 });                       // down to the slowest (0.25×)…
  const n = Math.round((r - 0.25) / 0.25);
  if (n) send({ t: "key", k: ".", mods: ["shift"], n });                   // …then up to the speed asked for
  return null;
}
async function setRate(r) {
  haptic(8);
  r = Math.max(0.25, Math.min(4, r));
  $("spNote").textContent = `Setting ${fmtRate(r)}…`;
  let res = null;
  try { res = await api("/api/media/rate", { method: "POST", body: JSON.stringify({ rate: r }) }); } catch (e) { res = { ok: false }; }
  if (res && res.ok) {
    curRate = res.rate || r; paintRate(); speedNote(res); toast(`Speed ${fmtRate(curRate)}`); return;
  }
  if (res && res.error === "nothing_playing") { $("spNote").textContent = gtExplain(res); return; }
  const why = rateByKeys(r);
  if (why) { $("spNote").textContent = why; toast(why, 4000); return; }
  curRate = r; paintRate();
  $("spNote").textContent = `Sent ${fmtRate(r)} using the player's speed keys. Tap the video first if nothing changed.`;
  toast(`Speed ${fmtRate(r)}`);
}
function speedNote(r) {
  rateInfo = r;
  const kind = store.get("playerKind", "5");
  if (r && r.ok && r.can_rate) $("spNote").textContent = `${appName(r.app)} lets the PC set its speed directly, up to 4×.`;
  else if (kind === "10") $("spNote").textContent = "Netflix, Prime Video and Disney+ have no speed keys: use the player's own speed button.";
  else if (kind === "vlc") $("spNote").textContent = "Uses VLC's speed keys (about 0.1× a press).";
  else $("spNote").textContent = "Uses YouTube's speed keys, which go up to 2×. Tap the video first so the keys reach it.";
}
async function openSpeed() {
  paintRate(); openSheet("sheet-speed"); $("spNote").textContent = "Checking the player…";
  try {
    const r = await api("/api/media/now");
    if (r.ok && r.rate) { curRate = r.rate; paintRate(); }
    speedNote(r);
  } catch (e) { speedNote(null); }
}
document.querySelectorAll("[data-rate]").forEach((b) => b.onclick = () => setRate(+b.dataset.rate));
document.querySelectorAll("[data-rstep]").forEach((b) => b.onclick = () => {
  const up = +b.dataset.rstep > 0;
  if (rateInfo && rateInfo.can_rate) {
    const next = up ? RATES.find((x) => x > curRate + 0.01) : [...RATES].reverse().find((x) => x < curRate - 0.01);
    return setRate(next || curRate);
  }
  // one press of the player's own key
  const kind = store.get("playerKind", "5");
  if (kind === "vlc") { send({ t: "key", k: up ? "]" : "[", mods: [] }); curRate = Math.max(0.1, curRate + (up ? 0.1 : -0.1)); }
  else if (kind === "10") { toast(rateByKeys(1)); return; }
  else { send({ t: "key", k: up ? "." : ",", mods: ["shift"] }); curRate = Math.max(0.25, Math.min(2, curRate + (up ? 0.25 : -0.25))); }
  haptic(6); paintRate();
});

// Video quality: the picture streamed to this phone (the player's own resolution is set in the player)
const QUAL = { auto: "Auto", 35: "Saver", 60: "Medium", 85: "Sharp" };
function paintQuality() {
  $("pbQual").textContent = QUAL[S.quality] || "Auto";
  document.querySelectorAll("[data-vq]").forEach((b) => b.classList.toggle("on", String(S.quality) === b.dataset.vq));
}
function openQuality() { paintQuality(); openSheet("sheet-vq"); }
document.querySelectorAll("[data-vq]").forEach((b) => b.onclick = () => {
  const v = b.dataset.vq === "auto" ? "auto" : +b.dataset.vq;
  save("quality", v); send({ t: "cfg", quality: v }); $("setQuality").value = String(v);
  haptic(6); paintQuality(); toast(`Picture quality: ${b.textContent}`);
});
paintQuality();

// Shrink to a small button, drag anywhere (remembered), and on a computer shrink by itself when unused
function setMini(m) { store.set("pbMini", m); paintPlayerBar(); clearTimeout(pbIdle); if (!m) armIdle(); }
function placeEl(el, pos) {   // pos: fractions of the screen area, so it survives resizing
  if (!pos) { el.classList.remove("placed"); el.style.left = el.style.top = ""; if (el.id === "pbPill") el.style.right = ""; return; }
  const box = $("viewer").getBoundingClientRect();
  if (!box.width || !box.height) { setTimeout(() => placeEl(el, pos), 300); return; }  // not on screen yet
  const r = el.getBoundingClientRect(), w = r.width || 46, h = r.height || 46;
  el.classList.add("placed");
  el.style.left = clamp(pos[0] * box.width, 4, box.width - w - 4) + "px";
  el.style.top = clamp(pos[1] * box.height, 4, box.height - h - 4) + "px";
  if (el.id === "pbPill") el.style.right = "auto";
}
function draggable(el, handle, key, onTap) {
  let d = null;
  handle.addEventListener("pointerdown", (e) => {
    if (e.target !== handle && handle !== el) return;
    if (handle === el && e.target.closest("button") && e.target.closest("button") !== el) return;   // a button inside it
    const r = el.getBoundingClientRect();
    d = { id: e.pointerId, dx: e.clientX - r.left, dy: e.clientY - r.top, x0: e.clientX, y0: e.clientY, moved: false };
    handle.setPointerCapture(e.pointerId); e.preventDefault(); e.stopPropagation();
  });
  handle.addEventListener("pointermove", (e) => {
    if (!d || e.pointerId !== d.id) return;
    if (!d.moved && Math.hypot(e.clientX - d.x0, e.clientY - d.y0) < 6) return;
    d.moved = true;
    const box = $("viewer").getBoundingClientRect();
    placeEl(el, [(e.clientX - d.dx - box.left) / box.width, (e.clientY - d.dy - box.top) / box.height]);
  });
  handle.addEventListener("pointerup", (e) => {
    if (!d || e.pointerId !== d.id) return;
    if (d.moved) {
      const box = $("viewer").getBoundingClientRect(), r = el.getBoundingClientRect();
      store.set(key, [(r.left - box.left) / box.width, (r.top - box.top) / box.height]);
    } else if (onTap) onTap();
    d = null;
  });
}
draggable($("playerBar"), $("playerBar"), "pbPos");
draggable($("pbPill"), $("pbPill"), "pbPillPos", () => setMini(false));
let pbIdle = 0, pbHover = false;   // a mouse over it (phones keep "hover" stuck after a tap: not counted)
function armIdle() {   // tuck the bar into its small button after a while unused, to keep the screen clear
  clearTimeout(pbIdle);
  if (store.get("pbMini", false) || $("playerBar").classList.contains("hidden")) return;
  pbIdle = setTimeout(() => { if (!pbHover && !document.querySelector(".sheet:not(.hidden)")) setMini(true); else armIdle(); }, S.mode === "desktop" ? 6000 : 8000);
}
$("playerBar").addEventListener("pointerleave", (e) => { if (e.pointerType === "mouse") { pbHover = false; armIdle(); } });
$("playerBar").addEventListener("pointerenter", (e) => { if (e.pointerType === "mouse") { pbHover = true; clearTimeout(pbIdle); } });
$("playerBar").addEventListener("pointerup", armIdle);    // fingers: count from the last tap on it
addEventListener("resize", () => paintPlayerBar());
armIdle();

$("setPlayerBar").onchange = (e) => { store.set("playerBar", e.target.checked); paintPlayerBar(); armIdle(); };
$("setPlayerKind").onchange = (e) => { store.set("playerKind", e.target.value); };
paintPlayerBar();

// Sound: 8-bit mu-law mono from the PC, played through Web Audio with a small buffer
let audio = null;
const MULAW = (() => {
  const t = new Float32Array(256), k = Math.log1p(255);
  for (let i = 0; i < 256; i++) { const y = i / 127.5 - 1; t[i] = Math.sign(y) * Math.expm1(Math.abs(y) * k) / 255; }
  return t;
})();
function startSound() {
  if (audio) return;
  const Ctx = window.AudioContext || window.webkitAudioContext;
  const ctx = new Ctx();
  ctx.resume();  // allowed because this runs from a tap
  const a = { ctx, ws: null, next: 0, rate: 24000, gaps: [], lastAt: 0, boost: 0, boostAt: 0 };
  audio = a;
  const url = (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/audio";
  const ws = new WebSocket(url); ws.binaryType = "arraybuffer"; a.ws = ws;
  soundState("Connecting…");
  ws.onopen = () => ws.send(JSON.stringify({ token }));
  a.got = 0;
  a.check = setInterval(() => {   // connected but nothing arriving: say why it might be
    if (audio !== a) { clearInterval(a.check); return; }
    soundState(a.got ? "🎧 Playing your PC's sound." :
      "Connected, but no sound is coming from the PC. Is something playing? If the PC is muted, Windows may be sending silence; turn its volume down instead.");
    a.got = 0;
  }, 4000);
  ws.onmessage = (ev) => {
    if (typeof ev.data === "string") {
      const m = JSON.parse(ev.data);
      if (m.t === "audio") { a.rate = m.rate; toast("🎧 Playing your PC's sound"); soundState("🎧 Connected. Waiting for sound…"); }
      else if (m.t === "error") { toast(m.msg, 6000); soundState("⚠ " + m.msg); stopSound(true); $("setSound").checked = false; }
      return;
    }
    a.got++;
    const bytes = new Uint8Array(ev.data);
    const buf = ctx.createBuffer(1, bytes.length, a.rate);
    const ch = buf.getChannelData(0);
    for (let i = 0; i < bytes.length; i++) ch[i] = MULAW[bytes[i]];
    const src = ctx.createBufferSource(); src.buffer = buf; src.connect(ctx.destination);
    const now = ctx.currentTime, t = performance.now() / 1000;
    // Buffer just enough to ride out the longest gap between arrivals over the last 10 s (Wi-Fi and
    // the video sharing the link make sound arrive in bursts). Running dry means the buffer was too small.
    const gap = a.lastAt ? t - a.lastAt : 9;
    a.lastAt = t;
    const silence = gap > 1;   // nothing was playing: not a network hiccup
    if (!silence) a.gaps.push([t, gap]);
    while (a.gaps.length && a.gaps[0][0] < t - 10) a.gaps.shift();
    const worst = a.gaps.reduce((m, g) => Math.max(m, g[1]), 0);
    if (a.next < now + 0.005 && !silence) a.boost = Math.min(0.4, a.boost + 0.08), a.boostAt = t;   // ran dry
    else if (t - a.boostAt > 20 && a.boost > 0) a.boost = Math.max(0, a.boost - 0.04), a.boostAt = t;
    const target = Math.min(0.8, Math.max(0.12, worst + 0.04) + a.boost);
    if (a.next < now + 0.005) a.next = now + target;           // restart after running dry
    else if (a.next > now + target + 0.25) return;            // far ahead (clock drift): skip a piece
    src.start(a.next);
    a.next += buf.duration;
  };
  ws.onclose = () => { if (audio === a) { audio = null; clearInterval(a.check); $("setSound").checked = false; soundState("Sound stopped (connection closed). Turn it on again."); } };
}
function stopSound(keepMessage) {
  if (!audio) return;
  const a = audio; audio = null;
  clearInterval(a.check);
  try { a.ws.close(); } catch {}
  try { a.ctx.close(); } catch {}
  if (!keepMessage) soundState("");
}
function soundState(text) { $("soundState").textContent = text; }
$("setSound").onchange = (e) => {
  store.set("sound", e.target.checked);
  e.target.checked ? startSound() : stopSound();
};
// Sound was on last time: start it again at the first tap (phones only allow sound after a tap)
stage.addEventListener("pointerdown", () => {
  if (store.get("sound", false) && !audio && info && info.media && info.media.audio) { $("setSound").checked = true; startSound(); }
}, { capture: true });

// ------------------------------------------------------------------ PWA
if ("serviceWorker" in navigator && window.isSecureContext) {
  navigator.serviceWorker.register("sw.js").catch(() => {});
}
// When the computer answers slowly, the phone opens its saved copy of the app, which can be an old
// version. Ask the computer which version is current and switch to it.
(function checkVersion() {
  const mine = (document.querySelector('script[src*="app.js"]') || {}).src || "";
  const v = (mine.match(/[?&]v=(\d+)/) || [])[1];
  setTimeout(async () => {
    try {
      const html = await (await fetch("/?fresh=1", { cache: "no-store" })).text();
      const cur = (html.match(/app\.js\?v=(\d+)/) || [])[1];
      if (!cur || cur === v) return;
      if (performance.now() < 60000 && !sessionStorage.getItem("pd.verReload")) {
        sessionStorage.setItem("pd.verReload", cur);   // once: never loop if something's off
        try { await (await caches.open("pocketdesk-v6")).put("/", new Response(html, { headers: { "Content-Type": "text/html" } })); } catch {}
        location.reload();
      } else toast("A newer PocketDesk is ready: reload the page to get it", 6000);
    } catch {}
  }, 1500);
})();

start().then(handleShared).then(() => setTimeout(updateNudge, 5000));
})();
