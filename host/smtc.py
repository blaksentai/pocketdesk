"""Ask Windows what is playing and jump to a time in it.

Windows keeps a list of media sessions (Chrome and Edge tabs such as YouTube, the Media Player
app, Spotify...). Players that allow it can be moved to any position through it. This runs as
its own small process, in the signed-in person's account, and prints one line of JSON:

    python smtc.py status         -> {"ok": true, "title": ..., "position": s, "duration": s, ...}
    python smtc.py seek 23610     -> {"ok": true, "position": 23610, ...}
    python smtc.py rate 1.5       -> {"ok": true, "rate": 1.5, ...}  (players that allow it)
"""
import asyncio
import datetime
import json
import sys


def _secs(td):
    return td.total_seconds() if isinstance(td, datetime.timedelta) else float(td or 0) / 1e7


async def _pick(mgr):
    """The session to control: one that is playing and can seek, else Windows' current one."""
    sessions = list(mgr.get_sessions() or [])
    def score(s):
        try:
            pi = s.get_playback_info()
            playing = int(pi.playback_status) == 4
            seekable = bool(pi.controls.is_playback_position_enabled)
        except Exception:
            playing = seekable = False
        return (seekable and playing) * 4 + seekable * 2 + playing
    if sessions:
        best = max(sessions, key=score)
        if score(best):
            return best
    return mgr.get_current_session()


async def _describe(s):
    pi = s.get_playback_info()
    tl = s.get_timeline_properties()
    status = int(pi.playback_status)
    pos, start, end = _secs(tl.position), _secs(tl.start_time), _secs(tl.end_time)
    try:
        # position is as of last_updated_time: move it on by the time since, while playing
        updated = tl.last_updated_time
        if status == 4 and updated and updated.year > 1601:
            pos += max(0.0, (datetime.datetime.now(datetime.timezone.utc) - updated).total_seconds())
    except Exception:
        pass
    title = artist = ""
    try:
        props = await s.try_get_media_properties_async()
        title, artist = props.title or "", props.artist or ""
    except Exception:
        pass
    duration = max(0.0, end - start)
    return {
        "ok": True, "app": s.source_app_user_model_id or "", "title": title, "artist": artist,
        "playing": status == 4, "paused": status == 5,
        "position": round(min(max(0.0, pos - start), duration or pos), 2), "duration": round(duration, 2),
        "can_seek": bool(pi.controls.is_playback_position_enabled),
        "rate": _rate(pi), "can_rate": bool(pi.controls.is_playback_rate_enabled),
    }


def _rate(pi):
    try:
        r = pi.playback_rate
        r = getattr(r, "value", r)  # an optional number
        return round(float(r), 2) if r else None
    except Exception:
        return None


async def main(argv):
    try:
        from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M
    except ImportError:  # Python older than 3.11: the earlier packaging of the same API
        from winsdk.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M
    mgr = await M.request_async()
    s = await _pick(mgr)
    if s is None:
        return {"ok": False, "error": "nothing_playing"}
    if argv[:1] == ["seek"]:
        target = max(0.0, float(argv[1]))
        start = _secs(s.get_timeline_properties().start_time)
        if not s.get_playback_info().controls.is_playback_position_enabled:
            return {**(await _describe(s)), "ok": False, "error": "cannot_seek"}
        done = await s.try_change_playback_position_async(int((start + target) * 1e7))
        if not done:
            return {**(await _describe(s)), "ok": False, "error": "refused"}
        await asyncio.sleep(0.4)  # let the player report its new position
        d = await _describe(s)
        if abs(d["position"] - target) > 5:
            d["position"] = target
        return d
    if argv[:1] == ["rate"]:
        rate = max(0.1, min(float(argv[1]), 16.0))
        if not s.get_playback_info().controls.is_playback_rate_enabled:
            return {**(await _describe(s)), "ok": False, "error": "cannot_rate"}
        if not await s.try_change_playback_rate_async(rate):
            return {**(await _describe(s)), "ok": False, "error": "cannot_rate"}
        await asyncio.sleep(0.3)
        d = await _describe(s)
        d["rate"] = d["rate"] or rate
        return d
    return await _describe(s)


if __name__ == "__main__":
    try:
        out = asyncio.run(main(sys.argv[1:]))
    except ImportError:
        out = {"ok": False, "error": "missing"}
    except Exception as e:
        out = {"ok": False, "error": "failed", "detail": str(e)[:300]}
    print(json.dumps(out), flush=True)
