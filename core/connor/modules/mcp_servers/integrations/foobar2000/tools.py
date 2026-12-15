"""Music tools for foobar2000 (through the "music" service, service.py in this integration).
They are collected in TOOLS and registered only while the integration is attached.

Curated, high-level tools instead of foo_ai's 19 raw ones:
music_play, music_play_playlist, music_search, music_now_playing, music_playback,
music_volume, music_playlists, and the deferred escape hatch foobar_raw (destructive raw
calls are confirm-gated).

Requests come from speech, so names are matched in tiers (exact tags -> phrase anywhere,
including file names of untagged files -> every word -> sound-alike match against a cached
library index). When it isn't clear what was meant, nothing plays and a "Did you mean"
list goes back to the model. Everything Connor queues goes into its own playlist
(the server entry's integration_settings.playlist); the music_* tools only ever start the user's
playlists, never edit them. foobar_raw can: deleting or renaming a playlist asks, removing or
reordering tracks asks unless Connor's playlist is active, and every other raw call runs without
asking, including add_tracks into the active playlist, which may be one of the user's. Whether
those questions are asked is the foobar2000 server entry's own Confirm (the MCP servers list):
Ask for every call or Ask unless read-only ask; Don't ask runs them.
"""
from __future__ import annotations

import asyncio
import logging
import math
import random
import re
from dataclasses import dataclass, field

from ..... import names
from .....mcp_client import MCPError, MCPToolError
from . import library as L
from .service import FoobarUnavailable
from .....tools.base import ToolContext, ToolResult
from ..base import ToolSet

log = logging.getLogger(__name__)

TOOLS = ToolSet()
tool = TOOLS.tool

MAX_COLLECTION = L.MAX_COLLECTION
SOURCE = "foobar2000"


def _svc(ctx: ToolContext):
    return ctx.service("music")


NO_SERVICE = ToolResult.error("The foobar2000 music service isn't running in Connor.")


def _fail(e: Exception) -> ToolResult:
    if isinstance(e, FoobarUnavailable):
        return ToolResult.error(str(e))
    return ToolResult.error(f"foobar2000 reported an error: {e}")


async def _card(ctx: ToolContext, info: dict, state: str, **extra) -> None:
    data = {"title": info.get("title") or "Unknown track", "artist": info.get("artist") or "",
            "album": info.get("album") or "", "state": state, "source": SOURCE}
    data.update({k: v for k, v in extra.items() if v is not None})
    if info.get("path") and "cover_url" not in data:
        try:
            from . import art
            cover = await asyncio.wait_for(ctx.run_sync(art.find_art, str(info["path"])), 4.0)
            if cover is not None:
                data["cover_url"] = ctx.file_url(cover)
        except Exception:
            log.debug("album art lookup failed", exc_info=True)
    try:
        await ctx.card("music_track", data)
    except Exception:
        log.debug("music card failed", exc_info=True)


def _fmt_time(s) -> str:
    try:
        s = int(float(s))
    except (TypeError, ValueError):
        return ""
    return f"{s // 60}:{s % 60:02d}"


# --------------------------------------------------------------------------- finding music
@dataclass
class Found:
    kind: str = "none"            # track | artist | album | genre | matches | ambiguous | none
    tracks: list[dict] = field(default_factory=list)
    total: int = 0
    label: str = ""
    heard: str = ""               # set when the match was a sound-alike guess
    options: list[str] = field(default_factory=list)
    hits: list[dict] = field(default_factory=list)   # every hit of the winning tier (search)


def _label(kind: str, sel: list[dict], q: str) -> str:
    if kind == "artist":
        nq = names.norm(q)
        arts = [i["artist"] for i in sel if i.get("artist") and nq in names.norm(i["artist"])]
        if arts:
            return max(set(arts), key=arts.count)
    if kind == "album" and sel and sel[0].get("album"):
        return f"the album {sel[0]['album']}"
    if kind == "genre" and sel and sel[0].get("genre"):
        return sel[0]["genre"]
    return q


FUZZY_TRACK_MIN = 0.85      # a sound-alike guess at a song title must be this close to auto-play


async def find(svc, query: str, kind: str = "auto", artist: str | None = None,
               autostart: bool = False, fuzzy: bool = True) -> Found:
    q, hint = L.clean_query(query)
    if not q:
        return Found()
    if kind == "auto" and hint in ("artist", "album", "track"):
        kind = hint
    for tier in L.plan(q, kind, artist):
        try:
            total, hits = await svc.search(tier.query, limit=MAX_COLLECTION, autostart=autostart)
        except MCPToolError as e:
            log.info("foobar query %r rejected: %s", tier.query, e)
            continue
        if not hits:
            continue
        infos = [L.track_info(h) for h in hits]
        k, sel = L.interpret(tier, infos, q)
        if k == "none":
            continue
        if k == "track":
            title = tier.title or q
            amb = L.ambiguous_titles(sel, title, tier.artist) if tier.level == "exact" else []
            if amb:
                return Found("ambiguous", options=amb, hits=infos, total=total)
            best = L.best_track(sel, title, tier.artist)
            return Found("track", [best], 1, L.spoken(best), hits=infos)
        n = total if len(sel) == len(infos) else len(sel)
        return Found(k, sel, n, _label(k, sel, q), hits=infos)
    if not fuzzy:
        return Found()
    # nothing literal: sound-alike match against the cached library
    idx = await svc.library()
    if idx is None:
        return Found()
    chosen, options, score = await asyncio.to_thread(idx.fuzzy, q, kind, artist or "")
    if chosen is not None and chosen.kind == "track" and score < FUZZY_TRACK_MIN:
        # 'bohemian rhapsody' (not in the library) must not quietly become 'Bone Rhapsody'
        chosen, options = None, [chosen] + [o for o in options if o is not chosen]
    if chosen is None:
        return Found("ambiguous", options=[o.label for o in options]) if options else Found()
    heard = "" if score >= names.SURE else q
    if chosen.kind == "track":
        best = L.best_track(chosen.tracks, chosen.name, chosen.artist)
        return Found("track", [best], 1, L.spoken(best), heard, hits=list(chosen.tracks))
    # an artist/album/genre: ask foobar2000 again with the real name (remixes, untagged files)
    again = await find(svc, chosen.name, chosen.kind, None, autostart=autostart, fuzzy=False)
    if again.tracks and again.kind != "ambiguous":
        again.heard = heard
        return again
    sel = sorted(chosen.tracks, key=lambda i: (names.norm(i.get("album") or ""), i.get("path") or ""))
    label = chosen.label if chosen.kind != "genre" else chosen.name
    return Found(chosen.kind, sel[:MAX_COLLECTION], len(sel), label, heard, hits=sel)


# --------------------------------------------------------------------------- tools
@tool(
    name="music_play",
    description=(
        "Play music from the user's foobar2000 library: a song ('play Bohemian Rhapsody'), an artist ('play "
        "some Daft Punk'), an album or a genre. Pass the words as heard - names are matched against the "
        "library tolerantly (tags, file names, sound-alikes for speech mishearings); if it's unclear it plays "
        "nothing and returns 'Did you mean ...' options - ask the user. mode: 'now' (default) replaces what "
        "Connor queued and plays it, 'next' plays it after the current song, 'add' appends to the queue. "
        "Artists/genres play up to 200 tracks shuffled (albums in order) unless shuffle is given. Uses "
        "Connor's own foobar2000 playlist; the user's playlists are never changed. Starts foobar2000 if needed. "
        "For a named playlist of the user's use music_play_playlist."),
    params={"type": "object", "properties": {
        "query": {"type": "string", "description": "What to play, as the user said it (song, artist, album or genre)."},
        "mode": {"type": "string", "enum": ["now", "next", "add"]},
        "kind": {"type": "string", "enum": ["auto", "track", "artist", "album", "genre"],
                 "description": "What the query names, if clear (default auto)."},
        "artist": {"type": "string", "description": "The artist, when the user named a song AND its artist."},
        "shuffle": {"type": "boolean", "description": "Shuffle a collection (default: yes for artist/genre)."}},
        "required": ["query"]},
    category="media",
    eager=True,
)
async def music_play(ctx: ToolContext, query: str, mode: str = "now", kind: str = "auto",
                     artist: str | None = None, shuffle: bool | None = None) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NO_SERVICE
    if mode not in ("now", "next", "add"):
        return ToolResult.error("mode must be now, next or add.")
    if kind not in ("auto", "track", "artist", "album", "genre"):
        return ToolResult.error("kind must be auto, track, artist, album or genre.")
    try:
        f = await find(svc, query, kind, artist, autostart=True)
        if f.kind == "ambiguous":
            return ToolResult.text(names.did_you_mean(f.options, query, "music in the foobar2000 library"))
        if not f.tracks:
            return ToolResult.text(f"Nothing in the foobar2000 library matches '{query}'. Nothing was played.")
        tracks = f.tracks
        do_shuffle = shuffle if shuffle is not None else f.kind in ("artist", "genre", "matches")
        if do_shuffle and len(tracks) > 1:
            tracks = L.shuffled(tracks)
        uris = [t["path"] for t in tracks if t.get("path")][:MAX_COLLECTION]
        res = await svc.play_tracks(uris, mode)
    except (FoobarUnavailable, MCPError) as e:
        return _fail(e)
    first = tracks[0]
    if f.kind == "track":
        what = L.spoken(first)
    else:
        what = f"{f.label} ({res['added']} track{'s' if res['added'] != 1 else ''}{', shuffled' if do_shuffle else ''})"
    done = res["mode"]
    text = {"now": f"Playing {what}.", "next": f"Up next: {what}.", "add": f"Added {what} to the queue."}[done]
    if f.kind != "track" and done == "now":
        text += f" First up: {L.spoken(first)}."
    if res.get("note") == "other_playlist_playing":
        text += (" Another playlist is playing, so it went into Connor's playlist and plays when that one is "
                 "started (say 'play it now' to switch).")
    if f.heard:
        text += f" (Heard '{f.heard}'.)"
    if res.get("failed"):
        text += f" {res['failed']} file(s) couldn't be added."
    await _card(ctx, first, "playing" if done == "now" else "queued",
                queued=res["added"], what=None if f.kind == "track" else f.label,
                playlist=(svc.cfg.playlist or "Connor"), mode=done)
    return ToolResult.text(text)


def _clean_playlist_name(name: str) -> str:
    n = re.sub(r"\s+", " ", L.nfkc(name)).strip()
    n = re.sub(r"^(?:(?:play|put on|start)\s+)?(?:my|the)\s+", "", n, flags=re.I)
    return re.sub(r"\s+play\s*list$|\s+playlist$", "", n, flags=re.I).strip() or n


@tool(
    name="music_play_playlist",
    description=(
        "Play one of the user's own foobar2000 playlists by name ('put on my chill playlist'). Name matching "
        "tolerates speech mishearings; if unclear it returns 'Did you mean ...' options. shuffle=true starts at "
        "a random track (the playlist itself is not reordered)."),
    params={"type": "object", "properties": {
        "name": {"type": "string", "description": "Playlist name as the user said it."},
        "shuffle": {"type": "boolean"}}, "required": ["name"]},
    category="media",
)
async def music_play_playlist(ctx: ToolContext, name: str, shuffle: bool = False) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NO_SERVICE
    want = _clean_playlist_name(name)
    try:
        pls = await svc.playlists(autostart=True)
        ranked = names.rank(want, pls, lambda p: [L.nfkc(str(p.get("name") or ""))])
        chosen, options = names.decide(ranked, same=lambda a, b: names.norm(L.nfkc(a["name"])) == names.norm(L.nfkc(b["name"])))
        if chosen is None and options:
            return ToolResult.text(names.did_you_mean([str(p["name"]) for p in options], name, "playlist"))
        if chosen is None:
            avail = ", ".join(str(p.get("name")) for p in pls[:15]) or "none"
            return ToolResult.text(f"No foobar2000 playlist matches '{name}'. Playlists: {avail}.")
        count = int(chosen.get("track_count") or 0)
        if count <= 0:
            return ToolResult.text(f"The playlist '{chosen['name']}' is empty.")
        await svc.call("set_playing_playlist", {"playlist_guid": chosen["guid"]})
        idx = random.randrange(count) if shuffle else 0
        await svc.call("play_at_index", {"index": idx})
        cur = await svc.current()
    except (FoobarUnavailable, MCPError) as e:
        return _fail(e)
    score = next((s for s, p in ranked if p is chosen), 1.0)
    text = f"Playing your playlist {chosen['name']}" + (" from a random track" if shuffle else "") + "."
    if cur:
        info = L.track_info(cur)
        text += f" Now: {L.spoken(info)}."
        await _card(ctx, info, "playing", playlist=str(chosen["name"]), queued=count)
    if score < names.SURE:
        text += f" (Heard '{name}'.)"
    return ToolResult.text(text)


@tool(
    name="music_search",
    description=("Search the user's foobar2000 music library without playing anything: returns compact "
                 "'artist - title (album)' matches and the total. Tolerates speech mishearings."),
    params={"type": "object", "properties": {
        "query": {"type": "string"},
        "kind": {"type": "string", "enum": ["auto", "track", "artist", "album", "genre"]},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, "required": ["query"]},
    category="media",
)
async def music_search(ctx: ToolContext, query: str, kind: str = "auto", limit: int = 10) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NO_SERVICE
    limit = max(1, min(50, int(limit or 10)))
    try:
        f = await find(svc, query, kind if kind in ("auto", "track", "artist", "album", "genre") else "auto")
    except (FoobarUnavailable, MCPError) as e:
        return _fail(e)
    if f.kind == "ambiguous" and not f.hits:
        return ToolResult.text(names.did_you_mean(f.options, query, "music in the foobar2000 library"))
    hits = f.hits or f.tracks
    if not hits:
        return ToolResult.text(f"Nothing in the foobar2000 library matches '{query}'.")
    seen, lines = set(), []
    for i in hits:
        ln = L.line(i)
        if ln.casefold() not in seen:
            seen.add(ln.casefold())
            lines.append(ln)
    total = max(f.total, len(hits))
    try:
        await ctx.card("list", {"title": f"Library: {query}", "items": lines[:limit]})
    except Exception:
        pass
    text = f"{total} match{'es' if total != 1 else ''} for '{query}'" + (f" (heard as {f.label})" if f.heard else "")
    text += ": " + "; ".join(lines[:limit])
    if f.kind == "ambiguous":
        text += " (Several different songs match - ask which one if the user wants to play it.)"
    return ToolResult.text(text)


async def _generic_now_playing() -> str:
    try:
        from .....tools.pc import media
        r = await asyncio.to_thread(media.gsmtc_sync, None)
        sessions = [s for s in [r.get("current")] + list(r.get("others") or []) if s]
        sessions = [s for s in sessions if "foobar" not in str(s.get("app", "")).lower()]
        if sessions:
            return "Elsewhere: " + "; ".join(media.describe(s) for s in sessions[:3])
    except Exception:
        log.debug("GSMTC unavailable", exc_info=True)
    return ""


@tool(
    name="music_now_playing",
    description=("What's playing in foobar2000 right now (title, artist, album, position, playing/paused); "
                 "shows a now-playing card. Also mentions media playing in other apps if foobar2000 is idle. Read-only."),
    category="media",
    eager=True,
)
async def music_now_playing(ctx: ToolContext) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NO_SERVICE
    try:
        cur = await svc.current()
    except (FoobarUnavailable, MCPError) as e:
        other = await _generic_now_playing()
        return ToolResult.text(f"{e} {other}".strip())
    if not cur:
        other = await _generic_now_playing()
        return ToolResult.text(("foobar2000 isn't playing anything. " + other).strip())
    info = L.track_info(cur)
    state = "playing" if cur.get("is_playing") else "paused"
    pos, dur = _fmt_time(cur.get("position_seconds")), _fmt_time(cur.get("duration_seconds"))
    text = f"{'Playing' if state == 'playing' else 'Paused'}: {L.spoken(info)}"
    if info.get("album"):
        text += f", from {info['album']}"
    if pos and dur:
        text += f" ({pos} of {dur})"
    await _card(ctx, info, state, position=pos or None, duration=dur or None)
    return ToolResult.text(text + ".")


@tool(
    name="music_playback",
    description=("Control foobar2000 playback: play/resume, pause, toggle, next, previous, stop. If foobar2000 "
                 "isn't running, pause falls back to pausing any media on the PC."),
    params={"type": "object", "properties": {
        "action": {"type": "string", "enum": ["play", "pause", "toggle", "next", "previous", "stop"]}},
        "required": ["action"]},
    category="media",
    eager=True,
)
async def music_playback(ctx: ToolContext, action: str) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NO_SERVICE
    if action not in ("play", "pause", "toggle", "next", "previous", "stop"):
        return ToolResult.error("action must be play, pause, toggle, next, previous or stop.")
    if action in ("next", "previous"):
        return await _skip(ctx, svc, action)
    try:
        if action == "toggle":
            cur = await svc.current()
            state = not (cur and cur.get("is_playing"))
        else:
            state = action == "play"
        await svc.call("set_playback_state", {"state": state})
        cur = await svc.current()
    except FoobarUnavailable as e:
        if action in ("pause", "stop"):
            from .....tools.pc import media
            try:
                await asyncio.to_thread(media.gsmtc_sync, "pause")
                return ToolResult.text(f"{e} Paused other media on the PC instead.")
            except Exception:
                pass
        return _fail(e)
    except MCPError as e:
        return _fail(e)
    if cur:
        info = L.track_info(cur)
        st = "playing" if cur.get("is_playing") else "paused"
        await _card(ctx, info, st)
        return ToolResult.text(("Resumed: " if st == "playing" else "Paused: ") + L.spoken(info) + ".")
    return ToolResult.text("Playing." if state else "Paused.")


async def _skip(ctx: ToolContext, svc, action: str) -> ToolResult:
    """next/previous: foo_ai has no skip, so inside Connor's playlist jump by index; otherwise use
    foobar2000's Windows media session, else the media key."""
    try:
        pls = await svc.playlists()
        playing = next((p for p in pls if p.get("playing")), None)
        if playing and svc.is_own(playing.get("guid"), pls):
            cur = await svc.current()
            idx = await svc.current_index(str(playing["guid"]).upper(), cur)
            if idx is not None:
                tgt = idx + (1 if action == "next" else -1)
                count = int(playing.get("track_count") or 0)
                if 0 <= tgt < count:
                    await svc.call("set_active_playlist", {"playlist_guid": playing["guid"]})
                    await svc.call("play_at_index", {"index": tgt})
                    cur = await svc.current()
                    if cur:
                        info = L.track_info(cur)
                        await _card(ctx, info, "playing")
                        return ToolResult.text(f"Now playing {L.spoken(info)}.")
                    return ToolResult.text("Skipped.")
                if action == "next":
                    return ToolResult.text("That was the last song in Connor's queue.")
    except FoobarUnavailable as e:
        return _fail(e)
    except MCPError:
        log.debug("index skip failed", exc_info=True)
    from .....tools.pc import media
    try:
        r = await asyncio.to_thread(media.gsmtc_app_sync, "foobar2000", action)
    except Exception:
        r = None
    if r and r.get("acted"):
        return ToolResult.text(media.describe(r.get("info")))
    await asyncio.to_thread(media.media_key, action)
    return ToolResult.text(f"Sent the {action} media key.")


PCT_EXP = 40.0       # perceptual volume curve: percent = 100 * 10^(dB / 40)


def db_to_pct(db: float) -> int:
    return 0 if db <= -100 else int(round(100 * 10 ** (db / PCT_EXP)))


def pct_to_db(pct: float) -> float:
    return -100.0 if pct <= 0 else min(0.0, PCT_EXP * math.log10(min(100.0, pct) / 100.0))


def parse_level(level: str, current_db: float, step_db: float = 3.0) -> float | None:
    s = str(level or "").strip().lower()
    if not s:
        return None
    if s in ("up", "louder", "higher", "raise", "increase", "+"):
        return min(0.0, current_db + step_db)
    if s in ("down", "quieter", "lower", "softer", "decrease", "-"):
        return max(-100.0, current_db - step_db)
    if s in ("max", "full", "maximum", "100%"):
        return 0.0
    m = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*(%|percent|db|decibels?)?", s)
    if not m:
        return None
    v, unit = float(m.group(1)), (m.group(2) or "")
    if unit.startswith("d"):
        return max(-100.0, min(0.0, (current_db + v) if m.group(1).startswith("+") else v))
    if unit or (0 <= v <= 100 and not m.group(1).startswith("-")):
        return pct_to_db(v)
    return max(-100.0, min(0.0, v))         # a bare negative number = dB


@tool(
    name="music_volume",
    description=("foobar2000's own volume (not the system volume): level 'up' / 'down' (3 dB steps), a "
                 "percent ('50%'), or dB ('-10 dB', 0 = full); and/or mute 'on' / 'off' / 'toggle'. "
                 "Returns old and new level."),
    params={"type": "object", "properties": {
        "level": {"type": "string", "description": "'up', 'down', '40%', '-12 dB', 'max'"},
        "mute": {"type": "string", "enum": ["on", "off", "toggle"]},
        "step_db": {"type": "number", "minimum": 0.5, "maximum": 20}}},
    category="media",
    eager=True,
)
async def music_volume(ctx: ToolContext, level: str | None = None, mute: str | None = None,
                       step_db: float = 3.0) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NO_SERVICE
    if mute not in (None, "on", "off", "toggle"):
        return ToolResult.error("mute must be on, off or toggle.")
    try:
        vol = await svc.volume()
        db0 = float(vol.get("volume_db") or 0.0)
        muted = bool(vol.get("is_muted"))
        if level is None and mute is None:
            return ToolResult.text(f"foobar2000 volume {db_to_pct(db0)}% ({db0:.1f} dB)" + (", muted." if muted else "."))
        target = parse_level(level, db0, float(step_db or 3.0)) if level is not None else None
        if level is not None and target is None:
            return ToolResult.error("level must be up, down, a percent like 40% or dB like -12 dB.")
        if target is not None:
            await svc.call("set_volume", {"volume_db": round(target, 2)})
        want_mute = {"on": True, "off": False, "toggle": not muted}.get(mute or "", None)
        if want_mute is None and target is not None and muted and target > db0:
            want_mute = False                         # 'turn it up' while muted unmutes
        if want_mute is not None and want_mute != muted:
            await svc.call("toggle_mute", {})
        vol = await svc.volume()
    except (FoobarUnavailable, MCPError) as e:
        return _fail(e)
    db1 = float(vol.get("volume_db") or 0.0)
    text = f"foobar2000 volume {db_to_pct(db0)}% -> {db_to_pct(db1)}% ({db1:.1f} dB)"
    if bool(vol.get("is_muted")) != muted or mute:
        text += ", muted" if vol.get("is_muted") else ", unmuted"
    return ToolResult.text(text + ".")


@tool(
    name="music_playlists",
    description="List the user's foobar2000 playlists with track counts and which one is playing. Read-only.",
    category="media",
)
async def music_playlists(ctx: ToolContext) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NO_SERVICE
    try:
        pls = await svc.playlists()
    except (FoobarUnavailable, MCPError) as e:
        return _fail(e)
    if not pls:
        return ToolResult.text("foobar2000 has no playlists.")
    items = [f"{p.get('name')} ({p.get('track_count', 0)} tracks{', playing' if p.get('playing') else ''})" for p in pls]
    try:
        await ctx.card("list", {"title": "foobar2000 playlists", "items": items[:40]})
    except Exception:
        pass
    return ToolResult.text(f"{len(pls)} playlists: " + "; ".join(items[:40]))


# --------------------------------------------------------------------------- raw escape hatch
ALWAYS_CONFIRM = {"delete_playlist", "rename_playlist"}
CONFIRM_UNLESS_OWN = {"remove_all_tracks", "remove_tracks", "move_tracks"}
RAW_MAX_CHARS = 6000


@tool(
    name="foobar_raw",
    description=(
        "Call any foo_ai tool of foobar2000 directly, for things the music_* tools don't cover (create a "
        "playlist, add tracks to a specific playlist, focus a track ...). Tools: list_library{query,limit,offset,"
        "fields}, list_playlists, list_playlist{playlist_guid,query,limit,offset}, list_current_track{fields}, "
        "add_tracks{uris,index} (active playlist), remove_tracks{track_indices}, remove_all_tracks, move_tracks{order}, "
        "set_active_playlist{playlist_guid}, set_playing_playlist{playlist_guid}, set_playback_state{state}, "
        "play_at_index{index}, set_focus{index}, create_playlist{name}, rename_playlist{playlist_guid,new_name}, "
        "delete_playlist{playlist_guid}, set_volume{volume_db}, toggle_mute, get_volume. Queries use foobar2000 "
        "syntax (%artist% HAS \"x\", * HAS \"x\", AND/OR/NOT, SORT BY %date%). Deleting/renaming playlists and "
        "removing/reordering tracks of the user's playlists may ask the user first (their setting)."),
    params={"type": "object", "properties": {
        "tool": {"type": "string"}, "arguments": {"type": "object"}}, "required": ["tool"]},
    category="media",
)
async def foobar_raw(ctx: ToolContext, tool: str, arguments: dict | None = None) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NO_SERVICE
    args = dict(arguments or {})
    name = str(tool or "").strip()
    try:
        if name in ALWAYS_CONFIRM or name in CONFIRM_UNLESS_OWN:
            pls = await svc.playlists()
            if name in ALWAYS_CONFIRM:
                guid = str(args.get("playlist_guid") or "").upper()
                pl = next((p for p in pls if str(p.get("guid", "")).upper() == guid), None)
                if pl is None:
                    return ToolResult.error("No foobar2000 playlist has that GUID - call list_playlists first.")
                title = ("Delete the foobar2000 playlist?" if name == "delete_playlist"
                         else "Rename the foobar2000 playlist?")
                detail = f"Playlist: {pl.get('name')} ({pl.get('track_count', 0)} tracks)"
                if name == "rename_playlist":
                    detail += f"\nNew name: {args.get('new_name')}"
                if svc.asks_first and not await ctx.confirm(title, detail, kind="foobar"):
                    return ToolResult.text("The user declined; nothing was changed.")
            else:
                act = next((p for p in pls if p.get("active")), None)
                own = act is not None and svc.is_own(act.get("guid"), pls)
                if not own:
                    what = {"remove_all_tracks": "Remove ALL tracks from", "remove_tracks": "Remove tracks from",
                            "move_tracks": "Reorder"}[name]
                    detail = f"Playlist: {act.get('name') if act else 'the active playlist'}"
                    if name == "remove_tracks":
                        detail += f"\nTracks: {len(args.get('track_indices') or [])}"
                    if svc.asks_first and not await ctx.confirm(f"{what} the foobar2000 playlist?", detail, kind="foobar"):
                        return ToolResult.text("The user declined; nothing was changed.")
        text = await svc.call(name, args, timeout=30.0)
    except (FoobarUnavailable, MCPError) as e:
        return _fail(e)
    if len(text) > RAW_MAX_CHARS:
        text = text[:RAW_MAX_CHARS] + f" ... [truncated, {len(text)} chars - use a smaller limit]"
    return ToolResult.text(text or "OK")
