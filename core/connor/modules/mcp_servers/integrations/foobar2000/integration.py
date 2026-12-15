"""foobar2000 music: play / queue / search / control the user's foobar2000 through its foo_ai MCP
server (foobar2000: Preferences > Tools > AI). An integration of the mcp_servers module: the
server entry (URL, legacy SSE transport, on/off) lives in the MCP servers list, this package
adds the curated music tools on top of that server's connection.

Service "music" (service.py): the playback operations on the server entry's connection, the
dedicated playlist (the only one Connor ever clears), a cached library index, launching
foobar2000 on demand. Tools (tools.py): music_play, music_play_playlist, music_search,
music_now_playing, music_playback, music_volume, music_playlists, foobar_raw (destructive raw
calls are confirm-gated). Card "music_track" (album art from art.py, cached under
data/cache/music_art) + VR pop-up. Vocabulary: the most common library artists bias speech
recognition (cached in data/cache/foobar_artists.json). Hub commands: music.status (probe,
never launches foobar2000), music.test.

Attached while the server entry is enabled (not only while connected): playing something has
to be able to start foobar2000 first.
"""
from __future__ import annotations

from pydantic import BaseModel, Field

from .....vr import popup as P
from ....base import Status
from ..base import CardKind, Integration


class Foobar2000Settings(BaseModel):
    playlist: str = Field("Connor", title="Playlist",
                          description="Connor queues here (the only playlist it clears)")
    autostart: bool = Field(True, title="Autostart", description="Start foobar2000 when I ask for music")


def track_popup(c: P.Canvas, d: dict, images: dict) -> str:
    title = str(d.get("title") or "Unknown track")
    state = str(d.get("state") or "playing")
    cover = images.get(str(d.get("cover_url"))) if d.get("cover_url") else None
    y0 = c.y
    if cover is not None:
        c.image(cover, 180, 180, advance=False)
    indent = 200 if cover is not None else 0
    c.text(state.upper(), 20, P.UP if state in ("playing", "queued") else P.DIM, bold=True, max_lines=1, indent=indent)
    c.text(title, 32, P.ACCENT, bold=True, max_lines=2, indent=indent)
    if d.get("artist"):
        c.text(str(d["artist"]), 28, P.TEXT, max_lines=1, indent=indent)
    meta = " · ".join(str(x) for x in (d.get("album"), d.get("what")) if x)
    if meta:
        c.text(meta, 22, P.DIM, max_lines=2, indent=indent)
    c.y = max(c.y, y0 + (190 if cover is not None else 0))
    return title


PROMPT = (
    "- Music: the user's music player is foobar2000. \"Play X / put on Y / play some Z\", \"what's playing\", "
    "\"pause / skip / turn the music down\" -> the music_* tools (music_play, music_play_playlist for their own "
    "playlists, music_now_playing, music_playback, music_volume; music_search to look things up). Artist and "
    "song names are often misheard - pass them as heard; if music_play returns \"Did you mean\" options, ask "
    "which one. media_control / now_playing / set_volume are for other apps and the system volume. Confirm "
    "music briefly (\"Playing <title> by <artist>.\").")

_LED = {"connected": ("on", "Connected"), "not_running": ("warn", "foobar2000 not running"),
        "server_off": ("err", "AI server off"), "not_installed": ("err", "foobar2000 not found"),
        "unknown": ("warn", "Not connected yet"), "error": ("err", "Error")}


class Foobar2000Integration(Integration):
    id = "foobar2000"
    name = "foobar2000 (music)"
    description = ("Play, queue, search and control music in foobar2000 through its foo_ai component. "
                   "Your own playlists are only ever started, never edited.")
    hint = ("Needs the foo_ai component in foobar2000 with its server on: Preferences > Tools > AI. "
            "Library artists help speech recognition.")
    settings_model = Foobar2000Settings
    preset = {"name": "foobar2000", "url": "http://localhost:9910/sse", "transport": "sse"}
    needs_connection = False
    reconnects_itself = True                         # service.client() reconnects (and can launch foobar2000) per call
    tools_module = "connor.modules.mcp_servers.integrations.foobar2000.tools"
    cards = [CardKind("music_track", "music", popup=track_popup,
                      popup_images=lambda d: [str(d["cover_url"])] if d.get("cover_url") else [])]

    async def attach(self, ictx) -> None:
        from .service import FoobarService
        await ictx.add_service(FoobarService(ictx))

    async def on_connection(self, ictx, connected: bool) -> None:
        svc = ictx.service("music")
        if svc is not None:
            await svc.on_connection(connected)

    def prompt(self, ictx) -> str:
        return PROMPT

    def vocab_bias(self, ictx) -> list[str]:
        svc = ictx.service("music")
        return list(svc.artist_words()) if svc is not None else []

    def status(self, ictx) -> Status | None:
        svc = ictx.service("music")
        if svc is None:
            return None
        led, text = _LED.get(svc.state, ("warn", svc.state))
        if svc.state == "connected" and svc._library is not None:
            text = f"Connected · {len(svc._library)} tracks"
        return Status(led, text, svc.detail or svc._state_message(svc.state))

    def info(self, ictx) -> dict:
        svc = ictx.service("music")
        return svc.status if svc is not None else {}


INTEGRATION = Foobar2000Integration()
