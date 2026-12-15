"""Turn a recent card into a picture: on the clipboard or in the user's Pictures folder."""
from __future__ import annotations

import shutil
import time
from pathlib import Path

from ...card_images import CardImageError
from ..base import ToolContext, ToolResult, tool


def save_dir() -> Path:
    return Path.home() / "Pictures" / "Connor"


def _save(src: Path, kind: str) -> Path:
    folder = save_dir()
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"connor-{kind}-{time.strftime('%Y%m%d-%H%M%S')}.png"
    shutil.copyfile(src, out)
    return out


@tool(
    name="card_image",
    description=(
        "Turn one of the cards Connor just showed (weather, a price, a list, ...) into a picture: copy it to the "
        "clipboard or save it as a PNG in the user's Pictures folder. card: 'latest' (default), a kind such as "
        "'weather', or words from its title. To send a card to a Discord friend use discord_send_image with "
        "source 'card'. Needs the Connor window running."),
    params={"type": "object", "properties": {
        "action": {"type": "string", "enum": ["copy", "save"]},
        "card": {"type": "string", "description": "'latest', a card kind, or words from its title."}},
        "required": ["action"]},
    category="display",
)
async def card_image(ctx: ToolContext, action: str, card: str = "latest") -> ToolResult:
    svc = ctx.service("card_images")
    if svc is None:
        return ToolResult.error("Card pictures aren't available right now.")
    action = (action or "").lower()
    if action not in ("copy", "save"):
        return ToolResult.error("action must be copy or save")
    try:
        found, path = await svc.image_for(card or "latest", copy=action == "copy")
    except CardImageError as e:
        return ToolResult.error(str(e))
    what = f"the {found['label']} card"
    if action == "copy":
        return ToolResult.text(f"Copied {what} to the clipboard.")
    await ctx.run_sync(_save, path, found["kind"])
    return ToolResult.text(f"Saved {what} in your Pictures folder, under Connor.")
