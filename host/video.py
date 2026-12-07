"""H.264 encoding of the screen for smooth, low-bandwidth streaming to the phone.

Uses the graphics chip's encoder when there is one (NVIDIA, Intel, AMD, or Windows Media
Foundation), otherwise x264 on the CPU. Output is Annex B H.264 with no B-frames, so every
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

# Tried in order; the first that opens and returns frames promptly is kept for the process.
if SYSTEM == "Windows":
    CANDIDATES = ["h264_nvenc", "h264_qsv", "h264_amf", "h264_mf", "libx264"]
elif SYSTEM == "Darwin":
    CANDIDATES = ["h264_videotoolbox", "libx264"]
else:
    CANDIDATES = ["libx264"]

_chosen = None          # encoder that worked
_broken = set()         # encoders that failed on this computer
_lock = threading.Lock()


def _options(name, fps, bitrate):
    br = str(int(bitrate))
    buf = str(int(bitrate / 2))  # half a second of buffer: keeps delay low
    if name == "libx264":
        return {"preset": "superfast", "tune": "zerolatency", "profile": "high",
                "crf": "23", "maxrate": br, "bufsize": buf, "bf": "0", "rc-lookahead": "0",
                "threads": str(min(8, max(2, (os.cpu_count() or 4) // 2)))}
    if name == "h264_nvenc":
        return {"preset": "p3", "tune": "ll", "rc": "vbr", "cq": "23", "maxrate": br, "bufsize": buf,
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
        """Hardware encoders can hold frames back; only keep ones that answer within 2 frames."""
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
                with _lock:
                    _broken.add(name)
        raise RuntimeError("no H.264 encoder available")

    def encode(self, bgra):
        """bgra: HxWx4 uint8 array of any size (scaled here). Returns [(bytes, is_key)]."""
        frame = av.VideoFrame.from_ndarray(bgra, format="bgra")
        frame = frame.reformat(width=self.width, height=self.height, format=self.pix_fmt,
                               interpolation="BILINEAR")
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
        return out

    def fail(self):
        """This encoder broke mid-stream (e.g. the graphics driver reset): don't use it again."""
        global _chosen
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


def encoder_name():
    return _chosen
