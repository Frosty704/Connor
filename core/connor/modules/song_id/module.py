"""Song ID: identify the song that is playing (Shazam via RapidAPI).

Tool identify_song (tools.py) listens to the shared "Listen to" device (core: voice/listen.py,
setting stt.listen_device, picked in the Voice tab and shared with live translation) or the
room microphone, and shows a "song" card (cover art, store links) + VR pop-up.
Key: shazam_api_key (Keys tab). Settings: settings.modules.song_id (settings.py).
"""
from __future__ import annotations

from ...vr import popup as P
from ..base import CardKind, Module, Status
from .settings import SongIdSettings


def song_popup(c: P.Canvas, d: dict, images: dict) -> str:
    title = str(d.get("title") or "Unknown song")
    cover = images.get(str(d.get("cover_url"))) if d.get("cover_url") else None
    y0 = c.y
    if cover is not None:
        c.image(cover, 180, 180, advance=False)
    indent = 200 if cover is not None else 0
    c.text(title, 32, P.ACCENT, bold=True, max_lines=2, indent=indent)
    c.text(str(d.get("artist") or ""), 28, P.TEXT, max_lines=1, indent=indent)
    meta = " · ".join(str(x) for x in (d.get("album"), d.get("year")) if x)
    if meta:
        c.text(meta, 22, P.DIM, max_lines=2, indent=indent)
    c.y = max(c.y, y0 + (190 if cover is not None else 0))
    return title


class SongIdModule(Module):
    id = "song_id"
    name = "Song ID"
    description = ("\"What song is this?\": listens to the PC's audio (or the room) and identifies the song "
                   "with Shazam, with cover art and links.")
    version = "1.0"
    default_enabled = False                     # needs a paid-tier RapidAPI Shazam key; installs that had it on keep it (migrate.py)
    settings_model = SongIdSettings
    secrets = {"shazam_api_key": "Shazam API key (music recognition, optional)"}
    tools = ["connor.modules.song_id.tools"]
    cards = [CardKind("song", "song", popup=song_popup, popup_seconds_factor=1.5, shareable=True,
                      popup_images=lambda d: [str(d["cover_url"])] if d.get("cover_url") else [])]
    ui = {"order": 30}

    def status(self, ctx) -> Status:
        if not ctx.secret("shazam_api_key"):
            return Status("warn", "No Shazam key", "Add your RapidAPI Shazam key in the Keys tab.")
        return Status("on", "Ready")


MODULE = SongIdModule()
