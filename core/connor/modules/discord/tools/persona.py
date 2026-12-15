"""Agent tools for the Discord persona (connor/modules/discord/persona). Drafting never auto-sends;
sending a draft from the agent asks the user to confirm first unless Discord sends is set to
Don't ask."""
from __future__ import annotations

import time
from datetime import datetime

from ....tools.base import ToolContext, ToolResult, tool


def _svc(ctx: ToolContext):
    return ctx.service("persona")


def _enabled(core) -> bool:
    return core.services.get("persona") is not None


def _fmt(m: dict, friend: str) -> str:
    try:
        t = datetime.fromtimestamp(float(m.get("ts"))).strftime("%a %H:%M")
    except (TypeError, ValueError, OSError):
        t = "--"
    who = "me" if m.get("author") == "me" else (m.get("name") or friend)
    return f"[{t}] {who}: {m.get('text', '')}"


@tool(
    name="discord_draft_reply",
    description=("Draft a Discord DM reply in the user's own texting style to the latest messages from a friend "
                 "(uses their persona profile). Shows a draft card the user can approve, edit or skip. NEVER sends "
                 "anything by itself. Optional instruction steers it (e.g. 'say I'm busy tonight', 'ask how the "
                 "exam went'). Read the draft back briefly; send only via discord_send_draft if the user says so."),
    params={"type": "object", "properties": {
        "friend": {"type": "string", "description": "Friend's Discord name, e.g. tomfox."},
        "instruction": {"type": "string", "description": "Optional direction for the reply."}},
        "required": ["friend"]},
    category="pc",
    enabled=_enabled,
)
async def discord_draft_reply(ctx: ToolContext, friend: str, instruction: str = "") -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return ToolResult.error("The Discord persona isn't running.")
    try:
        d = await svc.draft_for(friend, instruction or None, source="agent")
    except ValueError as e:
        return ToolResult.error(str(e))
    msgs = " / ".join(d["messages"]) if d["messages"] else "(no reply - needs the user)"
    return ToolResult.text(f"Draft {d['draft_id']} for {d['friend']} (not sent; confidence {d['confidence']}): {msgs}"
                           + (f" | note: {d['reason']}" if d.get("reason") else "")
                           + (f" | replying to: {d['incoming'][:160]}" if d.get("incoming") else ""))


@tool(
    name="discord_send_draft",
    description=("Send a pending persona draft (from discord_draft_reply or an incoming-DM draft) to the friend, "
                 "optionally with edited text. May ask the user to confirm the exact text first (their setting)."),
    params={"type": "object", "properties": {
        "draft_id": {"type": "integer"},
        "messages": {"type": "array", "items": {"type": "string"},
                     "description": "Optional replacement messages (each sent separately)."}},
        "required": ["draft_id"]},
    category="pc",
    enabled=_enabled,
)
async def discord_send_draft(ctx: ToolContext, draft_id: int, messages: list[str] | None = None) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return ToolResult.error("The Discord persona isn't running.")
    d = await svc._get_draft(int(draft_id))
    if not d:
        return ToolResult.error(f"No draft {draft_id}.")
    if d["status"] != "pending":
        return ToolResult.error(f"Draft {draft_id} is already {d['status']}.")
    msgs = [m for m in (messages or d["messages"]) if str(m).strip()]
    if not msgs:
        return ToolResult.error("That draft has no text to send.")
    detail = "\n".join(svc.outgoing(d["friend"], [str(m) for m in msgs]))
    if d.get("reply_preview"):
        detail += f'\nReplying to: "{d["reply_preview"]}"'
    if not await ctx.confirm(f"Send to {d['friend']} on Discord?", detail, kind="discord"):
        return ToolResult.text("Cancelled - nothing was sent; the draft is still pending.")
    try:
        await svc.approve(int(draft_id), msgs, via="agent")
    except (ValueError, RuntimeError) as e:
        return ToolResult.error(str(e))
    return ToolResult.text(f"Sent to {d['friend']}: {' / '.join(msgs)[:200]}")


@tool(
    name="discord_read_dm",
    description=("Read the recent messages of a Discord DM with a friend, or of a group DM (oldest first) so you "
                 "can summarize it, answer questions about it or judge their mood. Read-only."),
    params={"type": "object", "properties": {
        "friend": {"type": "string", "description": "A friend's name or a group's name."},
        "limit": {"type": "integer", "description": "How many recent messages (default 30, max 100)."}},
        "required": ["friend"]},
    category="pc",
    enabled=_enabled,
)
async def discord_read_dm(ctx: ToolContext, friend: str, limit: int = 30) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return ToolResult.error("The Discord persona isn't running.")
    limit = max(1, min(100, int(limit or 30)))
    f = svc.find_friend(friend)
    name = f.name if f else friend.strip().lstrip("@")
    from ..common import group_key, is_group
    from .send import resolve_group
    group, options = resolve_group(ctx, friend)
    if options:
        return ToolResult.text("Several groups have that name: " + ", ".join(options))
    if group is not None:
        name = group_key(group["id"])
    if is_group(name) and svc.bridge is None:
        return ToolResult.error("The Discord bridge isn't connected, and it reads groups.")
    if svc.bridge is not None:
        try:
            msgs = list(await svc.bridge.recent_messages(name, limit=limit) or [])
        except Exception as e:  # noqa: BLE001
            return ToolResult.error(f"Couldn't read the DM: {type(e).__name__}: {e}")
        shown = f"the group {group['name']}" if group else name
        if not msgs:
            return ToolResult.text(f"No recent messages with {shown}.")
        return ToolResult.text(f"DM with {shown} (last {len(msgs)}, live):\n" +
                               "\n".join(_fmt(m, name) for m in msgs[-limit:]))
    from ....db import db
    rows = await db.query("SELECT author, friend, text, ts FROM persona_messages WHERE friend=? COLLATE NOCASE "
                          "ORDER BY ts DESC LIMIT ?", (name, limit))
    if not rows:
        return ToolResult.error("The Discord bridge isn't connected and there's no imported history for "
                                f"{name}.")
    rows.reverse()
    age = (time.time() - rows[-1]["ts"]) / 86400
    return ToolResult.text(f"Bridge offline - imported history with {name} (newest is {age:.0f} days old):\n" +
                           "\n".join(_fmt({**r, "name": r["friend"]}, name) for r in rows))


@tool(
    name="persona_status",
    description="Status of the Discord persona: enabled/paused, bridge, held drafts, auto-replies, friends.",
    category="pc",
    enabled=_enabled,
)
async def persona_status(ctx: ToolContext) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return ToolResult.error("The Discord persona isn't running.")
    s = await svc.status()
    friends = ", ".join(f"{f['name']}({'auto' if f['auto_reply'] else 'not answered'})" for f in s["friends"]) or "none"
    state = "off" if not s["enabled"] else ("paused" if s["paused"] else "on")
    return ToolResult.text(
        f"Persona {state}; bridge {'attached' if s['bridge_attached'] else 'not attached'}; "
        f"{s['pending_drafts']} pending draft(s); {s['auto_sent_last_hour']} auto-replies in the last hour; "
        f"profile {'built' if s['profile']['exists'] else 'not built'}; "
        f"friends: {friends}.")


@tool(
    name="persona_clear_context",
    description=("Clear the Discord persona's context for one DM or group (\"clear the context with <friend>\"): from "
                 "now on its replies read nothing from before this moment in that chat. The chat history itself is "
                 "kept. The user asking for it is the confirmation; don't ask again."),
    params={"type": "object", "properties": {
        "friend": {"type": "string", "description": "A friend's name or a group's name."}},
        "required": ["friend"]},
    category="pc",
    enabled=_enabled,
)
async def persona_clear_context(ctx: ToolContext, friend: str) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return ToolResult.error("The Discord persona isn't running.")
    from ..common import group_key
    from .send import resolve_group
    group, options = resolve_group(ctx, friend)
    if options:
        return ToolResult.text("Several groups have that name. Open the one you mean in the Discord sub-tab of "
                               "Chat and clear it there.")
    try:
        r = await svc.clear_context(group_key(group["id"]) if group else friend, strict=True)
    except ValueError as e:
        return ToolResult.error(str(e))
    shown = f"the group {r['label']}" if group else r["label"]
    return ToolResult.text(f"Cleared the context with {shown}: replies there now start from this moment"
                           + (", and the reply that was pending was dropped." if r["cancelled"] else "."))


@tool(
    name="persona_pause",
    description=("Kill switch for Discord auto-replies/drafts: pause the persona for N minutes (omit or 0 = until "
                 "resumed). resume=true turns it back on."),
    params={"type": "object", "properties": {
        "minutes": {"type": "number"}, "resume": {"type": "boolean"}}},
    category="pc",
    enabled=_enabled,
)
async def persona_pause(ctx: ToolContext, minutes: float = 0, resume: bool = False) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return ToolResult.error("The Discord persona isn't running.")
    if resume:
        await svc.resume()
        return ToolResult.text("Discord persona resumed.")
    r = await svc.pause(minutes or None)
    return ToolResult.text(f"Discord persona paused {'for ' + str(minutes) + ' min' if minutes else 'until resumed'}"
                           f"; cancelled {r['cancelled']} pending auto-reply(s).")
