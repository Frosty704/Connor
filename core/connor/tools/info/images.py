"""Image search (DuckDuckGo / Brave / Wikimedia Commons) and image display."""
from __future__ import annotations

import logging
import re
from pathlib import Path
from urllib.parse import urlparse

from ..base import ToolContext, ToolResult, tool
from ._common import WIKIMEDIA_HEADERS, FetchError, get_json

log = logging.getLogger(__name__)

COMMONS_API = "https://commons.wikimedia.org/w/api.php"
BRAVE_API = "https://api.search.brave.com/res/v1/images/search"


def _domain(url: str) -> str:
    try:
        d = urlparse(url).netloc
        return d[4:] if d.startswith("www.") else d
    except Exception:
        return ""


def _img(url, thumb=None, title="", source="", width=None, height=None) -> dict:
    return {"url": url, "thumb": thumb or url, "title": (title or "").strip()[:140],
            "source": source or _domain(url), "width": width or None, "height": height or None}


# --------------------------------------------------------------------------- providers
def _ddg_sync(query: str, count: int, safe: bool) -> list[dict]:
    from ddgs import DDGS
    rows = DDGS(timeout=10).images(query, safesearch="on" if safe else "off", max_results=count)
    out = []
    for r in rows or []:
        url = r.get("image")
        if not url:
            continue
        out.append(_img(url, r.get("thumbnail"), r.get("title"),
                        _domain(r.get("url") or "") or r.get("source") or "", r.get("width"), r.get("height")))
    return out


async def _ddg(ctx, query, count, safe) -> list[dict]:
    return await ctx.run_sync(_ddg_sync, query, count, safe)


async def _wikimedia(ctx, query, count, safe) -> list[dict]:
    params = {
        "action": "query", "format": "json", "generator": "search", "gsrsearch": f"{query} filetype:bitmap",
        "gsrnamespace": "6", "gsrlimit": str(min(count * 2, 30)), "prop": "imageinfo",
        "iiprop": "url|size|mime", "iiurlwidth": "480",
    }
    data = await get_json(ctx, COMMONS_API, params=params, headers=WIKIMEDIA_HEADERS)
    pages = sorted(((data or {}).get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
    out = []
    for p in pages:
        ii = (p.get("imageinfo") or [{}])[0]
        if not ii.get("url") or not str(ii.get("mime", "")).startswith("image/"):
            continue
        title = re.sub(r"\.\w{2,4}$", "", p.get("title", "").removeprefix("File:"))
        def clean(u):
            return u.split("?utm_")[0] if u else u
        out.append(_img(clean(ii["url"]), clean(ii.get("thumburl")), title, "Wikimedia Commons",
                        ii.get("width"), ii.get("height")))
        if len(out) >= count:
            break
    return out


async def _brave(ctx, query, count, safe) -> list[dict]:
    key = ctx.secret("brave_api_key")
    if not key:
        return []
    data = await get_json(ctx, BRAVE_API, params={"q": query, "count": str(count),
                                                   "safesearch": "strict" if safe else "off"},
                          headers={"X-Subscription-Token": key, "Accept": "application/json"})
    out = []
    for r in (data or {}).get("results", []):
        props = r.get("properties") or {}
        url = props.get("url") or (r.get("thumbnail") or {}).get("src")
        if not url:
            continue
        th = r.get("thumbnail") or {}
        out.append(_img(url, th.get("src"), r.get("title"), _domain(r.get("url") or "") or r.get("source", ""),
                        props.get("width") or th.get("width"), props.get("height") or th.get("height")))
    return out[:count]


PROVIDERS = {"ddg": ("DuckDuckGo", _ddg), "brave": ("Brave", _brave), "wikimedia": ("Wikimedia Commons", _wikimedia)}


def _order(ctx) -> list[str]:
    pref = ctx.settings.tools.image_provider
    if pref == "brave":
        order = ["brave", "ddg", "wikimedia"] if ctx.secret("brave_api_key") else ["ddg", "wikimedia"]
    elif pref == "wikimedia":
        order = ["wikimedia", "ddg"]
    else:
        order = ["ddg", "wikimedia"]
    return order


@tool(
    name="image_search",
    description=(
        "Search the web for pictures and show them as an image gallery on the user's screen / VR panel. "
        "Use when the user wants to SEE something ('show me', 'what does X look like', 'pictures of'). "
        "Returns the provider plus a numbered list of image titles, sites and URLs (use show_image with one "
        "of those URLs to enlarge a single image). Safe search follows the user's setting."
    ),
    params={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What to search images of, e.g. 'snow leopard'"},
            "count": {"type": "integer", "minimum": 1, "maximum": 12, "default": 6,
                      "description": "Number of images (1-12, default 6)"},
        },
        "required": ["query"],
    },
    category="info",
)
async def image_search(ctx: ToolContext, query: str, count: int = 6) -> ToolResult:
    query = (query or "").strip()
    if not query:
        return ToolResult.error("query is empty")
    count = max(1, min(int(count or 6), 12))
    safe = bool(ctx.settings.tools.safe_search)
    errors = []
    images, used = [], ""
    for key in _order(ctx):
        label, fn = PROVIDERS[key]
        try:
            images = await fn(ctx, query, count, safe)
        except FetchError as e:
            errors.append(f"{label}: {e}")
            continue
        except Exception as e:  # ddgs raises its own exception types (ratelimit, timeout)
            errors.append(f"{label}: {type(e).__name__}: {str(e)[:120]}")
            continue
        if images:
            used = label
            break
        errors.append(f"{label}: no results")
    if not images:
        return ToolResult.error(f"No images found for '{query}'. " + "; ".join(errors))
    images = images[:count]
    await ctx.card("images", {"query": query, "images": images})
    lines = [f"Showing {len(images)} images for '{query}' (via {used}):"]
    for i, im in enumerate(images, 1):
        lines.append(f"{i}. {im['title'][:70] or 'untitled'} [{im['source']}] {im['url']}")
    return ToolResult.text("\n".join(lines))


@tool(
    name="show_image",
    description=(
        "Display one specific image (an http(s) URL, e.g. from image_search results, or a local file under "
        "Connor's data folder) large on the user's screen, and as a floating panel in VR when the headset is "
        "connected. Returns a short confirmation."
    ),
    params={
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Image URL (http/https) or local file path"},
            "caption": {"type": "string", "description": "Short caption shown under the image"},
        },
        "required": ["url"],
    },
    category="info",
)
async def show_image(ctx: ToolContext, url: str, caption: str = "") -> ToolResult:
    url = (url or "").strip()
    caption = (caption or "").strip()
    if not url:
        return ToolResult.error("url is empty")
    display_url = url
    if not re.match(r"^https?://", url, re.I):
        p = Path(url)
        if not p.is_file():
            return ToolResult.error("url must be an http(s) image URL or an existing local file")
        try:
            display_url = ctx.file_url(p)
        except Exception:
            return ToolResult.error("local images must live under Connor's data folder")
    await ctx.card("images", {"query": caption, "images": [_img(display_url, display_url, caption)]})
    where = "on screen"
    vr = ctx.service("vr")
    if vr is not None and getattr(vr, "connected", False):
        try:
            await vr.show_image(display_url, caption)
            where = "on screen and in VR"
        except Exception as e:
            log.warning("vr.show_image failed: %s", e)
    return ToolResult.text(f"Image shown {where}.")
