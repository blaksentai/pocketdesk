"""Screen capture + JPEG encoding on a dedicated thread (mss objects are thread-bound)."""
import asyncio
import concurrent.futures
import hashlib
import io
import threading
import time

import platform

import mss
from PIL import Image

import winsignin

SYSTEM = platform.system()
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
    """Monitor list from a short-lived mss object on the calling thread, so asking for it never
    waits behind (or gets stuck behind) the capture/encode thread."""
    with mss.mss() as sct:
        return [dict(m) for m in sct.monitors[1:]]


def reset_executor():
    """The capture thread froze (e.g. inside a graphics driver): abandon it and start a fresh one.
    mss objects are per-thread, so the new thread opens its own."""
    global _executor, _enc_executor, _dxgi_executor
    old, old_enc, old_dxgi = _executor, _enc_executor, _dxgi_executor
    _dxgi_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="dxgi")
    old_dxgi.shutdown(wait=False, cancel_futures=True)
    _executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture")
    _enc_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="encode")
    _dxgi["obj"] = None  # owned by the stuck thread; don't touch it
    old.shutdown(wait=False, cancel_futures=True)
    old_enc.shutdown(wait=False, cancel_futures=True)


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


class _DXGI:
    """Windows: DXGI Desktop Duplication (what screen recorders use). A few milliseconds per
    frame instead of tens, and it only hands over a frame when something changed."""

    def __init__(self):
        import dxcam
        self.dxcam = dxcam
        self.factory = dxcam.DXFactory()
        self.cams = {}

    def _find(self, mon):
        for d, outs in enumerate(self.factory.outputs):
            for o, out in enumerate(outs):
                out.update_desc()
                r = out.desc.DesktopCoordinates
                if (r.left, r.top, r.right - r.left, r.bottom - r.top) == (mon["left"], mon["top"], mon["width"], mon["height"]):
                    return d, o
        raise RuntimeError("monitor not found among DXGI outputs")

    def grab(self, mon):
        key = (mon["left"], mon["top"], mon["width"], mon["height"])
        cam = self.cams.get(key)
        if cam is None:
            d, o = self._find(mon)
            cam = self.cams[key] = self.dxcam.create(device_idx=d, output_idx=o, output_color="BGRA",
                                                     max_buffer_len=2, processor_backend="cv2")
        return cam.grab(copy=True, new_frame_only=True)  # None: nothing changed

    def close(self):
        for cam in self.cams.values():
            try:
                cam.release()
            except Exception:
                pass
        self.cams.clear()


_dxgi = {"obj": None, "retry_at": 0.0, "error": None}


_dxgi_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="dxgi")


def _dxgi_grab_here(mon):
    if _dxgi["obj"] is None:
        _dxgi["obj"] = _DXGI()
    return _dxgi["obj"].grab(mon)


def _dxgi_grab(mon):
    """A frame (or None if unchanged) from DXGI, or raise if DXGI can't be used right now."""
    if SYSTEM != "Windows" or not (DESKTOP["name"] in (None, "Default")):
        raise RuntimeError("not available")  # the lock screen / UAC desktop: use GDI
    if time.monotonic() < _dxgi["retry_at"]:
        raise RuntimeError("cooling down")
    try:
        # DXGI runs on its own thread: setting it up creates a hidden window on the calling thread,
        # and Windows won't move a thread that has a window to the lock screen's desktop, which
        # the capture thread must be free to do (with the unlock service)
        return _dxgi_executor.submit(_dxgi_grab_here, mon).result(timeout=5)
    except Exception as e:
        _dxgi["error"] = str(e)
        obj, _dxgi["obj"] = _dxgi["obj"], None
        if obj:
            _dxgi_executor.submit(obj.close)
        _dxgi["retry_at"] = time.monotonic() + 30  # try again later (e.g. after a desktop switch)
        raise


def _capture_part(monitor_index, region, state):
    """Capture the screen for video, on the capture thread. state keeps the last picture and
    timings between calls."""
    import numpy as np
    t0 = time.monotonic()
    name, changed = winsignin.sync_desktop()
    if changed and hasattr(_local, "sct"):
        _local.sct.close()
        del _local.sct
        state.pop("last", None)
    DESKTOP["name"] = name
    sct = _sct()
    mons = sct.monitors
    mon = mons[monitor_index] if 0 < monitor_index < len(mons) else mons[1]
    full, how = None, "gdi"
    try:
        full = _dxgi_grab(mon)
        how = "dxgi"
        if full is None and state.get("last_full_key") == (monitor_index, how):
            full = state["last_full"]   # unchanged since last time
            fresh = False
        else:
            fresh = full is not None
    except Exception:
        how = "gdi"
    if how == "gdi":
        shot = sct.grab(mon)
        full = np.frombuffer(shot.bgra, np.uint8).reshape(shot.size[1], shot.size[0], 4)
        prev = state.get("last_full") if state.get("last_full_key") == (monitor_index, how) else None
        fresh = prev is None or prev.shape != full.shape or not np.array_equal(prev, full)
    if full is None:  # DXGI had nothing new and we have no earlier picture yet
        full = np.frombuffer(sct.grab(mon).bgra, np.uint8).reshape(mon["height"], mon["width"], 4)
        fresh = True
    state["last_full"], state["last_full_key"] = full, (monitor_index, how)
    state["capture"] = how

    view = dict(left=mon["left"], top=mon["top"], width=mon["width"], height=mon["height"])
    arr = full
    if region:
        sx, sy = full.shape[1] / mon["width"], full.shape[0] / mon["height"]
        l = max(region["left"], mon["left"])
        t = max(region["top"], mon["top"])
        r = min(region["left"] + region["width"], mon["left"] + mon["width"])
        b = min(region["top"] + region["height"], mon["top"] + mon["height"])
        if r - l > 40 and b - t > 40:
            arr = full[int((t - mon["top"]) * sy):int((b - mon["top"]) * sy),
                       int((l - mon["left"]) * sx):int((r - mon["left"]) * sx)]
            view = dict(left=l, top=t, width=r - l, height=b - t)
    t1 = time.monotonic()
    state["cap_ms"] = 0.8 * state.get("cap_ms", (t1 - t0) * 1000) + 0.2 * (t1 - t0) * 1000
    state["last_arr"], state["last_view"] = arr, view   # for a sharp still once the screen stops changing
    return {"arr": arr, "view": view, "fresh": fresh, "at": t1}


def _encode_part(cap, max_dim, state):
    """H.264-encode a captured picture, on the encoder thread. Returns (packets, (w, h, codec), view)."""
    import numpy as np
    import video
    arr, view, fresh = cap["arr"], cap["view"], cap["fresh"]
    now = time.monotonic()
    force = state.pop("force_key", False)
    if fresh or force:
        state["settle_until"] = now + 0.5  # keep encoding briefly after changes stop (then a sharp still follows)
    elif now > state.get("settle_until", 0):
        return None, None, view
    w, h = video.fit(arr.shape[1], arr.shape[0], max_dim)
    enc = state.get("enc")
    if enc is None or (enc.width, enc.height) != (w, h) or enc.bitrate != state["bitrate"] or enc.fps != state["fps"]:
        if enc:
            enc.close()
        enc = state["enc"] = video.Encoder(w, h, state["fps"], state["bitrate"])
        if enc.label != state.get("encoder"):
            state.pop("enc_ms", None)  # new encoder: start its timing afresh
    if force:
        enc.force_key = True
    t1 = time.monotonic()  # time the encoding only, not starting an encoder
    try:
        packets = enc.encode(np.ascontiguousarray(arr))
    except Exception:
        enc.fail()
        state["enc"] = None
        raise
    t2 = time.monotonic()
    state["enc_ms"] = 0.8 * state.get("enc_ms", (t2 - t1) * 1000) + 0.2 * (t2 - t1) * 1000
    sc = getattr(enc, "scale_s", 0) * 1000
    state["scale_ms"] = 0.8 * state.get("scale_ms", sc) + 0.2 * sc
    if enc.too_slow:  # this frame still goes out; the next one uses the next encoder in line
        enc.fail()
        state["enc"] = None
        state["force_key"] = True
    if enc.reopen:  # x264 moves to its fastest setting from the next frame
        enc.close()
        state["enc"] = None
        state["force_key"] = True
    state["encoder"], state["size"] = enc.label, (w, h)
    return packets, (w, h, enc.codec), view


_enc_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="encode")


async def grab_video(loop, monitor_index, region, max_dim, state):
    """Capture + encode one video frame. Returns (packets, (w, h, codec), view); packets is None
    when the screen hasn't changed (and has had time to settle).

    When the computer can't capture and encode a whole frame within one frame's time, the next
    capture runs on its own thread while this frame is encoded, timed to finish just as the
    encoder is free: frames then take as long as the slower step instead of both added up."""
    key = (monitor_index, repr(region))
    cap, carry = None, False
    pf = state.pop("prefetch", None)
    if pf is not None:
        try:
            got = await pf["task"]
        finally:
            pf["task"].cancel()
        # use it unless we waited a while since (flow control): then the picture is out of date
        if pf["key"] == key and time.monotonic() - got["at"] < max(0.04, 0.6 / max(1, state["fps"])):
            cap = got
        else:
            carry = got["fresh"]
    if cap is None:
        cap = await loop.run_in_executor(_executor, _capture_part, monitor_index, region, state)
        cap["fresh"] = cap["fresh"] or carry
    enc_job = loop.run_in_executor(_enc_executor, _encode_part, cap, max_dim, state)
    cap_ms, enc_ms = state.get("cap_ms", 0), state.get("enc_ms", 0)
    if cap_ms + enc_ms > 0.8 * 1000 / max(1, state["fps"]):  # the computer is the limit: overlap

        async def later(delay):
            if delay > 0:
                await asyncio.sleep(delay)
            return await loop.run_in_executor(_executor, _capture_part, monitor_index, region, state)
        state["prefetch"] = {"key": key, "task": asyncio.ensure_future(later(max(0.0, enc_ms - cap_ms - 3) / 1000))}
    return await enc_job


def _still(state, max_dim):
    """The latest screen picture as a sharp JPEG: full resolution (up to what the phone can show)
    and full colour detail, which video can't afford while things move."""
    import numpy as np
    arr, view = state.get("last_arr"), state.get("last_view")
    if arr is None:
        return None
    h, w = arr.shape[:2]
    s = min(1.0, max_dim / max(w, h))
    tw, th = max(2, int(w * s)), max(2, int(h * s))
    try:
        import cv2
        img = cv2.cvtColor(np.ascontiguousarray(arr), cv2.COLOR_BGRA2BGR)
        if (tw, th) != (w, h):
            img = cv2.resize(img, (tw, th), interpolation=cv2.INTER_AREA)
        params = [cv2.IMWRITE_JPEG_QUALITY, 88]
        if hasattr(cv2, "IMWRITE_JPEG_SAMPLING_FACTOR"):  # keep full colour detail (sharp coloured text)
            params += [cv2.IMWRITE_JPEG_SAMPLING_FACTOR, cv2.IMWRITE_JPEG_SAMPLING_FACTOR_444]
        ok, buf = cv2.imencode(".jpg", img, params)
        data = buf.tobytes() if ok else None
    except ImportError:
        im = Image.frombuffer("RGBA", (w, h), np.ascontiguousarray(arr), "raw", "BGRA", 0, 1).convert("RGB")
        if (tw, th) != (w, h):
            im = im.resize((tw, th), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, "JPEG", quality=88, subsampling=0)
        data = out.getvalue()
    return (data, (tw, th), view) if data else None


async def still(loop, state, max_dim):
    return await loop.run_in_executor(_enc_executor, _still, state, max_dim)


def close_video(state):
    pf = state.pop("prefetch", None)
    if pf:
        pf["task"].cancel()
    enc = state.pop("enc", None)
    if enc:
        _enc_executor.submit(enc.close)


async def grab(loop, monitor_index, region, max_dim, quality, last_hash):
    return await loop.run_in_executor(_executor, _grab, monitor_index, region, max_dim, quality, last_hash)
