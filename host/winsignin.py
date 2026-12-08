"""Windows sign-in helpers.

* Automatic sign-in (so PocketDesk is running again after a remote power-on).
  Same mechanism as Sysinternals Autologon: the password goes into the LSA
  secret "DefaultPassword" (encrypted by Windows), never as plain text in the registry.
  Needs PocketDesk to run as administrator (the autostart task does).
* Secure-desktop following: when PocketDesk runs through the unlock service
  (winservice.py, as SYSTEM in your session) it can see and control the lock
  screen, sign-in screen and UAC prompts.
* Ctrl+Alt+Del via SendSAS (only from the unlock service).
"""
import ctypes
import logging
import platform
import threading

log = logging.getLogger("pocketdesk.signin")

IS_WIN = platform.system() == "Windows"
SYSTEM_MODE = False  # set by server.py when launched by the unlock service

WINLOGON = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
PASSWORDLESS = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\PasswordLess\Device"
POLICIES = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System"


def is_admin():
    if not IS_WIN:
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


# ------------------------------------------------------------------ LSA secret
if IS_WIN:
    from ctypes import wintypes
    import winreg

    class _LSA_UNICODE_STRING(ctypes.Structure):
        _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", wintypes.LPWSTR)]

    class _LSA_OBJECT_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Length", wintypes.ULONG), ("RootDirectory", wintypes.HANDLE),
                    ("ObjectName", ctypes.c_void_p), ("Attributes", wintypes.ULONG),
                    ("SecurityDescriptor", ctypes.c_void_p), ("SecurityQualityOfService", ctypes.c_void_p)]

    def _lsa_str(s):
        u = _LSA_UNICODE_STRING()
        u.Buffer = s
        u.Length = len(s) * 2
        u.MaximumLength = u.Length + 2
        return u

    def _lsa_store(name, value):
        advapi = ctypes.windll.advapi32
        attrs = _LSA_OBJECT_ATTRIBUTES()
        attrs.Length = ctypes.sizeof(attrs)
        handle = ctypes.c_void_p()
        status = advapi.LsaOpenPolicy(None, ctypes.byref(attrs), 0x00F0FFF, ctypes.byref(handle))  # POLICY_ALL_ACCESS
        if status:
            raise PermissionError("Can't open LSA policy (run PocketDesk as administrator). NTSTATUS 0x%08x" % (status & 0xFFFFFFFF))
        try:
            key = _lsa_str(name)
            data = _lsa_str(value) if value is not None else None
            status = advapi.LsaStorePrivateData(handle, ctypes.byref(key), ctypes.byref(data) if data else None)
            if status and value is not None:
                raise OSError("LsaStorePrivateData failed: 0x%08x" % (status & 0xFFFFFFFF))
        finally:
            advapi.LsaClose(handle)

    def _reg_set(path, name, value, kind=None):
        with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
            winreg.SetValueEx(k, name, 0, kind or winreg.REG_SZ, value)

    def _reg_get(path, name):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
                return winreg.QueryValueEx(k, name)[0]
        except OSError:
            return None

    def _reg_del(path, name):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
                winreg.DeleteValue(k, name)
        except OSError:
            pass


def _split_user(username):
    import socket
    if "\\" in username:
        domain, user = username.split("\\", 1)
        return (socket.gethostname() if domain in (".", "") else domain), user
    if "@" in username:  # Microsoft account
        return "MicrosoftAccount", username
    return socket.gethostname(), username


def autologon_status():
    if not IS_WIN:
        return {"supported": False, "enabled": False, "admin": False}
    return {"supported": True, "enabled": _reg_get(WINLOGON, "AutoAdminLogon") == "1",
            "user": _reg_get(WINLOGON, "DefaultUserName") or "", "admin": is_admin() or SYSTEM_MODE}


def set_autologon(enabled, username="", password=""):
    if not IS_WIN:
        raise ValueError("Automatic sign-in can only be set up by PocketDesk on Windows")
    if enabled:
        if not username or not password:
            raise ValueError("Save your Windows username and password first")
        domain, user = _split_user(username)
        _lsa_store("DefaultPassword", password)          # raises if not admin
        _reg_set(WINLOGON, "AutoAdminLogon", "1")
        _reg_set(WINLOGON, "DefaultUserName", user)
        _reg_set(WINLOGON, "DefaultDomainName", domain)
        _reg_del(WINLOGON, "DefaultPassword")             # never keep a plain-text copy
        _reg_del(WINLOGON, "AutoLogonCount")
        # "Only allow Windows Hello sign-in" hides password sign-in, which autologon needs
        _reg_set(PASSWORDLESS, "DevicePasswordLessBuildVersion", 0, winreg.REG_DWORD)
    else:
        _lsa_store("DefaultPassword", None)
        _reg_set(WINLOGON, "AutoAdminLogon", "0")
        _reg_del(WINLOGON, "DefaultPassword")


# ------------------------------------------------------------------ secure desktop
_tls = threading.local()


def sync_desktop():
    """Attach the calling thread to whatever desktop currently receives input
    (Default, Winlogon = lock/sign-in screen, or the UAC secure desktop).
    Returns (desktop_name, changed). Only does anything in SYSTEM mode."""
    if not (IS_WIN and SYSTEM_MODE):
        return None, False
    u32 = ctypes.windll.user32
    hdesk = u32.OpenInputDesktop(0, False, 0x10000000)  # GENERIC_ALL
    if not hdesk:
        return getattr(_tls, "name", None), False
    buf = ctypes.create_unicode_buffer(256)
    needed = wintypes.DWORD()
    u32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed))  # UOI_NAME
    name = buf.value
    if name == getattr(_tls, "name", None):
        u32.CloseDesktop(hdesk)
        return name, False
    if not u32.SetThreadDesktop(hdesk):
        err = ctypes.GetLastError()
        u32.CloseDesktop(hdesk)
        if getattr(_tls, "warned", None) != name:  # e.g. the thread owns a window: it can't follow
            _tls.warned = name
            log.warning("can't switch thread %s to the %s desktop (error %s)",
                        threading.current_thread().name, name, err)
        return getattr(_tls, "name", None), False
    old = getattr(_tls, "hdesk", None)
    if old:
        u32.CloseDesktop(old)
    _tls.hdesk, _tls.name = hdesk, name
    return name, True


def user_session_locked():
    """Without the unlock service: is the lock screen (or a UAC prompt) showing? Windows puts those
    on a protected desktop that ordinary programs can't open, see or send input to."""
    if not IS_WIN or SYSTEM_MODE:
        return False
    u32 = ctypes.windll.user32
    h = u32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    if not h:
        return True
    u32.CloseDesktop(h)
    return False


def is_locked_desktop(name):
    return bool(name) and name.lower() != "default"


def ctrl_alt_del():
    if not IS_WIN:
        raise ValueError("Ctrl+Alt+Del is a Windows feature")
    if not SYSTEM_MODE:
        raise ValueError("Ctrl+Alt+Del needs the PocketDesk unlock service (see README)")
    # allow services to generate the secure attention sequence
    if _reg_get(POLICIES, "SoftwareSASGeneration") not in (1, 3):
        _reg_set(POLICIES, "SoftwareSASGeneration", 3, winreg.REG_DWORD)
    ctypes.WinDLL("sas.dll").SendSAS(False)
