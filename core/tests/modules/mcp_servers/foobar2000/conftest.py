"""Fake foo_ai MCP server (legacy HTTP+SSE, like foobar2000's component) + a fake Core.

FooState simulates foobar2000: a library, playlists (by GUID) with active/playing flags, the
now-playing track, volume, and a mini evaluator for the query subset Connor sends
(`%f% IS "v"`, `%f% HAS "v"`, `* HAS "v"`, AND/OR/NOT, parentheses, SORT BY ignored).
Every tools/call is logged with the active playlist at that moment.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp import web

CORE = Path(__file__).resolve().parents[3]
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from connor.config import SettingsStore  # noqa: E402
from fake_mcp import FakeMCPServer, RpcError, ToolError  # noqa: E402
from connor.tools import load_all  # noqa: E402


# --------------------------------------------------------------------------- query evaluator
class QueryError(Exception):
    pass


_TOK = re.compile(r'\s*(%[^%]+%|\*|"[^"]*"|\(|\)|[^\s()"]+)')


def _tokens(q: str) -> list[str]:
    out, pos = [], 0
    q = q.strip()
    while pos < len(q):
        m = _TOK.match(q, pos)
        if not m:
            raise QueryError("Invalid filter expression")
        out.append(m.group(1))
        pos = m.end()
    return out


def compile_query(q: str):
    q = (q or "").strip()
    q = re.split(r"\s+SORT\s+(?:ASCENDING\s+|DESCENDING\s+)?BY\s+", q, maxsplit=1)[0]
    if q in ("", "ALL"):
        return lambda t: True
    toks = _tokens(q)
    pos = [0]

    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else None

    def take():
        t = peek()
        pos[0] += 1
        return t

    def cond():
        t = take()
        if t == "(":
            e = expr()
            if take() != ")":
                raise QueryError("Invalid filter expression")
            return e
        if t == "NOT":
            inner = cond()
            return lambda tr: not inner(tr)
        field, op, val = t, take(), take()
        if field is None or op not in ("IS", "HAS") or val is None:
            raise QueryError("Invalid filter expression")
        if field.startswith("$"):
            raise QueryError("Invalid filter expression")
        v = val.strip('"').lower()
        if field == "*":
            def get(tr):
                return [str(x).lower() for x in tr.values()]
        else:
            name = field.strip("%")

            def get(tr):
                return [str(tr.get(name, "")).lower()]
        if op == "IS":
            return lambda tr: any(x == v for x in get(tr))
        return lambda tr: any(v in x for x in get(tr))

    def term():
        e = cond()
        while peek() == "AND":
            take()
            r = cond()
            e = (lambda a, b: lambda tr: a(tr) and b(tr))(e, r)
        return e

    def expr():
        e = term()
        while peek() == "OR":
            take()
            r = term()
            e = (lambda a, b: lambda tr: a(tr) or b(tr))(e, r)
        return e

    f = expr()
    if peek() is not None:
        raise QueryError("Invalid filter expression")
    return f


# --------------------------------------------------------------------------- foobar simulation
def T(path, artist=None, title=None, album=None, genre=None, **kw):
    d = {"path": path}
    for k, v in (("artist", artist), ("title", title), ("album", album), ("genre", genre)):
        if v is not None:
            d[k] = v
    d.update(kw)
    return d


DEFAULT_LIBRARY = [
    T("file://E:\\m\\Queen - Bohemian Rhapsody.flac", "Queen", "Bohemian Rhapsody", "A Night at the Opera", "Rock"),
    T("file://E:\\m\\Queen - Somebody to Love.flac", "Queen", "Somebody to Love", "A Day at the Races", "Rock"),
    T("file://E:\\m\\Queen - Killer Queen.flac", "Queen", "Killer Queen", "Sheer Heart Attack", "Rock"),
    T("file://E:\\m\\Daft Punk - One More Time.mp3", "Daft Punk", "One More Time", "Discovery", "House"),
    T("file://E:\\m\\Daft Punk - Aerodynamic.mp3", "Daft Punk", "Aerodynamic", "Discovery", "House"),
    T("file://E:\\m\\Daft Punk - Around the World.mp3", "Daft Punk", "Around the World", "Homework", "House"),
    T("file://E:\\m\\DAFT PUNK - ONE MORE TIME (WINK EDIT).mp3", "wink", "DAFT PUNK - ONE MORE TIME (WINK EDIT)"),
    T("file://E:\\m\\untagged\\Skylar Spence - Fiona Coyne.mp3"),
    T("file://E:\\m\\Adele - Hello.mp3", "Adele", "Hello", "25", "Pop"),
    T("file://E:\\m\\Lionel Richie - Hello.mp3", "Lionel Richie", "Hello", "Can't Slow Down", "Soul"),
    T("file://E:\\m\\Ben E. King - Stand by Me.mp3", "Ben E. King", "Stand by Me", "Don't Play That Song!", "Soul"),
    T("file://E:\\m\\Tycho - Awake.mp3", "Tycho", "Awake", "Awake", "Chillwave"),
    T("file://E:\\m\\Tycho - Dive.mp3", "Tycho", "Dive", "Dive", "Chillwave"),
]

GUID_USER1 = "A745097B-4892-4764-9C73-4A63CA079673"
GUID_USER2 = "1455876E-280F-49A1-B7D2-4BDC732AE3A3"


class FooState:
    def __init__(self, library=None, playlists=None):
        self.library = [dict(t) for t in (library if library is not None else DEFAULT_LIBRARY)]
        self.playlists = playlists if playlists is not None else [
            {"guid": GUID_USER1, "name": "Chill Vibes", "items": [self.library[11]["path"], self.library[12]["path"]]},
            {"guid": GUID_USER2, "name": "Workout Mix", "items": [self.library[0]["path"], self.library[5]["path"],
                                                                 self.library[4]["path"]]},
        ]
        self.active = self.playlists[0]["guid"] if self.playlists else None
        self.playing: str | None = None
        self.now: tuple[str, int] | None = None       # (playlist guid, index)
        self.is_playing = False
        self.volume_db = -10.0
        self.muted = False
        self.calls: list[tuple[str, dict, str | None]] = []   # (tool, args, active guid at call time)
        self.delays: dict[str, float] = {}
        self.errors: dict[str, str] = {}

    # helpers
    def pl(self, guid):
        return next((p for p in self.playlists if p["guid"].upper() == str(guid).upper()), None)

    def by_name(self, name):
        return next((p for p in self.playlists if p["name"] == name), None)

    def track(self, path):
        return next((t for t in self.library if t["path"] == path), {"path": path})

    def tool_names(self):
        return [c[0] for c in self.calls]

    def _fields(self, t, fields):
        out = {}
        for f in fields:
            if f == "path":
                out["path"] = t["path"]
            elif f == "duration_seconds":
                out[f] = 200.0
            elif f in t:
                out[f] = t[f]
        return out

    def _list(self, items, args):
        fields = args.get("fields") or ["path", "artist", "title", "album"]
        try:
            pred = compile_query(args.get("query") or "")
        except QueryError as e:
            raise ToolErr(f"Invalid search query: {e}")
        hits = [t for t in items if pred(t)]
        off, lim = int(args.get("offset", 0)), int(args.get("limit", 50))
        page = [self._fields(t, fields) for t in hits[off:off + lim]]
        return len(hits), page

    # tools
    def call(self, name, args):
        self.calls.append((name, dict(args), self.active))
        if name in self.errors:
            raise ToolErr(self.errors[name])
        fn = getattr(self, "t_" + name, None)
        if fn is None:
            raise RpcErr(-32601, f"Tool not found: {name}")
        return fn(args)

    def t_list_library(self, a):
        total, page = self._list(self.library, a)
        return f"Total tracks: {total}, Returned tracks: {len(page)}, tracks: {json.dumps(page)}"

    def t_list_playlists(self, a):
        return json.dumps([{"guid": p["guid"], "name": p["name"], "track_count": len(p["items"]),
                            "last_modified": "Before startup", "active": p["guid"] == self.active,
                            "playing": p["guid"] == self.playing} for p in self.playlists])

    def t_list_playlist(self, a):
        p = self.pl(a["playlist_guid"])
        if p is None:
            raise RpcErr(-32602, "Playlist not found")
        total, page = self._list([self.track(x) for x in p["items"]], a)
        idx = self.now[1] if self.now and self.now[0] == p["guid"] else -1
        path = p["items"][idx] if idx >= 0 else "None"
        return (f"Name: {p['name']}, Playing?: {'Yes' if self.playing == p['guid'] else 'No'}, Active? "
                f"{'Yes' if self.active == p['guid'] else 'No'}, Current focused track: {path} (index {idx}), "
                f"Total tracks: {total}, Returned tracks: {len(page)}, tracks: {json.dumps(page)}")

    def t_list_current_track(self, a):
        if not self.now:
            return "No track is currently selected"
        p = self.pl(self.now[0])
        t = self.track(p["items"][self.now[1]])
        d = self._fields(t, a.get("fields") or ["path", "artist", "title", "album", "duration_seconds"])
        d["is_playing"] = self.is_playing
        d["position_seconds"] = 12.5
        return f"current track: {json.dumps(d)}"

    def t_add_tracks(self, a):
        p = self.pl(self.active)
        idx = int(a.get("index", len(p["items"])))
        idx = min(max(idx, 0), len(p["items"]))
        uris = list(a["uris"])
        p["items"][idx:idx] = uris
        if self.now and self.now[0] == p["guid"] and self.now[1] >= idx:
            self.now = (p["guid"], self.now[1] + len(uris))
        return f"Added {len(uris)} tracks to the active playlist (0 failed) starting at index {idx}"

    def t_remove_all_tracks(self, a):
        p = self.pl(self.active)
        p["items"].clear()
        if self.now and self.now[0] == p["guid"]:
            self.now = None
            self.is_playing = False
        return "Removed all tracks from the active playlist"

    def t_remove_tracks(self, a):
        p = self.pl(self.active)
        drop = set(int(i) for i in a["track_indices"])
        p["items"] = [x for i, x in enumerate(p["items"]) if i not in drop]
        return f"Removed {len(drop)} tracks from the playlist (0 failed)"

    def t_move_tracks(self, a):
        p = self.pl(self.active)
        p["items"] = [p["items"][int(i)] for i in a["order"]]
        return "Reordered tracks in the active playlist"

    def t_set_active_playlist(self, a):
        if self.pl(a["playlist_guid"]) is None:
            raise RpcErr(-32602, "Playlist not found")
        self.active = self.pl(a["playlist_guid"])["guid"]
        return "Active playlist set successfully"

    def t_set_playing_playlist(self, a):
        if self.pl(a["playlist_guid"]) is None:
            raise RpcErr(-32602, "Playlist not found")
        self.active = self.playing = self.pl(a["playlist_guid"])["guid"]
        return "Playing playlist set successfully"

    def t_set_playback_state(self, a):
        if not self.now:
            p = self.pl(self.active)
            if not p["items"]:
                raise RpcErr(-32602, "Active playlist is empty, cannot start playback")
            self.now, self.playing, self.is_playing = (p["guid"], 0), p["guid"], True
        else:
            self.is_playing = bool(a["state"])
        return "Playback started" if a["state"] else "Playback paused"

    def t_play_at_index(self, a):
        p = self.pl(self.active)
        i = int(a["index"])
        if i >= len(p["items"]):
            raise RpcErr(-32602, "Index out of bounds")
        self.now, self.playing, self.is_playing = (p["guid"], i), p["guid"], True
        return f"Playing track at index {i}"

    def t_create_playlist(self, a):
        g = str(uuid.uuid4()).upper()
        self.playlists.append({"guid": g, "name": a["name"], "items": []})
        return f"Created new playlist with name '{a['name']}' and guid {{{g}}}"

    def t_rename_playlist(self, a):
        self.pl(a["playlist_guid"])["name"] = a["new_name"]
        return f"Renamed playlist '{a['playlist_guid']}' to '{a['new_name']}'"

    def t_delete_playlist(self, a):
        p = self.pl(a["playlist_guid"])
        self.playlists.remove(p)
        return f"Deleted playlist '{a['playlist_guid']}'"

    def t_get_volume(self, a):
        return json.dumps({"uri": "volume://.", "volume_db": self.volume_db, "is_muted": self.muted,
                           "text": f"Volume: {self.volume_db} dB"})

    def t_set_volume(self, a):
        self.volume_db = float(a["volume_db"])
        return f"Volume set to {self.volume_db} dB"

    def t_toggle_mute(self, a):
        self.muted = not self.muted
        return f"Volume {'muted' if self.muted else 'unmuted'}"


class ToolErr(Exception):
    pass


class RpcErr(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


TOOLS = ["list_library", "list_playlists", "list_playlist", "list_current_track", "add_tracks", "remove_tracks",
         "remove_all_tracks", "move_tracks", "set_active_playlist", "set_playing_playlist", "set_playback_state",
         "play_at_index", "set_focus", "create_playlist", "rename_playlist", "delete_playlist", "set_volume",
         "toggle_mute", "get_volume"]


# --------------------------------------------------------------------------- the MCP SSE server
class FakeFooServer(FakeMCPServer):
    """foo_ai: the generic fake MCP server (tests/modules/fake_mcp.py) on its legacy HTTP+SSE
    transport (GET /sse -> `endpoint` event; POST /message -> 202, answers on the stream), backed
    by the FooState library/playlists."""

    def __init__(self, state: FooState | None = None):
        super().__init__(tools=[{"name": n, "description": n, "inputSchema": {"type": "object"}} for n in TOOLS],
                         handler=self._call, server_info={"name": "foo_ai", "version": "1.0.0"})
        self.state = state or FooState()
        self.methods: list[str] = []
        self.extra_text: dict[str, str] = {}     # tool -> forced result text

    @property
    def url(self) -> str:
        return self.sse_url

    def forget_sessions(self) -> None:
        self.sessions.clear()

    def on_message(self, msg: dict) -> None:
        self.methods.append(msg.get("method"))

    async def _call(self, name: str, args: dict):
        delay = self.state.delays.get(name, 0)
        if delay:
            await asyncio.sleep(delay)
        try:
            text = self.extra_text[name] if name in self.extra_text else self.state.call(name, args)
        except ToolErr as e:
            raise ToolError(str(e)) from None
        except RpcErr as e:
            raise RpcError(str(e), e.code) from None
        return [{"type": "text", "text": text}]


# --------------------------------------------------------------------------- fake core
class FakeHub:
    def __init__(self):
        self.cards: list[tuple[str, dict]] = []
        self.commands: dict = {}
        self.handlers = self.commands               # the mcp_servers service removes commands from here
        self.events: list[tuple[str, dict]] = []
        self.confirms: list[tuple[str, str]] = []
        self.confirm_answer = True
        self.loop = None

    def command(self, name):
        def deco(fn):
            self.commands[name] = fn
            return fn
        return deco

    def on_event(self, fn):
        pass

    async def emit(self, type, data=None):
        self.events.append((type, data or {}))

    def emit_threadsafe(self, type, data=None):
        self.events.append((type, data or {}))

    async def card(self, kind, data, turn_id=None):
        json.dumps(data)
        self.cards.append((kind, data))
        return f"c{len(self.cards)}"

    async def confirm(self, title, detail="", kind="generic", **kw):
        self.confirms.append((title, detail))
        return self.confirm_answer

    async def notify(self, *a, **kw):
        pass

    def kinds(self):
        return [k for k, _ in self.cards]


class FakeCore:
    def __init__(self, tmp: Path):
        self.hub = FakeHub()
        self.settings = SettingsStore(tmp / "settings.json")
        self.services: dict = {}
        self.service_errors: dict = {}
        self.http = None
        self.port = 0
        self.token = "t"
        self.hosts: list = []

    def file_url(self, path):
        return f"http://test/{Path(path).name}"


@pytest.fixture(autouse=True)
def _cache(tmp_path, monkeypatch):
    from connor import paths
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(paths, "DATA", tmp_path / "data")
    load_all()


@pytest_asyncio.fixture
async def foo():
    srv = await FakeFooServer().start()
    yield srv
    await srv.stop()


@pytest_asyncio.fixture
async def core(tmp_path):
    c = FakeCore(tmp_path)
    c.hub.loop = asyncio.get_running_loop()
    yield c
    for host in c.hosts:
        await host.stop()


SERVER = "foobar2000"


async def make_service(core, url, running=True, launcher=None, launch_wait_s=1.0, enabled=True, confirm="all", **isettings):
    """The real mcp_servers service with one foobar2000 server entry -> the integration's
    "music" service (process checks / launcher replaced for the test)."""
    from connor.modules.mcp_servers.service import MCPServersService
    core.settings.update({"modules": {"mcp_servers": {"servers": [
        {"name": SERVER, "url": url, "transport": "sse", "enabled": enabled, "integration": "foobar2000", "confirm": confirm,
         "integration_settings": isettings}]}}})
    host = MCPServersService(core)
    core.services["mcp_servers"] = host
    core.hosts.append(host)
    await host.start()
    svc = core.services.get("music")
    if svc is not None:
        svc._is_running = lambda: running
        svc._launcher = launcher or (lambda: False)
        svc.launch_wait_s = launch_wait_s
    return svc


def set_integration(core, **patch):
    srv = core.settings.s.modules.section("mcp_servers").servers[0].model_dump()
    srv["integration_settings"].update(patch)
    core.settings.update({"modules": {"mcp_servers": {"servers": [srv]}}})


@pytest_asyncio.fixture
async def svc(core, foo):
    s = await make_service(core, foo.url)
    yield s


async def call(core, _tool, **args):
    from connor.tools.base import registry
    return await registry.call(core, _tool, args, turn_id="t1")


def text_of(res) -> str:
    return "\n".join(b["text"] for b in res.blocks if b.get("type") == "text")


def free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p
