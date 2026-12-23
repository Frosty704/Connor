"""Agent service: turns user requests into Claude conversations with tool use.

Flow per turn:
  user text (+ captured images) -> stream Claude -> text deltas go to UI (chat.delta)
  and to TTS (voice reply sink) sentence by sentence -> client tool calls are executed
  via the tool registry (in parallel) -> loop until end_turn.

Barge-in: a new submission (or ptt) cancels the running turn and its speech.
Confirmations: tools call hub.confirm(); a spoken "yes"/"no" resolves it here.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

import threading

from .. import llm, providers, secrets  # noqa: F401 - secrets: tests turn keys off through this name
from ..capture.store import store as capture_store
from ..db import db
from ..personas.voice import connor_turn_note
from ..tools import registry
from ..tools.base import ToolResult, encode_image
from .. import usage as usage_mod
from . import chats as chats_mod, history, local_search, toolsearch
from .memory_review import MemoryReview
from .prompts import build_system, classify_yes_no

log = logging.getLogger(__name__)

# A refusal that names the deferred-tool / tool-search feature: a 400 ("deferred_tools is not supported") or
# OpenRouter's 403 permission_error ("Deferred-tool protocol is unavailable for this workspace").
DEFERRED_REFUSAL = re.compile(r"deferred[-_ ]?tools?|tool[-_ ]?search|defer[-_ ]?loading", re.I)

_sdk_lock = threading.Lock()


def _sdk():
    """The anthropic SDK takes ~5 s to import, so it's loaded lazily (and pre-warmed
    in a background thread at service start) instead of blocking core startup."""
    with _sdk_lock:
        import anthropic
        return anthropic

# A turn runs at most this many rounds of tools; then one last request, in which no tool can run, says where
# it stands (_close_at_limit). A retry after a refused request isn't a round: each kind happens once a turn
# (thinking) or a few times a run per provider (_recover_from_refusal), and MAX_REQUESTS bounds the loop anyway.
MAX_TOOL_ROUNDS = 40
MAX_REQUESTS = MAX_TOOL_ROUNDS + 10
LIMIT_NOTE = ("[Connor: this request has used all its tool rounds, so no more tools can run. Don't call any. In "
              "a sentence or two, tell the user what got done, what is left, and that they can say 'continue' to "
              "carry on.]")
LIMIT_FALLBACK = "I reached my step limit before this was finished. Say continue and I will carry on."
# Tools ran and the model then stopped without saying how it went (empty, cut off, refused): said instead.
NO_ANSWER_FALLBACK = ("I got part of the way, but my reply ended before I could tell you how it went. Say continue "
                      "and I will pick it up from there.")
# The same call failing with the same result this often in one turn: the result says to stop repeating it.
# Failures only (an error, or ToolResult.failed): polling a list that doesn't change is normal.
SAME_ERROR_LIMIT = 3
STUCK_NOTE = ("[Connor: this exact call has failed with this same error {n} times. Do not repeat it. Change "
              "the approach, or tell the user what is blocking.]")
# Tool lines a finished turn keeps in history: the first few and the last ones, where "continue" goes on from.
HISTORY_NOTES_FIRST, HISTORY_NOTES_LAST = 4, 20

# Core tools always sent with every request; the rest load on demand through tool search (the
# provider's own, or Connor's: local_search.py). Keep the everyday, latency-sensitive ones here. Module
# tools opt in with @tool(eager=True) instead.
EAGER_TOOLS = {
    "calculate", "convert_units", "world_time", "weather",
    "image_search", "show_image", "wikipedia", "set_timer", "set_alarm", "set_reminder", "list_timers",
    "cancel_timer", "start_stopwatch", "pause_stopwatch", "resume_stopwatch", "lap_stopwatch", "reset_stopwatch",
    "read_stopwatch", "remember", "recall", "open_app", "close_app", "media_control", "now_playing", "set_volume",
    "type_text", "press_keys", "screenshot_desktop", "look_at_capture", "screenshot_window",
    "show_fact_check", "show_translation", "show_text", "vr_status", "vr_capture_view",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_log(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id TEXT, role TEXT, text TEXT, meta TEXT, ts REAL
);
CREATE INDEX IF NOT EXISTS chat_log_ts ON chat_log(ts);
"""


def spoken_confirm(data: dict) -> str:
    """Short spoken version of a confirmation prompt: the question plus who it's for.
    File names, capture ids, commands and long text stay on screen only."""
    if data.get("spoken"):
        return str(data["spoken"])
    title = (data.get("title") or "Confirm?").strip().rstrip("?")
    to = ""
    for line in (data.get("detail") or "").splitlines():
        if line.lower().startswith("to:"):
            to = line.split(":", 1)[1].strip()
            break
    return f"{title}{f' to {to}' if to else ''}? Say yes or no."


def _cache_tail(msgs: list[dict]) -> list[dict]:
    """Rolling prompt-cache breakpoint on the newest message (a copy; stored messages stay
    unmarked). Each tool round re-sends the whole turn so far; with this the earlier part is
    read from the cache (a tenth of the price) instead of being billed as new input every time.
    Together with the system and tools breakpoints this stays within the API's limit of 4."""
    if not msgs:
        return msgs
    last = msgs[-1]
    content = last.get("content")
    if last.get("role") != "user" or not isinstance(content, list) or not content \
            or not isinstance(content[-1], dict) or content[-1].get("type") not in ("text", "tool_result", "image"):
        return msgs
    marked = {**last, "content": content[:-1] + [{**content[-1], "cache_control": {"type": "ephemeral"}}]}
    return msgs[:-1] + [marked]


def _strip_thinking(msgs: list[dict]) -> list[dict]:
    """Drop thinking blocks from assistant messages (used to recover from a rejected
    thinking signature); everything else is kept as-is."""
    out = []
    for m in msgs:
        c = m.get("content")
        if m.get("role") == "assistant" and isinstance(c, list):
            kept = [b for b in c if (b.get("type") if isinstance(b, dict) else getattr(b, "type", ""))
                    not in ("thinking", "redacted_thinking")]
            m = {**m, "content": kept or [{"type": "text", "text": "(thinking)"}]}
        out.append(m)
    return out


def said_at(when: float | None = None) -> str:
    """The note an earlier turn carries in history: when the user said it, in local time."""
    import datetime as _dt
    t = _dt.datetime.fromtimestamp(time.time() if when is None else when).astimezone()
    return "[said " + t.strftime("%a %d %b, %I:%M %p").replace(" 0", " ") + "]"


def _sanitize_for_history(msg: dict) -> dict:
    """Replace heavy image blocks with short placeholders once a turn is committed."""
    content = msg.get("content")
    if not isinstance(content, list):
        return msg
    out = []
    for block in content:
        if isinstance(block, dict):
            if block.get("type") == "image":
                out.append({"type": "text", "text": "[image omitted from history]"})
                continue
            if block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                inner = [
                    {"type": "text", "text": "[image omitted from history]"} if b.get("type") == "image" else b
                    for b in block["content"]
                ]
                block = {**block, "content": inner}
        out.append(block)
    return {**msg, "content": out}


def _closing_messages(turn_msgs: list[dict]) -> list[dict]:
    """The turn so far plus LIMIT_NOTE, as a valid request: tool results stay directly after their calls,
    and a paused response loses any call that never got its result (with its thinking, which can't stay
    in an edited message)."""
    msgs = list(turn_msgs)
    last = msgs[-1]
    if last["role"] == "assistant":
        def kind(b, key="type"):
            return b.get(key) if isinstance(b, dict) else getattr(b, key, None)
        answered = {kind(b, "tool_use_id") for b in last["content"]}
        kept = [b for b in last["content"]
                if kind(b) not in ("tool_use", "server_tool_use") or kind(b, "id") in answered]
        if len(kept) != len(last["content"]):
            msgs[-1:] = _strip_thinking([{**last, "content": kept}]) if kept else []
    note = {"type": "text", "text": LIMIT_NOTE}
    if msgs[-1]["role"] == "user":
        msgs[-1] = {**msgs[-1], "content": [*msgs[-1]["content"], note]}
    else:
        msgs.append({"role": "user", "content": [note]})
    return msgs


def _routes_to_smart(spec, cfg) -> bool:
    """Does running this tool move the turn to the smart model? Each routing setting answers for
    its own tools: looking at images, or controlling the PC. A tool marked smart outside both
    (a user module's) moves with either."""
    if spec is None:
        return False
    if spec.smart == "vision":
        return cfg.route_vision_to_smart
    if spec.category == "pc":
        return cfg.route_pc_tasks_to_smart
    return bool(spec.smart) and (cfg.route_vision_to_smart or cfg.route_pc_tasks_to_smart)


class AgentService:
    name = "agent"

    def __init__(self, core):
        self.core = core
        self.hub = core.hub
        self._client: anthropic.AsyncAnthropic | None = None
        self.turns: list[chats_mod.Turn] = []      # committed conversation, one list per turn (chats.py: which log rows)
        self._task: asyncio.Task | None = None
        # What a provider has refused with a 400 this run, per provider: the table says what it should
        # accept, and these catch the rest. Server tool generations refused, past the end means none.
        self._server_tools_idx: dict[str, int] = {}
        self._tool_search_failed: set[str] = set()
        self._portable_refused: set[str] = set()      # providers whose own (portable) tool search refused us: Connor's own
        self._effort_failed: set[str] = set()
        # Local tool search (local_search.py): per provider, the tools the next turn starts with. Only
        # names, only tools the model used, at most local_search.CARRY; cleared with the conversation.
        self._carried: dict[str, list[str]] = {}
        self.chats = chats_mod.Chats(self)         # new / archived / deleted chats, deleted messages (chats.py)
        self.memreview = MemoryReview(self)        # the background look at a quiet chat for facts to keep (memory_review.py)
        self._review_task: asyncio.Task | None = None
        self._register_commands()

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        db.ensure_schema(SCHEMA)
        history.migrate()
        self.hub.on_event(history.record_event)      # persist cards / tool lines / errors
        threading.Thread(target=_sdk, name="anthropic-import", daemon=True).start()
        voice = self.core.services.get("voice")
        if voice is not None:
            voice.on_utterance(self._on_utterance)
        else:
            log.info("voice service not available; agent is text-only")
        self.hub.on_event(self._on_hub_event)
        self._review_task = asyncio.create_task(self.memreview.run(), name="memory-review")   # its periodic caller

    async def stop(self) -> None:
        task, self._review_task = self._review_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self.cancel(silent=True)

    def on_secrets_changed(self, name: str) -> None:
        if name in providers.key_names():
            self._client = None
            llm.reset_clients()

    def client(self, model: str | None = None):
        """Client for the model's provider; None if a key it needs is missing."""
        model = model or llm.fast(self.core.settings.s)
        if llm.provider_id(model) == "anthropic":
            if self._client is None:
                _sdk()
                self._client = llm.get_client(model)
            return self._client
        _sdk()
        return llm.get_client(model)

    # ------------------------------------------------------------------ public API
    @property
    def busy(self) -> bool:
        """A turn is running."""
        return self._task is not None and not self._task.done()

    async def submit(self, text: str, capture_ids: list[str] | None = None,
                     source: str = "ui", speak: bool = True, shown: str | None = None,
                     heard: bool = False) -> str:
        """shown: what the chat and the log show for this turn, when `text` is meant for the model
        only (a long note from a feature, not something the user said). heard: the user said it to Connor
        out loud (the voice path of `_on_utterance`, whatever the engine is called in `source`)."""
        turn_id = self.hub.new_id("turn")
        await self.cancel(silent=True, new_turn=True)
        self._task = asyncio.create_task(
            self._run_turn(turn_id, text.strip(), capture_ids or [], source, speak, shown, heard),
            name=f"turn-{turn_id}")
        return turn_id

    async def cancel(self, silent: bool = False, new_turn: bool = False) -> None:
        """new_turn: a turn is about to start, so the thinking sound armed for it stays."""
        task = self._task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        # Both explicit cancels and barge-in (silent=True) stop the old turn's speech.
        voice = self.core.services.get("voice")
        if voice is not None:
            await voice.stop_speaking(keep_thinking=new_turn)

    # ------------------------------------------------------------------ voice glue
    async def _on_utterance(self, text: str, meta: dict) -> None:
        text = (text or "").strip()
        if not text:
            return
        pending = self.hub.pending_confirm()
        if pending is not None:
            yn = classify_yes_no(text)
            if yn is not None:
                self.hub.resolve_confirm(pending.id, yn)
                return
            # Anything else counts as "no" and becomes a new request.
            self.hub.resolve_confirm(pending.id, False)
        capture_ids: list[str] = []
        vr = self.core.services.get("vr")
        if vr is not None and hasattr(vr, "take_pending_capture"):
            try:
                cid = vr.take_pending_capture(max_age_s=20)
                if cid:
                    capture_ids.append(cid)
            except Exception:
                log.exception("take_pending_capture failed")
        await self.submit(text, capture_ids, source=meta.get("source", "voice"), heard=True)

    async def _on_hub_event(self, type: str, data: dict) -> None:
        # Read confirmation prompts aloud so the user can answer by voice in VR.
        if type == "confirm.request":
            voice = self.core.services.get("voice")
            if voice is not None and self.core.settings.s.tts.enabled:
                asyncio.create_task(voice.say(spoken_confirm(data)))

    # ------------------------------------------------------------------ turn
    def _defers(self, s, model) -> bool:
        """The provider's own (server-side) tool search flags the rarely-used tools. A provider without one
        has Connor's own instead: _local_defers."""
        return bool(getattr(s.llm, "tool_search", False) and llm.supports_tool_search(model)
                    and llm.provider_id(model) not in self._tool_search_failed
                    and llm.provider_id(model) not in self._portable_refused)

    def _local_search_mode(self, model) -> bool:
        """Is this provider on Connor's own tool search, whatever the settings say: it has no server search, or
        its portable one was refused (_portable_refused)? The ones that never change under a turn's feet."""
        return bool(llm.local_tool_search(model)
                    or (llm.tool_search_mode(model) == "portable" and llm.provider_id(model) in self._portable_refused))

    def _local_defers(self, s, model) -> bool:
        """Connor's own tool search (local_search.py), for a provider with none of its own (or whose own was
        refused). Never together with _defers. A refusal that names tool search (_recover_from_refusal) turns
        it off for that provider: every tool is sent."""
        return bool(getattr(s.llm, "tool_search", False) and self._local_search_mode(model)
                    and llm.provider_id(model) not in self._tool_search_failed)

    def _recover_from_refusal(self, model, error: str, status: int = 400) -> bool:
        """The provider refused something optional (a 400, or a 403 that names deferred tools): leave it out
        for this provider from now on. -> try again? The provider table should prevent these; this is the
        safety net for what it can't know. Only a 400 can be about the other options."""
        pid = llm.provider_id(model)
        if pid not in self._tool_search_failed and DEFERRED_REFUSAL.search(error):
            if llm.tool_search_mode(model) == "portable" and pid not in self._portable_refused:
                log.warning("%s refused its own tool search, using Connor's own instead: %s", pid, llm.redact(error))
                self._portable_refused.add(pid)
            else:
                log.warning("%s rejected tool search, sending all tools instead: %s", pid, llm.redact(error))
                self._tool_search_failed.add(pid)
            return True
        if status != 400:
            return False
        idx = self._server_tools_idx.get(pid, 0)
        if idx < len(llm.provider(model).server_tools) and ("web_search" in error or "web_fetch" in error):
            log.warning("%s rejected a server tool version, falling back: %s", pid, llm.redact(error))
            self._server_tools_idx[pid] = idx + 1
            return True
        if pid not in self._effort_failed and ("output_config" in error or "effort" in error):
            log.warning("%s rejected the effort setting, leaving it out: %s", pid, llm.redact(error))
            self._effort_failed.add(pid)
            return True
        return False

    def _tool_params(self, s, model: str | None = None, loaded=()) -> list[dict]:
        """The tools for one request. `loaded`: names of the deferred tools this turn has loaded through
        Connor's own tool search (local_search.py); only a provider without server tool search uses it."""
        model = model or llm.fast(s)
        specs = registry.available(self.core)
        defer = self._defers(s, model)
        local = self._local_defers(s, model)
        tools: list[dict] = []
        withheld = []                           # local search: deferred tools, not sent until loaded
        for t in specs:
            if local and not (t.eager or t.name in EAGER_TOOLS):
                withheld.append(t)
                continue
            d = t.anthropic_schema()
            if defer and not (t.eager or t.name in EAGER_TOOLS):
                d["defer_loading"] = True       # found on demand via tool search
            tools.append(d)
        tools += llm.web_tools(model, self._server_tools_idx.get(llm.provider_id(model), 0),
                               s.llm.web_search, s.llm.web_fetch,
                               max(1, int(getattr(s.llm, "web_search_max_uses", 2))), s.general.timezone)
        if defer:
            tools.append({"type": "tool_search_tool_bm25_20251119", "name": "tool_search_tool_bm25"})
        if withheld:
            tools.append(local_search.definition(withheld))
        # cache breakpoint on the last tool that is always sent (never on a deferred one, nor on
        # OpenRouter's own tool shapes, whose schema has no such field)
        for i in range(len(tools) - 1, -1, -1):
            if not tools[i].get("defer_loading") and not str(tools[i].get("type", "")).startswith("openrouter:"):
                tools[i] = {**tools[i], "cache_control": {"type": "ephemeral"}}
                break
        if withheld and loaded:
            # After the breakpoint, in the order they were found: what comes before them never changes
            by_name = {t.name: t for t in withheld}
            tools += [by_name[n].anthropic_schema() for n in loaded if n in by_name]
        return tools

    def _withheld(self, s, model) -> list:
        """The deferred tools of a local-search request: what _tool_params leaves out until it is loaded."""
        if not self._local_defers(s, model):
            return []
        return [t for t in registry.available(self.core) if not (t.eager or t.name in EAGER_TOOLS)]

    def _remember_loaded(self, model, loaded: list[str], called) -> None:
        """Turn over: the next turn starts with the tools this one loaded and used, plus those it was
        already carrying, the newest CARRY of them, in the order they were loaded."""
        pid = llm.provider_id(model)
        before, called = self._carried.get(pid, []), set(called)
        keep = [n for n in loaded if n in before or n in called]
        if keep:
            self._carried[pid] = keep[-local_search.CARRY:]
        else:
            self._carried.pop(pid, None)

    def _history_messages(self, max_turns: int) -> list[dict]:
        msgs: list[dict] = []
        for turn in self.turns[-max_turns:]:
            msgs.extend(turn)
        return msgs

    def _turn_hints(self, text: str) -> list[str]:
        mm = getattr(self.core, "modules", None)
        if mm is None or not text:
            return []
        try:
            return mm.turn_hints(text)
        except Exception:
            log.exception("module turn hints failed")
            return []

    def _prompt_fragments(self) -> list[str]:
        """System-prompt text of the running modules (static per enabled set + their settings)."""
        mm = getattr(self.core, "modules", None)
        if mm is None:
            return []
        try:
            return mm.prompt_fragments()
        except Exception:
            log.exception("module prompt fragments failed")
            return []

    async def _memory_snippet(self) -> str:
        try:
            from ..tools.info.memory import memory_prompt_snippet
        except Exception:
            return ""
        try:
            return await memory_prompt_snippet()
        except Exception:
            log.exception("memory snippet failed")
            return ""

    async def _run_turn(self, turn_id: str, text: str, capture_ids: list[str],
                        source: str, speak: bool, shown: str | None = None, heard: bool = False) -> None:
        hub, core = self.hub, self.core
        s = core.settings.s
        caps = [c for c in (capture_store.get(cid) for cid in capture_ids) if c]
        stored_user = {"role": "user", "content": [{"type": "text", "text": text or "(no text)"}]}
        user_id = None                              # the chat_log row of the user's line (chats.py finds the turn by it)
        model = llm.fast(s)
        # Talked over before the model was reached: still a turn that ended, with the same record as
        # one interrupted mid-reply. Otherwise the request vanishes with no chat.done and no history.
        try:
            display = text if shown is None else shown
            voice = core.services.get("voice")
            spoken = bool(speak and voice is not None and s.tts.enabled)
            await hub.emit("chat.user", {"turn_id": turn_id, "text": display, "source": source, "spoken": spoken,
                                         "images": [core.file_url(c.path) for c in caps]})
            user_id = await self._log(turn_id, "user", display, {"captures": capture_ids, "source": source})
            anthropic = await asyncio.to_thread(_sdk)   # usually already imported by the warm-up

            reply = voice.open_reply(turn_id) if spoken else None

            smart = bool(caps and s.llm.route_vision_to_smart)
            model = llm.smart(s) if smart else llm.fast(s)
            if caps and not llm.supports_images(model) and llm.supports_images(llm.fast(s)):
                model, smart = llm.fast(s), False
            client = self.client(model)
            if client is None:
                await self._fail(turn_id, llm.missing_key_message(model), reply)
                return

            user_content: list[dict] = []
            for c in caps:
                b64, mt = await asyncio.to_thread(encode_image, c.path)
                user_content.append({"type": "image", "source": {"type": "base64", "media_type": mt, "data": b64}})
                user_content.append({"type": "text", "text": f"[capture {c.id} from {c.source}]"})
            user_content.append({"type": "text", "text": text or "(no text)"})
            stored_user = {"role": "user", "content": list(user_content)}     # what history keeps
            hints = self._turn_hints(text)
            lines = await asyncio.to_thread(connor_turn_note, s, text)    # empty unless retrieval is on
            if lines:
                hints.append(lines)
            if hints:                                   # this message only: not cached, not stored
                user_content.append({"type": "text", "text": "[Connor's note for this request: " + " ".join(hints) + "]"})
            turn_msgs: list[dict] = [{"role": "user", "content": user_content}]

            spoken_parts: list[str] = []
            tool_notes: list[str] = []
            citations: dict[str, str] = {}
            usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0}
            t0 = time.perf_counter()
            first_token_ms = None
            await hub.set_state(thinking=True)
        except asyncio.CancelledError:
            self._commit(stored_user, "(interrupted)", [], turn_id, user_id)
            await hub.emit("chat.done", {"turn_id": turn_id, "text": "", "interrupted": True, "model": model})
            await hub.set_state(thinking=False)
            raise
        completed = False
        trace = toolsearch.SearchTrace()         # observation only: searches, their timings, what the turn used
        loaded: list[str] = []                   # local tool search: deferred tools loaded so far, in order found
        try:
            withheld = self._withheld(s, model)
            if withheld:
                names = {t.name for t in withheld}
                loaded = [n for n in self._carried.get(llm.provider_id(model), []) if n in names]
            memory = await self._memory_snippet()
            # Built ONCE per turn: thinking blocks are bound to the exact system prompt they
            # were created with, and the prompt contains the current time - rebuilding it
            # between tool iterations made the API reject our own thinking (400 signature).
            system = build_system(s, hub.state.get("vr"), memory, self._prompt_fragments())
            stripped_thinking = False
            rounds, at_limit = 0, False
            failures: dict[tuple, int] = {}      # stuck guard: (tool, arguments, error) -> times this turn
            for _ in range(MAX_REQUESTS):
                withheld = self._withheld(s, model)     # empty unless Connor's own tool search is in play
                tools = self._tool_params(s, model, loaded)
                trace.note_request(tools)
                if withheld:
                    trace.note_local(local_search.NAME, (t.name for t in withheld), loaded)
                messages = _cache_tail(self._history_messages(s.llm.max_history_turns) + turn_msgs)
                if spoken_parts and not spoken_parts[-1].endswith((" ", "\n")):
                    spoken_parts.append(" ")
                    if reply:
                        reply.feed(" ")
                mark = len(spoken_parts)                # where this response's words start
                try:
                    final = await self._stream_once(client, model, s, system, tools, messages,
                                                     turn_id, reply, spoken_parts, smart, trace)
                except (anthropic.BadRequestError, anthropic.PermissionDeniedError) as e:
                    if isinstance(e, anthropic.BadRequestError) and not stripped_thinking \
                            and "signature" in str(e) and "thinking" in str(e):
                        log.warning("thinking block rejected; retrying without earlier thinking: %s", llm.redact(e))
                        turn_msgs[:] = _strip_thinking(turn_msgs)
                        stripped_thinking = True
                        continue
                    if self._recover_from_refusal(model, str(e), e.status_code):
                        continue
                    raise
                if first_token_ms is None:
                    first_token_ms = getattr(self, "_last_first_token_ms", None)
                for k in usage:
                    usage[k] += getattr(final.usage, k, 0) or 0

                turn_msgs.append({"role": "assistant", "content": final.content})
                trace.end_response(final.content)
                await self._report_server_tools(turn_id, final.content, citations, tool_notes, trace)

                if final.stop_reason == "tool_use":
                    tool_uses = [b for b in final.content if b.type == "tool_use"]
                    if withheld:
                        results = await self._exec_local(turn_id, tool_uses, tool_notes, trace, withheld, loaded,
                                                         failures)
                    else:
                        results = await asyncio.gather(*(self._exec_tool(turn_id, b, tool_notes, failures=failures)
                                                         for b in tool_uses))
                    turn_msgs.append({"role": "user", "content": list(results)})
                    if any(_routes_to_smart(registry.tools.get(b.name), s.llm) for b in tool_uses) \
                            and llm.smart(s).provider == llm.provider_id(model) \
                            and self._local_search_mode(llm.smart(s)) == self._local_search_mode(model):
                        # same provider only: thinking blocks can't be replayed across providers; and the
                        # same tool search mode, or the tools in the next request would change under the turn
                        smart_client = self.client(llm.smart(s))
                        if smart_client is not None:
                            model, client, smart = llm.smart(s), smart_client, True
                elif final.stop_reason != "pause_turn":
                    if final.stop_reason == "refusal":
                        log.info("model refused")
                    break
                rounds += 1
                if rounds >= MAX_TOOL_ROUNDS:
                    at_limit = True
                    break
            else:
                at_limit = True
            unanswered = False
            if at_limit:
                log.info("turn %s stopped at the tool round limit: %d rounds", turn_id, rounds)
                await self._close_at_limit(turn_id, client, model, s, system, turn_msgs, loaded, reply,
                                           spoken_parts, smart, trace, usage, citations, tool_notes)
                if first_token_ms is None:
                    first_token_ms = self._last_first_token_ms
            else:
                # a stop that asks for nothing more: a call it cut off is never run
                await self._close_rows(turn_id, [b for b in final.content if b.type == "tool_use"],
                                       "not run: the reply ended early")
                # silence after tools is only a reply when the turn already spoke and ended normally
                unanswered = rounds > 0 and (not "".join(spoken_parts).strip() or
                                             (not "".join(spoken_parts[mark:]).strip()
                                              and final.stop_reason != "end_turn"))
                if unanswered:
                    log.info("turn %s ended without an answer after %d tool rounds (%s)", turn_id, rounds,
                             final.stop_reason)
                    await self._say_fixed(turn_id, NO_ANSWER_FALLBACK, reply, spoken_parts)
            completed = True
            trace.outcome = "limit" if at_limit else "no_answer" if unanswered else "done"
        except asyncio.CancelledError:
            trace.outcome = "interrupted"
            partial = "".join(spoken_parts).strip()
            self._commit(stored_user, (partial + " (interrupted)") if partial else "(interrupted)", tool_notes,
                         turn_id, user_id)
            await hub.emit("chat.done", {"turn_id": turn_id, "text": partial, "interrupted": True,
                                         "model": model})
            await hub.set_state(thinking=False)
            raise
        except anthropic.AuthenticationError:
            await self._fail(turn_id, llm.auth_message(model), reply)
            return
        except anthropic.NotFoundError as e:
            await self._fail(turn_id, f"{llm.provider(model).label} doesn't offer the model {model} to this key. "
                                      "Pick another in the General tab.", reply, detail=str(e))
            return
        except anthropic.RateLimitError:
            await self._fail(turn_id, f"{llm.provider(model).label} is rate limiting me. Give me a moment.", reply)
            return
        except anthropic.APIConnectionError:
            await self._fail(turn_id, llm.unreachable_message(model), reply)
            return
        except anthropic.APIStatusError as e:
            await self._fail(turn_id, f"{llm.provider(model).label} returned an error.", reply, detail=str(e))
            return
        except Exception as e:  # noqa: BLE001
            log.exception("turn failed")
            await self._fail(turn_id, "Something went wrong on my end.", reply, detail=repr(e))
            return
        finally:
            # An error after tools ran: keep what was done, or "continue" has nothing to go on. Only here, so
            # once, also when a stop arrives while the error is being reported. (A finished turn commits below,
            # an interrupted one has.)
            if not completed and trace.outcome != "interrupted" and tool_notes:
                partial = "".join(spoken_parts).strip()
                self._commit(stored_user, f"{partial} (stopped by an error)".lstrip(), tool_notes, turn_id, user_id)
            if loaded or self._carried.get(llm.provider_id(model)):
                self._remember_loaded(model, loaded, trace.called)
            trace.finish()                       # one log line, however the turn ended
            await hub.set_state(thinking=False)

        full = "".join(spoken_parts).strip()
        if reply:
            await reply.close()
        if citations:
            await hub.card("sources", {"sources": [{"title": t, "url": u} for u, t in list(citations.items())[:8]]},
                           turn_id=turn_id)
        committed = self._commit(stored_user, full, tool_notes, turn_id, user_id)
        self.memreview.note(text, full, source, shown, turn_id, heard)         # for the next memory review (Connor's own chat only)
        total_ms = round((time.perf_counter() - t0) * 1000)
        await hub.emit("chat.done", {"turn_id": turn_id, "text": full, "model": model, "usage": usage,
                                     "ms": total_ms, "first_token_ms": first_token_ms})
        reply_id = await self._log(turn_id, "assistant", full, {"model": model, "usage": usage, "ms": total_ms})
        if committed is not None:
            committed.reply_id = reply_id

    async def _close_at_limit(self, turn_id: str, client, model, s, system, turn_msgs: list[dict], loaded,
                              reply, spoken_parts: list[str], smart: bool, trace, usage: dict,
                              citations: dict[str, str], tool_notes: list[str]) -> None:
        """The one request after the last tool round: same tools and system prompt (the cache, and thinking
        blocks, are bound to them), tool_choice none, and a note asking where things stand. Nothing it calls
        is run. No answer (refused, failed, no text) -> LIMIT_FALLBACK, shown and spoken like a reply."""
        anthropic = _sdk()
        self._space(reply, spoken_parts)
        mark = len(spoken_parts)
        answered = False
        try:
            tools = self._tool_params(s, model, loaded)
            msgs = _closing_messages(turn_msgs)
            history = self._history_messages(s.llm.max_history_turns)
            choice = {"tool_choice": {"type": "none"}} if tools else None
            stripped = False
            while True:
                trace.note_request(tools)
                try:
                    final = await self._stream_once(client, model, s, system, tools, _cache_tail(history + msgs),
                                                    turn_id, reply, spoken_parts, smart, trace, extra=choice)
                    break
                except anthropic.BadRequestError as e:
                    if not stripped and "signature" in str(e) and "thinking" in str(e):
                        msgs, stripped = _strip_thinking(msgs), True
                    elif choice:
                        # an endpoint without tool_choice: ask plainly, with nothing that runs on a server
                        log.warning("%s refused the closing request, retrying without tool_choice: %s",
                                    llm.provider_id(model), llm.redact(e))
                        choice = None
                        tools = [t for t in tools
                                 if not str(t.get("type", "")).startswith(("web_", "openrouter:"))]
                    else:
                        raise
            for k in usage:
                usage[k] += getattr(final.usage, k, 0) or 0
            calls = [b for b in final.content if b.type == "tool_use"]
            trace.end_response([b for b in final.content if b.type != "tool_use"])
            await self._report_server_tools(turn_id, final.content, citations, tool_notes, trace)
            await self._close_rows(turn_id, calls, "not run: the step limit was reached")
            answered = bool("".join(spoken_parts[mark:]).strip())
        except Exception as e:  # noqa: BLE001 - the turn still ends with an answer
            log.warning("closing request at the tool round limit failed: %s", llm.redact(repr(e)))
        if not answered:
            await self._say_fixed(turn_id, LIMIT_FALLBACK, reply, spoken_parts)

    @staticmethod
    def _space(reply, spoken_parts: list[str]) -> None:
        """Keep the next words apart from what was already said."""
        if spoken_parts and not spoken_parts[-1].endswith((" ", "\n")):
            spoken_parts.append(" ")
            if reply:
                reply.feed(" ")

    async def _say_fixed(self, turn_id: str, text: str, reply, spoken_parts: list[str]) -> None:
        """A sentence of Connor's own where the model gave none: shown and spoken like a reply."""
        self._space(reply, spoken_parts)
        spoken_parts.append(text)
        if reply:
            reply.feed(text)
        await self.hub.emit("chat.delta", {"turn_id": turn_id, "text": text})

    async def _close_rows(self, turn_id: str, calls: list, summary: str) -> None:
        """Calls that will never run: close the rows the stream opened for them."""
        for b in calls:
            await self.hub.emit("chat.tool", {"turn_id": turn_id, "tool_id": b.id, "name": b.name,
                                              "input": dict(b.input or {}), "status": "error", "summary": summary})

    async def _stream_once(self, client, model, s, system, tools, messages, turn_id, reply, spoken_parts, smart=False,
                           trace=None, extra: dict | None = None):
        t0 = time.perf_counter()
        self._last_first_token_ms = None
        kwargs = {}
        # by the route taken, not the model name: the fast and smart models can be the same one
        effort = llm.effort_for(model, s.llm.smart_effort if smart else s.llm.fast_effort)
        if effort and llm.provider_id(model) not in self._effort_failed:
            kwargs["output_config"] = {"effort": effort}
        kwargs.update(llm.request_extras(model, self._defers(s, model)))
        kwargs.update(extra or {})
        # thinking shares max_tokens with the reply: keep enough headroom at high effort
        max_tokens = max(s.llm.max_tokens, 16000 if effort in ("xhigh", "max") else 0)
        reported = None                                  # what a gateway says the call cost
        if trace is not None:
            trace.begin_response()
        async with client.messages.stream(model=model, max_tokens=max_tokens,
                                          system=llm.strip_cache_control(model, system),
                                          tools=llm.strip_cache_control(model, tools),
                                          messages=llm.strip_cache_control(model, messages), **kwargs) as stream:
            async for ev in stream:
                if trace is not None:
                    trace.on_event(ev)                   # timestamps the search blocks; never raises
                et = ev.type
                if et == "message_delta":
                    cost = usage_mod.gateway_cost(getattr(ev, "usage", None))
                    reported = cost if cost is not None else reported
                elif et == "text":
                    if self._last_first_token_ms is None:
                        self._last_first_token_ms = round((time.perf_counter() - t0) * 1000)
                    spoken_parts.append(ev.text)
                    await self.hub.emit("chat.delta", {"turn_id": turn_id, "text": ev.text})
                    if reply:
                        reply.feed(ev.text)
                elif et == "content_block_start":
                    block = ev.content_block
                    if block.type in ("server_tool_use", "tool_use"):
                        await self.hub.emit("chat.tool", {"turn_id": turn_id, "tool_id": block.id,
                                                          "name": block.name, "input": {},
                                                          "status": "running", "summary": ""})
            final = await stream.get_final_message()
        usage_mod.record("agent", model, getattr(final, "usage", None), reported)
        return final

    async def _report_server_tools(self, turn_id: str, content, citations: dict[str, str],
                                   tool_notes: list[str], trace=None) -> None:
        for b in content:
            bt = getattr(b, "type", "")
            if bt == "server_tool_use":
                inp = getattr(b, "input", {}) or {}
                summary = inp.get("query") or inp.get("url") or ""
                tool_notes.append(f"{b.name}({summary[:60]})")
                ev = {"turn_id": turn_id, "tool_id": b.id, "name": b.name,
                      "input": inp, "status": "done", "summary": summary}
                found = trace.search_meta(b.id) if trace is not None else None
                if found:
                    ev["search"] = found                 # lands in the tool row's meta (history.record_event)
                await self.hub.emit("chat.tool", ev)
            elif bt == "text":
                for c in getattr(b, "citations", None) or []:
                    url = getattr(c, "url", None)
                    if url and url not in citations:
                        citations[url] = getattr(c, "title", None) or url

    async def _exec_local(self, turn_id: str, tool_uses: list, tool_notes: list[str], trace, withheld: list,
                          loaded: list[str], failures: dict | None = None) -> list[dict]:
        """The tool calls of one response while Connor's own tool search is in play, results in call order.
        Searches run first, one after the other (each loads tools); the other calls run together. A call
        to a deferred tool that was never found still runs, and the tool is loaded for what follows. A
        name no available tool has is an error that points at the search, never a run."""
        known = {t.name for t in registry.available(self.core)}
        results: dict[int, dict] = {}
        for i, b in enumerate(tool_uses):
            if b.name == local_search.NAME:
                results[i] = await self._exec_search(turn_id, b, tool_notes, trace, withheld, loaded, failures)
        rest = [i for i in range(len(tool_uses)) if i not in results]
        done = await asyncio.gather(*(self._exec_tool(turn_id, tool_uses[i], tool_notes, known=known,
                                                      failures=failures) for i in rest))
        results.update(zip(rest, done))
        local_search.directly_called([b.name for b in tool_uses if b.name in known], {t.name for t in withheld},
                                     loaded, set(trace.called))
        return [results[i] for i in range(len(tool_uses))]

    async def _exec_search(self, turn_id: str, block, tool_notes: list[str], trace, withheld: list,
                           loaded: list[str], failures: dict | None = None) -> dict:
        """One call of the tool_search tool: the search runs here, on this PC. Its row and timings are
        recorded like a server search's (toolsearch.py)."""
        args = dict(block.input or {})
        query = args.get("query") if isinstance(args.get("query"), str) else ""
        await self.hub.emit("chat.tool", {"turn_id": turn_id, "tool_id": block.id, "name": block.name,
                                          "input": args, "status": "running", "summary": ""})
        trace.local_begin(block.id, args)
        found = local_search.search(withheld, args, loaded, set(trace.called))
        trace.local_end(block.id, found.names, found.ms, found.error)
        ev = {"turn_id": turn_id, "tool_id": block.id, "name": block.name, "input": args,
              "status": "error" if found.error else "done", "summary": query, "ms": found.ms}
        meta = trace.search_meta(block.id)
        if meta:
            ev["search"] = meta                      # lands in the tool row's meta (history.record_event)
        await self.hub.emit("chat.tool", ev)
        log.info("tool %s (%d ms)%s: %s -> %d found", block.name, found.ms, " ERROR" if found.error else "",
                 query[:100], len(found.names))
        tool_notes.append(f"{block.name}({query[:60]})")
        out = {"type": "tool_result", "tool_use_id": block.id, "content": [{"type": "text", "text": found.text}]}
        if found.error:
            out["is_error"] = True
            self._count_failure(block.name, args, out, failures)
        return out

    async def _exec_tool(self, turn_id: str, block, tool_notes: list[str], known: set[str] | None = None,
                         failures: dict | None = None) -> dict:
        """known: the names of the tools on offer, when a call outside them must not run (local tool search).
        failures: this turn's failed calls, counted for the stuck guard (STUCK_NOTE)."""
        args = dict(block.input or {})
        await self.hub.emit("chat.tool", {"turn_id": turn_id, "tool_id": block.id, "name": block.name,
                                          "input": args, "status": "running", "summary": ""})
        t0 = time.perf_counter()
        if known is not None and block.name not in known:
            res = ToolResult.error(f"There is no tool called {block.name}. Call {local_search.NAME} with a few "
                                   "keywords to find the right one.")
        else:
            res = await registry.call(self.core, block.name, args, turn_id=turn_id)
        ms = round((time.perf_counter() - t0) * 1000)
        await self.hub.emit("chat.tool", {"turn_id": turn_id, "tool_id": block.id, "name": block.name,
                                          "input": args, "status": "error" if res.is_error else "done",
                                          "summary": res.summary(600), "ms": ms})
        log.info("tool %s (%d ms)%s: %s", block.name, ms, " ERROR" if res.is_error else "", res.summary(100))
        tool_notes.append(f"{block.name} -> {'ERROR ' if res.is_error else ''}{res.summary(80)}")
        out = {"type": "tool_result", "tool_use_id": block.id, "content": res.blocks or
               [{"type": "text", "text": "(no output)"}]}
        if res.is_error:
            out["is_error"] = True
        if res.is_error or res.failed:
            self._count_failure(block.name, args, out, failures)
        return out

    @staticmethod
    def _count_failure(name: str, args: dict, out: dict, failures: dict | None) -> None:
        """The stuck guard: count this failed result, and add STUCK_NOTE to it once it keeps coming back.
        A PowerShell call's `reason` is a line for the user, worded anew each time: it doesn't make a new call."""
        if failures is None:
            return
        if name == "run_powershell":
            args = {k: v for k, v in args.items() if k != "reason"}
        key = (name, json.dumps(args, sort_keys=True, default=str),
               json.dumps(out["content"], sort_keys=True, default=str))
        n = failures[key] = failures.get(key, 0) + 1
        if n >= SAME_ERROR_LIMIT:
            log.info("tool %s: the same error %d times this turn", name, n)
            out["content"] = [*out["content"], {"type": "text", "text": STUCK_NOTE.format(n=n)}]

    async def _fail(self, turn_id: str, message: str, reply, detail: str = "") -> None:
        detail = llm.redact(detail)          # goes to the log and to the chat as it stands
        log.warning("turn %s failed: %s %s", turn_id, message, detail)
        await self.hub.emit("chat.error", {"turn_id": turn_id, "error": message, "detail": detail})
        await self.hub.set_state(thinking=False)
        # Errors are shown on screen, not read aloud: just a short error sound.
        voice = self.core.services.get("voice")
        if reply is not None:
            await reply.close()
        if voice is not None and hasattr(voice, "play_earcon"):
            try:
                voice.play_earcon("error")
            except Exception:
                log.debug("error earcon failed", exc_info=True)

    def _commit(self, user_msg: dict, assistant_text: str, tool_notes: list[str], turn_id: str | None = None,
                user_id: int | None = None) -> chats_mod.Turn:
        """Store a compact version of the turn: user message (images replaced by
        placeholders) + the assistant's final text with a one-line note of tools used.
        Keeps follow-up context cheap and avoids dangling tool_use/tool_result pairs.
        turn_id and user_id say which chat_log rows it came from (deleting one drops the turn)."""
        text = assistant_text.strip() or "(no spoken reply)"
        if tool_notes:
            notes = tool_notes
            left_out = len(notes) - HISTORY_NOTES_FIRST - HISTORY_NOTES_LAST
            if left_out > 0:
                notes = notes[:HISTORY_NOTES_FIRST] + [f"{left_out} more"] + notes[-HISTORY_NOTES_LAST:]
            text += "\n[tools used: " + "; ".join(notes) + "]"
        stored = _sanitize_for_history(user_msg)
        # When it was said: without it a time Connor gave earlier ("it's 3:18") reads as a mistake next to
        # the current time in the prompt, and it "corrects" itself. Written once, so the cache holds.
        stored = {**stored, "content": list(stored.get("content") or []) + [{"type": "text", "text": said_at()}]}
        turn = chats_mod.Turn([stored, {"role": "assistant", "content": [{"type": "text", "text": text}]}],
                              turn_id, user_id)
        self.turns.append(turn)
        keep = max(4, self.core.settings.s.llm.max_history_turns * 2)
        if len(self.turns) > keep:
            self.turns = self.turns[-keep:]
        return turn

    async def _log(self, turn_id: str, role: str, text: str, meta: dict) -> int | None:
        return await history.log_row(turn_id, role, text, meta, "general")

    # ------------------------------------------------------------------ commands
    def _register_commands(self) -> None:
        hub = self.hub

        @hub.command("chat.send")
        async def _send(data, client):
            turn_id = await self.submit(data.get("text", ""), data.get("capture_ids") or [],
                                        source=data.get("source", "ui"), speak=data.get("speak", True))
            return {"turn_id": turn_id}

        @hub.command("chat.cancel")
        async def _cancel(data, client):
            await hub.emit("chat.cancelled", {})     # the user's stop, not a barge-in: before the turn ends
            await self.cancel()
            return {"ok": True}

        self.chats.register()       # chat.new, chat.continue, chat.delete, chat.undo, chats.list, chats.delete
        self.memreview.register()   # memory.auto

        @hub.command("chat.clear")
        async def _clear(data, client):
            """Drops what the model remembers only; the chat and its log stay (chat.new archives it)."""
            await self.cancel(silent=True)
            self.turns.clear()
            self._carried.clear()
            llm.new_conversation()
            await hub.emit("chat.cleared", {})
            return {"ok": True}

        @hub.command("history.get")
        async def _history(data, client):
            limit = int(data.get("limit", 100))
            if data.get("conversation"):
                before = data.get("before")
                chat_id = data.get("chat_id")        # an archived chat, read-only (conversation "general")
                return await history.history(self.core, str(data["conversation"]), limit,
                                             float(before) if before else None,
                                             int(chat_id) if chat_id is not None else None)
            # legacy shape (Memory tab): the user's own turns of the current chat, raw rows
            chats_mod.ensure()
            cond, cargs = chats_mod.chat_cond()
            rows = await db.query("SELECT turn_id, role, text, meta, ts FROM chat_log "
                                  f"WHERE role IN ('user','assistant') AND {cond} ORDER BY id DESC LIMIT ?",
                                  (*cargs, limit))
            for r in rows:
                try:
                    r["meta"] = json.loads(r["meta"] or "{}")
                except ValueError:
                    r["meta"] = {}
            return {"turns": list(reversed(rows))}

        @hub.command("history.conversations")
        async def _conversations(data, client):
            return {"conversations": await history.conversations(self.core)}

        @hub.command("capture.list")
        def _captures(data, client):
            return {"captures": [c.to_dict(self.core) for c in capture_store.list(int(data.get("limit", 30)))]}


def create(core) -> AgentService:
    return AgentService(core)
