"""Answer pop-ups: render hub `card` events as small PIL images for a VR overlay.

Rendering in Python keeps this independent of the Electron panel and makes each
pop-up exactly one texture upload. Retro dark-green style, same palette as toasts.
Pure functions (images are passed in already downloaded), unit-tested.

The core's own card kinds are drawn here. Module card kinds come from the card registry
(connor/cards.py): a module's `CardKind.popup(canvas, data, images) -> title` draws on a
`Canvas` (text/gap/image helpers below; colours ACCENT, TEXT, DIM, UP, DOWN), and
`popup_images(data)` lists the image URLs it wants fetched first. Kinds without a pop-up
renderer never pop up. Which cards pop up is decided in connor/cards.py (`eligible`,
`popup_seconds`), shared with the desktop overlay.
"""
from __future__ import annotations

import math
import time
from typing import Any

from PIL import Image, ImageDraw

from ..cards import POPUP_ALWAYS as ALWAYS, POPUP_IF_SHORT as IF_SHORT  # noqa: F401
from ..cards import eligible, popup_kind as _module_kind, popup_seconds as seconds_for  # noqa: F401
from .. import theme as _theme
from .render import _wrap, bevel, font

WIDTH = 720
PAD = 22


def _use_palette(p: dict) -> None:
    """The colors of settings.ui.theme. A change draws nothing: the next pop-up has them."""
    global ACCENT, BG, TEXT, DIM, UP, DOWN, VERDICT
    ACCENT, BG, TEXT, DIM, UP, DOWN = p["ACCENT"], p["BG"], p["TEXT"], p["DIM"], p["UP"], p["DOWN"]
    VERDICT = {"true": UP, "false": DOWN, "mixed": p["WARN"], "unverified": DIM}


_theme.subscribe(_use_palette)


def image_urls(kind: str, data: dict) -> list[str]:
    """Images the pop-up wants (fetched by the caller)."""
    if kind == "images":
        return [str(im.get("thumb") or im.get("url")) for im in (data.get("images") or [])[:3]
                if im.get("thumb") or im.get("url")]
    key = {"qr": "image_url", "capture": "url", "ocr": "image_url"}.get(kind)
    if key and data.get(key):
        return [str(data[key])]
    spec = _module_kind(kind)
    if spec is not None and spec.popup_images is not None:
        try:
            return [str(u) for u in spec.popup_images(data or {}) if u]
        except Exception:
            return []
    return []


# --------------------------------------------------------------------------- drawing helpers
class _Canvas:
    def __init__(self) -> None:
        self.ops: list = []
        self.y = PAD

    def text(self, s: str, size: int = 26, color=None, bold: bool = False, max_lines: int = 3, indent: int = 0):
        color = TEXT if color is None else color
        f = font(size, bold=bold)
        for ln in _wrap(str(s or ""), f, WIDTH - 2 * PAD - indent, max_lines):
            self.ops.append(("t", (PAD + indent, self.y), ln, f, color))
            self.y += int(size * 1.25)

    def gap(self, n: int = 10):
        self.y += n

    def image(self, img: Image.Image | None, max_w: int, max_h: int, x: int | None = None, advance: bool = True):
        if img is None:
            return 0, 0
        im = img.convert("RGBA")
        im.thumbnail((max_w, max_h))
        self.ops.append(("i", (PAD if x is None else x, self.y), im))
        if advance:
            self.y += im.height + 8
        return im.width, im.height

    def render(self, title: str, label: str) -> Image.Image:
        h = self.y + PAD
        img = Image.new("RGBA", (WIDTH, h), BG)
        d = ImageDraw.Draw(img)
        bevel(d, (0, 0, WIDTH - 1, h - 1))
        for op in self.ops:
            if op[0] == "t":
                _, xy, s, f, c = op
                d.text(xy, s, font=f, fill=c)
            else:
                _, xy, im = op
                img.paste(im, xy, im)
        lf = font(18)
        d.text((WIDTH - PAD, 10), label.upper(), font=lf, fill=DIM, anchor="ra")
        return img


Canvas = _Canvas          # public name for module pop-up renderers


def _num(v) -> float | None:
    try:
        f = float(v)
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


def _sparkline(c: _Canvas, values: list, color) -> None:
    vals = [v for v in (_num(x) for x in values or []) if v is not None]
    if len(vals) < 2:
        return
    w, h = WIDTH - 2 * PAD, 70
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) or 1.0
    pts = [(PAD + i * w / (len(vals) - 1), c.y + h - (v - lo) / rng * h) for i, v in enumerate(vals)]
    c.ops.append(("i", (0, 0), _line_img(pts, color, c.y + h + 2)))
    c.y += h + 10


def _line_img(pts, color, height) -> Image.Image:
    im = Image.new("RGBA", (WIDTH, int(height) + 2), (0, 0, 0, 0))
    ImageDraw.Draw(im).line(pts, fill=color, width=3)
    return im


def _clock(ts: float) -> str:
    """A moment as a pop-up says it."""
    return time.strftime("%a %H:%M:%S", time.localtime(ts if ts < 1e12 else ts / 1000))


def _exact(seconds: float) -> str:
    """An elapsed time to the tenth, as the cards write it when it isn't moving: 04:12.3, 1:04:12.3."""
    tenths = int(round(max(0.0, seconds) * 10))
    s, t = divmod(tenths, 10)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}.{t}" if h else f"{m:02d}:{s:02d}.{t}"


# public helpers for module pop-up renderers
num = _num                  # float or None (NaN / junk -> None)
sparkline = _sparkline      # sparkline(canvas, values, color): a 70 px line chart across the card


# --------------------------------------------------------------------------- card kinds
def render_card(kind: str, data: dict, images: dict[str, Any] | None = None) -> Image.Image:
    images = images or {}
    get = lambda u: images.get(str(u)) if u else None  # noqa: E731
    c = _Canvas()
    title = ""
    d = data or {}
    spec = _module_kind(kind)
    if spec is not None:
        title = str(spec.popup(c, d, images) or spec.label or kind)
        return c.render(title, spec.label or kind)
    if kind == "weather":
        now = d.get("now") or {}
        unit = "°C" if d.get("units") == "metric" else "°F" if d.get("units") == "imperial" else "°"
        title = str(d.get("location") or "Weather")
        c.text(title, 30, ACCENT, bold=True, max_lines=1)
        t = _num(now.get("temp"))
        c.text(f"{round(t)}{unit}" if t is not None else "-", 54, TEXT, bold=True, max_lines=1)
        c.text(str(now.get("desc") or ""), 26, TEXT, max_lines=1)
        extra = [f"wind {now['wind']}" if now.get("wind") not in (None, "") else "",
                 f"humidity {now['humidity']}%" if now.get("humidity") not in (None, "") else ""]
        if any(extra):
            c.text("  ".join(e for e in extra if e), 22, DIM, max_lines=1)
        for day in (d.get("days") or [])[:4]:
            hi, lo = _num(day.get("hi")), _num(day.get("lo"))
            c.text(f"{str(day.get('date') or '')[:10]:<11} {round(hi) if hi is not None else '-'}/"
                   f"{round(lo) if lo is not None else '-'}{unit}  {day.get('desc') or ''}", 22, TEXT, max_lines=1)
    elif kind == "images":
        title = f"Images: {d.get('query')}" if d.get("query") else "Images"
        c.text(title, 28, ACCENT, bold=True, max_lines=1)
        ims = [get(u) for u in image_urls(kind, d)]
        ims = [i for i in ims if i is not None]
        if ims:
            n = len(ims)
            cell = (WIDTH - 2 * PAD - (n - 1) * 10) // n
            x = PAD
            hmax = 0
            for im in ims:
                w, h = c.image(im, cell, 300, x=x, advance=False)
                x += cell + 10
                hmax = max(hmax, h)
            c.y += hmax + 8
        else:
            c.text(f"{len(d.get('images') or [])} images (open the panel to see them)", 24, DIM)
    elif kind == "fact_check":
        v = str(d.get("verdict") or "unverified").lower()
        title = "Fact check"
        c.text(v.upper(), 40, VERDICT.get(v, DIM), bold=True, max_lines=1)
        c.text(f"“{d.get('claim') or ''}”", 24, DIM, max_lines=3)
        c.gap(4)
        c.text(str(d.get("summary") or ""), 24, TEXT, max_lines=6)
    elif kind == "translation":
        title = f"{str(d.get('source_lang') or '').upper()} → {str(d.get('target_lang') or '').upper()}"
        c.text(title, 24, DIM, max_lines=1)
        c.text(str(d.get("original") or ""), 24, TEXT, max_lines=3)
        c.gap(6)
        c.text(str(d.get("translated") or ""), 36, ACCENT, bold=True, max_lines=4)
        if d.get("romanized"):
            c.text(str(d["romanized"]), 22, DIM, max_lines=2)
    elif kind in ("qr", "capture", "ocr"):
        title = {"qr": "QR code", "capture": "Capture", "ocr": "Text"}[kind]
        c.text(title, 28, ACCENT, bold=True, max_lines=1)
        url = d.get("image_url") if kind != "capture" else d.get("url")
        shot = get(url)
        c.image(shot, WIDTH - 2 * PAD, 380)
        if shot is None and kind == "capture":      # a capture's picture is a file of ours: not loading means it was deleted
            c.text("Image deleted", 28, DIM, max_lines=1)
        txt = d.get("text") or d.get("prompt") or ""
        if txt:
            c.text(str(txt), 24, TEXT, max_lines=4)
    elif kind == "timer":
        title = str(d.get("label") or d.get("kind") or "Timer")
        c.text(str(d.get("kind") or "timer").capitalize(), 22, DIM, max_lines=1)
        c.text(title, 36, ACCENT, bold=True, max_lines=2)
        due, ended, status = _num(d.get("due_ts")), _num(d.get("ended_ts")), d.get("status")
        if status == "cancelled":
            c.text("CANCELLED", 40, DOWN, bold=True, max_lines=1)
            if ended is not None:
                c.text(_clock(ended), 26, DIM)
        elif status == "done":
            c.text("DONE", 40, UP, bold=True, max_lines=1)
            if ended is not None:
                c.text(_clock(ended), 26, DIM)
        elif due is not None:
            c.text("due " + _clock(due), 26, TEXT)
    elif kind == "stopwatch":
        title = str(d.get("label") or "Stopwatch")
        c.text("Stopwatch", 22, DIM, max_lines=1)
        c.text(title, 36, ACCENT, bold=True, max_lines=2)
        status, banked, run = d.get("status"), _num(d.get("banked_s")) or 0.0, _num(d.get("run_ts"))
        if status == "running":                     # one picture, so it says when, not how long
            c.text("started " + _clock(run - banked) if run is not None else "running", 26, TEXT, max_lines=1)
        elif status == "reset":
            c.text("RESET", 40, DOWN, bold=True, max_lines=1)
            c.text("reached " + _exact(banked), 26, DIM, max_lines=1)
        else:
            c.text(_exact(banked), 40, TEXT, bold=True, max_lines=1)
            c.text("paused", 26, DIM, max_lines=1)
        laps = [v for v in (_num(x) for x in d.get("laps") or []) if v is not None]
        for i in range(len(laps) - 1, max(-1, len(laps) - 4), -1):
            c.text(f"Lap {i + 1}   {_exact(laps[i] - (laps[i - 1] if i else 0.0))}", 22, DIM, max_lines=1)
    elif kind == "system":
        title = "System"
        c.text(title, 28, ACCENT, bold=True, max_lines=1)
        g = d.get("gpu") or {}
        rows = [f"CPU {d.get('cpu_pct', '-')}%   RAM {d.get('ram_pct', '-')}%"]
        if g:
            rows.append(f"GPU {g.get('util', '-')}%  {g.get('temp', '-')}°C  "
                        f"VRAM {g.get('vram_used', '-')}/{g.get('vram_total', '-')}")
        for r in rows:
            c.text(r, 26, TEXT, max_lines=1)
    elif kind == "list":
        title = str(d.get("title") or "List")
        c.text(title, 28, ACCENT, bold=True, max_lines=1)
        for it in (d.get("items") or [])[:6]:
            c.text(f"• {it}", 24, TEXT, max_lines=2)
    else:  # text and anything else
        title = str(d.get("title") or "Note")
        c.text(title, 28, ACCENT, bold=True, max_lines=2)
        c.text(str(d.get("body") or ""), 24, TEXT, max_lines=8)
    return c.render(title, {"fact_check": "fact check"}.get(kind, kind))
