"""Copy helper: a small background program for another Windows computer (the laptop PocketDesk
is used from) that sends every text copied there to this PC's Recent copies, even while the
PocketDesk window is closed. A browser can only see that computer's clipboard while the page is
in front; the helper sees every copy.

The helper gets its own key, which only lets it add to Recent copies: it can't see the screen,
press keys or read anything. Keys are stored hashed in config.json and can all be removed at once.
"""
import hashlib
import hmac
import json
import os
import secrets
import time

from aiohttp import web

import auth

HERE = os.path.dirname(os.path.abspath(__file__))
SEEN = {}      # key id -> {"last": epoch s, "count": n} since PocketDesk started


def _hash(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _keys(cfg):
    return [k for k in cfg.get("helper_keys", []) if isinstance(k, dict) and k.get("hash")]


def find_key(cfg, key):
    if not key or not key.startswith("pdh_") or len(key) > 100:
        return None
    h = _hash(key)
    for k in _keys(cfg):
        if hmac.compare_digest(k["hash"], h):
            return k
    return None


def _cert_pin(cfg):
    """SHA-256 of this PC's HTTPS certificate, if it serves HTTPS, so the helper can trust exactly it."""
    cert = cfg.get("tls_cert")
    if not cert:
        return ""
    try:
        import ssl
        with open(cert, encoding="ascii") as f:
            der = ssl.PEM_cert_to_DER_cert(f.read())
        return hashlib.sha256(der).hexdigest().upper()
    except Exception:
        return ""


def installer(url, key, pin, pc_name):
    with open(os.path.join(HERE, "copyhelper_template.cmd"), encoding="ascii") as f:
        t = f.read()
    for a, b in (("@@URL@@", url), ("@@KEY@@", key), ("@@PIN@@", pin), ("@@PC@@", pc_name)):
        t = t.replace(a, b)
    return t.replace("\r\n", "\n").replace("\n", "\r\n")      # cmd files want Windows line ends


def setup(app, cfg, require_auth, limiter, client_ip, clip_hist_add, log):
    import platform

    @require_auth
    async def h_status(request):
        now = time.time()
        out = []
        for k in _keys(cfg):
            s = SEEN.get(k.get("id"), {})
            out.append({"name": k.get("name", ""), "created": k.get("created"),
                        "last": s.get("last"), "count": s.get("count", 0)})
        return web.json_response({"helpers": out, "now": now})

    @require_auth
    async def h_installer(request):
        body = await request.json()
        name = str(body.get("name") or "a laptop")[:60]
        url = str(body.get("url") or "").rstrip("/")[:300]
        if not (url.startswith("http://") or url.startswith("https://")) or any(c in url for c in "'\"` \r\n%"):
            return web.json_response({"error": "bad address"}, status=400)
        key = "pdh_" + secrets.token_urlsafe(32)
        entry = {"id": secrets.token_hex(6), "hash": _hash(key), "name": name, "created": int(time.time())}
        disk = auth.load_config()
        disk["helper_keys"] = [k for k in disk.get("helper_keys", []) if isinstance(k, dict)][-9:] + [entry]
        auth.save_config(disk)
        cfg["helper_keys"] = disk["helper_keys"]
        pc = "".join(c for c in (platform.node() or "the PC") if c.isalnum() or c in "-_ .")[:40] or "the PC"
        text = installer(url, key, _cert_pin(cfg), pc)
        return web.Response(text=text, content_type="application/octet-stream", charset="ascii",
                            headers={"Content-Disposition": 'attachment; filename="PocketDesk copy helper.cmd"'})

    @require_auth
    async def h_remove(request):
        disk = auth.load_config()
        disk["helper_keys"] = []
        auth.save_config(disk)
        cfg["helper_keys"] = []
        SEEN.clear()
        return web.json_response({"ok": True})

    async def h_clip(request):
        ip = client_ip(request)
        if limiter.is_locked(ip):
            return web.json_response({"error": "too many wrong keys, try later"}, status=429)
        k = find_key(cfg, request.headers.get("X-PocketDesk-Key", ""))
        if not k:
            limiter.fail(ip)
            return web.json_response({"error": "unknown key: download the helper again"}, status=401)
        try:
            body = json.loads(await request.read() or b"{}")
        except ValueError:
            return web.json_response({"error": "bad request"}, status=400)
        s = SEEN.setdefault(k.get("id"), {"count": 0})
        s["last"] = time.time()
        if body.get("ping"):
            return web.json_response({"ok": True, "pc": platform.node()})
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            return web.json_response({"ok": True, "skipped": "empty"})
        s["count"] = s.get("count", 0) + 1
        clip_hist_add(text, "dev", body.get("ts"))
        return web.json_response({"ok": True})

    app.router.add_get("/api/helper", h_status)
    app.router.add_post("/api/helper/installer", h_installer)
    app.router.add_delete("/api/helper", h_remove)
    app.router.add_post("/api/helper/clip", h_clip)
