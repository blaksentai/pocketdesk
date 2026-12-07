"""File transfer between the phone and the computer.

GET  /api/files/places          common folders + drives
GET  /api/files/list?path=      folder listing
POST /api/files/upload?dir=&name=   raw body upload (phone -> PC), streamed to disk
POST /api/files/link            {path} -> short-lived download URL (so the phone's browser can download it)
GET  /api/files/get?t=          the download itself (token-authorised, works as a plain link)
POST /api/files/open            {path} open the file on the PC with its default app
POST /share                     the phone's share sheet (photos, files, links from other apps)
POST /api/share/claim           {id} the signed-in app accepts what was shared
"""
import asyncio
import json
import os
import platform
import secrets
import shutil
import string
import subprocess
import tempfile
import time
import urllib.parse

from aiohttp import web

import auth
import winsignin

SYSTEM = platform.system()
INBOX_NAME = "PocketDesk"


def user_home():
    """The signed-in user's home folder. Under the Windows unlock service we run as SYSTEM,
    whose own 'home' is a system folder, so look up the console user's profile instead."""
    if SYSTEM == "Windows" and winsignin.SYSTEM_MODE:
        try:
            import ctypes
            from ctypes import wintypes
            wts = ctypes.windll.wtsapi32
            sid = ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()
            buf, n = wintypes.LPWSTR(), wintypes.DWORD()
            if wts.WTSQuerySessionInformationW(None, sid, 5, ctypes.byref(buf), ctypes.byref(n)):  # WTSUserName
                name = buf.value
                wts.WTSFreeMemory(buf)
                path = os.path.join(os.environ.get("SystemDrive", "C:") + "\\", "Users", name)
                if name and os.path.isdir(path):
                    return path
        except Exception:
            pass
    return os.path.expanduser("~")


def places():
    home = user_home()
    out = [{"name": "Home", "path": home}]
    for label in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music"):
        for cand in (os.path.join(home, label), os.path.join(home, "OneDrive", label)):
            if os.path.isdir(cand):
                out.append({"name": label, "path": cand})
                break
    out.insert(1, {"name": "Received from phone", "path": inbox()})
    if SYSTEM == "Windows":
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            if os.path.exists(root):
                out.append({"name": f"Drive {letter}:", "path": root, "drive": True})
    else:
        out.append({"name": "Computer", "path": "/", "drive": True})
    return out


def inbox():
    home = user_home()
    base = os.path.join(home, "Downloads") if os.path.isdir(os.path.join(home, "Downloads")) else home
    path = os.path.join(base, INBOX_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def listing(path):
    path = os.path.abspath(path)
    items = []
    with os.scandir(path) as it:
        for e in it:
            if e.name.startswith(".") or e.name.lower() in ("desktop.ini", "thumbs.db", "$recycle.bin"):
                continue
            try:
                st = e.stat()
                is_dir = e.is_dir()
            except OSError:
                continue
            items.append({"name": e.name, "path": e.path, "dir": is_dir,
                          "size": 0 if is_dir else st.st_size, "mtime": int(st.st_mtime)})
    items.sort(key=lambda i: (not i["dir"], i["name"].lower()))
    parent = os.path.dirname(path.rstrip("\\/")) or None
    if parent == path:
        parent = None
    return {"path": path, "parent": parent, "items": items}


def safe_name(name):
    name = os.path.basename(name.replace("\\", "/")).strip() or "file"
    for ch in '<>:"/\\|?*\x00':
        name = name.replace(ch, "_")
    return name[:180]


def unique_path(folder, name):
    base, ext = os.path.splitext(name)
    path, i = os.path.join(folder, name), 1
    while os.path.exists(path):
        path = os.path.join(folder, f"{base} ({i}){ext}")
        i += 1
    return path


def open_on_pc(path):
    if winsignin.SYSTEM_MODE:
        raise ValueError("Opening files isn't available while running as the unlock service")
    if SYSTEM == "Windows":
        os.startfile(path)
    elif SYSTEM == "Darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ------------------------------------------------------------------ share sheet
# Android posts shared items straight to /share, without the app's sign-in. They wait in a
# temporary folder until the signed-in app claims them (then they go to the inbox), and are
# deleted after a while if nobody does.
PENDING_DIR = os.path.join(tempfile.gettempdir(), "pocketdesk-share")
PENDING_TTL = 30 * 60
SHARE_LIMIT = 2 << 30  # 2 GB per share


def _clean_pending():
    if not os.path.isdir(PENDING_DIR):
        return
    for name in os.listdir(PENDING_DIR):
        path = os.path.join(PENDING_DIR, name)
        try:
            if time.time() - os.path.getmtime(path) > PENDING_TTL:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def claim_share(share_id):
    if not share_id or not all(c.isalnum() or c in "-_" for c in share_id):
        raise ValueError("Unknown share")
    src = os.path.join(PENDING_DIR, share_id)
    meta_path = os.path.join(src, "meta.json")
    if not os.path.isfile(meta_path):
        raise ValueError("This shared item has expired. Share it again.")
    with open(meta_path, encoding="utf-8") as f:
        meta = json.load(f)
    dest = inbox()
    saved = []
    for i, name in enumerate(meta.get("files", [])):
        target = unique_path(dest, name)
        shutil.move(os.path.join(src, f"f{i}"), target)
        saved.append({"name": os.path.basename(target), "path": target, "size": os.path.getsize(target)})
    shutil.rmtree(src, ignore_errors=True)
    return {"files": saved, "text": meta.get("text", ""), "url": meta.get("url", ""), "inbox": dest}


def setup(app, require_auth, cfg, log):
    async def h_share(request):
        await asyncio.to_thread(_clean_pending)
        share_id = secrets.token_urlsafe(12)
        folder = os.path.join(PENDING_DIR, share_id)
        os.makedirs(folder, exist_ok=True)
        meta = {"files": [], "title": "", "text": "", "url": ""}
        total = 0
        try:
            reader = await request.multipart()
            async for part in reader:
                if part.filename:
                    with open(os.path.join(folder, f"f{len(meta['files'])}"), "wb") as f:
                        while chunk := await part.read_chunk(1 << 16):
                            total += len(chunk)
                            if total > SHARE_LIMIT:
                                raise ValueError("too large")
                            f.write(chunk)
                    meta["files"].append(safe_name(part.filename))
                elif part.name in ("title", "text", "url"):
                    meta[part.name] = (await part.text())[:20000]
        except Exception as e:
            shutil.rmtree(folder, ignore_errors=True)
            log.warning("share failed: %s", e)
            raise web.HTTPSeeOther("/?share_failed=1")
        with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)
        log.info("share received: %d file(s), %d bytes", len(meta["files"]), total)
        raise web.HTTPSeeOther("/?pending=" + share_id)

    @require_auth
    async def h_claim(request):
        try:
            return web.json_response(await asyncio.to_thread(claim_share, (await request.json()).get("id", "")))
        except Exception as e:
            return web.json_response({"error": str(e)}, status=400)

    app.router.add_post("/share", h_share)
    app.router.add_post("/api/share/claim", h_claim)

    @require_auth
    async def h_places(request):
        return web.json_response({"places": await asyncio.to_thread(places), "inbox": await asyncio.to_thread(inbox)})

    @require_auth
    async def h_list(request):
        try:
            return web.json_response(await asyncio.to_thread(listing, request.query.get("path") or user_home()))
        except OSError as e:
            return web.json_response({"error": e.strerror or str(e)}, status=400)

    @require_auth
    async def h_upload(request):
        folder = request.query.get("dir") or inbox()
        if not os.path.isdir(folder):
            return web.json_response({"error": "That folder doesn't exist"}, status=400)
        path = unique_path(folder, safe_name(request.query.get("name", "file")))
        tmp = path + ".part"
        size = 0
        try:
            with open(tmp, "wb") as f:
                async for chunk in request.content.iter_chunked(1 << 16):
                    f.write(chunk)
                    size += len(chunk)
            os.replace(tmp, path)
        except Exception as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return web.json_response({"error": str(e)}, status=500)
        log.info("received %s (%d bytes) from %s", path, size, request.remote)
        return web.json_response({"ok": True, "path": path, "size": size})

    @require_auth
    async def h_link(request):
        path = (await request.json()).get("path", "")
        if not os.path.isfile(path):
            return web.json_response({"error": "File not found"}, status=404)
        t = auth.make_signed(cfg["secret"], {"p": path}, ttl=300)
        return web.json_response({"url": "/api/files/get?t=" + urllib.parse.quote(t), "name": os.path.basename(path),
                                  "size": os.path.getsize(path)})

    async def h_get(request):  # authorised by the signed link, so it works as a normal download
        data = auth.check_signed(cfg["secret"], request.query.get("t", ""))
        if not data or not os.path.isfile(data["p"]):
            return web.Response(status=403, text="This download link has expired. Go back and tap the file again.")
        name = os.path.basename(data["p"])
        resp = web.FileResponse(data["p"])
        resp.headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + urllib.parse.quote(name)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @require_auth
    async def h_open(request):
        path = (await request.json()).get("path", "")
        if not os.path.exists(path):
            return web.json_response({"error": "File not found"}, status=404)
        try:
            await asyncio.to_thread(open_on_pc, path)
        except Exception as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"ok": True})

    app.router.add_get("/api/files/places", h_places)
    app.router.add_get("/api/files/list", h_list)
    app.router.add_post("/api/files/upload", h_upload)
    app.router.add_post("/api/files/link", h_link)
    app.router.add_get("/api/files/get", h_get)
    app.router.add_post("/api/files/open", h_open)
