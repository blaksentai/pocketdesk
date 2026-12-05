"""Screen capture + JPEG encoding on a dedicated thread (mss objects are thread-bound)."""
import concurrent.futures
import hashlib
import io
import threading

import mss
from PIL import Image

import winsignin

_local = threading.local()
_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture")


def _sct():
    if not hasattr(_local, "sct"):
        _local.sct = mss.mss()
    return _local.sct


def _monitors():
    # index 0 in mss is the union of all monitors; we expose 1..n
    return [dict(m) for m in _sct().monitors[1:]]


def monitors():
    return _executor.submit(_monitors).result()


DESKTOP = {"name": None}  # input desktop seen by the last capture (Windows unlock service only)


def _grab(monitor_index, region, max_dim, quality, last_hash):
    name, changed = winsignin.sync_desktop()
    if changed and hasattr(_local, "sct"):
        _local.sct.close()  # GDI handles belong to the old desktop
        del _local.sct
        last_hash = None
    DESKTOP["name"] = name
    sct = _sct()
    mons = sct.monitors
    mon = mons[monitor_index] if 0 < monitor_index < len(mons) else mons[1]
    shot = sct.grab(mon)
    img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    # region is in the same logical coordinate space as the monitor
    # (points on macOS, pixels elsewhere); the shot may be HiDPI, so scale.
    view = dict(left=mon["left"], top=mon["top"], width=mon["width"], height=mon["height"])
    if region:
        sx = shot.size[0] / mon["width"]
        sy = shot.size[1] / mon["height"]
        l = max(region["left"], mon["left"])
        t = max(region["top"], mon["top"])
        r = min(region["left"] + region["width"], mon["left"] + mon["width"])
        b = min(region["top"] + region["height"], mon["top"] + mon["height"])
        if r - l > 40 and b - t > 40:
            img = img.crop((int((l - mon["left"]) * sx), int((t - mon["top"]) * sy),
                            int((r - mon["left"]) * sx), int((b - mon["top"]) * sy)))
            view = dict(left=l, top=t, width=r - l, height=b - t)

    digest = hashlib.blake2b(img.tobytes(), digest_size=16).digest()
    if digest == last_hash:
        return None, view, digest

    if max_dim and max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=int(quality), optimize=False)
    return (buf.getvalue(), img.size), view, digest


async def grab(loop, monitor_index, region, max_dim, quality, last_hash):
    return await loop.run_in_executor(_executor, _grab, monitor_index, region, max_dim, quality, last_hash)
