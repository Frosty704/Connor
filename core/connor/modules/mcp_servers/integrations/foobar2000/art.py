"""Album art for foobar2000 tracks (foo_ai sends no artwork, only the file path).

Looks the way foobar does: art embedded in the file (FLAC/OGG pictures, ID3 APIC in
MP3/AIFF/WAV, MP4 covr, APE/WavPack cover tags), then a cover image next to the file
(cover/folder/front/album/albumart*.jpg|png|webp|...). The result is cached as a
small JPEG under data/cache/music_art/, keyed by the source, so cards can show it via
core.file_url().
"""
from __future__ import annotations

import hashlib
import io
import logging
import re
from pathlib import Path
from urllib.parse import unquote

from ..... import paths

log = logging.getLogger(__name__)

ART_DIR: Path | None = None          # None = paths.CACHE / "music_art" (resolved at use, so tests can redirect CACHE)
MAX_SIDE = 400
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")
_FOLDER_NAMES = ("cover", "folder", "front", "album", "albumart", "albumartsmall", "artwork", "thumb")
_MAX_FOLDER_SCAN = 200


def local_path(uri: str) -> Path | None:
    """'file://F:\\songs\\a.flac' / 'file:///F:/songs/a.flac' / plain path -> Path (None for
    streams and other non-file locations)."""
    if not uri:
        return None
    s = str(uri)
    if s.lower().startswith("file://"):
        s = s[7:]
        if "%" in s:
            s = unquote(s)
        if re.match(r"^/[A-Za-z]:", s):
            s = s[1:]
    elif re.match(r"^[a-z][a-z0-9+.-]+://", s, re.I):
        return None
    # foobar uses "path|subsong" style only for archives ("unpack://"), handled above.
    return Path(s)


# --------------------------------------------------------------------------- embedded art
def _embedded(path: Path) -> bytes | None:
    try:
        import mutagen
    except ImportError:            # pragma: no cover - listed in requirements.txt
        return None
    try:
        f = mutagen.File(path)
    except Exception:
        return None
    if f is None:
        return None
    best = None
    # FLAC (and OGG via METADATA_BLOCK_PICTURE)
    pics = list(getattr(f, "pictures", None) or [])
    tags = getattr(f, "tags", None)
    if not pics and tags is not None:
        try:
            for b64 in tags.get("metadata_block_picture", []) or []:
                import base64
                from mutagen.flac import Picture
                pics.append(Picture(base64.b64decode(b64)))
        except Exception:
            pass
    if pics:
        front = [p for p in pics if getattr(p, "type", None) == 3]
        best = (front or pics)[0].data
    if best is None and tags is not None:
        try:
            keys = list(tags.keys())
        except Exception:
            keys = []
        # ID3 (MP3, AIFF, WAV): APIC frames, prefer front cover (type 3)
        apic = [tags[k] for k in keys if str(k).startswith("APIC")]
        if apic:
            front = [a for a in apic if getattr(a, "type", None) == 3]
            best = (front or apic)[0].data
        # MP4/M4A
        elif "covr" in keys and tags["covr"]:
            best = bytes(tags["covr"][0])
        else:
            # APEv2 / WavPack: "Cover Art (Front)" = b"name\0<image>"
            for k in keys:
                if str(k).lower().startswith("cover art"):
                    try:
                        v = tags[k].value
                        best = v.split(b"\x00", 1)[1] if b"\x00" in v else v
                    except Exception:
                        continue
                    break
    return best or None


def _folder_image(path: Path) -> Path | None:
    d = path.parent
    try:
        entries = []
        for i, e in enumerate(d.iterdir()):
            if i > _MAX_FOLDER_SCAN:
                break
            if e.suffix.lower() in IMG_EXT and e.is_file():
                entries.append(e)
    except OSError:
        return None
    if not entries:
        return None
    by_stem = {e.stem.lower(): e for e in entries}
    for n in _FOLDER_NAMES:
        if n in by_stem:
            return by_stem[n]
    for e in entries:                         # AlbumArt_{GUID}_Large.jpg etc.
        if e.stem.lower().startswith(("albumart", "cover", "folder", "front")):
            return e
    same = by_stem.get(path.stem.lower())     # "<track name>.jpg"
    if same:
        return same
    return entries[0] if len(entries) == 1 else None


def _save(data: bytes, key: str) -> Path | None:
    from PIL import Image
    base = ART_DIR or (paths.CACHE / "music_art")
    out = base / (hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:20] + ".jpg")
    if out.is_file():
        return out
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        im = im.convert("RGB")
        im.thumbnail((MAX_SIDE, MAX_SIDE))
        base.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".tmp")
        im.save(tmp, "JPEG", quality=88)
        tmp.replace(out)
        return out
    except Exception:
        log.debug("album art decode failed for %s", key, exc_info=True)
        return None


def find_art(uri: str) -> Path | None:
    """Blocking: a cached JPEG of the track's cover, or None."""
    p = local_path(uri)
    if p is None:
        return None
    try:
        st = p.stat()
    except OSError:
        return None
    data = _embedded(p)
    if data:
        return _save(data, f"emb|{p}|{st.st_mtime_ns}|{st.st_size}")
    img = _folder_image(p)
    if img is not None:
        try:
            ist = img.stat()
            return _save(img.read_bytes(), f"dir|{img}|{ist.st_mtime_ns}|{ist.st_size}")
        except OSError:
            return None
    return None
