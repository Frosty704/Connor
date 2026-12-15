"""Window management: list, focus, minimize/maximize/restore/snap."""
from __future__ import annotations

import os

from ... import names
from ..base import ToolContext, ToolResult, tool
from . import _win

SW_MINIMIZE, SW_MAXIMIZE, SW_RESTORE = 6, 3, 9
SWP_NOZORDER, SWP_NOACTIVATE = 0x0004, 0x0010
_CURRENT = {"active", "current", "this", "this window", "current window", "focused", "foreground"}


def rank_windows(query: str, wins: list[_win.Win]) -> list[tuple[float, _win.Win]]:
    """Windows scored against a title fragment / app name (spelling + sound-alike), best first;
    ties go to the higher z-order."""
    q = query.strip()
    from .apps import ALIASES
    alias = ALIASES.get(_win.norm(q))
    out: list[tuple[float, _win.Win]] = []
    for i, w in enumerate(wins):
        stem = os.path.splitext(w.exe)[0]
        s = max(names.name_score(q, w.title), names.name_score(q, stem),
                names.name_score(q, _win.friendly_exe_name(_win.exe_path_of_pid(w.pid) or w.exe)))
        if alias:
            s = max(s, _win.fuzzy_score(alias, stem), _win.fuzzy_score(alias, w.title) - 0.05)
        s -= i * 0.0005           # z-order tie-break
        out.append((s, w))
    out.sort(key=lambda x: -x[0])
    return [x for x in out if x[0] >= 0.6]


def find_window(query: str, wins: list[_win.Win] | None = None) -> tuple[float, _win.Win] | None:
    """Best window for a title fragment or app name (no ambiguity check)."""
    if query.strip().lower() in _CURRENT:
        fg = _win.foreground()
        return (1.0, fg) if fg else None
    ranked = rank_windows(query, wins if wins is not None else _win.enum_windows())
    return ranked[0] if ranked else None


def _same_program(a: _win.Win, b: _win.Win) -> bool:
    return bool(a.exe) and a.exe.lower() == b.exe.lower()


def resolve_window(query: str, wins: list[_win.Win] | None = None) -> tuple[_win.Win | None, list[_win.Win]]:
    """-> (window, []) when clear, (None, options) when the user should pick, (None, []) for no match.
    Several windows of the same program are not ambiguous: the front-most one wins."""
    if query.strip().lower() in _CURRENT:
        fg = _win.foreground()
        return fg, []
    ranked = rank_windows(query, wins if wins is not None else _win.enum_windows())
    return names.decide(ranked, same=_same_program)


def _ask_window(query: str, options: list[_win.Win]) -> ToolResult:
    labels = [f"'{w.title[:50]}' ({w.exe or '?'})" for w in options]
    return ToolResult.text(names.did_you_mean(labels, query, "window"))


def snap(hwnd: int, side: str) -> None:
    import win32api
    import win32gui
    _win.user32.ShowWindow(hwnd, SW_RESTORE)
    mon = win32api.MonitorFromWindow(hwnd, 2)     # MONITOR_DEFAULTTONEAREST
    l, t, r, b = win32api.GetMonitorInfo(mon)["Work"]
    half = (r - l) // 2
    x = l if side == "left" else l + half
    ol, ot, orr, ob = _win.frame_offsets(hwnd)
    win32gui.SetWindowPos(hwnd, 0, x - ol, t - ot, half + ol + orr, (b - t) + ot + ob,
                          SWP_NOZORDER | SWP_NOACTIVATE)


def do_action(hwnd: int, action: str) -> None:
    if action == "minimize":
        _win.user32.ShowWindow(hwnd, SW_MINIMIZE)
    elif action == "maximize":
        _win.user32.ShowWindow(hwnd, SW_MAXIMIZE)
    elif action == "restore":
        _win.user32.ShowWindow(hwnd, SW_RESTORE)
    elif action in ("snap_left", "snap_right"):
        snap(hwnd, action.split("_")[1])
    else:
        raise ValueError(action)


@tool(
    name="list_windows",
    description=("List visible top-level windows (title, process, minimized/maximized), front-most first; "
                 "the focused one is marked with *. Read-only."),
    category="pc",
)
async def list_windows(ctx: ToolContext) -> ToolResult:
    wins = await ctx.run_sync(_win.enum_windows)
    fg = await ctx.run_sync(_win.foreground)
    if not wins:
        return ToolResult.text("No visible windows.")
    lines = [("* " if fg and w.hwnd == fg.hwnd else "- ") + w.short() for w in wins[:40]]
    return ToolResult.text("\n".join(lines))


@tool(
    name="focus_window",
    description=("Bring a window to the front and give it keyboard focus, matched by title fragment or "
                 "app name (e.g. 'chrome', 'Visual Studio Code', 'Untitled - Notepad'). Restores it if "
                 "minimized. Returns the focused window's title. Use before type_text/press_keys when the "
                 "target isn't already focused."),
    params={"type": "object", "properties": {
        "title_or_app": {"type": "string"}}, "required": ["title_or_app"]},
    category="pc",
)
async def focus_window(ctx: ToolContext, title_or_app: str) -> ToolResult:
    w, options = await ctx.run_sync(resolve_window, title_or_app)
    if w is None and options:
        return _ask_window(title_or_app, options)
    if w is None:
        return ToolResult.error(f"No window matches '{title_or_app}'.")
    ok = await ctx.run_sync(_win.force_foreground, w.hwnd)
    if not ok:
        return ToolResult.error(f"Windows refused to focus {w.short()} (foreground lock); it may be flashing in the taskbar.")
    return ToolResult.text(f"Focused {w.title!r} ({w.exe}).")


@tool(
    name="window_action",
    description=("Minimize, maximize, restore, or snap a window to the left/right half of its monitor. "
                 "target is a title fragment or app name, or 'active' for the currently focused window."),
    params={"type": "object", "properties": {
        "target": {"type": "string", "description": "Title fragment, app name, or 'active'."},
        "action": {"type": "string", "enum": ["minimize", "maximize", "restore", "snap_left", "snap_right"]}},
        "required": ["target", "action"]},
    category="pc",
)
async def window_action(ctx: ToolContext, target: str, action: str) -> ToolResult:
    if action not in ("minimize", "maximize", "restore", "snap_left", "snap_right"):
        return ToolResult.error(f"Unknown action {action}.")
    w, options = await ctx.run_sync(resolve_window, target)
    if w is None and options:
        return _ask_window(target, options)
    if w is None:
        return ToolResult.error(f"No window matches '{target}'.")
    await ctx.run_sync(do_action, w.hwnd, action)
    return ToolResult.text(f"{action.replace('_', ' ').capitalize()}: {w.title!r} ({w.exe}).")
