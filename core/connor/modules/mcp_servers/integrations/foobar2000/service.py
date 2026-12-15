"""foobar2000 control through the foo_ai component's MCP server (service "music", started by the
foobar2000 integration of the mcp_servers module).

foo_ai (github.com/Bobini1/foo_ai, MIT) runs an MCP server inside foobar2000, by default at
http://localhost:9910/sse (legacy HTTP+SSE transport; host/port in foobar2000 Preferences >
Tools > AI). The connection belongs to the mcp_servers service (the server entry this
integration is attached to): this service only asks it to connect (`ictx.connect()`) and calls
tools on `ictx.client`. It never touches the user's own playlists except to start playing one
they asked for: everything Connor queues goes into a dedicated playlist (integration setting
`playlist`, default "Connor"), and that playlist is the only one Connor ever clears.

Connection states (`status["state"]`): connected | not_running (foobar2000 isn't running) |
server_off (foobar2000 runs but its AI server doesn't answer) | not_installed (couldn't find
foobar2000 to start it) | unknown (not tried yet) | error. (Off = the server entry is off.)

Playing something (autostart=True) starts foobar2000 when the `autostart` setting is on, via
the app index of connor/tools/pc/apps.py, and waits up to LAUNCH_WAIT_S for its server.

Hub commands: `music.status` -> status (probes the connection without launching anything),
`music.test` -> fresh connection + server info + library size.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..... import paths
from .....mcp_client import MCPClient, MCPError, MCPNotRunning, MCPProtocolError, MCPTimeout, MCPToolError
from . import library as L

log = logging.getLogger(__name__)

LAUNCH_WAIT_S = 12.0
LIBRARY_TTL_S = 900.0
LIBRARY_PAGE = 2000
ARTIST_WORDS_MAX = 30

MSG_NOT_RUNNING = "foobar2000 isn't running."
MSG_SERVER_OFF = ("foobar2000 is open but its AI server isn't enabled - turn it on in foobar2000 under "
                  "Preferences > Tools > AI.")
MSG_NOT_INSTALLED = "foobar2000 isn't running and I couldn't find it to start it."
MSG_LOST = "Lost the connection to foobar2000."
MSG_TIMEOUT = "foobar2000 didn't answer in time."


class FoobarUnavailable(Exception):
    def __init__(self, message: str, state: str):
        super().__init__(message)
        self.state = state


# --------------------------------------------------------------------------- process / launch
def foobar_running() -> bool:
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            if (p.info.get("name") or "").lower() == "foobar2000.exe":
                return True
    except Exception:
        log.debug("process scan failed", exc_info=True)
    return False


_COMMON_PATHS = [r"C:\Program Files\foobar2000\foobar2000.exe", r"C:\Program Files (x86)\foobar2000\foobar2000.exe"]


def launch_foobar() -> bool:
    """Start foobar2000 from the app index (Start Menu / Program Files scan). -> started?"""
    import os
    try:
        from .....tools.pc import apps
        entry, options, _ = apps.choose_app("foobar2000", apps.index.apps())
        entry = entry or next((o for o in options if "foobar" in o["name"].lower()), None)
        if entry is not None:
            apps.launch(entry)
            log.info("started foobar2000 (%s)", entry["name"])
            return True
    except Exception:
        log.info("app index launch of foobar2000 failed", exc_info=True)
    for p in _COMMON_PATHS:
        if Path(p).exists():
            os.startfile(p)
            return True
    return False


# --------------------------------------------------------------------------- service
class FoobarService:
    name = "music"

    def __init__(self, ictx, is_running: Callable[[], bool] | None = None,
                 launcher: Callable[[], bool] | None = None,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 clock: Callable[[], float] = time.monotonic, launch_wait_s: float = LAUNCH_WAIT_S):
        self.ictx = ictx
        self.core = ictx.core
        self.hub = ictx.hub
        self._is_running = is_running or foobar_running
        self._launcher = launcher or launch_foobar
        self._sleep = sleep
        self._clock = clock
        self.launch_wait_s = launch_wait_s
        self._lock = asyncio.Lock()
        self.state = "unknown"
        self.detail = ""
        self.last_ok: float | None = None
        self._library: L.LibraryIndex | None = None
        self._library_task: asyncio.Task | None = None
        self._playlist_guid: str | None = None
        self._artist_words: list[str] = self._load_words()

    # ------------------------------------------------------------------ lifecycle
    @property
    def cfg(self):
        """Foobar2000Settings (playlist, autostart) of the server entry."""
        return self.ictx.settings

    @property
    def asks_first(self) -> bool:
        """Whether changing or deleting a playlist asks: the server entry's own Confirm decides, as
        for any MCP server (everything foobar_raw changes counts as not read-only). Don't ask: no."""
        return str(getattr(self.ictx.server, "confirm", "all")) != "never"

    @property
    def _client(self) -> MCPClient | None:
        return self.ictx.client

    async def start(self) -> None:
        self.ictx.command("music.status")(self._cmd_status)
        self.ictx.command("music.test")(self._cmd_test)
        if self.ictx.connected:
            self._set("connected")
            self._schedule_library()

    async def stop(self) -> None:
        if self._library_task and not self._library_task.done():
            self._library_task.cancel()

    async def on_connection(self, connected: bool) -> None:
        """The server entry (re)connected - e.g. Connor's startup connect - or a connect failed."""
        if connected:
            self._set("connected")
            self._schedule_library()
        elif self.state == "connected":
            running = await asyncio.to_thread(self._is_running)
            self._set("server_off" if running else "not_running", self.ictx.last_error)

    # ------------------------------------------------------------------ status
    @property
    def status(self) -> dict:
        c = self.cfg
        state = self.state
        client = self._client
        return {"enabled": bool(self.ictx.server.enabled), "url": self.ictx.server.url, "server_entry": self.ictx.server_name,
                "playlist": c.playlist, "autostart": c.autostart, "state": state, "detail": self.detail,
                "message": self._state_message(state),
                "connected": state == "connected", "last_ok": self.last_ok,
                "server": dict(client.server_info) if client is not None and client.connected else None,
                "library_tracks": len(self._library) if self._library else None}

    @staticmethod
    def _state_message(state: str) -> str:
        return {"connected": "Connected", "not_running": "foobar2000 is not running",
                "server_off": "foobar2000 is running but its AI server is off (Preferences > Tools > AI)",
                "not_installed": "foobar2000 not found", "disabled": "Disabled",
                "unknown": "Not connected yet", "error": "Error"}.get(state, state)

    def _set(self, state: str, detail: str = "") -> None:
        if state != self.state:
            log.info("foobar2000: %s%s", state, f" ({detail})" if detail else "")
        changed = (state, detail) != (self.state, self.detail)
        self.state, self.detail = state, detail
        if state == "connected":
            self.last_ok = time.time()
        if changed:
            self.ictx.status_changed()

    # ------------------------------------------------------------------ connection
    async def client(self, autostart: bool = False, force: bool = False) -> MCPClient:
        """A connected client (the server entry's). Raises FoobarUnavailable with a short
        user-facing message."""
        c = self.cfg
        async with self._lock:
            if await self._try_connect(force):
                return self._client
            running = await asyncio.to_thread(self._is_running)
            if not running:
                if not (autostart and c.autostart):
                    self._set("not_running", self.ictx.last_error)
                    raise FoobarUnavailable(MSG_NOT_RUNNING, "not_running")
                started = await asyncio.to_thread(self._launcher)
                if not started:
                    self._set("not_installed")
                    raise FoobarUnavailable(MSG_NOT_INSTALLED, "not_installed")
                deadline = self._clock() + self.launch_wait_s
                while self._clock() < deadline:
                    await self._sleep(0.5)
                    if await self._try_connect(True):
                        return self._client
                if not await asyncio.to_thread(self._is_running):
                    self._set("not_running", "foobar2000 exited right after starting")
                    raise FoobarUnavailable("I started foobar2000, but it closed again.", "not_running")
            self._set("server_off", self.ictx.last_error)
            raise FoobarUnavailable(MSG_SERVER_OFF, "server_off")

    async def _try_connect(self, force: bool = False) -> bool:
        try:
            ok = await self.ictx.connect(force=force)
        except Exception as e:  # noqa: BLE001
            log.debug("foobar2000 connect failed: %s", e)
            return False
        if ok:
            self._set("connected")
            self._schedule_library()
        return ok

    async def call(self, tool: str, args: dict | None = None, timeout: float = 15.0,
                   autostart: bool = False) -> str:
        """Call a foo_ai tool -> its text. Raises FoobarUnavailable or MCPToolError."""
        client = await self.client(autostart)
        try:
            res = await client.call_tool(tool, args or {}, timeout=timeout)
        except MCPToolError:
            raise
        except MCPTimeout as e:
            self._set("error", str(e))
            raise FoobarUnavailable(MSG_TIMEOUT, "error") from None
        except (MCPNotRunning, MCPProtocolError) as e:
            await self.ictx.mark_lost(str(e))
            self._set("not_running" if not await asyncio.to_thread(self._is_running) else "server_off", str(e))
            raise FoobarUnavailable(MSG_LOST, self.state) from None
        self._set("connected")
        return res.text

    # ------------------------------------------------------------------ queries
    async def search(self, query: str, limit: int = 50, offset: int = 0,
                     fields: list[str] | None = None, autostart: bool = False) -> tuple[int, list[dict]]:
        text = await self.call("list_library", {"query": query or "ALL", "limit": int(limit), "offset": int(offset),
                                                "fields": fields or L.TRACK_FIELDS},
                               timeout=30.0, autostart=autostart)
        return L.parse_tracks(text)

    async def playlists(self, autostart: bool = False) -> list[dict]:
        data = L.parse_json(await self.call("list_playlists", {}, autostart=autostart))
        return [p for p in (data if isinstance(data, list) else []) if isinstance(p, dict)]

    async def playlist_tracks(self, guid: str, limit: int = 1000,
                              fields: list[str] | None = None) -> tuple[dict, list[dict]]:
        text = await self.call("list_playlist", {"playlist_guid": guid, "query": "", "limit": int(limit), "offset": 0,
                                                 "fields": fields or ["path"]}, timeout=30.0)
        info = L.parse_playlist_info(text)
        _, tracks = L.parse_tracks(text)
        return info, tracks

    async def current(self) -> dict | None:
        return L.parse_current(await self.call(
            "list_current_track", {"fields": ["path", "artist", "title", "album", "genre", "date", "duration_seconds"]}))

    async def volume(self) -> dict:
        d = L.parse_json(await self.call("get_volume", {}))
        return d if isinstance(d, dict) else {}

    # ------------------------------------------------------------------ the Connor playlist
    async def ensure_playlist(self) -> dict:
        """The dedicated playlist (created if missing) -> its list_playlists entry."""
        name = (self.cfg.playlist or "Connor").strip() or "Connor"
        pls = await self.playlists(autostart=True)
        pl = self._find_own(pls, name)
        if pl is None:
            text = await self.call("create_playlist", {"name": name})
            guid = L.parse_guid(text)
            pls = await self.playlists()
            pl = next((p for p in pls if str(p.get("guid", "")).upper() == (guid or "")), None) or \
                self._find_own(pls, name)
            if pl is None:
                raise MCPToolError(f"couldn't create the '{name}' playlist")
            log.info("created foobar2000 playlist %r", name)
        self._playlist_guid = str(pl["guid"]).upper()
        return pl

    def _find_own(self, pls: list[dict], name: str) -> dict | None:
        if self._playlist_guid:
            p = next((p for p in pls if str(p.get("guid", "")).upper() == self._playlist_guid), None)
            if p is not None and str(p.get("name", "")).strip().casefold() == name.casefold():
                return p
        return next((p for p in pls if str(p.get("name", "")).strip().casefold() == name.casefold()), None)

    def is_own(self, guid: str | None, pls: list[dict] | None = None) -> bool:
        """Is `guid` Connor's playlist? Pass the current list_playlists result so it's recognised
        by name too (e.g. right after a restart)."""
        if pls is not None and not self._playlist_guid:
            own = self._find_own(pls, (self.cfg.playlist or "Connor").strip() or "Connor")
            if own is not None:
                self._playlist_guid = str(own["guid"]).upper()
        return bool(guid) and bool(self._playlist_guid) and str(guid).upper() == self._playlist_guid

    async def activate_own(self) -> dict:
        """Make the Connor playlist the active one and verify it by GUID -> its entry."""
        pl = await self.ensure_playlist()
        guid = str(pl["guid"]).upper()
        await self.call("set_active_playlist", {"playlist_guid": guid})
        pls = await self.playlists()
        act = next((p for p in pls if p.get("active")), None)
        if act is None or str(act.get("guid", "")).upper() != guid:
            raise MCPToolError("foobar2000 didn't switch to the Connor playlist; nothing was changed")
        return act

    async def play_tracks(self, uris: list[str], mode: str = "now") -> dict:
        """Queue `uris` in the Connor playlist. mode: now (replace + play) | next (after the current
        track) | add (append). -> {mode, index, added, failed, playing_own, note}."""
        before = await self.playlists(autostart=True)
        prev_active = next((p for p in before if p.get("active")), None)
        playing_pl = next((p for p in before if p.get("playing")), None)
        cur = await self.current()
        own = await self.activate_own()
        guid = str(own["guid"]).upper()
        playing_own = bool(playing_pl and str(playing_pl.get("guid", "")).upper() == guid)
        out: dict = {"mode": mode, "index": 0, "added": 0, "failed": 0, "playing_own": playing_own, "note": ""}
        if mode == "now" or (mode == "next" and cur is None):
            # the active playlist was just verified (by GUID) to be the Connor playlist -
            # the only playlist Connor ever clears
            await self.call("remove_all_tracks", {})
            text = await self.call("add_tracks", {"uris": uris}, timeout=30.0)
            out["added"], out["failed"] = L.parse_added(text)
            if out["added"] == 0:
                raise MCPToolError("foobar2000 couldn't add those files")
            await self.call("play_at_index", {"index": 0})
            out["mode"] = "now"
            return out
        args: dict = {"uris": uris}
        if mode == "next" and playing_own:
            idx = await self.current_index(guid, cur)
            if idx is not None:
                args["index"] = idx + 1
        text = await self.call("add_tracks", args, timeout=30.0)
        out["added"], out["failed"] = L.parse_added(text)
        out["index"] = L.parse_insert_index(text) or 0
        if cur is not None and not playing_own:
            out["note"] = "other_playlist_playing"
        # only the view changed: put the user back on the playlist they were looking at
        if prev_active and str(prev_active.get("guid", "")).upper() != guid:
            try:
                await self.call("set_active_playlist", {"playlist_guid": prev_active["guid"]})
            except (MCPError, FoobarUnavailable):
                pass
        return out

    async def current_index(self, guid: str, cur: dict | None) -> int | None:
        """Index of the playing track `cur` in playlist `guid` (focus index as fallback)."""
        info, tracks = await self.playlist_tracks(guid, limit=5000)
        path = (cur or {}).get("path")
        if path:
            for i, t in enumerate(tracks):
                if t.get("path") == path:
                    return i
        return info["focus_index"] if info.get("focus_index", -1) >= 0 else None

    # ------------------------------------------------------------------ library index
    def _schedule_library(self, force: bool = False) -> None:
        if self._library_task and not self._library_task.done():
            return
        if not force and self._library and time.time() - self._library.built < LIBRARY_TTL_S:
            return
        try:
            self._library_task = asyncio.get_running_loop().create_task(self._load_library())
        except RuntimeError:
            pass

    async def library(self, wait: bool = True) -> L.LibraryIndex | None:
        if self._library is None or time.time() - self._library.built >= LIBRARY_TTL_S:
            self._schedule_library()
        if wait and self._library is None and self._library_task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._library_task), 30)
            except Exception:
                pass
        return self._library

    async def _load_library(self) -> None:
        try:
            tracks: list[dict] = []
            off = 0
            while True:
                total, page = await self.search("ALL", limit=LIBRARY_PAGE, offset=off)
                tracks += page
                off += len(page)
                if not page or off >= total or off > 200_000:
                    break
            idx = await asyncio.to_thread(L.LibraryIndex, tracks)
            self._library = idx
            words = idx.artist_words(ARTIST_WORDS_MAX)
            if words != self._artist_words:
                await asyncio.to_thread(self._save_words, words)   # on disk first, then visible
                self._artist_words = words
            log.info("foobar2000 library index: %d tracks, %d artists", len(idx), len(idx.groups["artist"]))
        except (FoobarUnavailable, MCPError) as e:
            log.info("foobar2000 library index not loaded: %s", e)
        except Exception:
            log.exception("foobar2000 library index failed")

    def artist_words(self, limit: int = ARTIST_WORDS_MAX) -> list[str]:
        """Most common library artists (speech biasing). Cached on disk, so known at startup."""
        return list(self._artist_words[:limit])

    @staticmethod
    def _words_path() -> Path:
        return paths.CACHE / "foobar_artists.json"

    def _load_words(self) -> list[str]:
        try:
            d = json.loads(self._words_path().read_text(encoding="utf-8"))
            return [str(w) for w in d.get("artists", [])][:ARTIST_WORDS_MAX]
        except Exception:
            return []

    def _save_words(self, words: list[str]) -> None:
        try:
            p = self._words_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"artists": words, "ts": time.time()}, ensure_ascii=False), encoding="utf-8")
        except Exception:
            log.debug("could not save foobar artist words", exc_info=True)

    # ------------------------------------------------------------------ hub commands
    async def _cmd_status(self, data: dict | None = None, client=None) -> dict:
        """Probe without launching anything (cheap when already connected)."""
        if not (self._client and self._client.connected):
            try:
                await self.client(autostart=False)
            except FoobarUnavailable:
                pass
        return self.status

    async def _cmd_test(self, data: dict | None = None, client=None) -> dict:
        out: dict = {"ok": False}
        try:
            c = await self.client(autostart=bool((data or {}).get("autostart")), force=True)
            total, _ = await self.search("ALL", limit=1)
            vol = await self.volume()
            out.update(ok=True, server=c.server_info, library_tracks=total,
                       volume_db=vol.get("volume_db"), muted=vol.get("is_muted"))
            self._schedule_library(force=True)
        except FoobarUnavailable as e:
            out["error"] = str(e)
        except MCPError as e:
            out["error"] = f"foobar2000 answered with an error: {e}"
        out["status"] = self.status
        return out

