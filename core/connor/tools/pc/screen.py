"""Desktop screenshots -> capture store -> model (vision) + capture card.

Also registers the hub command `capture.desktop` {monitor?} -> {capture_id, url, path, ...}.
The command handler has no Core, so the URL is built from the Core seen by the
last tool call, or from data/runtime.json (always written by __main__)."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from urllib.parse import quote

from ... import paths
from ...hub import hub
from ..base import ToolContext, ToolResult, tool
from . import _win

log = logging.getLogger(__name__)
_core = None          # set on first tool call


def monitors() -> list[dict]:
    import mss
    with mss.mss() as s:
        return [dict(m) for m in s.monitors]       # [0] = all monitors combined


def _foreground_monitor(mons: list[dict]) -> int:
    fg = _win.foreground()
    if not fg or len(mons) <= 2:
        return 1
    try:
        import win32gui
        l, t, r, b = win32gui.GetWindowRect(fg.hwnd)
        cx, cy = (l + r) // 2, (t + b) // 2
        for i, m in enumerate(mons[1:], start=1):
            if m["left"] <= cx < m["left"] + m["width"] and m["top"] <= cy < m["top"] + m["height"]:
                return i
    except Exception:
        pass
    return 1


def capture_window(hwnd: int):
    """PIL image of one window, even when it's behind other windows (PrintWindow with
    PW_RENDERFULLCONTENT, which also renders GPU/Chromium content). Falls back to a
    screen crop of the window rectangle if PrintWindow returns a blank frame."""
    import ctypes

    import win32gui
    import win32ui
    from PIL import Image, ImageStat

    if win32gui.IsIconic(hwnd):
        raise ValueError("that window is minimized")
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    w, h = r - l, b - t
    if w <= 0 or h <= 0:
        raise ValueError("that window has no size")
    hdc = win32gui.GetWindowDC(hwnd)
    src = win32ui.CreateDCFromHandle(hdc)
    mem = src.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    try:
        bmp.CreateCompatibleBitmap(src, w, h)
        mem.SelectObject(bmp)
        ok = ctypes.windll.user32.PrintWindow(hwnd, mem.GetSafeHdc(), 2)
        info = bmp.GetInfo()
        img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bmp.GetBitmapBits(True),
                               "raw", "BGRX", 0, 1)
    finally:
        win32gui.DeleteObject(bmp.GetHandle())
        mem.DeleteDC()
        src.DeleteDC()
        win32gui.ReleaseDC(hwnd, hdc)
    if not ok or max(ImageStat.Stat(img).extrema[0][1], ImageStat.Stat(img).extrema[1][1]) < 8:
        import mss
        with mss.mss() as s:                          # visible-area fallback
            shot = s.grab({"left": l, "top": t, "width": w, "height": h})
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    # trim the invisible resize borders Windows 10/11 adds around windows
    try:
        fl, ft, fr, fb = _win.frame_offsets(hwnd)
        if fl or ft or fr or fb:
            img = img.crop((fl, ft, img.width - fr, img.height - fb))
    except Exception:
        pass
    return img


@tool(
    name="screenshot_window",
    description=("Take a screenshot of ONE application window (by app name or window title, e.g. 'discord', "
                 "'chrome', 'spotify', 'vrchat', 'current') and look at it (vision). Works even if the window is "
                 "behind other windows (not if it's minimized). Use when the user asks about a specific app; use "
                 "screenshot_desktop for the whole screen. The image is also shown as a capture card."),
    params={"type": "object", "properties": {
        "app": {"type": "string", "description": "App name or part of the window title; 'current' = focused window."}},
        "required": ["app"]},
    category="pc",
    smart="vision",
)
async def screenshot_window(ctx: ToolContext, app: str) -> ToolResult:
    from ...capture.store import store
    from .windows import find_window

    found = await ctx.run_sync(find_window, app)
    if found is None:
        return ToolResult.error(f"I can't find a window matching {app!r}. Is it open?")
    _, w = found
    try:
        img = await ctx.run_sync(capture_window, w.hwnd)
    except ValueError as e:
        return ToolResult.error(f"Couldn't capture {w.title!r}: {e}.")
    cap = await ctx.run_sync(lambda: store.save(img, source="window", meta={"title": w.title, "exe": w.exe}))
    await ctx.card("capture", {"capture_id": cap.id, "url": ctx.file_url(cap.path), "prompt": w.title})
    return ToolResult.image(cap.path, caption=f"Window {w.title!r} ({w.exe}), {img.width}x{img.height}, "
                                              f"capture {cap.id}.")


def grab(monitor: int | None = None):
    """Returns (Capture, monitor_index, n_monitors). monitor 0 = all screens,
    1..n = one screen, None = the screen with the focused window."""
    import mss
    from PIL import Image
    from ...capture.store import store

    with mss.mss() as s:
        mons = s.monitors
        idx = _foreground_monitor(mons) if monitor is None else int(monitor)
        if idx < 0 or idx >= len(mons):
            raise ValueError(f"monitor must be 0 (all) or 1..{len(mons) - 1}")
        shot = s.grab(mons[idx])
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    cap = store.save(img, source="desktop", meta={"monitor": idx})
    return cap, idx, len(mons) - 1


def file_url(path: Path) -> str | None:
    from connor.hub import hub
    core = getattr(hub, "core", None) or _core
    if core is not None:
        try:
            return core.file_url(path)
        except Exception:
            pass
    try:
        rt = json.loads(paths.RUNTIME_PATH.read_text())
        rel = Path(path).resolve().relative_to(paths.DATA.resolve()).as_posix()
        return f"http://127.0.0.1:{rt['port']}/files/{quote(rel)}?token={rt['token']}"
    except Exception:
        return None


@tool(
    name="screenshot_desktop",
    description=("Take a screenshot of the PC desktop and look at it (vision). Use when the user asks what's on "
                 "their screen/monitor, to read an error dialog, or to see a window. monitor: omit for the screen "
                 "with the focused window, 0 for all screens stitched, 1..n for a specific screen. The image is "
                 "also shown to the user as a capture card. Not for the VR view."),
    params={"type": "object", "properties": {"monitor": {"type": "integer", "minimum": 0, "maximum": 16}}},
    category="pc",
    smart="vision",
)
async def screenshot_desktop(ctx: ToolContext, monitor: int | None = None) -> ToolResult:
    global _core
    _core = ctx.core
    try:
        cap, idx, n = await ctx.run_sync(grab, monitor)
    except ValueError as e:
        return ToolResult.error(str(e))
    url = ctx.file_url(cap.path)
    await ctx.card("capture", {"capture_id": cap.id, "url": url, "prompt": ""})
    which = "all monitors" if idx == 0 else f"monitor {idx} of {n}"
    return ToolResult.image(cap.path, caption=f"Desktop screenshot, {which}, {cap.width}x{cap.height} (capture_id {cap.id}).")


@hub.command("capture.desktop")
async def _capture_desktop(data: dict, client):
    import asyncio
    mon = (data or {}).get("monitor")
    cap, idx, n = await asyncio.to_thread(grab, mon)
    url = file_url(cap.path)
    ev = {"capture_id": cap.id, "url": url, "width": cap.width, "height": cap.height, "source": "desktop"}
    await hub.emit("vr.capture", ev)
    return {**ev, "path": str(cap.path), "monitor": idx}
