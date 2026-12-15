"""Dev/debug: capture what the hidden bridge Discord (desktop "ConnorDiscord") is showing.

Read-only: finds the Discord window on that desktop and renders it with PrintWindow
(PW_RENDERFULLCONTENT) into data/shots/bridge.png. No input is sent.
"""
import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

import win32con
import win32gui
import win32service
import win32ui
from PIL import Image

OUT = Path(__file__).resolve().parents[1] / "data" / "shots" / "bridge.png"
DESKTOP = sys.argv[1] if len(sys.argv) > 1 else "ConnorDiscord"

hdesk = win32service.OpenDesktop(DESKTOP, 0, False, win32con.MAXIMUM_ALLOWED)
hwnds = []


def cb(h, _):
    t = win32gui.GetWindowText(h)
    if t and "Discord" in t and win32gui.IsWindowVisible(h):
        hwnds.append((h, t))
    return True


# pywin32's EnumDesktopWindows returns a list of hwnds
for h in hdesk.EnumDesktopWindows():
    h = int(h)
    try:
        t = win32gui.GetWindowText(h)
    except Exception:
        continue
    if t and "Discord" in t:
        hwnds.append((h, t))
if not hwnds:
    sys.exit(f"no Discord window on desktop {DESKTOP!r}")
h, title = max(hwnds, key=lambda x: (win32gui.GetWindowRect(x[0])[2] - win32gui.GetWindowRect(x[0])[0]))
l, t, r, b = win32gui.GetWindowRect(h)
w, ht = r - l, b - t
hdc = win32gui.GetWindowDC(h)
src = win32ui.CreateDCFromHandle(hdc)
mem = src.CreateCompatibleDC()
bmp = win32ui.CreateBitmap()
bmp.CreateCompatibleBitmap(src, w, ht)
mem.SelectObject(bmp)
ok = ctypes.windll.user32.PrintWindow(wintypes.HWND(h), wintypes.HDC(mem.GetSafeHdc()), 2)
info = bmp.GetInfo()
img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bmp.GetBitmapBits(True), "raw", "BGRX", 0, 1)
OUT.parent.mkdir(parents=True, exist_ok=True)
img.save(OUT)
win32gui.DeleteObject(bmp.GetHandle())
mem.DeleteDC()
src.DeleteDC()
win32gui.ReleaseDC(h, hdc)
print(f"title={title!r} size={w}x{ht} printwindow={ok} -> {OUT}")
