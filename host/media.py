"""Volume, media playback keys, clipboard, and streaming the computer's sound to the phone."""
import asyncio
import concurrent.futures
import json
import os
import sys
import platform
import re
import shutil
import subprocess
import threading
import time
import warnings

from aiohttp import WSMsgType, web

import auth
import control

SYSTEM = platform.system()
NO_WINDOW = 0x08000000 if SYSTEM == "Windows" else 0  # don't flash a console window


def _run(cmd, inp=None):
    r = subprocess.run(cmd, input=inp, capture_output=True, timeout=5, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise OSError((r.stderr or b"").decode(errors="replace").strip() or "command failed")
    return r.stdout


# ------------------------------------------------------------------ volume
_com = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="audio-com")
_endpoint = None


def _win_endpoint():
    global _endpoint
    if _endpoint is None:
        import comtypes
        comtypes.CoInitialize()
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        speakers = AudioUtilities.GetSpeakers()
        ev = getattr(speakers, "EndpointVolume", None)  # newer pycaw
        if ev is None:
            from ctypes import POINTER, cast
            from comtypes import CLSCTX_ALL
            ev = cast(speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None), POINTER(IAudioEndpointVolume))
        _endpoint = ev
    return _endpoint


def _get_volume():
    if SYSTEM == "Windows":
        ev = _win_endpoint()
        return round(ev.GetMasterVolumeLevelScalar() * 100), bool(ev.GetMute())
    if SYSTEM == "Darwin":
        out = _run(["osascript", "-e", "get volume settings"]).decode()
        vol = int(re.search(r"output volume:(\d+)", out).group(1))
        return vol, "output muted:true" in out
    if shutil.which("pactl"):
        vol = int(re.search(r"(\d+)%", _run(["pactl", "get-sink-volume", "@DEFAULT_SINK@"]).decode()).group(1))
        muted = "yes" in _run(["pactl", "get-sink-mute", "@DEFAULT_SINK@"]).decode()
        return vol, muted
    if shutil.which("amixer"):
        out = _run(["amixer", "get", "Master"]).decode()
        return int(re.search(r"\[(\d+)%\]", out).group(1)), "[off]" in out
    raise OSError("No volume control found (install pulseaudio-utils or alsa-utils)")


def _set_volume(level=None, mute=None):
    if SYSTEM == "Windows":
        ev = _win_endpoint()
        if level is not None:
            ev.SetMasterVolumeLevelScalar(max(0.0, min(1.0, level / 100)), None)
        if mute is not None:
            ev.SetMute(1 if mute else 0, None)
    elif SYSTEM == "Darwin":
        if level is not None:
            _run(["osascript", "-e", f"set volume output volume {int(level)}"])
        if mute is not None:
            _run(["osascript", "-e", f"set volume output muted {'true' if mute else 'false'}"])
    elif shutil.which("pactl"):
        if level is not None:
            _run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{int(level)}%"])
        if mute is not None:
            _run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1" if mute else "0"])
    elif shutil.which("amixer"):
        if level is not None:
            _run(["amixer", "-q", "set", "Master", f"{int(level)}%"])
        if mute is not None:
            _run(["amixer", "-q", "set", "Master", "mute" if mute else "unmute"])
    else:
        raise OSError("No volume control found")
    return _get_volume()


def volume_supported():
    if SYSTEM == "Windows":
        try:
            import pycaw  # noqa: F401
            return True
        except ImportError:
            return False
    return SYSTEM == "Darwin" or bool(shutil.which("pactl") or shutil.which("amixer"))


# ------------------------------------------------------------------ clipboard
# On Windows the clipboard is read and written directly (PowerShell, the fallback, takes up to a
# second to start), so copy and paste can follow along live.
CLIP_MAX = 512 * 1024   # characters: bigger copies stay on their own computer


def _win_clip_api():
    import ctypes
    from ctypes import wintypes
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    u32.OpenClipboard.argtypes = [wintypes.HWND]
    u32.GetClipboardData.restype = wintypes.HANDLE
    u32.GetClipboardData.argtypes = [wintypes.UINT]
    u32.SetClipboardData.restype = wintypes.HANDLE
    u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u32.CreateWindowExW.restype = wintypes.HWND
    u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    u32.DestroyWindow.argtypes = [wintypes.HWND]
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    return ctypes, u32, k32


def _win_open(u32, hwnd=None):
    for _ in range(10):              # another app may have it open for a moment
        if u32.OpenClipboard(hwnd):
            return
        time.sleep(0.02)
    raise OSError("the clipboard is busy")


def clipboard_seq():
    """A number that changes whenever anything is copied (Windows), else None."""
    if SYSTEM != "Windows":
        return None
    import ctypes
    return ctypes.windll.user32.GetClipboardSequenceNumber()


def _win_get_clipboard():
    ctypes, u32, k32 = _win_clip_api()
    _win_open(u32)
    try:
        h = u32.GetClipboardData(13)    # CF_UNICODETEXT
        if not h:
            return ""
        p = k32.GlobalLock(h)
        if not p:
            return ""
        try:
            return ctypes.wstring_at(p).replace("\r\n", "\n")
        finally:
            k32.GlobalUnlock(h)
    finally:
        u32.CloseClipboard()


def _win_set_clipboard(text):
    ctypes, u32, k32 = _win_clip_api()
    data = text.replace("\r\n", "\n").replace("\n", "\r\n")
    buf = ctypes.create_unicode_buffer(data)
    # the clipboard needs an owner window (with none, Windows may refuse the text): a hidden one
    hwnd = u32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, _hwnd_message(), None, None, None)
    try:
        _win_open(u32, hwnd)
        try:
            u32.EmptyClipboard()
            h = k32.GlobalAlloc(0x0002, ctypes.sizeof(buf))     # GMEM_MOVEABLE
            if not h:
                raise OSError("out of memory")
            p = k32.GlobalLock(h)
            ctypes.memmove(p, buf, ctypes.sizeof(buf))
            k32.GlobalUnlock(h)
            if not u32.SetClipboardData(13, h):
                k32.GlobalFree(h)
                raise OSError("Windows refused the text")
        finally:
            u32.CloseClipboard()
    finally:
        if hwnd:
            u32.DestroyWindow(hwnd)


def _hwnd_message():
    from ctypes import wintypes
    return wintypes.HWND(-3)


def get_clipboard():
    if SYSTEM == "Windows":
        try:
            return _win_get_clipboard()
        except Exception:
            pass
        return _run(["powershell", "-NoProfile", "-Command",
                     "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw"]).decode("utf-8").rstrip("\r\n")
    if SYSTEM == "Darwin":
        return _run(["pbpaste"]).decode("utf-8")
    for cmd in (["wl-paste", "-n"], ["xclip", "-selection", "clipboard", "-o"], ["xsel", "-b", "-o"]):
        if shutil.which(cmd[0]):
            return _run(cmd).decode("utf-8")
    raise OSError("No clipboard tool found (install xclip)")


_HISTORY_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.ApplicationModel.DataTransfer.Clipboard, Windows.ApplicationModel.DataTransfer, ContentType=WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$t) { $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op)); $null = $task.Wait(-1); $task.Result }
$r = Await ([Windows.ApplicationModel.DataTransfer.Clipboard]::GetHistoryItemsAsync()) ([Windows.ApplicationModel.DataTransfer.ClipboardHistoryItemsResult])
$items = @(); $other = 0; $failed = 0; $total = 0
if ($r.Status -eq 'Success') {
  foreach ($i in $r.Items) {
    $total++
    if ($i.Content.Contains('Text')) {
      try { $items += @{ t = [string](Await ($i.Content.GetTextAsync()) ([string])); ts = $i.Timestamp.ToUnixTimeMilliseconds() } } catch { $failed++ }
    } else { $other++ }
  }
}
ConvertTo-Json -Compress -Depth 5 -InputObject @{ status = [string]$r.Status; items = @($items); other = $other; failed = $failed; total = $total }
"""


def clipboard_history():
    """Windows' own clipboard history (what Win+V shows): (status, [(text, unix ms copied), ...]).
    status is "Success", "ClipboardHistoryDisabled" or "AccessDenied"."""
    if SYSTEM != "Windows":
        return "unsupported", []
    import base64
    import json
    import winsignin
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand",
           base64.b64encode(_HISTORY_PS.encode("utf-16-le")).decode()]
    # clipboard history belongs to the person signed in; as the unlock service (SYSTEM) it
    # would read SYSTEM's own, empty one
    if getattr(winsignin, "SYSTEM_MODE", False):
        out = _run_as_signed_in_user(cmd, 25)
    else:
        r = subprocess.run(cmd, capture_output=True, timeout=25, creationflags=NO_WINDOW)
        if r.returncode != 0:
            raise OSError((r.stderr or b"").decode(errors="replace").strip()[:300] or "command failed")
        out = r.stdout
    text = out.decode("utf-8-sig", errors="replace")
    line = next((l for l in reversed(text.splitlines()) if l.strip().startswith("{")), None)
    if not line:
        raise OSError(text.strip()[:300] or "no answer")
    d = json.loads(line)
    items = d.get("items") or []
    if isinstance(items, dict):     # PowerShell turns a one-item list into the item
        items = [items]
    clipboard_history.last = {k: d.get(k) for k in ("other", "failed", "total")}
    return d.get("status", "?"), [(i["t"], int(i.get("ts") or 0)) for i in items
                                  if isinstance(i, dict) and isinstance(i.get("t"), str)]


def set_clipboard(text):
    data = text.encode("utf-8")
    if SYSTEM == "Windows":
        want = text.replace("\r\n", "\n")
        def kept():
            try:
                return _win_get_clipboard().replace("\r\n", "\n") == want
            except Exception:
                return False
        first = None
        try:
            _win_set_clipboard(text)
            if kept():
                return
            first = "the clipboard didn't keep the text"
        except Exception as e:
            first = str(e) or type(e).__name__
        try:
            _run(["powershell", "-NoProfile", "-Command",
                  "[Console]::InputEncoding=[Text.Encoding]::UTF8; Set-Clipboard -Value ([Console]::In.ReadToEnd())"], data)
        except Exception as e:
            raise OSError(f"{first}; PowerShell: {str(e)[:150]}")
        if not kept():
            raise OSError(f"{first}; PowerShell ran but the clipboard still doesn't hold the text")
        return
    if SYSTEM == "Darwin":
        _run(["pbcopy"], data)
        return
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-b", "-i"]):
        if shutil.which(cmd[0]):
            # xclip keeps running to serve the clipboard, so don't wait for it
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            p.stdin.write(data)
            p.stdin.close()
            return
    raise OSError("No clipboard tool found (install xclip)")


def clipboard_supported():
    if SYSTEM in ("Windows", "Darwin"):
        return True
    return any(shutil.which(c) for c in ("wl-copy", "xclip", "xsel"))


# ------------------------------------------------------------------ sound streaming
RATE = 24000          # samples per second sent to the phone (mono, 8-bit mu-law = 192 kbit/s)
CAPTURE_RATE = 48000
BLOCK = 1920          # 40 ms at 48 kHz


def audio_supported():
    if SYSTEM == "Darwin":
        return False  # macOS has no built-in way to record what's playing
    try:
        import numpy  # noqa: F401
        import soundcard  # noqa: F401
        return True
    except Exception:
        return False


def _mulaw(x):
    import numpy as np
    x = np.clip(x, -1.0, 1.0)
    y = np.sign(x) * np.log1p(255 * np.abs(x)) / np.log1p(255)
    return ((y + 1) * 127.5).astype(np.uint8).tobytes()


class AudioHub:
    """One capture of the computer's output, shared by every listening phone."""

    def __init__(self):
        self.listeners = set()
        self.lock = threading.Lock()
        self.thread = None
        self.error = None

    def source(self):
        import numpy as np
        import soundcard as sc
        warnings.filterwarnings("ignore", module="soundcard")
        if SYSTEM == "Windows":
            try:
                import comtypes
                comtypes.CoInitialize()
            except Exception:
                pass
        mic = sc.get_microphone(id=str(sc.default_speaker().name), include_loopback=True)
        with mic.recorder(samplerate=CAPTURE_RATE, channels=2, blocksize=BLOCK) as rec:
            # soundcard waits for sound by checking about a thousand times a second, which fights the
            # video thread for Python's lock and slows capture and encoding a lot. Instead wake every
            # 20 ms and take whatever has built up.
            avail = getattr(rec, "_capture_available_frames", None)
            carry = np.zeros(0, np.float32)
            while self.listeners:
                if avail is None:  # a soundcard version without it: the old way
                    data = rec.record(numframes=BLOCK)
                else:
                    time.sleep(0.02)
                    parts = []
                    try:
                        while avail() > 0 and len(parts) < 50:
                            parts.append(rec.record(numframes=None))
                    except Exception:
                        avail = None
                    if not parts:
                        continue  # nothing playing: check again shortly
                    data = np.concatenate(parts)
                mono = data.mean(axis=1) if data.ndim == 2 else data
                mono = np.concatenate([carry, mono.astype(np.float32)])
                even = len(mono) // 2 * 2
                carry = mono[even:]
                mono = mono[:even].reshape(-1, 2).mean(axis=1)  # 48k -> 24k
                if not len(mono):
                    continue
                yield _mulaw(mono.astype(np.float32))

    def _run(self):
        try:
            for chunk in self.source():
                with self.lock:
                    targets = list(self.listeners)
                for loop, q in targets:
                    loop.call_soon_threadsafe(self._offer, q, chunk)
        except Exception as e:
            self.error = str(e)
            with self.lock:
                targets = list(self.listeners)
            for loop, q in targets:
                loop.call_soon_threadsafe(self._offer, q, None)
        finally:
            self.thread = None

    @staticmethod
    def _offer(q, chunk):
        if q.qsize() > 25:  # phone fell behind (~1 s): drop instead of building up delay
            return
        q.put_nowait(chunk)

    def add(self, item):
        with self.lock:
            self.listeners.add(item)
            self.error = None
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name="audio", daemon=True)
                self.thread.start()

    def remove(self, item):
        with self.lock:
            self.listeners.discard(item)


HUB = AudioHub()


# ------------------------------------------------------------------ HTTP
MEDIA_KEYS = {"play_pause": "media_play_pause", "next": "media_next", "previous": "media_previous",
              "mute": "media_volume_mute", "volume_up": "media_volume_up", "volume_down": "media_volume_down"}


def setup(app, require_auth, cfg, log, run_input):
    loop_exec = asyncio.get_event_loop

    @require_auth
    async def h_volume_get(request):
        try:
            vol, muted = await loop_exec().run_in_executor(_com, _get_volume)
            return web.json_response({"volume": vol, "muted": muted})
        except Exception as e:
            return web.json_response({"error": str(e)}, status=400)

    @require_auth
    async def h_volume_set(request):
        body = await request.json()
        try:
            vol, muted = await loop_exec().run_in_executor(_com, _set_volume, body.get("volume"), body.get("muted"))
            return web.json_response({"volume": vol, "muted": muted})
        except Exception as e:
            return web.json_response({"error": str(e)}, status=400)

    @require_auth
    async def h_media(request):
        key = MEDIA_KEYS.get((await request.json()).get("key"))
        if not key:
            return web.json_response({"error": "unknown media key"}, status=400)
        try:
            await run_input(control.key, key)
        except Exception as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"ok": True})

    @require_auth
    async def h_clip_get(request):
        try:
            return web.json_response({"text": await asyncio.to_thread(get_clipboard)})
        except Exception as e:
            return web.json_response({"error": str(e)}, status=400)

    @require_auth
    async def h_clip_set(request):
        text = str((await request.json()).get("text", ""))
        try:
            await asyncio.to_thread(set_clipboard, text)
        except Exception as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"ok": True})

    async def h_audio(request):
        ws = web.WebSocketResponse(heartbeat=20, compress=False)
        await ws.prepare(request)
        try:
            first = await asyncio.wait_for(ws.receive_json(), timeout=10)
        except Exception:
            await ws.close(code=4001)
            return ws
        if not auth.check_token(cfg["secret"], first.get("token", "")):
            await ws.close(code=4001)
            return ws
        if not audio_supported():
            await ws.send_json({"t": "error", "msg": "Sound streaming isn't available on this computer"})
            await ws.close()
            return ws
        q = asyncio.Queue()
        item = (asyncio.get_running_loop(), q)
        HUB.add(item)
        await ws.send_json({"t": "audio", "rate": RATE, "codec": "mulaw", "channels": 1})
        log.info("sound streaming to %s", request.remote)

        async def drain():
            async for _ in ws:  # just watch for the phone closing the socket
                pass
        watcher = asyncio.create_task(drain())
        try:
            while not ws.closed:
                try:
                    chunk = await asyncio.wait_for(q.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue  # silence: nothing is playing
                if chunk is None:
                    await ws.send_json({"t": "error", "msg": "Sound capture stopped: " + (HUB.error or "unknown error")})
                    break
                await ws.send_bytes(chunk)
        except (ConnectionResetError, RuntimeError):
            pass
        finally:
            watcher.cancel()
            HUB.remove(item)
            if not ws.closed:
                await ws.close()
        return ws

    app.router.add_get("/api/volume", h_volume_get)
    app.router.add_post("/api/volume", h_volume_set)
    app.router.add_post("/api/media", h_media)

    @require_auth
    async def h_now(request):
        if SYSTEM != "Windows":
            return web.json_response({"ok": False, "error": "unsupported"})
        try:
            return web.json_response(await asyncio.to_thread(_smtc, "status"))
        except Exception as e:
            log.warning("media status: %s", e)
            return web.json_response({"ok": False, "error": "failed", "detail": str(e)})

    @require_auth
    async def h_seek(request):
        if SYSTEM != "Windows":
            return web.json_response({"ok": False, "error": "unsupported"})
        try:
            secs = max(0.0, min(float((await request.json()).get("seconds")), 10 * 24 * 3600))
        except Exception:
            return web.json_response({"error": "say how many seconds in"}, status=400)
        try:
            r = await asyncio.to_thread(_smtc, "seek", secs)
            log.info("jump to %.0f s: %s", secs, r.get("error") or "ok")
            return web.json_response(r)
        except Exception as e:
            log.warning("media seek: %s", e)
            return web.json_response({"ok": False, "error": "failed", "detail": str(e)})

    @require_auth
    async def h_rate(request):
        if SYSTEM != "Windows":
            return web.json_response({"ok": False, "error": "unsupported"})
        try:
            rate = float((await request.json()).get("rate"))
        except Exception:
            return web.json_response({"error": "say what speed"}, status=400)
        try:
            r = await asyncio.to_thread(_smtc, "rate", rate)
            log.info("speed %.2fx: %s", rate, r.get("error") or "ok")
            return web.json_response(r)
        except Exception as e:
            log.warning("media speed: %s", e)
            return web.json_response({"ok": False, "error": "failed", "detail": str(e)})

    app.router.add_post("/api/media/rate", h_rate)
    app.router.add_get("/api/media/now", h_now)
    app.router.add_post("/api/media/seek", h_seek)
    app.router.add_get("/api/clipboard", h_clip_get)
    app.router.add_post("/api/clipboard", h_clip_set)
    app.router.add_get("/audio", h_audio)


# ------------------------------------------------------------------ jump to a time (Windows media sessions)
HERE = os.path.dirname(os.path.abspath(__file__))
_smtc_install = {"state": None}  # None, "installing", "done"


def _console_python():
    py = sys.executable
    if os.path.basename(py).lower() == "pythonw.exe":
        py = os.path.join(os.path.dirname(py), "python.exe")
    return py


def _run_as_signed_in_user(cmd, timeout):
    """Running as the unlock service (SYSTEM), Windows' media list belongs to the person signed
    in, so start the helper with their account and read what it prints."""
    import win32api
    import win32con
    import win32event
    import win32file
    import win32pipe
    import win32process
    import win32profile
    import win32security
    import win32ts
    session = win32ts.WTSGetActiveConsoleSessionId()
    token = win32ts.WTSQueryUserToken(session)
    sa = win32security.SECURITY_ATTRIBUTES()
    sa.bInheritHandle = True
    rd, wr = win32pipe.CreatePipe(sa, 0)
    win32api.SetHandleInformation(rd, win32con.HANDLE_FLAG_INHERIT, 0)
    si = win32process.STARTUPINFO()
    si.dwFlags = win32con.STARTF_USESTDHANDLES
    si.hStdOutput = si.hStdError = wr
    si.lpDesktop = "winsta0\\default"
    env = win32profile.CreateEnvironmentBlock(token, False)
    line = subprocess.list2cmdline(cmd)
    hp, ht, _, _ = win32process.CreateProcessAsUser(
        token, None, line, None, None, True, win32con.CREATE_NO_WINDOW | win32con.CREATE_UNICODE_ENVIRONMENT,
        env, HERE, si)
    ht.Close()
    wr.Close()
    chunks = []

    def reader():   # read while it runs: a long answer would fill the pipe and stall it otherwise
        while True:
            try:
                _, chunk = win32file.ReadFile(rd, 65536)
            except Exception:
                break
            if not chunk:
                break
            chunks.append(chunk)
    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        if win32event.WaitForSingleObject(hp, int(timeout * 1000)) != win32event.WAIT_OBJECT_0:
            win32process.TerminateProcess(hp, 1)
            raise TimeoutError("the helper didn't answer")
        t.join(2)
    finally:
        hp.Close()
        if not t.is_alive():
            rd.Close()
    return b"".join(chunks)


def _smtc(*args):
    cmd = [_console_python(), os.path.join(HERE, "smtc.py"), *map(str, args)]
    import winsignin
    if getattr(winsignin, "SYSTEM_MODE", False):
        out = _run_as_signed_in_user(cmd, 15)
    else:
        out = subprocess.run(cmd, capture_output=True, timeout=15, creationflags=NO_WINDOW).stdout
    lines = [l for l in out.decode(errors="replace").splitlines() if l.strip().startswith("{")]
    if not lines:
        raise OSError("the media helper gave no answer")
    r = json.loads(lines[-1])
    if r.get("error") == "missing" and _smtc_install["state"] is None:
        threading.Thread(target=_install_smtc, daemon=True).start()
        r["error"] = "installing"
    elif r.get("error") == "missing":
        r["error"] = "installing" if _smtc_install["state"] == "installing" else "missing"
    return r


def _install_smtc(log=None):
    _smtc_install["state"] = "installing"
    try:
        subprocess.run([_console_python(), "-m", "pip", "install", "--disable-pip-version-check", "-q",
                        *(["winrt-runtime", "winrt-Windows.Media.Control", "winrt-Windows.Foundation"]
                          if sys.version_info >= (3, 11) else ["winsdk"])],
                       capture_output=True, timeout=600, creationflags=NO_WINDOW)
    finally:
        _smtc_install["state"] = "done"


def capabilities():
    return {"volume": volume_supported(), "audio": audio_supported(), "clipboard": clipboard_supported()}
