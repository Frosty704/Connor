"""Send images to Discord DMs: find the image (latest screenshot, clipboard, web search,
URL, file, Connor capture), preview + confirm, then send through the hidden background
client (`bridge.send_image`, which saves and restores the user's clipboard). There is no
fallback to the user's own Discord window; when the background client is off/starting
see `discord.bridge_for_send`.
"""
from __future__ import annotations

import glob
import io
import logging
import os
import time
from pathlib import Path

from .... import paths
from ....tools.base import ToolContext, ToolResult, tool

log = logging.getLogger(__name__)

OUT_DIR = paths.CACHE / "outgoing"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
MAX_DOWNLOAD = 8 * 1024 * 1024


# --------------------------------------------------------------------------- sources
def screenshot_dirs() -> list[str]:
    home = Path.home()
    pats = [
        str(home / "Pictures" / "Screenshots" / "*"),
        str(home / "OneDrive" / "Pictures" / "Screenshots" / "*"),
        str(home / "OneDrive" / "Pictures" / "Screenshots*" / "*"),
        str(home / "Videos" / "Captures" / "*"),
        str(home / "Documents" / "ShareX" / "Screenshots" / "*" / "*"),
        str(Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam" / "userdata" / "*" / "760"
            / "remote" / "*" / "screenshots" / "*"),
        str(paths.CAPTURES / "*"),
    ]
    return pats


def latest_screenshot() -> Path | None:
    """Newest image across the usual screenshot folders (Windows, OneDrive, Game Bar,
    ShareX, Steam, Connor captures). Scans every file (folders can hold thousands);
    os.scandir gets mtimes without extra system calls on Windows."""
    best: tuple[float, str] | None = None
    for pat in screenshot_dirs():
        for d in glob.glob(os.path.dirname(pat)):
            try:
                with os.scandir(d) as it:
                    for e in it:
                        if not e.is_file() or os.path.splitext(e.name)[1].lower() not in IMAGE_EXTS:
                            continue
                        m = e.stat().st_mtime
                        if best is None or m > best[0]:
                            best = (m, e.path)
            except OSError:
                continue
    return Path(best[1]) if best else None


def _save(img_or_bytes, stem: str) -> Path:
    from PIL import Image

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    img = Image.open(io.BytesIO(img_or_bytes)) if isinstance(img_or_bytes, (bytes, bytearray)) else img_or_bytes
    fmt = "GIF" if getattr(img, "is_animated", False) else "PNG"
    out = OUT_DIR / f"{stem}-{int(time.time() * 1000)}.{fmt.lower()}"
    if fmt == "GIF":
        img.save(out, save_all=True)
    else:
        img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") else "RGB").save(out, "PNG")
    return out


def clipboard_image() -> Path | None:
    from PIL import Image, ImageGrab

    data = ImageGrab.grabclipboard()
    if isinstance(data, Image.Image):
        return _save(data, "clipboard")
    if isinstance(data, list):                      # files copied in Explorer
        for f in data:
            if Path(f).suffix.lower() in IMAGE_EXTS and Path(f).is_file():
                return Path(f)
    return None


async def download_image(http, url: str) -> Path:
    async with http.get(url, allow_redirects=True) as r:
        if r.status != 200:
            raise ValueError(f"HTTP {r.status}")
        data = await r.content.read(MAX_DOWNLOAD + 1)
    if len(data) > MAX_DOWNLOAD:
        raise ValueError("image is too large")
    from PIL import Image
    Image.open(io.BytesIO(data)).verify()           # raises if it isn't an image
    return _save(data, "download")


async def search_image(ctx: ToolContext, query: str) -> tuple[Path, dict]:
    """First downloadable result of the configured image search (safe search on)."""
    from ....tools.info import images as I

    results: list[dict] = []
    for name in I._order(ctx):
        fn = {"ddg": I._ddg, "wikimedia": I._wikimedia, "brave": I._brave}.get(name)
        if fn is None:
            continue
        try:
            results = await fn(ctx, query, 8, True)
        except Exception as e:  # noqa: BLE001
            log.info("image search %s failed: %s", name, e)
            results = []
        if results:
            break
    for r in results:
        for u in (r.get("url"), r.get("thumb")):
            if not u:
                continue
            try:
                return await download_image(ctx.http, u), r
            except Exception as e:  # noqa: BLE001
                log.info("image download failed %s: %s", u[:80], e)
    raise ValueError(f"couldn't find a downloadable image for {query!r}")


async def resolve_image(ctx: ToolContext, source: str, query: str = "", path: str = "", url: str = "",
                        capture_id: str = "", card: str = "") -> tuple[Path, str]:
    """Returns (file, human description)."""
    source = (source or "").lower()
    if source == "card":
        svc = ctx.service("card_images")
        if svc is None:
            raise ValueError("Card pictures aren't available right now.")
        found, p = await svc.image_for(card or "latest")
        return p, f"the {found['label']} card"
    if source == "latest_screenshot":
        p = await ctx.run_sync(latest_screenshot)
        if p is None:
            raise ValueError("I couldn't find any screenshots (Pictures\\Screenshots, Steam, Game Bar, ShareX).")
        age = time.time() - p.stat().st_mtime
        return p, f"your latest screenshot ({p.name}, {_ago(age)})"
    if source == "clipboard":
        p = await ctx.run_sync(clipboard_image)
        if p is None:
            raise ValueError("There's no image on the clipboard.")
        return p, "the image on your clipboard"
    if source == "search":
        if not query.strip():
            raise ValueError("Need something to search for.")
        p, r = await search_image(ctx, query)
        return p, f"an image of {query} ({r.get('source') or 'web'})"
    if source == "url":
        return await download_image(ctx.http, url), f"the image at {url[:60]}"
    if source == "path":
        p = Path(path).expanduser()
        if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
            raise ValueError(f"{path} isn't an image file.")
        return p, p.name
    if source == "capture":
        from ....capture.store import store
        c = store.get(capture_id) if capture_id else store.latest()
        if c is None:
            raise ValueError("that capture was deleted" if capture_id and store.was_deleted(capture_id)
                             else "No such capture.")
        return c.path, f"capture {c.id}"
    raise ValueError(f"unknown image source {source!r}")


def _ago(s: float) -> str:
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    return f"{int(s // 86400)} days ago"


def _preview_url(ctx: ToolContext, p: Path) -> str | None:
    try:
        if paths.DATA.resolve() in p.resolve().parents:
            return ctx.file_url(p)
        from PIL import Image
        img = Image.open(p)
        img.thumbnail((640, 640))
        return ctx.file_url(_save(img, "preview"))
    except Exception:
        return None


# --------------------------------------------------------------------------- tool
@tool(
    name="discord_send_image",
    description=(
        "Send an image to a Discord friend's DM or a group DM. source: 'latest_screenshot' (newest screenshot on this PC - "
        "Windows, Steam/VR, Game Bar, ShareX, Connor captures), 'clipboard', 'search' (web image search for "
        "`query`, safe search), 'url', 'path' (a local image file), 'capture' (a Connor capture id) or 'card' "
        "(a picture of a card Connor showed: `card` = 'latest', a kind such as 'weather', or words from its title). "
        "Shows a preview first; depending on settings it either waits for the user's yes, or sends by itself "
        "after a short countdown unless the user cancels (never claim it was sent before this tool returns). "
        "Optional caption is sent with the image. Sends through the background Discord client only (no focus "
        "change; the user's own Discord window is never used): if it's off it asks to start it, while it's "
        "starting it waits."),
    params={"type": "object", "properties": {
        "recipient": {"type": "string", "description": "Friend's name (or user id), or a group's name."},
        "source": {"type": "string", "enum": ["latest_screenshot", "clipboard", "search", "url", "path", "capture",
                                              "card"]},
        "query": {"type": "string", "description": "What to search for (source=search)."},
        "url": {"type": "string"}, "path": {"type": "string"}, "capture_id": {"type": "string"},
        "card": {"type": "string", "description": "Which card (source=card): 'latest', a kind, or title words."},
        "caption": {"type": "string", "description": "Optional text sent with the image."},
        "exact": {"type": "boolean", "description": "true = use the recipient exactly as given (the user "
                                                    "confirmed it); skips matching against the friends list."}},
        "required": ["recipient", "source"]},
    category="pc",
    eager=True,
)
async def discord_send_image(ctx: ToolContext, recipient: str, source: str, query: str = "", url: str = "",
                             path: str = "", capture_id: str = "", caption: str = "",
                             exact: bool = False, card: str = "") -> ToolResult:
    from .... import names
    from .send import (bridge_for_send, clean_recipient, discord_settings, failed_text, friends_of, group_key,
                       is_channel, resolve_group, resolve_recipient, sent_text)
    ds = discord_settings(ctx)
    if not ds.send_enabled:
        return ToolResult.error("Sending on Discord is turned off (General tab, Confirmations: Discord sends is Off).")
    if is_channel(recipient):
        return ToolResult.error("Images can only be sent to DMs.")
    group, options = resolve_group(ctx, recipient, exact)
    if options:
        return ToolResult.text(names.did_you_mean(options, clean_recipient(recipient), "Discord group"))
    if group is None and not exact:
        recipient, _note, options = resolve_recipient(recipient, friends_of(ctx))
        if options:
            return ToolResult.text(names.did_you_mean(options, clean_recipient(recipient), "Discord friend"))
    try:
        img, desc = await resolve_image(ctx, source, query, path, url, capture_id, card)
    except Exception as e:  # noqa: BLE001
        return ToolResult.error(str(e))
    key = group_key(group["id"]) if group else clean_recipient(recipient)
    name = f"the group {group['name']}" if group else key
    prev = _preview_url(ctx, img)
    if prev:
        await ctx.card("capture", {"capture_id": "", "url": prev, "prompt": f"To {name}: {desc}"})
    detail = f"To: {name}\nImage: {desc}" + (f'\nCaption: "{caption}"' if caption else "")
    # Ask, send by itself after N s unless stopped, or don't ask: the Confirmations row "Discord sends"
    # (settings.confirm.discord_sends) decides, by this kind.
    ok = await ctx.confirm("Send this image on Discord?", detail, kind="discord_image",
                           soft_title="Sending this image on Discord",
                           soft_spoken=f"Sending the image to {name} in {{seconds}}. Say stop to cancel.")
    if not ok:
        return ToolResult.text("Cancelled - no image was sent.")
    bridge, why = await bridge_for_send(ctx)
    if bridge is None:
        return ToolResult.error(why)
    if not await bridge.send_image(key, str(img), caption):
        return failed_text(bridge, f"the image to {name}")
    return sent_text(bridge, f"{desc} to {name} via the background client")
