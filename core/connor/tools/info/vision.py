"""Hand captures (VR hand-frame shots, VR frames, desktop screenshots) to the model."""
from __future__ import annotations

import logging

from ..base import ToolContext, ToolResult, tool
from ._common import ImageSourceError, age_str, capture_url, load_image

log = logging.getLogger(__name__)


@tool(
    name="look_at_capture",
    description=(
        "Look at an image yourself (vision). Default: the most recent capture of any kind (VR hand-frame "
        "snapshot, VR view, or desktop screenshot) taken in the last 10 minutes. Use when the user says "
        "'what is this', 'what am I looking at', 'what's on my screen' and no image is attached to the turn. "
        "`source`='desktop' takes a fresh screenshot of all monitors now; 'clipboard' uses a copied image. "
        "Returns the image plus its id, source and age."
    ),
    params={
        "type": "object",
        "properties": {
            "capture_id": {"type": "string", "description": "Specific capture id (from list_captures)"},
            "source": {"type": "string", "enum": ["latest_capture", "desktop", "clipboard"],
                       "description": "Default latest_capture"},
        },
        "required": [],
    },
    category="info",
    smart="vision",
)
async def look_at_capture(ctx: ToolContext, capture_id: str = "", source: str = "") -> ToolResult:
    try:
        img, cap = await load_image(ctx, capture_id or None, source or "latest_capture")
    except ImageSourceError as e:
        return ToolResult.error(str(e))
    caption = (f"Capture {cap.id} — {cap.source}, {cap.width or img.width}x{cap.height or img.height}, "
               f"taken {age_str(cap.ts)}.") if cap else "Image."
    url = capture_url(ctx, cap)
    if cap and source in ("desktop", "clipboard") and url:
        await ctx.card("capture", {"capture_id": cap.id, "url": url, "prompt": ""})
    try:
        return await ctx.run_sync(ToolResult.image, img, caption)
    except Exception as e:
        return ToolResult.error(f"Could not encode capture: {type(e).__name__}: {e}")


@tool(
    name="list_captures",
    description=(
        "List recent captures (VR hand-frame shots, VR views, desktop screenshots, clipboard images): id, source, "
        "age and size. Use to pick a capture_id for look_at_capture / read_text / read_qr."
    ),
    params={
        "type": "object",
        "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}},
        "required": [],
    },
    category="info",
)
async def list_captures(ctx: ToolContext, limit: int = 10) -> ToolResult:
    from ...capture.store import store
    limit = max(1, min(int(limit or 10), 50))
    caps = await ctx.run_sync(store.list, limit)
    if not caps:
        return ToolResult.text("No captures yet.")
    items = [f"{c.id} — {c.source}, {c.width}x{c.height}, {age_str(c.ts)}" for c in caps]
    return ToolResult.text("Recent captures (newest first):\n" + "\n".join(items))
