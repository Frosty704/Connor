"""Persona service ("persona"): policy + draft flow for replying to Discord DMs as the user.

Incoming DM (from the discord_bridge) from a configured friend:
  persona disabled / paused      -> ignored (logged)
  wait burst_wait_s, then generate a reply in the user's voice
  friend.auto_reply ON  -> ALWAYS auto-send (confidence/escalation ignored; the model runs
                           with auto rules: non-committal on plans/money, honest about
                           Connor if sincerely asked). Only stops: empty reply, no bridge,
                           kill switch. (There are no quiet hours and no hourly cap on replies.)
      -> wait a human-ish delay (reply_delay_s), re-check the conversation (user replied
         manually -> abort; newer messages -> regenerate, the third time -> skipped), re-check
         kill switch (-> abort) and the stops above (-> skipped), send.
  friend.auto_reply OFF -> not answered: no model call, no draft, one 'skipped' row per message.
  A stop (no client, an empty reply) is logged as skipped, not drafted.
  A reply that raises someone's safety (Safe mode only) is the one thing held: a draft
  (persona_drafts) + `discord_draft` card + an alarm notification + a spoken "send it?" through
  hub.confirm (kind discord_safety, which always waits for a yes; a timeout keeps it pending, an
  explicit "no" skips it). A send that fails partway keeps the unsent rest as a draft, and the
  agent's "draft a reply" makes one on request.

Kill switch: settings.modules.discord.persona_enabled (checked on receipt AND right before any
automatic send) and `persona.pause {minutes?}` (persisted; omit minutes = until resume).
Unknown senders are ignored entirely.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from .... import llm, paths, personas, secrets
from ....db import db
from ....personas import links as personas_links
from ....personas import registry as personas_registry
from ....personas import store as personas_store
from ....personas import voice as personas_voice
from ..common import apply_prefix, chat_prefix, clean_recipient, is_channel, is_group, strip_prefix
from . import analyze, generate, ingest, media, retrieve, store
from .friends import match_friend, norm_name
from .groups import GroupDesk

log = logging.getLogger(__name__)

_sdk_lock = threading.Lock()
FOREVER = -1.0
GIF_MARKER = re.compile(r"^\[GIF: (.+)\]$")       # favorite GIF sent through the picker
IMAGE_MARKER = re.compile(r"^\[IMAGE: (.+)\]$")   # web image (search query) sent as an attachment
CARD_MARKER = re.compile(r"^\[CARD: (\d+)(?: \| .*)?\]$")    # a recent Connor card, sent as a picture
CARDS_OFFERED = 6                                 # shareable cards listed for the model
CARD_MAX_AGE_S = 6 * 3600
SAFETY_HOLD_S = 30 * 60                           # after a safety hand-off, that topic stays with the owner
SAFETY_KIND = "discord_safety"                    # its confirm kind: in no Confirmations group, so it always asks
UNANSWERED_WHY = "auto-reply off"                 # why a listed friend's message got no reply (logged as skipped)
READ_BACK_S = 300                                 # a sent message and its copy read back from the DM
START_WAIT_S = 150.0                              # the Discord sub-tab's Send, when the client has to start first
PREFIXES_SEEN_KEY = "prefixes_seen"               # persona_meta: every chat prefix the settings have held
PREFIXES_SEEN_MAX = 200
# common words ignored when looking up older related conversation
_STOP = set("""that this with have what when your just like dont dont about there they them then than
were will would could should been from into yeah yea lmao nice okay sure really think know going want
gonna wanna also some more much very here where which their thats whats im ive its youre""".split())


def _import_anthropic():
    with _sdk_lock:
        import anthropic
        return anthropic


def voice_of(meta: Any) -> dict:
    """Which voice wrote a reply, from a persona_log row's meta (a JSON string or the dict):
    {"profile": id, "detail": "card" | "full"}. {} for a row written before the meta was kept, and
    for rows with no generated reply, so nothing is shown for them."""
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            return {}
    if not isinstance(meta, dict) or not meta.get("profile"):
        return {}
    return {"profile": str(meta["profile"]), "detail": str(meta.get("detail") or "")}


def _short(s: str, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _backup_prefixes(data_dir: Any) -> set[str]:
    """Every non-empty prefix of a friend or group in the settings backups next to settings.json
    (`settings.backup-*.json`). Read only; a backup that can't be read counts for nothing."""
    found: set[str] = set()
    try:
        files = sorted(data_dir.glob("settings.backup-*.json"))
    except OSError:
        return found
    for f in files:
        try:
            section = ((json.loads(f.read_text(encoding="utf-8")) or {}).get("modules") or {}).get("discord") or {}
            for chat in [*(section.get("friends") or []), *(section.get("groups") or [])]:
                p = str(chat.get("prefix") or "").strip() if isinstance(chat, dict) else ""
                if p:
                    found.add(p)
        except (OSError, ValueError, AttributeError, TypeError):
            log.debug("reading a settings backup for prefixes failed", exc_info=True)
    return found


class _AdHocFriend:
    """Stand-in for a name that isn't in settings (agent drafting only; never auto-sends)."""

    def __init__(self, name: str, profile: str = ""):
        self.name, self.user_id, self.auto_reply, self.notes, self.aliases = name, "", False, "", []
        self.profile, self.detail = profile, "default"


class _History:
    """History source "discord:<friend>" (connor/agent/history.py) backed by the persona log."""
    prefix = "discord"
    in_all = False                       # DMs show in the Discord sub-tab only

    def __init__(self, svc: "PersonaService"):
        self.svc = svc

    async def items(self, name, limit, before, earlier=False):
        return await self.svc.history_items(name, limit, before, earlier=earlier)

    async def conversations(self):
        return await self.svc.conversation_list()


class PersonaService:
    name = "persona"

    def __init__(self, core):
        self.core = core
        self.hub = core.hub
        self.bridge: Any = None
        self.llm_client: Any = None        # tests inject a fake; else agent's / our own client
        self._own_client: Any = None
        self._index: retrieve.ExampleIndex | None = None
        self._tasks: dict[str, asyncio.Task] = {}
        self._stage: dict[str, str] = {}
        self._connor_sent: dict[str, list[tuple[float, str]]] = {}   # friend -> (ts, text) Connor sent
        self._owner_sends: dict[str, asyncio.Lock] = {}              # friend -> held while the user's text goes out
        self._owner_sent: dict[str, float] = {}                      # friend -> when the user's text last went out
        self._unanswered_seen: deque[tuple[str, str]] = deque(maxlen=200)   # (friend, message id) already logged as skipped
        self._build_task: asyncio.Task | None = None
        self._build_pid = ""             # the voice a build is making ("" = your own profile)
        self._build_active = False       # a build is between its first and last call (a `wait` build has no task)
        self._cancel_build = False       # Cancel was pressed: checked before each call of the build
        self._plan_cache: tuple[tuple, dict] | None = None     # (corpus key, what each level would send): see _you_plan
        self._voice_plans: dict[str, tuple[tuple, tuple[dict, int]]] = {}     # voice id -> (file key, (efforts, lines)): see _voice_plan
        self._plan_gen = 0               # counts the times the plan was dropped, so a plan worked out meanwhile is not kept
        self._attach_task: asyncio.Task | None = None
        self._draft_confirms: dict[int, str] = {}
        self._expect_draft: int | None = None
        self._paused_until: float = 0.0
        self._cuts: dict[str, float] | None = None     # chat key -> its context starts here (meta "context_cuts")
        self._holds: dict[str, float] | None = None    # chat key -> safety topic held until (meta "safety_holds")
        self._clock = time.time              # tests replace (the hold's expiry)
        self._prefix_hist: list[str] | None = None   # every prefix a chat has had, longest first (_prefix_history)
        self._backup_prefixes: set[str] | None = None    # those in the settings backups, read once
        try:                                 # settings persona_safety as last seen (start, _on_settings)
            self._safety_mode = getattr(self.ds, "persona_safety", "safe")
        except Exception:
            self._safety_mode = "safe"
        self._sleep = asyncio.sleep          # tests replace
        self._rng = random.Random()
        self.groups = GroupDesk(self)        # group DMs: their own rules, see groups.py
        self._register_commands()

    # ================================================================== lifecycle
    async def start(self) -> None:
        store.ensure_schema()
        # lines Connor sent in the owner's name that are already stored as the account's: marked, so
        # they never teach the owner's style. Flag only, repeatable, nothing is rewritten or deleted
        try:
            await asyncio.to_thread(self._note_prefixes, self.ds)    # the prefixes in use now join the history
            n = await asyncio.to_thread(store.mark_connor_sent, self._unprefix_sent)
            if n:
                log.info("persona: marked %d stored line(s) as sent by Connor, not the owner's own words", n)
        except Exception:
            log.exception("persona: marking Connor's own sent lines failed")
        # DM-history search index: builds once in the background (batched), then kept by triggers
        try:
            from . import search
            await asyncio.to_thread(search.ensure_index, True)
        except Exception:
            log.exception("persona search index init failed")
        self._paused_until = float(store.meta_get("paused_until", 0.0) or 0.0)
        self._cuts = self._holds = None              # read again from persona_meta on first use
        self._safety_mode = getattr(self.ds, "persona_safety", "safe")
        if self.unfiltered:
            self._drop_holds()                       # e.g. holds stored under Safe mode, then switched offline
        self.hub.on_event(self._on_hub_event)
        try:
            self.core.settings.on_change(self._on_settings)
        except Exception:
            log.debug("settings store without on_change")
        if not self.attach_bridge():
            self._attach_task = asyncio.create_task(self._attach_loop(), name="persona-attach")
        from ....agent import history
        history.register_source("discord", _History(self))      # Discord sub-tab: one conversation per friend
        personas_registry.set_examples(personas_store.ME, self._owner_lines)
        personas_registry.set_sampler("discord", self.sample)

    async def stop(self) -> None:
        for t in [*self._tasks.values(), self._build_task, self._attach_task]:
            if t and not t.done():
                t.cancel()
        personas_registry.set_examples(personas_store.ME, None)
        personas_registry.set_sampler("discord", None)
        from ....agent import history
        if isinstance(history.sources().get("discord"), _History) and history.sources()["discord"].svc is self:
            history.unregister_source("discord")

    def attach_bridge(self, bridge: Any = None) -> bool:
        b = bridge or self.core.services.get("discord_bridge")
        if b is None or b is self.bridge:
            return b is not None
        self.bridge = b
        try:
            b.on_incoming(self._on_incoming)
            log.info("persona attached to discord_bridge")
        except Exception:
            log.exception("bridge.on_incoming failed")
        return True

    async def _attach_loop(self) -> None:
        for _ in range(60):
            await asyncio.sleep(2.0)
            if self.attach_bridge():
                return

    # ================================================================== state
    @property
    def ds(self):
        from ..settings import section
        return section(self.core.settings.s)

    @property
    def enabled(self) -> bool:
        return bool(self.ds.persona_enabled)

    @property
    def paused(self) -> bool:
        p = self._paused_until
        return p == FOREVER or p > time.time()

    def find_friend(self, *names_or_ids):
        return match_friend(self.ds.friends, *names_or_ids)

    def _on_settings(self, new, changed: set) -> None:
        from ..settings import section
        if "modules" in changed:
            try:
                self._note_prefixes(section(new))
            except Exception:
                log.debug("noting the prefixes in use failed", exc_info=True)
        mode = getattr(section(new), "persona_safety", "safe") if "modules" in changed else self._safety_mode
        if mode != self._safety_mode:
            self._safety_mode = mode
            self._drop_holds()                       # either way round, the new mode starts clean
        if "modules" in changed and not section(new).persona_enabled:
            loop = self.hub.loop
            if loop is not None:
                loop.call_soon_threadsafe(self._cancel_auto_tasks, "persona disabled")

    def _cancel_auto_tasks(self, why: str) -> int:
        n = 0
        for key, t in list(self._tasks.items()):
            if not t.done() and self._stage.get(key) != "confirm":
                t.cancel()
                n += 1
        if n:
            log.info("persona: cancelled %d pending reply task(s): %s", n, why)
        return n

    async def pause(self, minutes: float | None = None) -> dict:
        self._paused_until = FOREVER if not minutes or minutes <= 0 else time.time() + float(minutes) * 60
        await asyncio.to_thread(store.meta_set, "paused_until", self._paused_until)
        cancelled = self._cancel_auto_tasks("paused")
        await self._log(None, "paused", "", [], None, f"minutes={minutes or 'until resumed'}")
        await self.hub.emit("persona.paused", {"paused": True, "until": self._paused_until})
        return {"paused": True, "until": None if self._paused_until == FOREVER else self._paused_until,
                "cancelled": cancelled}

    async def resume(self) -> dict:
        self._paused_until = 0.0
        await asyncio.to_thread(store.meta_set, "paused_until", 0.0)
        await self.hub.emit("persona.paused", {"paused": False, "until": None})
        return {"paused": False}

    # ================================================================== cleared context, safety holds
    def _meta_map(self, attr: str, key: str) -> dict[str, float]:
        m = getattr(self, attr)
        if m is None:
            try:
                raw = store.meta_get(key, {}) or {}
            except Exception:
                log.debug("reading %s failed", key, exc_info=True)
                raw = {}
            m = {str(k): float(v) for k, v in raw.items() if isinstance(v, (int, float))} \
                if isinstance(raw, dict) else {}
            setattr(self, attr, m)
        return m

    def context_cut(self, name: str | None) -> float:
        """When this DM's (or group's) context starts: the persona reads nothing older. 0 = no cut."""
        return self._meta_map("_cuts", "context_cuts").get(norm_name(name), 0.0) if name else 0.0

    def after_cut(self, name: str | None, msgs: list[dict]) -> list[dict]:
        cut = self.context_cut(name)
        return [m for m in msgs if float(m.get("ts") or 0) >= cut] if cut else msgs

    async def clear_context(self, friend: str, strict: bool = False) -> dict:
        """From now on the persona reads nothing from before this moment in this chat: not the
        recent messages, older moments, examples or anything else built from them. Stored history
        and the Discord sub-tab are untouched. strict: the name must be a friend or a group."""
        name = clean_recipient(str(friend or ""))
        if not name:
            raise ValueError("Need a friend or a group.")
        if is_group(name):
            label = self.groups.label(name)
        else:
            f = self.find_friend(name)
            if f is None and strict:
                raise ValueError(f"There's no Discord friend called {name} in the Discord tab.")
            name = label = f.name if f is not None else name
        key = norm_name(name)
        ts = time.time()
        cuts = self._meta_map("_cuts", "context_cuts")
        cuts[key] = ts
        await asyncio.to_thread(store.meta_set, "context_cuts", cuts)
        cancelled = 0
        t = self._tasks.get(key)
        if t is not None and not t.done() and self._stage.get(key) != "confirm":
            t.cancel()
            cancelled = 1
        if is_group(name):
            self.groups.reset(name)
        await self._log(name, "context_cleared", "", [], None, "context cleared", ts=ts)
        await self.hub.emit("persona.context", {"friend": name, "label": label, "since": ts})
        return {"ok": True, "friend": name, "label": label, "since": ts, "cancelled": cancelled}

    @property
    def unfiltered(self) -> bool:
        """settings persona_safety: "safe" (the default) keeps every safety rule below; "unfiltered"
        turns them all off (no hand-off, no holds, no hold note, no safety field)."""
        return getattr(self.ds, "persona_safety", "safe") == "unfiltered"

    def _drop_holds(self) -> None:
        """Every stored hold goes: switching modes starts clean (and Unfiltered keeps none)."""
        self._holds = {}
        try:
            store.meta_set("safety_holds", {})
        except Exception:
            log.debug("clearing safety_holds failed", exc_info=True)

    def safety_held(self, name: str | None) -> bool:
        if self.unfiltered:
            return False
        return bool(name) and self._meta_map("_holds", "safety_holds").get(norm_name(name), 0.0) > self._clock()

    async def _hold_safety(self, name: str) -> None:
        holds = self._meta_map("_holds", "safety_holds")
        now = self._clock()
        for k in [k for k, v in holds.items() if v <= now]:
            del holds[k]
        holds[norm_name(name)] = now + SAFETY_HOLD_S
        await asyncio.to_thread(store.meta_set, "safety_holds", holds)

    def _safety_why(self, name: str, reply: generate.Reply) -> str:
        """Why this reply goes to the owner instead of out in their name, "" if it needn't. From the
        model's own output (generate.mark_safety); while a hold is on, anything near the topic too.
        Unfiltered: never."""
        if self.unfiltered:
            return ""
        if reply.safety:
            return "safety: a real person should answer this"
        if self.safety_held(name) and generate.near_safety(reply.messages + [reply.image]):
            return "safety topic on hold: a real person should answer this"
        return ""

    # ================================================================== LLM
    def reply_model(self) -> llm.Model:
        """The persona's own model when one is set, else Fast."""
        if self.ds.persona_model:
            return llm.ref(self.ds.persona_provider, self.ds.persona_model)
        return llm.fast(self.core.settings.s)

    async def client(self, model: str | None = None):
        if self.llm_client is not None:
            return self.llm_client
        model = model or llm.fast(self.core.settings.s)
        if llm.provider_id(model) != "anthropic":
            await asyncio.to_thread(_import_anthropic)
            return llm.get_client(model, timeout=120)
        agent = self.core.services.get("agent")
        if agent is not None and hasattr(agent, "client"):
            try:
                c = agent.client(model)
                if c is not None:
                    return c
            except Exception:
                log.exception("agent client failed")
        if self._own_client is None:
            key = secrets.get("anthropic_api_key")
            if not key:
                return None
            anthropic = await asyncio.to_thread(_import_anthropic)
            self._own_client = anthropic.AsyncAnthropic(api_key=key, max_retries=2, timeout=120)
        return self._own_client

    def _index_sync(self) -> retrieve.ExampleIndex:
        if self._index is None:
            # newest 60k messages per conversation: plenty of style examples without
            # loading years of history (1.5M+ rows) into memory
            convs = store.conversations(max_per_channel=60000)
            for rows in convs.values():
                self._unprefixed(rows[0]["friend"] if rows else "", rows)
            self._index = retrieve.ExampleIndex(retrieve.build_pairs(convs))
        return self._index

    def _owner_lines(self, query: str, k: int, anchors: int) -> list[str]:
        """The owner's own lines for another surface: what they said, never who to or what to."""
        hits = self._index_sync().search(query, k=k, anchors=anchors, rng=self._rng)
        return [line for p in hits for line in p.reply]

    async def sample(self, text: str, profile: str = "") -> dict:
        """One reply in a profile's voice, on request. Shown, never sent or stored as a draft."""
        f = _AdHocFriend("a friend", profile)
        r = await self.generate(f, [], {"text": str(text or "")[:800], "ts": time.time()}, sample=True)
        return {"messages": r.messages, "reason": r.reason, "guards": r.guards}

    def _prefix(self, friend_name: str) -> str:
        return chat_prefix(self.ds.friends, self.ds.groups, friend_name)

    def _unprefixed(self, friend_name: str, msgs: list[dict]) -> list[dict]:
        """The user's own messages without this DM's prefix (in place): sent messages are read
        back as the user's words, for style and for "did I already say this", and the prefix
        is neither. Rows from the store are dicts too."""
        p = self._prefix(friend_name)
        if p:
            for m in msgs:
                if m.get("author") == "me":
                    m["text"] = strip_prefix(p, m.get("text") or "")
        return msgs

    def _note_prefixes(self, ds: Any) -> None:
        """Remember every prefix a friend or group has now in persona_meta (`prefixes_seen`), so one that
        is changed later is still known as the prefix of the lines sent under it."""
        now = [str(getattr(x, "prefix", "") or "").strip() for x in [*(ds.friends or []), *(ds.groups or [])]]
        seen = store.meta_get(PREFIXES_SEEN_KEY, [])
        seen = [p for p in seen if isinstance(p, str)] if isinstance(seen, list) else []
        new = [p for p in dict.fromkeys(now) if p and p not in seen]
        if new:
            store.meta_set(PREFIXES_SEEN_KEY, (seen + new)[-PREFIXES_SEEN_MAX:])
        self._prefix_hist = None                     # read again on next use

    def _prefix_history(self) -> list[str]:
        """Every non-empty prefix a chat has ever had, longest first: those in use now, in
        `prefixes_seen`, and in the settings backups (friends and groups; read only, once, then kept
        until the prefixes change or the start-up marking begins)."""
        if self._prefix_hist is None:
            found: set[str] = set(self._current_prefixes())
            seen = store.meta_get(PREFIXES_SEEN_KEY, [])
            found.update(p.strip() for p in (seen if isinstance(seen, list) else []) if isinstance(p, str))
            if self._backup_prefixes is None:
                self._backup_prefixes = _backup_prefixes(paths.DATA)
            found |= self._backup_prefixes
            self._prefix_hist = sorted((p for p in found if p), key=lambda p: (-len(p), p))
        return self._prefix_hist

    def _current_prefixes(self) -> list[str]:
        try:
            return [str(getattr(x, "prefix", "") or "").strip()
                    for x in [*(self.ds.friends or []), *(self.ds.groups or [])]]
        except Exception:
            return []

    def _unprefix_sent(self, friend_name: str, text: str) -> str:
        """A line as it reads back in the chat, from persona_log or the store: without the chat's
        prefix, or one it had earlier, so a line sent under an old prefix still matches. Tries each
        prefix, the longest first, and stops at the first that strips."""
        text = str(text or "")
        for p in [self._prefix(friend_name), *self._prefix_history()]:
            out = strip_prefix(p, text)
            if out != text:
                return out
        return text

    def _mark_sent_live(self, friend_name: str, live: list[dict]) -> None:
        """Store the live messages and mark which of the account's own are lines Connor sent (worker
        thread). Matched against what it sent this friend lately: what it remembers from this run and
        what persona_log says, so a restart in between loses nothing. Each sent line explains one
        message (store.pair_sent). A mark made earlier is read back, so every call labels the same."""
        mine = [m for m in live if m.get("author") == "me" and m.get("id")]
        if mine:
            now = time.time()
            try:
                logged = store.recent_sent(friend_name, now - 1800, self._unprefix_sent)
            except Exception:
                log.debug("reading what was sent failed", exc_info=True)
                logged = []
            # a line in both counts once, with the stamp from the send itself: the log row is written after
            # the last message of a reply has gone out (seconds later), which would pull a line the owner
            # typed right after it into its place
            remembered = [(ts, s) for ts, s in list(self._connor_sent.get(norm_name(friend_name), [])) if now - ts < 1800]
            left_over = list(logged)
            for ts, s in remembered:
                twin = next((x for x in left_over if x[1] == s and -5 <= x[0] - ts <= 180), None)
                if twin:
                    left_over.remove(twin)
            sent = left_over + remembered
            ids = store.pair_sent(sent, [(str(m["id"]), float(m.get("ts") or 0), str(m.get("text") or ""))
                                         for m in mine])
            for m in mine:
                if str(m["id"]) in ids:
                    m["by_connor"] = True
        store.remember_live(friend_name, live)
        left = [str(m["id"]) for m in mine if not m.get("by_connor")]
        if left:
            known = store.connor_marked(left)
            for m in mine:
                if str(m["id"]) in known:
                    m["by_connor"] = True

    def outgoing(self, friend_name: str, messages: list[str]) -> list[str]:
        """Messages as they would reach this friend. The bridge adds the prefix itself when
        sending; this is the same rule for showing it (drafts, the log, cards)."""
        p = self._prefix(friend_name)
        return [apply_prefix(p, m) for m in messages]

    def invalidate(self) -> None:
        self._index = None
        self._plan_cache = None          # an import or a build changed what the plan is worked out from
        self._plan_gen += 1

    def _stats(self) -> dict:
        try:
            return json.loads(store.stats_path().read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}

    def _emoji_from_stats(self, stats: dict) -> dict:
        """The emoji_profile shape for a profile with its own measured habits (the store's reads
        the owner's messages only)."""
        e = (stats.get("overall") or {}).get("emoji") or {}
        n = (stats.get("overall") or {}).get("messages") or 0
        return {"messages": n, "unicode_rate": e.get("share", 0.0), "custom_rate": 0.0, "top_custom": [],
                "top_unicode": [x for x, _ in (e.get("top") or [])[:5]]}

    async def _examples_for(self, v: personas.Voice, query: str, friend_name: str) -> str:
        """The surface's retrieved examples. The owner's are searched from the message store,
        anything else from the profile's own examples, and neither is built when none are wanted."""
        if not (v.examples or v.anchors):
            return ""
        if v.pid == personas_store.ME:
            index = await asyncio.to_thread(self._index_sync)
            cut = self.context_cut(friend_name)
            return retrieve.format_examples(index.search(query, friend=friend_name, k=v.examples, anchors=v.anchors,
                                                         rng=self._rng, exclude=(friend_name, cut) if cut else None))
        index = await asyncio.to_thread(personas_voice.example_index, v.pid)
        if index is None:
            return ""
        return retrieve.format_examples(index.search(query, k=v.examples, anchors=v.anchors, rng=self._rng))

    async def generate(self, friend, recent: list[dict], incoming: dict | None,
                       instruction: str | None = None, sample: bool = False) -> generate.Reply:
        """sample: a "try this voice" reply. Nothing from the live client is asked for, and the
        caller shows it and doesn't send it. A cleared context (context_cut) applies here, to
        everything below that is built from the chat."""
        s = self.core.settings.s
        me = s.general.user_name or "the user"
        model = self.reply_model()
        recent = self.after_cut(friend.name, recent)
        cut = self.context_cut(friend.name)
        if incoming and cut and incoming.get("ts") is not None and \
                max(float(incoming.get("ts") or 0), float(incoming.get("arrived") or 0)) < cut:
            incoming = None                  # e.g. regenerating a draft from before the cut
        try:
            client = await self.client(model)
            if client is None:
                return generate.Reply([], 0.0, True, llm.missing_key_message(model))
            auto = bool(getattr(friend, "auto_reply", False))
            unf = self.unfiltered
            v = personas.resolve(self.ds.surface, getattr(friend, "profile", "") or "", s, personas_store.ME,
                                 conversation=True)
            own = v.pid == personas_store.ME
            measured = own or v.history          # nothing measured: the measured parts stay out, filters too
            query = " ".join([str(m.get("text", "")) for m in recent[-3:]] +
                             [str((incoming or {}).get("text", "")), instruction or ""])
            examples = await self._examples_for(v, query, friend.name)
            related = await asyncio.to_thread(self._related, friend.name, recent, incoming)
            stats = self._stats() if own else personas_store.read_stats(v.pid)
            ep: dict = {}
            if own:
                try:
                    ep = await asyncio.to_thread(store.emoji_profile)
                except Exception:
                    log.debug("emoji profile failed", exc_info=True)
            elif measured:
                ep = self._emoji_from_stats(stats)
            favs = [] if sample else await self._favorite_gifs()
            lrate = generate.laugh_rate(stats, friend.name)
            shared = [] if sample else await self._shareable_cards()
            system = generate.build_system(
                me, friend.name, personas_voice.own_profile_text(v, me) if own else "",
                personas_store.friend_notes(friend.name, v.pid), getattr(friend, "notes", "") or "",
                analyze.stats_brief(stats, friend.name) if stats else "", examples, auto=auto,
                emoji=generate.emoji_guidance(me, ep), gif_titles=self._relevant_gif_titles(favs, recent, incoming),
                laugh=generate.laughter_guidance(me, lrate) if measured else "",
                card_lines=[f"{c['ref']}: {self._card_name(c)}" for c in shared],
                voice="" if own else personas_voice.discord_block(v, me, friend.name), unfiltered=unf)
            targets = generate.reply_targets(recent)
            content = generate.build_user_content(friend.name, recent, incoming, instruction, related=related,
                                                  notes=getattr(friend, "notes", "") or "", targets=targets,
                                                  measured=measured, hold=auto and self.safety_held(friend.name))
            images = await self._media_blocks(model, recent, incoming)
            if images:
                content = images + [{"type": "text", "text": "(images/GIF frames from the latest messages above)\n\n"
                                                             + content}]
            extra = generate.request_options(model, getattr(self.ds, "persona_effort", "low"),
                                             bool(getattr(self.ds, "persona_thinking", False)))
            reply = await generate.generate_reply(client, model, system, content,
                                                  incoming_text=str((incoming or {}).get("text", "")), auto=auto,
                                                  extra=extra, unfiltered=unf)
            if auto and not reply.messages and not reply.gif and not reply.card:
                nudge = "\n\nAuto-reply is on: you must write a short reply."
                more = content + [{"type": "text", "text": nudge.strip()}] if isinstance(content, list) else content + nudge
                reply = await generate.generate_reply(
                    client, model, system, more, incoming_text=str((incoming or {}).get("text", "")), auto=True,
                    extra=extra, unfiltered=unf)
            if measured:
                reply = await self._limit_laughter(reply, recent, lrate, client, model, system, content, incoming,
                                                   auto, extra)
            self._limit_echo(reply, recent[-generate.RECENT_IN_PROMPT:], own)     # the window echo_note read
            reply = self._finish_reply(reply, favs, ep, shared, targets, measured, self.heard_texts(recent, incoming))
            reply.profile, reply.detail = v.pid, v.detail       # for persona_log: what this reply was built from
            return reply
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("persona generation failed")
            return generate.Reply([], 0.0, True, f"generation failed: {type(e).__name__}: {e}", model=model)

    # ================================================================== incoming
    async def _on_incoming(self, friend: str, msg: dict) -> None:
        try:
            if is_group(friend):
                await self.groups.on_message(friend, msg or {})
                return
            f = self.find_friend(friend, (msg or {}).get("name"), (msg or {}).get("user_id"))
            if f is None:
                log.debug("persona: DM from unknown %r ignored", friend)
                return
            await self._record_incoming(f.name, msg or {})
            if not self.enabled:
                log.info("persona: DM from %s ignored (persona disabled)", f.name)
                return
            if self.paused:
                await self._log(f.name, "ignored", msg.get("text", ""), [], None, "paused")
                return
            if not getattr(f, "auto_reply", False):
                await self._skip_unanswered(f.name, msg)
                return                 # listed, not answered: no model call and no draft
            key = norm_name(f.name)
            old = self._tasks.get(key)
            if old and not old.done() and self._stage.get(key) != "confirm":
                old.cancel()           # newer message: start over with the full conversation
            # "arrived": when it reached Connor. Its ts is Discord's clock, which can trail this PC's,
            # so a message that came in after a cleared context still counts as after it.
            task = asyncio.create_task(self._handle(f, {**msg, "arrived": time.time()}), name=f"persona-{key}")
            self._tasks[key] = task
        except Exception:
            log.exception("persona incoming handler failed")

    async def _skip_unanswered(self, friend: str, msg: dict) -> None:
        """A friend with auto-reply off is listed but not answered. One 'skipped' row per message
        (a message id seen again isn't logged twice); nothing is generated or drafted."""
        mid = str((msg or {}).get("id") or "")
        if mid:
            key = (norm_name(friend), mid)
            if key in self._unanswered_seen:
                return
            self._unanswered_seen.append(key)
        await self._log(friend, "skipped", str((msg or {}).get("text", "")), [], None, UNANSWERED_WHY)

    async def _record_incoming(self, friend: str, msg: dict) -> None:
        """Every DM from a configured friend lands in persona_log (action 'incoming') and is
        broadcast as `persona.incoming`, whether or not the persona answers it."""
        atts = [{"url": a.get("url", ""), "kind": a.get("kind", ""), "name": a.get("name", "")}
                for a in (msg.get("attachments") or []) if isinstance(a, dict)][:8]
        data = {"friend": friend, "text": str(msg.get("text") or ""), "ts": float(msg.get("ts") or time.time()),
                "id": msg.get("id"), "attachments": atts}
        await self._log(friend, "incoming", data["text"], [], None, "", meta={"attachments": atts, "id": data["id"]},
                        ts=data["ts"])
        await self.hub.emit("persona.incoming", data)

    # ================================================================== chat history (Discord sub-tab)
    DM_ACTIONS = ("incoming", "auto_sent", "draft", "draft_sent", "owner_sent")

    async def conversation_list(self) -> list[dict]:
        """One entry per Discord friend: configured friends + anyone with persona activity,
        most recent activity first. last_ts counts stored DM history too, so 0 means the DM
        has no conversation yet."""
        q = ",".join("?" * len(self.DM_ACTIONS))
        rows = await db.query(f"SELECT friend, MAX(ts) last FROM persona_log WHERE friend IS NOT NULL AND friend<>'' "
                              f"AND action IN ({q}) GROUP BY friend COLLATE NOCASE", self.DM_ACTIONS)
        pend = {r["friend"].lower(): r["n"] for r in await db.query(
            "SELECT friend, COUNT(*) n FROM persona_drafts WHERE status='pending' GROUP BY friend COLLATE NOCASE")}
        conv: dict[str, dict] = {}
        for f in self.ds.friends:
            conv[f.name.lower()] = {"id": f"discord:{f.name.lower()}", "label": f.name, "kind": "discord",
                                    "friend": f.name, "last_ts": 0.0, "configured": True}
        for r in rows:
            if is_group(r["friend"]):
                continue                        # listed below, with the group's name
            key = r["friend"].lower()
            c = conv.setdefault(key, {"id": f"discord:{key}", "label": r["friend"], "kind": "discord",
                                      "friend": r["friend"], "last_ts": 0.0, "configured": False})
            c["last_ts"] = max(c["last_ts"], float(r["last"] or 0))
        for key, c in conv.items():
            c["pending"] = pend.get(key, 0)
            c["last_ts"] = max(c["last_ts"], await asyncio.to_thread(store.last_message_ts, c["friend"]))
        out = list(conv.values()) + await self.groups.conversations()
        return sorted(out, key=lambda c: (-c["last_ts"], c["label"].lower()))

    async def history_items(self, friend: str | None, limit: int, before: float | None,
                            earlier: bool = False) -> tuple[list[dict], bool]:
        if is_group(friend):
            return await asyncio.to_thread(self.groups.history, friend, limit, before)
        return await asyncio.to_thread(self._history_sync, friend, limit, before, earlier)

    def _history_sync(self, friend: str | None, limit: int, before: float | None,
                      earlier: bool) -> tuple[list[dict], bool]:
        actions = (*self.DM_ACTIONS, "context_cleared")    # the cut shows as a marker line
        q = ",".join("?" * len(actions))
        sql = ("SELECT l.id, l.ts, l.friend, l.action, l.incoming, l.messages, l.confidence, l.reason, l.draft_id, "
               "l.meta, d.status d_status, d.note d_note, d.messages d_messages, d.reason d_reason, "
               "d.confidence d_conf, d.incoming d_incoming, d.reply_to d_reply_to, "
               "d.reply_preview d_reply_preview FROM persona_log l "
               "LEFT JOIN persona_drafts d ON d.id = l.draft_id "
               f"WHERE l.action IN ({q}) AND l.friend IS NOT NULL AND l.friend<>''")
        args: list = list(actions)
        if friend:
            sql += " AND l.friend = ? COLLATE NOCASE"
            args.append(friend)
        if before:
            sql += " AND l.ts < ?"
            args.append(before)
        sql += " ORDER BY l.ts DESC, l.id DESC LIMIT ?"
        args.append(int(limit) + 1)
        rows = db.query_sync(sql, args)
        more = len(rows) > limit
        items: list[dict] = []
        for r in reversed(rows[:limit]):
            base = {"ts": r["ts"], "friend": r["friend"], "conversation": f"discord:{r['friend'].lower()}"}
            msgs = json.loads(r["messages"] or "[]")
            a = r["action"]
            if a == "incoming":
                try:
                    meta = json.loads(r["meta"] or "{}")
                except ValueError:
                    meta = {}
                items.append({**base, "type": "dm", "dir": "in", "messages": [r["incoming"] or ""],
                              "attachments": meta.get("attachments") or []})
            elif a == "context_cleared":
                items.append({**base, "type": "context_cut"})
            elif a in ("auto_sent", "draft_sent", "owner_sent"):
                via = {"auto_sent": "auto", "draft_sent": "draft", "owner_sent": "typed"}[a]
                items.append({**base, "type": "dm", "dir": "out", "via": via, "messages": msgs,
                              "draft_id": r["draft_id"], **(voice_of(r["meta"]) if a == "auto_sent" else {})})
            elif a == "draft" and r["draft_id"] is not None and r["d_status"] not in ("sent", "sending", None):
                dmsgs = json.loads(r["d_messages"] or "[]")
                items.append({**base, "type": "draft", "draft": {
                    "draft_id": r["draft_id"], "friend": r["friend"], "incoming": r["d_incoming"] or r["incoming"],
                    "messages": dmsgs, "outgoing": self.outgoing(r["friend"], dmsgs),
                    "reply_to": r["d_reply_to"] or "", "reply_preview": r["d_reply_preview"] or "",
                    "reason": r["d_reason"] or r["reason"],
                    "confidence": r["d_conf"], "status": r["d_status"], "note": r["d_note"] or ""}})
        if earlier and friend and not more:
            # older DM history for context, shown dimmed above the persona's own activity
            until = (rows[-1]["ts"] if rows else before) or None
            try:
                old = store.recent_for_friend(friend, 50, until)
            except Exception:
                old = []
            # a sent message is read back into the stored history a little before its log row
            sent = {self._norm_text(strip_prefix(self._prefix(friend), t))
                    for it in items if it.get("dir") == "out" for t in it["messages"]}
            old = [m for m in old if not (m["author"] == "me" and until and until - m["ts"] < READ_BACK_S
                                          and self._norm_text(strip_prefix(self._prefix(friend), m["text"])) in sent)]
            conv = f"discord:{friend.lower()}"
            items = [{"ts": m["ts"], "friend": friend, "conversation": conv, "type": "dm", "earlier": True,
                      "dir": "in" if m["author"] == "them" else "out", "messages": [m["text"]]} for m in old] + items
        return items, more

    async def _favorite_gifs(self) -> list[dict]:
        fn = getattr(self.bridge, "favorite_gifs", None) if self.bridge is not None else None
        if fn is None:
            return []
        try:
            return list(await fn() or [])
        except Exception:
            log.debug("favorite_gifs failed", exc_info=True)
            return []

    def _relevant_gif_titles(self, favs: list[dict], recent: list[dict], incoming: dict | None,
                             k: int = 40, extra_random: int = 15) -> list[str]:
        """The user may have thousands of favorites: offer the ones whose titles share
        words with the current conversation, plus a few random ones for variety."""
        titles = [g["title"] for g in favs if g.get("title")]
        if len(titles) <= k + extra_random:
            return titles
        text = " ".join(str(m.get("text", "")) for m in recent[-6:]) + " " + str((incoming or {}).get("text", ""))
        words = {w for w in re.findall(r"[a-z]{3,}", text.lower()) if w not in _STOP}
        scored = []
        for t in titles:
            tw = set(re.findall(r"[a-z]{3,}", t.lower()))
            s = len(tw & words)
            if s:
                scored.append((s, t))
        scored.sort(key=lambda x: -x[0])
        picked = [t for _, t in scored[:k]]
        rest = [t for t in titles if t not in set(picked)]
        picked += self._rng.sample(rest, min(extra_random, len(rest)))
        return picked

    async def _media_blocks(self, model: str, recent: list[dict], incoming: dict | None) -> list[dict]:
        """Images/GIF frames from the friend's newest messages (since the user's last one)."""
        if not llm.supports_images(model):
            return []
        newest: list[dict] = []
        for m in reversed(recent):
            if m.get("author") == "me":
                break
            newest.append(m)
        if incoming and not any(self._same(m, incoming) for m in newest):
            newest.insert(0, incoming)
        blocks: list[dict] = []
        for m in list(reversed(newest))[-3:]:
            if media.has_media(m):
                blocks += await media.image_blocks(self.core.http, m, limit=3)
        return blocks[:4]

    def _laugh_allowed(self, recent: list[dict], rate: float) -> bool:
        """The model laughs far more than the user (measured ~2% of messages vs ~47% before
        this guard). A laugh is only allowed when none of the user's/persona's last few
        messages in this chat laughed, and then only some of the time."""
        laughed, _ = generate.recent_laughs(recent, window=6)
        if laughed:
            return False
        return self._rng.random() < min(0.5, max(0.15, rate * 5))

    async def _limit_laughter(self, reply: generate.Reply, recent: list[dict], rate: float, client, model: str,
                              system, content, incoming: dict | None, auto: bool, extra) -> generate.Reply:
        if not any(generate.has_laugh(m) for m in reply.messages):
            return reply
        allow = self._laugh_allowed(recent, rate)
        msgs, regen = generate.limit_laughter(reply.messages, allow)
        if not regen:
            if msgs != reply.messages:
                reply.guards.append("laughter trimmed")
            reply.messages = msgs
            return reply
        if reply.gif or reply.image or reply.card:   # the GIF/picture can carry the reaction alone
            reply.messages = msgs
            reply.guards.append("laughter trimmed")
            return reply
        nudge = ("\n\nDon't answer with just a laugh. Write a different short reply with no lol, lmao, lmfao "
                 "or haha - react the way the user otherwise does.")
        more = content + [{"type": "text", "text": nudge.strip()}] if isinstance(content, list) else content + nudge
        try:
            again = await generate.generate_reply(client, model, system, more,
                                                  incoming_text=str((incoming or {}).get("text", "")), auto=auto,
                                                  extra=extra, unfiltered=self.unfiltered)
        except Exception:
            log.warning("persona: laugh-free regeneration failed; keeping the original", exc_info=True)
            return reply
        msgs2, regen2 = generate.limit_laughter(again.messages, False)
        if (msgs2 and not regen2) or again.gif or again.image or again.card:
            again.messages = msgs2
            again.guards.append("regenerated without laughter")
            return again
        return reply                               # still only a laugh: send it rather than nothing

    @staticmethod
    def _limit_echo(reply: generate.Reply, recent: list[dict], own: bool) -> None:
        """A voice that isn't the owner's, repeating how its last messages here opened or ended:
        cut that from this one (generate.limit_echo). The owner's own habits are left alone: a stock
        word they really start with is style, and only a voice is built from a description."""
        if own or not reply.messages:
            return
        msgs, changed = generate.limit_echo(reply.messages, recent)
        if changed:
            reply.messages = msgs
            reply.guards.append("repeated opener/emoji trimmed")

    async def _shareable_cards(self) -> list[dict]:
        """Recent cards the model may offer a friend (connor/card_images.py, looked up at call
        time). No images are drawn here."""
        svc = self.core.services.get("card_images")
        if svc is None:
            return []
        try:
            return (await svc.recent(shareable_only=True, max_age_s=CARD_MAX_AGE_S))[:CARDS_OFFERED]
        except Exception:
            log.debug("recent cards failed", exc_info=True)
            return []

    @staticmethod
    def _card_name(c: dict) -> str:
        return f"{c['label']}: {c['brief']}" if c.get("brief") else str(c.get("label") or "card")

    @staticmethod
    def heard_texts(recent: list[dict], incoming: dict | None = None) -> list[str]:
        """What the friend wrote in the conversation a reply answers (their lines and the new message): the only place
        a link in the reply may come from."""
        return [str(m.get("text") or "") for m in [*recent, incoming or {}] if m.get("author") != "me"]

    def _finish_reply(self, reply: generate.Reply, favs: list[dict], ep: dict,
                      shared: list[dict] | None = None,
                      targets: dict[str, dict] | None = None, measured: bool = True,
                      heard: list[str] | None = None) -> generate.Reply:
        # the one place every written reply (a DM's, a group's, a sample) passes before anything is sent or drafted:
        # a link leaves only if the friend just sent that same one. (The chosen GIF's URL is added below, after this.)
        msgs, removed = personas_links.strip_unheard(reply.messages, heard or [])
        if removed:
            log.info("persona: removed %d link(s) the reply made up or took from history", removed)
            reply.messages = msgs
            reply.guards.append("links removed")
        # the #number becomes a real message id, only if it is one this DM's messages were given
        m = (targets or {}).get(reply.reply_to) if reply.reply_to else None
        if reply.reply_to and m is None:
            reply.guards.append(f"reply target not in this DM: {reply.reply_to}")
        reply.reply_to = str(m["id"]) if m else ""
        reply.reply_preview = _short(m.get("text", ""), 80) if m else ""
        # chosen GIF -> its URL as an extra message (Discord embeds Tenor/Giphy links)
        if reply.gif:
            fav = media.pick_gif(reply.gif, favs)
            if fav and fav.get("url"):
                reply.messages = (reply.messages + [fav["url"]])[: generate.MAX_MESSAGES + 1]
            elif fav and fav.get("slug"):
                # no URL exposed: send it through the GIF picker (see _send_all)
                reply.messages = (reply.messages + [f"[GIF: {fav['slug']}]"])[: generate.MAX_MESSAGES + 1]
            else:
                reply.guards.append(f"gif not found: {reply.gif}")
        if reply.image:
            reply.messages = (reply.messages + [f"[IMAGE: {reply.image}]"])[: generate.MAX_MESSAGES + 1]
        if reply.card:
            # only a card that was offered; the marker names it so a draft shows what would go out
            c = next((c for c in shared or [] if str(c["ref"]) == reply.card), None)
            if c is None:
                reply.guards.append(f"card not offered: {reply.card}")
            else:
                reply.messages = (reply.messages + [f"[CARD: {c['ref']} | {self._card_name(c)}]"])[
                    : generate.MAX_MESSAGES + 2]
        # keep standard emoji as rare as the user really uses them (the model overuses 😂)
        if measured:
            rate = float((ep or {}).get("unicode_rate", 0.05) or 0.0)
            out = []
            for m in reply.messages:
                if media.has_unicode_emoji(m) and self._rng.random() > max(0.04, rate * 3):
                    stripped = media.strip_unicode_emoji(m)
                    if stripped:
                        out.append(stripped)
                    continue
                out.append(m)
            if out or not reply.messages:
                reply.messages = out
        if reply.reply_to and (not reply.messages or self._is_marker(reply.messages[0])):
            reply.guards.append("reply target dropped: no text to send as the reply")
            reply.reply_to = reply.reply_preview = ""
        return reply

    @staticmethod
    def _is_marker(m: str) -> bool:
        t = m.strip()
        return bool(GIF_MARKER.match(t) or IMAGE_MARKER.match(t) or CARD_MARKER.match(t))

    def _related(self, friend_name: str, recent: list[dict], incoming: dict | None) -> list[list[dict]]:
        """Older moments from the DM history that match what's being talked about now
        (full-text search on the latest messages' key words), with a little context."""
        try:
            from . import search
            text = " ".join(str(m.get("text", "")) for m in recent[-4:]) + " " + str((incoming or {}).get("text", ""))
            words = [w for w in re.findall(r"[A-Za-z][A-Za-z']{3,}", text.lower()) if w not in _STOP][-6:]
            if not words:
                return []
            oldest = min((float(m.get("ts") or 0) for m in recent if m.get("ts")), default=0) or None
            cut = self.context_cut(friend_name) or None          # a cleared context: nothing from before it
            if cut and oldest and oldest <= cut:
                return []
            r = search.search(" OR ".join(dict.fromkeys(words)), friend=friend_name, since=cut, until=oldest,
                              order="relevance", limit=3, context=2)
            out = [self.after_cut(friend_name, self._unprefixed(friend_name, h["before"] + [h] + h["after"]))
                   for h in r["hits"]]
            return [g for g in out if g]
        except Exception:
            log.debug("related-context search failed", exc_info=True)
            return []

    async def _recent(self, friend_name: str, incoming: dict | None) -> list[dict]:
        """Recent conversation: live messages from the bridge, extended backwards with the
        local DM history so the model sees the whole current conversation, not one line."""
        live: list[dict] = []
        if self.bridge is not None:
            try:
                live = list(await self.bridge.recent_messages(friend_name, limit=50) or [])
            except Exception:
                log.exception("bridge.recent_messages failed")
        self._unprefixed(friend_name, live)          # before they're stored as the user's own words
        if live:
            try:       # also marks the lines Connor sent (by_connor): the prompt labels them, nothing learns from them
                await asyncio.to_thread(self._mark_sent_live, friend_name, live)
            except Exception:
                log.debug("storing live messages failed", exc_info=True)
        oldest_live = min((float(m.get("ts") or 0) for m in live if m.get("ts")), default=None)
        try:
            local = await asyncio.to_thread(store.recent_for_friend, friend_name,
                                            max(0, generate.RECENT_IN_PROMPT - len(live)), oldest_live)
        except Exception:
            log.debug("local history read failed", exc_info=True)
            local = []
        seen = {str(m.get("id")) for m in live if m.get("id")}
        recent = [{**m, "local": True} for m in self._unprefixed(friend_name, local)
                  if str(m.get("id")) not in seen] + live
        if incoming and incoming.get("text") and not any(self._same(m, incoming) for m in recent):
            recent.append({"author": "them", "name": incoming.get("name") or friend_name,
                           "text": incoming["text"], "ts": incoming.get("ts") or time.time(),
                           "id": incoming.get("id")})
        return recent

    @staticmethod
    def _same(a: dict, b: dict) -> bool:
        if a.get("id") and b.get("id"):
            return str(a["id"]) == str(b["id"])
        return a.get("text") == b.get("text") and abs(float(a.get("ts") or 0) - float(b.get("ts") or 0)) < 2

    def _after(self, latest: list[dict], incoming: dict) -> list[dict]:
        idx = next((i for i, m in enumerate(latest) if self._same(m, incoming)), None)
        if idx is not None:
            return latest[idx + 1:]
        t = float(incoming.get("ts") or 0)
        return [m for m in latest if float(m.get("ts") or 0) > t]

    async def _handle(self, f, msg: dict) -> None:
        key = norm_name(f.name)
        self._stage[key] = "burst"
        started = time.time()
        try:
            # Friends often send several messages in a row: wait briefly so one reply covers
            # the whole burst. A newer message cancels this task during the wait (no API call).
            burst = float(getattr(self.ds, "burst_wait_s", 0) or 0)
            if burst > 0:
                await asyncio.sleep(burst)
            self._stage[key] = "generate"
            recent = await self._recent(f.name, msg)
            reply = await self.generate(f, recent, msg)
            for attempt in range(3):
                ok, why = await self.auto_allowed(f, reply)
                if not ok:
                    break
                self._stage[key] = "delay"
                lo, hi = self.ds.reply_delay_s
                delay = self._rng.uniform(float(min(lo, hi)), float(max(lo, hi)))
                await self.hub.emit("persona.pending", {"friend": f.name, "messages": reply.messages,
                                                        "send_at": time.time() + delay})
                await self._sleep(delay)
                if not self.enabled or self.paused:
                    await self._log(f.name, "aborted", msg.get("text", ""), reply.messages, reply.confidence,
                                    "kill switch", meta=reply.log_meta())
                    return
                async with self._owner_send(key):          # the user's text going out now: see how it ends
                    pass
                latest = await self._recent(f.name, None)
                after = self._after(latest, msg)
                if self._owner_sent.get(key, 0) >= started or \
                        any(m.get("author") == "me" and not self._sent_by_connor(f.name, m) for m in after):
                    await self._log(f.name, "aborted", msg.get("text", ""), reply.messages, reply.confidence,
                                    "you replied yourself", meta=reply.log_meta())
                    return
                newer = [m for m in after if m.get("author") == "them"]
                if newer:
                    if attempt == 2:
                        ok, why = False, "conversation kept moving"
                        break
                    msg = newer[-1]
                    started = time.time()                  # what the user sent before this doesn't answer it
                    self._stage[key] = "generate"
                    reply = await self.generate(f, latest, msg)
                    continue
                ok, why = await self.auto_allowed(f, reply)    # time passed: re-check limits
                if not ok:
                    break
                self._stage[key] = "send"
                await self._auto_send(f, msg, reply)
                return
            if self._safety_why(f.name, reply):
                await self._hand_off(f, msg, reply, why)
                return
            await self._log(f.name, "skipped", msg.get("text", ""), reply.messages, reply.confidence, why,
                            meta=reply.log_meta())      # a stop that isn't a safety hold: logged, not drafted
        except asyncio.CancelledError:
            log.info("persona: reply task for %s cancelled", f.name)
            raise
        except Exception:
            log.exception("persona handling failed for %s", f.name)
        finally:
            if self._tasks.get(key) is asyncio.current_task():
                self._stage.pop(key, None)

    async def auto_allowed(self, f, reply: generate.Reply) -> tuple[bool, str]:
        why: list[str] = []
        auto = bool(getattr(f, "auto_reply", False))
        # A reply that raises someone's safety is never sent in the owner's name: a real person
        # answers a real emergency (the one exception for an auto-reply friend's content).
        safety = self._safety_why(f.name, reply)
        if safety:
            why.append(safety)
        if not auto:
            why.append(UNANSWERED_WHY)
        # Auto-reply on = always answer: confidence and escalation don't hold it back
        # (the user's choice). Only safety, an empty reply, a missing client and the kill switch
        # (off or paused) can stop a send: there are no quiet hours and no hourly cap.
        if not reply.messages:
            why.append("no reply drafted")
        if self.bridge is None:
            why.append("no Discord bridge")
        if not self.enabled or self.paused:
            why.append("persona paused/disabled")
        return (not why), "; ".join(why)

    def _typing_gap(self, text: str) -> float:
        return max(1.0, min(6.0, len(text) / 7.0)) * self._rng.uniform(0.8, 1.25)

    @staticmethod
    def _norm_text(t: str) -> str:
        return re.sub(r"\s+", " ", str(t or "")).strip().lower()

    def _sent_by_connor(self, friend_name: str, m: dict) -> bool:
        """True if a 'me' message in the DM is one Connor sent (vs one the user typed)."""
        sent = self._connor_sent.get(norm_name(friend_name), [])
        t = self._norm_text(m.get("text", ""))
        now = time.time()
        return any(now - ts < 1800 and (t == s or (t and s and (t in s or s in t))) for ts, s in sent)

    async def _send_search_image(self, friend_name: str, query: str) -> bool:
        fn = getattr(self.bridge, "send_image", None)
        if fn is None:
            return False
        try:
            from ....tools.base import ToolContext
            from ..tools.image import search_image
            path, _ = await search_image(ToolContext(self.core), query)
        except Exception as e:  # noqa: BLE001
            log.info("persona: no image for %r: %s", query, e)
            return False
        return bool(await fn(friend_name, str(path), ""))

    async def _send_card(self, friend_name: str, ref: str) -> bool:
        """A shareable recent card as a picture, drawn only now. The check is repeated here
        because a reply's text could spell out a marker for a card that was never offered."""
        fn = getattr(self.bridge, "send_image", None)
        svc = self.core.services.get("card_images")
        if fn is None or svc is None:
            return False
        try:
            _, path = await svc.image_for(ref, shareable_only=True)
        except ValueError as e:
            log.info("persona: no picture of card %s: %s", ref, e)
            return False
        return bool(await fn(friend_name, str(path), ""))

    async def _send_all(self, friend_name: str, messages: list[str], reply_to: str = "") -> int:
        """Send the messages in order; only the first is the reply. A reply that fell back to a
        normal message is logged here too, so it shows in the Discord tab's activity."""
        sent = 0
        for i, m in enumerate(messages):
            if i:
                await self._sleep(self._typing_gap(m))
            g = GIF_MARKER.match(m.strip())
            im = IMAGE_MARKER.match(m.strip())
            cd = CARD_MARKER.match(m.strip())
            if g:
                fn = getattr(self.bridge, "send_favorite_gif", None)
                ok = bool(fn) and await fn(friend_name, g.group(1).strip())
                text_sent = "[gif]"
            elif im:
                ok = await self._send_search_image(friend_name, im.group(1).strip())
                text_sent = "[image]"
            elif cd:
                ok = await self._send_card(friend_name, cd.group(1))
                text_sent = "[image]"
            elif reply_to and i == 0:
                ok = await self.bridge.send(friend_name, m, reply_to=reply_to)
                text_sent = m
                why = (getattr(self.bridge, "last_reply", None) or {}).get("why")
                if ok and why:
                    await self._log(friend_name, "reply_fallback", "", [m], None, why)
            else:
                ok = await self.bridge.send(friend_name, m)
                text_sent = m
            if not ok:
                break
            sent += 1
            lst = self._connor_sent.setdefault(norm_name(friend_name), [])
            lst.append((time.time(), self._norm_text(text_sent)))
            del lst[:-50]
        return sent

    async def _auto_send(self, f, msg: dict, reply: generate.Reply) -> None:
        if not self.enabled or self.paused:          # last-moment kill-switch check
            await self._log(f.name, "aborted", msg.get("text", ""), reply.messages, reply.confidence, "kill switch",
                            meta=reply.log_meta())
            return
        sent = await self._send_all(f.name, reply.messages, reply.reply_to)
        if sent < len(reply.messages):
            await self._log(f.name, "send_failed", msg.get("text", ""), reply.messages, reply.confidence,
                            f"bridge.send failed after {sent}", meta=reply.log_meta())
            await self.hub.notify(f"Discord: couldn't auto-reply to {f.name}", "The bridge failed to send.",
                                  level="warn")
            rest = generate.Reply(reply.messages[sent:], reply.confidence, True, "auto-send failed",
                                  profile=reply.profile, detail=reply.detail)
            if not sent:                                # the reply itself is still to go
                rest.reply_to, rest.reply_preview = reply.reply_to, reply.reply_preview
            if rest.messages:
                await self.make_draft(f, msg, rest, "auto-send failed", source="incoming", ask=False)
            return
        out = self.outgoing(f.name, reply.messages)
        await self._log(f.name, "auto_sent", msg.get("text", ""), out, reply.confidence, reply.reason,
                        meta=reply.log_meta())
        data = {"friend": f.name, "incoming": msg.get("text", ""), "messages": out,
                "confidence": reply.confidence}
        await self.hub.card("discord_autoreply", data)
        await self.hub.emit("persona.sent", {**data, "auto": True, "ts": time.time(), **voice_of(reply.log_meta())})

    # ================================================================== the user's own text
    def _owner_send(self, key: str) -> asyncio.Lock:
        return self._owner_sends.setdefault(key, asyncio.Lock())

    def _refused(self, reason: str) -> dict:
        """Not sent: the reason goes to the screen, with the error sound (never read aloud)."""
        voice = self.core.services.get("voice")
        if voice is not None and hasattr(voice, "play_earcon"):
            try:
                voice.play_earcon("error")
            except Exception:
                log.debug("error earcon failed", exc_info=True)
        return {"ok": False, "error": reason}

    async def send_text(self, friend: str, text: str) -> dict:
        """The Discord sub-tab's message box: the user's own words to this DM, straight through the
        bridge. Pressing Send is the confirmation, so no prompt, no model and no persona rules.
        Not recorded in _connor_sent: it counts as the user replying, as if typed in Discord,
        so a pending auto-reply stands down. The bridge adds the DM's prefix. `friend` can be a
        group's key. With the background client off, pressing Send starts it for this session."""
        friend, text = str(friend or ""), str(text or "")
        if is_channel(friend):
            return {"ok": False, "error": "The background Discord client only sends DMs, not channel messages."}
        friend = clean_recipient(friend)
        if not friend or not text.strip():
            return {"ok": False, "error": "Need a friend and a message."}
        if not self.ds.send_enabled:
            return self._refused("Sending Discord messages is turned off (General tab, Confirmations: Discord sends is Off).")
        from ..bridge.client import prepare_text        # the line the client will type
        line = prepare_text(text)
        group = is_group(friend)
        f = None if group else self.find_friend(friend)
        name = f.name if f is not None else friend
        label = self.groups.label(name) if group else name
        key = norm_name(name)
        lock = self._owner_send(key)
        if lock.locked():                               # a second press: the first is still going out
            return {"ok": False, "error": f"Still sending your last message to {label}."}
        async with lock:
            self.attach_bridge()
            b = self.bridge
            if b is None:
                return self._refused("The background Discord client isn't available - nothing was sent.")
            # the wait covers a start: the tab gives a send that needs one three minutes
            st = await b.ensure_ready(start=True, timeout=START_WAIT_S)
            if st != "ready":
                return self._refused(b.not_ready_text(st))
            if group:
                self.groups.expect(name, [line], "typed")
            try:
                ok = await b.send(name, line)
            except Exception as e:  # noqa: BLE001
                log.exception("discord.send_text failed")
                ok, err = False, repr(e)
            else:
                err = (getattr(b, "status", None) or {}).get("last_error") or "unknown error"
            if not ok:
                if group:
                    self.groups.unexpect(name, [line])
                return self._refused(f"The background Discord client couldn't send the message to {label} ({err}). "
                                     "Nothing was confirmed as sent - check the DM before retrying.")
            self._owner_sent[key] = time.time()
            if group:
                self.groups.owner_spoke(name)
        out = self.outgoing(name, [line])
        await self._log(name, "owner_sent", "", out, None, "typed in the Discord sub-tab")
        await self.hub.emit("persona.sent", {"friend": name, "incoming": "", "messages": out, "auto": False,
                                             "via": "typed", "ts": time.time()})
        status = getattr(b, "last_send_status", "confirmed")
        return {"ok": True, "error": "", "status": status,
                "note": "Sent, but it isn't showing in the chat yet. Don't resend." if status == "unconfirmed" else ""}

    # ================================================================== drafts
    async def _get_draft(self, draft_id: int) -> dict | None:
        rows = await db.query("SELECT * FROM persona_drafts WHERE id=?", (int(draft_id),))
        if not rows:
            return None
        d = rows[0]
        d["messages"] = json.loads(d["messages"] or "[]")
        d["outgoing"] = self.outgoing(d["friend"], d["messages"])
        d["draft_id"] = d["id"]
        return d

    async def _set_status(self, draft_id: int, status: str, note: str = "", only_if: str | None = None) -> bool:
        q = "UPDATE persona_drafts SET status=?, note=?, updated=? WHERE id=?"
        args: list = [status, note, time.time(), int(draft_id)]
        if only_if:
            q += " AND status=?"
            args.append(only_if)
        n = await db.execute(q, args)
        if n:
            await self.hub.emit("persona.draft", {"draft_id": int(draft_id), "status": status, "note": note})
        return bool(n)

    def _resolve_confirm(self, draft_id: int) -> None:
        cid = self._draft_confirms.pop(int(draft_id), None)
        if cid:
            self.hub.resolve_confirm(cid, False)

    async def _hand_off(self, f, incoming: dict | None, reply: generate.Reply, reason: str) -> dict:
        """A reply that raises someone's safety: held as a draft, the owner told urgently, and the
        topic held for this chat for SAFETY_HOLD_S, so nothing more on it goes out in their name."""
        await self._hold_safety(f.name)
        return await self.make_draft(f, incoming, reply, reason or "safety: a real person should answer this",
                                     source="incoming", ask=True, urgent=True)

    async def make_draft(self, f, incoming: dict | None, reply: generate.Reply, reason: str,
                         source: str = "incoming", ask: bool = True, urgent: bool = False) -> dict:
        """urgent: a safety hand-off. An alarm-level notification with haptics,
        and a spoken prompt that always waits for a yes (never sends by itself)."""
        inc_text = str((incoming or {}).get("text", ""))
        label = self.groups.label(f.name) if is_group(f.name) else f.name
        for old in await db.query("SELECT id FROM persona_drafts WHERE friend=? COLLATE NOCASE AND status='pending'",
                                  (f.name,)):
            if await self._set_status(old["id"], "skipped", "superseded by a newer draft", only_if="pending"):
                self._resolve_confirm(old["id"])
        now = time.time()
        draft_id = await db.execute(
            "INSERT INTO persona_drafts(friend, incoming, messages, reason, confidence, escalate, status, source, "
            "created, updated, reply_to, reply_preview) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (f.name, inc_text, json.dumps(reply.messages, ensure_ascii=False), reason, reply.confidence,
             int(reply.escalate), "pending", source, now, now, reply.reply_to, reply.reply_preview))
        data = {"draft_id": draft_id, "friend": f.name, "incoming": inc_text, "messages": reply.messages,
                "outgoing": self.outgoing(f.name, reply.messages), "reply_to": reply.reply_to,
                "reply_preview": reply.reply_preview, "reason": reason, "confidence": round(reply.confidence, 2)}
        if urgent:
            data["safety"] = True
        await self.hub.card("discord_draft", data)
        await self._log(f.name, "draft", inc_text, reply.messages, reply.confidence, reason, draft_id,
                        meta=reply.log_meta())
        body = (f'"{_short(inc_text, 80)}" → ' if inc_text else "") + \
            (f'draft: "{_short(" / ".join(reply.messages), 80)}"' if reply.messages else f"needs you ({reason})")
        if urgent:
            await self.hub.notify(f"Discord: {label} may need you", "Not sent - this may be serious. " + body,
                                  level="alarm", haptic=True)
        else:
            await self.hub.notify(f"Discord: {label}", body, haptic=True)
        if ask and urgent:       # only a safety hold is spoken: it waits for a yes
            if reply.messages:
                await self._ask(draft_id, f.name, inc_text, reply.messages, label=label, urgent=urgent)
            else:
                await self._say(f"{label} may need you personally. I didn't reply.")
        return data

    async def _say(self, text: str) -> None:
        voice = self.core.services.get("voice")
        if voice is not None and self.core.settings.s.tts.enabled:
            try:
                await voice.say(text)
            except Exception:
                log.exception("voice.say failed")

    async def _ask(self, draft_id: int, friend: str, incoming: str, messages: list[str], label: str = "",
                   urgent: bool = True) -> None:
        """The spoken and button "send it?" of a safety hold (the only draft that asks). Kind
        discord_safety isn't in any Confirmations group, so it always waits for a yes: a safety
        reply never goes out on a timer."""
        label = label or friend
        detail = ("This may be serious, so I didn't send anything. " if urgent else "") + \
            f'{label} says: "{_short(incoming, 70)}". I drafted: "{_short(" / ".join(messages), 90)}". Send it?'
        kind = SAFETY_KIND
        # The agent reads every confirm.request aloud; speak ourselves only when it isn't running.
        if self.core.services.get("agent") is None:
            await self._say(detail + " Say yes or no.")
        key = norm_name(friend)
        self._stage[key] = "confirm"
        timeout = self.hub.confirm_policy(kind).ask_s       # the Ask wait of the Confirmations box
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        self._expect_draft = int(draft_id)
        try:                               # ASK_ONLY: waits for a yes, whatever Confirmations says
            approved = await self.hub.confirm(f"Reply to {label}?", detail, kind="discord_safety", timeout=timeout)
        finally:
            self._expect_draft = None
            self._draft_confirms.pop(int(draft_id), None)
        d = await self._get_draft(draft_id)
        if not d or d["status"] != "pending":
            return
        if approved:
            try:
                await self.approve(draft_id, via="voice")
            except Exception as e:  # noqa: BLE001
                log.warning("approve after confirm failed: %s", e)
                await self.hub.notify(f"Discord: couldn't send to {label}", str(e), level="warn")
        elif loop.time() - t0 < timeout - min(0.5, timeout * 0.1):    # answered "no" (not a timeout)
            await self.skip(draft_id, note="declined")
        # else: timed out -> stays pending

    def _on_hub_event(self, type: str, data: dict) -> None:
        if type == "confirm.request" and data.get("kind") == SAFETY_KIND \
                and self._expect_draft is not None:
            self._draft_confirms[self._expect_draft] = data.get("confirm_id")
            self._expect_draft = None

    async def approve(self, draft_id: int, messages: Any = None, via: str = "ui") -> dict:
        draft_id = int(draft_id)
        if not await self._set_status(draft_id, "sending", only_if="pending"):
            d = await self._get_draft(draft_id)
            raise ValueError(f"draft {draft_id} is {d['status'] if d else 'unknown'}, not pending")
        self._resolve_confirm(draft_id)
        d = await self._get_draft(draft_id)
        if isinstance(messages, str):
            msgs = [m.strip() for m in messages.splitlines() if m.strip()]
        elif isinstance(messages, list):
            msgs = [str(m).strip() for m in messages if str(m).strip()]
        else:
            msgs = d["messages"]
        if not msgs:
            await self._set_status(draft_id, "pending", "nothing to send")
            raise ValueError("draft has no messages - edit it or regenerate")
        if self.bridge is None:
            await self._set_status(draft_id, "pending", "no Discord bridge")
            raise RuntimeError("Discord bridge isn't available")
        edited = msgs != d["messages"]
        group = is_group(d["friend"])
        if group:                                       # a group's hand-off draft: read back as Connor's
            self.groups.expect(d["friend"], msgs, "draft")
        sent = await self._send_all(d["friend"], msgs, d.get("reply_to") or "")
        if group and sent < len(msgs):
            self.groups.unexpect(d["friend"], msgs[sent:])
        if sent < len(msgs):
            await db.execute("UPDATE persona_drafts SET messages=? WHERE id=?",
                             (json.dumps(msgs[sent:], ensure_ascii=False), draft_id))
            if sent:                                    # the reply went out: the rest are plain messages
                await db.execute("UPDATE persona_drafts SET reply_to='', reply_preview='' WHERE id=?", (draft_id,))
            await self._set_status(draft_id, "pending", f"send failed after {sent} message(s)")
            await self._log(d["friend"], "send_failed", d["incoming"], msgs, d["confidence"], via, draft_id)
            raise RuntimeError(f"bridge failed to send (sent {sent}/{len(msgs)})")
        await db.execute("UPDATE persona_drafts SET messages=? WHERE id=?",
                         (json.dumps(msgs, ensure_ascii=False), draft_id))
        await self._set_status(draft_id, "sent", f"approved via {via}" + (" (edited)" if edited else ""))
        out = self.outgoing(d["friend"], msgs)
        await self._log(d["friend"], "draft_sent", d["incoming"], out, d["confidence"],
                        f"approved via {via}" + (" (edited)" if edited else ""), draft_id)
        await self.hub.emit("persona.sent", {"friend": d["friend"], "incoming": d["incoming"], "messages": out,
                                             "auto": False, "draft_id": draft_id, "ts": time.time()})
        return {**(await self._get_draft(draft_id) or {}), "sent": sent}

    async def skip(self, draft_id: int, note: str = "skipped") -> dict:
        ok = await self._set_status(int(draft_id), "skipped", note, only_if="pending")
        if not ok:
            d = await self._get_draft(int(draft_id))
            raise ValueError(f"draft {draft_id} is {d['status'] if d else 'unknown'}, not pending")
        self._resolve_confirm(int(draft_id))
        d = await self._get_draft(int(draft_id))
        await self._log(d["friend"], "draft_skipped", d["incoming"], d["messages"], d["confidence"], note,
                        int(draft_id))
        return d

    async def regenerate(self, draft_id: int, instruction: str | None = None) -> dict:
        d = await self._get_draft(int(draft_id))
        if not d:
            raise ValueError(f"no draft {draft_id}")
        if d["status"] not in ("pending", "skipped"):
            raise ValueError(f"draft {draft_id} is {d['status']}")
        f = self.find_friend(d["friend"]) or _AdHocFriend(d["friend"])
        incoming = {"text": d["incoming"], "ts": d["created"]} if d["incoming"] else None
        recent = await self._recent(f.name, incoming)
        reply = await self.generate(f, recent, incoming, instruction)
        reason = reply.reason + (f" (regenerated: {instruction})" if instruction else " (regenerated)")
        await db.execute("UPDATE persona_drafts SET messages=?, confidence=?, escalate=?, reason=?, status='pending', "
                         "updated=?, reply_to=?, reply_preview=? WHERE id=?",
                         (json.dumps(reply.messages, ensure_ascii=False), reply.confidence, int(reply.escalate),
                          reason, time.time(), reply.reply_to, reply.reply_preview, int(draft_id)))
        data = {"draft_id": int(draft_id), "friend": f.name, "incoming": d["incoming"], "messages": reply.messages,
                "outgoing": self.outgoing(f.name, reply.messages), "reply_to": reply.reply_to,
                "reply_preview": reply.reply_preview, "reason": reason, "confidence": round(reply.confidence, 2),
                "regenerated": True}
        await self.hub.card("discord_draft", data)
        await self.hub.emit("persona.draft", {"draft_id": int(draft_id), "status": "pending", "note": "regenerated"})
        return data

    async def draft_for(self, friend: str, instruction: str | None = None, source: str = "agent") -> dict:
        """User-initiated draft for the latest messages in a DM. Never auto-sends."""
        f = self.find_friend(friend) or _AdHocFriend(friend.strip().lstrip("@"))
        recent = await self._recent(f.name, None)
        incoming = next((m for m in reversed(recent) if m.get("author") == "them"), None)
        if not recent and not instruction:
            raise ValueError(f"no recent messages with {f.name} (is the Discord bridge running?)")
        reply = await self.generate(f, recent, incoming, instruction)
        return await self.make_draft(f, incoming, reply, reply.reason or "requested", source=source, ask=False)

    async def list_drafts(self, status: str | None = "pending", limit: int = 50) -> list[dict]:
        if status and status != "all":
            rows = await db.query("SELECT * FROM persona_drafts WHERE status=? ORDER BY id DESC LIMIT ?",
                                  (status, int(limit)))
        else:
            rows = await db.query("SELECT * FROM persona_drafts ORDER BY id DESC LIMIT ?", (int(limit),))
        for r in rows:
            r["messages"] = json.loads(r["messages"] or "[]")
            r["outgoing"] = self.outgoing(r["friend"], r["messages"])
            r["draft_id"] = r["id"]
        return rows

    async def _log(self, friend: str | None, action: str, incoming: str, messages: list[str],
                   confidence: float | None, reason: str, draft_id: int | None = None,
                   meta: dict | None = None, ts: float | None = None) -> None:
        try:
            await db.execute("INSERT INTO persona_log(ts, friend, action, incoming, messages, confidence, reason, "
                             "draft_id, meta) VALUES(?,?,?,?,?,?,?,?,?)",
                             (ts or time.time(), friend, action, incoming, json.dumps(messages, ensure_ascii=False),
                              confidence, reason, draft_id, json.dumps(meta, ensure_ascii=False) if meta else None))
        except Exception:
            log.exception("persona log write failed")
        log.info("persona %s %s: %s", action, friend or "", reason)

    # ================================================================== status / build
    def _voice(self, pid: str) -> str:
        """The name of a voice other than yours that messages can teach, or the plain reason it can't be."""
        if pid == personas_store.CONNOR:
            raise ValueError("Connor’s own voice can’t be taught from messages.")
        if not personas_store.exists(pid):
            raise ValueError(f"There is no voice {pid}.")
        meta = personas_store.load_meta(pid, self.core.settings.s)
        return personas_store.clean_name(meta.get("speaks_as") or meta.get("name")) or pid

    def _voice_ready(self, pid: str) -> str:
        name = self._voice(pid)
        if not personas_store.read_examples(pid):
            raise ValueError(f"Nothing is imported for {name} yet. Import their messages first.")
        return name

    def _voice_status(self, pid: str) -> dict:
        """What was imported for a voice other than yours, and what a build would send: its own saved lines only."""
        name = self._voice(pid)
        s = self.core.settings.s
        meta = personas_store.load_meta(pid, s)
        efforts, lines = self._voice_plan(pid, name)
        normal = efforts[analyze.DEFAULT_EFFORT]
        st = personas_store.read_stats(pid)
        return {"voice": {"id": pid, "name": name, "examples": lines,
                          "messages": int((st.get("overall") or {}).get("messages") or 0),
                          "imports": list(meta.get("imports") or []), "built": meta.get("built"),
                          "has_text": bool(personas_store.master_text(pid, s).strip()),
                          # Normal's size, as it always was; `efforts` has what each level would send
                          "sample": {"snippets": normal["snippets"], "chars": normal["chars"], "tokens": normal["tokens"],
                                     "max_out": normal["max_out"]},
                          "effort": self.saved_effort(pid), "efforts": efforts},
                "building": bool(self._build_task and not self._build_task.done()),
                "building_profile": self._build_pid if self._build_task and not self._build_task.done() else ""}

    def _voice_plan(self, pid: str, name: str) -> tuple[dict, int]:
        """What a build of voice `pid` would send at each level, and how many lines it has. Reading a long log takes seconds,
        so the answer is kept for as long as the voice's id and name and the size and time of its examples.jsonl and
        style_stats.json are as they were: an import changes the first, and a build or an import the second."""
        def stamp(p) -> tuple[int, int]:
            try:
                s = p.stat()
            except OSError:
                return (-1, -1)
            return (s.st_size, s.st_mtime_ns)
        key = (pid, name, stamp(personas_store.examples_path(pid)), stamp(personas_store.stats_path(pid)))
        cached = self._voice_plans.get(pid)
        if cached is not None and cached[0] == key:
            return cached[1]
        specs, lines = analyze.voice_spec(pid, name, levels=analyze.EFFORTS)
        plan = ({lv: sp.summary() for lv, sp in specs.items()}, lines)
        self._voice_plans[pid] = (key, plan)
        return plan

    def saved_effort(self, pid: str = "") -> str:
        """How much work Build from messages puts in, as last chosen: your own in its setting, a voice's in its profile.json."""
        if not pid or pid == personas_store.ME:
            return analyze.clean_effort(getattr(self.ds, "persona_build_effort", ""))
        return analyze.clean_effort(personas_store.load_meta(pid, self.core.settings.s).get("build_effort"))

    def set_effort(self, profile: str, effort: str) -> dict:
        """Remember the level for `profile` (a voice's meta) or, with none, for You (its setting)."""
        level = analyze.clean_effort(effort)
        if profile and profile != personas_store.ME:
            self._voice(profile)         # raises the plain reason for Connor or a voice that isn't there
            meta = personas_store.load_meta(profile, self.core.settings.s)
            meta["build_effort"] = level
            personas_store.save_meta(profile, meta)
        else:
            self.core.settings.update({"modules": {"discord": {"persona_build_effort": level}}})
        return {"ok": True, "profile": profile if profile != personas_store.ME else "", "effort": level}

    def _you_plan(self) -> dict:
        """What a build of your own profile would send at each level: from your corpus, and the habits it was last measured
        with (measured now when there are none yet). Reading the corpus takes seconds on a big one, so the answer is kept for
        as long as the corpus (its row count and newest row), the saved habits (when they were measured) and your name are
        as they were; an import or a build drops it at once."""
        row = db.query_sync("SELECT COUNT(*) n, MAX(id) newest FROM persona_messages")[0]
        me = self.core.settings.s.general.user_name or "the user"
        saved = self._stats()
        key = (row["n"], row["newest"], saved.get("generated"), me)
        cached, gen = self._plan_cache, self._plan_gen
        if cached is not None and cached[0] == key:
            return cached[1]
        convs = store.conversations()
        if not any(m["author"] == "me" for c in convs.values() for m in c):
            plan: dict = {}
        else:
            st = saved
            if not st.get("per_friend"):
                st = analyze.compute_stats(convs)
            friends = sorted(f for f, v in st["per_friend"].items() if v["messages"] >= 5)
            plan = {lv: analyze.you_spec(lv, convs, st, me, friends).summary() for lv in analyze.EFFORTS}
        if gen == self._plan_gen:
            self._plan_cache = (key, plan)
        return plan

    async def status(self, profile: str = "", plan: bool = False) -> dict:
        if profile and profile != personas_store.ME:
            return await asyncio.to_thread(self._voice_status, profile)
        counts = await asyncio.to_thread(store.counts)
        pending = (await db.query("SELECT COUNT(*) n FROM persona_drafts WHERE status='pending'"))[0]["n"]
        auto_hour = (await db.query("SELECT COUNT(*) n FROM persona_log WHERE action='auto_sent' AND ts>?",
                                    (time.time() - 3600,)))[0]["n"]
        bstatus = None
        if self.bridge is not None:
            st = getattr(self.bridge, "status", None)
            try:
                bstatus = st() if callable(st) else st
            except Exception as e:  # noqa: BLE001
                bstatus = {"error": repr(e)}
        p = store.profile_path()
        you_effort = {"effort": self.saved_effort(), "efforts": await asyncio.to_thread(self._you_plan) if plan else None}
        return {
            **you_effort,
            "enabled": self.enabled, "paused": self.paused,
            "paused_until": None if self._paused_until in (0.0, FOREVER) else self._paused_until,
            "paused_forever": self._paused_until == FOREVER,
            "bridge": bstatus, "bridge_attached": self.bridge is not None,
            "messages": counts, "pending_drafts": pending, "auto_sent_last_hour": auto_hour,
            "profile": {"exists": p.exists(), "path": str(p), "updated": p.stat().st_mtime if p.exists() else None},
            "last_build": await asyncio.to_thread(store.meta_get, "last_build"),
            "building": bool(self._build_task and not self._build_task.done()),
            "building_profile": self._build_pid if self._build_task and not self._build_task.done() else "",
            "friends": [{"name": f.name, "auto_reply": bool(f.auto_reply)} for f in self.ds.friends],
        }

    async def build(self, profile: str = "", effort: str | None = None) -> dict:
        """Your texting profile, or with `profile` the how-they-talk text of another voice from the lines imported
        for it (never your corpus or your profile). `effort` (quick | normal | thorough) is for this build; without
        it the level last chosen for you, or for that voice, is used."""
        pid = profile if profile and profile != personas_store.ME else ""
        level = analyze.clean_effort(effort) if effort else self.saved_effort(pid)
        extra = {"profile": pid} if pid else {}
        self._cancel_build = False
        self._build_active = True

        async def progress(stage: str, pct: float, text: str) -> None:
            await self.hub.emit("persona.progress", {"stage": stage, "pct": round(pct, 2), "text": text, **extra})
        try:
            if pid:
                return await self._build_voice(pid, progress, level)
            s = self.core.settings.s
            try:
                res = await analyze.build_profile(await self.client(analyze.model_for(level, s)), s, progress, level,
                                                  lambda: self._cancel_build)
            except (analyze.BuildCancelled, asyncio.CancelledError) as e:
                return await self._build_cancelled(e, extra, {"effort": level})
            except Exception as e:  # noqa: BLE001
                await self.hub.emit("persona.progress", {"stage": "error", "pct": 1.0, "text": f"{type(e).__name__}: {e}"})
                raise
            self.invalidate()
            await self.hub.emit("persona.progress", {"stage": "result", "pct": 1.0, "text": "done", "result": res})
            return res
        finally:
            self._build_active = False

    async def _build_cancelled(self, why: BaseException, extra: dict, result: dict) -> dict:
        """A cancelled build wrote nothing: say so, and for a task that was cancelled mid-call let the cancel go on."""
        text = "Build cancelled. Nothing was changed."
        try:
            await self.hub.emit("persona.progress", {"stage": "cancelled", "pct": 1.0, "text": text, **extra})
        except Exception:  # noqa: BLE001
            log.debug("persona build: the cancel notice was not sent", exc_info=True)
        if isinstance(why, asyncio.CancelledError):
            raise why
        return {**extra, **result, "cancelled": True, "profile_written": False, "text": text}

    def cancel_build(self) -> dict:
        """Stop the build that is running: before its next call at the latest, and at once when it is waiting on one."""
        running = bool(self._build_task and not self._build_task.done())
        active = running or self._build_active
        if active:
            self._cancel_build = True
        if running:
            self._build_task.cancel()
        return {"cancelled": active}

    async def _build_voice(self, pid: str, progress, level: str = analyze.DEFAULT_EFFORT) -> dict:
        name = self._voice_ready(pid)
        s = self.core.settings.s
        before = personas_store.master_text(pid, s)
        try:
            res = await analyze.build_voice(await self.client(analyze.model_for(level, s)), s, pid, name, progress, level,
                                            lambda: self._cancel_build)
        except (analyze.BuildCancelled, asyncio.CancelledError) as e:
            return await self._build_cancelled(e, {"profile": pid}, {"effort": level})
        except Exception as e:  # noqa: BLE001
            await self.hub.emit("persona.progress", {"stage": "error", "pct": 1.0, "profile": pid,
                                                      "text": f"{type(e).__name__}: {e}"})
            raise
        if res.get("profile_written"):
            meta = personas_store.load_meta(pid, s)
            meta["built"] = {"ts": time.time(), "samples": res.get("samples", 0), "model": res.get("model", ""),
                             "effort": res.get("effort", level)}
            personas_store.save_meta(pid, meta)
            # the same follow-up as a text edit in the Voices tab: its size is counted and its short version made again
            personas_svc = self.core.services.get("personas")
            if personas_svc is not None and hasattr(personas_svc, "master_written"):
                await personas_svc.master_written(pid, before)
        await self.hub.emit("persona.progress", {"stage": "result", "pct": 1.0, "text": "done", "profile": pid,
                                                  "result": res})
        return res

    def start_build(self, profile: str = "", effort: str | None = None) -> bool:
        if self._build_task and not self._build_task.done():
            return False
        pid = profile if profile and profile != personas_store.ME else ""
        if pid:
            self._voice_ready(pid)       # raises the plain reason before anything starts
        self._build_pid = pid
        self._build_task = asyncio.create_task(self.build(pid, effort), name="persona-build")
        self._build_task.add_done_callback(lambda t: t.cancelled() or t.exception() and
                                           log.warning("persona build failed: %r", t.exception()))
        return True

    async def import_path(self, path: str, friend: str | None = None, me: Any = None, owner: str = "auto",
                          profile: str = "") -> dict:
        """profile: someone other than the owner. Their messages go to that profile's examples and
        measured habits, and persona_messages, the owner's corpus, isn't touched."""
        if profile and profile != personas_store.ME:
            return await asyncio.to_thread(self._import_to_profile, profile, path, friend, me, owner)
        res = await asyncio.to_thread(ingest.import_path, path, friend, me, owner, self.core.settings.s)
        self.invalidate()
        return res

    def _import_to_profile(self, pid: str, path: str, friend: str | None, me: Any, owner: str) -> dict:
        if pid == personas_store.CONNOR or not personas_store.exists(pid):
            raise ValueError(f"No profile {pid} to import into.")
        a = ingest.rows_for_profile(path, friend, me, owner, self.core.settings.s)
        name = self._voice(pid)
        theirs = [m for c in a["convs"].values() for m in c if m["author"] == "me"]
        if not theirs:        # nothing of the person's: say why, and write nothing
            who = ", ".join(a["me_info"].get("me") or [])
            if a["format"] == "discord_package":
                raise ValueError(f"No messages by {name} were found in that package. Only DMs with you are used, and "
                                 "Connor has to know your Discord account for that: it learns it from your own data "
                                 "package, or from the Discord tab.")
            raise ValueError("Every author in that file looks like you, so nothing was added. Tick the author "
                             f"{name} should learn from, then import again." if (a["me_info"].get("authors") and not who)
                             else f"No messages by {who or name} were found in that file, so nothing was added.")
        src = Path(path).name[:80]
        all_rows = personas_store.read_example_rows(pid)
        # importing the same file again replaces what it added before (they carry the file's name), never doubles it
        rows = [r for r in all_rows if r.get("src") != src]
        replaced = len(all_rows) - len(rows)
        meta0 = personas_store.load_meta(pid)
        older = not replaced and any(i.get("source") == src and not i.get("tagged") for i in meta0.get("imports") or [])
        before = len(rows)
        pairs = retrieve.build_pairs(a["convs"])
        for p in pairs:
            # the line it answered is the other person's: the person's own earlier line is not shown as theirs
            last = p.context[-1] if p.context else None
            ctx = last["text"] if last and last["author"] == "them" else ""
            rows += [{"context": ctx, "line": line, "src": src} for line in p.reply]
        count = personas_store.write_examples(pid, rows)
        notes = list(a["notes"])
        if replaced:
            notes.insert(0, f"Replaced {replaced:,} earlier message{'s' if replaced != 1 else ''} from this file.")
        elif older:
            notes.insert(0, "This file was imported into this voice before, by an older version that did not mark its "
                            "lines, so they can’t be told apart and stay. To start clean, use Clear this voice’s imported "
                            "messages, then import again.")
        st = analyze.compute_stats(a["convs"])
        personas_store.stats_path(pid).write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        personas_store.write_generated(personas_store.stats_md_path(pid),
                                       "# Measured style habits\n\n" + analyze.stats_brief(st) + "\n")
        meta = personas_store.load_meta(pid)
        meta["examples"] = count
        # what was imported, listed in the voice's box (the last 20)
        meta["imports"] = [*(meta.get("imports") or [])[-19:],
                           {"ts": time.time(), "source": Path(path).name[:80], "format": a["format"],
                            "who": ", ".join(a["me_info"].get("me") or [])[:80], "messages": len(theirs),
                            "added": count - before, "tagged": True}]
        personas_store.save_meta(pid, meta)
        return {"format": a["format"], "profile": pid, "examples": count, "added": count - before,
                "replaced": replaced, "mine": st["your_messages"],
                "theirs": st["total_messages"] - st["your_messages"], "inserted": 0, "updated": 0, "duplicates": 0,
                "friends": [], "notes": notes,
                # lines that were only a link or a picture: counted in the habits, never written as examples
                "media_only": int((a["summary"].get("links") or {}).get("media_only_mine", 0))}

    def clear_imports(self, pid: str) -> dict:
        """Take every example line and the measured habits off a voice other than yours, so its messages can be imported
        again from nothing (the lines an older version saved carry no file name, so a second import could not replace
        them). A copy of the lines is kept beside the file. The voice's text, built or written by hand, and your own
        history are not touched."""
        if not pid or pid == personas_store.ME:
            raise ValueError("Only a voice other than yours can be cleared here; your own history is not touched.")
        name = self._voice(pid)
        if self._build_task and not self._build_task.done() and self._build_pid == pid:
            raise ValueError(f"{name} is being built from its messages right now. Wait for it to finish, or cancel it.")
        rows = personas_store.read_example_rows(pid)
        path = personas_store.examples_path(pid)
        backup = ""
        if rows and path.exists():
            dest = path.with_name(f"examples.backup-{time.strftime('%Y%m%d-%H%M%S')}.jsonl")
            dest.write_bytes(path.read_bytes())
            backup = dest.name
        personas_store.write_examples(pid, [])
        for p in (personas_store.stats_path(pid), personas_store.stats_md_path(pid)):
            p.unlink(missing_ok=True)
        meta = personas_store.load_meta(pid)
        meta["examples"] = 0
        meta["imports"] = []
        personas_store.save_meta(pid, meta)
        self._voice_plans.pop(pid, None)
        return {"ok": True, "profile": pid, "cleared": len(rows), "backup": backup}

    # ================================================================== commands
    def _register_commands(self) -> None:
        hub = self.hub

        @hub.command("discord.send_text")
        async def _send_text(data, client):
            d = data or {}
            return await self.send_text(d.get("friend"), d.get("text"))

        @hub.command("discord.group.read")
        async def _group_read(data, client):
            return await self.groups.show(str((data or {}).get("friend") or ""))

        @hub.command("persona.import")
        async def _import(data, client):
            return await self.import_path(data["path"], data.get("friend") or None, data.get("me") or None,
                                          data.get("owner") or "auto", data.get("profile") or "")

        @hub.command("persona.import.clear")
        async def _import_clear(data, client):
            try:
                return await asyncio.to_thread(self.clear_imports, str((data or {}).get("profile") or ""))
            except ValueError as e:
                return {"ok": False, "error": str(e)}

        @hub.command("persona.import.preview")
        async def _preview(data, client):
            return await asyncio.to_thread(ingest.preview, data["path"], data.get("friend") or None,
                                           data.get("me") or None, data.get("owner") or "auto",
                                           self.core.settings.s, 8, str(data.get("profile") or ""))

        @hub.command("persona.status")
        async def _status(data, client):
            try:
                return await self.status(str((data or {}).get("profile") or ""), bool((data or {}).get("plan")))
            except ValueError as e:
                return {"ok": False, "error": str(e)}

        @hub.command("persona.build")
        async def _build(data, client):
            pid = str((data or {}).get("profile") or "")
            effort = str(data.get("effort") or "") or None
            try:
                if data.get("wait"):
                    if pid and pid != personas_store.ME:
                        self._voice_ready(pid)
                    return await self.build(pid, effort)
                return {"started": self.start_build(pid, effort), "running": True}
            except ValueError as e:     # a voice that can't be built: the plain reason, nothing started
                if not pid:
                    raise
                return {"started": False, "ok": False, "error": str(e)}

        @hub.command("persona.build.cancel")
        async def _build_cancel(data, client):
            return self.cancel_build()

        @hub.command("persona.effort.set")
        async def _effort_set(data, client):
            try:
                return self.set_effort(str((data or {}).get("profile") or ""), str((data or {}).get("effort") or ""))
            except ValueError as e:
                return {"ok": False, "error": str(e)}

        @hub.command("persona.profile.get")
        async def _profile_get(data, client):
            friends, friends_edited = {}, {}
            fdir = store.friends_dir()
            if fdir.exists():
                for p in sorted(fdir.glob("*.md")):
                    friends[p.stem] = p.read_text(encoding="utf-8")
                    friends_edited[p.stem] = store.is_user_edited(p)
            return {"profile": store.read_text(store.profile_path()), "path": str(store.profile_path()),
                    "edited": store.is_user_edited(store.profile_path()),
                    "friends": friends, "friends_edited": friends_edited,
                    "stats": store.read_text(store.persona_dir() / "style_stats.md")}

        @hub.command("persona.profile.set")
        async def _profile_set(data, client):
            out = {}
            if data.get("profile") is not None:
                store.write_user(store.profile_path(), str(data["profile"]))
                out["profile"] = str(store.profile_path())
            if data.get("friend") and data.get("notes") is not None:
                p = store.friend_notes_path(data["friend"])
                store.write_user(p, str(data["notes"]))
                out["friend"] = str(p)
            return {"ok": True, **out}

        @hub.command("persona.drafts.list")
        async def _drafts(data, client):
            return {"drafts": await self.list_drafts(data.get("status", "pending"), int(data.get("limit", 50)))}

        @hub.command("persona.draft.approve")
        async def _approve(data, client):
            return await self.approve(int(data["draft_id"]), data.get("messages"), via="ui")

        @hub.command("persona.draft.skip")
        async def _skip(data, client):
            return await self.skip(int(data["draft_id"]))

        @hub.command("persona.draft.regenerate")
        async def _regen(data, client):
            return await self.regenerate(int(data["draft_id"]), data.get("instruction") or None)

        @hub.command("persona.pause")
        async def _pause(data, client):
            return await self.pause(data.get("minutes"))

        @hub.command("persona.resume")
        async def _resume(data, client):
            return await self.resume()

        @hub.command("persona.context.clear")
        async def _context_clear(data, client):
            try:
                return await self.clear_context(str((data or {}).get("friend") or ""))
            except ValueError as e:
                return {"ok": False, "error": str(e)}

        @hub.command("persona.log")
        async def _log_cmd(data, client):
            rows = await db.query("SELECT * FROM persona_log ORDER BY id DESC LIMIT ?", (int(data.get("limit", 50)),))
            for r in rows:
                r["messages"] = json.loads(r["messages"] or "[]")
                r.update(voice_of(r.get("meta")))        # profile / detail: which voice wrote it, when recorded
                if is_group(r["friend"]):
                    r["friend"] = self.groups.label(r["friend"])
            return {"log": rows}


def create(core) -> PersonaService:
    return PersonaService(core)
