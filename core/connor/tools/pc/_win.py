"""Shared Win32 helpers for the PC tools: window enumeration, robust focus,
fuzzy matching, clipboard snapshot/restore and paste.

Private module (leading underscore): `load_all()` skips it, the tool modules
import it directly. Everything here is synchronous - call it through
`ctx.run_sync(...)` from tool handlers.
"""
from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from functools import lru_cache

log = logging.getLogger(__name__)

# Private DLL instances so our restype/argtypes never leak into other modules.
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")

user32.GetForegroundWindow.restype = ctypes.c_void_p
user32.GetWindow.restype = ctypes.c_void_p
user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
for _fn in ("IsWindow", "IsWindowVisible", "IsIconic", "IsZoomed", "SetForegroundWindow",
            "BringWindowToTop", "GetWindowTextLengthW"):
    getattr(user32, _fn).argtypes = [ctypes.c_void_p]
user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
user32.SetFocus.argtypes = [ctypes.c_void_p]
user32.SetFocus.restype = ctypes.c_void_p
user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
dwmapi.DwmGetWindowAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]

# --------------------------------------------------------------------------- fuzzy
# Spelling-only matching lives in connor.names (with the sound-alike layer `name_score`);
# re-exported here for the PC tools. Safety checks (Discord title verification) use the
# strict `fuzzy_score`, never the sound-alike score.
from ...names import fuzzy_score, norm  # noqa: E402,F401


# --------------------------------------------------------------------------- windows
@dataclass
class Win:
    hwnd: int
    title: str
    pid: int
    exe: str          # e.g. "Discord.exe" ("" if unknown)
    cls: str
    minimized: bool
    maximized: bool

    def short(self) -> str:
        st = " [min]" if self.minimized else (" [max]" if self.maximized else "")
        return f"{self.title!r} ({self.exe or '?'}, pid {self.pid}){st}"


GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
GW_OWNER = 4
DWMWA_CLOAKED = 14
DWMWA_EXTENDED_FRAME_BOUNDS = 9

_SKIP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
                 "Windows.UI.Core.CoreWindow", "IME", "MSCTFIME UI", "tooltips_class32"}


def _is_cloaked(hwnd: int) -> bool:
    val = ctypes.c_int(0)
    try:
        dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), DWMWA_CLOAKED, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        return False
    return val.value != 0


def pid_of(hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return pid.value


_exe_cache: dict[int, tuple[float, str]] = {}


def exe_of_pid(pid: int) -> str:
    hit = _exe_cache.get(pid)
    if hit and time.time() - hit[0] < 30:
        return hit[1]
    name = ""
    try:
        import psutil
        name = psutil.Process(pid).name()
    except Exception:
        pass
    _exe_cache[pid] = (time.time(), name)
    return name


def window_title(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, n + 1)
    return buf.value


def window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256)
    return buf.value


def _make_win(hwnd: int) -> Win:
    pid = pid_of(hwnd)
    return Win(hwnd, window_title(hwnd), pid, exe_of_pid(pid), window_class(hwnd),
               bool(user32.IsIconic(wintypes.HWND(hwnd))), bool(user32.IsZoomed(wintypes.HWND(hwnd))))


def enum_windows(include_hidden: bool = False) -> list[Win]:
    """Top-level app windows in z-order (topmost first). By default only windows a
    user would see in Alt+Tab: visible, titled, not cloaked, not tool windows."""
    import win32gui

    hwnds: list[int] = []
    win32gui.EnumWindows(lambda h, _: hwnds.append(h) or True, None)
    out: list[Win] = []
    own_pid = os.getpid()
    for h in hwnds:
        try:
            if not include_hidden:
                if not user32.IsWindowVisible(h) or _is_cloaked(h):
                    continue
                ex = user32.GetWindowLongW(h, GWL_EXSTYLE)
                if ex & WS_EX_TOOLWINDOW or (ex & WS_EX_NOACTIVATE):
                    continue
                if user32.GetWindow(h, GW_OWNER):
                    continue
            title = window_title(h)
            if not title:
                continue
            cls = window_class(h)
            if cls in _SKIP_CLASSES:
                continue
            w = _make_win(h)
            if w.pid == own_pid and not include_hidden:
                continue
            out.append(w)
        except Exception:
            continue
    return out


def foreground() -> Win | None:
    h = user32.GetForegroundWindow()
    if not h:
        return None
    try:
        return _make_win(h)
    except Exception:
        return None


KEYEVENTF_KEYUP = 0x0002
VK_MENU = 0x12
SW_RESTORE = 9
SW_SHOW = 5


def force_foreground(hwnd: int, timeout: float = 1.0) -> bool:
    """Bring a window to the front despite Windows' foreground lock.

    Order of attempts: plain SetForegroundWindow -> ALT key tap (grants the
    calling thread foreground rights) -> AttachThreadInput to the current
    foreground thread. Returns True when the window is actually foreground.
    """
    h = wintypes.HWND(hwnd)
    if not user32.IsWindow(h):
        return False
    if user32.IsIconic(h):
        user32.ShowWindow(h, SW_RESTORE)
    elif not user32.IsWindowVisible(h):
        user32.ShowWindow(h, SW_SHOW)

    def ok() -> bool:
        return user32.GetForegroundWindow() == hwnd

    if user32.SetForegroundWindow(h) and ok():
        return True
    # ALT trick: a synthetic keypress makes us the "last input" process.
    user32.keybd_event(VK_MENU, 0, 0, 0)
    user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    if user32.SetForegroundWindow(h) and ok():
        return True
    fg = user32.GetForegroundWindow()
    fg_thread = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    me = kernel32.GetCurrentThreadId()
    target_thread = user32.GetWindowThreadProcessId(h, None)
    attached = []
    try:
        for t in {fg_thread, target_thread}:
            if t and t != me and user32.AttachThreadInput(me, t, True):
                attached.append(t)
        user32.BringWindowToTop(h)
        user32.ShowWindow(h, SW_RESTORE if user32.IsIconic(h) else SW_SHOW)
        user32.SetForegroundWindow(h)
        user32.SetFocus(h)
    finally:
        for t in attached:
            user32.AttachThreadInput(me, t, False)
    end = time.time() + timeout
    while time.time() < end:
        if ok():
            return True
        time.sleep(0.03)
    return ok()


def frame_offsets(hwnd: int) -> tuple[int, int, int, int]:
    """Invisible-border offsets (left, top, right, bottom) between GetWindowRect
    and the visible DWM frame, so snapped windows line up exactly."""
    import win32gui
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    rect = wintypes.RECT()
    try:
        dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), DWMWA_EXTENDED_FRAME_BOUNDS,
                                     ctypes.byref(rect), ctypes.sizeof(rect))
    except Exception:
        return (0, 0, 0, 0)
    return (rect.left - l, rect.top - t, r - rect.right, b - rect.bottom)


# --------------------------------------------------------------------------- process names
@lru_cache(maxsize=512)
def friendly_exe_name(exe_path_or_name: str) -> str:
    """FileDescription from the exe's version info ("Google Chrome"), or the stem."""
    stem = os.path.splitext(os.path.basename(exe_path_or_name))[0]
    path = exe_path_or_name
    try:
        if not os.path.isabs(path):
            return stem
        import win32api
        langs = win32api.GetFileVersionInfo(path, r"\VarFileInfo\Translation")
        if langs:
            lang, cp = langs[0]
            desc = win32api.GetFileVersionInfo(path, rf"\StringFileInfo\{lang:04x}{cp:04x}\FileDescription")
            if desc and desc.strip():
                return desc.strip()
    except Exception:
        pass
    return stem


def exe_path_of_pid(pid: int) -> str:
    try:
        import psutil
        return psutil.Process(pid).exe()
    except Exception:
        return ""


# --------------------------------------------------------------------------- clipboard
CF_UNICODETEXT = 13
_clip_lock = threading.RLock()


def _open_clipboard(retries: int = 20) -> None:
    import win32clipboard
    last = None
    for _ in range(retries):
        try:
            win32clipboard.OpenClipboard(0)
            return
        except Exception as e:  # another app holds it
            last = e
            time.sleep(0.025)
    raise RuntimeError(f"clipboard busy: {last}")


# GDI-handle formats can't be round-tripped as bytes; Windows re-synthesizes them.
_SKIP_FORMATS = {2, 3, 9, 14, 0x0082, 0x008E}   # BITMAP, METAFILEPICT, PALETTE, ENHMETAFILE, DSPBITMAP, DSPENHMETAFILE
_MAX_SNAPSHOT = 64 * 1024 * 1024


def clipboard_snapshot() -> list[tuple[int, bytes | str]]:
    """Copy every byte-representable clipboard format so it can be restored."""
    import win32clipboard
    with _clip_lock:
        _open_clipboard()
        try:
            out, total, fmt = [], 0, 0
            while True:
                fmt = win32clipboard.EnumClipboardFormats(fmt)
                if not fmt:
                    break
                if fmt in _SKIP_FORMATS:
                    continue
                try:
                    data = win32clipboard.GetClipboardData(fmt)
                except Exception:
                    continue
                if isinstance(data, (bytes, str)):
                    total += len(data)
                    if total > _MAX_SNAPSHOT:
                        break
                    out.append((fmt, data))
            return out
        finally:
            win32clipboard.CloseClipboard()


def clipboard_restore(snapshot: list[tuple[int, bytes | str]]) -> None:
    import win32clipboard
    with _clip_lock:
        _open_clipboard()
        try:
            win32clipboard.EmptyClipboard()
            for fmt, data in snapshot:
                try:
                    win32clipboard.SetClipboardData(fmt, data)
                except Exception:
                    pass
        finally:
            win32clipboard.CloseClipboard()


def set_clipboard_text(text: str, exclude_from_history: bool = False) -> None:
    import win32clipboard
    with _clip_lock:
        _open_clipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(CF_UNICODETEXT, text)
            if exclude_from_history:
                # Keeps transient pastes out of Win+V history / cloud clipboard.
                for name in ("ExcludeClipboardContentFromMonitorProcessing",):
                    try:
                        fmt = win32clipboard.RegisterClipboardFormat(name)
                        win32clipboard.SetClipboardData(fmt, b"\x00\x00\x00\x00")
                    except Exception:
                        pass
        finally:
            win32clipboard.CloseClipboard()


CF_DIB = 8


def image_clipboard_payload(path) -> tuple[bytes, bytes]:
    """(CF_DIB bytes, PNG bytes) for an image file. CF_DIB = BMP without its 14-byte file
    header (24-bit, alpha flattened on white); 'PNG' keeps transparency (Chromium prefers it)."""
    import io
    from PIL import Image
    with Image.open(path) as im:
        im.load()
        png = io.BytesIO()
        im.save(png, "PNG")
        rgb = im.convert("RGBA")
        flat = Image.new("RGB", rgb.size, (255, 255, 255))
        flat.paste(rgb, mask=rgb.split()[3])
        bmp = io.BytesIO()
        flat.save(bmp, "BMP")
    return bmp.getvalue()[14:], png.getvalue()


def set_clipboard_image(path, exclude_from_history: bool = True) -> None:
    """Replace the clipboard with an image (CF_DIB + registered 'PNG'). Callers snapshot/restore."""
    import win32clipboard
    dib, png = image_clipboard_payload(path)
    with _clip_lock:
        _open_clipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(CF_DIB, dib)
            try:
                win32clipboard.SetClipboardData(win32clipboard.RegisterClipboardFormat("PNG"), png)
            except Exception:
                pass
            if exclude_from_history:
                try:
                    fmt = win32clipboard.RegisterClipboardFormat("ExcludeClipboardContentFromMonitorProcessing")
                    win32clipboard.SetClipboardData(fmt, b"\x00\x00\x00\x00")
                except Exception:
                    pass
        finally:
            win32clipboard.CloseClipboard()


class clipboard_image:
    """Context manager: snapshot the user's clipboard, put `path` on it as an image, and
    ALWAYS restore the previous contents on exit (success or failure)."""

    def __init__(self, path):
        self.path = path
        self.snap = None

    def __enter__(self):
        _clip_lock.acquire()
        try:
            try:
                self.snap = clipboard_snapshot()
            except Exception:
                self.snap = None
            set_clipboard_image(self.path)
        except BaseException:
            self._restore()
            _clip_lock.release()
            raise
        return self

    def _restore(self):
        if self.snap is not None:
            try:
                clipboard_restore(self.snap)
            except Exception:
                log.warning("could not restore clipboard", exc_info=True)
        else:                                   # nothing restorable: at least don't leave our image
            try:
                import win32clipboard
                _open_clipboard()
                try:
                    win32clipboard.EmptyClipboard()
                finally:
                    win32clipboard.CloseClipboard()
            except Exception:
                pass

    def __exit__(self, *exc):
        try:
            self._restore()
        finally:
            _clip_lock.release()
        return False


def get_clipboard_text() -> str | None:
    import win32clipboard
    with _clip_lock:
        _open_clipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return win32clipboard.GetClipboardData(CF_UNICODETEXT)
            return None
        finally:
            win32clipboard.CloseClipboard()


def wait_modifiers_released(timeout: float = 1.5) -> None:
    """Don't inject keys while the user still holds the push-to-talk combo."""
    import keyboard
    end = time.time() + timeout
    while time.time() < end:
        try:
            if not any(keyboard.is_pressed(k) for k in ("ctrl", "shift", "alt", "windows")):
                return
        except Exception:
            return
        time.sleep(0.03)


def paste_text(text: str, settle: float = 0.35) -> None:
    """Put text on the clipboard, Ctrl+V it into the focused window and restore
    the user's previous clipboard afterwards."""
    import keyboard
    with _clip_lock:
        try:
            snap = clipboard_snapshot()
        except Exception:
            snap = None
        set_clipboard_text(text, exclude_from_history=True)
        try:
            wait_modifiers_released()
            keyboard.send("ctrl+v")
            time.sleep(settle)   # target app reads the clipboard asynchronously
        finally:
            if snap is not None:
                try:
                    clipboard_restore(snap)
                except Exception:
                    log.warning("could not restore clipboard", exc_info=True)
