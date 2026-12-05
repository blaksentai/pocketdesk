"""Enumerate / focus top-level windows so the phone can show one app at a time.

Windows: native ctypes. Linux (X11): needs `wmctrl`. macOS: needs `pyobjc-framework-Quartz`.
Each window: {id, title, app, left, top, width, height}.
"""
import platform
import shutil
import subprocess

SYSTEM = platform.system()


def supported():
    if SYSTEM == "Windows":
        return True
    if SYSTEM == "Linux":
        return shutil.which("wmctrl") is not None
    if SYSTEM == "Darwin":
        try:
            import Quartz  # noqa: F401
            return True
        except ImportError:
            return False
    return False


# ------------------------------------------------------------- Windows
if SYSTEM == "Windows":
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    dwmapi = ctypes.windll.dwmapi

    def _rect(hwnd):
        r = wintypes.RECT()
        # DWMWA_EXTENDED_FRAME_BOUNDS = 9 gives the visible frame (no shadow)
        if dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:
            user32.GetWindowRect(hwnd, ctypes.byref(r))
        return r

    def _list():
        out = []
        cloaked = wintypes.DWORD()

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _):
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n == 0:
                return True
            dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)  # DWMWA_CLOAKED
            if cloaked.value:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            r = _rect(hwnd)
            if r.right - r.left < 80 or r.bottom - r.top < 60:
                return True
            out.append(dict(id=str(hwnd), title=buf.value, app="", left=r.left, top=r.top,
                            width=r.right - r.left, height=r.bottom - r.top,
                            minimized=bool(user32.IsIconic(hwnd))))
            return True

        user32.EnumWindows(cb, 0)
        return [w for w in out if w["title"] not in ("Program Manager",)]

    def _activate(wid, maximize):
        hwnd = int(wid)
        user32.ShowWindow(hwnd, 3 if maximize else 9)  # SW_MAXIMIZE / SW_RESTORE
        # Allow focus stealing: briefly tap ALT (common trick)
        user32.keybd_event(0x12, 0, 0, 0)
        user32.keybd_event(0x12, 0, 2, 0)
        user32.SetForegroundWindow(hwnd)

    def _get(wid):
        hwnd = int(wid)
        if not user32.IsWindow(hwnd):
            return None
        r = _rect(hwnd)
        return dict(id=wid, left=r.left, top=r.top, width=r.right - r.left, height=r.bottom - r.top)

# ------------------------------------------------------------- Linux
elif SYSTEM == "Linux":
    def _list():
        try:
            res = subprocess.run(["wmctrl", "-lGx"], capture_output=True, text=True, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return []
        out = []
        for line in res.stdout.splitlines():
            parts = line.split(None, 8)
            if len(parts) < 8 or parts[1] == "-1":  # -1 = sticky/desktop/panels
                continue
            wid, _, x, y, w, h, cls = parts[:7]
            title = parts[8] if len(parts) > 8 else ""
            if int(w) < 80 or int(h) < 60:
                continue
            out.append(dict(id=wid, title=title or cls, app=cls.split(".")[-1], left=int(x),
                            top=int(y), width=int(w), height=int(h)))
        return out

    def _activate(wid, maximize):
        subprocess.run(["wmctrl", "-ia", wid], timeout=2)
        if maximize:
            subprocess.run(["wmctrl", "-ir", wid, "-b", "add,maximized_vert,maximized_horz"], timeout=2)

    def _get(wid):
        for w in _list():
            if w["id"] == wid:
                return w
        return None

# ------------------------------------------------------------- macOS
elif SYSTEM == "Darwin":
    def _list():
        try:
            import Quartz
        except ImportError:
            return []
        infos = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID)
        out = []
        for i in infos:
            if i.get("kCGWindowLayer", 1) != 0:
                continue
            b = i.get("kCGWindowBounds", {})
            if b.get("Width", 0) < 80 or b.get("Height", 0) < 60:
                continue
            app = i.get("kCGWindowOwnerName", "")
            out.append(dict(id=str(i["kCGWindowNumber"]), title=i.get("kCGWindowName") or app, app=app,
                            pid=i.get("kCGWindowOwnerPID"), left=int(b["X"]), top=int(b["Y"]),
                            width=int(b["Width"]), height=int(b["Height"])))
        return out

    def _activate(wid, maximize):
        for w in _list():
            if w["id"] == wid:
                script = f'tell application "System Events" to set frontmost of (first process whose unix id is {w["pid"]}) to true'
                subprocess.run(["osascript", "-e", script], timeout=3)
                return

    def _get(wid):
        for w in _list():
            if w["id"] == wid:
                return w
        return None
else:
    def _list():
        return []

    def _activate(wid, maximize):
        pass

    def _get(wid):
        return None


def list_windows():
    try:
        return _list()
    except Exception:
        return []


def activate(wid, maximize=False):
    _activate(wid, maximize)


def get(wid):
    try:
        return _get(wid)
    except Exception:
        return None
