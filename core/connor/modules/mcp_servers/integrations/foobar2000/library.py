"""foobar2000 (foo_ai) helpers: result parsing, query building, track naming and a local
library index for speech-robust fuzzy matching. Pure Python, no I/O.

foo_ai answers every tool with ONE text content block:

* list_library  -> "Total tracks: N, Returned tracks: M, tracks: [ {path, artist, title, ...} ]"
  (tags a file doesn't have are simply missing; `path` is a "file://E:\\..." location)
* list_playlist -> "Name: X, Playing?: Yes|No, Active? Yes|No, Current focused track: <path>|None
  (index K), Total tracks: N, Returned tracks: M, tracks: [...]"
* list_playlists -> JSON array [{guid, name, track_count, last_modified, active, playing}]
* list_current_track -> "No track is currently selected" | "current track: {..., is_playing, position_seconds}"
* get_volume -> JSON {volume_db, is_muted, ...}
* create_playlist -> "Created new playlist with name 'X' and guid <GUID>"
* add_tracks -> "Added N tracks to the active playlist (F failed) starting at index K"
* bad query / bad argument -> a result with isError ("Invalid search query: ...")

Query syntax (verified live): values must be double-quoted when they contain spaces
(`* HAS "one more time"`; unquoted, every word is matched separately in odd ways).
`%field% IS "x"` is case-insensitive equality, `HAS` is substring, `* HAS` searches all
fields including the file path (so untagged files are found by their file names).
`SORT BY %a% %b%` works; title-formatting functions ($if2 ...) are rejected.
"""
from __future__ import annotations

import json
import ntpath
import random
import re
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from ..... import names

TRACK_FIELDS = ["path", "artist", "title", "album", "album artist", "genre"]
SORT_COLLECTION = " SORT BY %album artist% %date% %album% %discnumber% %tracknumber% %path%"
MAX_COLLECTION = 200

_GUID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")


# --------------------------------------------------------------------------- parsing
def parse_json(text: str) -> Any:
    """JSON payload of a foo_ai text result (the whole text, or the first [..] / {..} in it)."""
    s = (text or "").strip()
    try:
        return json.loads(s)
    except ValueError:
        pass
    for opener in ("[", "{"):
        i = s.find(opener)
        if i >= 0:
            try:
                return json.loads(s[i:])
            except ValueError:
                continue
    return None


def _json_after(text: str, marker: str) -> Any:
    i = (text or "").find(marker)
    if i < 0:
        return None
    try:
        return json.loads(text[i + len(marker):].strip())
    except ValueError:
        return None


def parse_tracks(text: str) -> tuple[int, list[dict]]:
    """list_library / list_playlist text -> (total matching tracks, returned tracks)."""
    text = text or ""
    m = re.search(r"Total tracks:\s*(\d+)", text)
    i = text.find("tracks: [")
    tracks = _json_after(text[i:], "tracks:") if i >= 0 else None
    if tracks is None:
        tracks = parse_json(text)
    tracks = [t for t in (tracks if isinstance(tracks, list) else []) if isinstance(t, dict)]
    return (int(m.group(1)) if m else len(tracks)), tracks


_PL_HEAD = re.compile(r"Playing\?:\s*(Yes|No),\s*Active\?\s*(Yes|No),\s*Current focused track:\s*(.*?)\s*"
                      r"\(index (-?\d+)\),\s*Total tracks:\s*(\d+)", re.S)


def parse_playlist_info(text: str) -> dict:
    """Header of a list_playlist answer: {name, playing, active, focus_index, focus_path, total}."""
    out: dict = {"name": None, "playing": False, "active": False, "focus_index": -1, "focus_path": None, "total": 0}
    m = re.match(r"\s*Name:\s*(.*?),\s*Playing\?:", text or "", re.S)
    if m:
        out["name"] = m.group(1)
    m = _PL_HEAD.search(text or "")
    if m:
        out.update(playing=m.group(1) == "Yes", active=m.group(2) == "Yes",
                   focus_path=None if m.group(3) == "None" else m.group(3),
                   focus_index=int(m.group(4)), total=int(m.group(5)))
    return out


def parse_current(text: str) -> dict | None:
    """list_current_track -> the track dict (+ is_playing, position_seconds) or None."""
    if not text or "no track" in text.lower():
        return None
    d = _json_after(text, "current track:")
    if d is None:
        d = parse_json(text)
    return d if isinstance(d, dict) else None


def parse_guid(text: str) -> str | None:
    m = _GUID.search(text or "")
    return m.group(0).upper() if m else None


def parse_insert_index(text: str) -> int | None:
    m = re.search(r"starting at index (\d+)", text or "")
    return int(m.group(1)) if m else None


def parse_added(text: str) -> tuple[int, int]:
    m = re.search(r"Added (\d+) tracks.*?\((\d+) failed\)", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


# --------------------------------------------------------------------------- track naming
_AUDIO_EXT = re.compile(r"\.(mp3|flac|wav|aiff?|m4a|aac|ogg|opus|wma|ape|wv|mp4|mkv|webm|mpc|alac|dsf|tak)$", re.I)
_NOISE = re.compile(r"\s*[\[(](?:official\s+)?(?:music\s+|lyric\s+)?(?:video|audio|visuali[sz]er|lyrics?)[^\])]*[\])]"
                    r"|\s*[\[(](?:hd|hq|4k|1080p|720p)[\])]", re.I)
_VERSION = re.compile(r"\s*[\[(][^\])]*[\])]\s*$")
_VERSION_WORDS = re.compile(r"\b(remix|edit|sped\s*up|slowed|nightcore|bootleg|flip|mashup|vip|live|cover|"
                            r"instrumental|acoustic|extended|rework|re-?spice|karaoke|8d)\b", re.I)


def path_stem(path: str) -> str:
    p = str(path or "")
    if p.lower().startswith("file://"):
        p = p[7:]
    base = ntpath.basename(p.replace("/", "\\").rstrip("\\")) or p
    return _AUDIO_EXT.sub("", base)


def clean_title(s: str) -> str:
    return re.sub(r"\s{2,}", " ", _NOISE.sub("", s or "")).strip(" -_") or (s or "").strip()


def base_title(title: str) -> str:
    """'One More Time (Radio Edit)' -> 'One More Time'."""
    t = clean_title(title)
    for _ in range(3):
        t2 = _VERSION.sub("", t).strip()
        if not t2 or t2 == t:
            break
        t = t2
    return t


def nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "")


def track_info(t: dict) -> dict:
    """foo_ai track -> {title, artist, album, genre, path, tagged}. Untagged files are named
    from their file name ('Daft Punk - One More Time.wav' -> title/artist)."""
    title = str(t.get("title") or "").strip()
    artist = str(t.get("artist") or t.get("album artist") or "").strip()
    stem = path_stem(t.get("path") or "")
    if not title:
        left, sep, right = stem.partition(" - ")
        if sep and left.strip() and right.strip() and not artist:
            artist, title = left.strip(), right.strip()
        else:
            title = stem
            if artist and names.norm(title).startswith(names.norm(artist) + " ") and " - " in title:
                title = title.split(" - ", 1)[1]
    return {"title": clean_title(title) or "Unknown track", "artist": artist, "album": str(t.get("album") or "").strip(),
            "genre": str(t.get("genre") or "").strip(), "path": str(t.get("path") or ""), "tagged": bool(t.get("title"))}


def spoken(info: dict) -> str:
    return info["title"] + (f" by {info['artist']}" if info.get("artist") else "")


def line(info: dict) -> str:
    s = (f"{info['artist']} – " if info.get("artist") else "") + info["title"]
    return s + (f" ({info['album']})" if info.get("album") else "")


# --------------------------------------------------------------------------- query building
_LEAD = re.compile(
    r"^(?:(?:please|can you|could you)\s+)?(?:(?:play|put on|queue(?: up)?|start)\s+)?(?:me\s+)?(?:"
    r"(?P<artist>(?:(?:some(?:thing)?|anything|a\s+few|a\s+bit)\s+)?(?:(?:songs?|tracks?|music|stuff)\s+)?"
    r"(?:of\s+)?(?:by|from)\s+)"
    r"|(?P<album>the\s+album\s+|album\s+)"
    r"|(?P<track>the\s+song\s+|the\s+track\s+|song\s+|track\s+)"
    r"|(?P<some>some\s+|a\s+bit\s+of\s+|a\s+little\s+)"
    r")?", re.I)
_TRAIL = re.compile(r"(?:\s+(?:songs?|music|tracks?|please|for me|on foobar(?:\s*2000)?|in foobar(?:\s*2000)?))+$", re.I)


def clean_query(query: str) -> tuple[str, str | None]:
    """'some songs by Daft Punk' -> ('Daft Punk', 'artist'); 'the album Discovery' -> ('Discovery', 'album')."""
    q = re.sub(r"\s+", " ", nfkc(query)).strip().strip(".!?,")
    hint = None
    m = _LEAD.match(q)
    if m and m.group(0):
        hint = "artist" if m.group("artist") else "album" if m.group("album") else \
            "track" if m.group("track") else None
        rest = q[m.end():].strip()
        if rest:
            q = rest
    t = _TRAIL.sub("", q).strip()
    if t and t != q:
        if hint is None and re.search(r"\b(songs?|music|tracks?)$", q, re.I):
            hint = "artist_or_genre"
        q = t
    return q, hint


def qv(value: str) -> str:
    """Quoted foobar query value."""
    return '"' + re.sub(r'\s+', " ", str(value or "").replace('"', " ")).strip() + '"'


def artist_cond(op: str, value: str) -> str:
    return f"(%artist% {op} {qv(value)} OR %album artist% {op} {qv(value)})"


def field_cond(fld: str, op: str, value: str) -> str:
    return f"%{fld}% {op} {qv(value)}"


def words(text: str) -> list[str]:
    return [w for w in re.findall(r"[\w']+", nfkc(text).lower()) if len(w) >= 2]


def split_by(query: str) -> tuple[str, str] | None:
    """'Bohemian Rhapsody by Queen' -> ('Bohemian Rhapsody', 'Queen'). Only a candidate reading:
    'Stand by Me' is tried as a whole title first."""
    m = re.match(r"^(.+?)\s+by\s+(.+)$", query.strip(), re.I)
    if not m or len(m.group(1)) < 2 or len(m.group(2)) < 2:
        return None
    return m.group(1).strip(), m.group(2).strip()


@dataclass
class Tier:
    kind: str           # what a hit means: artist | album | genre | track | auto
    query: str          # foobar2000 query
    level: str          # exact | tag | phrase | words
    title: str = ""     # the title part (track tiers)
    artist: str = ""    # the artist part, if any


def plan(query: str, kind: str = "auto", artist: str | None = None) -> list[Tier]:
    """Ordered foobar queries for a spoken request; the first tier with hits wins."""
    q = query.strip()
    a = (artist or "").strip()
    by = None if a else split_by(q)
    with_artist = (" AND " + artist_cond("HAS", a)) if a else ""
    tiers: list[Tier] = []
    if kind in ("auto", "artist") and not a:
        tiers.append(Tier("artist", artist_cond("IS", q) + SORT_COLLECTION, "exact"))
    if kind in ("auto", "track"):
        tiers.append(Tier("track", field_cond("title", "IS", q) + with_artist, "exact", q, a))
    if kind in ("auto", "album"):
        tiers.append(Tier("album", field_cond("album", "IS", q) + with_artist + SORT_COLLECTION, "exact"))
    if by and kind in ("auto", "track"):
        tiers.append(Tier("track", field_cond("title", "IS", by[0]) + " AND " + artist_cond("HAS", by[1]),
                          "exact", by[0], by[1]))
        tiers.append(Tier("track", field_cond("title", "HAS", by[0]) + " AND " + artist_cond("HAS", by[1]),
                          "tag", by[0], by[1]))
    if kind in ("auto", "genre") and not a:
        tiers.append(Tier("genre", field_cond("genre", "IS", q) + SORT_COLLECTION, "exact"))
    if kind == "artist":
        tiers.append(Tier("artist", artist_cond("HAS", q) + SORT_COLLECTION, "tag"))
    elif kind == "track":
        tiers.append(Tier("track", field_cond("title", "HAS", q) + with_artist, "tag", q, a))
    elif kind == "album":
        tiers.append(Tier("album", field_cond("album", "HAS", q) + with_artist + SORT_COLLECTION, "tag"))
    elif kind == "genre":
        tiers.append(Tier("genre", field_cond("genre", "HAS", q) + SORT_COLLECTION, "tag"))
    if kind != "genre":
        # anywhere, including file names (untagged files)
        tiers.append(Tier(kind, f"* HAS {qv(q)}" + (f" AND * HAS {qv(a)}" if a else ""), "phrase", q, a))
        if by and kind in ("auto", "track"):
            tiers.append(Tier("track", f"* HAS {qv(by[0])} AND * HAS {qv(by[1])}", "phrase", by[0], by[1]))
        ws = words(q + " " + a)
        if len(ws) > 1:
            tiers.append(Tier(kind, " AND ".join(f"* HAS {qv(w)}" for w in ws), "words", q, a))
    return tiers


# --------------------------------------------------------------------------- interpreting hits
def _contains(needle: str, hay: str) -> bool:
    n, h = names.norm(needle), names.norm(hay)
    return bool(n) and (n == h or f" {n} " in f" {h} ")


def _version_penalty(info: dict, query: str) -> float:
    vq = set(m.lower() for m in _VERSION_WORDS.findall(query or ""))
    vt = set(m.lower() for m in _VERSION_WORDS.findall(info["title"]))
    return 0.0 if vt <= vq else 0.06


def track_score(query: str, info: dict, artist: str = "") -> float:
    s = max(names.name_score(query, base_title(info["title"])), names.name_score(query, info["title"]) - 0.01)
    if names.norm(base_title(info["title"])) == names.norm(query):
        s += 0.03
    if artist:
        s += 0.05 if _contains(artist, info.get("artist") or "") else -0.05
    s -= _version_penalty(info, query)
    if info.get("tagged"):
        s += 0.01
    return s - 0.0005 * len(info["title"])


def best_track(infos: list[dict], query: str, artist: str = "") -> dict:
    return max(infos, key=lambda i: track_score(query, i, artist))


def title_matches(infos: list[dict], query: str) -> list[dict]:
    """Hits whose (base) title IS the query."""
    nq = names.norm(query)
    return [i for i in infos if nq and nq in (names.norm(i["title"]), names.norm(base_title(i["title"])))]


def ambiguous_titles(infos: list[dict], query: str, artist: str = "") -> list[str]:
    """Same title by different artists (and no artist given) -> 'Title by A', 'Title by B'."""
    if artist:
        return []
    exact = title_matches(infos, query)
    by_artist: dict[str, dict] = {}
    for i in exact:
        k = names.norm(i.get("artist") or "")
        if k and k not in by_artist:
            by_artist[k] = i
    if len(by_artist) < 2:
        return []
    return [spoken(i) for i in list(by_artist.values())[:4]]


def interpret(tier: Tier, infos: list[dict], query: str) -> tuple[str, list[dict]]:
    """Decide what the hits of `tier` mean -> ('track' | 'artist' | 'album' | 'genre' | 'matches', tracks).
    'track' means: play the single best version."""
    kind = tier.kind
    if tier.level in ("exact", "tag"):
        return kind, infos
    title = tier.title or query
    if kind == "track":
        exact = title_matches(infos, title)
        if exact:
            return "track", exact
        hits = [i for i in infos if _contains(title, i["title"])]
        return "track", hits or infos
    if kind == "artist":
        hits = [i for i in infos if _contains(query, i.get("artist") or "")]
        if hits and tier.level == "phrase":
            return "artist", infos           # the name is in every phrase hit (remixes, untagged files)
        return "artist", hits or infos
    if kind == "album":
        hits = [i for i in infos if _contains(query, i.get("album") or "")]
        return "album", hits or infos
    # auto: a tagged title wins, then the artist (file-name artists too), then a file-name
    # title, then the album, else everything that matched
    exact = title_matches(infos, title)
    if tier.artist:
        return "track", exact or infos
    tagged = [i for i in exact if i.get("tagged")]
    if tagged:
        return "track", tagged
    art = [i for i in infos if _contains(query, i.get("artist") or "")]
    if art:
        # a phrase hit names the artist somewhere (remixes, untagged files): keep them all
        return "artist", infos if tier.level == "phrase" else art
    if exact:
        return "track", exact
    alb = [i for i in infos if _contains(query, i.get("album") or "")]
    if alb:
        return "album", alb
    # `* HAS` also searches hidden tags (comments ...): keep only hits that show the words
    # somewhere a person would see them (title, artist, album, genre, file path)
    vis = [i for i in infos if _visible(query if tier.level == "phrase" else None, words(query), i)]
    if not vis:
        return "none", []
    if len(vis) == 1 or (tier.level == "words" and len(vis) <= 3):
        return "track", vis
    return "matches", vis


def _visible(phrase: str | None, ws: list[str], info: dict) -> bool:
    hay = " ".join(names.norm(nfkc(info.get(k) or "")) for k in ("title", "artist", "album", "genre", "path"))
    hay = f" {hay} "
    if phrase is not None:
        n = names.norm(nfkc(phrase))
        return bool(n) and f" {n} " in hay
    return all(f" {names.norm(w)} " in hay or names.norm(w) in hay for w in ws if names.norm(w))


def shuffled(items: list, rng: random.Random | None = None) -> list:
    out = list(items)
    (rng or random).shuffle(out)
    return out


# --------------------------------------------------------------------------- local library index
def _letters(s: str) -> str:
    return "".join(t for t in names.canon_tokens(nfkc(s)) if t.isalpha())


def _trigrams(letters: str) -> set[str]:
    return {letters[i:i + 3] for i in range(max(0, len(letters) - 2))} if len(letters) >= 3 else {letters}


def _token_keys(s: str) -> set[str]:
    return {names.sound_key(t)[:3] for t in names.canon_tokens(nfkc(s)) if t.isalpha() and len(t) >= 3}


@dataclass
class Entity:
    kind: str                       # artist | album | genre | track
    name: str
    tracks: list[dict] = field(default_factory=list)
    artist: str = ""
    grams: set = field(default_factory=set, repr=False)
    keys: set = field(default_factory=set, repr=False)

    @property
    def label(self) -> str:
        if self.kind == "track":
            return self.name + (f" by {self.artist}" if self.artist else "")
        if self.kind == "album":
            return f"the album {self.name}" + (f" by {self.artist}" if self.artist else "")
        if self.kind == "genre":
            return f"{self.name} (genre)"
        return self.name


def _no_rival(top: Entity, other: Entity) -> bool:
    """`other` is no real alternative to `top`: the same name spelled differently
    ('playboicarti' / 'Playboi Carti'), or a track named after the artist/album that won
    ('Skylar Spence ID' when the artist Skylar Spence matched)."""
    a, b = names.norm(nfkc(top.name)), names.norm(nfkc(other.name))
    if a.replace(" ", "") == b.replace(" ", ""):
        return True
    return top.kind != "track" and other.kind == "track" and bool(a) and f" {a} " in f" {b} "


_SKIP_ARTISTS = {"various artists", "various", "va", "unknown", "unknown artist", "artist", "n a", "none"}


class LibraryIndex:
    """All tracks of the library, grouped by artist / album / genre / title for fuzzy lookup
    of misheard names."""

    def __init__(self, tracks: list[dict], built: float | None = None):
        self.built = time.time() if built is None else built
        self.infos = [track_info(t) for t in tracks]
        self.groups: dict[str, dict[str, Entity]] = {"artist": {}, "album": {}, "genre": {}, "track": {}}
        for i in self.infos:
            if i["artist"]:
                self._add("artist", i["artist"], i)
            if i["album"]:
                e = self._add("album", i["album"], i)
                e.artist = e.artist or i["artist"]
            if i["genre"]:
                self._add("genre", i["genre"], i)
            bt = base_title(i["title"])
            e = self._add("track", bt, i, key=names.norm(nfkc(bt)) + "|" + names.norm(nfkc(i["artist"])))
            e.artist = e.artist or i["artist"]
        for g in self.groups.values():
            for e in g.values():
                e.grams = _trigrams(_letters(e.name))
                e.keys = _token_keys(e.name)

    def _add(self, kind: str, name: str, info: dict, key: str | None = None) -> Entity:
        k = key if key is not None else names.norm(nfkc(name))
        g = self.groups[kind]
        e = g.get(k)
        if e is None:
            e = g[k] = Entity(kind, name)
        e.tracks.append(info)
        return e

    def __len__(self) -> int:
        return len(self.infos)

    def entities(self, kinds: tuple[str, ...]) -> list[Entity]:
        out: list[Entity] = []
        for k in kinds:
            out += [e for key, e in self.groups[k].items() if key.strip("|")]
        return out

    def fuzzy(self, query: str, kind: str = "auto", artist: str = "",
              limit: int = 6) -> tuple[Entity | None, list[Entity], float]:
        """Sound-alike / misspelling lookup -> (chosen, did-you-mean options, score)."""
        kinds = {"auto": ("artist", "track", "album", "genre"), "artist": ("artist",), "album": ("album",),
                 "genre": ("genre",), "track": ("track",)}.get(kind, ("artist", "track", "album", "genre"))
        q = nfkc(query)
        ents = self._prefilter(q, self.entities(kinds))
        if artist:
            ents = [e for e in ents if e.kind != "track" or names.name_score(artist, e.artist or "") >= names.MIN_GUESS]
        ranked = names.rank(q, ents, lambda e: [nfkc(e.name)], limit=limit * 2)
        # artists/genres/albums win ties against a track of the same name ('Queen' the artist)
        bonus = {"artist": 0.006, "genre": 0.004, "album": 0.002, "track": 0.0}
        ranked = sorted(((s + bonus[e.kind], e) for s, e in ranked), key=lambda x: -x[0])
        # one entry per name: a track called 'Daft Punk' is no rival to the artist Daft Punk
        seen: set[str] = set()
        uniq = []
        for s, e in ranked:
            k = names.norm(nfkc(e.name))
            if k not in seen:
                seen.add(k)
                uniq.append((s, e))
        uniq = uniq[:limit]
        chosen, options = names.decide(uniq, same=_no_rival)
        score = next((s for s, e in uniq if e is chosen), 0.0) if chosen else (uniq[0][0] if uniq else 0.0)
        return chosen, options, score

    @staticmethod
    def _prefilter(query: str, ents: list[Entity], min_overlap: float = 0.25) -> list[Entity]:
        """Cheap first pass (letter trigrams / token sound keys) so the full sound-alike scoring
        only runs on plausible candidates."""
        qg = _trigrams(_letters(query))
        qk = _token_keys(query)
        if not qg:
            return ents
        need = max(1, int(len(qg) * min_overlap + 0.999))
        return [e for e in ents if len(qg & e.grams) >= need or (qk & e.keys)]

    def artist_words(self, limit: int = 30) -> list[str]:
        """Most common (tagged) artist names, for speech-recognition biasing."""
        counts: Counter = Counter()
        spell: dict[str, str] = {}
        for i in self.infos:
            a = re.sub(r"\s+", " ", nfkc(i["artist"])).strip()
            if not a or not i["tagged"]:
                continue
            k = names.norm(a)
            alnum = k.replace(" ", "")
            toks = k.split()
            ascii_letters = sum(c.isascii() and c.isalpha() for c in a)
            if (len(alnum) < 3 or k in _SKIP_ARTISTS or len(a) > 40 or alnum.isdigit()
                    or ascii_letters < 0.7 * sum(c.isalpha() for c in a)    # phrase lists are en-US
                    or re.search(r"[()\[\]{}]", a)
                    or (len(toks) >= 3 and sum(len(t) == 1 for t in toks) * 2 > len(toks))):
                continue
            counts[k] += 1
            spell.setdefault(k, a)
        return [spell[k] for k, _ in counts.most_common(limit)]
