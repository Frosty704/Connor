"""Search and read the user's Discord DM history (imported logs, local, fast)."""
from __future__ import annotations

from ....tools.base import ToolContext, ToolResult, tool


def _me(ctx: ToolContext) -> str:
    return (ctx.settings.general.user_name or "me").strip() or "me"


@tool(
    name="discord_search_history",
    description=(
        "Full-text search of the user's imported Discord DM history (years of messages, local and instant). "
        "Use for 'what did tomfox say about X', 'when did we last talk about Y', 'how often do we mention Z', "
        "'find the message where...'. Words are ANDed; use \"quotes\" for exact phrases, word* for prefixes, "
        "'a OR b' for alternatives. Returns the total match count, matches per year, and each hit with "
        "surrounding messages. author: 'me' (the user) or 'them' (the friend). since/until: YYYY, YYYY-MM or "
        "YYYY-MM-DD. order: newest (default), oldest, or relevance. Covers messages up to the last import; "
        "for the last few minutes use discord_read_dm."),
    params={"type": "object", "properties": {
        "query": {"type": "string"},
        "friend": {"type": "string", "description": "Friend name to restrict to (optional)."},
        "author": {"type": "string", "enum": ["me", "them", "any"]},
        "since": {"type": "string"}, "until": {"type": "string"},
        "order": {"type": "string", "enum": ["newest", "oldest", "relevance"]},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Hits to return (default 15)."},
        "context": {"type": "integer", "minimum": 0, "maximum": 5,
                    "description": "Messages before/after each hit (default 1)."}},
        "required": ["query"]},
    category="persona",
)
async def discord_search_history(ctx: ToolContext, query: str, friend: str | None = None, author: str = "any",
                                 since: str | None = None, until: str | None = None, order: str = "newest",
                                 limit: int = 15, context: int = 1) -> ToolResult:
    from ..persona import search as S
    try:
        r = await ctx.run_sync(S.search, query, friend, None if author == "any" else author, since, until,
                               order, limit, context, _me(ctx))
    except ValueError as e:
        return ToolResult.error(str(e))
    idx = r["index"]
    lines = [f"{r['total']}{'+' if r['total_capped'] else ''} matching messages for {query!r}"
             + (f" (search index {idx.get('pct', 0)}% built - results may be incomplete)"
                if idx.get("state") == "building" else "")]
    if r["by_year"]:
        lines.append("By year: " + ", ".join(f"{y}: {n}" for y, n in r["by_year"].items()))
    for i, h in enumerate(r["hits"], 1):
        lines.append(f"--- hit {i}")
        lines += ["  " + x for x in S.format_lines(h["before"])]
        lines += ["> " + x for x in S.format_lines([h])]
        lines += ["  " + x for x in S.format_lines(h["after"])]
    if not r["hits"]:
        lines.append("No matches.")
    return ToolResult.text("\n".join(lines))


@tool(
    name="discord_read_history",
    description=(
        "Read a stretch of the user's imported Discord DM history with a friend at a given date, like "
        "scrolling up in the chat. direction: around (default), before, or after the date. Use after "
        "discord_search_history to read more of a conversation, or for 'what were we talking about on <date>'. "
        "date: YYYY-MM-DD or YYYY-MM-DD HH:MM."),
    params={"type": "object", "properties": {
        "friend": {"type": "string"},
        "date": {"type": "string"},
        "direction": {"type": "string", "enum": ["around", "before", "after"]},
        "count": {"type": "integer", "minimum": 5, "maximum": 200, "description": "Messages (default 40)."}},
        "required": ["friend", "date"]},
    category="persona",
)
async def discord_read_history(ctx: ToolContext, friend: str, date: str, direction: str = "around",
                               count: int = 40) -> ToolResult:
    from ..persona import search as S
    try:
        r = await ctx.run_sync(S.around, friend, date, count, direction, _me(ctx))
    except ValueError as e:
        return ToolResult.error(str(e))
    if not r["messages"]:
        return ToolResult.text(f"No messages with {friend} {direction} {date}.")
    return ToolResult.text(f"{len(r['messages'])} messages with {friend} {direction} {date}:\n"
                           + "\n".join(S.format_lines(r["messages"])))
