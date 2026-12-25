#!/usr/bin/env python3
"""PocketDesk host agent: streams your screen to a phone and accepts touch input.

Usage:
    python server.py --set-password          # first run
    python server.py [--port 8765] [--bind 0.0.0.0] [--cert c.pem --key k.pem]
"""
import argparse
import asyncio
import collections
import getpass
import json
import logging
import math
import os
import platform
import secrets
import socket
import sys
import time
import uuid

if platform.system() == "Windows":
    # Use real pixels everywhere. Without this, at 125%/150% display scaling Windows reports
    # the pointer in scaled units while screenshots are in real pixels, so they don't line up.
    import ctypes
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor v2 (Win10 1703+)
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

from aiohttp import WSMsgType, web

import concurrent.futures

if __name__ == "__main__":  # started for real (not just test-imported by the updater): before PyAV loads
    import bootstrap
    _BOOT_NOTE = bootstrap.upgrade_av()
else:
    _BOOT_NOTE = None

import auth
import capture
import control
import files
import media
import vault
import windows
import updater
import video
import textfocus
import winsignin

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
log = logging.getLogger("pocketdesk")

limiter = auth.RateLimiter()
CFG = {}
# all mouse/keyboard injection happens on one thread, which can attach itself
# to the lock screen's desktop when running under the Windows unlock service
INPUT_EXEC = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="input")


def run_input(fn, *args):
    def job():
        winsignin.sync_desktop()
        return fn(*args)
    return asyncio.get_running_loop().run_in_executor(INPUT_EXEC, job)


# ------------------------------------------------------------------ helpers
def client_ip(request):
    return request.remote or "?"


def bearer(request):
    h = request.headers.get("Authorization", "")
    return h[7:] if h.startswith("Bearer ") else ""


def require_auth(handler):
    async def wrapper(request):
        if not auth.check_token(CFG["secret"], bearer(request)):
            return web.json_response({"error": "unauthorized"}, status=401)
        return await handler(request)
    return wrapper


@web.middleware
async def security_headers(request, handler):
    resp = await handler(request)
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; "
        "connect-src 'self' ws: wss: http: https:")
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    elif request.path.startswith("/s/"):
        resp.headers["Cache-Control"] = "no-cache"  # always check for a newer version (after updates)
    return resp


def mac_address():
    n = uuid.getnode()
    return ":".join(f"{(n >> s) & 0xff:02x}" for s in range(40, -8, -8))


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


# ------------------------------------------------------------------ HTTP API
async def login(request):
    ip = client_ip(request)
    wait = limiter.is_locked(ip)
    if wait:
        return web.json_response({"error": f"Too many attempts. Try again in {wait // 60 + 1} min."}, status=429)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not auth.verify_password(str(body.get("password", "")), CFG["password_hash"]):
        limiter.fail(ip)
        log.warning("failed login from %s", ip)
        await asyncio.sleep(1)
        return web.json_response({"error": "Wrong password"}, status=401)
    limiter.success(ip)
    log.info("login from %s", ip)
    return web.json_response({"token": auth.make_token(CFG["secret"])})


@require_auth
async def info(request):
    return web.json_response({
        "hostname": socket.gethostname(),
        "platform": platform.system(),
        "monitors": await asyncio.to_thread(capture.monitors),
        "power": control.power_actions(),
        "windows": windows.supported(),
        "mac": mac_address(),
        "ip": local_ip(),
        "signin": vault.summary(),
        "autologon": winsignin.autologon_status(),
        "unlock_service": winsignin.SYSTEM_MODE,
        "can_unlock": platform.system() == "Linux" or winsignin.SYSTEM_MODE,
        "touch": await run_input(control.touch_kind),
        "media": await asyncio.to_thread(media.capabilities),
    })


@require_auth
async def list_windows(request):
    return web.json_response({"windows": await asyncio.to_thread(windows.list_windows)})


@require_auth
async def power(request):
    body = await request.json()
    action = body.get("action")
    try:
        control.power(action)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    log.warning("power action '%s' requested by %s", action, client_ip(request))
    return web.json_response({"ok": True})


async def _check_pocketdesk_password(request, body):
    """Sensitive changes require the PocketDesk password again, not just a session token."""
    ip = client_ip(request)
    if limiter.is_locked(ip):
        return web.json_response({"error": "Too many attempts. Try again later."}, status=429)
    if not auth.verify_password(str(body.get("pocketdesk_password", "")), CFG["password_hash"]):
        limiter.fail(ip)
        await asyncio.sleep(1)
        return web.json_response({"error": "PocketDesk password is wrong"}, status=403)
    limiter.success(ip)
    return None


@require_auth
async def signin_get(request):
    return web.json_response({**vault.summary(), "autologon": winsignin.autologon_status(),
                              "unlock_service": winsignin.SYSTEM_MODE})


@require_auth
async def signin_save(request):
    body = await request.json()
    bad = await _check_pocketdesk_password(request, body)
    if bad:
        return bad
    user, pw = str(body.get("username", "")).strip(), str(body.get("password", ""))
    if not pw:
        return web.json_response({"error": "Enter the password"}, status=400)
    where = await asyncio.to_thread(vault.save, user, pw)
    # keep automatic sign-in in step with a changed password
    if winsignin.autologon_status().get("enabled"):
        try:
            await asyncio.to_thread(winsignin.set_autologon, True, user, pw)
        except Exception as e:
            log.warning("could not update automatic sign-in: %s", e)
    log.info("computer sign-in saved (%s) by %s", where, client_ip(request))
    return web.json_response({"ok": True, "protected_by": where})


@require_auth
async def signin_delete(request):
    await asyncio.to_thread(vault.clear)
    return web.json_response({"ok": True})


@require_auth
async def signin_type(request):
    """Type the saved password (+Enter). With unlock=true, first wake the lock screen."""
    body = await request.json()
    creds = await asyncio.to_thread(vault.load)
    if not creds:
        return web.json_response({"error": "No sign-in saved yet (More → Computer sign-in)"}, status=400)

    def do():
        winsignin.sync_desktop()
        if body.get("unlock"):
            control.key("ctrl")       # dismisses the lock-screen curtain; harmless in a password box
            time.sleep(1.5)
        control.type_text(creds["password"])
        if body.get("enter", True):
            control.key("enter")
    await asyncio.get_running_loop().run_in_executor(INPUT_EXEC, do)
    log.info("saved password typed (unlock=%s) for %s", bool(body.get("unlock")), client_ip(request))
    return web.json_response({"ok": True})


@require_auth
async def signin_autologon(request):
    body = await request.json()
    bad = await _check_pocketdesk_password(request, body)
    if bad:
        return bad
    creds = await asyncio.to_thread(vault.load) or {}
    try:
        await asyncio.to_thread(winsignin.set_autologon, bool(body.get("enabled")),
                                creds.get("username", ""), creds.get("password", ""))
    except (ValueError, PermissionError, OSError) as e:
        return web.json_response({"error": str(e)}, status=400)
    log.warning("automatic sign-in %s by %s", "enabled" if body.get("enabled") else "disabled", client_ip(request))
    return web.json_response({"ok": True, "autologon": winsignin.autologon_status()})


@require_auth
async def cad(request):
    try:
        await run_input(winsignin.ctrl_alt_del)
    except (ValueError, OSError) as e:
        return web.json_response({"error": str(e)}, status=400)
    return web.json_response({"ok": True})


# ------------------------------------------------------------------ WebSocket

_proc_prev = None


def own_cpu_percent():
    """Share of the whole computer's processor that PocketDesk itself used since the last call."""
    global _proc_prev
    t = os.times()
    now = (t.user + t.system, time.monotonic())
    prev, _proc_prev = _proc_prev, now
    if not prev or now[1] - prev[1] < 0.5:
        return None
    return round(100 * (now[0] - prev[0]) / (now[1] - prev[1]) / (os.cpu_count() or 1))


_cpu_prev = None


def cpu_percent():
    """Whole-computer processor use since the last call, or None."""
    global _cpu_prev
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            i, k, u = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
            ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(i), ctypes.byref(k), ctypes.byref(u))
            v = lambda f: (f.dwHighDateTime << 32) | f.dwLowDateTime
            idle, total = v(i), v(k) + v(u)   # kernel time includes idle time
        else:
            with open("/proc/stat") as f:
                n = [int(x) for x in f.readline().split()[1:]]
            idle, total = n[3] + n[4], sum(n)
    except Exception:
        return None
    prev, _cpu_prev = _cpu_prev, (idle, total)
    if not prev or total <= prev[1]:
        return None
    return round(100 * (1 - (idle - prev[0]) / (total - prev[1])))

class Session:
    def __init__(self, ws):
        self.ws = ws
        self.monitor = 1
        self.window_id = None
        self.region = None
        self.view = None  # logical rect of the last frame
        self.req_dim = 1280
        self.dim = 1280
        self.req_quality = 65
        self.quality = 65
        self.auto = True
        self.fps = 20
        self.acked = asyncio.Event()
        self.acked.set()
        self.sent_at = 0.0
        self.rtt = 0.1
        self.last_hash = None
        self.last_cursor = None
        self.last_seq = 0       # last trackpad move applied (the phone reconciles against it)
        self.sent_seq = -1
        self.last_region_check = 0.0
        self.codec = "jpeg"     # or "h264" when the phone can decode it and PyAV is installed
        self.tf_task = None  # pending "did that tap land in a text box?" question
        # full resolution (graphics chip): dropped for a while when it can't keep the picture smooth
        self.full_off_until, self.full_backoff = 0.0, 120.0
        self.fr_at, self.fr_waited, self.fr_frames = time.monotonic(), 0.0, 0
        self.full_note = None
        self.clip_on = False    # share copy and paste with this viewer
        self.clip_from_viewer = None
        self.inflight = collections.deque()  # send times of frames the phone hasn't confirmed yet
        self.base_rtt = 1.0     # lowest recent round trip: the connection's own delay
        self.base_at = time.monotonic()
        self.vstate = {"fps": 30, "bitrate": 2_500_000}
        self.br_cap = 8_000_000
        self.waited = 0.0       # seconds spent waiting for the phone since the last bitrate decision
        self.br_ceiling = (0, 0.0)  # (bitrate, until): a level that just proved too much for the link
        self.last_br_change = time.monotonic()
        self.video_errors = 0
        self.cpu_dim = 1920     # largest picture this computer can encode in time (adjusted live)
        self.video_mode = False  # watching: favour smoothness over the lowest delay
        self.input_at = 0.0       # when the phone last sent a touch, click or key
        self.user_locked, self.lock_check = False, 0.0
        self.still_sent = False     # sharp still already sent for the current (unchanged) screen
        self.changed_at = 0.0       # when the screen last changed
        self.q_late = self.q_n = 0  # frames the phone saw delayed on the network / reported on
        self.late_n = self.ack_n = 0
        self.q_late = self.q_n = 0
        self.load_change = 0.0
        self.last_encoder = None
        self.stats_at = 0.0

    def to_abs(self, nx, ny):
        v = self.view
        return v["left"] + nx * v["width"], v["top"] + ny * v["height"]

    def on_ack(self, n=1, q=None):
        now = time.monotonic()
        if q is not None:  # the phone's measure of time spent on the network (not on this computer)
            self.q_n += 1
            if q / 1000 > (0.15 if self.video_mode else 0.08):
                self.q_late += 1
        sample = None
        for _ in range(min(n, len(self.inflight))):
            sample = now - self.inflight.popleft()
        if sample is not None:
            self.ack_n += 1
            if sample > self.base_rtt + (0.15 if self.video_mode else 0.08):  # spikes are brief; a backlog lasts
                self.late_n += 1
            self.rtt = 0.8 * self.rtt + 0.2 * sample
            # lowest recent delay; creeps up 2 ms a second so it follows a link that really got slower
            self.base_rtt = min(self.base_rtt + 0.002 * (now - self.base_at), sample)
            self.base_at = now
        if self.codec == "jpeg" and self.auto:
            if self.rtt > 0.30:
                if self.quality > 35:
                    self.quality -= 5
                elif self.dim > 640:
                    self.dim = int(self.dim * 0.85)
            elif self.rtt < 0.12:
                if self.dim < self.req_dim:
                    self.dim = min(self.req_dim, int(self.dim * 1.1) + 1)
                elif self.quality < self.req_quality:
                    self.quality += 2
        self.acked.set()

    def max_inflight(self):
        """Frames allowed on their way at once: enough to cover the round trip at the frame rate
        (so a slow link doesn't cap the frame rate), few enough that nothing piles up as delay."""
        if self.codec == "h264" and self.video_mode and time.monotonic() - self.input_at > 2:
            # watching: keep sending through Wi-Fi hiccups (the phone smooths them out); up to ~0.4 s
            return max(4, min(30, math.ceil((self.base_rtt + 0.35) * self.fps)))
        need = math.ceil(self.base_rtt * self.fps)
        return max(3, min(16, need + 4)) if self.codec == "h264" else max(2, min(4, need + 1))

    def adapt_bitrate(self):
        """Lower the video bitrate when frames keep backing up, raise it while things flow.
        Every change restarts the encoder (a big full frame), so only react to lasting trends,
        not to a single Wi-Fi hiccup."""
        now = time.monotonic()
        span = now - self.last_br_change
        if span < 4.0 or not self.ack_n:
            return
        late = self.late_n / self.ack_n                 # share of frames that arrived delayed
        stalled = self.waited / span                    # share of time we couldn't send
        if self.q_n >= 10:
            # The phone says how long frames sat on the network. Confirmations also come back late
            # when this computer is too busy to read them, and lowering the quality doesn't help that.
            late = self.q_late / self.q_n
            if late < 0.2:
                stalled = 0.0  # waiting, but not for the network
        ceiling = self.br_ceiling[0] if now < self.br_ceiling[1] else self.br_cap
        if late > 0.5 or stalled > 0.15:  # waiting 15%+ of the time: the link is full (a Wi-Fi spike is < 8%)
            self.br_ceiling = (int(self.vstate["bitrate"] * 0.9), now + 30)  # don't retry this level soon
            self.vstate["bitrate"] = max(300_000, int(self.vstate["bitrate"] * 0.75))
        elif late < 0.1 and stalled < 0.05 and span > 10.0 and self.vstate["bitrate"] < min(self.br_cap, ceiling):
            step = 1.15 if now < self.br_ceiling[1] else 1.4  # careful near a limit we just hit
            self.vstate["bitrate"] = min(self.br_cap, ceiling, int(self.vstate["bitrate"] * step))
        elif span < 10.0:
            return  # keep measuring
        self.last_br_change = now
        self.waited = 0.0
        self.late_n = self.ack_n = 0

    def hw_encoder(self):
        enc = self.vstate.get("encoder") or ""
        return bool(enc) and not enc.startswith(("libx264", "libopenh264"))

    def still_dim(self):
        """Size of the sharp picture sent once the screen settles, or 0 for none. Only when the screen
        has been still for a moment and nobody is touching it, and only as big as arrives in about
        0.6 s: a picture that takes longer holds up the live frames queued behind it."""
        br = self.vstate.get("bitrate", 0)
        if br < 1_000_000:
            return 0
        px = br / 8 * 0.6 / 0.2             # a sharp JPEG of a screen: about 0.2 bytes a pixel
        fit = int((px * 1.6) ** 0.5)        # longest side of a 16:10 picture of that many pixels
        d = min(max(self.dim, self.video_dim(), 640), fit)
        return d if d > self.video_dim() * 1.15 else 0     # not worth it if barely sharper

    def full_res_on(self):
        return bool(self.hw_encoder() and self.view and time.monotonic() >= self.full_off_until
                    and max(self.view["width"], self.view["height"]) > self.dim)

    def check_full_res(self):
        """Full resolution only while it keeps the picture smooth. If frames wait on the viewer
        (decoding and drawing big pictures takes it longer) or capturing them eats most of a frame's
        time, go back to the viewer's window size for a while; still screens are sent sharp anyway."""
        now = time.monotonic()
        span = now - self.fr_at
        if span < 4.0:
            return
        if self.full_res_on() and self.fr_frames >= 8:      # judged while things move on screen
            work = (self.vstate.get("cap_ms", 0) + self.vstate.get("enc_ms", 0)) / 1000
            budget = 1.0 / max(1, min(self.fps, 30))
            waiting = self.fr_waited / span
            if waiting > 0.2 or work > 0.7 * budget:
                self.full_off_until = now + self.full_backoff
                log.info("full resolution paused for %ds: waiting %.0f%%, capture+encode %.0f ms",
                         self.full_backoff, waiting * 100, work * 1000)
                self.full_note = "full resolution paused: it couldn't stay smooth"
                self.full_backoff = min(self.full_backoff * 3, 1800.0)
                self.vstate["force_key"] = True
        elif now >= self.full_off_until:
            self.full_note = None
        self.fr_at, self.fr_waited, self.fr_frames = now, 0.0, 0

    def video_dim(self):
        # at low bitrates a smaller picture stays sharper than a big blurry one
        br = self.vstate["bitrate"]
        cap = 2560 if br >= 4_000_000 else 1920 if br >= 2_000_000 else 1600 if br >= 1_200_000 else 1280 if br >= 700_000 else 960
        want = self.dim
        if self.full_res_on():
            # the graphics chip encodes: send the screen at its own resolution, not just the size of
            # the viewer's window, so the browser shrinks it smoothly and zooming in is sharp at once
            want = max(want, self.view["width"], self.view["height"])
        return min(want, cap, self.cpu_dim)

    def adapt_load(self, encoded):
        """If capturing + encoding takes longer than a frame lasts, the computer can't keep up:
        send a smaller picture rather than fewer frames. Grow back when there's room."""
        if not encoded:
            return
        now = time.monotonic()
        if self.vstate.get("encoder") != self.last_encoder:  # a different encoder: judge it afresh
            self.last_encoder = self.vstate.get("encoder")
            self.cpu_dim, self.load_change = 1920, now
            return
        # capture and encoding overlap when the computer is busy, so the slower one sets the pace
        work = max(self.vstate.get("cap_ms", 0), self.vstate.get("enc_ms", 0)) / 1000
        budget = 1.0 / min(self.fps, 30)  # shrink to protect 30 fps, not to chase 60
        size = max(self.vstate.get("size", (self.cpu_dim, 0)))
        if work > 0.9 * budget and now - self.load_change > 1.5 and size > 960:
            self.cpu_dim = max(960, int(size * 0.85))
            self.load_change = now
        elif work < 0.6 * budget and now - self.load_change > 4 and self.cpu_dim < 2560:
            self.cpu_dim = min(2560, int(self.cpu_dim * 1.15))
            self.load_change = now

    async def send_stats(self):
        now = time.monotonic()
        if now - self.stats_at < 2:
            return
        self.stats_at = now
        v = self.vstate
        await self.ws.send_json({"t": "stats", "codec": self.codec, "encoder": v.get("encoder"),
                                 "capture": v.get("capture"), "cap_ms": round(v.get("cap_ms", 0)),
                                 "enc_ms": round(v.get("enc_ms", 0)), "scale_ms": round(v.get("scale_ms", 0)), "conv": video.CONVERTER, "conv_info": video.CONV_INFO, "size": v.get("size"),
                                 "screen": [self.view["width"], self.view["height"]] if self.view else None,
                                 "full_note": self.full_note,
                                 "kbps": v["bitrate"] // 1000, "fps": self.fps,
                                 "cpu": cpu_percent(), "own_cpu": own_cpu_percent(),
                                 "gpu_note": capture._gpu["error"] if v.get("capture") != "gpu" else None,
                                 "enc_note": (video.WHY.get("h264_qsv") if platform.system() == "Windows"
                                              and (v.get("encoder") or "").startswith("libx264") else None)})

    async def stream(self):
        loop = asyncio.get_running_loop()
        try:
            await self._stream(loop)
        finally:
            capture.close_video(self.vstate)

    async def _stream(self, loop):
        while not self.ws.closed:
            # flow control: wait while enough frames are already on their way to the phone
            while len(self.inflight) >= self.max_inflight() and not self.ws.closed:
                self.acked.clear()
                w0 = time.monotonic()
                try:
                    await asyncio.wait_for(self.acked.wait(), 3.0)
                    self.waited += time.monotonic() - w0
                    self.fr_waited += time.monotonic() - w0
                except asyncio.TimeoutError:
                    self.inflight.clear()  # confirmations lost (phone asleep?): start over
                    self.vstate["force_key"] = True
            if self.codec == "h264":
                self.adapt_bitrate()
                self.check_full_res()
            t0 = time.monotonic()
            if t0 - self.lock_check > 1.0:  # tell the phone when the lock screen is up (it can't be seen from here)
                self.lock_check = t0
                lk = await asyncio.to_thread(winsignin.user_session_locked)
                if lk != self.user_locked:
                    self.user_locked = lk
                    await self.ws.send_json({"t": "lockstate", "locked": lk})
            if self.window_id and t0 - self.last_region_check > 1.0:
                self.last_region_check = t0
                w = await asyncio.to_thread(windows.get, self.window_id)
                if w is None:
                    self.window_id, self.region = None, None
                    await self.ws.send_json({"t": "window_closed"})
                else:
                    self.region = w
            try:
                if self.codec == "h264":
                    self.vstate["fps"] = self.fps
                    if self.last_hash is None:   # settings changed: send a fresh picture
                        self.vstate["force_key"] = True
                        self.last_hash = True
                    try:
                        packets, size, view = await asyncio.wait_for(capture.grab_video(
                            loop, self.monitor, self.region, self.video_dim(), self.vstate), 10.0)
                    except asyncio.TimeoutError:
                        # capture/encode froze (a graphics driver can hang): drop that encoder, fresh thread
                        enc = self.vstate.pop("enc", None)
                        log.warning("video capture froze (encoder %s): restarting it", getattr(enc, "name", None))
                        if enc is not None:
                            video.mark_broken(enc.name)
                        capture.reset_executor()
                        self.vstate.pop("last_full", None)
                        self.vstate.pop("prefetch", None)
                        raise RuntimeError("capture froze")
                    digest = True
                    frame = (packets, size) if packets else None
                    now = time.monotonic()
                    if packets:
                        self.still_sent = False
                        self.fr_frames += 1
                        self.changed_at = now
                    elif (not self.still_sent and not self.ws.closed and self.still_dim()
                          and now - self.changed_at > 0.7 and now - getattr(self, "input_at", 0) > 0.7):
                        # the screen stopped changing: send one sharp full-resolution picture
                        self.still_sent = True
                        st = await capture.still(loop, self.vstate, self.still_dim())
                        if st:
                            data, (w, h), sview = st
                            cur = control.cursor_pos()
                            ncur = [(cur[0] - sview["left"]) / sview["width"], (cur[1] - sview["top"]) / sview["height"]] if cur else None
                            await self.ws.send_json({"t": "frame", "fmt": "jpeg", "still": True, "view": sview, "cursor": ncur,
                                                     "seq": self.last_seq, "ts": round(time.monotonic() * 1000),
                                                     "rtt": round(self.rtt * 1000), "desk": capture.DESKTOP["name"],
                                                     "locked": winsignin.is_locked_desktop(capture.DESKTOP["name"]),
                                                     "w": w, "h": h, "q": 88})
                            await self.ws.send_bytes(data)
                            self.inflight.append(time.monotonic())
                    self.video_errors = 0
                    self.adapt_load(bool(packets))
                    await self.send_stats()
                else:
                    frame, view, digest = await capture.grab(
                        loop, self.monitor, self.region, self.dim, self.quality, self.last_hash)
            except Exception as e:  # display asleep, locked, etc.
                log.debug("capture failed: %s", e)
                if self.codec == "h264" and not self.user_locked:  # expected while locked: not a video problem
                    self.video_errors += 1
                    if self.video_errors >= 5:  # video keeps failing: go back to pictures
                        log.warning("video streaming failed (%s): using pictures", e)
                        self.codec = "jpeg"
                        await self.ws.send_json({"t": "codec", "codec": "jpeg"})
                await asyncio.sleep(0.5)
                continue
            self.view = view
            self.last_hash = digest
            seq = self.last_seq          # read before the position, so the position includes these moves
            cur = control.cursor_pos()
            ncur = None
            if cur:
                ncur = [(cur[0] - view["left"]) / view["width"], (cur[1] - view["top"]) / view["height"]]
            if frame:
                common = {"t": "frame", "view": view, "cursor": ncur, "seq": seq, "ts": round(t0 * 1000),
                          "rtt": round(self.rtt * 1000), "desk": capture.DESKTOP["name"],
                          "locked": winsignin.is_locked_desktop(capture.DESKTOP["name"])}
                if self.codec == "h264":
                    packets, (w, h, codec) = frame
                    for data, key in packets:
                        await self.ws.send_json({**common, "fmt": "h264", "key": key, "codec": codec, "w": w, "h": h,
                                                 "st": round(time.monotonic() * 1000),  # sent now
                                                 "kbps": self.vstate["bitrate"] // 1000})
                        await self.ws.send_bytes(data)
                        self.inflight.append(time.monotonic())
                else:
                    data, (w, h) = frame
                    await self.ws.send_json({**common, "w": w, "h": h, "q": self.quality})
                    await self.ws.send_bytes(data)
                    self.inflight.append(time.monotonic())
            elif ncur != self.last_cursor or seq != self.sent_seq:
                await self.ws.send_json({"t": "cursor", "cursor": ncur, "seq": seq})
            self.sent_seq = seq
            self.last_cursor = ncur
            await asyncio.sleep(max(0.0, 1.0 / self.fps - (time.monotonic() - t0)))

    async def handle(self, m):
        t = m.get("t")
        if t in ("touch", "move", "rel", "btn", "scroll", "scroll.smooth", "text") or (t == "key" and "k" in m):
            self.input_at = time.monotonic()  # someone's interacting: favour quick response over smoothing
        if t == "ack":
            q = m.get("q")
            self.on_ack(int(m.get("n", 1)), float(q) if isinstance(q, (int, float)) else None)
        elif t == "key" and "k" not in m:  # the phone's decoder needs a fresh start
            self.vstate["force_key"] = True
        elif t == "cfg":
            if "monitor" in m:
                self.monitor = int(m["monitor"])
                self.window_id = self.region = None
            if "dim" in m:
                self.req_dim = max(320, min(3840, int(m["dim"])))
                self.dim = self.req_dim if not self.auto else min(self.dim, self.req_dim) or self.req_dim
            if "quality" in m:
                q = m["quality"]
                self.auto = q == "auto"
                # video: picture quality sets the most bandwidth it may use
                self.br_cap = {35: 1_200_000, 60: 3_000_000, 85: 8_000_000}.get(None if q == "auto" else int(q), 8_000_000)
                self.vstate["bitrate"] = min(self.vstate["bitrate"], self.br_cap)
                self.req_quality = 70 if self.auto else max(20, min(95, int(q)))
                self.quality = self.req_quality
                if not self.auto:
                    self.dim = self.req_dim
            if "fps" in m:
                self.fps = max(1, min(60 if self.codec == "h264" else 30, int(m["fps"])))
            if "video" in m:
                self.video_mode = bool(m["video"])
            if "clip" in m:
                self.clip_on = bool(m["clip"]) and media.clipboard_supported()
                return
            self.last_hash = None
            self.vstate["force_key"] = True
        elif t == "window":
            wid = m.get("id")
            if wid:
                await asyncio.to_thread(windows.activate, wid, bool(m.get("maximize")))
                await asyncio.sleep(0.25)
                self.window_id = wid
                self.region = await asyncio.to_thread(windows.get, wid)
            else:
                self.window_id = self.region = None
            self.last_region_check = time.monotonic()
            self.last_hash = None
        elif t == "clip":       # the viewer is about to paste: put its clipboard on this PC first
            # answer every one, so the viewer can say whether it arrived and was kept
            ack = {"t": "clipack", "id": m.get("id"), "ok": False}
            if not self.clip_on:
                ack["err"] = "copy and paste sharing is off for this connection"
            else:
                text = str(m.get("text", ""))[:media.CLIP_MAX]
                text = text.replace("\r\n", "\n")   # as get_clipboard gives it, so it isn't sent back
                self.clip_from_viewer = text
                clip_hist_add(text)
                try:
                    await asyncio.to_thread(media.set_clipboard, text)
                    ack["ok"] = True
                except Exception as e:
                    ack["err"] = str(e)[:300] or type(e).__name__
                    log.warning("couldn't put the viewer's clipboard on this PC: %s", e)
            if m.get("id") is not None:
                await self.ws.send_json(ack)
        elif self.view is None:
            return
        elif t == "touch":
            x, y = self.to_abs(min(max(m["x"], 0), 1), min(max(m["y"], 0), 1))
            await run_input(control.touch, m["a"], x, y)
        elif t in ("move", "rel", "btn", "scroll", "key", "text"):
            await run_input(self._input, m)
            if "seq" in m:
                self.last_seq = int(m["seq"])
        if m.get("tf"):   # a finger tapped: tell the phone whether that landed in a text box
            if self.tf_task:
                self.tf_task.cancel()
            self.tf_task = asyncio.create_task(self.report_text_focus())
        self.last_cursor = None  # make sure cursor updates promptly

    async def watch_clipboard(self):
        """Send what's copied on this PC to the viewer, so pasting there just works."""
        win = platform.system() == "Windows"
        seq = last = None
        try:
            if win:
                seq = media.clipboard_seq()
            elif media.clipboard_supported():
                last = await asyncio.to_thread(media.get_clipboard)
            else:
                return
        except Exception:
            return
        while not self.ws.closed:
            await asyncio.sleep(0.35 if win else 1.5)
            if not self.clip_on:
                continue
            try:
                if win:
                    n = media.clipboard_seq()       # cheap: just a counter
                    if n == seq:
                        continue
                    seq = n
                text = await asyncio.to_thread(media.get_clipboard)
            except Exception:
                continue
            if text == last:
                continue
            last = text
            if not text or len(text) > media.CLIP_MAX or text == self.clip_from_viewer:
                continue    # nothing to send, too big, or just came from the viewer
            self.clip_from_viewer = None
            if not self.ws.closed:
                await self.ws.send_json({"t": "clip", "text": text})

    async def report_text_focus(self):
        # the app needs a moment to move focus there; some take longer, so ask again if not yet
        on = None
        for wait in (0.2, 0.45):
            await asyncio.sleep(wait)
            on = await textfocus.in_text_box()
            if on is None or on:
                break
        if on is not None and not self.ws.closed:
            await self.ws.send_json({"t": "textfocus", "on": on})


    def _input(self, m):
        t = m["t"]
        if t == "move":
            control.move_abs(*self.to_abs(m["x"], m["y"]))
        elif t == "rel":
            v = self.view
            control.move_rel(m["dx"] * v["width"], m["dy"] * v["height"],
                             (v["left"], v["top"], v["width"], v["height"]))
        elif t == "btn":
            if "x" in m:
                control.move_abs(*self.to_abs(m["x"], m["y"]))
            control.button(m.get("b", "left"), m.get("a", "click"), m.get("n", 1))
        elif t == "scroll":
            if m.get("smooth"):
                control.scroll_smooth(float(m.get("dx", 0)), float(m.get("dy", 0)))
            else:
                control.scroll(m.get("dx", 0), m.get("dy", 0))
        elif t == "key":
            n = max(1, min(int(m.get("n", 1)), 800))  # repeated presses: the player bar's long skips
            for i in range(n):
                control.key(m["k"], m.get("a", "press"), m.get("mods", []))
                if i + 1 < n:
                    time.sleep(0.012)
        elif t == "text":
            control.type_text(m["s"])


async def ws_handler(request):
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 20, compress=False)  # frames are already compressed
    await ws.prepare(request)
    try:
        first = await asyncio.wait_for(ws.receive_json(), timeout=10)
    except Exception:
        await ws.close(code=4000, message=b"auth timeout")   # not a wrong password: the viewer retries
        return ws
    if first.get("t") != "auth" or not auth.check_token(CFG["secret"], first.get("token", "")):
        await ws.close(code=4001, message=b"unauthorized")
        return ws
    log.info("viewer connected: %s", client_ip(request))
    stay_awake(+1)
    try:
        await run_input(wake_display)
    except Exception:
        pass
    s = Session(ws)
    if "h264" in (first.get("codecs") or []) and video.AVAILABLE:
        s.codec = "h264"
    await ws.send_json({"t": "codec", "codec": s.codec})
    log.info("streaming %s", "H.264 video" if s.codec == "h264" else "pictures")
    for k in ("monitor", "dim", "quality", "fps", "video", "clip"):
        if k in first:
            await s.handle({"t": "cfg", k: first[k]})
    task = asyncio.create_task(s.stream())
    clip_task = asyncio.create_task(s.watch_clipboard())

    async def keep_touch_alive():
        while not ws.closed:
            await asyncio.sleep(0.07)
            if control.touch_active():
                try:
                    await run_input(control.touch_refresh)
                except Exception:
                    pass
    keepalive = asyncio.create_task(keep_touch_alive())
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                await s.handle(json.loads(msg.data))
            except Exception as e:
                log.warning("bad message %s: %s", msg.data[:200], e)
                await ws.send_json({"t": "error", "msg": str(e)})
    finally:
        stay_awake(-1)  # first: the awaits below can be cut short when the connection drops
        task.cancel()
        clip_task.cancel()
        keepalive.cancel()
        try:  # never leave a finger "stuck" on the screen
            await run_input(control.touch, "cancel", 0, 0)
        except BaseException:
            pass
        log.info("viewer disconnected: %s", client_ip(request))
    return ws


_viewers = 0
_awake_until = 0.0
AWAKE_EVERY = 20


def stay_awake(delta):
    """While a phone is watching, keep the computer from sleeping and its screen from turning off
    (watching a video doesn't count as 'activity' to Windows, and a sleeping PC drops the phone).
    Kept for 2 minutes after the last phone leaves, since phones drop briefly (switching apps,
    screen dimming): letting go at once could switch the screen straight off."""
    global _viewers, _awake_until
    _viewers = max(0, _viewers + delta)
    if not _viewers:
        _awake_until = time.monotonic() + 120
    _apply_awake()


def _apply_awake():
    """Runs on the event loop thread (the request belongs to the thread that makes it)."""
    if platform.system() != "Windows":
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x1, 0x2
        on = _viewers or time.monotonic() < _awake_until
        ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | (ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED if on else 0))
    except Exception:
        pass


# ------------------------------------------------------------------ recent copies
# The last 50 things copied on this PC (whether or not anyone is connected) or pasted onto it from
# a viewer, for the Clipboard sheet's "Recent copies". Saved encrypted (copies can be private) so
# a restart or update doesn't empty it; it never leaves this computer except to a signed-in viewer.
CLIP_HIST_MAX, CLIP_HIST_ITEM = 50, 20000
CLIP_HIST_FILE = os.path.join(HERE, "clip_history.dat")
CLIP_HIST = []          # [{"t": text, "ts": unix ms copied}], newest first
_clip_save = {"pending": False, "cleared": 0}


def _now_ms():
    return int(time.time() * 1000)


def _clip_hist_merge(entries, src="pd"):
    """Add (text, ts) entries; one per text (the latest time), newest first, 50 at most."""
    # one entry per text: Windows' history keeps \r\n line ends, copies seen here have \n
    norm = lambda t: t.replace("\r\n", "\n")
    seen = {}
    for e in CLIP_HIST:
        e["t"] = norm(e["t"])
        if e["t"] not in seen or e["ts"] > seen[e["t"]]["ts"]:
            seen[e["t"]] = e
    for t, ts in entries:
        if not isinstance(t, str) or not t.strip() or len(t) > CLIP_HIST_ITEM or ts <= _clip_save["cleared"]:
            continue
        t = norm(t)
        if t in seen:
            if ts > seen[t]["ts"]:
                seen[t]["ts"], seen[t]["src"] = ts, src
        else:
            seen[t] = {"t": t, "ts": ts, "src": src}
    CLIP_HIST[:] = sorted(seen.values(), key=lambda e: -e["ts"])[:CLIP_HIST_MAX]


def _clip_hist_load():
    try:
        import vault
        with open(CLIP_HIST_FILE, encoding="ascii") as f:
            d = json.loads(vault.unseal(f.read().strip()).decode("utf-8"))
        if isinstance(d, list):     # the first version kept plain texts
            d = {"items": [{"t": t, "ts": 0} for t in d if isinstance(t, str)]}
        _clip_save["cleared"] = int(d.get("cleared") or 0)
        for e in d.get("items", []):
            if isinstance(e, dict):
                _clip_hist_merge([(e.get("t"), int(e.get("ts") or 0))], e.get("src", "pd"))
    except FileNotFoundError:
        pass
    except Exception as e:
        log.info("couldn't read the saved recent copies: %s", e)


def _clip_hist_write(items):
    import vault
    tmp = CLIP_HIST_FILE + ".tmp"
    with open(tmp, "w", encoding="ascii") as f:
        f.write(vault.seal(json.dumps({"items": items, "cleared": _clip_save["cleared"]}).encode("utf-8")))
    os.replace(tmp, CLIP_HIST_FILE)


def clip_hist_save_soon():
    """Save a few seconds later, once a burst of copies is over."""
    if _clip_save["pending"]:
        return
    _clip_save["pending"] = True

    async def later():
        await asyncio.sleep(3)
        _clip_save["pending"] = False
        try:
            await asyncio.to_thread(_clip_hist_write, [dict(e) for e in CLIP_HIST])
        except Exception as e:
            log.info("couldn't save the recent copies: %s", e)
    asyncio.get_running_loop().create_task(later())


def clip_hist_add(text, src="pd", ts=None):
    if not isinstance(text, str) or not text.strip() or len(text) > CLIP_HIST_ITEM:
        return
    now = _now_ms()
    # a time from another computer (the copy helper may send a few late): within the last week, not ahead
    ts = int(ts) if isinstance(ts, (int, float)) and now - 7 * 86400e3 < ts <= now else now
    _clip_hist_merge([(text, ts)], src)
    clip_hist_save_soon()


_hist_import = {"off": False, "at": -1e9, "status": None}


async def clip_hist_import():
    """Bring in Windows' own clipboard history (Win+V), so the list isn't empty after a restart.
    Copies seen by PocketDesk stay first; the rest follow in Windows' order."""
    if _hist_import["off"] or time.monotonic() - _hist_import["at"] < 15:
        return
    _hist_import["at"] = time.monotonic()
    try:
        status, items = await asyncio.to_thread(media.clipboard_history)
    except Exception as e:
        log.info("couldn't read Windows' clipboard history: %s", e)
        _hist_import["status"] = str(e)[:160] or type(e).__name__
        return
    _hist_import["status"] = status
    if status != "Success":
        log.info("Windows' clipboard history: %s", status)
        _hist_import["off"] = status == "unsupported"
        return
    _hist_import["read"], _hist_import["read_at"] = len(items), _now_ms()
    _hist_import.update(getattr(media.clipboard_history, "last", {}) or {})
    _hist_import["newest"] = max((ts for _, ts in items), default=0)
    before = [dict(e) for e in CLIP_HIST]
    _clip_hist_merge(items, "win")
    if CLIP_HIST != before:
        clip_hist_save_soon()
    log.debug("read %d entries from Windows' clipboard history", len(items))


async def _clip_hist_loop(app):
    await asyncio.to_thread(_clip_hist_load)

    async def loop():
        await clip_hist_import()
        win = platform.system() == "Windows"
        if not win and not media.clipboard_supported():
            return
        seq = None
        while True:
            await asyncio.sleep(0.5 if win else 2.0)
            try:
                if win:
                    n = media.clipboard_seq()       # cheap: just a counter
                    if n == seq:
                        continue
                    seq = n                         # (the first look takes what's already copied)
                text = await asyncio.to_thread(media.get_clipboard)
            except Exception:
                continue
            if text and (not CLIP_HIST or CLIP_HIST[0]["t"] != text):
                clip_hist_add(text)
    app["clip_hist_loop"] = asyncio.create_task(loop())


@require_auth
async def cliphist_get(request):
    await clip_hist_import()        # if it didn't work at start-up (e.g. signed out then), try again
    h = _hist_import
    return web.json_response({"items": [e["t"] for e in CLIP_HIST],
                              "info": [{"ts": e["ts"], "src": e.get("src", "pd")} for e in CLIP_HIST],
                              "now": _now_ms(), "windows_history": h["status"],
                              "win_read": h.get("read"), "win_read_at": h.get("read_at"), "win_newest": h.get("newest"),
                              "win_other": (h.get("other") or 0) + (h.get("failed") or 0), "win_total": h.get("total")})


@require_auth
async def cliphist_clear(request):
    CLIP_HIST.clear()
    _clip_save["cleared"] = _now_ms()   # what Windows' own history still holds stays out
    clip_hist_save_soon()
    return web.json_response({"ok": True})


async def _keep_awake_loop(app):
    """Repeat the request every 20 s, so nothing that clears it (a driver, a power plan change)
    lets the screen go off for long while a phone is watching."""
    async def loop():
        while True:
            await asyncio.sleep(AWAKE_EVERY)
            _apply_awake()
    app["awake_loop"] = asyncio.create_task(loop())


def wake_display():
    """A zero-distance mouse move: turns the computer's screen back on if it went off."""
    if platform.system() == "Windows":
        try:
            import ctypes
            ctypes.windll.user32.mouse_event(0x0001, 0, 0, 0, 0)  # MOUSEEVENTF_MOVE
        except Exception:
            pass


# ------------------------------------------------------------------ app
async def index_page(request):
    """index.html with its script and style links stamped with their file versions, so a phone
    can never pair a new page with an old copy of the app's code."""
    with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as f:
        html = f.read()
    for asset in ("app.js", "app.css"):
        v = int(os.path.getmtime(os.path.join(STATIC, asset)))
        html = html.replace(f'"s/{asset}"', f'"s/{asset}?v={v}"')
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})


def static_file(name, ctype=None):
    async def h(request):
        resp = web.FileResponse(os.path.join(STATIC, name))
        if ctype:
            resp.content_type = ctype
        resp.headers["Cache-Control"] = "no-cache"
        return resp
    return h


def make_app():
    app = web.Application(middlewares=[security_headers])
    app.on_startup.append(_keep_awake_loop)
    app.on_startup.append(_clip_hist_loop)
    app.router.add_get("/api/cliphist", cliphist_get)
    import copyhelper
    copyhelper.setup(app, CFG, require_auth, limiter, client_ip, clip_hist_add, log)
    app.router.add_delete("/api/cliphist", cliphist_clear)
    app.router.add_get("/", index_page)
    app.router.add_get("/sw.js", static_file("sw.js", "application/javascript"))
    app.router.add_get("/manifest.webmanifest", static_file("manifest.webmanifest", "application/manifest+json"))
    app.router.add_post("/api/login", login)
    app.router.add_get("/api/info", info)
    app.router.add_get("/api/windows", list_windows)
    app.router.add_post("/api/power", power)
    app.router.add_get("/api/signin", signin_get)
    app.router.add_post("/api/signin", signin_save)
    app.router.add_delete("/api/signin", signin_delete)
    app.router.add_post("/api/signin/type", signin_type)
    app.router.add_post("/api/signin/autologon", signin_autologon)
    app.router.add_post("/api/cad", cad)
    app.router.add_get("/ws", ws_handler)
    files.setup(app, require_auth, CFG, log)
    updater.setup(app, require_auth, CFG, viewers=lambda: _viewers)
    media.setup(app, require_auth, CFG, log, run_input)
    app.router.add_static("/s/", STATIC)
    return app


def set_password():
    cfg = auth.load_config()
    while True:
        p1 = getpass.getpass("New PocketDesk password (min 10 chars): ")
        if len(p1) < 10:
            print("Too short.")
            continue
        if p1 != getpass.getpass("Repeat: "):
            print("Didn't match.")
            continue
        break
    cfg["password_hash"] = auth.hash_password(p1)
    cfg["secret"] = secrets.token_hex(32)  # invalidates all existing sessions
    auth.save_config(cfg)
    print(f"Saved to {auth.CONFIG_PATH}")


def main():
    ap = argparse.ArgumentParser(description="PocketDesk host agent")
    ap.add_argument("--set-password", action="store_true")
    ap.add_argument("--bind", default=None, help="address to listen on (default 0.0.0.0)")
    ap.add_argument("--port", type=int, default=None, help="port (default 8765)")
    ap.add_argument("--cert", help="TLS certificate (PEM)")
    ap.add_argument("--key", help="TLS private key (PEM)")
    ap.add_argument("--system-agent", action="store_true", help=argparse.SUPPRESS)  # launched by winservice.py
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    if a.set_password:
        set_password()
        return
    if a.system_agent:
        winsignin.SYSTEM_MODE = True
    # always keep a log next to server.py (pythonw has no console to show errors in)
    from logging.handlers import RotatingFileHandler
    fh = RotatingFileHandler(os.path.join(HERE, "pocketdesk-service.log" if a.system_agent else "pocketdesk.log"),
                             maxBytes=1 << 20, backupCount=1, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger().addHandler(fh)
    if _BOOT_NOTE:
        log.info("%s", _BOOT_NOTE)
    log.info("video library %s", getattr(getattr(video, "av", None), "__version__", "not installed"))
    CFG.update(auth.load_config())
    if "password_hash" not in CFG:
        print("No password set. Run:  python server.py --set-password")
        sys.exit(1)

    bind = a.bind or CFG.get("bind", "0.0.0.0")
    port = a.port or CFG.get("port", 8765)
    ssl_ctx = None
    cert, key = a.cert or CFG.get("tls_cert"), a.key or CFG.get("tls_key")
    if cert and key:
        import ssl
        ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_ctx.load_cert_chain(cert, key)

    scheme = "https" if ssl_ctx else "http"
    print(f"\nPocketDesk running on {platform.system()} — open {scheme}://{local_ip()}:{port} on your phone")
    print(f"Wake-on-LAN MAC address for the relay: {mac_address()}\n")
    import threading
    threading.Thread(target=video.ensure_opencv, name="opencv-install", daemon=True).start()
    web.run_app(make_app(), host=bind, port=port, ssl_context=ssl_ctx, print=None, access_log=None)


if __name__ == "__main__":
    main()
