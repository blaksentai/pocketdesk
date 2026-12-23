"""Is the PC's keyboard focus in a text box? Lets the phone open its keyboard by itself when you
tap one, and put it away when you tap somewhere else, like typing on a phone.

Windows only. Asks UI Automation (what Windows' own touch keyboard uses) for the focused control;
without it, falls back to whether the focused window shows a text caret.

Never for web browsers and apps built on them (Chrome, Edge, Firefox, Discord, VS Code...): a UI
Automation question makes them switch on their screen-reader support, which slows them down until
they're restarted. For those, the pointer's shape decides: they show the text cursor (I-beam)
over a text box. Runs on its own thread:
an app that has stopped responding can stall these questions, and input must never wait on them.
"""
import concurrent.futures
import logging
import platform

log = logging.getLogger("pocketdesk.textfocus")
IS_WIN = platform.system() == "Windows"

_exec = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="textfocus")
_state = {"uia": None, "tried": False, "off": False, "busy": False}

UIA_ComboBox, UIA_Edit, UIA_Document = 50003, 50004, 50030
UIA_IsValuePatternAvailable, UIA_ValueIsReadOnly = 30043, 30046
UIA_IsEnabled, UIA_IsKeyboardFocusable = 30010, 30009


def _uia():
    if _state["tried"]:
        return _state["uia"]
    _state["tried"] = True
    try:
        import comtypes
        import comtypes.client
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)   # no hidden window on this thread
        except OSError:
            pass
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as U
        _state["uia"] = comtypes.client.CreateObject(U.CUIAutomation, interface=U.IUIAutomation)
    except Exception as e:
        log.info("UI Automation unavailable, using the text caret instead: %s", e)
    return _state["uia"]


def _prop(el, pid):
    try:
        return el.GetCurrentPropertyValue(pid)
    except Exception:
        return None


def _by_uia():
    uia = _uia()
    if not uia:
        return None
    el = uia.GetFocusedElement()
    if not el:
        return False
    ct = el.CurrentControlType
    if _prop(el, UIA_IsEnabled) is False:
        return False
    if ct == UIA_Edit:
        return _prop(el, UIA_ValueIsReadOnly) is not True
    if ct in (UIA_Document, UIA_ComboBox):
        # a web page is a read-only document; Word or WordPad's page is an editable one
        return bool(_prop(el, UIA_IsValuePatternAvailable)) and _prop(el, UIA_ValueIsReadOnly) is False
    return False


def _by_caret():
    import ctypes
    from ctypes import wintypes

    class GUITHREADINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hwndActive", wintypes.HWND),
                    ("hwndFocus", wintypes.HWND), ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
                    ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND), ("rcCaret", wintypes.RECT)]
    u32 = ctypes.windll.user32
    u32.GetForegroundWindow.restype = wintypes.HWND
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
    u32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
    fg = u32.GetForegroundWindow()
    if not fg:
        return False
    gi = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
    if not u32.GetGUIThreadInfo(u32.GetWindowThreadProcessId(fg, None), ctypes.byref(gi)):
        return False
    return bool(gi.hwndCaret)


BROWSER_CLASSES = ("Chrome_WidgetWin_", "MozillaWindowClass")
IDC_IBEAM = 32513


def _browser_in_front():
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.windll.user32
    u32.GetForegroundWindow.restype = wintypes.HWND
    u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    fg = u32.GetForegroundWindow()
    if not fg:
        return False
    buf = ctypes.create_unicode_buffer(128)
    u32.GetClassNameW(fg, buf, 128)
    return buf.value.startswith(BROWSER_CLASSES)


def _by_cursor():
    """Is the pointer the text cursor (I-beam)? Browsers load the system's shared one."""
    import ctypes
    from ctypes import wintypes

    class CURSORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("hCursor", wintypes.HANDLE), ("ptScreenPos", wintypes.POINT)]
    u32 = ctypes.windll.user32
    u32.LoadCursorW.restype = wintypes.HANDLE
    u32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    ci = CURSORINFO(cbSize=ctypes.sizeof(CURSORINFO))
    if not u32.GetCursorInfo(ctypes.byref(ci)) or not ci.hCursor:
        return False
    return ci.hCursor == u32.LoadCursorW(None, ctypes.c_void_p(IDC_IBEAM))


def _check():
    try:
        import winsignin
        winsignin.sync_desktop()        # the lock screen and UAC prompts are another desktop
    except Exception:
        pass
    r = None
    try:
        if _browser_in_front():
            return bool(_by_cursor())
    except Exception as e:
        log.debug("pointer shape question failed: %s", e)
    try:
        r = _by_uia()
    except Exception as e:
        log.debug("UI Automation question failed: %s", e)
    if r is None:
        try:
            r = _by_caret()
        except Exception:
            r = False
    return bool(r)


async def in_text_box(timeout=1.5):
    """True/False, or None when it can't be told (not Windows, or the question got stuck)."""
    import asyncio
    if not IS_WIN or _state["off"] or _state["busy"]:
        return None
    _state["busy"] = True
    fut = asyncio.get_running_loop().run_in_executor(_exec, _check)
    try:
        return await asyncio.wait_for(asyncio.shield(fut), timeout)
    except asyncio.TimeoutError:
        log.info("asking which control has focus got stuck: not asking again this run")
        _state["off"] = True
        return None
    finally:
        if fut.done():
            _state["busy"] = False
        else:
            fut.add_done_callback(lambda f: _state.update(busy=False))
