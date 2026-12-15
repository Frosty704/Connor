"""Hermes -> Connor: the hub side of scripts/connor_mcp.py (the stdio MCP shim Hermes starts).

Everything arriving here is untrusted: it can start from a web page Hermes read, or from whoever
reaches Hermes on a messaging platform. So anything that changes something asks the owner first,
connor_tool is limited to a list in settings (never a shell or anything generic), and a full turn
(connor_ask) is refused, not queued, while Connor is busy: agent.submit cancels a running turn, as
chat.send would, so it must never run over what the owner is doing.

No loops: a turn that came from Hermes can't call hermes_ask (svc.hop_turns), and connor_ask is
refused for a task Connor itself started, by the shim's origin marker and because that task is
still running.

Hub commands: hermes.connor_status, .notify {text, speak?}, .reminder {when, text},
.tool {name, args?}, .ask_connor {text, origin?}.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import time

from ...speakable import speakable
from ...tools import registry
from .settings import READ_ONLY_TOOLS, forbidden

log = logging.getLogger(__name__)

NOTICES_PER_MINUTE = 6
MAX_NOTICE = 500
MAX_ASK = 2000
MAX_TEXT = 4000
ASK_TIMEOUT_S = 110.0
ORIGIN_TASK = "connor_task"
RELAY = "[Relayed by Hermes on the user's behalf. Hermes wrote this, not the user.] "


def _text_of(res) -> str:
    return "\n".join(b.get("text", "") for b in res.blocks if isinstance(b, dict) and b.get("type") == "text")[:MAX_TEXT]


class Bridge:
    def __init__(self, ctx, svc) -> None:
        self.ctx, self.svc, self.core, self.hub = ctx, svc, ctx.core, ctx.hub
        self._notices: collections.deque[float] = collections.deque()
        self._waiting: dict[str, asyncio.Future] = {}

    def register(self) -> None:
        c = self.ctx.command
        c("hermes.connor_status")(self.status)
        c("hermes.notify")(self.notify)
        c("hermes.reminder")(self.reminder)
        c("hermes.tool")(self.tool)
        c("hermes.ask_connor")(self.ask)
        self.ctx.on_event(self._on_event)

    def _on_event(self, type: str, data: dict) -> None:
        if type in ("chat.done", "chat.error"):
            tid = str(data.get("turn_id") or "")
            fut = self._waiting.get(tid)
            if fut is not None and not fut.done():
                fut.set_result({"type": type, **data})
            self.svc.hop_turns.discard(tid)

    async def _confirm(self, title: str, detail: str, spoken: str) -> bool:
        """Hermes's request to change something follows the Permissions select: Allow all runs it with
        no question (the log line says so, with the title only), the other two choices ask. Tools it
        calls through the registry keep their own kinds (shell, discord, ...) and rows."""
        if self.ctx.settings.permission_policy == "allow_all":
            log.info("hermes bridge: %s ran without asking (Permissions: allow_all)", title)
            return True
        return await self.ctx.confirm(title, detail, kind="hermes_bridge", spoken=spoken)

    # ------------------------------------------------------------------ the five tools
    async def status(self, data: dict, client=None) -> dict:
        st = self.hub.state
        out = {"ok": True, "busy": self._busy(), "speaking": bool(st.get("speaking")), "in_vr": bool((st.get("vr") or {}).get("connected"))}
        res = await registry.call(self.core, "now_playing", {})
        if not res.is_error:
            out["now_playing"] = _text_of(res)[:300]
        return out

    async def notify(self, data: dict, client=None) -> dict:
        text = str((data or {}).get("text") or "").strip()[:MAX_NOTICE]
        if not text:
            return {"ok": False, "message": "No text."}
        now = time.monotonic()
        while self._notices and now - self._notices[0] > 60:
            self._notices.popleft()
        if len(self._notices) >= NOTICES_PER_MINUTE:
            return {"ok": False, "message": "Too many notices just now; send fewer."}
        self._notices.append(now)
        await self.ctx.notify("Hermes", text)
        spoken = speakable(text, 200)
        said = bool((data or {}).get("speak")) and bool(spoken)
        if said:
            self.ctx.spawn(self.ctx.say(spoken))
        return {"ok": True, "message": "Shown and read aloud." if said else "Shown on screen."}

    async def reminder(self, data: dict, client=None) -> dict:
        when, text = str((data or {}).get("when") or "").strip(), str((data or {}).get("text") or "").strip()[:MAX_NOTICE]
        if not when or not text:
            return {"ok": False, "message": "A reminder needs a time and a text."}
        if not await self._confirm("Let Hermes set a reminder?", f"When: {when}\nText: {text}",
                                   "Hermes wants to set a reminder. Allow?"):
            return {"ok": False, "message": "The user said no."}
        res = await registry.call(self.core, "set_reminder", {"when": when, "text": text})
        return {"ok": not res.is_error, "message": _text_of(res)}

    async def tool(self, data: dict, client=None) -> dict:
        name = str((data or {}).get("name") or "").strip()
        args = (data or {}).get("args")
        args = args if isinstance(args, dict) else {}
        allowed = list(self.ctx.settings.bridge_tools)
        if forbidden(name) or name not in allowed:
            return {"ok": False, "message": f"That tool isn't available to Hermes. Available: {', '.join(allowed)}."}
        if name not in READ_ONLY_TOOLS and not await self._confirm(
                f"Let Hermes use {name}?", f"Tool: {name}\nArguments: {str(args)[:700]}",
                "Hermes wants to use one of Connor's tools. Allow?"):
            return {"ok": False, "message": "The user said no."}
        res = await registry.call(self.core, name, args)
        return {"ok": not res.is_error, "message": _text_of(res)}

    def _busy(self) -> bool:
        st = self.hub.state
        agent = self.core.services.get("agent")
        return bool(getattr(agent, "busy", False) or st.get("thinking") or st.get("speaking")
                    or st.get("hearing") or st.get("listening"))

    async def ask(self, data: dict, client=None) -> dict:
        """A full Connor turn. It costs a turn and lands in Connor's conversation, so the direct
        tools come first. Refused, not queued, while Connor is busy: Hermes can try again."""
        text = str((data or {}).get("text") or "").strip()[:MAX_ASK]
        if not text:
            return {"ok": False, "message": "No text."}
        task = self.svc.task
        if str((data or {}).get("origin") or "") == ORIGIN_TASK or (task is not None and task.running):
            return {"ok": False, "message": "This came from a task Connor started, so it can't go back to Connor."}
        agent = self.core.services.get("agent")
        if agent is None:
            return {"ok": False, "message": "Connor's assistant isn't running."}
        if self._busy():
            return {"ok": False, "busy": True, "message": "Connor is busy with the user. Try again in a minute."}
        if not await self._confirm("Let Hermes ask Connor to do this?", text, "Hermes has a request for Connor. Allow?"):
            return {"ok": False, "message": "The user said no."}
        if self._busy():                           # the owner may have started something while it asked
            return {"ok": False, "busy": True, "message": "Connor is busy with the user. Try again in a minute."}
        fut = asyncio.get_running_loop().create_future()
        turn_id = await agent.submit(RELAY + text, source="hermes", speak=False)
        self.svc.hop_turns.add(turn_id)            # before the turn's first step: submit only queued it
        self._waiting[turn_id] = fut
        try:
            got = await asyncio.wait_for(asyncio.shield(fut), ASK_TIMEOUT_S)
        except asyncio.TimeoutError:
            return {"ok": False, "message": "Connor is still working on it; it will show the answer to the user."}
        finally:
            self._waiting.pop(turn_id, None)
        if got.get("type") == "chat.error":
            return {"ok": False, "message": str(got.get("error") or "Connor couldn't answer.")}
        if got.get("interrupted"):
            return {"ok": False, "message": "The user interrupted that."}
        return {"ok": True, "message": str(got.get("text") or "")[:MAX_TEXT]}
