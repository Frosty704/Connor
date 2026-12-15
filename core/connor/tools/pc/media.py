"""Media transport (play/pause/next...) via Windows' Global System Media
Transport Controls, plus master / per-app volume via pycaw."""
from __future__ import annotations

import asyncio
import logging
import os
import time

from ..base import ToolContext, ToolResult, tool
from . import _win

log = logging.getLogger(__name__)

_STATUS = {0: "closed", 1: "opened", 2: "changing", 3: "stopped", 4: "playing", 5: "paused"}
_KNOWN_AUMID = {"spotify": "Spotify", "chrome": "Chrome", "msedge": "Edge", "308046b0af4a39cb": "Firefox",
                "firefox": "Firefox", "zunemusic": "Media Player", "zunevideo": "Movies & TV",
                "vlc": "VLC", "discord": "Discord", "brave": "Brave", "opera": "Opera"}
VK = {"toggle": 0xB3, "play": 0xB3, "pause": 0xB3, "next": 0xB0, "previous": 0xB1, "stop": 0xB2}


def app_from_aumid(aumid: str) -> str:
    a = (aumid or "").lower()
    for k, v in _KNOWN_AUMID.items():
        if k in a:
            return v
    base = a.split("!")[0].split("\\")[-1]
    base = os.path.splitext(base)[0].split("_")[0].split(".")[-1]
    return base.capitalize() or "unknown app"


# --------------------------------------------------------------------------- GSMTC
async def _session_info(s) -> dict:
    info = {"app": app_from_aumid(s.source_app_user_model_id), "title": "", "artist": "", "status": "unknown"}
    try:
        props = await s.try_get_media_properties_async()
        info["title"], info["artist"] = props.title or "", props.artist or ""
        info["album"] = props.album_title or ""
    except Exception:
        pass
    try:
        info["status"] = _STATUS.get(int(s.get_playback_info().playback_status), "unknown")
    except Exception:
        pass
    return info


async def _gsmtc(action: str | None) -> dict:
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M
    mgr = await M.request_async()
    cur = mgr.get_current_session()
    sessions = list(mgr.get_sessions())
    result: dict = {"acted": False}
    if action and cur is not None:
        fn = {"play": cur.try_play_async, "pause": cur.try_pause_async,
              "toggle": cur.try_toggle_play_pause_async, "next": cur.try_skip_next_async,
              "previous": cur.try_skip_previous_async, "stop": cur.try_stop_async}[action]
        result["acted"] = bool(await fn())
        await asyncio.sleep(0.6)       # let the app update its metadata/status
    elif action == "pause" and cur is None:
        result["acted"] = True         # nothing playing -> nothing to pause
    if action == "pause" and sessions:
        # pause *everything* that's playing, not just the "current" session
        for s in sessions:
            try:
                if int(s.get_playback_info().playback_status) == 4:
                    await s.try_pause_async()
            except Exception:
                pass
    result["current"] = await _session_info(cur) if cur is not None else None
    result["others"] = [await _session_info(s) for s in sessions
                        if cur is None or s.source_app_user_model_id != cur.source_app_user_model_id]
    return result


def gsmtc_sync(action: str | None) -> dict:
    return asyncio.run(asyncio.wait_for(_gsmtc(action), 8))


async def _gsmtc_app(app_hint: str, action: str) -> dict | None:
    """Act on the media session of one app (AUMID contains `app_hint`, e.g. 'Spotify'),
    whatever the 'current' session is. -> {acted, info} or None when the app has no session."""
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M
    mgr = await M.request_async()
    hint = app_hint.lower()
    for s in mgr.get_sessions():
        if hint in (s.source_app_user_model_id or "").lower():
            fn = {"play": s.try_play_async, "pause": s.try_pause_async, "toggle": s.try_toggle_play_pause_async,
                  "next": s.try_skip_next_async, "previous": s.try_skip_previous_async,
                  "stop": s.try_stop_async}[action]
            acted = bool(await fn())
            await asyncio.sleep(0.6)
            return {"acted": acted, "info": await _session_info(s)}
    return None


def gsmtc_app_sync(app_hint: str, action: str) -> dict | None:
    return asyncio.run(asyncio.wait_for(_gsmtc_app(app_hint, action), 8))


def media_key(action: str) -> None:
    vk = VK[action]
    _win.user32.keybd_event(vk, 0, 0, 0)
    _win.user32.keybd_event(vk, 0, _win.KEYEVENTF_KEYUP, 0)


def describe(info: dict | None) -> str:
    if not info:
        return "Nothing is playing."
    what = info["title"] or "(untitled)"
    if info.get("artist"):
        what += f" by {info['artist']}"
    return f"{info['status'].capitalize()}: {what} [{info['app']}]"


@tool(
    name="media_control",
    description=("Control whatever is playing media on the PC (Spotify, browser video, etc.): play, pause, "
                 "toggle, next, previous, stop. 'pause' pauses every playing session. Returns the "
                 "resulting now-playing state."),
    params={"type": "object", "properties": {
        "action": {"type": "string", "enum": ["play", "pause", "toggle", "next", "previous", "stop"]}},
        "required": ["action"]},
    category="pc",
)
async def media_control(ctx: ToolContext, action: str) -> ToolResult:
    if action not in VK:
        return ToolResult.error(f"Unknown media action {action}.")
    try:
        r = await ctx.run_sync(gsmtc_sync, action)
    except Exception as e:
        log.info("GSMTC failed (%s), using media key", e)
        r = None
    if r is None or (not r["acted"] and r["current"] is None):
        await ctx.run_sync(media_key, action)
        return ToolResult.text(f"Sent the {action} media key (no media session reported).")
    note = "" if r["acted"] else " (the app ignored the command)"
    return ToolResult.text(describe(r["current"]) + note)


@tool(
    name="now_playing",
    description="What media is playing right now: title, artist, app and play/pause status (plus other media sessions). Read-only.",
    category="pc",
)
async def now_playing(ctx: ToolContext) -> ToolResult:
    try:
        r = await ctx.run_sync(gsmtc_sync, None)
    except Exception as e:
        return ToolResult.error(f"Media info unavailable: {e}")
    text = describe(r["current"])
    if r["others"]:
        text += "\nOther sessions: " + "; ".join(describe(o) for o in r["others"][:4])
    return ToolResult.text(text)


# --------------------------------------------------------------------------- volume (pycaw)
def _com() -> None:
    try:
        import pythoncom
        pythoncom.CoInitialize()
    except Exception:
        pass


def _endpoint():
    _com()
    from pycaw.pycaw import AudioUtilities
    dev = AudioUtilities.GetSpeakers()
    ep = getattr(dev, "EndpointVolume", None)
    if ep is not None:
        return ep, getattr(dev, "FriendlyName", "")
    from ctypes import POINTER, cast
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import IAudioEndpointVolume
    iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(iface, POINTER(IAudioEndpointVolume)), ""


def get_master() -> dict:
    ep, name = _endpoint()
    return {"level": round(ep.GetMasterVolumeLevelScalar() * 100), "muted": bool(ep.GetMute()), "device": name}


def set_master(level: int | None = None, change: int | None = None) -> dict:
    ep, name = _endpoint()
    before = round(ep.GetMasterVolumeLevelScalar() * 100)
    target = before + change if change is not None else level
    target = max(0, min(100, int(round(target))))
    ep.SetMasterVolumeLevelScalar(target / 100.0, None)
    unmuted = False
    if target > 0 and ep.GetMute():
        ep.SetMute(0, None)
        unmuted = True
    return {"before": before, "level": round(ep.GetMasterVolumeLevelScalar() * 100),
            "muted": bool(ep.GetMute()), "unmuted": unmuted, "device": name}


def set_mute(state: str) -> dict:
    ep, name = _endpoint()
    cur = bool(ep.GetMute())
    new = (not cur) if state == "toggle" else (state == "on")
    ep.SetMute(int(new), None)
    return {"muted": bool(ep.GetMute()), "level": round(ep.GetMasterVolumeLevelScalar() * 100), "device": name}


def list_sessions() -> list[dict]:
    _com()
    from pycaw.pycaw import AudioUtilities
    out = []
    for s in AudioUtilities.GetAllSessions():
        if s.Process is None:
            continue
        try:
            name = s.Process.name()
            vol = s.SimpleAudioVolume
            out.append({"session": s, "exe": name, "name": _win.friendly_exe_name(_win.exe_path_of_pid(s.Process.pid) or name),
                        "level": round(vol.GetMasterVolume() * 100), "muted": bool(vol.GetMute())})
        except Exception:
            continue
    return out


def set_app(app: str, level: int | None, change: int | None, mute: bool | None) -> dict | None:
    sessions = list_sessions()
    scored = []
    for s in sessions:
        sc = max(_win.fuzzy_score(app, os.path.splitext(s["exe"])[0]), _win.fuzzy_score(app, s["name"]))
        scored.append((sc, s))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < 0.6:
        return {"error": "no_match", "available": sorted({s["name"] for s in sessions})}
    best_exe = scored[0][1]["exe"].lower()
    hits = [s for sc, s in scored if s["exe"].lower() == best_exe]    # e.g. several chrome.exe sessions
    before = hits[0]["level"]
    for s in hits:
        vol = s["session"].SimpleAudioVolume
        if level is not None or change is not None:
            tgt = (s["level"] + change) if change is not None else level
            vol.SetMasterVolume(max(0, min(100, int(tgt))) / 100.0, None)
        if mute is not None:
            vol.SetMute(int(mute), None)
    vol = hits[0]["session"].SimpleAudioVolume
    return {"name": hits[0]["name"], "exe": hits[0]["exe"], "before": before,
            "level": round(vol.GetMasterVolume() * 100), "muted": bool(vol.GetMute()), "sessions": len(hits)}


@tool(
    name="get_volume",
    description="Read the master volume/mute state and per-app volume levels of apps currently using audio. Read-only.",
    category="pc",
)
async def get_volume(ctx: ToolContext) -> ToolResult:
    m = await ctx.run_sync(get_master)
    apps = await ctx.run_sync(lambda: list(dict.fromkeys((s["name"], s["level"], s["muted"]) for s in list_sessions())))
    text = f"Master {m['level']}%{' (muted)' if m['muted'] else ''}" + (f" on {m['device']}" if m["device"] else "")
    if apps:
        text += "\nApps: " + ", ".join(f"{n} {l}%{' muted' if mu else ''}" for n, l, mu in apps[:12])
    return ToolResult.text(text)


@tool(
    name="set_volume",
    description=("Set the master (system) volume. Give either level (absolute 0-100) or change (relative, "
                 "e.g. +10 / -20). Setting a level above 0 also unmutes. Returns old and new level."),
    params={"type": "object", "properties": {
        "level": {"type": "integer", "minimum": 0, "maximum": 100},
        "change": {"type": "integer", "minimum": -100, "maximum": 100}}},
    category="pc",
)
async def set_volume(ctx: ToolContext, level: int | None = None, change: int | None = None) -> ToolResult:
    if level is None and change is None:
        return ToolResult.error("Give level (0-100) or change (+/-).")
    r = await ctx.run_sync(set_master, level, change)
    return ToolResult.text(f"Volume {r['before']}% -> {r['level']}%" + (" (unmuted)" if r["unmuted"] else "")
                           + (" (still muted)" if r["muted"] else ""))


@tool(
    name="mute",
    description="Mute, unmute or toggle mute of the master (system) volume. Returns the new state.",
    params={"type": "object", "properties": {
        "state": {"type": "string", "enum": ["toggle", "on", "off"], "description": "on = muted. Default toggle."}}},
    category="pc",
)
async def mute(ctx: ToolContext, state: str = "toggle") -> ToolResult:
    if state not in ("toggle", "on", "off"):
        return ToolResult.error("state must be toggle, on or off.")
    r = await ctx.run_sync(set_mute, state)
    return ToolResult.text(("Muted" if r["muted"] else f"Unmuted (volume {r['level']}%)"))


@tool(
    name="set_app_volume",
    description=("Set the volume of one app's audio (Windows volume mixer), e.g. make Discord quieter or mute "
                 "Chrome. Give level (0-100) or change (+/-), and/or mute true/false. The app must currently "
                 "have an audio session. Returns the new level."),
    params={"type": "object", "properties": {
        "app": {"type": "string", "description": "App name, e.g. 'spotify', 'discord', 'chrome', a game."},
        "level": {"type": "integer", "minimum": 0, "maximum": 100},
        "change": {"type": "integer", "minimum": -100, "maximum": 100},
        "mute": {"type": "boolean"}},
        "required": ["app"]},
    category="pc",
)
async def set_app_volume(ctx: ToolContext, app: str, level: int | None = None, change: int | None = None,
                         mute: bool | None = None) -> ToolResult:
    if level is None and change is None and mute is None:
        return ToolResult.error("Give level, change or mute.")
    r = await ctx.run_sync(set_app, app, level, change, mute)
    if r.get("error"):
        avail = ", ".join(r["available"]) or "none"
        return ToolResult.error(f"No audio session for '{app}'. Apps with audio now: {avail}.")
    return ToolResult.text(f"{r['name']} volume {r['before']}% -> {r['level']}%" + (" (muted)" if r["muted"] else ""))
