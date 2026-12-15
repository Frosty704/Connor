"""OS plumbing for the bridge: the hidden desktop, launching/killing the chosen
Discord build on it, window discovery and posted keyboard messages.

Hard rule: only ever acts on processes whose exe is the chosen build's,
%LOCALAPPDATA%\\<folder>\\app-*\\<exe>. The other builds never match.
"""
from __future__ import annotations

import ctypes
import logging
import os
import re
import subprocess
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

DESKTOP_NAME = "ConnorDiscord"
GENERIC_ALL = 0x10000000

WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x0100, 0x0101, 0x0102
VK_BACK, VK_RETURN, VK_ESCAPE, VK_END, VK_DELETE = 0x08, 0x0D, 0x1B, 0x23, 0x2E
_EXTENDED = {VK_END, VK_DELETE}

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
user32.SetThreadDesktop.restype = wintypes.BOOL
user32.EnumDesktopWindows.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.LPARAM]
user32.PostMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.MapVirtualKeyW.argtypes = [ctypes.c_uint, ctypes.c_uint]
user32.MapVirtualKeyW.restype = ctypes.c_uint
user32.IsWindow.argtypes = [wintypes.HWND]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetDlgItem.restype = wintypes.HWND
user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM,
                                       ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_size_t)]
user32.SendMessageTimeoutW.restype = wintypes.LPARAM
_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


# --------------------------------------------------------------------------- builds and paths
@dataclass(frozen=True)
class Build:
    id: str            # the value of settings.modules.discord.bridge_build
    label: str         # what the owner reads
    folder: str        # %LOCALAPPDATA%\<folder>\app-x.y.z\<exe>; its login is in %APPDATA%\<folder, lowercase>
    exe: str


BUILDS = {b.id: b for b in (Build("stable", "Discord Stable", "Discord", "Discord.exe"),
                            Build("ptb", "Discord PTB", "DiscordPTB", "DiscordPTB.exe"),
                            Build("canary", "Discord Canary", "DiscordCanary", "DiscordCanary.exe"))}
DEFAULT_BUILD = "stable"


def build_of(build_id: str | None) -> Build:
    return BUILDS.get(str(build_id or "").lower()) or BUILDS[DEFAULT_BUILD]


def build_root(build: str) -> Path:
    return Path(os.environ.get("LOCALAPPDATA", "")) / build_of(build).folder


def is_build_exe(path: str, build: str) -> bool:
    """Exactly this build's exe, by its last three path parts: the rest of the path can say anything
    (a Windows user name can contain "canary"), and no other build's folder or exe matches."""
    b = build_of(build)
    p = (path or "").replace("/", "\\").lower()
    return bool(re.search(rf"\\{re.escape(b.folder.lower())}\\app-[\d.]+\\{re.escape(b.exe.lower())}$", p))


def _ver(name: str) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in name.split("-", 1)[1].split("."))
    except Exception:
        return (0,)


def latest_app_exe(build: str, root: Path | None = None) -> Path | None:
    """The build's newest app-x.y.z\\<exe> (Squirrel keeps old ones)."""
    root = root or build_root(build)
    exe = build_of(build).exe
    try:
        apps = [d for d in root.iterdir() if d.is_dir() and d.name.startswith("app-") and (d / exe).is_file()]
    except OSError:
        return None
    if not apps:
        return None
    return max(apps, key=lambda d: _ver(d.name)) / exe


def installed_builds() -> list[dict]:
    """Every build: {id, label, installed, version}. Reads folders only."""
    out = []
    for b in BUILDS.values():
        exe = latest_app_exe(b.id)
        out.append({"id": b.id, "label": b.label, "installed": exe is not None,
                    "version": exe.parent.name if exe else ""})
    return out


# --------------------------------------------------------------------------- processes
def build_processes(build: str) -> list:
    import psutil
    name = build_of(build).exe.lower()
    out = []
    for p in psutil.process_iter(["exe", "name"]):
        try:
            if (p.info.get("name") or "").lower() == name and is_build_exe(p.info.get("exe") or "", build):
                out.append(p)
        except Exception:
            continue
    return out


def main_process(build: str):
    """The build's browser (non --type=) process, or None."""
    for p in build_processes(build):
        try:
            if not any(a.startswith("--type=") for a in p.cmdline()[1:]):
                return p
        except Exception:
            continue
    return None


def kill_build(build: str, timeout: float = 5.0) -> int:
    """Terminate every process of this build. Never touches another build, and the caller has
    checked this one isn't the user's own client (DiscordBridge._kill_client)."""
    import psutil
    procs = build_processes(build)
    for p in procs:
        try:
            p.kill()
        except Exception:
            pass
    psutil.wait_procs(procs, timeout=timeout)
    return len(procs)


# --------------------------------------------------------------------------- desktops
class HiddenDesktop:
    """A separate desktop in WinSta0. Windows on it are never shown and never
    receive the user's input; foreground/focus there doesn't affect the user."""

    def __init__(self, name: str = DESKTOP_NAME):
        self.name = name
        self.handle = None

    def open(self):
        import win32service
        if self.handle is None:
            try:
                self.handle = win32service.OpenDesktop(self.name, 0, False, GENERIC_ALL)
            except Exception:
                self.handle = win32service.CreateDesktop(self.name, 0, GENERIC_ALL, None)
        return self.handle

    def close(self) -> None:
        if self.handle is not None:
            try:
                self.handle.CloseDesktop()
            except Exception:
                pass
            self.handle = None

    def windows(self) -> list[int]:
        h = self.open()
        found: list[int] = []
        cb = _WNDENUMPROC(lambda hwnd, _: found.append(hwnd) or True)
        user32.EnumDesktopWindows(int(h), cb, 0)
        return found

    def attach_current_thread(self) -> bool:
        """Must be called on a fresh thread before it creates any window/COM."""
        return bool(user32.SetThreadDesktop(int(self.open())))


def launch(exe: Path, args: list[str], desktop: str | None) -> int:
    """CreateProcess with STARTUPINFO.lpDesktop (None = user's default desktop)."""
    import win32con
    import win32process
    si = win32process.STARTUPINFO()
    si.lpDesktop = f"WinSta0\\{desktop or 'Default'}"
    cmd = subprocess.list2cmdline([str(exe), *args])
    hp, ht, pid, _tid = win32process.CreateProcess(None, cmd, None, None, False,
                                                   win32con.CREATE_NEW_PROCESS_GROUP, None,
                                                   str(exe.parent), si)
    hp.Close()
    ht.Close()
    return pid


# --------------------------------------------------------------------------- windows
def window_info(hwnd: int) -> tuple[str, str, int, str]:
    """(title, class, pid, exe path)"""
    import psutil
    import win32gui
    import win32process
    try:
        title, cls = win32gui.GetWindowText(hwnd), win32gui.GetClassName(hwnd)
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        exe = psutil.Process(pid).exe()
    except Exception:
        return "", "", 0, ""
    return title, cls, pid, exe


_MAIN_TITLE = re.compile(r"(?:^| - )Discord(?: PTB| Canary)?$")


def find_main_window(hwnds: list[int], build: str) -> int | None:
    import win32gui
    best = None
    for h in hwnds:
        title, cls, _pid, exe = window_info(h)
        if cls != "Chrome_WidgetWin_1" or not is_build_exe(exe, build):
            continue
        if not win32gui.IsWindowVisible(h) or "updater" in title.lower():
            continue
        if _MAIN_TITLE.search(title):
            return h
        best = best or (h if title else None)
    return best


def has_window(hwnds: list[int], build: str) -> bool:
    """Any window of this build among `hwnds`, shown or not: a client closed to the tray keeps one."""
    for h in hwnds:
        _title, cls, _pid, exe = window_info(h)
        if cls == "Chrome_WidgetWin_1" and is_build_exe(exe, build):
            return True
    return False


def top_level_windows() -> list[int]:
    import win32gui
    out: list[int] = []
    win32gui.EnumWindows(lambda h, _: out.append(h) or True, None)
    return out


def default_desktop_windows() -> list[int]:
    """The windows on the user's desktop, from any thread, the worker on the hidden desktop too
    (EnumWindows only lists the calling thread's desktop). Read-only."""
    import win32service
    DESKTOP_READOBJECTS, DESKTOP_ENUMERATE = 0x0001, 0x0040
    h = win32service.OpenDesktop("Default", 0, False, DESKTOP_READOBJECTS | DESKTOP_ENUMERATE)
    try:
        found: list[int] = []
        cb = _WNDENUMPROC(lambda hwnd, _: found.append(hwnd) or True)
        user32.EnumDesktopWindows(int(h), cb, 0)
        return found
    finally:
        h.CloseDesktop()


def is_window(hwnd: int) -> bool:
    return bool(hwnd) and bool(user32.IsWindow(hwnd))


def foreground() -> int:
    return user32.GetForegroundWindow() or 0


# --------------------------------------------------------------------------- input
def post_char(hwnd: int, ch: str) -> None:
    """One WM_CHAR per UTF-16 code unit (Chromium joins surrogate pairs)."""
    data = (ch or "").encode("utf-16-le")
    for i in range(0, len(data), 2):
        user32.PostMessageW(hwnd, WM_CHAR, int.from_bytes(data[i:i + 2], "little"), 1)


def post_key(hwnd: int, vk: int) -> None:
    sc = user32.MapVirtualKeyW(vk, 0)
    ext = (1 << 24) if vk in _EXTENDED else 0
    user32.PostMessageW(hwnd, WM_KEYDOWN, vk, 1 | (sc << 16) | ext)
    user32.PostMessageW(hwnd, WM_KEYUP, vk, 1 | (sc << 16) | ext | (3 << 30))


def activate_hidden(hwnd: int) -> None:
    """Make `hwnd` the active window *of the bridge desktop*. Must be called from
    a thread attached to that desktop; windows on a non-input desktop can never
    become the user's foreground, so this can't steal focus."""
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow(hwnd)


def post_click(hwnd: int, sx: int, sy: int) -> None:
    """Posted left click at screen point (sx, sy); the real cursor never moves."""
    import win32gui
    cx, cy = win32gui.ScreenToClient(hwnd, (int(sx), int(sy)))
    lp = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
    user32.PostMessageW(hwnd, 0x0201, 0x0001, lp)    # WM_LBUTTONDOWN, MK_LBUTTON
    time.sleep(0.04)
    user32.PostMessageW(hwnd, 0x0202, 0, lp)         # WM_LBUTTONUP


def post_right_click(hwnd: int, sx: int, sy: int) -> None:
    """Posted right click at screen point (sx, sy); opens Discord's message menu (verified live
    on the hidden desktop). The move comes first so the page knows what is under the point."""
    import win32gui
    cx, cy = win32gui.ScreenToClient(hwnd, (int(sx), int(sy)))
    lp = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
    user32.PostMessageW(hwnd, 0x0200, 0, lp)         # WM_MOUSEMOVE
    time.sleep(0.1)
    user32.PostMessageW(hwnd, 0x0204, 0x0002, lp)    # WM_RBUTTONDOWN, MK_RBUTTON
    time.sleep(0.05)
    user32.PostMessageW(hwnd, 0x0205, 0, lp)         # WM_RBUTTONUP


VK_CONTROL, VK_LCONTROL = 0x11, 0xA2
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


def post_ctrl_combo(hwnd: int, vk: int, hold_s: float = 0.35) -> bool:
    """Posted Ctrl+<vk> (e.g. Ctrl+V) to a window on the bridge desktop. Posted key messages
    don't update the key-state table, so Chromium would see the 'V' without Ctrl; attaching
    our input queue to the window's thread and setting Ctrl down in the shared state (for
    `hold_s` while it processes the posted keys) fixes that. Must run on a thread attached to
    the same desktop (the bridge worker). Restores the previous key state."""
    tid = user32.GetWindowThreadProcessId(hwnd, None)
    me = _kernel32.GetCurrentThreadId()
    if not tid:
        return False
    attached = bool(user32.AttachThreadInput(me, tid, True))
    old = (ctypes.c_ubyte * 256)()
    try:
        user32.GetKeyboardState(old)
        st = (ctypes.c_ubyte * 256)(*old)
        st[VK_CONTROL] = st[VK_LCONTROL] = 0x80
        user32.SetKeyboardState(st)
        sc_ctrl = user32.MapVirtualKeyW(VK_CONTROL, 0)
        sc = user32.MapVirtualKeyW(vk, 0)
        user32.PostMessageW(hwnd, WM_KEYDOWN, VK_CONTROL, 1 | (sc_ctrl << 16))
        user32.PostMessageW(hwnd, WM_KEYDOWN, vk, 1 | (sc << 16))
        user32.PostMessageW(hwnd, WM_KEYUP, vk, 1 | (sc << 16) | (3 << 30))
        time.sleep(hold_s)
        user32.PostMessageW(hwnd, WM_KEYUP, VK_CONTROL, 1 | (sc_ctrl << 16) | (3 << 30))
        return True
    finally:
        try:
            user32.SetKeyboardState(old)
        finally:
            if attached:
                user32.AttachThreadInput(me, tid, False)


def find_file_dialog(hwnds: list[int], pid: int | None = None) -> int | None:
    """A common file dialog (#32770 with the filename combo, id 1148) among `hwnds`
    (optionally owned by `pid`)."""
    import win32gui
    import win32process
    for h in hwnds:
        try:
            if win32gui.GetClassName(h) != "#32770" or not win32gui.IsWindowVisible(h):
                continue
            if pid is not None and win32process.GetWindowThreadProcessId(h)[1] != pid:
                continue
            if user32.GetDlgItem(h, 1148):
                return h
        except Exception:
            continue
    return None


def submit_file_dialog(dlg: int, path: str, timeout_ms: int = 3000) -> bool:
    """Type `path` into the dialog's filename box (WM_SETTEXT, marshalled cross-process)
    and press Open (WM_COMMAND IDOK). No input, no focus change."""
    import win32con
    import win32gui
    combo = user32.GetDlgItem(dlg, 1148)
    if not combo:
        return False
    edit = combo if win32gui.GetClassName(combo) == "Edit" else 0
    if not edit:
        inner = win32gui.FindWindowEx(combo, 0, "ComboBox", None) or combo
        edit = win32gui.FindWindowEx(inner, 0, "Edit", None)
    if not edit:
        return False
    buf = ctypes.create_unicode_buffer(str(path))
    res = ctypes.c_size_t()
    user32.SendMessageTimeoutW(edit, win32con.WM_SETTEXT, 0, ctypes.cast(buf, ctypes.c_void_p).value or 0,
                               win32con.SMTO_ABORTIFHUNG, timeout_ms, ctypes.byref(res))
    ok_btn = user32.GetDlgItem(dlg, 1)
    user32.PostMessageW(dlg, win32con.WM_COMMAND, 1, ok_btn or 0)     # IDOK, BN_CLICKED
    return True


def window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    import win32gui
    try:
        return tuple(win32gui.GetWindowRect(hwnd))
    except Exception:
        return None


def force_repaint(hwnd: int, settle: float = 0.25) -> None:
    """Ask the window to repaint now (PrintWindow on a non-input desktop can otherwise return
    a stale frame - seen live: title showed the DM, the capture showed Friends)."""
    RDW_INVALIDATE, RDW_UPDATENOW, RDW_ALLCHILDREN, RDW_FRAME = 0x1, 0x100, 0x80, 0x400
    try:
        user32.RedrawWindow(wintypes.HWND(hwnd), None, None,
                            RDW_INVALIDATE | RDW_UPDATENOW | RDW_ALLCHILDREN | RDW_FRAME)
    except Exception:
        pass
    time.sleep(settle)


def nudge_size(hwnd: int, settle: float = 0.35) -> None:
    """Resize by 1 px and back (no move/activate/z-order change): makes Chromium produce a new
    frame when a repaint request alone didn't. Only for windows on the bridge desktop."""
    import win32con
    import win32gui
    r = window_rect(hwnd)
    if not r:
        return
    w, h = r[2] - r[0], r[3] - r[1]
    flags = win32con.SWP_NOMOVE | win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE
    try:
        win32gui.SetWindowPos(hwnd, 0, 0, 0, w + 1, h, flags)
        time.sleep(0.12)
        win32gui.SetWindowPos(hwnd, 0, 0, 0, w, h, flags)
    except Exception:
        pass
    time.sleep(settle)


def capture_image(hwnd: int):
    """Read-only PrintWindow (PW_RENDERFULLCONTENT) of `hwnd` -> PIL RGB image (window
    coordinates; origin = window_rect top-left) or None. Any thread, any desktop."""
    import win32gui
    import win32ui
    from PIL import Image
    r = window_rect(hwnd)
    if not r:
        return None
    w, h = r[2] - r[0], r[3] - r[1]
    if w <= 0 or h <= 0:
        return None
    hdc = win32gui.GetWindowDC(hwnd)
    src = mem = bmp = None
    try:
        src = win32ui.CreateDCFromHandle(hdc)
        mem = src.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(src, w, h)
        mem.SelectObject(bmp)
        ok = ctypes.windll.user32.PrintWindow(wintypes.HWND(hwnd), wintypes.HDC(mem.GetSafeHdc()), 2)
        if not ok:
            return None
        info = bmp.GetInfo()
        return Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bmp.GetBitmapBits(True),
                                "raw", "BGRX", 0, 1).copy()
    except Exception as e:
        log.debug("capture_image failed: %s", e)
        return None
    finally:
        if bmp is not None:
            try:
                win32gui.DeleteObject(bmp.GetHandle())
            except Exception:
                pass
        for dc in (mem, src):
            if dc is not None:
                try:
                    dc.DeleteDC()
                except Exception:
                    pass
        win32gui.ReleaseDC(hwnd, hdc)


def capture_window(hwnd: int, out) -> bool:
    """Read-only: render `hwnd` (any desktop, e.g. the hidden bridge one) with PrintWindow
    (PW_RENDERFULLCONTENT) into a PNG at `out`. No input, no focus change. Any thread."""
    import win32gui
    import win32ui
    from PIL import Image
    try:
        l, t, r, b = win32gui.GetWindowRect(hwnd)
    except Exception:
        return False
    w, h = r - l, b - t
    if w <= 0 or h <= 0:
        return False
    hdc = win32gui.GetWindowDC(hwnd)
    src = mem = bmp = None
    try:
        src = win32ui.CreateDCFromHandle(hdc)
        mem = src.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(src, w, h)
        mem.SelectObject(bmp)
        ok = ctypes.windll.user32.PrintWindow(wintypes.HWND(hwnd), wintypes.HDC(mem.GetSafeHdc()), 2)
        info = bmp.GetInfo()
        img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bmp.GetBitmapBits(True),
                               "raw", "BGRX", 0, 1)
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        img.save(out)
        return bool(ok)
    except Exception as e:
        log.debug("capture_window failed: %s", e)
        return False
    finally:
        if bmp is not None:
            try:
                win32gui.DeleteObject(bmp.GetHandle())
            except Exception:
                pass
        for dc in (mem, src):
            if dc is not None:
                try:
                    dc.DeleteDC()
                except Exception:
                    pass
        win32gui.ReleaseDC(hwnd, hdc)


def post_wheel(hwnd: int, sx: int, sy: int, delta: int) -> None:
    """Posted WM_MOUSEWHEEL at screen point (sx, sy); negative delta = scroll down.
    Returns at once (unlike UIA SetScrollPercent on Discord's GIF grid: ~2 s per call live)."""
    d = max(-32768, min(32767, int(delta))) & 0xFFFF
    lp = ((int(sy) & 0xFFFF) << 16) | (int(sx) & 0xFFFF)
    user32.PostMessageW(hwnd, 0x020A, d << 16, lp)          # WM_MOUSEWHEEL, no buttons held


def sleep(s: float) -> None:
    time.sleep(s)
