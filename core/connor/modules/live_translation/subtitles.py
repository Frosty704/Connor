"""Live-interpreter subtitles for VR: PIL layout + update throttling (pure, unit-tested).

Layout (retro dark-green bar):
    [● LIVE  JA → EN]                                  <- tiny tag + live dot
    original text, small and dim (last line only)
    TRANSLATED TEXT, LARGE (last 2 lines, wrapped)     <- italic + dimmer while partial

The dot is red while a line is still being spoken (partial) and green once the
line is final. Subtitles show the *end* of long utterances (that's what is being
said right now), so wrapping keeps the last lines and prefixes "…".
"""
from __future__ import annotations

import textwrap
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from ... import theme as _theme
from ...vr.render import bevel, font


def _use_palette(p: dict) -> None:
    """The colors of settings.ui.theme. A change draws nothing: the next line has them."""
    global BG, TEXT, DIM, PARTIAL, RED, GREEN
    BG, TEXT, DIM, PARTIAL, RED, GREEN = p["BG"], p["TEXT"], p["DIM"], p["PARTIAL"], p["LIVE_OFF"], p["LIVE_ON"]


_theme.subscribe(_use_palette)

# size -> (image width px, translated font px, original font px, overlay width m)
SIZES = {
    "small": (900, 34, 22, 0.55),
    "medium": (1000, 42, 26, 0.70),
    "large": (1100, 52, 30, 0.85),
}
PAD = 20
MAX_LINES = 2


@lru_cache(maxsize=8)
def italic_font(size: int):
    for n in ("consolai.ttf", "segoeuii.ttf", "ariali.ttf"):
        try:
            return ImageFont.truetype(n, size)
        except OSError:
            continue
    return font(size)


def wrap_tail(text: str, fnt, max_w: int, max_lines: int) -> list[str]:
    """Wrap to max_w pixels and keep the LAST max_lines lines ('…' marks dropped text)."""
    text = " ".join(str(text or "").split())
    if not text:
        return []
    avg = max(1.0, fnt.getlength("M"))
    cols = max(8, int(max_w // avg))
    lines = textwrap.wrap(text, cols, break_long_words=True, break_on_hyphens=False)
    # characters differ in width with proportional fallbacks: re-check pixel widths
    out: list[str] = []
    for ln in lines:
        while fnt.getlength(ln) > max_w and len(ln) > 1:
            cut = max(1, int(len(ln) * max_w / fnt.getlength(ln)) - 1)
            out.append(ln[:cut])
            ln = ln[cut:]
        out.append(ln)
    if len(out) > max_lines:
        out = out[-max_lines:]
        out[0] = "…" + out[0].lstrip()
        while fnt.getlength(out[0]) > max_w and len(out[0]) > 2:
            out[0] = "…" + out[0][2:]
    return out


def lang_tag(from_lang: str | None, to_lang: str | None) -> str:
    def short(x):
        x = str(x or "").strip()
        return (x.split("-")[0] if x and x.lower() != "auto" else ("AUTO" if x else "")).upper()
    f, t = short(from_lang), short(to_lang)
    if f and t:
        return f"{f} → {t}"
    return t or f


def layout(original: str, translated: str, final: bool = True, from_lang: str | None = None,
           to_lang: str | None = None, size: str = "medium") -> Image.Image:
    """Render one subtitle state as an RGBA image (height depends on content)."""
    W, tsize, osize, _ = SIZES.get(size, SIZES["medium"])
    tfont = font(tsize, bold=True) if final else italic_font(tsize)
    ofont = font(osize)
    tagfont = font(max(14, osize - 6))
    inner = W - 2 * PAD
    tr_lines = wrap_tail(translated, tfont, inner, MAX_LINES)
    or_lines = wrap_tail(original, ofont, inner, 1)
    if not tr_lines and not or_lines:
        tr_lines = ["…"]
    tag_h = int(tagfont.size * 1.3)
    h = PAD + tag_h + len(or_lines) * int(osize * 1.3) + 6 + len(tr_lines) * int(tsize * 1.25) + PAD - 4
    img = Image.new("RGBA", (W, h), (BG[0], BG[1], BG[2], 235))
    d = ImageDraw.Draw(img)
    bevel(d, (0, 0, W - 1, h - 1))
    y = PAD - 4
    r = tagfont.size // 2
    d.ellipse((PAD, y + 3, PAD + 2 * r, y + 3 + 2 * r), fill=GREEN if final else RED)
    tag = "LIVE" + (f"  {lang_tag(from_lang, to_lang)}" if lang_tag(from_lang, to_lang) else "")
    d.text((PAD + 2 * r + 8, y), tag, font=tagfont, fill=DIM)
    y += tag_h
    for ln in or_lines:
        d.text((PAD, y), ln, font=ofont, fill=DIM)
        y += int(osize * 1.3)
    y += 6
    for ln in tr_lines:
        d.text((PAD, y), ln, font=tfont, fill=TEXT if final else PARTIAL)
        y += int(tsize * 1.25)
    return img


def overlay_width_m(size: str) -> float:
    return SIZES.get(size, SIZES["medium"])[3]


@dataclass
class SubtitleThrottle:
    """Coalesce subtitle updates: at most `max_rate` renders per second, only the
    newest state is kept while waiting, and identical states are never re-rendered.

        th.offer(state, now)      # every interpreter.subtitle
        st = th.take(now)         # -> newest state if one is due, else None
        th.next_due(now)          # seconds until take() could return something (None = nothing pending)
    """

    max_rate: float = 8.0
    _pending: Any = None
    _last_key: Any = None
    _last_t: float = field(default=-1e9)

    @staticmethod
    def key(state: dict) -> tuple:
        return (state.get("original") or "", state.get("translated") or "", bool(state.get("final", True)),
                state.get("from_lang") or "", state.get("to_lang") or "")

    def offer(self, state: dict, now: float) -> None:
        if self.key(state) == self._last_key:
            self._pending = None              # back to what is already shown: drop the stale pending one
            return
        self._pending = state

    def next_due(self, now: float) -> float | None:
        if self._pending is None:
            return None
        return max(0.0, self._last_t + 1.0 / self.max_rate - now)

    def take(self, now: float) -> dict | None:
        d = self.next_due(now)
        if d is None or d > 1e-9:
            return None
        st, self._pending = self._pending, None
        self._last_key = self.key(st)
        self._last_t = now
        return st

    def reset(self) -> None:
        self._pending = None
        self._last_key = None
        self._last_t = -1e9
