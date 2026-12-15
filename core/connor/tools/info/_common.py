"""Shared helpers for the info tools (HTTP JSON, timezones, image sources, formatting).

Underscore-prefixed so `load_all()` skips it; tool modules import it explicitly.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from ... import __version__

log = logging.getLogger(__name__)


# Wikimedia's robot policy rejects (403) the action API for User-Agents without a URL/contact.
WIKIMEDIA_HEADERS = {"User-Agent": f"Connor/{__version__} (https://localhost/connor; personal desktop assistant, low volume) aiohttp"}


class FetchError(Exception):
    """Network / API failure with a short, user-presentable message."""


async def get_json(ctx, url: str, params: dict | None = None, headers: dict | None = None,
                   timeout: float = 10.0, allow_404: bool = False) -> Any:
    """GET + JSON decode through the shared session. Raises FetchError on any failure.
    With allow_404=True a 404 returns None instead of raising."""
    http = ctx.http
    if http is None:
        raise FetchError("HTTP session not ready")
    try:
        async with http.get(url, params=params, headers=headers,
                            timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            if r.status == 404 and allow_404:
                return None
            if r.status == 429:
                raise FetchError("rate limited by the API, try again in a minute")
            if r.status >= 400:
                body = ""
                try:
                    body = (await r.text())[:160]
                except Exception:
                    pass
                raise FetchError(f"HTTP {r.status}" + (f": {body}" if body else ""))
            try:
                return await r.json(content_type=None)
            except (json.JSONDecodeError, ValueError, aiohttp.ContentTypeError) as e:
                raise FetchError(f"bad JSON from API ({e})") from e
    except FetchError:
        raise
    except asyncio.TimeoutError as e:
        raise FetchError("request timed out") from e
    except aiohttp.ClientError as e:
        raise FetchError(f"network error: {type(e).__name__}: {e}") from e


# --------------------------------------------------------------------------- time
def local_tz(ctx_or_settings=None) -> tzinfo:
    """This PC's time zone (DST-aware). The argument is kept for the callers; there's no zone setting."""
    from dateutil import tz
    return tz.tzlocal()


def now_local(ctx_or_settings=None) -> datetime:
    return datetime.now(local_tz(ctx_or_settings))


def fmt_time(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def fmt_when(dt: datetime, now: datetime | None = None) -> str:
    """'7:30 AM', 'tomorrow 7:30 AM', 'Mon Nov 3 7:30 AM'."""
    now = now or datetime.now(dt.tzinfo)
    t = fmt_time(dt)
    days = (dt.date() - now.date()).days
    if days == 0:
        return t
    if days == 1:
        return f"tomorrow {t}"
    if days == -1:
        return f"yesterday {t}"
    if 1 < days < 7:
        return f"{dt.strftime('%A')} {t}"
    return f"{dt.strftime('%a %b')} {dt.day} {t}"


def fmt_duration(seconds: float) -> str:
    s = int(round(max(0, seconds)))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    if s or not parts:
        parts.append(f"{s}s")
    return " ".join(parts[:3])


def fmt_num(x: float, digits: int = 2) -> str:
    """Price-ish formatting: 64,210.12 / 0.000123."""
    if x is None:
        return "?"
    ax = abs(x)
    if ax >= 1000:
        return f"{x:,.{digits}f}"
    if ax >= 1:
        return f"{x:,.{digits}f}"
    if ax == 0:
        return "0"
    import math
    decimals = min(12, max(4, -int(math.floor(math.log10(ax))) + 3))
    return f"{x:.{decimals}f}"


def downsample(values: list[float], n: int = 48) -> list[float]:
    vals = [float(v) for v in values if v is not None]
    if len(vals) <= n:
        return vals
    step = (len(vals) - 1) / (n - 1)
    return [vals[round(i * step)] for i in range(n)]


# --------------------------------------------------------------------------- images
IMAGE_SOURCES = ["latest_capture", "desktop", "clipboard"]


class ImageSourceError(Exception):
    pass


def _grab_desktop():
    import mss
    from PIL import Image
    factory = getattr(mss, "MSS", None) or mss.mss
    with factory() as sct:
        mon = sct.monitors[0]          # virtual screen = all monitors
        shot = sct.grab(mon)
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def _grab_clipboard():
    from PIL import Image, ImageGrab
    data = ImageGrab.grabclipboard()
    if isinstance(data, Image.Image):
        return data
    if isinstance(data, list):           # list of file paths copied in Explorer
        for p in data:
            try:
                return Image.open(p)
            except Exception:
                continue
    return None


async def load_image(ctx, capture_id: str | None = None, source: str | None = None,
                     max_age_s: float = 600):
    """Resolve an image for OCR/QR/vision. Returns (PIL.Image, Capture | None).

    capture_id wins; else source; default = latest capture within max_age_s,
    falling back to a fresh desktop screenshot. Desktop/clipboard grabs are saved
    to the capture store so cards can show them."""
    from PIL import Image
    from ...capture.store import store

    if capture_id:
        cap = store.get(str(capture_id))
        if cap is None:
            if store.was_deleted(str(capture_id)):
                raise ImageSourceError("that capture was deleted")
            raise ImageSourceError(f"capture {capture_id} not found")
        return await ctx.run_sync(lambda: Image.open(cap.path).copy()), cap
    src = (source or "").strip().lower() or None
    if src not in (None, *IMAGE_SOURCES):
        raise ImageSourceError(f"unknown source {source!r}; use one of {IMAGE_SOURCES}")
    if src in (None, "latest_capture"):
        cap = store.latest(max_age_s=max_age_s)
        if cap is not None:
            return await ctx.run_sync(lambda: Image.open(cap.path).copy()), cap
        if src == "latest_capture":
            raise ImageSourceError(
                f"no capture in the last {int(max_age_s // 60)} minutes; try source='desktop' or 'clipboard'")
        src = "desktop"
    if src == "desktop":
        try:
            img = await ctx.run_sync(_grab_desktop)
        except Exception as e:
            raise ImageSourceError(f"desktop screenshot failed: {e}") from e
    else:
        img = await ctx.run_sync(_grab_clipboard)
        if img is None:
            raise ImageSourceError("the clipboard has no image")
    cap = await ctx.run_sync(store.save, img, src)
    return img, cap


def capture_url(ctx, cap) -> str | None:
    if cap is None:
        return None
    try:
        return ctx.file_url(cap.path)
    except Exception:
        return None


def age_str(ts: float) -> str:
    return fmt_duration(time.time() - ts) + " ago"
