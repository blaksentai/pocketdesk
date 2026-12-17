"""Things to fix before the rest of PocketDesk loads.

The video library (PyAV) gained Windows' graphics-chip screen capture and Intel's hardware encoder
in version 16.1. Windows won't let a program replace a library it has loaded, so an update can't
always upgrade it in place: this runs at start-up, before PyAV is imported, and upgrades it then.
"""
import logging
import os
import platform
import subprocess
import sys

log = logging.getLogger("pocketdesk.bootstrap")

WANT_AV = (16, 1)


def _version(dist):
    try:
        from importlib.metadata import version
        return tuple(int(x) for x in version(dist).split(".")[:2] if x.isdigit())
    except Exception:
        return None


def _python():
    py = sys.executable
    if os.path.basename(py).lower() == "pythonw.exe":
        py = os.path.join(os.path.dirname(py), "python.exe")
    return py


def upgrade_av():
    """Windows with Python 3.10 or newer: make sure PyAV is at least 16.1 (graphics-chip capture,
    resizing and encoding). Returns a short note for the log, or None if nothing was needed."""
    if platform.system() != "Windows" or sys.version_info < (3, 10):
        return None
    have = _version("av")
    if have and have >= WANT_AV:
        return None
    if os.environ.get("POCKETDESK_NO_AV_UPGRADE"):
        return None
    try:
        r = subprocess.run([_python(), "-m", "pip", "install", "--disable-pip-version-check", "-q", "--upgrade",
                            "av>=%d.%d" % WANT_AV], capture_output=True, timeout=900, creationflags=0x08000000)
    except Exception as e:
        return f"couldn't upgrade the video library: {e}"
    if r.returncode != 0:
        return "couldn't upgrade the video library: " + (r.stderr or b"").decode(errors="replace").strip()[-400:]
    return f"video library upgraded from {'.'.join(map(str, have or ())) or 'none'} to {'.'.join(map(str, _version('av') or ()))}"
