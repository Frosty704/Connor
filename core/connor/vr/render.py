"""PIL renderers for the transient VR overlays, in the colors of settings.ui.theme (retro dark-green
by default).

Every function returns an RGBA PIL.Image. Nothing here touches OpenVR. A theme change swaps the
colors below once and draws nothing: the next image drawn has them.
"""
from __future__ import annotations

import textwrap
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from .. import theme as _theme

LEVEL_COLORS: dict[str, tuple] = {}


def _use_palette(p: dict) -> None:
    """BG, TEXT, ACCENT, TEXT_HI, TEXT_DIM, HI (bevel highlight), LO (bevel shadow), LEVEL_COLORS."""
    global BG, TEXT, ACCENT, TEXT_HI, TEXT_DIM, HI, LO
    BG, TEXT, ACCENT, TEXT_HI, TEXT_DIM = p["BG"], p["TEXT"], p["ACCENT"], p["TEXT_HI"], p["TEXT_DIM"]
    HI, LO = p["HI"], p["LO"]
    LEVEL_COLORS.update(info=ACCENT, warn=p["WARN"], error=p["ERROR"], alarm=p["ALARM"])


_theme.subscribe(_use_palette)

TRANSCRIPT_LINES = 2
TRANSCRIPT_LINE = 32
TRANSCRIPT_PAD = 12
TRANSCRIPT_W = 640
TRANSCRIPT_H = 2 * TRANSCRIPT_PAD + TRANSCRIPT_LINES * TRANSCRIPT_LINE
REPLY_LINES = 6
REPLY_FONT = 24
REPLY_LINE = 29
REPLY_PAD = 10
REPLY_GAP = 6
TRANSCRIPT_REPLY_H = TRANSCRIPT_H + REPLY_GAP + 2 * REPLY_PAD + REPLY_LINES * REPLY_LINE


@lru_cache(maxsize=16)
def font(size: int, bold: bool = False):
    names = (["consolab.ttf", "segoeuib.ttf"] if bold else []) + ["consola.ttf", "segoeui.ttf", "arial.ttf"]
    for n in names:
        try:
            return ImageFont.truetype(n, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def bevel(draw: ImageDraw.ImageDraw, box, width: int = 2, inset: bool = False) -> None:
    """2px Win95-ish bevel border."""
    x0, y0, x1, y1 = box
    a, b = (LO, HI) if inset else (HI, LO)
    for i in range(width):
        draw.line([(x0 + i, y1 - i), (x0 + i, y0 + i), (x1 - i, y0 + i)], fill=a)
        draw.line([(x0 + i, y1 - i), (x1 - i, y1 - i), (x1 - i, y0 + i)], fill=b)


def _wrap(text: str, fnt, max_w: int, max_lines: int) -> list[str]:
    if not text:
        return []
    avg = max(1, int(fnt.getlength("M")))
    cols = max(8, max_w // avg)
    lines: list[str] = []
    for para in text.splitlines() or [""]:
        lines.extend(textwrap.wrap(para, cols) or [""])
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1][: max(0, cols - 1)] + "…"
    return lines


def toast(title: str, text: str = "", level: str = "info", width: int = 640) -> Image.Image:
    tf, bf = font(30, bold=True), font(24)
    pad = 18
    lines = _wrap(text, bf, width - 2 * pad - 14, 4)
    h = pad * 2 + 36 + len(lines) * 30
    img = Image.new("RGBA", (width, h), BG)
    d = ImageDraw.Draw(img)
    bevel(d, (0, 0, width - 1, h - 1))
    accent = LEVEL_COLORS.get(level, ACCENT)
    d.rectangle((pad - 8, pad, pad - 3, h - pad), fill=accent)
    d.text((pad + 6, pad - 2), (title or "")[:60], font=tf, fill=accent)
    y = pad + 38
    for ln in lines:
        d.text((pad + 6, y), ln, font=bf, fill=TEXT)
        y += 30
    return img


def newest_lines(text: str, fnt, max_w: int, max_lines: int = TRANSCRIPT_LINES) -> list[str]:
    """Wrapped text, keeping the end of it: live speech grows at the bottom."""
    lines = _wrap(text, fnt, max_w, len(text) + 1)
    if len(lines) <= max_lines:
        return lines
    lines = _wrap(text, fnt, max_w - int(fnt.getlength("…")), len(text) + 1)      # room for the mark
    return ["…" + lines[-max_lines]] + lines[-max_lines + 1:]


def _transcript_box(d: ImageDraw.ImageDraw, y: int, lines: list[str], f, line_h: int, pad: int, color) -> int:
    """One box of the caption block, across the canvas from y. -> where it ends."""
    h = 2 * pad + max(1, len(lines)) * line_h
    d.rectangle((0, y, TRANSCRIPT_W - 1, y + h - 1), fill=BG)
    bevel(d, (0, y, TRANSCRIPT_W - 1, y + h - 1))
    d.rectangle((8, y + 8, 12, y + h - 9), fill=ACCENT)
    for i, ln in enumerate(lines):
        d.text((TRANSCRIPT_PAD + 10, y + pad + i * line_h), ln, font=f, fill=color)
    return y + h


def reply_cols() -> int:
    """Characters a reply line holds: `_wrap`'s own measure, which the caption's paging fits pages to."""
    return max(8, (TRANSCRIPT_W - 2 * TRANSCRIPT_PAD - 10) // max(1, int(font(REPLY_FONT).getlength("M"))))


def transcript(text: str, state: str = "partial", reply: str = "", page: str = "") -> Image.Image:
    """The transcription caption, with Connor's reply under it, as one image. Two sizes only, each
    the same whatever it says: a second line moves nothing, and what the boxes don't fill stays
    transparent. Without a reply it's the small one, so live text costs what it did. The reply is
    one page the caption has fitted to REPLY_LINES (connor/caption.py); with several pages `page`
    (`2 / 4`) goes in the last row, which those pages leave free. A page too long would end in an
    ellipsis, as a safety."""
    img = Image.new("RGBA", (TRANSCRIPT_W, TRANSCRIPT_REPLY_H if reply else TRANSCRIPT_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    inner = TRANSCRIPT_W - 2 * TRANSCRIPT_PAD - 10
    y = 0
    if text or not reply:
        f = font(26)
        color = {"final": TEXT_HI, "listening": TEXT_DIM}.get(state, TEXT)
        y = _transcript_box(d, 0, newest_lines(text, f, inner), f, TRANSCRIPT_LINE, TRANSCRIPT_PAD, color) + REPLY_GAP
    if reply:
        f = font(REPLY_FONT)
        lines = _wrap(reply, f, inner, REPLY_LINES if not page else REPLY_LINES - 1)
        _transcript_box(d, y, lines + [""] * ((REPLY_LINES if page else 0) - len(lines)), f, REPLY_LINE, REPLY_PAD, TEXT)
        if page:                                  # right-aligned in the last row, in the dim color
            pf = font(18)
            row = y + REPLY_PAD + (REPLY_LINES - 1) * REPLY_LINE + (REPLY_LINE - 18) // 2 - 2
            d.text((TRANSCRIPT_W - TRANSCRIPT_PAD - 10 - int(pf.getlength(page)), row), page, font=pf, fill=TEXT_DIM)
    return img


def caption_image(img: Image.Image, caption: str = "", max_side: int = 1024) -> Image.Image:
    """Image + bevelled frame + caption strip underneath."""
    img = img.convert("RGBA")
    img.thumbnail((max_side, max_side))
    border = 10
    cf = font(28)
    lines = _wrap(caption, cf, img.width, 3)
    strip = (len(lines) * 34 + 20) if lines else 0
    W, H = img.width + 2 * border, img.height + 2 * border + strip
    out = Image.new("RGBA", (W, H), BG)
    out.paste(img, (border, border), img)
    d = ImageDraw.Draw(out)
    bevel(d, (0, 0, W - 1, H - 1))
    bevel(d, (border - 2, border - 2, border + img.width + 1, border + img.height + 1), inset=True)
    y = border + img.height + 12
    for ln in lines:
        d.text((border + 4, y), ln, font=cf, fill=TEXT)
        y += 34
    return out


def viewfinder(width_px: int, height_px: int, progress: float = 0.0, armed: bool = True) -> Image.Image:
    """Transparent image with four green bracket corners and an optional
    progress bar along the bottom edge (hold-to-snap)."""
    w, h = max(32, int(width_px)), max(32, int(height_px))
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    col = ACCENT if armed else TEXT
    t = max(3, min(w, h) // 60)
    L = max(12, min(w, h) // 6)
    for (x, y, sx, sy) in ((0, 0, 1, 1), (w - 1, 0, -1, 1), (0, h - 1, 1, -1), (w - 1, h - 1, -1, -1)):
        d.rectangle(_box(x, y, x + sx * L, y + sy * t), fill=col)
        d.rectangle(_box(x, y, x + sx * t, y + sy * L), fill=col)
    # centre tick
    cx, cy = w // 2, h // 2
    d.line([(cx - L // 4, cy), (cx + L // 4, cy)], fill=(*col[:3], 160), width=max(1, t // 2))
    d.line([(cx, cy - L // 4), (cx, cy + L // 4)], fill=(*col[:3], 160), width=max(1, t // 2))
    if progress > 0:
        bar_h = max(4, t)
        y0 = h - 3 * t - bar_h
        x0, x1 = 2 * t + L // 2, w - 2 * t - L // 2
        d.rectangle((x0, y0, x1, y0 + bar_h), fill=(*BG[:3], 160))
        d.rectangle((x0, y0, x0 + int((x1 - x0) * min(1.0, progress)), y0 + bar_h), fill=col)
    return img


def bracket(corner: str = "tl", size: int = 128) -> Image.Image:
    """One white L-shaped viewfinder bracket (tinted at runtime with setOverlayColor,
    so progress feedback needs no texture re-upload). corner: tl | tr | bl | br."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    t = max(6, size // 7)
    o = 3
    d.rectangle((0, 0, size - 1, t + o), fill=(20, 26, 20, 200))         # dark outline for contrast
    d.rectangle((0, 0, t + o, size - 1), fill=(20, 26, 20, 200))
    d.rectangle((o, o, size - 1 - o, t), fill=(255, 255, 255, 255))
    d.rectangle((o, o, t, size - 1 - o), fill=(255, 255, 255, 255))
    if corner == "tr":
        img = img.transpose(Image.FLIP_LEFT_RIGHT)
    elif corner == "bl":
        img = img.transpose(Image.FLIP_TOP_BOTTOM)
    elif corner == "br":
        img = img.transpose(Image.ROTATE_180)
    return img


def app_icon(size: int = 256) -> Image.Image:
    """Fallback dashboard thumbnail: retro green 'C' badge."""
    img = Image.new("RGBA", (size, size), BG)
    d = ImageDraw.Draw(img)
    bevel(d, (0, 0, size - 1, size - 1), width=max(2, size // 64))
    f = font(int(size * 0.7), bold=True)
    d.text((size / 2, size / 2), "C", font=f, fill=ACCENT, anchor="mm")
    return img


def _box(x0, y0, x1, y1):
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def polaroid(img: Image.Image, label: str = "captured", max_side: int = 512) -> Image.Image:
    """Instant-photo style preview."""
    img = img.convert("RGBA")
    img.thumbnail((max_side, max_side))
    m, bottom = 18, 64
    W, H = img.width + 2 * m, img.height + m + bottom
    out = Image.new("RGBA", (W, H), (0xe8, 0xec, 0xe4, 255))
    out.paste(img, (m, m), img)
    d = ImageDraw.Draw(out)
    d.rectangle((m - 1, m - 1, m + img.width, m + img.height), outline=(0x9a, 0xa4, 0x96, 255))
    f = font(26)
    d.text((m, m + img.height + 16), label[:40], font=f, fill=(0x1a, 0x1f, 0x1a, 255))
    return out


def flash(size: int = 64) -> Image.Image:
    return Image.new("RGBA", (size, size), (255, 255, 255, 200))
