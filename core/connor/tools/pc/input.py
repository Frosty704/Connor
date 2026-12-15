"""Keyboard + clipboard: type text into the focused window, press shortcuts,
read/write the clipboard. `dictate(text)` is the plain entry point for voice."""
from __future__ import annotations

import logging
import time

from ..base import ToolContext, ToolResult, tool
from . import _win

log = logging.getLogger(__name__)

PASTE_THRESHOLD = 40          # longer than this (or non-ASCII / multi-line) -> clipboard paste
MAX_TEXT = 20000
# Combos that close windows/apps -> same confirmation rule as close_app.
CLOSING_COMBOS = {"alt+f4", "ctrl+f4", "ctrl+shift+w", "ctrl+shift+q", "ctrl+q"}


def _needs_paste(text: str) -> bool:
    return len(text) > PASTE_THRESHOLD or not text.isascii() or "\n" in text or "\t" in text


def type_into_focused(text: str, enter: bool = False) -> dict:
    """Blocking. Types into whatever window has focus; returns {window, method}."""
    import keyboard
    fg = _win.foreground()
    _win.wait_modifiers_released()
    if _needs_paste(text):
        _win.paste_text(text)
        method = "paste"
    else:
        keyboard.write(text, delay=0.005)
        method = "keys"
    if enter:
        time.sleep(0.05)
        keyboard.send("enter")
    return {"window": fg.title if fg else "", "exe": fg.exe if fg else "", "method": method}


def dictate(text: str, enter: bool = False) -> str:
    """Plain (blocking) helper for the voice pipeline / agent: put `text` into the
    focused window. Returns a short status string; never raises."""
    if not text:
        return "nothing to type"
    try:
        r = type_into_focused(text[:MAX_TEXT], enter)
        return f"typed {len(text)} chars into {r['window']!r}"
    except Exception as e:
        log.exception("dictate failed")
        return f"dictation failed: {e}"


async def dictate_async(text: str, enter: bool = False) -> str:
    import asyncio
    return await asyncio.to_thread(dictate, text, enter)


def normalize_combo(combo: str) -> str:
    import keyboard
    c = combo.strip().lower().replace(" + ", "+").replace("control", "ctrl").replace("win+", "windows+")
    c = c.replace("cmd+", "windows+").replace("super+", "windows+").replace("escape", "esc")
    keyboard.parse_hotkey(c)          # raises ValueError for unknown keys
    return c


@tool(
    name="type_text",
    description=("Type text into the currently focused window at the cursor (like dictation). Long, multi-line "
                 "or non-English text is pasted via the clipboard (the user's clipboard is restored). "
                 "Set enter=true to press Enter afterwards (e.g. to submit a chat line). Use focus_window first "
                 "if the right window may not be focused. Returns which window received the text."),
    params={"type": "object", "properties": {
        "text": {"type": "string"},
        "enter": {"type": "boolean", "description": "Press Enter after typing. Default false."}},
        "required": ["text"]},
    category="pc",
)
async def type_text(ctx: ToolContext, text: str, enter: bool = False) -> ToolResult:
    if not text:
        return ToolResult.error("No text given.")
    if len(text) > MAX_TEXT:
        return ToolResult.error(f"Text too long ({len(text)} chars, max {MAX_TEXT}).")
    r = await ctx.run_sync(type_into_focused, text, enter)
    where = f"{r['window']!r} ({r['exe']})" if r["window"] else "the focused window"
    return ToolResult.text(f"Typed {len(text)} chars into {where}" + (" and pressed Enter." if enter else "."))


@tool(
    name="press_keys",
    description=("Press a keyboard shortcut in the focused window, e.g. 'ctrl+s', 'ctrl+shift+t', 'alt+tab', "
                 "'win+d', 'f5', 'space', 'enter'. Optional times to repeat (e.g. 'down' 3 times). Combos that "
                 "close windows (alt+f4 etc.) ask the user for confirmation."),
    params={"type": "object", "properties": {
        "combo": {"type": "string", "description": "Keys joined by '+', e.g. 'ctrl+shift+esc'."},
        "times": {"type": "integer", "minimum": 1, "maximum": 50}},
        "required": ["combo"]},
    category="pc",
)
async def press_keys(ctx: ToolContext, combo: str, times: int = 1) -> ToolResult:
    try:
        c = normalize_combo(combo)
    except ValueError as e:
        return ToolResult.error(f"Unknown key combo '{combo}': {e}")
    times = max(1, min(50, int(times)))
    fg = await ctx.run_sync(_win.foreground)
    target = f"{fg.title!r} ({fg.exe})" if fg else "the focused window"
    if c in CLOSING_COMBOS:
        if not await ctx.confirm(f"Press {c}?", f"Press {c} in {target} - this usually closes it; unsaved work may be lost.",
                                 kind="close_app"):
            return ToolResult.text(f"Cancelled - {c} was not pressed.")

    def run():
        import keyboard
        _win.wait_modifiers_released()
        for i in range(times):
            keyboard.send(c)
            if times > 1:
                time.sleep(0.04)
    await ctx.run_sync(run)
    return ToolResult.text(f"Pressed {c}" + (f" x{times}" if times > 1 else "") + f" in {target}.")


def read_clipboard() -> dict:
    import win32clipboard
    with _win._clip_lock:
        _win._open_clipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(15):        # CF_HDROP
                return {"files": list(win32clipboard.GetClipboardData(15))}
            if win32clipboard.IsClipboardFormatAvailable(_win.CF_UNICODETEXT):
                return {"text": win32clipboard.GetClipboardData(_win.CF_UNICODETEXT)}
            if win32clipboard.IsClipboardFormatAvailable(8) or win32clipboard.IsClipboardFormatAvailable(2):
                return {"image": True}
            return {}
        finally:
            win32clipboard.CloseClipboard()


@tool(
    name="get_clipboard",
    description=("Read the clipboard. Returns its text (truncated to 4000 chars), the list of copied files, "
                 "or - if it holds an image - the image itself so you can look at it."),
    category="pc",
)
async def get_clipboard(ctx: ToolContext) -> ToolResult:
    r = await ctx.run_sync(read_clipboard)
    if "text" in r:
        t = r["text"]
        if not t.strip():
            return ToolResult.text("Clipboard text is empty/whitespace.")
        more = f"\n[truncated, {len(t)} chars total]" if len(t) > 4000 else ""
        return ToolResult.text(f"Clipboard text:\n{t[:4000]}{more}")
    if "files" in r:
        return ToolResult.text("Clipboard holds files:\n" + "\n".join(r["files"][:30]))
    if r.get("image"):
        def grab():
            from PIL import ImageGrab
            from ...capture.store import store
            img = ImageGrab.grabclipboard()
            if img is None or not hasattr(img, "size"):
                return None
            return store.save(img, source="clipboard")
        cap = await ctx.run_sync(grab)
        if cap is None:
            return ToolResult.text("Clipboard holds an image, but it couldn't be read.")
        return ToolResult.image(cap.path, caption=f"Clipboard image {cap.width}x{cap.height} (capture_id {cap.id}).")
    return ToolResult.text("Clipboard is empty.")


@tool(
    name="set_clipboard",
    description="Put text on the clipboard (replaces what's there) so the user can paste it. Returns confirmation.",
    params={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    category="pc",
)
async def set_clipboard(ctx: ToolContext, text: str) -> ToolResult:
    await ctx.run_sync(_win.set_clipboard_text, text)
    return ToolResult.text(f"Copied {len(text)} chars to the clipboard.")
