"""Colors: `settings.ui.theme`, a preset plus per-element overrides.

The renderer owns the CSS side (app/renderer/theme.js). This side has what the core draws itself:
the PIL colors of VR toasts, pop-up cards, the caption and subtitles. The elements, the presets and
the color math are the same in both, and core/tests/test_theme.py compares them, node included.

A color derived from an element keeps its relation to that element: when the element is Connor's
own, the color is exactly today's, not a rounded copy of it. So the default look can't drift.

Cost in VR: a change swaps a few module globals once, here and in whoever subscribed. Nothing is
redrawn and no frame does any of this; the next image drawn has the new colors.
"""
from __future__ import annotations

import logging
import math
import re
from typing import Any, Callable

log = logging.getLogger(__name__)

DEFAULT_PRESET = "connor"
ELEMENTS = ("accent", "window", "panel", "field", "text", "text_dim", "titlebar", "statusbar", "button", "lamp",
            "warn", "error")
# an element a preset doesn't name follows another one, until it has its own override
FOLLOWS = {"window": "panel", "statusbar": "window", "button": "panel", "lamp": "accent"}
PRESETS: dict[str, dict[str, str]] = {
    "connor": {"accent": "#8fc97a", "panel": "#20271f", "field": "#0d110d", "text": "#b9d6ad", "text_dim": "#7d9872",
               "titlebar": "#26501f", "warn": "#c9ad5e", "error": "#c86a5c"},
    "amber": {"accent": "#d6a24a", "panel": "#28221a", "field": "#110d08", "text": "#dcc9a6", "text_dim": "#a38c66",
              "titlebar": "#5c3f14", "warn": "#e3c46e", "error": "#cf6a50"},
    "blue": {"accent": "#7fa8d8", "panel": "#1e2530", "field": "#0b0f16", "text": "#b5c7dd", "text_dim": "#7f92ab",
             "titlebar": "#1f3f6e", "warn": "#c9ad5e", "error": "#c86a5c"},
    "red": {"accent": "#d6806f", "panel": "#2a1e1c", "field": "#120b0a", "text": "#dfbeb6", "text_dim": "#a9877f",
            "titlebar": "#5e2219", "warn": "#c9ad5e", "error": "#e8785a"},
    "purple": {"accent": "#ae92d4", "panel": "#252030", "field": "#0f0c16", "text": "#cdbfdf", "text_dim": "#9a8ca8",
               "titlebar": "#43286a", "warn": "#c9ad5e", "error": "#c86a5c"},
    "grey": {"accent": "#b4b4b4", "panel": "#252525", "field": "#101010", "text": "#c8c8c8", "text_dim": "#8e8e8e",
             "titlebar": "#3c3c3c", "warn": "#c9ad5e", "error": "#c86a5c"},
}
# What PIL draws with: today's value on Connor's colors, and the element it follows. These were never
# quite the CSS values (HI, LO, the bright level colors), and the default keeps them as they were.
PIL_COLORS = {
    "BG": ("#1a1f1a", "window"),
    "TEXT": ("#b9d6ad", "text"),
    "ACCENT": ("#8fc97a", "accent"),
    "TEXT_HI": ("#d8ecce", "text"),
    "TEXT_DIM": ("#8eaa83", "text_dim"),
    "HI": ("#3a453a", "panel"),
    "LO": ("#0b0e0b", "panel"),
    "WARN": ("#e0c060", "warn"),
    "ERROR": ("#e07060", "error"),
    "ALARM": ("#f09040", "warn"),
    "DIM": ("#8a9f82", "text_dim"),         # pop-ups and subtitles
    "UP": ("#8fc97a", "accent"),
    "DOWN": ("#e07060", "error"),
    "PARTIAL": ("#a3bd98", "text"),         # subtitles: a line still being spoken
    "LIVE_ON": ("#6cd85a", "lamp"),
    "LIVE_OFF": ("#e05048", "error"),
}

_HEX = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def normalize_hex(v: Any) -> str | None:
    """'#RGB', 'RRGGBB' and the like -> '#rrggbb'; None if it isn't a color."""
    m = _HEX.match(v.strip()) if isinstance(v, str) else None
    if not m:
        return None
    h = m.group(1).lower()
    return "#" + (h if len(h) == 6 else "".join(c * 2 for c in h))


def clean_preset(v: Any) -> str:
    return v if isinstance(v, str) and v in PRESETS else DEFAULT_PRESET


def clean_overrides(v: Any) -> dict[str, str]:
    """Known elements with real colors, in a fixed order. Null takes one back to its preset, which is
    how the UI clears it (a settings patch is merged). Anything else is dropped with a note, not
    refused: one bad value in a core section would send the whole file to .bad.json."""
    src = v if isinstance(v, dict) else {}
    out = {}
    for key in ELEMENTS:
        if src.get(key) is None:
            continue
        color = normalize_hex(src[key])
        if color:
            out[key] = color
        else:
            log.warning("settings: dropping a bad color for ui.theme.overrides.%s", key)
    for key in set(src) - set(ELEMENTS):
        log.warning("settings: dropping an unknown color element ui.theme.overrides.%s", key)
    return out


def _as_dict(theme: Any) -> dict:
    if hasattr(theme, "model_dump"):
        theme = theme.model_dump()
    return theme if isinstance(theme, dict) else {}


def element_colors(theme: Any = None) -> dict[str, str]:
    """Every element's color, whatever was saved: a bad value falls back to its default."""
    t = _as_dict(theme)
    seeds = PRESETS[clean_preset(t.get("preset"))]
    overrides = clean_overrides(t.get("overrides"))

    def get(key: str) -> str:
        return overrides.get(key) or seeds.get(key) or get(FOLLOWS[key])

    return {key: get(key) for key in ELEMENTS}


CONNOR = element_colors()


# --------------------------------------------------------------------------- color math (same as theme.js)
def _rgb(c: str) -> list[float]:
    return [int(c[i:i + 2], 16) / 255 for i in (1, 3, 5)]


def _hsl(c: str) -> tuple[float, float, float]:
    r, g, b = _rgb(c)
    hi, lo = max(r, g, b), min(r, g, b)
    li = (hi + lo) / 2
    d = hi - lo
    if d == 0:
        return 0.0, 0.0, li
    s = d / (1 - abs(2 * li - 1))
    h = (g - b) / d if hi == r else (b - r) / d + 2 if hi == g else (r - g) / d + 4
    return h * 60, s, li


def _clamp(v: float) -> float:
    return max(0.0, min(1.0, v))


def _from_hsl(h: float, s: float, li: float) -> str:
    c = (1 - abs(2 * li - 1)) * s
    hh = (h - 360 * math.floor(h / 360)) / 60
    x = c * (1 - abs(hh - 2 * math.floor(hh / 2) - 1))
    m = li - c / 2
    r, g, b = ((c, x, 0), (x, c, 0), (0, c, x), (0, x, c), (x, 0, c), (c, 0, x))[min(5, math.floor(hh))]
    return "#" + "".join(f"{math.floor(_clamp(v + m) * 255 + 0.5):02x}" for v in (r, g, b))


def shift(color: str, seed: str, to: str) -> str:
    """`color` belongs with `seed`: move it the way `seed` moved to `to`. Exact when nothing moved."""
    if to == seed:
        return color
    if color == seed:
        return to
    h, s, li = _hsl(color)
    fh, fs, fl = _hsl(seed)
    th, ts, tl = _hsl(to)
    ns = _clamp(s * (ts / fs) if fs > 0 else ts)
    if tl >= fl:
        nl = li + (1 - li) * (tl - fl) / (1 - fl) if fl < 1 else li
    else:
        nl = li * (tl / fl) if fl > 0 else li
    return _from_hsl(h + (th - fh), ns, _clamp(nl))


def palette(theme: Any = None) -> dict[str, tuple[int, int, int, int]]:
    """The PIL colors of a theme, as RGBA."""
    now = element_colors(theme)
    out = {}
    for name, (color, element) in PIL_COLORS.items():
        c = shift(color, CONNOR[element], now[element])
        out[name] = (int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16), 255)
    return out


# --------------------------------------------------------------------------- the active palette
_active = palette()
_active_key = ""
_subscribers: list[Callable[[dict], Any]] = []


def subscribe(fn: Callable[[dict], Any]) -> None:
    """fn(palette) now, and once for every change. The drawing modules keep their colors this way."""
    _subscribers.append(fn)
    fn(_active)


def active_key() -> str:
    """Names the active colors, all of them, for what is kept per look (card pictures): empty on the
    default ones."""
    return _active_key


def activate(theme: Any = None) -> bool:
    """Make a theme the active one. -> whether what PIL draws with changed."""
    global _active, _active_key
    t = _as_dict(theme)
    preset, overrides = clean_preset(t.get("preset")), clean_overrides(t.get("overrides"))
    _active_key = "" if preset == DEFAULT_PRESET and not overrides else f"{preset}:{sorted(overrides.items())}"
    new = palette(theme)
    if new == _active:
        return False
    _active = new
    for fn in _subscribers:
        try:
            fn(new)
        except Exception:
            log.exception("theme subscriber failed")
    return True


def install(store: Any) -> None:
    """Follow settings.ui.theme from now on."""
    ui = getattr(getattr(store, "s", None), "ui", None)
    activate(getattr(ui, "theme", None))
    on_change = getattr(store, "on_change", None)
    if on_change:
        on_change(lambda s, changed: activate(s.ui.theme) if "ui" in changed else None)
