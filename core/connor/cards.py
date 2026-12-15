"""Card-kind registry (core side).

Cards are rich results shown in the chat and on the VR panel (`hub.card(kind, data)`; message
shapes in docs/protocol.md "Cards"). The core's own kinds (text, list, images, weather, ...) are
built in; modules register theirs here (through the module manager) so core features never
hard-code a module's kinds:

* the VR answer pop-up (connor/vr/popup.py) asks `get(kind)` how to draw a pop-up,
* chat history (connor/agent/history.py) asks which conversation a card belongs to and whether
  it is replayed from the chat log,
* the desktop overlay (connor/overlay.py) and the VR pop-up share one rule for which cards pop
  up at all: `eligible(kind, data)` below,
* the Discord persona may only offer a friend the kinds `shareable(kind)` allows.

The desktop / VR-panel renderers are registered on the JavaScript side
(app/renderer/cards.js `registerCard`).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)


@dataclass
class CardKind:
    """A card kind and its core-side hooks.

    popup(canvas, data, images) -> title: draws the VR answer pop-up on a
        `connor.vr.popup.Canvas`; images maps URL -> PIL image for the URLs returned by
        `popup_images(data)`. popup=None: this kind never pops up in VR.
    popup_eligible(data) -> bool: pop up only when True (default: always, if popup is set).
    popup_seconds_factor: pop-up time multiplier (images/songs stay a bit longer: 1.5).
    conversation(data) -> str | None: chat conversation the card is stored under
        ("general" when None / not set), e.g. "discord:alice".
    replay: False = stored in the chat log but not replayed from it (a history source
        re-creates these items itself).
    shareable: the Discord persona may send this to a friend by itself as a picture. On by default,
        so a new module's cards are usable without a change here. Turn it off for a card a friend
        would never want or that can hold private things (coding work, drafts, live transcripts):
        then only an explicit request from the owner sends it. The core's own kinds are listed in
        SHAREABLE instead.
    """
    kind: str
    label: str = ""
    popup: Callable[..., str] | None = None
    popup_images: Callable[[dict], list[str]] | None = None
    popup_eligible: Callable[[dict], bool] | None = None
    popup_seconds_factor: float = 1.0
    conversation: Callable[[dict], str | None] | None = None
    replay: bool = True
    owner: str = ""                     # module id (set by the manager)
    shareable: bool = True


_kinds: dict[str, CardKind] = {}

# the core's own kinds: which pop up (VR answer pop-up and desktop overlay)
POPUP_ALWAYS = {"weather", "images", "fact_check", "translation", "qr", "capture", "ocr",
                "timer", "stopwatch", "system"}
POPUP_IF_SHORT = {"text": 280, "list": 6, "sources": 0}
SHAREABLE = {"weather", "images", "fact_check", "translation", "sources"}
LABELS = {"text": "note", "images": "images", "weather": "weather", "fact_check": "fact check",
          "sources": "sources", "qr": "QR code", "capture": "capture", "ocr": "text from a picture",
          "translation": "translation", "timer": "timer", "stopwatch": "stopwatch", "list": "list",
          "system": "system"}
# Events that change a card already out there. What the core keeps (a card queued for the overlay, a
# VR pop-up) follows them through `updated_data`; the pages follow them in app/renderer/cards.js.
CHANGE_EVENTS = {"timer.ended": ("timer", "timer_id"), "stopwatch.update": ("stopwatch", "stopwatch_id")}


def register(spec: CardKind) -> Callable[[], None]:
    """Register a card kind -> unregister function."""
    if spec.kind in _kinds and _kinds[spec.kind] is not spec:
        log.warning("card kind %s re-registered (%s -> %s)", spec.kind, _kinds[spec.kind].owner, spec.owner)
    _kinds[spec.kind] = spec

    def unregister() -> None:
        if _kinds.get(spec.kind) is spec:
            del _kinds[spec.kind]
    return unregister


def get(kind: str) -> CardKind | None:
    return _kinds.get(str(kind or ""))


def all_kinds() -> dict[str, CardKind]:
    return dict(_kinds)


def conversation_for(kind: str, data: dict) -> str:
    spec = get(kind)
    if spec is not None and spec.conversation is not None:
        try:
            return spec.conversation(data or {}) or "general"
        except Exception:
            log.exception("conversation() failed for card kind %s", kind)
    return "general"


def replayed(kind: str) -> bool:
    spec = get(kind)
    return True if spec is None else bool(spec.replay)


# --------------------------------------------------------------------------- pop-up rules
def popup_kind(kind: str) -> CardKind | None:
    """Registered (module) card kind with a pop-up renderer, else None."""
    if kind in POPUP_ALWAYS or kind in POPUP_IF_SHORT or kind == "confirm_result":
        return None
    spec = get(kind)
    return spec if spec is not None and spec.popup is not None else None


def eligible(kind: str, data: dict) -> bool:
    """Which cards pop up. Long text/list cards and kinds without a pop-up renderer don't."""
    kind = str(kind or "")
    if kind == "confirm_result":
        return False
    if kind in POPUP_ALWAYS:
        if kind == "images" and not (data.get("images") or []):
            return False
        return True
    if kind == "text":
        return 0 < len(str(data.get("body") or "")) <= POPUP_IF_SHORT["text"]
    if kind == "list":
        return 0 < len(data.get("items") or []) <= POPUP_IF_SHORT["list"]
    spec = popup_kind(kind)
    if spec is not None:
        try:
            return bool(spec.popup_eligible(data or {})) if spec.popup_eligible else True
        except Exception:
            return False
    return False


def popup_seconds(kind: str, base: float) -> float:
    """How long a pop-up stays, from the user's base time."""
    if kind in ("images", "capture"):
        return base * 1.5
    spec = popup_kind(kind)
    return base * float(spec.popup_seconds_factor or 1.0) if spec is not None else base


def popup_kinds() -> list[dict]:
    """Every kind that can pop up right now, for the overlay's kind filter: [{kind, label}]."""
    out = [{"kind": k, "label": LABELS.get(k, k)} for k in sorted(POPUP_ALWAYS | {"text", "list"})]
    for k, spec in sorted(_kinds.items()):
        if spec.popup is not None and popup_kind(k) is not None:
            out.append({"kind": k, "label": spec.label or k})
    return out


def updated_data(kind: str, data: dict, event: str, change: dict) -> dict | None:
    """A card's data after a CHANGE_EVENTS event, or None when the event is about something else."""
    want = CHANGE_EVENTS.get(event)
    if want is None or want[0] != kind or str((data or {}).get(want[1])) != str((change or {}).get(want[1])):
        return None
    return {**data, **change}


def label_of(kind: str) -> str:
    spec = get(kind)
    return (spec.label if spec is not None and spec.label else LABELS.get(kind, str(kind).replace("_", " ")))


def shareable(kind: str) -> bool:
    spec = get(kind)
    return bool(spec.shareable) if spec is not None else kind in SHAREABLE


def brief(kind: str, data: dict) -> str:
    """One short line naming a card: a title, query, place, ..."""
    d = data or {}
    for key in ("title", "query", "location", "name", "symbol", "claim", "translated", "label"):
        v = d.get(key)
        if isinstance(v, str) and v.strip():
            s = " ".join(v.split())
            return s if len(s) <= 70 else s[:69].rstrip() + "…"
    return ""
