#!/usr/bin/env python3
"""PocketDesk host agent: streams your screen to a phone and accepts touch input.

Usage:
    python server.py --set-password          # first run
    python server.py [--port 8765] [--bind 0.0.0.0] [--cert c.pem --key k.pem]
"""
import argparse
import asyncio
import getpass
import json
import logging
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

import auth
import capture
import control
import files
import media
import vault
import windows
import updater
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
        "monitors": capture.monitors(),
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

    def to_abs(self, nx, ny):
        v = self.view
        return v["left"] + nx * v["width"], v["top"] + ny * v["height"]

    def on_ack(self):
        self.rtt = 0.8 * self.rtt + 0.2 * (time.monotonic() - self.sent_at)
        if self.auto:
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

    async def stream(self):
        loop = asyncio.get_running_loop()
        while not self.ws.closed:
            await self.acked.wait()
            t0 = time.monotonic()
            if self.window_id and t0 - self.last_region_check > 1.0:
                self.last_region_check = t0
                w = await asyncio.to_thread(windows.get, self.window_id)
                if w is None:
                    self.window_id, self.region = None, None
                    await self.ws.send_json({"t": "window_closed"})
                else:
                    self.region = w
            try:
                frame, view, digest = await capture.grab(
                    loop, self.monitor, self.region, self.dim, self.quality, self.last_hash)
            except Exception as e:  # display asleep, locked, etc.
                log.debug("capture failed: %s", e)
                await asyncio.sleep(0.5)
                continue
            self.view = view
            seq = self.last_seq          # read before the position, so the position includes these moves
            cur = control.cursor_pos()
            ncur = None
            if cur:
                ncur = [(cur[0] - view["left"]) / view["width"], (cur[1] - view["top"]) / view["height"]]
            if frame:
                data, (w, h) = frame
                self.last_hash = digest
                await self.ws.send_json({"t": "frame", "w": w, "h": h, "view": view, "cursor": ncur, "seq": seq,
                                         "q": self.quality, "rtt": round(self.rtt * 1000),
                                         "desk": capture.DESKTOP["name"],
                                         "locked": winsignin.is_locked_desktop(capture.DESKTOP["name"])})
                await self.ws.send_bytes(data)
                self.acked.clear()
                self.sent_at = time.monotonic()
            elif ncur != self.last_cursor or seq != self.sent_seq:
                await self.ws.send_json({"t": "cursor", "cursor": ncur, "seq": seq})
            self.sent_seq = seq
            self.last_cursor = ncur
            await asyncio.sleep(max(0.0, 1.0 / self.fps - (time.monotonic() - t0)))

    async def handle(self, m):
        t = m.get("t")
        if t == "ack":
            self.on_ack()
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
                self.req_quality = 70 if self.auto else max(20, min(95, int(q)))
                self.quality = self.req_quality
                if not self.auto:
                    self.dim = self.req_dim
            if "fps" in m:
                self.fps = max(1, min(30, int(m["fps"])))
            self.last_hash = None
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
        elif self.view is None:
            return
        elif t == "touch":
            x, y = self.to_abs(min(max(m["x"], 0), 1), min(max(m["y"], 0), 1))
            await run_input(control.touch, m["a"], x, y)
        elif t in ("move", "rel", "btn", "scroll", "key", "text"):
            await run_input(self._input, m)
            if "seq" in m:
                self.last_seq = int(m["seq"])
        self.last_cursor = None  # make sure cursor updates promptly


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
            control.scroll(m.get("dx", 0), m.get("dy", 0))
        elif t == "key":
            control.key(m["k"], m.get("a", "press"), m.get("mods", []))
        elif t == "text":
            control.type_text(m["s"])


async def ws_handler(request):
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 20)
    await ws.prepare(request)
    try:
        first = await asyncio.wait_for(ws.receive_json(), timeout=10)
    except Exception:
        await ws.close(code=4001, message=b"auth required")
        return ws
    if first.get("t") != "auth" or not auth.check_token(CFG["secret"], first.get("token", "")):
        await ws.close(code=4001, message=b"unauthorized")
        return ws
    log.info("viewer connected: %s", client_ip(request))
    s = Session(ws)
    for k in ("monitor", "dim", "quality", "fps"):
        if k in first:
            await s.handle({"t": "cfg", k: first[k]})
    task = asyncio.create_task(s.stream())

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
        task.cancel()
        keepalive.cancel()
        try:  # never leave a finger "stuck" on the screen
            await run_input(control.touch, "cancel", 0, 0)
        except Exception:
            pass
        log.info("viewer disconnected: %s", client_ip(request))
    return ws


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
    updater.setup(app, require_auth, CFG)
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
        logging.getLogger().addHandler(logging.FileHandler(os.path.join(HERE, "pocketdesk-service.log")))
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
    web.run_app(make_app(), host=bind, port=port, ssl_context=ssl_ctx, print=None, access_log=None)


if __name__ == "__main__":
    main()
