"""Song ID module tool: music recognition ("what song is this?") through a Shazam API on RapidAPI.

Supported API variants (picked from `settings.modules.song_id.shazam_host`):

* **apidojo "Shazam"**, host `shazam.p.rapidapi.com` (default, and any other host that
  is not Shazam Core). `POST https://<host>/songs/v2/detect?timezone=..&locale=en-US`,
  body = base64 of raw PCM (44.1 kHz, mono, signed 16-bit little endian) as
  `text/plain`, docs limit "under 500 KB / 3-5 s". If `/songs/v2/detect` answers
  404, `/songs/v3/detect` and then the legacy `/songs/detect` are tried.
* **Shazam Core** (tipsters), host containing `shazam-core`.
  `POST https://<host>/v1/tracks/recognize` as multipart/form-data, field `file` =
  a WAV file (same PCM, so ~375 KB, under the "optimal ~500 KB, max 1 MB" limit).

Both send `X-RapidAPI-Key` / `X-RapidAPI-Host`. Responses are parsed leniently: the classic
Shazam `{matches, track:{title, subtitle, images, hub, sections, url}}` shape (both
variants) and an Apple-Music-like `{data:[{attributes:{name, artistName, ...}}]}` shape.

Audio comes from WASAPI loopback of a playback device ("system": whatever plays on the PC /
in the game) or from a recording device (e.g. a virtual mixer's "Out B1") via `soundcard`, or from
the microphone via voice.audio.MicCapture (shared-mode WASAPI, so it never takes the mic away
from the voice service). The device is the shared "Listen to" setting (`stt.listen_device`, also
used by the live interpreter; see connor/voice/listen.py, which owns capture, device listing,
level probes and the `listen.devices` / `listen.test` hub commands, aliased as `music.devices` /
`music.test_device`). When it's Automatic and the default playback device is silent, every other
playback device is probed in parallel and the loudest one is used.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import wave
from urllib.parse import quote, quote_plus, unquote

import aiohttp
import numpy as np

from ...voice.listen import (  # noqa: F401 - re-exported for callers/tests of this module
    CAPTURE_GRACE_S, CHUNK, MAX_STUCK, PROBE_GRACE_S, PROBE_S, SAMPLE_RATE, SILENCE_RMS, TEST_S,
    CaptureJob, _com_init, _in_thread, _record_mic, _record_sc, _sc_find, _stuck, active_devices,
    capture_audio, dbfs,
    effective_device, list_devices, list_devices_sync, parse_device, probe_loopbacks, rms,
    run_capture, to_mono_float)
from ...tools.base import ToolContext, ToolResult, tool

log = logging.getLogger(__name__)

MAX_B64_BYTES = 500_000                       # request-body budget ("less than 500KB")
MAX_RAW_BYTES = MAX_B64_BYTES // 4 * 3        # 375,000 raw bytes -> base64 is <= 500,000
MAX_SAMPLES = MAX_RAW_BYTES // 2              # 187,500 samples = 4.25 s of 44.1 kHz mono
MIN_SECONDS, MAX_SECONDS = 3.0, 12.0
LISTEN_S = 5.0     # seconds of audio sent when the request names none (not a setting; the tool takes `seconds`)
RETRY_EXTRA_S = 2.0                           # the retry listens a bit longer, sends the loudest window
REQUEST_TIMEOUT_S = 25.0

NO_KEY_MSG = ("No Shazam API key is set. Add your RapidAPI Shazam key in Connor's Keys tab "
              "('Shazam API key'), then ask again.")


class ShazamError(Exception):
    """API failure with a short, user-presentable message. fatal=True: don't retry."""

    def __init__(self, msg: str, fatal: bool = True):
        super().__init__(msg)
        self.fatal = fatal


# --------------------------------------------------------------------------- audio -> PCM
def loudest_window(x: np.ndarray, n: int, step: int = SAMPLE_RATE // 4) -> np.ndarray:
    """The n-sample window with the most energy (music, not the quiet gap before it)."""
    if len(x) <= n:
        return x
    sq = np.concatenate([[0.0], np.cumsum(np.square(x, dtype=np.float64))])
    starts = np.arange(0, len(x) - n + 1, max(1, step))
    if starts[-1] != len(x) - n:
        starts = np.append(starts, len(x) - n)
    energy = sq[starts + n] - sq[starts]
    s = int(starts[int(np.argmax(energy))])
    return x[s:s + n]


def to_pcm16(audio, sr: int, max_samples: int = MAX_SAMPLES) -> bytes:
    """Raw 44.1 kHz mono s16le, trimmed to the loudest `max_samples` window."""
    x = loudest_window(to_mono_float(audio, sr), max_samples)
    return (np.clip(x, -1.0, 1.0) * 32767.0).round().astype("<i2").tobytes()


def pcm_b64(pcm: bytes) -> str:
    b64 = base64.b64encode(pcm).decode("ascii")
    if len(b64) > MAX_B64_BYTES:                      # can't happen with to_pcm16's trim
        raise ValueError(f"audio payload too large ({len(b64)} bytes)")
    return b64


def wav_bytes(pcm: bytes, sr: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)
    return buf.getvalue()


# --------------------------------------------------------------------------- API
def api_variant(host: str) -> str:
    return "core" if "shazam-core" in (host or "").lower() else "apidojo"


def _clean_host(host: str) -> str:
    h = (host or "").strip()
    for p in ("https://", "http://"):
        if h.lower().startswith(p):
            h = h[len(p):]
    return h.strip("/") or "shazam.p.rapidapi.com"


def _tz_name(ctx: ToolContext) -> str:
    """This PC's time zone name."""
    try:
        from tzlocal import get_localzone_name   # optional dependency
        return get_localzone_name() or "UTC"
    except Exception:
        return "UTC"


def _api_message(body: str) -> str:
    try:
        d = json.loads(body)
        if isinstance(d, dict):
            m = d.get("message") or d.get("error") or d.get("detail")
            if isinstance(m, list):
                m = "; ".join(str(x.get("msg", x)) if isinstance(x, dict) else str(x) for x in m)
            if m:
                return str(m)[:160]
    except Exception:
        pass
    return (body or "").strip()[:160]


def map_http_error(status: int, body: str, host: str) -> ShazamError:
    msg = _api_message(body)
    if status == 401:
        return ShazamError("The Shazam API rejected the key (HTTP 401). Check the 'Shazam API key' in "
                           "Connor's Keys tab." + (f" ({msg})" if msg else ""))
    if status == 403:
        return ShazamError(f"The Shazam key isn't allowed to use {host} (HTTP 403"
                           + (f": {msg}" if msg else "") + "). On RapidAPI, subscribe this key to that API "
                           "(a free plan is fine), or change the API host in Song ID in the Advanced tab "
                           "to the API you subscribed to.")
    if status == 429:
        return ShazamError("The Shazam API quota or rate limit is used up (HTTP 429)"
                           + (f": {msg}" if msg else "") + ". Try again later or check your RapidAPI plan.")
    if status == 413:
        return ShazamError("The Shazam API said the audio sample was too large (HTTP 413).")
    if status >= 500:
        return ShazamError(f"The Shazam API is having problems (HTTP {status}). Try again in a bit.", fatal=False)
    return ShazamError(f"Shazam API error (HTTP {status})" + (f": {msg}" if msg else ""))


async def _post(ctx: ToolContext, url: str, *, params=None, data=None, headers=None):
    """-> (status, text). Raises ShazamError on network failure."""
    http = ctx.http
    if http is None:
        raise ShazamError("HTTP session not ready")
    try:
        async with http.post(url, params=params, data=data, headers=headers,
                             timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)) as r:
            return r.status, await r.text()
    except asyncio.TimeoutError as e:
        raise ShazamError("The Shazam API timed out.", fatal=False) from e
    except aiohttp.ClientError as e:
        raise ShazamError(f"Network error talking to the Shazam API: {type(e).__name__}: {e}",
                          fatal=False) from e


def _decode(text: str) -> dict:
    if not (text or "").strip():
        return {}                       # apidojo answers an empty body for unrecognisable audio
    try:
        d = json.loads(text)
    except ValueError as e:
        raise ShazamError(f"The Shazam API returned something that isn't JSON: {text[:80]!r}") from e
    return d if isinstance(d, dict) else {"data": d}


async def recognize(ctx: ToolContext, pcm: bytes, key: str, host: str) -> dict:
    """Send one sample; return the decoded JSON (may contain no match)."""
    host = _clean_host(host)
    headers = {"X-RapidAPI-Key": key, "X-RapidAPI-Host": host, "Accept": "application/json"}
    if api_variant(host) == "core":
        form = aiohttp.FormData()
        form.add_field("file", wav_bytes(pcm), filename="sample.wav", content_type="audio/wav")
        status, text = await _post(ctx, f"https://{host}/v1/tracks/recognize", data=form, headers=headers)
        if status >= 400:
            raise map_http_error(status, text, host)
        return _decode(text)
    body = pcm_b64(pcm)
    params = {"timezone": _tz_name(ctx), "locale": "en-US"}
    headers["Content-Type"] = "text/plain"
    status, text = 404, ""
    for path in ("/songs/v2/detect", "/songs/v3/detect", "/songs/detect"):
        status, text = await _post(ctx, f"https://{host}{path}", params=params, data=body, headers=headers)
        if status not in (404, 410):
            break
        log.info("shazam %s%s -> HTTP %s, trying the next endpoint", host, path, status)
    if status >= 400:
        raise map_http_error(status, text, host)
    return _decode(text)


# --------------------------------------------------------------------------- response parsing
def _find_track(d, depth: int = 0) -> dict | None:
    if not isinstance(d, dict) or depth > 3:
        return None
    t = d.get("track")
    if isinstance(t, dict) and (t.get("title") or isinstance(t.get("attributes"), dict)):
        return t
    if depth and d.get("title") and ("subtitle" in d or "images" in d or "hub" in d):
        return d                                        # a bare track object
    attrs = d.get("attributes")
    if depth and isinstance(attrs, dict) and attrs.get("name"):
        return d                                        # Apple-Music-like resource
    for k in ("result", "results", "data", "response"):
        v = d.get(k)
        if isinstance(v, list):
            v = next((x for x in v if isinstance(x, dict)), None)
        found = _find_track(v, depth + 1)
        if found:
            return found
    return None


def _metadata(track: dict) -> dict:
    out = {}
    for s in track.get("sections") or []:
        if isinstance(s, dict) and s.get("type") == "SONG":
            for m in s.get("metadata") or []:
                if isinstance(m, dict) and m.get("title") and m.get("text"):
                    out[str(m["title"]).lower()] = str(m["text"])
    return out


def _iter_actions(track: dict):
    hub = track.get("hub") or {}
    for a in hub.get("actions") or []:
        yield "hub", a
    for opt in hub.get("options") or []:
        for a in (opt or {}).get("actions") or []:
            yield (opt or {}).get("providername") or "option", a
    for p in hub.get("providers") or []:
        for a in (p or {}).get("actions") or []:
            yield str((p or {}).get("type") or ""), a
    for s in track.get("sections") or []:
        if isinstance(s, dict) and s.get("type") == "VIDEO":
            yt = s.get("youtubeurl")
            if isinstance(yt, dict):
                for a in yt.get("actions") or []:
                    yield "VIDEO", a
            elif isinstance(yt, str):
                yield "VIDEO", {"uri": yt}


def _spotify_https(uri: str) -> str | None:
    if uri.startswith("https://open.spotify.com/"):
        return uri
    if uri.startswith("spotify:search:"):
        return "https://open.spotify.com/search/" + quote(unquote(uri[len("spotify:search:"):]))
    parts = uri.split(":")
    if len(parts) == 3 and parts[0] == "spotify" and parts[1] in ("track", "album", "artist"):
        return f"https://open.spotify.com/{parts[1]}/{parts[2]}"
    return None


def _year(s: str) -> str:
    import re
    m = re.search(r"(19|20)\d{2}", s or "")
    return m.group(0) if m else ""


def parse_song(data: dict) -> dict | None:
    """Normalised song dict for the card, or None when the API found no match."""
    t = _find_track(data or {})
    if not t:
        return None
    if isinstance(t.get("attributes"), dict) and not t.get("title"):     # Apple-Music-like
        a = t["attributes"]
        art = ((a.get("artwork") or {}).get("url") or "").replace("{w}", "400").replace("{h}", "400")
        title, artist = str(a.get("name") or ""), str(a.get("artistName") or "")
        song = {"title": title, "artist": artist, "album": a.get("albumName") or None,
                "year": _year(str(a.get("releaseDate") or "")) or None, "genre": ((a.get("genreNames") or [None])[0]),
                "cover_url": art or None, "shazam_url": None, "apple_music_url": a.get("url") or None,
                "spotify_url": None, "youtube_url": None}
    else:
        meta = _metadata(t)
        images = t.get("images") or {}
        share = t.get("share") or {}
        song = {"title": str(t.get("title") or ""), "artist": str(t.get("subtitle") or ""),
                "album": meta.get("album") or None,
                "year": _year(meta.get("released") or meta.get("release date") or "") or None,
                "genre": (t.get("genres") or {}).get("primary") or None,
                "cover_url": images.get("coverarthq") or images.get("coverart") or share.get("image") or None,
                "shazam_url": t.get("url") or share.get("href") or None,
                "apple_music_url": None, "spotify_url": None, "youtube_url": None}
        for kind, a in _iter_actions(t):
            uri = str((a or {}).get("uri") or "")
            if not uri:
                continue
            low = uri.lower()
            if not song["apple_music_url"] and low.startswith("https://music.apple.com/"):
                song["apple_music_url"] = uri
            elif not song["spotify_url"] and (low.startswith("spotify:") or "open.spotify.com" in low):
                song["spotify_url"] = _spotify_https(uri)
            elif not song["youtube_url"] and low.startswith("https://") and (
                    "youtube.com" in low or "youtu.be" in low):
                song["youtube_url"] = uri
    if not song["title"]:
        return None
    q = f"{song['title']} {song['artist']}".strip()
    song["spotify_url"] = song["spotify_url"] or f"https://open.spotify.com/search/{quote(q)}"
    song["youtube_url"] = song["youtube_url"] or f"https://www.youtube.com/results?search_query={quote_plus(q)}"
    return song


def describe(song: dict) -> str:
    extra = ", ".join(x for x in (song.get("album"), song.get("year")) if x)
    by = f" by {song['artist']}" if song.get("artist") else ""
    return f"That's '{song['title']}'{by}" + (f" ({extra})" if extra else "") + "."


# --------------------------------------------------------------------------- tools
CARD_FIELDS = ("title", "artist", "album", "year", "genre", "cover_url", "shazam_url",
               "apple_music_url", "spotify_url", "youtube_url")


def _norm_source(s: str | None) -> str | None:
    s = (s or "").strip().lower()
    if not s:
        return None
    if s in ("system", "loopback", "pc", "desktop", "game", "speaker", "speakers", "output"):
        return "system"
    if s in ("mic", "microphone", "room"):
        return "mic"
    return "?"


def choose_target(cfg, source: str | None,
                  listen_device: str | None = None) -> tuple[tuple[str, str | None], bool]:
    """-> (capture target, auto). An explicit source='mic' means the room microphone; otherwise the
    shared "Listen to" device (stt.listen_device, see voice/listen.effective_device); with that
    Automatic, the PC's audio. (The module's default_source setting is gone, so cfg is unused.)
    auto=True: the default playback device, which may be swapped for one that actually has audio."""
    explicit = _norm_source(source)
    if explicit == "mic":
        return ("mic", None), False
    dev = (listen_device or "").strip()
    if dev:
        return parse_device(dev), False
    return ("loopback", None), True


def _where(target, device: str = "") -> str:
    kind, name = target
    if kind == "mic":
        return "the microphone" + (f" ({device})" if device else "")
    if kind == "loopback" and not name:
        return "the PC's audio output" + (f" ({device})" if device else "")
    return f"'{device or name}'"


async def _listen(ctx, target, seconds):
    """-> (mono 44.1k samples, device label, level). < 1 s of audio counts as silence (level 0)."""
    audio, sr, device, timed_out = await capture_audio(ctx, target, seconds)
    x = to_mono_float(audio, sr)
    level = rms(loudest_window(x, MAX_SAMPLES)) if len(x) >= SAMPLE_RATE else 0.0
    log.info("music: %.1fs from %s (%s): %d samples, %s dBFS, timed_out=%s",
             seconds, target, device, len(x), dbfs(level), timed_out)
    return x, device, level


@tool(
    name="identify_song",
    description=(
        "Identify the song that is playing right now (Shazam). Use when the user asks 'what song is this', "
        "'what's playing', 'what's this music', 'shazam this', 'who sings this'. Listens for about 5 s to the "
        "PC's audio (source='system': music in a game, video, stream, VR - the default; uses the device chosen "
        "in Voice settings, or finds the playback device that currently has audio) or to the microphone "
        "(source='mic': music playing in the room), retries once if there's no match, and shows a song card "
        "with cover art and Apple Music / Spotify / YouTube links. Returns title, artist, album, year and the "
        "device it heard. Don't call this for questions about a song the user names - only for audio that is playing."
    ),
    params={
        "type": "object",
        "properties": {
            "source": {"type": "string", "enum": ["system", "mic"],
                       "description": "'system' = what's playing on this PC (default), 'mic' = sound in the room"},
            "seconds": {"type": "number", "minimum": MIN_SECONDS, "maximum": MAX_SECONDS,
                        "description": "How long to listen (default from settings, ~5 s)"},
        },
        "required": [],
    },
    category="info",
    eager=True,
)
async def identify_song(ctx: ToolContext, source: str | None = None, seconds: float | None = None) -> ToolResult:
    from .settings import SongIdSettings
    from ...voice.listen import effective_device
    cfg = ctx.module_settings or ctx.settings.modules.section("song_id") or SongIdSettings()
    if _norm_source(source) == "?":
        return ToolResult.error("source must be 'system' or 'mic'")
    key = ctx.secret("shazam_api_key")
    if not key:
        return ToolResult.error(NO_KEY_MSG)
    host = _clean_host(cfg.shazam_host)
    try:
        listen = float(seconds) if seconds else LISTEN_S
    except (TypeError, ValueError):
        listen = 5.0
    listen = max(MIN_SECONDS, min(MAX_SECONDS, listen))
    target, auto = choose_target(cfg, source, effective_device(ctx.settings))

    song, errors, note, heard_on = None, [], "", ""
    for attempt in (1, 2):
        dur = listen if attempt == 1 else min(MAX_SECONDS, listen + RETRY_EXTRA_S)
        try:
            x, device, level = await _listen(ctx, target, dur)
        except Exception as e:
            log.exception("music capture failed")
            return ToolResult.error(f"Couldn't record {_where(target)}: {type(e).__name__}: {e}"
                                    + ("" if target[0] == "mic" else
                                       " (pick another device under Voice → Listen to)"))
        others: list[tuple[str, float]] = []
        if level < SILENCE_RMS and attempt == 1 and target[0] != "mic":
            # Virtual mixer / virtual-cable setups: the music often plays on a different playback
            # device than the one we listened to. Find the one that has audio right now.
            others = active_devices(await probe_loopbacks(exclude=[device]))
            if others and auto:
                alt = others[0][0]
                note = f"The default output ({device}) was silent, so I listened to '{alt}' instead."
                log.info("music: default output %r silent, switching to %r", device, alt)
                target = ("loopback", alt)
                try:
                    x, device, level = await _listen(ctx, target, dur)
                except Exception as e:
                    return ToolResult.error(f"Couldn't record '{alt}': {type(e).__name__}: {e}")
        if level < SILENCE_RMS:
            if attempt > 1:
                break
            where = _where(target, device)
            if target[0] == "mic":
                hint = ("The microphone delivered no audio - check the input device in Settings."
                        if len(x) < SAMPLE_RATE else "The microphone only picked up silence.")
            elif others and not auto:
                hint = ("Audio is currently playing on " + ", ".join(f"'{n}'" for n, _ in others[:3])
                        + " - choose that device (or Automatic) under Voice → Listen to.")
            elif auto and not note:
                hint = "Nothing seems to be playing on any playback device (or it's muted)."
            else:
                hint = "Nothing seems to be playing there (or it's muted)."
            return ToolResult.text(f"Couldn't recognize it: I heard only silence from {where}. {hint}")
        heard_on = device
        pcm = to_pcm16(x, SAMPLE_RATE)
        try:
            data = await recognize(ctx, pcm, key, host)
        except ShazamError as e:
            if e.fatal or attempt == 2:
                return ToolResult.error(str(e))
            errors.append(str(e))
            continue
        song = parse_song(data)
        log.info("shazam attempt %d (%s, %.1fs, rms %.4f): %s", attempt, device, dur, level,
                 f"{song['title']} - {song['artist']}" if song else "no match")
        if song:
            break

    if not song:
        why = f" ({errors[-1]})" if errors else ""
        tip = (" Try holding the mic closer to the music, or use source='system' if it's playing on this PC."
               if target[0] == "mic" else " Make sure the music is clearly audible.")
        return ToolResult.text(f"Couldn't recognize it after two tries listening to "
                               f"{_where(target, heard_on)}{why}.{tip}" + (f" {note}" if note else ""))

    card = {k: song.get(k) for k in CARD_FIELDS}
    card["source"] = "mic" if target[0] == "mic" else "system"
    card["device"] = heard_on or None
    await ctx.card("song", card)
    text = describe(song)
    if song.get("genre"):
        text += f" Genre: {song['genre']}."
    if heard_on:
        text += f" (Heard on: {heard_on}.)"
    if note:
        text += f" {note}"
    return ToolResult.text(text)
