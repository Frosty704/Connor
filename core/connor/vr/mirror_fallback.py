"""Fallback eye-image source: the SteamVR "VR View" desktop window.

Used only when the D3D11 mirror texture path fails. Renders the window itself
with PrintWindow(PW_RENDERFULLCONTENT) (works while occluded) - it NEVER grabs a
screen region, so a desktop window covering the VR View can't end up in a photo.
The VR View is an approximation of the eye image (it may be cropped / show both
eyes), so UV crops from it are less exact. Only reads windows.
"""
from __future__ import annotations

import logging

import numpy as np

log = logging.getLogger(__name__)

TITLES = ("VR View", "SteamVR View", "Headset View")
PW_RENDERFULLCONTENT = 2


def find_vr_view_hwnd() -> int | None:
    import win32gui

    found: list[int] = []

    def cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd) or ""
        if any(title.startswith(t) for t in TITLES):
            found.append(hwnd)
        return True

    win32gui.EnumWindows(cb, None)
    return found[0] if found else None


def bgra_bitmap_to_rgba(bits: bytes, width: int, height: int) -> np.ndarray:
    """GDI 32bpp top-down BGRX bitmap bits -> RGBA uint8 (alpha forced 255)."""
    src = np.frombuffer(bits, np.uint8, count=width * height * 4).reshape(height, width, 4)
    out = np.empty_like(src)
    out[..., 0], out[..., 1], out[..., 2] = src[..., 2], src[..., 1], src[..., 0]
    out[..., 3] = 255
    return out


def left_half_if_stereo(img: np.ndarray, eye: int = 0) -> np.ndarray:
    """VR View may show both eyes side by side (aspect >= ~1.6)."""
    h, w = img.shape[:2]
    if h and w / h >= 1.6:
        half = w // 2
        return img[:, :half] if eye == 0 else img[:, half:]
    return img


def _printwindow(hwnd: int) -> np.ndarray | None:
    import win32gui
    import win32ui
    from ctypes import windll

    l, t, r, b = win32gui.GetClientRect(hwnd)
    w, h = r - l, b - t
    if w <= 0 or h <= 0:
        return None
    hwnd_dc = win32gui.GetWindowDC(hwnd)
    mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
    save_dc = mfc_dc.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    try:
        bmp.CreateCompatibleBitmap(mfc_dc, w, h)
        save_dc.SelectObject(bmp)
        ok = windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), PW_RENDERFULLCONTENT | 1)  # 1 = client only
        if not ok:
            return None
        info = bmp.GetInfo()
        bits = bmp.GetBitmapBits(True)
        img = bgra_bitmap_to_rgba(bits, info["bmWidth"], info["bmHeight"])
        if int(img[..., :3].max()) == 0:      # all black -> DWM didn't give us content
            return None
        return img
    finally:
        win32gui.DeleteObject(bmp.GetHandle())
        save_dc.DeleteDC()
        mfc_dc.DeleteDC()
        win32gui.ReleaseDC(hwnd, hwnd_dc)


def is_stale(a: np.ndarray, b: np.ndarray) -> bool:
    """Two grabs ~0.1 s apart that are byte-identical mean the window isn't updating
    (head tracking jitter always changes a live VR view)."""
    return a.shape == b.shape and np.array_equal(a, b)


def grab_vr_view(eye: int = 0, stale_check: bool = True) -> np.ndarray | None:
    """RGBA (H, W, 4) of the VR View window's OWN content, or None.

    Never takes a screen region: PrintWindow(PW_RENDERFULLCONTENT) renders the
    window itself, so other windows covering it don't end up in the photo. A
    blank, minimized or frozen window yields None (caller reports a clear error)."""
    import time

    try:
        import win32gui
        hwnd = find_vr_view_hwnd()
        if not hwnd:
            log.info("VR capture fallback: no 'VR View' window open")
            return None
        if win32gui.IsIconic(hwnd):
            log.info("VR capture fallback: the VR View window is minimized")
            return None
        img = _printwindow(hwnd)
        if img is None:
            log.info("VR capture fallback: PrintWindow returned a blank frame")
            return None
        if stale_check:
            time.sleep(0.1)
            img2 = _printwindow(hwnd)
            if img2 is None or is_stale(img, img2):
                log.info("VR capture fallback: VR View window content is not updating")
                return None
            img = img2
        return left_half_if_stereo(img, eye)
    except Exception:
        log.exception("VR View window capture failed")
        return None
