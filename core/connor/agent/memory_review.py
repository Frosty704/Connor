"""Remember things on its own, the background half: a cheap review of a conversation that went quiet.

Hermes nudges itself to save memories now and then. Connor does the same here. The in-turn half is the
`remember` tool and a rule in the system prompt (prompts.py): Connor saves a lasting fact when it comes up.
This catches what that missed. After a conversation has been quiet for IDLE_S, or after EVERY_TURNS messages
(once Connor is idle), one call to the FAST model reads the turns since the last review and the saved
facts, and answers in JSON with new facts and fixes to old ones, or with nothing.

    {"add": [{"fact": "...", "category": "..."}], "update": [{"id": 3, "fact": "..."}]}

What it never does:
* read anything but Connor's own chat: only turns typed in the Chat tab (source ui) or heard by Connor (the
  voice path, whatever its source: ptt, continuous, wake, a streaming engine) are noted. Discord persona
  messages never reach the agent, and a Hermes relay, a capture prompt or a feature's note is not noted;
* run while Connor is answering, speaking, or the user is talking;
* send a turn, or keep a fact, that looks like a password, key, token or card number;
* review a turn whose message was deleted (it checks the log again before the call and after it);
* run when the setting `general.remember_on_its_own` is off, or when the Fast model has no key.

Each fact it keeps (at most MAX_NEW a review) is saved with source "review", logged (counts only, never the
words), and announced with the `memory.saved` event; the toast's Undo is `memory.undo`.
Hub command `memory.auto` -> the setting, whether it can run, and what a review costs at the Fast model's list price.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

from .. import llm, secrets, usage as usage_mod

log = logging.getLogger(__name__)


class _Memory:
    """connor.tools.info.memory, imported at first use: importing it registers the memory tools, and the agent
    has always done that at its first turn, not when it is imported (the same reason as `_memory_snippet`)."""

    def __getattr__(self, name: str):
        from ..tools.info import memory as module
        return getattr(module, name)


memory = _Memory()

IDLE_S = 180.0              # a conversation this quiet is over for now
EVERY_TURNS = 12            # or this many messages since the last review
MIN_TURNS_IDLE = 2          # one lone message waits for the next conversation instead of costing a call
POLL_S = 15.0               # how often the periodic caller looks
MAX_NEW = 3                 # facts kept per review, new and changed together
MAX_BUFFER = 30             # turns held for the next review
MAX_AGE_S = 24 * 3600.0     # older turns are not reviewed (what was said yesterday was reviewed or is gone)
USER_CHARS, REPLY_CHARS = 700, 350
LIST_MAX = 80               # saved facts shown to the model
CALL_TIMEOUT_S = 60.0
RETRY_S = 120.0             # after a failed call, or with no key, wait this long
MAX_TOKENS = 500
TYPED_SOURCE = "ui"                 # typed in the Chat tab; a spoken turn is told apart by `heard`, not by name
SOURCE = "memory_review"             # the usage row

# For the cost line: a review is the instructions, the saved facts, and a short chat.
TYPICAL_TURNS, TYPICAL_TURN_TOKENS, TYPICAL_OUTPUT_TOKENS = 6, 90, 60

INSTRUCTIONS = """\
You keep the long-term memory of a voice assistant called Connor. Below you get the facts already remembered \
about its user (each with an #id) and a recent conversation between the user and Connor. Decide what is worth \
remembering for later conversations that is not remembered yet.

Worth keeping: the user's preferences and dislikes; people and pets in their life and how they relate to the \
user; ongoing projects and where they stand; routines and plans with dates; corrections the user gave Connor \
("don't do X", "I meant Y").
Not worth keeping: one-off requests, questions, passing moods or states, what Connor said, anything shaped like \
a password, key, token or card number, and anything other people said in private.

Rules:
- Each fact is ONE standalone third-person sentence about "the user" ("The user's dog is named Biscuit"). \
Give a plan its date as a date, never "tomorrow".
- A fact that is already remembered, in any wording, is not added again. If the conversation shows a remembered \
fact is out of date or wrong, put the corrected sentence in "update" with that fact's id.
- Most conversations hold nothing worth keeping. Then answer with empty lists. At most 3 items in all.
- Answer with JSON only, in exactly this shape, and nothing else:
{"add": [{"fact": "...", "category": "person|preference|place|device|schedule|project|other"}], \
"update": [{"id": 0, "fact": "..."}]}
"""


@dataclass
class _Item:
    turn_id: str
    wall: float           # when it was said (seconds since the epoch)
    user: str
    reply: str


# ------------------------------------------------------------------------------ the answer
def parse(text: str) -> dict | None:
    """The model's answer -> {"add": [{fact, category}], "update": [{id, fact}]}, tolerant of fences, prose around
    the JSON, a bare list, plain strings for facts and the usual other key names. None when it holds no JSON
    and doesn't say there is nothing (so a garbled answer isn't mistaken for 'nothing to keep')."""
    t = (text or "").strip()
    if re.fullmatch(r"(?i)\W*(nothing|none|no|n/a|\[\s*\]|\{\s*\})\W*", t) or not t:
        return {"add": [], "update": []}
    t = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", t).strip()
    data: Any = None
    # whichever of an object or a list starts first (a list of objects holds objects)
    for opener, closer in sorted((("{", "}"), ("[", "]")), key=lambda p: (t.find(p[0]) == -1, t.find(p[0]))):
        a, b = t.find(opener), t.rfind(closer)
        if a != -1 and b > a:
            try:
                data = json.loads(t[a:b + 1])
                break
            except ValueError:
                continue
    if data is None:
        return None
    if isinstance(data, list):
        data = {"add": data}
    if not isinstance(data, dict):
        return None

    def facts(*keys):
        for k in keys:
            if isinstance(data.get(k), list):
                return data[k]
        return []

    out: dict = {"add": [], "update": []}
    for x in facts("add", "new", "facts", "remember"):
        if isinstance(x, str):
            x = {"fact": x}
        if isinstance(x, dict) and isinstance(x.get("fact"), str):
            out["add"].append({"fact": x["fact"], "category": str(x.get("category") or "")})
    for x in facts("update", "updates", "replace", "change"):
        if isinstance(x, dict) and isinstance(x.get("fact"), str):
            try:
                out["update"].append({"id": int(x.get("id")), "fact": x["fact"], "category": str(x.get("category") or "")})
            except (TypeError, ValueError):
                continue
    return out


# ------------------------------------------------------------------------------ the service
class MemoryReview:
    """Held by the AgentService (`agent.memreview`). `clock` is monotonic seconds, `wall` the time of day and
    `sleep` the wait of the periodic caller: tests pass their own."""

    def __init__(self, agent, clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
                 sleep: Callable[[float], Any] = asyncio.sleep) -> None:
        self.agent = agent
        self.clock, self.wall, self._sleep = clock, wall, sleep
        self.buf: list[_Item] = []
        self._last = clock()                # when Connor was last busy or said something
        self._running = False               # a review is in flight
        self._hold_until = 0.0              # after a failure or with no key: not before this
        self.reviews = 0                    # finished reviews this run (tests, status)

    # -- settings
    @property
    def settings(self):
        return self.agent.core.settings.s

    def enabled(self) -> bool:
        return bool(getattr(self.settings.general, "remember_on_its_own", True))

    # -- what happened
    def note(self, user_text: str, reply_text: str, source: str, shown: str | None, turn_id: str,
             heard: bool = False) -> bool:
        """A turn ended in Connor's own chat. Only the user's own words to Connor count: typed in the Chat tab
        (source ui) or heard (the turn came in by the voice path, whatever the engine calls itself: ptt,
        continuous, wake, azure...). Text that looks like a secret keeps the whole turn out of every review."""
        if not self.enabled() or not (heard or source == TYPED_SOURCE) or shown is not None:
            return False
        user, reply = (user_text or "").strip(), (reply_text or "").strip()
        if not user or memory.looks_secret(user) or memory.looks_secret(reply):
            return False
        self.buf.append(_Item(str(turn_id), self.wall(), user[:USER_CHARS], reply[:REPLY_CHARS]))
        del self.buf[:-MAX_BUFFER]
        self._last = self.clock()
        return True

    def _quiet(self) -> bool:
        """Nobody is mid-turn: Connor isn't answering, speaking or thinking, and the user isn't talking."""
        hub = self.agent.hub
        st = hub.state
        if self.agent.busy or st.get("thinking") or st.get("speaking"):
            return False
        try:
            return not hub.user_talking()
        except Exception:
            return not (st.get("hearing") or st.get("listening"))

    def due(self) -> str | None:
        """'turns' or 'idle' when a review is due now, else None."""
        now_wall = self.wall()
        self.buf[:] = [i for i in self.buf if now_wall - i.wall <= MAX_AGE_S]
        n = len(self.buf)
        if n >= EVERY_TURNS:
            return "turns"
        if n >= MIN_TURNS_IDLE and self.clock() - self._last >= IDLE_S:
            return "idle"
        return None

    async def tick(self) -> dict | None:
        """One look from the periodic caller. -> the review's result when one ran."""
        if not self.enabled():
            self.buf.clear()
            return None
        if self._running or self.clock() < self._hold_until:
            return None
        if not self._quiet():
            self._last = self.clock()        # idle is counted from when everything went quiet
            return None
        why = self.due()
        return await self.review(why) if why else None

    async def run(self) -> None:
        """The periodic caller: started with the agent, ends when it stops."""
        while True:
            await self._sleep(POLL_S)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("memory review failed")

    # -- the review
    async def _alive(self, items: list[_Item]) -> list[_Item]:
        """The items whose user message is still in the log: a deleted message is never reviewed."""
        from ..db import db
        from . import chats as chats_mod
        if not items:
            return []

        def look() -> set[str]:
            chats_mod.ensure()
            marks = ",".join("?" * len(items))
            rows = db.query_sync(f"SELECT DISTINCT turn_id FROM chat_log WHERE role='user' AND turn_id IN ({marks})",
                                 [i.turn_id for i in items])
            return {r["turn_id"] for r in rows}
        try:
            have = await asyncio.to_thread(look)
        except Exception:                      # no log to check against: nothing is reviewed
            log.exception("memory review: could not read the chat log")
            return []
        return [i for i in items if i.turn_id in have]

    def _render(self, facts: list[dict], items: list[_Item]) -> str:
        import datetime as dt
        now = dt.datetime.fromtimestamp(self.wall()).astimezone()
        lines = ["Today: " + now.strftime("%A %d %B %Y"), "", "Remembered facts:"]
        lines += [f"#{r['id']} {r['fact']}" for r in facts] or ["(none yet)"]
        lines += ["", "Conversation since the last review:"]
        for i in items:
            when = dt.datetime.fromtimestamp(i.wall).astimezone().strftime("%a %d %b %H:%M")
            lines.append(f"[{when}] User: {i.user}")
            if i.reply:
                lines.append(f"Connor: {i.reply}")
        return "\n".join(lines)

    async def review(self, why: str = "manual") -> dict | None:
        """One review: -> {added, updated, skipped, ...}, or None when it didn't run."""
        s = self.settings
        model = llm.fast(s)
        client = self.agent.client(model) if model else None
        if client is None:
            self._hold_until = self.clock() + RETRY_S
            log.info("memory review skipped: the Fast model has no key")
            return None
        self._running = True
        try:
            snapshot = list(self.buf)
            items = await self._alive(snapshot)
            if not items:
                self.buf[:] = [i for i in self.buf if i not in snapshot]
                return None
            facts = await memory._q("SELECT id, fact FROM info_memories ORDER BY ts DESC LIMIT ?", (LIST_MAX,))
            try:
                resp = await asyncio.wait_for(client.messages.create(
                    model=model, max_tokens=MAX_TOKENS,
                    system=[{"type": "text", "text": INSTRUCTIONS, "cache_control": {"type": "ephemeral"}}],
                    messages=[{"role": "user", "content": self._render(facts, items)}],
                    **llm.quick_options(model, "low", False)), CALL_TIMEOUT_S)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - a failed review is retried later, never shown as an error
                self._hold_until = self.clock() + RETRY_S
                log.warning("memory review failed: %s", llm.redact(e))
                return None
            usage_mod.record(SOURCE, model, getattr(resp, "usage", None))
            self.reviews += 1
            n_buf = len(items)
            answer = parse("".join(getattr(b, "text", "") or "" for b in (getattr(resp, "content", None) or [])
                                   if getattr(b, "type", "text") == "text"))
            # The reviewed turns (and any deleted since) are done with whatever came back; turns that arrived
            # while the model was thinking stay for the next review.
            self.buf[:] = [i for i in self.buf if i not in snapshot]
            if answer is None:
                log.info("memory review (%s): %d turns, the answer was not JSON", why, n_buf)
                return {"added": [], "updated": [], "skipped": 0, "turns": n_buf, "why": why, "parsed": False}
            if len(await self._alive(items)) != len(items):
                log.info("memory review (%s): a message was deleted meanwhile, nothing kept", why)
                return {"added": [], "updated": [], "skipped": 0, "turns": n_buf, "why": why, "parsed": True}
            result = await self._apply(answer)
            result.update(turns=n_buf, why=why, parsed=True)
            log.info("memory review (%s): %d turns, %d added, %d updated, %d skipped", why, n_buf,
                     len(result["added"]), len(result["updated"]), result["skipped"])
            return result
        finally:
            self._running = False

    async def _apply(self, answer: dict) -> dict:
        """Keep the answer's facts: not secrets, not duplicates, at most MAX_NEW, changes first."""
        rows = await memory._q("SELECT * FROM info_memories ORDER BY ts DESC")
        by_id = {r["id"]: r for r in rows}
        added: list[dict] = []
        updated: list[dict] = []
        skipped = 0
        hub = self.agent.hub
        for u in answer.get("update", []):
            if len(added) + len(updated) >= MAX_NEW:
                skipped += 1
                continue
            old, fact = by_id.get(u["id"]), memory.clean_fact(u["fact"])
            if (old is None or not fact or memory.looks_secret(fact) or memory.near_duplicate(fact, old["fact"])
                    or await memory.find_duplicate(fact, [r for r in rows if r["id"] != old["id"]])):
                skipped += 1
                continue
            before = await memory.update_fact(old["id"], fact, u.get("category"), "review")
            if before is None:
                skipped += 1
                continue
            by_id[old["id"]] = {**old, "fact": fact}
            rows = [by_id[old["id"]] if r["id"] == old["id"] else r for r in rows]
            updated.append({"id": old["id"], "fact": fact, "previous": before["fact"]})
            await memory.saved_event(hub, old["id"], fact, u.get("category") or old.get("category"), "review",
                                     before["fact"])
        for a in answer.get("add", []):
            if len(added) + len(updated) >= MAX_NEW:
                skipped += 1
                continue
            fact = memory.clean_fact(a["fact"])
            if not fact or len(fact) < 8 or memory.looks_secret(fact) or await memory.find_duplicate(fact, rows):
                skipped += 1
                continue
            mid = await memory.add_fact(fact, a.get("category"), "review")
            rows.insert(0, {"id": mid, "fact": fact})
            added.append({"id": mid, "fact": fact})
            await memory.saved_event(hub, mid, fact, a.get("category"), "review", None)
        return {"added": added, "updated": updated, "skipped": skipped}

    # -- what the Memory tab shows
    def key_ready(self, model) -> bool:
        p = llm.provider(model)
        return bool(model) and (not p.key or bool(p.key_optional) or bool(secrets.get(p.key)))

    async def status(self) -> dict:
        s = self.settings
        model = llm.fast(s)
        facts = await memory._q("SELECT fact FROM info_memories ORDER BY ts DESC LIMIT ?", (LIST_MAX,))
        tokens_in = (len(INSTRUCTIONS) + sum(len(r["fact"]) + 8 for r in facts)) // 4 \
            + TYPICAL_TURNS * TYPICAL_TURN_TOKENS
        cost, meta = usage_mod.cost_of(model, {"input_tokens": tokens_in, "output_tokens": TYPICAL_OUTPUT_TOKENS})
        return {"enabled": self.enabled(), "available": self.key_ready(model), "model": str(model),
                "provider": llm.provider(model).label, "cost_usd": cost if meta["cost_source"] == "list" else None,
                "tokens_in": tokens_in, "tokens_out": TYPICAL_OUTPUT_TOKENS, "idle_s": int(IDLE_S),
                "every_turns": EVERY_TURNS, "max_new": MAX_NEW, "waiting": len(self.buf)}

    def register(self) -> None:
        @self.agent.hub.command("memory.auto")
        async def _auto(data, client):
            return await self.status()
