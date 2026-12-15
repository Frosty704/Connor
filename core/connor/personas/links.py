"""Links and media URLs in a person's messages.

In a .txt or .csv log an attachment is a link inside the text. A link is not how the person texts, and a real one
from a private chat must never reach the model as an example, nor leave in a reply. So every line that reaches
examples, build samples or measured habits goes through here first: each URL becomes a tag by what it points at.

    [image]  a Discord attachment or proxied picture, or a picture file
    [video]  .mp4 .webm .mov
    [gif]    Tenor, Giphy, Klipy
    [link]   everything else

A line that is only tags is a media-only message: stored as ATTACHMENT_TEXT, as a real attachment already is, and never
shown as an example or a sample. Standard library only; pure functions, so the same call serves import time, read time
(data already stored), the migration and the reply guard.
"""
from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import urlsplit

ATTACHMENT_TEXT = "[attachment]"           # stands in for a message that was only an attachment
IMAGE, VIDEO, GIF, LINK = "[image]", "[video]", "[gif]", "[link]"
TAGS = (IMAGE, VIDEO, GIF, LINK)

# any scheme:// (http, discord, steam, ftp), www., or a bare well-known host with a path (media, Discord invites);
# `<...>` is Discord's "no embed" form
_KNOWN = (r"(?:cdn\.discordapp\.com|media\.discordapp\.net|images-ext-\d+\.discordapp\.net|tenor\.com|giphy\.com|"
          r"klipy\.com|youtu\.be|youtube\.com|x\.com|twitter\.com|discord\.gg|discord\.com/(?:invite|channels))/")
URL_RX = re.compile(rf"<?(?:[a-z][a-z0-9+.-]{{1,15}}://[^\s<>]*|(?<![\w.-])(?:www\.|{_KNOWN})[^\s<>]+)>?", re.I)
TAG_RX = re.compile(r"\[(?:image|video|gif|link|attachment)\]", re.I)
_P = r"[\s.,;:!?()\[\]{}'\"*_~|<>-]*"      # punctuation left around a tag (a URL's own trailing ? or _ stays after it)
_ONLY_TAGS_RX = re.compile(rf"(?:{_P}\[(?:image|video|gif|link|attachment)\])+{_P}", re.I)
_TRAIL = ".,;:!?)]}'\"*_~"

_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".avif", ".heic", ".tif", ".tiff", ".svg"}
_VIDEO_EXT = {".mp4", ".webm", ".mov", ".m4v"}
_GIF_HOSTS = ("tenor.com", "giphy.com", "klipy.com")
_DISCORD_MEDIA = re.compile(r"^(?:cdn\.discordapp\.com|media\.discordapp\.net|images-ext-\d+\.discordapp\.net)$")


def _split(url: str) -> tuple[str, str, str]:
    u = url.strip()
    if not re.match(r"[a-z][a-z0-9+.-]*://", u, re.I):
        u = "https://" + u
    try:
        p = urlsplit(u)
        host = (p.hostname or "").lower()
    except ValueError:
        return "", "", ""
    return host.removeprefix("www."), p.path.lower(), p.query.lower()


def _ext(path: str) -> str:
    leaf = path.rsplit("/", 1)[-1]
    return "." + leaf.rsplit(".", 1)[-1] if "." in leaf else ""


def classify(url: str) -> str:
    """The tag for one URL, by its host and file extension."""
    host, path, query = _split(url)
    if any(host == h or host.endswith("." + h) for h in _GIF_HOSTS):
        return GIF
    ext = _ext(path)
    if ext in _VIDEO_EXT:
        return VIDEO
    if _DISCORD_MEDIA.match(host):
        # an attachment, or a picture the client proxied (images-ext): a picture unless it is a video
        if (ext in _IMAGE_EXT or "/attachments/" in path or "/ephemeral-attachments/" in path
                or host.startswith("images-ext-") or re.search(r"format=(?:png|jpe?g|gif|webp)", query)):
            return IMAGE
        return LINK
    if ext in _IMAGE_EXT:
        return IMAGE
    return LINK


def _parts(raw: str) -> tuple[str, str]:
    """A match -> (the URL itself, the sentence punctuation that came right after it)."""
    body = raw[1:] if raw.startswith("<") else raw
    if body.endswith(">"):
        body = body[:-1]
    tail = ""
    while body and body[-1] in _TRAIL:
        tail = body[-1] + tail
        body = body[:-1]
    return body, tail


def _tag_for(m: re.Match) -> str:
    body, tail = _parts(m.group(0))
    return classify(body) + tail


def has_url(text: str) -> bool:
    return bool(text) and URL_RX.search(text) is not None


def urls_in(text: str) -> list[str]:
    """The URLs of a text as written, without the `<>` and the punctuation that ends a sentence."""
    return [b for b in (_parts(m.group(0))[0] for m in URL_RX.finditer(text or "")) if b]


def scrub(text: str) -> str:
    """The text with each URL replaced by its tag; a text without a URL comes back as it is."""
    if not text or URL_RX.search(text) is None:
        return text
    return URL_RX.sub(_tag_for, text)


def media_only(text: str) -> bool:
    """Is this line only tags (after scrubbing), or the stand-in of an attachment? Empty is not media-only."""
    if not text:
        return False
    s = scrub(text)
    return "[" in s and _ONLY_TAGS_RX.fullmatch(s) is not None


def store_text(text: str) -> str:
    """What an import stores for a message: URLs replaced, and a media-only line as ATTACHMENT_TEXT."""
    if not has_url(text):
        return text
    s = scrub(text).strip()
    return ATTACHMENT_TEXT if media_only(s) else s


def clean_line(text: str) -> str | None:
    """A stored line for example or sample use: URLs replaced; None when nothing of the person's words is left."""
    t = str(text or "")
    if URL_RX.search(t) is not None:
        t = scrub(t).strip()
    if not t.strip() or ("[" in t and _ONLY_TAGS_RX.fullmatch(t)):
        return None
    return t


def without_tags(text: str) -> str:
    """The words of a line with its tags taken out, so '[link]' is never counted as the word 'link'."""
    return TAG_RX.sub(" ", text) if "[" in text else text


# --------------------------------------------------------------------------- the reply guard
def _key(url: str) -> str:
    return _parts(url)[0].casefold()


def strip_unheard(messages: list[str], heard: Iterable[str]) -> tuple[list[str], int]:
    """The messages of a reply with every URL taken out unless the friend's own text (`heard`) holds that same URL.
    A message that was only such a URL is dropped. -> (messages, URLs removed)."""
    allowed = {_key(u) for t in heard for u in urls_in(str(t or ""))}
    removed = 0
    out: list[str] = []
    for m in messages:
        if not isinstance(m, str) or not has_url(m):
            out.append(m)
            continue
        n = 0

        def drop(mo: re.Match) -> str:
            nonlocal n
            if _key(mo.group(0)) in allowed:
                return mo.group(0)
            n += 1
            return ""

        cleaned = URL_RX.sub(drop, m)
        if not n:
            out.append(m)
            continue
        removed += n
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
        if cleaned:
            out.append(cleaned)
    return out, removed
