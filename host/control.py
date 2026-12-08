"""Mouse/keyboard injection and power actions."""
import platform
import subprocess

SYSTEM = platform.system()  # 'Windows', 'Darwin', 'Linux'

_mouse = _kbd = None
_Button = _Key = _KeyCode = None


def _init():
    global _mouse, _kbd, _Button, _Key, _KeyCode
    if _mouse is None:
        from pynput import keyboard, mouse  # imported lazily: needs a display
        _mouse, _kbd = mouse.Controller(), keyboard.Controller()
        _Button, _Key, _KeyCode = mouse.Button, keyboard.Key, keyboard.KeyCode


KEY_ALIASES = {
    "win": "cmd", "meta": "cmd", "super": "cmd", "escape": "esc", "return": "enter",
    "del": "delete", "pgup": "page_up", "pgdn": "page_down", "prtsc": "print_screen",
    "control": "ctrl",
}


def _key(name):
    name = KEY_ALIASES.get(name.lower(), name) if len(name) > 1 else name
    if len(name) == 1:
        return _KeyCode.from_char(name)
    return getattr(_Key, name.lower())


def cursor_pos():
    try:
        _init()
        x, y = _mouse.position
        return float(x), float(y)
    except Exception:
        return None


def move_abs(x, y):
    _init()
    _mouse.position = (int(x), int(y))


_frac = [0.0, 0.0]  # sub-pixel movement carried over between trackpad events


def move_rel(dx, dy, bounds=None):
    """Move by (dx, dy) pixels. Fractions are kept and added to the next move, so slow,
    precise finger movements aren't lost to rounding. `bounds` (left, top, width, height)
    keeps the pointer on the screen the phone is showing (e.g. not on a switched-off monitor)."""
    _init()
    _frac[0] += dx
    _frac[1] += dy
    ix, iy = int(_frac[0]), int(_frac[1])  # truncate toward zero, keep the remainder
    _frac[0] -= ix
    _frac[1] -= iy
    if not ix and not iy:
        return
    x, y = _mouse.position
    nx, ny = x + ix, y + iy
    if bounds:
        l, t, w, h = bounds
        nx = max(l, min(l + w - 1, nx))
        ny = max(t, min(t + h - 1, ny))
    _mouse.position = (int(nx), int(ny))


def button(name, action, count=1):
    _init()
    b = getattr(_Button, name if name in ("left", "right", "middle") else "left")
    if action == "down":
        _mouse.press(b)
    elif action == "up":
        _mouse.release(b)
    else:
        _mouse.click(b, max(1, min(3, int(count))))


def scroll(dx, dy):
    _init()
    _mouse.scroll(int(dx), int(dy))


_wheel_frac = [0.0, 0.0]


def scroll_smooth(dx, dy):
    """Scroll by fractions of a wheel notch, for finger-following swipes. Windows takes steps as
    small as 1/120 of a notch; elsewhere whole notches are sent as the fractions add up."""
    _init()
    unit = 120 if SYSTEM == "Windows" else 1
    _wheel_frac[0] += dx * unit
    _wheel_frac[1] += dy * unit
    nx, ny = int(_wheel_frac[0]), int(_wheel_frac[1])
    _wheel_frac[0] -= nx
    _wheel_frac[1] -= ny
    if not (nx or ny):
        return
    if SYSTEM == "Windows":
        _win_wheel(nx, ny)
    else:
        _mouse.scroll(nx, ny)


def _win_wheel(dx, dy):
    import ctypes
    from ctypes import wintypes

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", ctypes.c_int32),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("mi", MOUSEINPUT)]  # MOUSEINPUT is the largest union member

    events = []
    if dy:
        events.append(INPUT(type=0, mi=MOUSEINPUT(mouseData=int(dy), dwFlags=0x0800)))   # MOUSEEVENTF_WHEEL
    if dx:
        events.append(INPUT(type=0, mi=MOUSEINPUT(mouseData=int(dx), dwFlags=0x01000)))  # MOUSEEVENTF_HWHEEL
    arr = (INPUT * len(events))(*events)
    ctypes.windll.user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))


class _XTestKeyboard:
    """Linux/X11: inject keys with the XTest extension. pynput falls back to
    XSendEvent for ordinary characters, which some apps (xterm, many games) ignore."""

    def __init__(self):
        from Xlib import XK, X, display
        from Xlib.ext import xtest
        self.XK, self.X, self.xtest = XK, X, xtest
        self.d = display.Display()
        self.shift = self.d.keysym_to_keycode(XK.XK_Shift_L)
        mn, mx = self.d.display.info.min_keycode, self.d.display.info.max_keycode
        mapping = self.d.get_keyboard_mapping(mn, mx - mn + 1)
        # keycodes with no symbols, usable for characters missing from the layout
        self.spare = [mn + i for i, syms in enumerate(mapping) if not any(syms)][-4:]
        self.spare_i = 0

    def _keysym(self, ch):
        ks = self.XK.string_to_keysym(ch)
        if ks == 0:
            ks = ord(ch) if ord(ch) < 0x100 else 0x01000000 | ord(ch)
        return ks

    def _tap(self, keycode, shift=False):
        X, d = self.X, self.d
        if shift:
            self.xtest.fake_input(d, X.KeyPress, self.shift)
        self.xtest.fake_input(d, X.KeyPress, keycode)
        self.xtest.fake_input(d, X.KeyRelease, keycode)
        if shift:
            self.xtest.fake_input(d, X.KeyRelease, self.shift)
        d.sync()

    def char(self, ch):
        if ch == "\n":
            return self._tap(self.d.keysym_to_keycode(self.XK.XK_Return))
        if ch == "\t":
            return self._tap(self.d.keysym_to_keycode(self.XK.XK_Tab))
        ks = self._keysym(ch)
        for keycode, index in self.d.keysym_to_keycodes(ks):
            if index in (0, 1):
                return self._tap(keycode, shift=index == 1)
        if not self.spare:
            return
        kc = self.spare[self.spare_i % len(self.spare)]
        self.spare_i += 1
        self.d.change_keyboard_mapping(kc, [(ks, ks)])
        self.d.sync()
        self._tap(kc)

    def type(self, text):
        for ch in text:
            self.char(ch)


_xkb = None


def _x11_keyboard():
    global _xkb
    if _xkb is None:
        import os
        if SYSTEM != "Linux" or not os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            _xkb = False
        else:
            try:
                _xkb = _XTestKeyboard()
            except Exception:
                _xkb = False
    return _xkb


def key(name, action="press", mods=()):
    _init()
    xk = _x11_keyboard()
    if xk and len(name) == 1 and action == "press":
        mod_keys = [_key(m) for m in mods]
        for m in mod_keys:
            _kbd.press(m)
        try:
            xk.char(name)
        finally:
            for m in reversed(mod_keys):
                _kbd.release(m)
        return
    mod_keys = [_key(m) for m in mods]
    k = _key(name)
    for m in mod_keys:
        _kbd.press(m)
    try:
        if action in ("press", "down"):
            _kbd.press(k)
        if action in ("press", "up"):
            _kbd.release(k)
    finally:
        for m in reversed(mod_keys):
            _kbd.release(m)


def type_text(text):
    _init()
    xk = _x11_keyboard()
    if xk:
        xk.type(text)
    else:
        _kbd.type(text)


# ---------------------------------------------------------------- touch
# Windows: real touchscreen input (InjectTouchInput), so taps, swipe-to-scroll, drag and
# press-and-hold right-click behave exactly like a touchscreen laptop.
# Elsewhere: emulated with the mouse (press, move, release).
import threading as _threading
import time as _time


class _WinTouch:
    DOWN, UPDATE, UP = 0x10000, 0x20000, 0x40000
    INRANGE, INCONTACT, PRIMARY, CANCELED = 0x2, 0x4, 0x2000, 0x8000

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ctypes = ctypes

        class POINTER_INFO(ctypes.Structure):
            _fields_ = [("pointerType", ctypes.c_uint32), ("pointerId", ctypes.c_uint32),
                        ("frameId", ctypes.c_uint32), ("pointerFlags", ctypes.c_uint32),
                        ("sourceDevice", ctypes.c_void_p), ("hwndTarget", ctypes.c_void_p),
                        ("ptPixelLocation", wintypes.POINT), ("ptHimetricLocation", wintypes.POINT),
                        ("ptPixelLocationRaw", wintypes.POINT), ("ptHimetricLocationRaw", wintypes.POINT),
                        ("dwTime", ctypes.c_uint32), ("historyCount", ctypes.c_uint32),
                        ("InputData", ctypes.c_int32), ("dwKeyStates", ctypes.c_uint32),
                        ("PerformanceCount", ctypes.c_uint64), ("ButtonChangeType", ctypes.c_int)]

        class POINTER_TOUCH_INFO(ctypes.Structure):
            _fields_ = [("pointerInfo", POINTER_INFO), ("touchFlags", ctypes.c_uint32),
                        ("touchMask", ctypes.c_uint32), ("rcContact", wintypes.RECT),
                        ("rcContactRaw", wintypes.RECT), ("orientation", ctypes.c_uint32),
                        ("pressure", ctypes.c_uint32)]

        self.Info = POINTER_TOUCH_INFO
        self.user32 = ctypes.windll.user32
        # one contact, default visual feedback (the little touch circles)
        if not self.user32.InitializeTouchInjection(1, 0x1):
            raise OSError("InitializeTouchInjection failed: %d" % ctypes.GetLastError())
        self.active = False
        self.pos = (0, 0)
        self.last = 0.0

    def _inject(self, flags, x, y):
        info = self.Info()
        pi = info.pointerInfo
        pi.pointerType = 2  # PT_TOUCH
        pi.pointerId = 0
        pi.pointerFlags = flags | self.PRIMARY
        pi.ptPixelLocation.x, pi.ptPixelLocation.y = int(x), int(y)
        info.touchMask = 0x7  # contact area, orientation, pressure
        info.rcContact.left, info.rcContact.right = int(x) - 2, int(x) + 2
        info.rcContact.top, info.rcContact.bottom = int(y) - 2, int(y) + 2
        info.orientation = 90   # 0-359
        info.pressure = 512     # 0-1024 (anything above is rejected as an invalid parameter)
        ok = self.user32.InjectTouchInput(1, self.ctypes.byref(info))
        self.last = _time.monotonic()
        if not ok:
            raise OSError("InjectTouchInput failed: %d" % self.ctypes.GetLastError())

    def event(self, action, x, y):
        held = self.INRANGE | self.INCONTACT
        if action == "down":
            if self.active:  # a stale contact: lift it first
                self._inject(self.UP, *self.pos)
            self._inject(self.DOWN | held, x, y)
            self.active, self.pos = True, (x, y)
        elif action == "move" and self.active:
            self._inject(self.UPDATE | held, x, y)
            self.pos = (x, y)
        elif action == "up" and self.active:
            self.active = False
            if (x, y) != self.pos:
                self._inject(self.UPDATE | held, x, y)
            self._inject(self.UP, x, y)
        elif action == "cancel" and self.active:
            self.active = False
            self._inject(self.UP | self.CANCELED, *self.pos)

    def refresh(self):
        # Windows cancels a touch that isn't reported for a while, so keep a held finger alive
        if self.active and _time.monotonic() - self.last > 0.08:
            self._inject(self.UPDATE | self.INRANGE | self.INCONTACT, *self.pos)


class _MouseTouch:
    def __init__(self):
        self.active = False

    def event(self, action, x, y):
        if action == "down":
            move_abs(x, y)
            button("left", "down")
            self.active = True
        elif action == "move" and self.active:
            move_abs(x, y)
        elif action in ("up", "cancel") and self.active:
            if action == "up":
                move_abs(x, y)
            button("left", "up")
            self.active = False

    def refresh(self):
        pass


_touch = None
_touch_lock = _threading.Lock()


def _touch_dev():
    global _touch
    with _touch_lock:
        if _touch is None:
            if SYSTEM == "Windows":
                try:
                    _touch = _WinTouch()
                except Exception:
                    _touch = _MouseTouch()
            else:
                _touch = _MouseTouch()
        return _touch


def touch_kind():
    """'native' = real touchscreen input, 'mouse' = emulated with the mouse."""
    return "native" if isinstance(_touch_dev(), _WinTouch) else "mouse"


def touch(action, x, y):
    global _touch
    _init()
    dev = _touch_dev()
    try:
        dev.event(action, x, y)
    except OSError as e:
        if not isinstance(dev, _WinTouch):
            raise
        dev.active = False
        if action != "down":
            return  # a lift or move Windows didn't take: the next touch starts fresh
        # Windows won't take touch input here: carry on with the mouse instead of failing
        import logging
        logging.getLogger("pocketdesk").warning("touch injection unavailable (%s): using the mouse", e)
        with _touch_lock:
            _touch = _MouseTouch()
        _touch.event(action, x, y)


def touch_active():
    return _touch is not None and _touch.active


def touch_refresh():
    if _touch is not None:
        _touch.refresh()


# ---------------------------------------------------------------- power
POWER_COMMANDS = {
    "Windows": {
        "shutdown": ["shutdown", "/s", "/t", "5"],
        "restart": ["shutdown", "/r", "/t", "5"],
        "sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
        "hibernate": ["shutdown", "/h"],
        "lock": ["rundll32.exe", "user32.dll,LockWorkStation"],
        "logout": ["shutdown", "/l"],
    },
    "Darwin": {
        "shutdown": ["osascript", "-e", 'tell application "System Events" to shut down'],
        "restart": ["osascript", "-e", 'tell application "System Events" to restart'],
        "sleep": ["pmset", "sleepnow"],
        "lock": ["osascript", "-e",
                 'tell application "System Events" to keystroke "q" using {control down, command down}'],
        "logout": ["osascript", "-e", 'tell application "System Events" to log out'],
    },
    "Linux": {
        "shutdown": ["systemctl", "poweroff"],
        "restart": ["systemctl", "reboot"],
        "sleep": ["systemctl", "suspend"],
        "hibernate": ["systemctl", "hibernate"],
        "lock": ["loginctl", "lock-session"],
        "logout": ["loginctl", "terminate-user", ""],  # filled at runtime
    },
}


def power_actions():
    return sorted(POWER_COMMANDS.get(SYSTEM, {}).keys())


def power(action):
    cmds = POWER_COMMANDS.get(SYSTEM, {})
    if action not in cmds:
        raise ValueError(f"'{action}' is not supported on {SYSTEM}")
    cmd = list(cmds[action])
    if SYSTEM == "Linux" and action == "logout":
        import getpass
        cmd[-1] = getpass.getuser()
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
