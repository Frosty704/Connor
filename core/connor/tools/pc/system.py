"""System actions: lock, sleep/shutdown/restart/sign-out, kill processes,
open Windows Settings pages."""
from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import subprocess

from ..base import ToolContext, ToolResult, tool
from . import _win

log = logging.getLogger(__name__)
CREATE_NO_WINDOW = 0x08000000

POWER_COMMANDS = {
    "shutdown": lambda d: ["shutdown.exe", "/s", "/t", str(d)],
    "restart": lambda d: ["shutdown.exe", "/r", "/t", str(d)],
    "sign_out": lambda d: ["shutdown.exe", "/l"],
    "sleep": lambda d: ["SetSuspendState(0,0,0)", "(powrprof.dll, sleep - not hibernate)"],
}
POWER_WORDS = {"shutdown": "Shut down", "restart": "Restart", "sign_out": "Sign out of", "sleep": "Put to sleep"}

PROTECTED = {"system", "system idle process", "registry", "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe",
             "services.exe", "lsass.exe", "lsaiso.exe", "svchost.exe", "fontdrvhost.exe", "dwm.exe",
             "memory compression", "secure system", "audiodg.exe", "msmpeng.exe", "conhost.exe", "sihost.exe"}

SETTINGS_PAGES = {
    "home": "ms-settings:", "sound": "ms-settings:sound", "sound_devices": "ms-settings:sound-devices",
    "volume_mixer": "ms-settings:apps-volume", "display": "ms-settings:display",
    "graphics": "ms-settings:display-advancedgraphics", "night_light": "ms-settings:nightlight",
    "bluetooth": "ms-settings:bluetooth", "network": "ms-settings:network-status", "wifi": "ms-settings:network-wifi",
    "ethernet": "ms-settings:network-ethernet", "vpn": "ms-settings:network-vpn", "proxy": "ms-settings:network-proxy",
    "apps": "ms-settings:appsfeatures", "default_apps": "ms-settings:defaultapps", "startup_apps": "ms-settings:startupapps",
    "notifications": "ms-settings:notifications", "focus": "ms-settings:quiethours", "power": "ms-settings:powersleep",
    "battery": "ms-settings:batterysaver", "storage": "ms-settings:storagesense", "windows_update": "ms-settings:windowsupdate",
    "privacy": "ms-settings:privacy", "microphone": "ms-settings:privacy-microphone", "camera": "ms-settings:privacy-webcam",
    "mouse": "ms-settings:mousetouchpad", "keyboard": "ms-settings:typing", "personalization": "ms-settings:personalization",
    "background": "ms-settings:personalization-background", "colors": "ms-settings:colors", "themes": "ms-settings:themes",
    "taskbar": "ms-settings:taskbar", "about": "ms-settings:about", "date_time": "ms-settings:dateandtime",
    "language": "ms-settings:regionlanguage", "gaming": "ms-settings:gaming-gamebar", "game_mode": "ms-settings:gaming-gamemode",
    "accounts": "ms-settings:yourinfo", "printers": "ms-settings:printers", "clipboard": "ms-settings:clipboard",
    "multitasking": "ms-settings:multitasking", "accessibility": "ms-settings:easeofaccess",
    "speech": "ms-settings:speech", "troubleshoot": "ms-settings:troubleshoot", "recovery": "ms-settings:recovery",
    "activation": "ms-settings:activation", "mobile_hotspot": "ms-settings:network-mobilehotspot",
}


# --------------------------------------------------------------------------- execution seams (patched in tests)
def _exec(argv: list[str]) -> None:
    subprocess.Popen(argv, creationflags=CREATE_NO_WINDOW)


def _suspend() -> None:
    ctypes.WinDLL("powrprof").SetSuspendState(0, 0, 0)


def _lock() -> bool:
    return bool(ctypes.WinDLL("user32").LockWorkStation())


def do_power(action: str, delay_s: int) -> None:
    if action == "sleep":
        _suspend()
    else:
        _exec(POWER_COMMANDS[action](delay_s))


# --------------------------------------------------------------------------- tools
@tool(name="lock_pc", description="Lock the Windows session immediately (Win+L equivalent). No confirmation needed.",
      category="pc")
async def lock_pc(ctx: ToolContext) -> ToolResult:
    ok = await ctx.run_sync(_lock)
    return ToolResult.text("PC locked.") if ok else ToolResult.error("LockWorkStation failed.")


_pending: dict[str, asyncio.TimerHandle] = {}


@tool(
    name="power_action",
    description=("Sleep, shut down, restart or sign out of the PC, optionally after delay_s seconds. Always asks the "
                 "user to confirm. action='cancel' aborts a pending delayed shutdown/restart (no confirmation). "
                 "Unsaved work in open apps may be lost."),
    params={"type": "object", "properties": {
        "action": {"type": "string", "enum": ["sleep", "shutdown", "restart", "sign_out", "cancel"]},
        "delay_s": {"type": "integer", "minimum": 0, "maximum": 86400, "description": "Default 0 (now)."}},
        "required": ["action"]},
    category="pc",
)
async def power_action(ctx: ToolContext, action: str, delay_s: int = 0) -> ToolResult:
    if action == "cancel":
        cancelled = list(_pending)
        for h in _pending.values():
            h.cancel()
        _pending.clear()
        await ctx.run_sync(_exec, ["shutdown.exe", "/a"])
        return ToolResult.text("Cancelled any pending shutdown/restart/sleep." + (f" ({', '.join(cancelled)})" if cancelled else ""))
    if action not in POWER_COMMANDS:
        return ToolResult.error(f"Unknown power action {action}.")
    delay_s = max(0, min(86400, int(delay_s or 0)))
    cmd = " ".join(POWER_COMMANDS[action](delay_s))
    when = "now" if delay_s == 0 else f"in {delay_s} s"
    detail = f"{POWER_WORDS[action]} the PC {when}.\nCommand: {cmd}"
    if action != "sleep":
        detail += "\nOpen apps will be closed; unsaved work may be lost."
    if not await ctx.confirm(f"{POWER_WORDS[action]} the PC?", detail, kind="power"):
        return ToolResult.text(f"Cancelled - did not {action.replace('_', ' ')}.")
    if action in ("shutdown", "restart"):
        await ctx.run_sync(do_power, action, delay_s)     # shutdown.exe handles the delay (abortable with /a)
    elif delay_s:
        loop = asyncio.get_running_loop()
        _pending[action] = loop.call_later(delay_s, lambda: loop.run_in_executor(None, do_power, action, 0))
    else:
        # give the reply/confirmation a moment to reach the user before the session goes away
        loop = asyncio.get_running_loop()
        _pending[action] = loop.call_later(1.5, lambda: loop.run_in_executor(None, do_power, action, 0))
    return ToolResult.text(f"{POWER_WORDS[action]} the PC {when}.")


def find_processes(name_or_pid: str) -> list:
    import psutil
    s = str(name_or_pid).strip()
    if s.isdigit():
        try:
            return [psutil.Process(int(s))]
        except psutil.NoSuchProcess:
            return []
    q = s.lower()
    q_exe = q if q.endswith(".exe") else q + ".exe"
    exact, fuzzy = [], []
    for p in psutil.process_iter(["name", "pid"]):
        n = (p.info.get("name") or "").lower()
        if not n:
            continue
        if n == q_exe or n == q:
            exact.append(p)
        elif _win.fuzzy_score(q.removesuffix(".exe"), n.removesuffix(".exe")) >= 0.9:
            fuzzy.append(p)
    if exact:
        return exact
    names = {p.info["name"].lower() for p in fuzzy}
    return fuzzy if len(names) == 1 else []      # never guess between different programs


def _protected(p) -> str | None:
    try:
        n = p.name().lower()
    except Exception:
        return "gone"
    if n in PROTECTED or p.pid in (0, 4):
        return f"{p.name()} is a critical Windows process"
    if p.pid == os.getpid():
        return "that's Connor itself"
    try:
        if p.pid in [c.pid for c in __import__("psutil").Process(os.getpid()).parents()]:
            return "that's Connor's parent app"
    except Exception:
        pass
    return None


def kill(pids: list[int]) -> tuple[list[int], list[int]]:
    import psutil
    procs = []
    for pid in pids:
        try:
            p = psutil.Process(pid)
            p.terminate()
            procs.append(p)
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            pass
    gone, alive = psutil.wait_procs(procs, timeout=3)
    for p in alive:
        try:
            p.kill()
        except Exception:
            pass
    gone2, alive2 = psutil.wait_procs(alive, timeout=2)
    dead = [p.pid for p in gone + gone2]
    return dead, [pid for pid in pids if pid not in dead]


@tool(
    name="kill_process",
    description=("Force-terminate a process by exact process name (e.g. 'chrome' or 'game.exe', all instances) or "
                 "PID. Unsaved work is lost - prefer close_app for normal apps; use this for frozen/hung programs. "
                 "Always asks the user to confirm. Critical Windows processes are refused."),
    params={"type": "object", "properties": {
        "name_or_pid": {"type": "string", "description": "Process name or numeric PID."}},
        "required": ["name_or_pid"]},
    category="pc",
)
async def kill_process(ctx: ToolContext, name_or_pid: str) -> ToolResult:
    procs = await ctx.run_sync(find_processes, str(name_or_pid))
    if not procs:
        return ToolResult.error(f"No (unambiguous) process matches '{name_or_pid}'. Use list_running_apps to see names.")
    for p in procs:
        why = _protected(p)
        if why and why != "gone":
            return ToolResult.error(f"Refused: {why}.")
    names = sorted({p.name() for p in procs})
    pids = [p.pid for p in procs]
    detail = (f"Force-kill {', '.join(names)} - {len(pids)} process(es), PID {', '.join(map(str, pids[:20]))}"
              f"{' …' if len(pids) > 20 else ''}.\nUnsaved work in it will be lost.")
    if not await ctx.confirm(f"Kill {', '.join(names)}?", detail, kind="kill"):
        return ToolResult.text("Cancelled - nothing was killed.")
    dead, alive = await ctx.run_sync(kill, pids)
    msg = f"Killed {len(dead)} process(es) of {', '.join(names)}."
    if alive:
        msg += f" Could not kill PID {', '.join(map(str, alive))} (access denied - may need admin)."
    return ToolResult.text(msg)


@tool(
    name="open_settings_page",
    description="Open a Windows Settings page (e.g. sound, display, bluetooth, wifi, windows_update, volume_mixer).",
    params={"type": "object", "properties": {"page": {"type": "string", "enum": sorted(SETTINGS_PAGES)}},
            "required": ["page"]},
    category="pc",
)
async def open_settings_page(ctx: ToolContext, page: str) -> ToolResult:
    key = page.strip().lower().replace(" ", "_").replace("-", "_")
    uri = SETTINGS_PAGES.get(key)
    if uri is None:
        best = max(SETTINGS_PAGES, key=lambda k: _win.fuzzy_score(key, k))
        if _win.fuzzy_score(key, best) < 0.75:
            return ToolResult.error(f"Unknown settings page '{page}'. Options: {', '.join(sorted(SETTINGS_PAGES))}")
        key, uri = best, SETTINGS_PAGES[best]
    await ctx.run_sync(os.startfile, uri)
    return ToolResult.text(f"Opened Settings > {key.replace('_', ' ')}.")
