"""Update PocketDesk from its GitHub repository, from the phone.

GET  /api/update          what's installed, what's on GitHub
POST /api/update          {token} save a GitHub token (for a private repository); "" removes it
POST /api/update/apply    download the latest version, install it and restart

Your settings (config.json, relay_config.json) aren't in the repository, so an update never
touches them.
"""
import asyncio
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

from aiohttp import web

import auth
import winsignin

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
VERSION_FILE = os.path.join(HERE, ".installed_version")
DEFAULT_REPO = "blaksentai/pocketdesk"
BRANCH = "main"
KEEP = {"host/config.json", "wake-relay/relay_config.json"}  # never overwritten
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
log = logging.getLogger("pocketdesk.update")


class UpdateError(Exception):
    pass


def installed():
    try:
        with open(VERSION_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _get(cfg, url, accept="application/vnd.github+json", timeout=15):
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "PocketDesk-updater"})
    if cfg.get("github_token") and url.startswith("https://api.github.com/"):
        # unredirected: the download redirects to another host, which gets a one-time link instead
        req.add_unredirected_header("Authorization", "Bearer " + cfg["github_token"])
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        body = (e.read() or b"").decode(errors="replace").lower()
        if e.code in (401, 403) and cfg.get("github_token") and "rate limit" not in body:
            raise UpdateError("GitHub didn't accept the saved token. It may have expired: add a new one "
                              "below, or remove it if the repository is public.")
        if e.code in (403, 429) and "rate limit" in body:
            raise UpdateError("GitHub is limiting checks right now. Try again in an hour.")
        if e.code == 404:
            repo = cfg.get("update_repo", DEFAULT_REPO)
            raise UpdateError(f"GitHub can't find {repo}. If the repository is private, add a GitHub "
                              "token below or make it public.")
        raise UpdateError(f"GitHub answered with error {e.code}. Try again in a few minutes.")
    except urllib.error.URLError as e:
        raise UpdateError(f"Can't reach GitHub: {e.reason}")


def latest(cfg):
    repo = cfg.get("update_repo", DEFAULT_REPO)
    if cfg.get("github_token"):  # private repository: only the API works
        d = json.loads(_get(cfg, f"https://api.github.com/repos/{repo}/commits/{BRANCH}"))
        return {"sha": d["sha"], "date": d["commit"]["committer"]["date"],
                "message": d["commit"]["message"].split("\n")[0]}
    # public repository: the commit feed has no hourly limit, unlike the API without a token
    feed = ET.fromstring(_get(cfg, f"https://github.com/{repo}/commits/{BRANCH}.atom", accept="application/atom+xml"))
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entry = feed.find("a:entry", ns)
    if entry is None:
        raise UpdateError("GitHub's list of versions was empty. Try again in a few minutes.")
    return {"sha": entry.findtext("a:id", "", ns).rsplit("/", 1)[-1],
            "date": entry.findtext("a:updated", "", ns),
            "message": " ".join(entry.findtext("a:title", "", ns).split())}


def status(cfg):
    cur = installed()
    out = {"installed": cur, "repo": cfg.get("update_repo", DEFAULT_REPO), "has_token": bool(cfg.get("github_token"))}
    try:
        new = latest(cfg)
        out["latest"] = new
        out["available"] = not cur or cur.get("sha") != new["sha"]
    except UpdateError as e:
        out["error"] = str(e)
    return out


def apply(cfg):
    new = latest(cfg)
    if len(new["sha"]) != 40 or any(c not in "0123456789abcdef" for c in new["sha"]):
        raise UpdateError("GitHub sent an unexpected answer. Try again in a few minutes.")
    repo = cfg.get("update_repo", DEFAULT_REPO)
    url = (f"https://api.github.com/repos/{repo}/zipball/{new['sha']}" if cfg.get("github_token")
           else f"https://github.com/{repo}/archive/{new['sha']}.zip")
    data = _get(cfg, url, accept="*/*", timeout=120)
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise UpdateError("The download from GitHub was damaged. Try again.")
    names = [n for n in zf.namelist() if not n.endswith("/")]
    if not any(n.split("/", 1)[-1] == "host/server.py" for n in names):
        raise UpdateError("That download doesn't look like PocketDesk")

    req_path = os.path.join(HERE, "requirements.txt")
    old_reqs = open(req_path, "rb").read() if os.path.exists(req_path) else b""

    # unpack everything first, then swap files in, so a failed download changes nothing
    with tempfile.TemporaryDirectory(prefix="pocketdesk-update-") as tmp:
        files = []
        for n in names:
            rel = n.split("/", 1)[1] if "/" in n else ""
            if not rel or rel in KEEP or ".." in rel.split("/"):
                continue
            dst = os.path.join(tmp, *rel.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with zf.open(n) as src, open(dst, "wb") as out:
                shutil.copyfileobj(src, out)
            files.append(rel)
        backup = tempfile.mkdtemp(prefix="pocketdesk-backup-")
        added = []
        for rel in files:
            dst = os.path.join(ROOT, *rel.split("/"))
            if os.path.exists(dst):  # keep the current version, in case the new one won't start
                bak = os.path.join(backup, *rel.split("/"))
                os.makedirs(os.path.dirname(bak), exist_ok=True)
                shutil.copyfile(dst, bak)
            else:
                added.append(dst)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            part = dst + ".update"
            shutil.copyfile(os.path.join(tmp, *rel.split("/")), part)
            os.replace(part, dst)

    if open(req_path, "rb").read() != old_reqs:
        pip = [_python_console(), "-m", "pip", "install", "--disable-pip-version-check", "-q"]
        r = subprocess.run(pip + ["-r", req_path], capture_output=True, timeout=900, creationflags=NO_WINDOW)
        if r.returncode != 0:
            # one package failing stops pip installing any of them: try them one at a time
            log.warning("pip after update: %s", (r.stderr or b"").decode(errors="replace")[-2000:])
            for line in open(req_path, encoding="utf-8").read().splitlines():
                line = line.split("#", 1)[0].strip()
                if line:
                    subprocess.run(pip + [line], capture_output=True, timeout=600, creationflags=NO_WINDOW)

    # Make sure the new version at least starts before switching to it; otherwise put the old one back
    problem = _check_starts()
    if problem:
        for root, _, names in os.walk(backup):
            for n in names:
                src = os.path.join(root, n)
                dst = os.path.join(ROOT, os.path.relpath(src, backup))
                shutil.copyfile(src, dst)
        for dst in added:
            try:
                os.remove(dst)
            except OSError:
                pass
        shutil.rmtree(backup, ignore_errors=True)
        log.warning("new version failed its start check, kept the current one: %s", problem)
        raise UpdateError("The new version didn't start on this computer, so the current one was kept. "
                          "Details: " + problem)
    shutil.rmtree(backup, ignore_errors=True)

    with open(VERSION_FILE, "w", encoding="utf-8") as f:
        json.dump({**new, "updated": int(time.time())}, f)
    log.info("updated to %s (%s)", new["sha"][:7], new["message"])
    return new


def _python_console():
    py = sys.executable
    if os.path.basename(py).lower() == "pythonw.exe":
        py = os.path.join(os.path.dirname(py), "python.exe")
    return py


def _check_starts():
    """Load the new code in a separate Python (without starting a server). Returns an error or None."""
    code = ("import os, sys; os.chdir(%r); sys.path.insert(0, %r); "
            "import server, capture, video, control, files, media, updater, auth" % (HERE, HERE))
    try:
        r = subprocess.run([_python_console(), "-c", code], capture_output=True, timeout=120, creationflags=NO_WINDOW)
    except Exception as e:
        return str(e)
    if r.returncode != 0:
        lines = (r.stderr or b"").decode(errors="replace").strip().splitlines()
        return lines[-1] if lines else f"exit code {r.returncode}"
    return None


def restart():
    """Start the new version. Under the Windows unlock service, the service starts it again by
    itself as soon as this process ends; otherwise start a fresh copy that waits for the port."""
    if not winsignin.SYSTEM_MODE:
        cmd = [sys.executable, os.path.join(HERE, "server.py")] + sys.argv[1:]
        relaunch = ("import subprocess,sys,time; time.sleep(3); "
                    "subprocess.Popen(sys.argv[1:], cwd=%r)" % HERE)
        flags = 0
        if os.name == "nt":
            flags = 0x00000008 | 0x00000200 | NO_WINDOW  # detached, own process group, no console
        try:
            subprocess.Popen([sys.executable, "-c", relaunch] + cmd, cwd=HERE, creationflags=flags | 0x01000000
                             if os.name == "nt" else 0, start_new_session=os.name != "nt", close_fds=True)
        except OSError:  # not allowed to leave the scheduled task's job
            subprocess.Popen([sys.executable, "-c", relaunch] + cmd, cwd=HERE, creationflags=flags,
                             start_new_session=os.name != "nt", close_fds=True)
    logging.shutdown()
    os._exit(0)


AUTO_EVERY = 3600       # look for a new version this often (seconds)
AUTO_IDLE = 300         # ...and install it once no phone has been connected for this long


def setup(app, require_auth, cfg, viewers=lambda: 0):
    busy = asyncio.Lock()
    auto = {"last_check": 0.0, "idle_since": None, "pending": None, "last_error": None}

    async def auto_loop(_app):
        """Update by itself: check GitHub every hour; when there's a new version, install it once
        nobody has been using PocketDesk for 5 minutes (installing restarts it)."""
        async def loop():
            await asyncio.sleep(120)  # let the PC settle after starting
            while True:
                try:
                    now = time.monotonic()
                    if viewers():
                        auto["idle_since"] = None
                    elif auto["idle_since"] is None:
                        auto["idle_since"] = now
                    if cfg.get("auto_update", True):
                        if now - auto["last_check"] >= AUTO_EVERY:
                            auto["last_check"] = now
                            st = await checked()
                            auto["pending"] = st.get("latest") if st.get("available") else None
                        idle = auto["idle_since"] is not None and now - auto["idle_since"] >= AUTO_IDLE
                        if auto["pending"] and idle and not busy.locked():
                            log.info("updating automatically to %s", auto["pending"]["sha"][:7])
                            async with busy:
                                try:
                                    await asyncio.to_thread(apply, cfg)
                                except Exception as e:
                                    auto["pending"], auto["last_error"] = None, str(e)
                                    log.warning("automatic update failed: %s", e)
                                    continue
                            restart()
                except Exception:
                    log.exception("automatic update check")
                await asyncio.sleep(30)
        task = asyncio.create_task(loop())
        yield
        task.cancel()

    app.cleanup_ctx.append(auto_loop)

    async def checked():
        # name lookups and some network setups can stall past urllib's own timeout: answer anyway
        try:
            return await asyncio.wait_for(asyncio.to_thread(status, cfg), 30)
        except asyncio.TimeoutError:
            log.warning("update check: no answer from GitHub within 30 s")
            return {"installed": installed(), "has_token": bool(cfg.get("github_token")),
                    "error": "Your computer didn't hear back from GitHub within 30 seconds. Check its "
                             "internet connection (or a firewall/antivirus blocking Python), then try again."}

    @require_auth
    async def h_status(request):
        st = await checked()
        st["auto"] = cfg.get("auto_update", True)
        if auto["last_error"]:
            st["auto_error"] = auto["last_error"]
        return web.json_response(st)

    @require_auth
    async def h_auto(request):
        on = bool((await request.json()).get("auto"))
        disk = auth.load_config()
        disk["auto_update"] = cfg["auto_update"] = on
        auth.save_config(disk)
        auto["last_check"] = 0.0  # check soon after it's turned on
        return web.json_response({"auto": on})

    @require_auth
    async def h_token(request):
        token = str((await request.json()).get("token", "")).strip()
        disk = auth.load_config()
        if token:
            disk["github_token"] = cfg["github_token"] = token
        else:
            disk.pop("github_token", None)
            cfg.pop("github_token", None)
        auth.save_config(disk)
        return web.json_response(await checked())

    @require_auth
    async def h_apply(request):
        if busy.locked():
            return web.json_response({"error": "Already updating"}, status=409)
        async with busy:
            try:
                new = await asyncio.to_thread(apply, cfg)
            except UpdateError as e:
                return web.json_response({"error": str(e)}, status=400)
            except Exception as e:
                log.exception("update failed")
                return web.json_response({"error": f"Update failed: {e}"}, status=500)
        asyncio.get_running_loop().call_later(1.0, restart)  # after this answer reaches the phone
        return web.json_response({"ok": True, "version": new})

    app.router.add_get("/api/update", h_status)
    app.router.add_post("/api/update", h_token)
    app.router.add_post("/api/update/apply", h_apply)
    app.router.add_post("/api/update/auto", h_auto)
