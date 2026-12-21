"""H.264 encoding of the screen for smooth, low-bandwidth streaming to the phone.

Uses the graphics chip's encoder when there is one (NVIDIA, Intel or AMD), otherwise x264
on the CPU. Output is Annex B H.264 with no B-frames, so every
frame can be shown the moment it arrives; the phone decodes it with WebCodecs.
"""
import logging
import os
import platform
import threading
import time
from fractions import Fraction

log = logging.getLogger("pocketdesk.video")
SYSTEM = platform.system()

try:
    import av
    import numpy as np
    AVAILABLE = True
except Exception:  # PyAV not installed: the picture stream is used instead
    AVAILABLE = False

try:  # OpenCV resizes and converts colours many times faster than PyAV's built-in scaler
    import cv2
    CONVERTER = "opencv"
except Exception:
    cv2 = None
    CONVERTER = "pyav"


def ensure_opencv():
    """If OpenCV is missing (an update's install can land where this program doesn't look, e.g.
    when it ran under another Windows account), install it from here, as the account that uses it.
    Runs once, on a background thread; the next frames pick it up without a restart."""
    global cv2, CONVERTER
    if cv2 is not None or SYSTEM != "Windows" or not AVAILABLE:
        return
    import importlib
    import subprocess
    import sys
    py = sys.executable
    if os.path.basename(py).lower() == "pythonw.exe":
        py = os.path.join(os.path.dirname(py), "python.exe")
    CONVERTER = "installing"
    log.info("OpenCV isn't installed: installing it for faster video")
    try:
        r = subprocess.run([py, "-m", "pip", "install", "--disable-pip-version-check", "-q", "opencv-python-headless"],
                           capture_output=True, timeout=900, creationflags=0x08000000)
        if r.returncode != 0:
            log.warning("installing OpenCV failed: %s", (r.stderr or b"").decode(errors="replace")[-1500:])
        importlib.invalidate_caches()
        import cv2 as _cv2
        cv2, CONVERTER = _cv2, "opencv"
        log.info("OpenCV installed: video frames now resized with it")
    except Exception as e:
        log.warning("OpenCV still not available: %s", e)
        CONVERTER = "pyav"

# Tried in order; the first that opens and returns frames promptly is kept for the process.
if SYSTEM == "Windows":
    # (Media Foundation's h264_mf is left out: on some Intel drivers it hangs forever)
    CANDIDATES = ["h264_nvenc", "h264_qsv", "h264_amf", "libx264"]
elif SYSTEM == "Darwin":
    CANDIDATES = ["h264_videotoolbox", "libx264"]
else:
    CANDIDATES = ["libx264"]

_chosen = None          # encoder that worked
_cv_best = {}           # (source w, h, target w, h) -> fastest (order, threads) found here
_cv_trials = {}
CONV_INFO = ""
_x264_fast = False      # x264 couldn't keep up at its normal setting here: use its fastest one
_broken = set()         # encoders that failed on this computer
WHY = {}                # encoder -> why it isn't used here (shown in the phone's Streaming line)
_lock = threading.Lock()

# Encoders found slow are remembered for a week (so a later driver update gets another try), and
# tried again sooner whenever PocketDesk or the video library changes, since that changes how
# frames reach them (e.g. ready-sized pictures from the graphics chip).
SLOW_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".slow_encoders.json")


def _setup_id():
    try:
        import json
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".installed_version"), encoding="utf-8") as f:
            sha = json.load(f).get("sha", "")[:12]
    except Exception:
        sha = ""
    return f"{getattr(av, '__version__', '?') if AVAILABLE else '-'}|{sha}"


def _load_slow():
    try:
        import json
        with open(SLOW_FILE, encoding="utf-8") as f:
            data = json.load(f)
        now = _setup_id()
        # old entries (just a time) predate this check: give them another try too
        return {k for k, v in data.items()
                if isinstance(v, dict) and v.get("setup") == now and time.time() - v.get("t", 0) < 7 * 86400}
    except Exception:
        return set()


def _remember_slow(name):
    try:
        import json
        try:
            with open(SLOW_FILE, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
        data[name] = {"t": time.time(), "setup": _setup_id()}
        with open(SLOW_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except OSError:
        pass


_broken |= _load_slow()
for _n in _broken:
    WHY[_n] = "was slower than the processor here (tried again after a week)"


def _options(name, fps, bitrate):
    br = str(int(bitrate))
    buf = str(int(bitrate / 2))  # half a second of buffer: keeps delay low
    if name == "libx264":
        return {"preset": "ultrafast" if _x264_fast else "superfast", "tune": "zerolatency", "profile": "high",
                "crf": "20", "maxrate": br, "bufsize": buf, "bf": "0", "rc-lookahead": "0",
                "threads": str(min(8, max(2, (os.cpu_count() or 4) // 2)))}
    if name == "h264_nvenc":
        return {"preset": "p3", "tune": "ll", "rc": "vbr", "cq": "21", "maxrate": br, "bufsize": buf,
                "bf": "0", "zerolatency": "1", "delay": "0", "rc-lookahead": "0", "profile": "high"}
    if name == "h264_qsv":
        return {"preset": "veryfast", "async_depth": "1", "bf": "0", "look_ahead": "0",
                "maxrate": br, "bufsize": buf, "profile": "high"}
    if name == "h264_amf":
        return {"usage": "ultralowlatency", "quality": "speed", "rc": "vbr_peak", "bf": "0",
                "maxrate": br, "bufsize": buf, "profile": "high"}
    if name == "h264_mf":
        return {"scenario": "display_remoting", "rate_control": "cbr", "hw_encoding": "1"}
    if name == "h264_videotoolbox":
        return {"realtime": "1", "allow_sw": "0", "profile": "high"}
    return {}


def _codec_string(data):
    """'avc1.PPCCLL' for WebCodecs, read from the SPS in a keyframe."""
    i = data.find(b"\x00\x00\x01")
    while i != -1 and i + 6 < len(data):
        if data[i + 3] & 0x1F == 7:
            p, c, lv = data[i + 4], data[i + 5], data[i + 6]
            return f"avc1.{p:02X}{c:02X}{lv:02X}"
        i = data.find(b"\x00\x00\x01", i + 3)
    return None


class Encoder:
    """One encoder for one picture size. Not thread-safe: use it from the capture thread only."""

    def __init__(self, width, height, fps, bitrate):
        self.width, self.height = width, height
        self.fps, self.bitrate = fps, bitrate
        self.codec = None
        self.t0 = time.monotonic()
        self.ctx, self.name = self._open()
        self.pix_fmt = self.ctx.pix_fmt
        self.force_key = True
        self.times = []         # encode times of recent frames
        self.too_slow = False   # set when a graphics-chip encoder turns out slower than the CPU would be
        self.reopen = False     # set when x264 should start again at its fastest setting
        self.label = "libx264-fast" if self.name == "libx264" and _x264_fast else self.name

    def _make(self, name):
        ctx = av.CodecContext.create(name, "w")
        ctx.width, ctx.height = self.width, self.height
        ctx.time_base = Fraction(1, 1000)
        ctx.framerate = Fraction(int(self.fps), 1)
        fmts = [f.name for f in (ctx.codec.video_formats or [])]
        ctx.pix_fmt = "nv12" if ("nv12" in fmts and name != "libx264") else "yuv420p"
        ctx.bit_rate = int(self.bitrate)
        ctx.gop_size = int(self.fps * 10)  # keyframes mostly on demand (new phone, resize, error)
        ctx.max_b_frames = 0
        ctx.options = _options(name, self.fps, self.bitrate)
        ctx.open()
        return ctx

    def _probe(self, ctx):
        """Hardware encoders can hold frames back, or hang outright. Try a few frames on a side
        thread: keep the encoder only if it answers within 2 frames and within 3 seconds."""
        result = []
        t = threading.Thread(target=lambda: result.append(self._probe_frames(ctx)), daemon=True)
        t.start()
        t.join(3.0)
        return bool(result and result[0])

    def _probe_frames(self, ctx):
        blank = av.VideoFrame.from_ndarray(np.zeros((self.height, self.width, 4), np.uint8), format="bgra")
        blank = blank.reformat(format=ctx.pix_fmt)
        for i in range(3):
            blank.pts = i * 33
            if ctx.encode(blank):
                return True
        return False

    def _open(self):
        global _chosen
        with _lock:
            order = ([_chosen] if _chosen else []) + [c for c in CANDIDATES if c != _chosen and c not in _broken]
        for name in order:
            if name not in av.codecs_available:
                WHY.setdefault(name, "not in this video library")
                continue
            try:
                if name != _chosen and name != "libx264":
                    if not self._probe(self._make(name)):
                        raise RuntimeError("holds frames back")
                ctx = self._make(name)
                if name != _chosen:
                    log.info("video encoder: %s", name)
                _chosen = name
                return ctx, name
            except Exception as e:
                log.info("video encoder %s not usable: %s", name, e)
                WHY[name] = str(e)[:200] or type(e).__name__
                with _lock:
                    _broken.add(name)
        raise RuntimeError("no H.264 encoder available")

    def encode(self, bgra):
        """bgra: HxWx4 uint8 array of any size (scaled here), or a VideoFrame already at the
        encoder's size (from the graphics chip). Returns [(bytes, is_key)]."""
        t0 = time.monotonic()
        if isinstance(bgra, av.VideoFrame):
            frame = bgra if bgra.format.name == self.pix_fmt else bgra.reformat(format=self.pix_fmt)
            try:
                frame.time_base = self.ctx.time_base  # our timestamps are in ms: don't rescale them
            except Exception:
                pass
        else:
            frame = self._convert(bgra)
        self.scale_s = time.monotonic() - t0   # resizing + colour conversion part of the encode time
        frame.pts = int((time.monotonic() - self.t0) * 1000)
        if self.force_key:
            frame.pict_type = av.video.frame.PictureType.I
            self.force_key = False
        out = []
        for pkt in self.ctx.encode(frame):
            data = bytes(pkt)
            key = bool(pkt.is_keyframe)
            if key:
                if _codec_string(data) is None and self.ctx.extradata and self.ctx.extradata[:3] in (b"\x00\x00\x01", b"\x00\x00\x00"):
                    data = bytes(self.ctx.extradata) + data  # SPS/PPS kept separately: put them in front
                self.codec = _codec_string(data) or self.codec
            out.append((data, key))
        self._check_speed(time.monotonic() - t0)
        return out

    def _convert(self, bgra):
        """Resize to the encoder's size and convert to its colour format."""
        if cv2 is not None and self.pix_fmt in ("yuv420p", "nv12"):
            try:
                return self._convert_cv2(bgra)
            except Exception as e:
                log.warning("OpenCV conversion failed (%s): using PyAV's", e)
                globals()["cv2"] = None
                globals()["CONVERTER"] = "pyav"
        frame = av.VideoFrame.from_ndarray(bgra, format="bgra")
        return frame.reformat(width=self.width, height=self.height, format=self.pix_fmt,
                              interpolation="AREA" if bgra.shape[1] > self.width else "BICUBIC")

    def _convert_cv2(self, bgra):
        """Colour conversion + shrinking with OpenCV. Which way is fastest depends on the processor
        and the sizes, so the first frames at each size try every combination of order and thread
        count, and the fastest is kept."""
        global CONV_INFO
        h0, w0 = bgra.shape[0] // 2 * 2, bgra.shape[1] // 2 * 2   # the conversion needs even sizes
        if (h0, w0) != bgra.shape[:2]:
            bgra = bgra[:h0, :w0]
        key = (w0, h0, self.width, self.height)
        best = _cv_best.get(key)
        if best is None:
            trials = _cv_trials.setdefault(key, {})
            orders = ("shrink", "planes") if (w0, h0) != (self.width, self.height) else ("planes",)
            combos = [(m, n) for m in orders for n in sorted({1, 2, min(4, os.cpu_count() or 1)})]
            todo = [c for c in combos if len(trials.get(c, [])) < 3]
            if todo:
                combo = min(todo, key=lambda c: len(trials.get(c, [])))
                cv2.setNumThreads(combo[1])
                t = time.perf_counter()
                out = self._convert_cv2_with(bgra, combo[0])
                trials.setdefault(combo, []).append(time.perf_counter() - t)
                return out
            best = _cv_best[key] = min(combos, key=lambda c: sorted(trials[c])[1])
            log.info("picture conversion %sx%s -> %sx%s: %s first, %s thread(s) [%s]", w0, h0, self.width, self.height,
                     best[0], best[1], ", ".join(f"{m}/{n}: {sorted(v)[1] * 1000:.1f} ms" for (m, n), v in trials.items()))
        CONV_INFO = f"{best[0]} first, {best[1]} thread{'s' if best[1] > 1 else ''}"
        cv2.setNumThreads(best[1])
        return self._convert_cv2_with(bgra, best[0])

    def _convert_cv2_with(self, bgra, method):
        """shrink: shrink the colour picture with AREA, then convert the small one (AREA is quick
        for whole-number factors like half size). planes: convert at full size, then AREA-shrink
        the brightness and colour planes separately (quicker at in-between sizes). Same picture."""
        h0, w0 = bgra.shape[:2]
        w, h = self.width, self.height
        how = cv2.INTER_AREA if w < w0 else cv2.INTER_CUBIC
        if method == "shrink" and (w0, h0) != (w, h):
            bgra = cv2.resize(bgra, (w, h), interpolation=how)
            h0, w0 = h, w
        yuv = cv2.cvtColor(bgra, cv2.COLOR_BGRA2YUV_I420)        # BT.601, limited range, as decoders expect
        y = yuv[:h0]
        chroma = yuv[h0:].reshape(-1)            # U plane then V plane (not always whole rows)
        n = (h0 // 2) * (w0 // 2)
        u = chroma[:n].reshape(h0 // 2, w0 // 2)
        v = chroma[n:2 * n].reshape(h0 // 2, w0 // 2)
        if (w0, h0) != (w, h):
            y = cv2.resize(y, (w, h), interpolation=how)
            u = cv2.resize(u, (w // 2, h // 2), interpolation=how)
            v = cv2.resize(v, (w // 2, h // 2), interpolation=how)
        out = np.empty((h * 3 // 2, w), np.uint8)
        out[:h] = y
        if self.pix_fmt == "nv12":
            out[h:].reshape(h // 2, w // 2, 2)[:] = np.stack([u, v], axis=-1)
            return av.VideoFrame.from_ndarray(out, format="nv12")
        flat = out[h:].reshape(-1)
        flat[:u.size] = u.ravel()
        flat[u.size:] = v.ravel()
        return av.VideoFrame.from_ndarray(out, format="yuv420p")

    def _check_speed(self, dt):
        """Some graphics drivers make their encoder far slower than advertised (we've seen 200 ms a
        frame). Measure it: if it's slower than x264 on the CPU would be, use the next encoder."""
        global _x264_fast
        if self.too_slow or self.reopen or (self.name == "libx264" and _x264_fast):
            return
        self.times.append(dt)
        if len(self.times) < 25:
            return
        recent = sorted(self.times[-20:])
        median = recent[len(recent) // 2]
        if self.name == "libx264":
            # half a frame (at up to 30 fps) for encoding leaves the rest for capturing the screen
            if median > 0.5 / min(self.fps, 30):
                log.warning("x264 takes %.0f ms per frame here: switching to its fastest setting", median * 1000)
                _x264_fast = True
                self.reopen = True
            self.times = self.times[-20:]
            return
        limit = 0.012 + 0.020 * (self.width * self.height) / (1920 * 1080)  # roughly x264's speed
        if median > limit:
            log.warning("video encoder %s is slow here (%.0f ms per frame): trying the next one", self.name, median * 1000)
            WHY[self.name] = f"too slow here ({median * 1000:.0f} ms a frame)"
            self.too_slow = True
        self.times = self.times[-20:]

    def fail(self):
        """This encoder broke mid-stream (e.g. the graphics driver reset): don't use it again."""
        global _chosen
        if self.too_slow:
            _remember_slow(self.name)
        with _lock:
            if self.name != "libx264":
                _broken.add(self.name)
            if _chosen == self.name:
                _chosen = None
        self.close()

    def close(self):
        try:
            self.ctx.close()
        except Exception:
            pass


def fit(width, height, max_dim):
    """Size to encode at: within max_dim, even numbers (H.264 needs them)."""
    s = min(1.0, max_dim / max(width, height))
    return max(2, int(width * s) // 2 * 2), max(2, int(height * s) // 2 * 2)


def mark_broken(name):
    """Don't use this encoder again in this run (it froze)."""
    global _chosen
    with _lock:
        if name and name != "libx264":
            _broken.add(name)
            _remember_slow(name)
        if _chosen == name:
            _chosen = None


def encoder_name():
    return _chosen
