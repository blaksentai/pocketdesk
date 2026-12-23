"""Screen capture + JPEG encoding on a dedicated thread (mss objects are thread-bound)."""
import asyncio
import concurrent.futures
import hashlib
import io
import threading
import time

import platform

import logging

import mss
from PIL import Image

import winsignin

log = logging.getLogger("pocketdesk.capture")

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
    _gpu["obj"] = None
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
    _gpu_close_here()  # one screen duplication at a time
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


# ------------------------------------------------------------------ graphics-chip capture
class _GPU:
    """Windows: the whole capture on the graphics chip. FFmpeg's ddagrab takes the screen with
    Desktop Duplication straight into graphics memory, scale_d3d11 shrinks it there (and converts
    it to the encoder's colour format), and only that small picture comes back: no full-size copy
    into main memory and no resizing on the processor.

    Graphics drivers differ, so a few ways of setting it up are tried in turn; the first that
    works is kept. When none does, FFmpeg's own messages say why."""

    # (name, what follows the capture). Intel's own scaler first: some Intel drivers refuse the
    # NV12 pictures scale_d3d11 asks for ("Could not create the texture").
    VARIANTS = [
        ("intel", "hwmap=derive_device=qsv,format=qsv,scale_qsv=w={w}:h={h}:format=nv12,hwdownload,format=nv12"),
        ("intel-vpp", "hwmap=derive_device=qsv,format=qsv,vpp_qsv=w={w}:h={h}:format=nv12,hwdownload,format=nv12"),
        ("d3d11", "scale_d3d11=width={w}:height={h}:format=nv12,hwdownload,format=nv12"),
        ("d3d11-bgra", "scale_d3d11=width={w}:height={h}:format=bgra,hwdownload,format=bgra"),  # colours on the processor
    ]

    def __init__(self):
        import av
        self.av = av
        self.c = self.frames = self.key = self.prev = None

    @classmethod
    def graph(cls, out_idx, crop, size, variant=0):
        # framerate 120 with dup_frames: a frame is always ready within ~8 ms, changed or not
        src = f"ddagrab=output_idx={out_idx}:framerate=120:draw_mouse=0:dup_frames=1:output_fmt=bgra:allow_fallback=1"
        if crop:
            src += ":video_size=%dx%d:offset_x=%d:offset_y=%d" % (crop[2], crop[3], crop[0], crop[1])
        return src + "," + cls.VARIANTS[variant][1].format(w=size[0], h=size[1])

    def _open(self, out_idx, crop, size, variant):
        """Open one way of capturing and take its first frame; raise with FFmpeg's reasons."""
        import av.logging
        old = av.logging.get_level()
        av.logging.set_level(av.logging.VERBOSE)
        try:
            with av.logging.Capture() as logs:
                try:
                    self.c = self.av.open(self.graph(out_idx, crop, size, variant), format="lavfi")
                    self.frames = self.c.decode(video=0)
                    return next(self.frames)
                except Exception as e:
                    self.close()
                    said = [m.strip() for lvl, name, m in logs if lvl <= av.logging.WARNING and m.strip()]
                    raise RuntimeError("; ".join(dict.fromkeys(said[-3:])) or f"{type(e).__name__}: {e}") from e
        finally:
            av.logging.set_level(old)

    def grab(self, out_idx, crop, size):
        key = (out_idx, crop, size)
        if key != self.key:
            self.close()
            tries = [_gpu["variant"]] if _gpu["variant"] is not None else range(len(self.VARIANTS))
            reasons = []
            for v in tries:
                try:
                    frame = self._open(out_idx, crop, size, v)
                except Exception as e:
                    reasons.append(f"{self.VARIANTS[v][0]}: {e}")
                    continue
                if _gpu["variant"] != v:
                    log.info("graphics-chip capture works here (%s)", self.VARIANTS[v][0])
                _gpu["variant"], self.key = v, key
                log.info("capturing on the graphics chip: screen %d%s -> %dx%d", out_idx,
                         " (part %dx%d)" % crop[2:] if crop else "", *size)
                break
            else:
                if _gpu["variant"] is not None:  # the way that worked before failed: try them all next time
                    _gpu["variant"] = None
                raise RuntimeError(" | ".join(reasons)[:600])
        else:
            frame = next(self.frames)
        return frame, b"".join(bytes(p) for p in frame.planes)  # unchanged screen: same picture

    def close(self):
        if self.c is not None:
            try:
                self.c.close()
            except Exception:
                pass
        self.c = self.frames = self.key = self.prev = None


_gpu = {"obj": None, "retry_at": 0.0, "fails": 0, "error": None, "off": False, "outputs": {}, "variant": None}


def _gpu_close_here():
    if _gpu["obj"] is not None:
        _gpu["obj"].close()


def _gpu_grab_here(out_idx, crop, size):
    """Windows allows one screen duplication at a time, so several viewers share one: it runs at
    the biggest size any of them asked for in the last 2 s, and smaller ones are shrunk from it.
    (Reopening it for each viewer's size in turn would make it fall back to slow GDI capture.)"""
    now = time.monotonic()
    wants = _gpu.setdefault("wants", {})
    wants[(out_idx, crop, size)] = now
    for k in [k for k, t in wants.items() if now - t > 2.0]:
        del wants[k]
    same = [k[2] for k in wants if k[:2] == (out_idx, crop)]
    target = max(same, key=lambda s: s[0] * s[1])
    frame, sig = _gpu_grab_one(out_idx, crop, target)
    if target != size:
        frame = frame.reformat(width=size[0], height=size[1])
    return frame, sig


def _gpu_grab_one(out_idx, crop, size):
    obj = _dxgi["obj"]
    if obj is not None:  # one screen duplication at a time
        _dxgi["obj"] = None
        obj.close()
    if _gpu["obj"] is None:
        _gpu["obj"] = _GPU()
    return _gpu["obj"].grab(out_idx, crop, size)


def _gpu_usable():
    if SYSTEM != "Windows" or _gpu["off"] or time.monotonic() < _gpu["retry_at"]:
        return False
    if DESKTOP["name"] not in (None, "Default"):
        return False  # the lock screen / UAC desktop: the processor path handles those
    try:
        import av
        have = getattr(av, "filters_available", None) or getattr(getattr(av, "filter", None), "filters_available", None)
        if have is not None and not {"ddagrab", "scale_d3d11"} <= set(have):
            _gpu["off"], _gpu["error"] = True, "this video library has no graphics-chip capture (needs PyAV 16.1+)"
            log.info("graphics-chip capture unavailable: %s", _gpu["error"])
            return False
    except ImportError:
        return False
    return True


def _gpu_output(mon):
    """ddagrab's output_idx: the monitor's place among the first graphics adapter's outputs."""
    key = (mon["left"], mon["top"], mon["width"], mon["height"])
    if key not in _gpu["outputs"]:
        import dxcam
        found = None
        for d, outs in enumerate(dxcam.DXFactory().outputs):
            for o, out in enumerate(outs):
                out.update_desc()
                r = out.desc.DesktopCoordinates
                if (r.left, r.top, r.right - r.left, r.bottom - r.top) == key:
                    found = (d, o)
        if found is None or found[0] != 0:
            raise RuntimeError("screen isn't on the main graphics adapter")
        _gpu["outputs"][key] = found[1]
    return _gpu["outputs"][key]


def _gpu_capture(mon, region, max_dim, state, t0):
    import video
    view = dict(left=mon["left"], top=mon["top"], width=mon["width"], height=mon["height"])
    crop = None
    if region:
        l = max(region["left"], mon["left"])
        t = max(region["top"], mon["top"])
        r = min(region["left"] + region["width"], mon["left"] + mon["width"])
        b = min(region["top"] + region["height"], mon["top"] + mon["height"])
        if r - l > 40 and b - t > 40:
            x, y = (l - mon["left"]) // 2 * 2, (t - mon["top"]) // 2 * 2
            crop = (x, y, (r - l) // 2 * 2, (b - t) // 2 * 2)
            view = dict(left=l, top=t, width=r - l, height=b - t)
    src_w, src_h = (crop[2], crop[3]) if crop else (mon["width"], mon["height"])
    size = video.fit(src_w, src_h, max_dim)
    out_idx = _dxgi_executor.submit(_gpu_output, mon).result(timeout=5)
    frame, sig = _dxgi_executor.submit(_gpu_grab_here, out_idx, crop, size).result(timeout=3)
    fresh = sig != state.get("gpu_sig")     # judged per viewer: another one may have seen it first
    state["gpu_sig"] = sig
    t1 = time.monotonic()
    _gpu["fails"] = 0
    state["capture"] = "gpu"
    state["cap_ms"] = 0.8 * state.get("cap_ms", (t1 - t0) * 1000) + 0.2 * (t1 - t0) * 1000
    state["last_arr"], state["last_view"], state["still_src"] = None, view, (mon, view)
    return {"frame": frame, "arr": None, "view": view, "fresh": fresh, "at": t1}


def _gpu_failed(e):
    global _dxgi_executor
    _gpu["fails"] += 1
    msg = str(e) if isinstance(e, RuntimeError) else f"{type(e).__name__}: {e}"
    if isinstance(e, concurrent.futures.TimeoutError):
        # stuck inside the graphics driver: leave that thread behind and don't try again this run
        _gpu["off"], _gpu["obj"], _dxgi["obj"] = True, None, None
        old, _dxgi_executor = _dxgi_executor, concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="dxgi")
        old.shutdown(wait=False, cancel_futures=True)
        msg = "the graphics chip stopped answering"
    else:
        obj, _gpu["obj"] = _gpu["obj"], None
        if obj is not None:
            _dxgi_executor.submit(obj.close)
    if msg != _gpu["error"]:
        log.warning("graphics-chip capture failed (%s): using the processor", msg)
    _gpu["error"] = msg
    # a desktop switch or a driver hiccup passes: try again soon; keeps failing: much later
    _gpu["retry_at"] = time.monotonic() + (20 if _gpu["fails"] < 3 else 600)


def _capture_part(monitor_index, region, state, max_dim=None):
    """Capture the screen for video, on the capture thread. state keeps the last picture and
    timings between calls. With max_dim (video), the graphics chip is tried first."""
    import numpy as np
    t0 = time.monotonic()
    name, changed = winsignin.sync_desktop()
    if changed and hasattr(_local, "sct"):
        _local.sct.close()
        del _local.sct
        state.pop("last", None)
    DESKTOP["name"] = name
    if changed and _gpu["obj"] is not None:  # the lock screen came or went: start the duplication afresh
        _dxgi_executor.submit(_gpu_close_here)
    sct = _sct()
    mons = sct.monitors
    mon = mons[monitor_index] if 0 < monitor_index < len(mons) else mons[1]
    if max_dim and _gpu_usable():
        try:
            return _gpu_capture(mon, region, max_dim, state, t0)
        except Exception as e:
            _gpu_failed(e)
            t0 = time.monotonic()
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
    arr, view, fresh, frame = cap["arr"], cap["view"], cap["fresh"], cap.get("frame")
    now = time.monotonic()
    force = state.pop("force_key", False)
    if fresh or force:
        state["settle_until"] = now + 0.5  # keep encoding briefly after changes stop (then a sharp still follows)
    elif now > state.get("settle_until", 0):
        return None, None, view
    w, h = (frame.width, frame.height) if frame is not None else video.fit(arr.shape[1], arr.shape[0], max_dim)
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
        packets = enc.encode(frame if frame is not None else np.ascontiguousarray(arr))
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
    key = (monitor_index, repr(region), max_dim)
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
        cap = await loop.run_in_executor(_executor, _capture_part, monitor_index, region, state, max_dim)
        cap["fresh"] = cap["fresh"] or carry
    enc_job = loop.run_in_executor(_enc_executor, _encode_part, cap, max_dim, state)
    cap_ms, enc_ms = state.get("cap_ms", 0), state.get("enc_ms", 0)
    if cap_ms + enc_ms > 0.8 * 1000 / max(1, state["fps"]):  # the computer is the limit: overlap

        async def later(delay):
            if delay > 0:
                await asyncio.sleep(delay)
            return await loop.run_in_executor(_executor, _capture_part, monitor_index, region, state, max_dim)
        state["prefetch"] = {"key": key, "task": asyncio.ensure_future(later(max(0.0, enc_ms - cap_ms - 3) / 1000))}
    return await enc_job


def _still(state, max_dim):
    """The latest screen picture as a sharp JPEG: full resolution (up to what the phone can show)
    and full colour detail, which video can't afford while things move."""
    import numpy as np
    arr, view = state.get("last_arr"), state.get("last_view")
    if arr is None and state.get("still_src"):
        mon, view = state["still_src"]
        shot = _sct().grab(dict(left=view["left"], top=view["top"], width=view["width"], height=view["height"]))
        arr = np.frombuffer(shot.bgra, np.uint8).reshape(shot.size[1], shot.size[0], 4)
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
