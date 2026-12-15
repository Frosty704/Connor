"""Live translation by voice: start/stop/status of the shared live-translation session
(the same one the module section's interpreter buttons drive; see session.py).
Starting opens a "live_translation" box in the General chat that keeps filling with
subtitles until it is stopped; finals also go to the VRChat chatbox when enabled."""
from __future__ import annotations

import time

from ...tools.base import ToolContext, ToolResult, tool
from ...translate import languages


def _manager(ctx: ToolContext):
    svc = ctx.service("live_translation")
    return getattr(svc, "translation", None) if svc is not None else None


def _ago(ts: float | None) -> str:
    if not ts:
        return ""
    m = int((time.time() - ts) // 60)
    return "just now" if m < 1 else f"{m} min ago"


@tool(
    name="start_translation",
    description=(
        "Start LIVE translation subtitles: continuously translate what the user hears on the PC (game, "
        "video, call, people in VR - the 'Listen to' device) into a live box in the chat (and the VRChat "
        "chatbox if enabled) until told to stop. Use for 'translate this', 'start translating Japanese to "
        "English', 'interpret what they're saying'. It can't translate what the user says: if they ask "
        "for that, say so, and don't call this tool. For a single sentence, translate it yourself with "
        "show_translation. If the user did not say which "
        "language to translate INTO, do NOT guess: ask them first ('Which language should I translate into?'). "
        "from_lang may be omitted (auto-detect). Language names or codes both work ('Japanese', 'ja', "
        "'pt-BR'). Calling it again with different languages switches the running session. Not for "
        "translating a piece of text once - answer that directly (or with show_translation)."
    ),
    params={
        "type": "object",
        "properties": {
            "to_lang": {"type": "string", "description": "Language to translate INTO, e.g. 'English' or 'en'"},
            "from_lang": {"type": "string", "description": "Spoken language, e.g. 'Japanese'; 'auto' (default) detects it"},
        },
        "required": ["to_lang"],
    },
    category="info",
    eager=True,
)
async def start_translation(ctx: ToolContext, to_lang: str, from_lang: str = "auto") -> ToolResult:
    mgr = _manager(ctx)
    if mgr is None:
        return ToolResult.error("Live translation is unavailable (its module is not running).")
    if not (to_lang or "").strip():
        return ToolResult.error("No target language. Ask the user which language to translate into.")
    if languages.resolve(to_lang) is None:
        return ToolResult.error(f"I don't know the language {to_lang!r}. Ask the user to name it again.")
    if languages.resolve(from_lang, allow_auto=True) is None:
        return ToolResult.error(f"I don't know the language {from_lang!r}. Ask the user, or use 'auto'.")
    r = await mgr.start(to_lang=to_lang, from_lang=from_lang or "auto", origin="voice", turn_id=ctx.turn_id)
    if not r.get("ok"):
        return ToolResult.error(f"Couldn't start translating: {r.get('error')}")
    frm = "auto-detected speech" if r["from_lang"] == "auto" else r["from_name"]
    say = f"Translating from {frm} to {r['to_name']} — say stop translating when you're done."
    where = r.get("device") or "the Listen-to device"
    head = "Already running" if r.get("already") else "Started"
    return ToolResult.text(f"{head}: live translation {r['from_lang']}->{r['to_lang']} from {where}; "
                           f"a live box is open in the chat. Reply with exactly: \"{say}\""
                           + (f" ({r['note']})" if r.get("note") else ""))


@tool(
    name="stop_translation",
    description="Stop the live translation subtitles ('stop translating', 'that's enough translation').",
    params={"type": "object", "properties": {}},
    category="info",
    eager=True,
)
async def stop_translation(ctx: ToolContext) -> ToolResult:
    mgr = _manager(ctx)
    if mgr is None:
        return ToolResult.error("Live translation is unavailable (its module is not running).")
    r = await mgr.stop("voice")
    if not r.get("was_running"):
        return ToolResult.text("No live translation was running.")
    return ToolResult.text(f"Stopped live translation ({r.get('lines', 0)} lines translated; "
                           "the transcript stays in the chat box). Confirm briefly.")


@tool(
    name="translation_status",
    description="Is live translation running, and between which languages.",
    params={"type": "object", "properties": {}},
    category="info",
    eager=True,
)
async def translation_status(ctx: ToolContext) -> ToolResult:
    mgr = _manager(ctx)
    if mgr is None:
        return ToolResult.text("Live translation is unavailable (its module is not running).")
    st = mgr.status()
    if not st["running"]:
        return ToolResult.text("Live translation is off.")
    frm = "auto-detect" if st["from_lang"] == "auto" else st["from_name"]
    return ToolResult.text(f"Translating {frm} -> {st['to_name']} from "
                           f"{st.get('device') or 'the Listen-to device'}, started {_ago(st['started_ts'])}, "
                           f"{st['lines']} lines so far.")
