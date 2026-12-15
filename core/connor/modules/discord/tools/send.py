"""Discord messages through the background client only.

Every Discord send goes through the hidden background client (`discord_bridge`
service): no focus change, and the user's own Discord client is never
touched - there is deliberately NO fallback that types into the user's window
(it used to exist; the user removed it: failures are fixed in the bridge instead).

When the bridge isn't usable, `bridge_for_send` doesn't fail silently:
  * starting / restarting (or briefly down with the setting on) -> wait for it (<= 45 s);
  * the setting is off -> ask "Start background Discord?"; if approved, start it for this
    session (the saved setting is left alone), wait, send; declined -> "... nothing was sent";
  * not logged in -> tell the user to log in via the Discord tab's Show button.

Settings: settings.modules.discord (send_enabled, bridge, friends). send_enabled is the Off of the
General tab's Discord sends row; how each send asks (Ask, Go ahead unless I say no, Don't ask) is
the core Confirmations setting of that row, by kind (connor/confirm_policy.py).

The pure name helpers shared with the bridge's quick switcher (switcher_query, title_matches,
clean_recipient, is_channel) live in ../common.py; the friend-name resolution used by the send
tools is here.
"""
from __future__ import annotations

import logging

from .... import names
from ....tools.base import ToolContext, ToolResult, tool
from ..common import (apply_prefix, chat_prefix, clean_recipient, friend_prefix, group_key, is_channel,  # noqa: F401
                      is_group, match_groups, switcher_query, title_matches)

log = logging.getLogger(__name__)

START_TITLE = "Start background Discord?"
START_DETAIL = "Background Discord is off. Start it to send this?"


def resolve_recipient(recipient: str, friends) -> tuple[str, str, list[str]]:
    """Map a possibly misheard name onto the configured friends list (settings.modules.discord.friends,
    names + aliases). -> (recipient to use, note for the result, 'did you mean' options).
    Exact names/aliases and '#channels' pass through; unknown names that sound like no friend
    pass through too (the bridge still has to find the DM, and the DM is verified)."""
    if is_channel(recipient) or not friends:
        return recipient, "", []
    name = clean_recipient(recipient)
    from ..persona.friends import match_friend
    if not name or match_friend(friends, name):
        return recipient, "", []
    ranked = names.rank(name, friends, lambda f: [f.name, *(getattr(f, "aliases", None) or [])])
    f, options = names.decide(ranked, same=lambda a, b: a is b)
    if f is not None:
        return f.name, f" (heard '{name}', matched your friend '{f.name}')", []
    return recipient, "", [o.name for o in options]


def discord_settings(ctx_or_core):
    """settings.modules.discord (works with a ToolContext or a Core)."""
    from ..settings import section
    return section(ctx_or_core)


def friends_of(ctx) -> list:
    return list(getattr(discord_settings(ctx), "friends", None) or [])


def known_groups(ctx) -> list[dict]:
    """Group DMs that can be named: set up in settings, or seen in the DM list."""
    fn = getattr(_service(ctx), "known_groups", None)
    if fn is not None:
        return list(fn())
    return [{"id": g.id, "name": g.name} for g in getattr(discord_settings(ctx), "groups", None) or []]


def resolve_group(ctx, recipient: str, exact: bool = False) -> tuple[dict | None, list[str]]:
    """The group a recipient names -> (group, 'did you mean' options). A friend of that name comes
    first, because the old way of saying it means the DM. Several groups can share a name, and a
    message must not guess between them."""
    from ..persona.friends import match_friend
    name = clean_recipient(recipient)
    if is_channel(recipient) or (not exact and match_friend(friends_of(ctx), name)):
        return None, []
    hits = match_groups(known_groups(ctx), name)
    if len(hits) == 1:
        return hits[0], []
    return None, [f"{g['name']} ({g['id'][-4:]})" for g in hits]


_EXACT_PARAM = {"type": "boolean", "description": (
    "true = use the recipient exactly as given (the user confirmed the name); skips matching it "
    "against the friends list.")}


def _service(ctx):
    get = getattr(ctx, "service", None)
    return get("discord_bridge") if get else None


async def bridge_for_send(ctx: ToolContext) -> tuple[object | None, str]:
    """(bridge ready to send, "") or (None, user-facing reason - nothing was sent).
    Waits for a starting client; asks before starting it when the setting is off."""
    b = _service(ctx)
    if b is None or not hasattr(b, "ensure_ready"):
        return None, "The background Discord client isn't available in this Connor build - nothing was sent."
    st = b.readiness()
    if st == "ready":
        return b, ""
    if st == "off":
        if not await ctx.confirm(START_TITLE, START_DETAIL, kind="discord_bridge_start"):
            return None, b.not_ready_text("off")
        # Start for this session only: the saved setting is the user's autostart choice
        # (Discord tab checkbox) and stays as it is.
        st = await b.ensure_ready(start=True)
    elif st not in ("visible", "not_logged_in"):
        st = await b.ensure_ready()                # starting / restarting / setting on but down
    if st == "ready":
        return b, ""
    return None, b.not_ready_text(st)


def sent_text(b, what: str) -> ToolResult:
    """Result for a send that returned True: 'unconfirmed' means it left the message box
    but wasn't seen in the chat - report it as sent and say not to resend (duplicates)."""
    if getattr(b, "last_send_status", "confirmed") == "unconfirmed":
        return ToolResult.text(f"Sent {what} (it left the message box, but I couldn't see it in the chat yet). "
                               "Don't resend.")
    return ToolResult.text(f"Sent {what}.")


def failed_text(b, what: str) -> ToolResult:
    err = (getattr(b, "status", None) or {}).get("last_error") or "unknown error"
    return ToolResult.error(f"The background Discord client couldn't send {what} ({err}). "
                            "Nothing was confirmed as sent - check the DM before retrying.")


def _enabled(core) -> bool:
    return bool(discord_settings(core).send_enabled)


async def find_message(bridge, name: str, words: str) -> dict | None:
    """The newest message in the open DM that has these words, or that id."""
    want = " ".join(words.lower().split())
    for m in reversed(list(await bridge.recent_messages(name, limit=50) or [])):
        if want and (want == str(m.get("id")) or want in " ".join(str(m.get("text") or "").lower().split())):
            return m
    return None


@tool(
    name="discord_send_message",
    description=("Send a Discord DM to a friend or a group DM through the background Discord client (a hidden "
                 "second client - no focus change; the user's own Discord window is never used). May ask the "
                 "user to confirm the exact recipient and text first (their setting). If the background client is "
                 "off it may ask to start it; while it's starting it waits. DMs and group DMs only (no '#channels'). Fails safely "
                 "(sends nothing) if the DM that opens doesn't match the recipient. Misheard friend names ('tom "
                 "fox', 'Renata') are matched to the friends list; if several friends fit it sends nothing and "
                 "returns 'Did you mean ...' - ask the user."),
    params={"type": "object", "properties": {
        "recipient": {"type": "string", "description": "Friend's display/user name (or user id), or a group's name."},
        "message": {"type": "string", "description": "Exact message text to send."},
        "reply_to": {"type": "string", "description": (
            "Optional: words from their message to send this as a Discord reply to. If it can't be found "
            "the message goes out normally.")},
        "exact": _EXACT_PARAM},
        "required": ["recipient", "message"]},
    category="pc",
    enabled=_enabled,
    eager=True,
)
async def discord_send_message(ctx: ToolContext, recipient: str, message: str, exact: bool = False,
                               reply_to: str = "") -> ToolResult:
    if not discord_settings(ctx).send_enabled:
        return ToolResult.error("Sending Discord messages is turned off (General tab, Confirmations: Discord sends is Off).")
    if not recipient.strip() or not message.strip():
        return ToolResult.error("Need both a recipient and a message.")
    if is_channel(recipient):
        return ToolResult.error("The background Discord client only sends DMs, not channel messages.")
    note = ""
    group, options = resolve_group(ctx, recipient, exact)
    if options:
        return ToolResult.text(names.did_you_mean(options, clean_recipient(recipient), "Discord group"))
    if group is None and not exact:
        recipient, note, options = resolve_recipient(recipient, friends_of(ctx))
        if options:
            return ToolResult.text(names.did_you_mean(options, clean_recipient(recipient), "Discord friend"))
    name = group_key(group["id"]) if group else clean_recipient(recipient)
    label = f"the group {group['name']}" if group else f"@{name}"
    target, bridge = None, None
    if reply_to.strip():                     # needs the DM, so the client comes before the question
        bridge, why = await bridge_for_send(ctx)
        if bridge is None:
            return ToolResult.error(why)
        target = await find_message(bridge, name, reply_to)
        if target is None:
            note += " (their message wasn't found, so this isn't a reply)"
    ds = discord_settings(ctx)
    shown = apply_prefix(chat_prefix(friends_of(ctx), getattr(ds, "groups", None) or [], name), message)
    detail = f'To: {label if group else name}\n"{shown}"'
    if target is not None:
        detail += f'\nReplying to: "{str(target.get("text") or "")[:80]}"'
    if not await ctx.confirm("Send Discord message?", detail, kind="discord"):
        return ToolResult.text("Cancelled - no Discord message was sent.")
    if bridge is None:
        bridge, why = await bridge_for_send(ctx)
        if bridge is None:
            return ToolResult.error(why)
    if target is not None:
        ok = await bridge.send(name, message, reply_to=str(target["id"]))
        if ok and (getattr(bridge, "last_reply", None) or {}).get("why"):
            note += " (the reply couldn't be set up, so it went as a normal message)"
    else:
        ok = await bridge.send(name, message)
    short = f"{message[:80]}{'…' if len(message) > 80 else ''}"
    if ok:
        return sent_text(bridge, f'to {label}{note} via the background client: "{short}"')
    return failed_text(bridge, f"the message to {label if group else name}")
