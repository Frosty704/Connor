"""Turn images/GIFs in Discord messages into image blocks the model can look at.

Sources: attachment/embed URLs from the bridge (msg["attachments"]) and URLs in the text
(Tenor/Giphy GIFs sent from the picker arrive as a tenor.com/giphy.com link). Page URLs
are resolved through their og:image / twitter:image meta tags. GIFs are sampled to up to
3 frames. Everything is size-capped; failures just mean "no image".
"""
from __future__ import annotations

import base64
import io
import logging
import re

log = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s<>()\"']+")
IMAGE_EXT = re.compile(r"\.(png|jpe?g|gif|webp)(\?|$)", re.I)
PAGE_HOSTS = ("tenor.com", "giphy.com", "imgur.com", "gfycat.com", "klipy.com")
MAX_BYTES = 5 * 1024 * 1024
MAX_SIDE = 768
META_RE = re.compile(r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)(?::url)?["\'][^>]*'
                     r'content=["\']([^"\']+)["\']', re.I)
META_RE2 = re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\']'
                      r'(?:og:image|twitter:image)["\']', re.I)


def candidate_urls(msg: dict) -> list[str]:
    urls: list[str] = []
    for a in msg.get("attachments") or []:
        u = (a or {}).get("url")
        if u and (a.get("kind") in ("image", "gif", "embed", "sticker", None) or IMAGE_EXT.search(u)):
            urls.append(u)
    for u in URL_RE.findall(str(msg.get("text") or "")):
        if IMAGE_EXT.search(u) or any(h in u for h in PAGE_HOSTS) or "cdn.discordapp" in u or "media.discordapp" in u:
            urls.append(u.rstrip(".,!?"))
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out[:3]


def local_paths(msg: dict) -> list[str]:
    """Media the bridge already captured to disk (attachments[i]['path'])."""
    import os
    return [a["path"] for a in (msg.get("attachments") or []) if (a or {}).get("path") and os.path.isfile(a["path"])][:3]


def has_media(msg: dict) -> bool:
    return bool(local_paths(msg)) or bool(candidate_urls(msg)) or "[attachment" in str(msg.get("text") or "")


async def _get(http, url: str, want_html: bool = False) -> tuple[bytes, str]:
    async with http.get(url, allow_redirects=True) as r:
        if r.status != 200:
            raise ValueError(f"HTTP {r.status}")
        ctype = r.headers.get("Content-Type", "")
        data = await r.content.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("too large")
        return data, ctype


def _frames_to_blocks(data: bytes) -> list[dict]:
    from PIL import Image, ImageSequence

    img = Image.open(io.BytesIO(data))
    frames = []
    n = getattr(img, "n_frames", 1) or 1
    picks = sorted({0, n // 2, n - 1}) if n > 2 else list(range(n))
    for i, fr in enumerate(ImageSequence.Iterator(img)):
        if i in picks:
            frames.append(fr.convert("RGB").copy())
        if len(frames) >= len(picks):
            break
    blocks = []
    for fr in frames[:3]:
        fr.thumbnail((MAX_SIDE, MAX_SIDE))
        buf = io.BytesIO()
        fr.save(buf, "JPEG", quality=80)
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                   "data": base64.b64encode(buf.getvalue()).decode("ascii")}})
    return blocks


async def image_blocks(http, msg: dict, limit: int = 3) -> list[dict]:
    """Image content blocks for a message's images/GIFs (possibly several frames each)."""
    import asyncio
    blocks: list[dict] = []
    for p in local_paths(msg):                       # pixels captured by the bridge
        try:
            data = await asyncio.to_thread(lambda: open(p, "rb").read())
            blocks += await asyncio.to_thread(_frames_to_blocks, data)
        except Exception as e:  # noqa: BLE001
            log.info("persona media: couldn't read %s: %s", p, e)
        if len(blocks) >= limit:
            return blocks[:limit]
    if http is None:
        return blocks[:limit]
    for url in candidate_urls(msg):
        try:
            data, ctype = await _get(http, url)
            if "html" in ctype or (not ctype.startswith("image") and not IMAGE_EXT.search(url)):
                html = data.decode("utf-8", "replace")
                m = META_RE.search(html) or META_RE2.search(html)
                if not m:
                    continue
                data, ctype = await _get(http, m.group(1).replace("&amp;", "&"))
            import asyncio
            blocks += await asyncio.to_thread(_frames_to_blocks, data)
        except Exception as e:  # noqa: BLE001
            log.info("persona media: couldn't load %s: %s", url[:80], e)
        if len(blocks) >= limit:
            break
    return blocks[:limit]


def gif_slug_title(url: str) -> str:
    m = re.search(r"/(?:view|gifs)/([A-Za-z0-9-]+)", url)
    if not m:
        return ""
    words = [w for w in m.group(1).split("-") if w and not w.isdigit() and w.lower() not in ("gif", "gifs")]
    return " ".join(words)[:80]


def pick_gif(choice: str, favorites: list[dict]) -> dict | None:
    """Match the model's chosen title (or keywords) to a favorite GIF."""
    if not choice or not favorites:
        return None
    c = choice.strip().lower()
    for f in favorites:
        if (f.get("title") or "").strip().lower() == c:
            return f
    want = set(re.findall(r"\w+", c))
    best, score = None, 0.0
    for f in favorites:
        have = set(re.findall(r"\w+", (f.get("title") or "").lower()))
        if not have:
            continue
        s = len(want & have) / max(1, len(want))
        if s > score:
            best, score = f, s
    return best if score >= 0.5 else None


def strip_unicode_emoji(text: str) -> str:
    return re.sub(r"\s*[\U0001F300-\U0001FAFF☀-➿]️?", "", text).strip()


def has_unicode_emoji(text: str) -> bool:
    return bool(re.search(r"[\U0001F300-\U0001FAFF☀-➿]", text))

