"""LLM tools for the SteamVR overlay. Only offered while VR is connected."""
from __future__ import annotations

from ..base import ToolContext, ToolResult, tool


def _vr(core):
    return core.services.get("vr")


def _connected(core) -> bool:
    v = _vr(core)
    return bool(v is not None and v.connected)


@tool(
    name="vr_status",
    description="SteamVR status: whether the headset is connected, its model, and controller batteries.",
    category="vr",
    enabled=_connected,
)
async def vr_status(ctx: ToolContext) -> ToolResult:
    v = ctx.service("vr")
    st = dict(v.status) if v else {}
    if not st.get("connected"):
        return ToolResult.text("VR is not connected.")
    parts = [f"Headset: {st.get('hmd') or 'unknown'}"]
    for c in st.get("controllers", []):
        b = c.get("battery")
        parts.append(f"{c.get('role', '?')} controller ({c.get('type') or 'unknown'}): "
                     f"{'battery ' + str(b) + '%' if b is not None else 'battery unknown'}")
    parts.append(f"Panel mode: {st.get('panel_mode')}, visible: {st.get('panel_visible')}")
    return ToolResult.text("; ".join(parts))


@tool(
    name="vr_show_image",
    description="Show an image floating in front of the user in VR for ~20 seconds, with an "
                "optional caption. `url` is an http(s) image URL or a local file path.",
    params={
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Image URL or local path"},
            "caption": {"type": "string", "description": "Short caption shown under the image"},
        },
        "required": ["url"],
    },
    category="vr",
    enabled=_connected,
)
async def vr_show_image(ctx: ToolContext, url: str, caption: str = "") -> ToolResult:
    v = ctx.service("vr")
    if not v or not v.connected:
        return ToolResult.error("VR is not connected.")
    ok = await v.show_image(url, caption)
    return ToolResult.text("Shown in VR." if ok else "Could not show the image in VR.")


@tool(
    name="vr_capture_view",
    description="Take a picture of exactly what the user currently sees in the VR headset "
                "(their full view, including the game) and look at it. Use when the user asks "
                "about something they see in VR and did not frame it with their hands.",
    category="vr",
    smart="vision",
    enabled=_connected,
)
async def vr_capture_view(ctx: ToolContext) -> ToolResult:
    v = ctx.service("vr")
    if not v or not v.connected:
        return ToolResult.error("VR is not connected.")
    cap = await v.capture_view()
    await ctx.card("capture", {"capture_id": cap.id, "url": ctx.file_url(cap.path), "prompt": ""})
    return ToolResult.image(cap.path, caption=f"VR view capture {cap.id} ({cap.width}x{cap.height}, left eye).")


@tool(
    name="vr_panel",
    description="Control Connor's panel in VR: show, hide, or move it. "
                "Modes: wrist (on the controller), follow (floats in front, lazily follows the head), "
                "world (fixed in space; grab with grip to move). 'recenter' brings it in front of the user.",
    params={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["show", "hide", "wrist", "follow", "world", "recenter"]},
        },
        "required": ["action"],
    },
    category="vr",
    enabled=_connected,
)
async def vr_panel(ctx: ToolContext, action: str) -> ToolResult:
    v = ctx.service("vr")
    if not v or not v.connected:
        return ToolResult.error("VR is not connected.")
    if action in ("show", "hide"):
        await v.set_panel(visible=(action == "show"))
        return ToolResult.text(f"Panel {'shown' if action == 'show' else 'hidden'}.")
    if action == "recenter":
        await v.recenter()
        return ToolResult.text("Panel recentred.")
    if action in ("wrist", "follow", "world"):
        await v.set_panel(mode=action, visible=True)
        return ToolResult.text(f"Panel mode set to {action}.")
    return ToolResult.error(f"Unknown action {action}")
