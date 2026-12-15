"""Service "personas": the hub commands behind the Personas tab.

  personas.list, .get, .save, .delete, .compile, .check, .try, .import, .preview, .sends
  event personas.progress {id, stage, pct, text}

Reading a profile costs nothing. Only these call a model, and only when asked: compile (also after
saving a master), check, and try. `.preview` and the token numbers use the free counting endpoint.
A reply never waits on any of this: the old card keeps serving until a new one is written.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .. import llm
from ..config import PersonaSurface
from ..usage import record
from . import compiler, migrate, registry, sources, store, voice
from .store import CONNOR, ME

log = logging.getLogger(__name__)

RETRIEVED_LINE_TOKENS = 105          # measured, per retrieved line; these aren't cached
SAMPLE_MAX_TOKENS = 300
WRAPPER_TOKENS = 133                 # measured; replaced by a real count once one is available


class PersonasService:
    name = "personas"

    def __init__(self, core):
        self.core = core
        self.hub = core.hub
        self.llm_client: Any = None        # tests inject a fake
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._compiling: dict[str, int] = {}      # voices with a compile running or waiting, for their state
        self._pending: dict[str, asyncio.Task] = {}   # a compile a save started, until it begins
        self._counted: dict[tuple[str, str], int] = {}
        self._register_commands()

    async def start(self) -> None:
        try:
            await asyncio.to_thread(migrate.run)
        except Exception:
            log.exception("persona profiles: migration failed")   # replies don't depend on it

    async def stop(self) -> None:
        for t in self._tasks.values():
            if not t.done():
                t.cancel()

    # ------------------------------------------------------------------ helpers
    @property
    def s(self):
        return self.core.settings.s

    async def _client(self, model: str):
        if self.llm_client is not None:
            return self.llm_client
        agent = self.core.services.get("agent")
        if agent is not None and hasattr(agent, "client"):
            return await asyncio.to_thread(agent.client, model)
        return await asyncio.to_thread(llm.get_client, model)

    async def _count(self, text: str) -> tuple[int, bool]:
        """(tokens, estimated). Each distinct text is only counted once."""
        model = llm.fast(self.s)
        key = (model, store.sha(text))
        if key in self._counted:
            return self._counted[key], False
        n = await compiler.count_tokens(await self._client(model), model, text)
        if n is None:
            return compiler.estimate_tokens(text), True
        self._counted[key] = n
        return n, False

    async def _progress(self, pid: str, stage: str, pct: float, text: str = "") -> None:
        await self.hub.emit("personas.progress", {"id": pid, "stage": stage, "pct": pct, "text": text})

    def _lock(self, pid: str) -> asyncio.Lock:
        return self._locks.setdefault(pid, asyncio.Lock())

    @staticmethod
    def _need_folder(pid: str) -> None:
        if pid == CONNOR:
            raise ValueError("Connor's built-in voice goes into the prompt as written, with no card to compile.")
        if not store.exists(pid):
            raise ValueError(f"No profile {pid}")

    def _source(self, pid: str) -> str:
        meta = store.load_meta(pid, self.s)
        quotes = [r["line"] for r in store.read_examples(pid)]
        return compiler.compile_source(meta["name"], store.master_text(pid, self.s), quotes,
                                       store.read_text(store.stats_md_path(pid)), meta.get("blend", "master_first"))

    # ------------------------------------------------------------------ rows
    def _row(self, pid: str) -> dict:
        s = self.s
        meta = store.load_meta(pid, s)
        master = store.master_text(pid, s)
        card = store.card_text(pid)
        card_tokens = int(meta["card"].get("tokens") or 0) or (compiler.estimate_tokens(card) if card else 0)
        master_tokens = int(meta.get("master_tokens") or 0) or compiler.estimate_tokens(master)
        estimated = (bool(card) and not meta["card"].get("tokens")) or not meta.get("master_tokens")
        builtin = pid in store.BUILTIN
        stale, edited = store.stale(pid, s), False if pid == CONNOR else store.is_user_edited(store.card_path(pid))
        # Ready, Updating (a short version is being made now, or a save has just asked for one), Out of date (it
        # isn't, and nothing is making it: Update in Details, or it failed), Needs text (nothing written for it yet)
        state = ("needs_text" if not master.strip()
                 else "updating" if pid in self._compiling or pid in self._pending
                 else "out_of_date" if stale and not edited else "ready")
        return {"id": pid, "name": meta["name"], "kind": meta["kind"], "builtin": builtin, "state": state,
                "send": store.voice_send(pid, s),
                "speaks_as": meta.get("speaks_as", ""), "has_card": bool(card.strip()),
                "card_tokens": card_tokens, "master_tokens": master_tokens,
                # what each choice adds per message on Connor, wrapper included
                "per_message": {"card": card_tokens + WRAPPER_TOKENS if card else None,
                                "full": master_tokens + (0 if pid == CONNOR else WRAPPER_TOKENS)},
                "estimated": estimated, "stale": stale, "card_edited": edited,
                "has_master": bool(master.strip()), "examples": len(store.read_examples(pid)),
                "history": False if pid == CONNOR else store.has_history(pid), "used_by": store.used_by(pid, s),
                "score": meta["card"].get("score"), "flags": len(meta["card"].get("flags") or [])}

    def _surfaces(self) -> dict:
        out = {"connor": self._cost("connor")}
        if self._discord() is not None:
            out["discord"] = self._cost("discord")
        return out

    def _discord(self) -> Any:
        mods = getattr(self.s, "modules", None)
        return mods.section("discord") if hasattr(mods, "section") else None

    def _surface(self, which: str) -> Any:
        if which == "connor":
            return self.s.persona.connor
        ds = self._discord()
        if which == "discord" and ds is not None:
            return ds.surface
        raise ValueError(f"No surface {which}")

    def _surface_text(self, which: str) -> tuple[voice.Voice, str]:
        """The surface's voice and the cached text it adds."""
        s = self.s
        surf = self._surface(which)
        if which == "connor":
            v = voice.resolve(surf, settings=s, fallback=CONNOR)
            return v, voice.connor_prompt(s)[1]
        me = s.general.user_name or "the user"
        v = voice.resolve(surf, settings=s, fallback=ME)
        if v.pid == ME:
            return v, voice.own_profile_text(v, me) + "\n" + store.read_text(store.stats_md_path(ME))
        return v, voice.discord_block(v, me, "a friend")

    def _cost(self, which: str, counted: int | None = None) -> dict:
        v, text = self._surface_text(which)
        return {"profile": v.pid, "detail": v.detail, "cached": compiler.estimate_tokens(text) if counted is None else counted,
                "uncached": (v.examples + v.anchors) * RETRIEVED_LINE_TOKENS, "estimated": counted is None,
                "fell_back": v.detail != v.wanted}

    def _send_entry(self, override: str, detail: str, group: bool) -> dict:
        """What one voice's Send choice really sends to a friend or a group, from the same `resolve` a reply
        uses (the voice's own setting replaced by `detail`)."""
        ds = self._discord()
        v = voice.resolve(ds.surface, override, self.s, ME, detail)
        lines, why = voice.lines_sent(v, group)
        return {"profile": v.pid, "replaced": v.pid != (override or ds.surface.profile), "detail": v.detail,
                "fell_back": v.detail != v.wanted, "chars": len(v.text), "tokens": compiler.estimate_tokens(v.text),
                "lines": lines, "line_tokens": lines * RETRIEVED_LINE_TOKENS, "why": why}

    def sends(self) -> dict:
        """Every Detail choice for every profile, for the friends and groups tables. Reads files only.
        "" is the Discord surface's own profile, and a saved profile that's gone is listed too."""
        ds = self._discord()
        if ds is None:
            return {"friend": {}, "group": {}}
        ids = {"", *(p for p in store.list_ids() if p != CONNOR),
               *(f.profile for f in ds.friends), *(g.profile for g in ds.groups)}
        return {kind: {pid: {d: self._send_entry(pid, d, kind == "group") for d in ("default", "card", "full")}
                       for pid in ids}
                for kind in ("friend", "group")}

    # ------------------------------------------------------------------ commands
    def list_all(self) -> dict:
        return {"profiles": [self._row(p) for p in store.list_ids()], "surfaces": self._surfaces()}

    def get(self, pid: str) -> dict:
        if not store.exists(pid):
            raise ValueError(f"No profile {pid}")
        s = self.s
        row = self._row(pid)
        meta = store.load_meta(pid, s)
        if pid == CONNOR:
            return {**row, "meta": meta, "master": s.general.persona, "text": s.general.persona, "card": "", "additions": "",
                    "examples": [],
                    "friends": {}, "friends_edited": {}, "stats": "", "lint": {"master": [], "card": []},
                    "master_edited": False}
        master, card = store.read_text(store.master_path(pid)), store.card_text(pid)
        friends, edited = {}, {}
        fdir = store.friends_dir(pid)
        if fdir.exists():
            for p in sorted(fdir.glob("*.md")):
                friends[p.stem] = store.read_text(p)
                edited[p.stem] = store.is_user_edited(p)
        rows = store.read_examples(pid)
        additions = store.read_text(store.additions_path(pid))
        return {**row, "meta": meta, "master": master, "text": store.with_additions(master, additions), "card": card,
                "additions": additions, "examples": rows[:300],
                "examples_total": len(rows), "friends": friends, "friends_edited": edited,
                "stats": store.read_text(store.stats_md_path(pid)),
                "lint": {"master": compiler.lint(master), "card": compiler.lint(card)},
                "master_edited": store.is_user_edited(store.master_path(pid))}

    def _apply_identity(self, pid: str, data: dict, meta: dict) -> dict:
        if pid not in store.BUILTIN:
            if data.get("name") is not None:
                meta["name"] = store.clean_name(data["name"]) or meta["name"]
            if data.get("speaks_as") is not None:
                meta["speaks_as"] = store.clean_name(data["speaks_as"])
            if data.get("kind") in store.KINDS:
                meta["kind"] = data["kind"]
        if data.get("blend") in store.BLENDS:
            meta["blend"] = data["blend"]
        if isinstance(data.get("tts"), dict):
            t = data["tts"]
            meta["tts"] = {k: str(t.get(k) or "").strip() for k in store.TTS_KEYS}
        return meta

    async def save(self, data: dict) -> dict:
        data = data or {}
        pid = str(data.get("id") or "")
        if not pid:
            pid = store.create(data.get("name"), data.get("kind") or "character", data.get("speaks_as") or "")["id"]
        elif pid == CONNOR:
            text = data.get("text") if data.get("text") is not None else data.get("master")
            if text is not None:
                self.core.settings.update({"general": {"persona": sources.check_master(text)}})
            return {"ok": True, "id": CONNOR, "row": self._row(CONNOR)}
        elif not store.exists(pid):
            raise ValueError(f"No profile {pid}")
        meta = self._apply_identity(pid, data, store.load_meta(pid, self.s))
        before = store.master_text(pid, self.s)
        if data.get("text") is not None:        # the Voices tab's one box: the master and its additions as one text
            data = {**data, **dict(zip(("master", "additions"), store.split_text(
                str(data["text"]), store.read_text(store.master_path(pid)), store.read_text(store.additions_path(pid)))))}
        out: dict = {"ok": True, "id": pid, "moved_quotes": 0}
        if data.get("master") is not None:
            text = sources.check_master(data["master"])
            text = sources.fill_placeholders(text, meta.get("speaks_as") or meta["name"],
                                             self.s.general.user_name or "the user")
            if pid != ME:      # the owner's profile is never rewritten on save
                text, quotes = sources.split_quotes(text)
                if quotes:
                    store.write_examples(pid, store.read_examples(pid) + quotes)
                    out["moved_quotes"] = len(quotes)
            store.write_user(store.master_path(pid), text)
        if data.get("additions") is not None:
            store.write_user(store.additions_path(pid), str(data["additions"]))
        if data.get("card") is not None:
            await self._save_card(pid, str(data["card"]), meta)
        if data.get("friend") and data.get("notes") is not None:
            store.write_user(store.friend_notes_path(str(data["friend"]), pid), str(data["notes"]))
        if isinstance(data.get("examples"), list):
            store.write_examples(pid, [r for r in data["examples"] if isinstance(r, dict)])
        meta["examples"] = len(store.read_examples(pid))
        master = store.master_text(pid, self.s)
        if master != before and master.strip():
            meta["master_tokens"] = (await self._count(master))[0]
        if pid != ME or data.get("tts") is not None or data.get("blend") is not None or data.get("card") is not None \
                or store.meta_path(pid).exists():
            store.save_meta(pid, meta)
        out["recompiling"] = self._recompile_after(pid, master != before, data, out)
        out["row"] = self._row(pid)
        return out

    async def master_written(self, pid: str, before: str) -> dict:
        """A build (the Discord module's Build from messages) wrote this voice's master file itself, backup and kept
        sections included. What a text save does after its write happens here: the size is counted again and the short
        version is made again by itself, unless that is off or the short version was edited by hand. `before` is the
        text it replaced."""
        self._need_folder(pid)
        meta = store.load_meta(pid, self.s)
        meta["examples"] = len(store.read_examples(pid))
        master = store.master_text(pid, self.s)
        changed = master != before
        if changed and master.strip():
            meta["master_tokens"] = (await self._count(master))[0]
        store.save_meta(pid, meta)
        out: dict = {"ok": True, "id": pid}
        out["recompiling"] = self._recompile_after(pid, changed, {}, out)
        out["row"] = self._row(pid)
        return out

    async def _save_card(self, pid: str, text: str, meta: dict) -> None:
        """A hand-written card. Marked as made from this master, so it isn't stale yet; not marked
        as generated, so nothing replaces it without asking."""
        store.write_user(store.card_path(pid), text)
        meta["card"] = {**meta["card"], "master_sha": store.sha(store.master_text(pid, self.s)),
                        "tokens": (await self._count(text))[0] if text.strip() else 0,
                        "flags": compiler.lint(text)}

    def _recompile_after(self, pid: str, changed: bool, data: dict, out: dict) -> bool:
        """A changed master compiles again by itself, through `compile` below, unless the owner turned
        that off (settings.persona.auto_compile) or the save says `compile: false`; a save that says
        `compile: true` does it either way. A hand-edited card is left alone and goes stale; the
        owner's profile only compiles if it already has a card, because nothing sends it anywhere
        unasked. A compile still waiting for an earlier save of the same text is replaced, not queued:
        the Voices tab saves a few seconds after typing stops, and each compile is a model call."""
        want = data.get("compile")
        if want is None:
            want = self.s.persona.auto_compile
        if not changed or not want or data.get("card") is not None:
            return False
        if store.is_user_edited(store.card_path(pid)):
            out["card_kept"] = True
            return False
        if pid == ME and not store.card_text(ME).strip():
            return False
        earlier = self._tasks.get(pid)
        if earlier is not None and not earlier.done():
            earlier.cancel()
        task = self._tasks[pid] = asyncio.create_task(self._compile_quietly(pid), name=f"persona-compile-{pid}")
        self._pending[pid] = task
        task.add_done_callback(lambda t: self._pending.pop(pid, None) if self._pending.get(pid) is t else None)
        return True

    async def _stop_compiles(self, pid: str) -> None:
        """Cancels the compile a save started for this voice, waiting or running, and waits for it to end, so
        nothing is left to write the voice's folder after it is deleted. Reading the folder is safe at any time;
        a compile someone asked for by hand isn't in `_tasks`, and `_compile_locked` checks the voice is still
        there before it writes."""
        tasks = {t for t in (self._tasks.pop(pid, None), self._pending.pop(pid, None)) if t is not None}
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._compiling.pop(pid, None)

    async def _compile_quietly(self, pid: str) -> None:
        try:
            await self.compile(pid)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("persona compile failed: %s", e)

    async def compile(self, pid: str, force: bool = False) -> dict:
        self._need_folder(pid)
        master = store.master_text(pid, self.s)
        if not master.strip() and not store.read_text(store.stats_md_path(pid)).strip():
            raise ValueError("There's no master to compile yet.")
        if store.is_user_edited(store.card_path(pid)) and not force:
            return {"ok": False, "needs_confirm": True, "id": pid}      # the UI asks; nothing was spent
        model = llm.fast(self.s)
        if self._pending.get(pid) is asyncio.current_task():
            del self._pending[pid]                                      # begun: counted below, with no gap
        self._compiling[pid] = self._compiling.get(pid, 0) + 1          # "Updating" in the voice list
        try:
            try:
                done = await self._compile_locked(pid, master, model)
            finally:                                    # before the events below: a tab that looks again then sees it ready
                left = self._compiling.get(pid, 0) - 1  # (a delete may have cleared the count already)
                if left > 0:
                    self._compiling[pid] = left
                else:
                    self._compiling.pop(pid, None)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            await self._progress(pid, "error", 1.0, str(e))
            raise
        if done.get("gone"):                             # deleted while it was being made: nothing was written
            return {"ok": False, "id": pid, "gone": True, "error": "That voice was deleted before its short version was done."}
        await self._progress(pid, "done", 1.0, "Card ready")
        return {**done, "row": self._row(pid)}

    async def _compile_locked(self, pid: str, master: str, model: str) -> dict:
        async with self._lock(pid):
            await self._progress(pid, "compile", 0.1, "Compiling the voice card")
            card, used = await self._make_card(pid, master, model)
            tokens, _ = await self._count(card)
            master_tokens = (await self._count(master))[0] if master.strip() else None
            if not store.exists(pid):         # deleted while the model worked: writing now would bring the folder back
                return {"ok": False, "id": pid, "gone": True}
            backup = store.write_generated(store.card_path(pid), card + "\n")
            meta = store.load_meta(pid, self.s)
            meta["card"] = {**meta["card"], "master_sha": store.sha(master), "compiled": time.time(), "model": used,
                            "tokens": tokens, "score": None, "lost": [], "flags": compiler.lint(card)}
            if master_tokens is not None:
                meta["master_tokens"] = master_tokens
            store.save_meta(pid, meta)
        return {"ok": True, "id": pid, "tokens": tokens, "backup": str(backup) if backup else ""}

    async def _make_card(self, pid: str, master: str, model: str) -> tuple[str, str]:
        """(card, model). A short master already is a card: no call."""
        stats_line = compiler.texting_line(store.read_stats(pid))
        if master.strip() and (await self._count(master))[0] <= compiler.SHORT_MASTER:
            card, used = master.strip(), ""
        else:
            client = await self._client(model)
            if client is None:
                raise compiler.CardError(llm.missing_key_message(model))
            done = await compiler.compile_card(client, model, self._source(pid))
            card, used = done.text, done.model
        return (f"{card}\n{stats_line}" if stats_line else card), used

    async def check(self, pid: str) -> dict:
        """Validator advice and real token counts. On request only."""
        self._need_folder(pid)
        card = store.card_text(pid)
        if not card.strip():
            raise ValueError("There's no card to check yet.")
        model = llm.fast(self.s)
        client = await self._client(model)
        if client is None:
            raise ValueError(llm.missing_key_message(model))
        await self._progress(pid, "check", 0.2, "Checking the card")
        verdict = await compiler.validate_card(client, model, self._source(pid), card)
        meta = store.load_meta(pid, self.s)
        tokens, estimated = await self._count(card)
        master_tokens, _ = await self._count(store.master_text(pid, self.s))
        meta["card"] = {**meta["card"], **verdict, "tokens": tokens}
        meta["master_tokens"] = master_tokens
        store.save_meta(pid, meta)
        await self._progress(pid, "done", 1.0, "Checked")
        return {"ok": True, "id": pid, **verdict, "tokens": tokens, "estimated": estimated, "row": self._row(pid)}

    async def preview(self, which: str) -> dict:
        """What a surface adds per message, with a real count when one is available."""
        v, text = self._surface_text(which)
        tokens, estimated = await self._count(text)
        return {**self._cost(which, None if estimated else tokens), "text": text if which == "connor" else ""}

    async def sample(self, which: str, pid: str, text: str) -> dict:
        """One reply in a voice, on request. Nothing is sent, spoken or kept."""
        text = str(text or "").strip()[:800]
        if not text:
            raise ValueError("Type something for it to answer.")
        if not store.exists(pid):
            raise ValueError(f"No profile {pid}")
        if which != "connor":
            fn = registry.sampler_for(which)
            if fn is None:
                raise ValueError("The Discord module isn't running.")
            return await fn(text, pid)
        from ..agent.prompts import build_system          # the agent package imports this one
        s = self.s
        surface = PersonaSurface(**{**s.persona.connor.model_dump(), "profile": pid})
        model = llm.fast(s)
        client = await self._client(model)
        if client is None:
            raise ValueError(llm.missing_key_message(model))
        resp = await client.messages.create(model=model, max_tokens=SAMPLE_MAX_TOKENS,
                                            system=build_system(s, None, "", (), surface=surface),
                                            messages=[{"role": "user", "content": text}],
                                            **llm.quick_options(model, "low", False))
        record("persona_try", model, getattr(resp, "usage", None))
        return {"messages": ["".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")],
                "reason": "", "guards": []}

    async def import_file(self, data: dict) -> dict:
        """A new profile from a file. Fields a card uses to take over a host's prompt are dropped
        and reported, never stored."""
        got = await asyncio.to_thread(sources.read_import, data["path"])
        sources.check_master(got["master"])
        name = store.clean_name(data.get("name") or got["name"]) or "Imported"
        pid = store.create(name, data.get("kind") or "character")["id"]
        user = self.s.general.user_name or "the user"
        if got["examples"]:
            store.write_examples(pid, [{"context": sources.fill_placeholders(r["context"], name, user),
                                        "line": sources.fill_placeholders(r["line"], name, user)}
                                       for r in got["examples"]])
        res = await self.save({"id": pid, "master": got["master"], "compile": bool(data.get("compile", True))})
        return {**res, "format": got["format"], "dropped": got["dropped"], "ignored": got["ignored"]}

    def _register_commands(self) -> None:
        hub = self.hub

        @hub.command("personas.list")
        async def _list(data, client):
            return await asyncio.to_thread(self.list_all)

        @hub.command("personas.get")
        async def _get(data, client):
            return await asyncio.to_thread(self.get, str(data["id"]))

        @hub.command("personas.save")
        async def _save(data, client):
            out = await self.save(data)
            if isinstance(data, dict) and data.get("tts") is not None:
                await hub.emit("personas.tts", {"id": out.get("id") if isinstance(out, dict) else None})   # the voice service re-reads who speaks
            return out

        @hub.command("personas.delete")
        async def _delete(data, client):
            pid = str(data["id"])
            store.check_deletable(pid, self.s)    # a voice that stays keeps its compile
            await self._stop_compiles(pid)        # or a compile that finishes later would write the folder back
            dest = await asyncio.to_thread(store.delete, pid, self.s)
            if pid in self.s.persona.voice_send:       # a voice made later under the same id starts on Default
                self.core.settings.update({"persona": {"voice_send": {pid: "default"}}})
            return {"ok": True, "trash": dest.name}

        @hub.command("personas.compile")
        async def _compile(data, client):
            try:
                return await self.compile(str(data["id"]), bool(data.get("force")))
            except compiler.CardError as e:         # an answer for the owner, not a fault in Connor
                return {"ok": False, "id": str(data["id"]), "error": str(e)}

        @hub.command("personas.check")
        async def _check(data, client):
            return await self.check(str(data["id"]))

        @hub.command("personas.try")
        async def _try(data, client):
            return await self.sample(str(data.get("surface") or "connor"), str(data["id"]), data.get("text"))

        @hub.command("personas.import")
        async def _import(data, client):
            return await self.import_file(data)

        @hub.command("personas.preview")
        async def _preview(data, client):
            return await self.preview(str(data.get("surface") or "connor"))

        @hub.command("personas.sends")
        async def _sends(data, client):
            return await asyncio.to_thread(self.sends)


def create(core) -> PersonasService:
    return PersonasService(core)
