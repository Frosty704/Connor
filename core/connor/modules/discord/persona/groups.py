"""Group DMs for the persona. A deliberate exception to "auto-reply friends always get a reply",
which stays for one-to-one DMs: in a group, people mostly talk to each other.

Each group in settings.modules.discord.groups has one of three modes:

  off         the group is read and shown, the persona says nothing
  addressed   replies when someone uses the owner's name or an alias, or replies to their message
  everything  waits for the conversation to settle, reads everything since the owner's account
              last spoke, and writes ONE reply about it

A group's messages live in persona_group_messages, apart from everything that learns the owner's
style or searches their DMs (persona_messages). Writing a reply retrieves nothing from those DMs,
so a friend's private chat can't reach a room full of other people.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from types import SimpleNamespace

from .... import llm, personas
from ....db import db
from ....personas import store as personas_store
from ....personas import voice as personas_voice
from ..common import find_group, group_id, group_key, strip_prefix
from . import analyze, generate, store
from .friends import norm_name

log = logging.getLogger(__name__)

OFF, ADDRESSED, EVERYTHING = "off", "addressed", "everything"
ADDRESSED_GAP_S = 20.0        # someone spoke to the owner: don't make them wait out the long gap
MAX_MESSAGES = 2              # one reply, which may run to a second short line
SHOWN_LINES = 30              # lines of the chat the model reads
EARLIER_LINES = 10            # of those, how many from before the owner's account last spoke
OUT_MATCH_S = 300             # how long a sent line is looked for when it's read back
PEOPLE_NOTES = 4
NOTE_CHARS = 100


def _fold(s: str) -> str:
    return unicodedata.normalize("NFKC", str(s or "")).casefold()


def says_name(text: str, names: list[str]) -> bool:
    """Is one of these names in the text as a word of its own? "Sam" isn't in "Samsung"."""
    t = _fold(text)
    return any(re.search(rf"(?<!\w){re.escape(n)}(?!\w)", t) for n in (_fold(x).strip() for x in names) if len(n) >= 2)


def reply_due(mode: str, first_new: float, last_new: float, last_spoke: float, quiet_s: float, max_wait_s: float,
              min_gap_s: float, burst_s: float) -> float:
    """When a reply may be written. "everything": once the chat has been quiet for quiet_s, or
    max_wait_s after the first new message if it never settles. "addressed": a short pause, so
    a follow-up line is covered. Neither comes sooner than the gap since the last reply."""
    if mode == EVERYTHING:
        return max(min(last_new + quiet_s, first_new + max_wait_s), last_spoke + min_gap_s)
    return max(last_new + burst_s, last_spoke + min(min_gap_s, ADDRESSED_GAP_S))


def since_me(recent: list[dict]) -> list[dict]:
    """What was said after the owner's account last spoke, whoever wrote that line."""
    for i in range(len(recent) - 1, -1, -1):
        if recent[i].get("author") == "me":
            return recent[i + 1:]
    return list(recent)


@dataclass
class _Chat:
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    first_new: float = 0.0        # the window of messages waiting for a reply; 0 = none
    last_new: float = 0.0
    addressed: list[dict] = field(default_factory=list)
    tried: float = 0.0            # last time a reply was attempted, sent or not
    owner_spoke: float = 0.0


class GroupDesk:
    def __init__(self, svc):
        self.svc = svc
        self._chats: dict[str, _Chat] = {}
        self._out: dict[str, list[tuple[float, str, str]]] = {}    # key -> (ts, text, via) going out
        self._now = time.time                                       # tests replace

    # ------------------------------------------------------------------ settings
    @property
    def ds(self):
        return self.svc.ds

    def group(self, key: str):
        return find_group(getattr(self.ds, "groups", []), key)

    def listing(self) -> list[dict]:
        """Every group that's known: {key, id, name, configured, mode}."""
        fn = getattr(self.svc.bridge, "known_groups", None)
        known = list(fn()) if fn else [{"id": g.id, "name": g.name, "configured": True} for g in self.ds.groups]
        out = []
        for g in known:
            s = self.group(g["id"])
            out.append({**g, "key": group_key(g["id"]), "name": g["name"] or f"Group {g['id'][-4:]}",
                        "mode": s.mode if s is not None else OFF})
        return out

    def label(self, key: str) -> str:
        """A group's name for the screen and for the model, never for finding it."""
        return next((g["name"] for g in self.listing() if g["key"] == key), key)

    def owner_names(self) -> list[str]:
        s = self.svc.core.settings.s
        acct = (getattr(self.svc.bridge, "status", None) or {}).get("account") if self.svc.bridge is not None else None
        acct = acct if isinstance(acct, dict) else {}
        return [n for n in (s.general.user_name, acct.get("display"), acct.get("username"),
                            *(self.ds.self_names or []), *(self.ds.self_aliases or [])) if n]

    def addressed(self, key: str, m: dict) -> bool:
        """Did this message speak to the owner: their name or an alias in it, or a reply to them?"""
        if says_name(str(m.get("text") or ""), self.owner_names()):
            return True
        ref = str(m.get("reply_to") or "")
        if ref and store.group_author(group_id(key), ref) == "me":
            return True
        return bool(m.get("reply_to_name")) and says_name(str(m["reply_to_name"]), self.owner_names())

    # ------------------------------------------------------------------ reading
    def expect(self, key: str, messages: list[str], via: str) -> None:
        """Lines about to go out from Connor. Noted first: the bridge can read one back before
        the send has returned, and it must not look like the owner typing in Discord."""
        now = self._now()
        lst = self._out.setdefault(key, [])
        lst[:] = [x for x in lst if now - x[0] < OUT_MATCH_S]
        lst.extend((now, self._out_text(m), via) for m in messages)

    def unexpect(self, key: str, messages: list[str]) -> None:
        drop = {self._out_text(m) for m in messages}
        self._out[key] = [x for x in self._out.get(key, []) if x[1] not in drop]

    def _out_text(self, m: str) -> str:
        t = m.strip()
        return "[media]" if self.svc._is_marker(t) else self.svc._norm_text(t)

    def _claim(self, key: str, m: dict) -> str:
        """How a line of the owner's account got out: auto or typed through Connor, or "" for one
        written in Discord itself. Each expected line is claimed once."""
        lst = self._out.get(key) or []
        text = self.svc._norm_text(strip_prefix(self.svc._prefix(key), str(m.get("text") or "")))
        media = bool(m.get("attachments"))
        for x in lst:
            if x[1] == text or (x[1] == "[media]" and media):
                lst.remove(x)
                return x[2]
        return ""

    async def on_message(self, key: str, msg: dict) -> None:
        """From the bridge: a new message in a group, the owner's included."""
        await self.arrive(key, msg, trigger=True)

    async def arrive(self, key: str, msg: dict, trigger: bool) -> bool:
        """File one message, once, however it got here. True if it was new. A line older than the
        newest one known is history coming into view: it's stored and sets nothing off."""
        cid = group_id(key)
        if await asyncio.to_thread(store.group_author, cid, msg["id"]):
            return False
        ts = float(msg.get("ts") or self._now())
        latest = ts > await asyncio.to_thread(store.group_last_ts, cid)
        me = msg.get("author") == "me"
        via = self._claim(key, msg) if me else ""
        if not await asyncio.to_thread(store.group_add, cid, msg, via):
            return False
        if latest and not via:
            atts = [{"url": a.get("url", ""), "kind": a.get("kind", ""), "name": a.get("name", "")}
                    for a in (msg.get("attachments") or []) if isinstance(a, dict)][:8]
            await self.svc.hub.emit("persona.incoming", {
                "friend": key, "group": True, "author": "me" if me else "them", "name": msg.get("name") or "",
                "text": str(msg.get("text") or ""), "ts": ts, "id": msg.get("id"), "attachments": atts})
        if me:
            if latest and via != "auto":
                self.owner_spoke(key)
        elif latest and trigger:
            self._consider(key, msg)
        return True

    def owner_spoke(self, key: str) -> None:
        """The owner said something themselves. What came before it is answered, as far as a
        reply goes, and a reply about to go out stands down."""
        st = self._chats.get(key)
        if st is None:
            return
        st.owner_spoke = self._now()
        st.first_new = st.last_new = 0.0
        st.addressed = []
        st.wake.set()

    def reset(self, key: str) -> None:
        """The group's context was cleared: what was waiting for a reply is dropped with it."""
        st = self._chats.get(key)
        if st is not None:
            st.first_new = st.last_new = 0.0
            st.addressed = []
            st.wake.set()

    def _consider(self, key: str, msg: dict) -> None:
        g = self.group(key)
        if g is None or g.mode == OFF or not self.svc.enabled or self.svc.paused:
            return
        if g.mode == ADDRESSED and not self.addressed(key, msg):
            return
        st = self._chats.setdefault(key, _Chat())
        now = self._now()
        st.first_new = st.first_new or now
        st.last_new = now
        if g.mode == ADDRESSED:
            st.addressed.append(msg)
        st.wake.set()
        k = norm_name(key)
        t = self.svc._tasks.get(k)
        if t is None or t.done():
            self.svc._tasks[k] = asyncio.create_task(self._run(key), name=f"persona-{key}")

    async def read(self, key: str, trigger: bool = True) -> list[dict]:
        """The chat as it is now, oldest first: live from the bridge, and older lines from the
        table. A line nobody had seen yet counts as arriving, unless the table was empty: then
        this is the first look at the group, and old messages must not set anything off."""
        cid = group_id(key)
        live: list[dict] = []
        try:
            live = list(await self.svc.bridge.recent_messages(key, limit=50) or [])
        except Exception:
            log.exception("reading the group failed")
        known = await asyncio.to_thread(store.group_last_ts, cid)
        stored = await asyncio.to_thread(store.group_known, cid, [str(m.get("id")) for m in live])
        for m in sorted(live, key=lambda x: float(x.get("ts") or 0)):
            if m.get("id") and str(m["id"]) not in stored:
                await self.arrive(key, dict(m), trigger=bool(trigger and known))
        self.svc._unprefixed(key, live)
        older = await asyncio.to_thread(store.group_recent, cid, generate.RECENT_IN_PROMPT, None)
        sent = {str(m["id"]) for m in older if m.get("by_connor")}      # the live read says who wrote it, not how
        for m in live:
            if m.get("author") == "me" and str(m.get("id")) in sent:
                m["by_connor"] = True
        seen = {str(m.get("id")) for m in live}
        rows = [{**m, "local": True} for m in self.svc._unprefixed(key, older) if str(m["id"]) not in seen]
        return sorted(rows + live, key=lambda m: float(m.get("ts") or 0))

    async def show(self, key: str) -> dict:
        """The owner opened this group in the Discord sub-tab: read it now, as asked. Only then, for
        a group that isn't set up, because reading marks it read on all their devices."""
        b = self.svc.bridge
        if b is None or not group_id(key):
            return {"ok": False, "error": "The background Discord client isn't available."}
        st = b.readiness() if hasattr(b, "readiness") else "ready"
        if st != "ready":
            return {"ok": False, "state": st, "error": ""}
        return {"ok": True, "count": len(await self.read(key))}

    # ------------------------------------------------------------------ deciding when
    async def _wait(self, st: _Chat, seconds: float) -> None:
        st.wake.clear()
        try:
            await asyncio.wait_for(st.wake.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def _last_spoke(self, key: str, st: _Chat) -> float:
        rows = await db.query("SELECT MAX(ts) t FROM persona_log WHERE action='group_sent' AND friend=?", (key,))
        return max(float(rows[0]["t"] or 0), st.tried)

    async def due_in(self, key: str, st: _Chat, mode: str) -> float:
        d = self.ds
        at = reply_due(mode, st.first_new, st.last_new, await self._last_spoke(key, st), float(d.group_quiet_s),
                       float(d.group_max_wait_s), float(d.group_min_gap_s), float(d.burst_wait_s or 0))
        return at - self._now()

    async def _run(self, key: str) -> None:
        st = self._chats[key]
        try:
            while st.first_new:
                g = self.group(key)
                if g is None or g.mode == OFF:
                    st.first_new = st.last_new = 0.0
                    return
                wait = await self.due_in(key, st, g.mode)
                if wait > 0:
                    await self._wait(st, wait)
                    continue
                await self._reply(key, g, st)
        except asyncio.CancelledError:
            log.info("persona: group reply task for %s cancelled", key)
            st.first_new = st.last_new = 0.0
            raise
        except Exception:
            log.exception("persona group reply failed for %s", key)
            st.first_new = st.last_new = 0.0

    async def blocked(self, key: str) -> str:
        """Why no reply may go out now, "" if one may. A pause isn't made up for afterwards: a
        reply to a conversation that's over would make no sense."""
        svc = self.svc
        if not svc.enabled or svc.paused:
            return "persona paused/disabled"
        if svc.bridge is None:
            return "no Discord bridge"
        return ""

    # ------------------------------------------------------------------ the reply
    async def _reply(self, key: str, g, st: _Chat) -> None:
        svc = self.svc
        started = self._now()
        addressed, st.addressed = st.addressed, []
        st.first_new = st.last_new = 0.0            # what arrives from here on is the next window
        st.tried = started
        why = await self.blocked(key)
        if why:
            await svc._log(key, "skipped", "", [], None, why)
            return
        recent = svc.after_cut(key, await self.read(key, trigger=False))     # a cleared context: nothing older
        read_at = self._now()                       # a line of the owner's before this is in `recent`
        addressed = svc.after_cut(key, addressed)
        new = since_me(recent)
        if not new or (g.mode == ADDRESSED and not any(self.addressed(key, m) for m in new)):
            return                                  # the owner got there first
        reply = await self.write(key, g, recent, new, addressed)
        said = self._said(new)
        if not reply.messages:
            await svc._log(key, "skipped", said, [], reply.confidence, reply.reason or "nothing to add",
                           meta=reply.log_meta())
            return
        if await self._held(key, reply, said):
            return
        last_id = max((int(m["id"]) for m in new if str(m.get("id") or "").isdigit()), default=0)
        for attempt in range(2):
            lo, hi = self.ds.reply_delay_s
            delay = svc._rng.uniform(float(min(lo, hi)), float(max(lo, hi)))
            await svc.hub.emit("persona.pending", {"friend": key, "messages": reply.messages,
                                                   "send_at": self._now() + delay})
            await svc._sleep(delay)
            if await self.blocked(key):
                await svc._log(key, "aborted", said, reply.messages, reply.confidence, "kill switch or limit",
                               meta=reply.log_meta())
                return
            async with svc._owner_send(norm_name(key)):     # the owner's text going out now: see how it ends
                pass
            latest = await self.read(key, trigger=False)
            after = [m for m in latest if str(m.get("id") or "").isdigit() and int(m["id"]) > last_id]
            mine = [m for m in after if m.get("author") == "me" and not svc._sent_by_connor(key, m)]
            # > and not >=: the clock ticks every ~15 ms, and a line in that read can share its tick
            if mine or st.owner_spoke > read_at or svc._owner_sent.get(norm_name(key), 0) >= started:
                await svc._log(key, "aborted", said, reply.messages, reply.confidence, "you replied yourself",
                               meta=reply.log_meta())
                return
            theirs = [m for m in after if m.get("author") == "them"]
            if not theirs or attempt:
                break
            # more was said while this waited: one rewrite, so it isn't behind the conversation
            latest = svc.after_cut(key, latest)
            new = since_me(latest)
            said, last_id = self._said(new), max(last_id, max(int(m["id"]) for m in theirs))
            reply = await self.write(key, g, latest, new, addressed)
            if not reply.messages:
                await svc._log(key, "skipped", said, [], reply.confidence, reply.reason or "nothing to add",
                               meta=reply.log_meta())
                return
            if await self._held(key, reply, said):
                return
        await self._send(key, reply, said)

    async def _held(self, key: str, reply: generate.Reply, said: str) -> bool:
        """The same safety hand-off as a DM: a reply that raises someone's safety becomes a draft and
        an urgent notification, and is never sent as the owner. Safe mode only (_safety_why)."""
        safety = self.svc._safety_why(key, reply)
        if not safety:
            return False
        who = SimpleNamespace(name=key, auto_reply=True, notes="", aliases=[], profile="")
        try:
            await self.svc._hand_off(who, {"text": said, "ts": self._now()}, reply, safety)
        finally:
            self.svc._stage.pop(norm_name(key), None)
        return True

    @staticmethod
    def _said(new: list[dict]) -> str:
        return "\n".join(f"{generate.group_who(m)}: {str(m.get('text', ''))[:120]}" for m in new[-6:])

    async def _send(self, key: str, reply: generate.Reply, said: str) -> None:
        svc = self.svc
        self.expect(key, reply.messages, "auto")
        sent = await svc._send_all(key, reply.messages, reply.reply_to)
        if sent < len(reply.messages):
            self.unexpect(key, reply.messages[sent:])
            await svc._log(key, "send_failed", said, reply.messages, reply.confidence,
                           f"bridge.send failed after {sent}", meta=reply.log_meta())
            await svc.hub.notify(f"Discord: couldn't reply in {self.label(key)}", "The bridge failed to send.",
                                 level="warn")
            return
        out = svc.outgoing(key, reply.messages)
        await svc._log(key, "group_sent", said, out, reply.confidence, reply.reason, meta=reply.log_meta())
        data = {"friend": key, "label": self.label(key), "incoming": said, "messages": out,
                "confidence": reply.confidence}
        await svc.hub.card("discord_autoreply", data)
        await svc.hub.emit("persona.sent", {**data, "auto": True, "ts": self._now()})

    def people_notes(self, shown: list[dict]) -> list[str]:
        """A line on members who are friends, from the owner's own note. Only those who are in
        what the model reads, cut short, and never the generated per-friend text, which is
        made from their private chat."""
        out: list[str] = []
        for name in dict.fromkeys(str(m.get("name") or "") for m in shown if m.get("author") == "them"):
            f = self.svc.find_friend(name)
            note = " ".join(str(getattr(f, "notes", "") or "").split())
            if note and len(out) < PEOPLE_NOTES:
                out.append(f"{name}: {note[:NOTE_CHARS]}")
        return out

    async def write(self, key: str, g, recent: list[dict], new: list[dict],
                    addressed: list[dict]) -> generate.Reply:
        """One reply about the conversation. The owner's profile and measured habits give the
        style; the DM history isn't touched, neither examples nor older moments."""
        svc = self.svc
        s = svc.core.settings.s
        me = s.general.user_name or "the user"
        model = svc.reply_model()
        recent, new, addressed = (svc.after_cut(key, x) for x in (recent, new, addressed))
        try:
            client = await svc.client(model)
            if client is None:
                return generate.Reply([], 0.0, True, llm.missing_key_message(model))
            v = personas.resolve(self.ds.surface, g.profile or "", s, personas_store.ME, conversation=True)
            own = v.pid == personas_store.ME
            measured = own or v.history
            said = " ".join(str(m.get("text", "")) for m in new)
            examples = ""
            if personas_voice.group_takes_lines(v):      # reply lines only, never who they were said to
                found = await asyncio.to_thread(personas_voice.lines_for, v, said, svc._rng)
                examples = "\n".join(f"ME: {line[:240]}" for line in found)
            stats = svc._stats() if own else personas_store.read_stats(v.pid)
            ep: dict = {}
            if own:
                try:
                    ep = await asyncio.to_thread(store.emoji_profile)
                except Exception:
                    log.debug("emoji profile failed", exc_info=True)
            elif measured:
                ep = svc._emoji_from_stats(stats)
            favs = await svc._favorite_gifs()
            rate = generate.laugh_rate(stats)
            label = self.label(key)
            unf = svc.unfiltered                    # settings persona_safety
            shown = recent[-max(SHOWN_LINES, len(new)):]
            cut = len(shown) - len(new)
            earlier = shown[max(0, cut - EARLIER_LINES):cut]
            lines = earlier + shown[cut:]
            system = generate.build_group_system(
                me, label, personas_voice.own_profile_text(v, me) if own else "", analyze.stats_brief(stats) if stats else "",
                g.notes or "", self.people_notes(lines), g.mode, emoji=generate.emoji_guidance(me, ep),
                gif_titles=svc._relevant_gif_titles(favs, lines, None, k=12, extra_random=4),
                laugh=generate.laughter_guidance(me, rate) if measured else "",
                voice="" if own else personas_voice.discord_block(v, me, "the group"), unfiltered=unf,
                examples=examples)
            targets = generate.reply_targets(lines)
            content = generate.build_group_content(label, earlier, shown[cut:], targets, addressed, g.notes or "",
                                                   measured, hold=svc.safety_held(key))
            images = await svc._media_blocks(model, lines, None)
            if images:
                content = images + [{"type": "text", "text": "(images/GIF frames from the latest messages above)\n\n"
                                                             + content}]
            extra = generate.request_options(model, getattr(self.ds, "persona_effort", "low"),
                                             bool(getattr(self.ds, "persona_thinking", False)))
            reply = await generate.generate_reply(client, model, system, content, incoming_text=said, auto=True,
                                                  extra=extra, unfiltered=unf)
            if measured:
                last = {"text": said}
                reply = await svc._limit_laughter(reply, lines, rate, client, model, system, content, last, True, extra)
            svc._limit_echo(reply, lines, own)
            reply = svc._finish_reply(reply, favs, ep, [], targets, measured, svc.heard_texts(lines))
            reply.profile, reply.detail = v.pid, v.detail       # for persona_log: what this reply was built from
            reply.messages = reply.messages[:MAX_MESSAGES + 1 if reply.gif or reply.image else MAX_MESSAGES]
            return reply
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("persona group generation failed")
            return generate.Reply([], 0.0, True, f"generation failed: {type(e).__name__}: {e}", model=model)

    # ------------------------------------------------------------------ the Discord sub-tab
    async def conversations(self) -> list[dict]:
        out = []
        for g in self.listing():
            if not g["configured"]:         # only groups the owner added: Discord tab offers the rest
                continue
            last = await asyncio.to_thread(store.group_last_ts, g["id"])
            # a group stays listed before anything's been read in it: it's there to be opened
            out.append({"id": f"discord:{g['key']}", "label": g["name"], "kind": "discord", "friend": g["key"],
                        "group": True, "mode": g["mode"], "last_ts": max(last, 1.0), "pending": 0,
                        "configured": g["configured"]})
        return out

    def history(self, key: str, limit: int, before: float | None) -> tuple[list[dict], bool]:
        rows = store.group_recent(group_id(key), int(limit) + 1, before)
        more = len(rows) > limit
        rows = rows[-limit:] if limit else rows
        conv = f"discord:{key}"
        items = [{"ts": m["ts"], "friend": key, "conversation": conv, "type": "dm", "group": True, "author": m["name"],
                  "dir": "out" if m["author"] == "me" else "in", "via": m["via"] or None, "messages": [m["text"]],
                  "attachments": m["attachments"]} for m in rows]
        # where a cleared context starts, within this page (or after it, on the newest page)
        lo = rows[0]["ts"] if rows and more else 0.0
        hi = before or 1e18
        cuts = db.query_sync("SELECT ts FROM persona_log WHERE action='context_cleared' AND friend=? AND ts>=? AND ts<?",
                             (key, lo, hi))
        if cuts:
            items = sorted(items + [{"ts": c["ts"], "friend": key, "conversation": conv, "type": "context_cut"}
                                    for c in cuts], key=lambda it: it["ts"])
        return items, more
