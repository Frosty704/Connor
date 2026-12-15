"""Speech to the VRChat chatbox: the user's own words, on their own bind, with Connor left out.

    bind -> mic -> Silero + Segmenter -> recognizer -> translator (optional) -> chatbox queue

Nothing here touches the agent: no turn, no history, no stt.* event, no speech output. An LLM runs
only when the Claude translator is chosen.

Every mode shares one capture, a ContinuousListener with the same callbacks:

    hold, toggle   one message per press: no endpoint, the release closes the segment
    continuous     each pause sends a message, until pressed again or IDLE_OFF_S of quiet
    voice          always open, on a local engine only; only what follows the wake word gets through,
                   and voice/gated.py keeps everything else away from this file

A streaming engine (Azure, the browser) opens when the VAD hears speech, so silence is never sent.
Parakeet, on the CPU or the GPU, is English only: for any other language, or while it isn't installed,
Whisper hears instead, and the status line says so. The GPU engine falls to the CPU one first.

Sharing the mic with Connor:

* While Connor listens for a request (hub.state "listening"), this capture hears silence: speech goes
  to one of them, never both. It carries on after that.
* While this capture is open, the mic is reserved: Connor's voice activation and barge-in monitor hear
  silence, so speech for the chatbox can't start a turn or cut Connor off. The talk key still works.
* Connor speaking doesn't stop a capture, and a capture doesn't stop Connor. Text that matches what
  Connor just said is dropped. In continuous and voice modes a line that starts over it is dropped too.

Threads: the loop owns the session. The VAD thread cuts lines. One worker thread recognizes and
translates them in order and owns the loaded models, so stopping is a queue item, not a cancelled task.
"""
from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Callable

from ...config import LOCAL_ENGINES
from ...translate import TranslatorError, languages
from ...translate.base import clean_output, is_filler, output_ok
from ...voice.continuous import ContinuousListener, ListenerCallbacks, UtteranceInfo
from ...voice.gated import GatedSpeech
from ...voice.local_stt import open_stt, whisper_code
from ...voice import tuning
from ...voice.stt_parakeet import is_english
from ...voice.vad import SileroStream, is_echo_text
from ...voice.wake_gate import WakeMatcher
from .chatbox import translation_tag
from .settings import TRANSLATORS

log = logging.getLogger(__name__)

OWNER = "vrchat.speech"             # voice.reserve_mic
HOTKEY = "vrchat.speech"            # ModuleContext.on_hotkey("speech", ...)
PRESS_MODES = ("hold", "toggle")
PRESS_ENDPOINT_MS = 3_600_000.0     # one message per press: the key ends it, not a pause
PRESS_LIMIT_S = 300.0               # a stuck key or a forgotten toggle: the mic doesn't stay open
START_TIMEOUT = {"azure": 8.0, "azure_translate": 8.0, "webspeech": 30.0}    # the browser may have to launch
IDLE_OFF_S = 120.0                   # a continuous session stops listening after this long without speech
IDLE_RELEASE_S = 300.0              # Whisper and the translator stay loaded this long after the last line
POLL_S = 5.0
JOIN_S = 3.0
ECHO_WINDOW_S = 10.0
SAME_LANGUAGE = "Source and target are the same language, so there is nothing to translate."
AZURE_ALWAYS_ON = ("Voice activated runs on this PC: Azure would bill every second. "
                   "Use a local model or Whisper + Claude to translate, or another listening mode.")
FAILED_CHECK = "That line wasn't sent: the translation didn't look right."
ENGLISH_ONLY = "Parakeet hears English only, so Whisper is used for this language."
NOT_AVAILABLE = "Parakeet isn't available, so Whisper is used."
GPU_NOT_AVAILABLE = "Parakeet GPU isn't available, so another local engine hears instead."
PARAKEET = ("parakeet", "parakeet_gpu")


class Unready(RuntimeError):
    """A recognizer or translator can't run. The message is written for the user."""


# ------------------------------------------------------------------ what a session will do
@dataclass(frozen=True)
class Plan:
    mode: str
    recognizer: str             # "whisper" | "parakeet" | "parakeet_gpu" | "azure" | "webspeech" | "azure_translate"
    language: str               # short code ("en")
    locale: str                 # recognition locale ("en-US")
    translator: str = ""        # "gemma" | "translategemma" | "llm" | ""
    target: str = ""            # translation target ("ja", "zh-Hans")
    tag: str = ""               # "[EN->JP]"; empty without translation
    pause_ms: int = 700
    idle_off_s: float = IDLE_OFF_S
    wake_word: str = ""

    @property
    def stream(self) -> bool:
        return self.recognizer not in LOCAL_ENGINES

    @property
    def press(self) -> bool:
        return self.mode in PRESS_MODES

    @property
    def voice(self) -> bool:
        return self.mode == "voice"


def local_engine(c, language: str) -> str:
    """The on-this-PC engine for this language. Parakeet is the choice only for English."""
    return c.speech_engine if c.speech_engine in PARAKEET and is_english(language) else "whisper"


def make_plan(c, pause_ms: int = 700) -> tuple[Plan | None, str]:
    """Settings -> what to run, or why they can't work as set. Pure. pause_ms: the quiet that ends a
    message, the Voice tab's Silence to end (stt.endpoint_silence_ms)."""
    src = languages.resolve(c.speech_language)
    if src is None:
        return None, "Choose the language you speak."
    common = dict(mode=c.speech_mode, language=src.code, locale=src.locale, pause_ms=int(pause_ms),
                  wake_word=c.speech_wake_word.strip() if c.speech_mode == "voice" else "")
    local = local_engine(c, src.code)
    if not c.translate_enabled:
        stays = c.speech_mode != "voice" and c.speech_engine not in LOCAL_ENGINES
        return Plan(recognizer=c.speech_engine if stays else local, **common), ""
    tgt = languages.resolve(c.translate_to)
    if tgt is None:
        return None, "Choose the language to translate to."
    if tgt.code == src.code:
        return None, SAME_LANGUAGE
    tag = translation_tag(src.code, tgt.code)
    if c.translate_engine == "azure":
        if c.speech_mode == "voice":
            return None, AZURE_ALWAYS_ON
        return Plan(recognizer="azure_translate", target=tgt.target, tag=tag, **common), ""
    return Plan(recognizer=local, translator=TRANSLATORS[c.translate_engine], target=tgt.target, tag=tag, **common), ""


# ------------------------------------------------------------------ the session and its work items
@dataclass
class _Session:
    plan: Plan
    gated: GatedSpeech | None = None
    listener: ContinuousListener | None = None
    live: tuple | None = None           # (stream session, start future) of the open segment
    inside: bool = False                # voice: the open segment began after the gate opened
    echo_risk: bool = False             # the open segment began while Connor was talking
    hearing: bool = False
    opened: bool = False                # voice: the gate is open, so the chatbox may show it
    lines: int = 0
    timer: Any = None


@dataclass
class _Prepare:
    session: _Session


@dataclass
class _Line:
    session: _Session
    audio: Any
    speech_s: float
    live: tuple | None
    inside: bool
    check_echo: bool
    counted: bool                       # shows in the typing bubble and the status line


class ChatboxSpeech:
    def __init__(self, core, send: Callable[[str, str], None], set_typing: Callable[[bool], None],
                 *, mic_factory: Callable | None = None, make_stt: Callable = open_stt,
                 vad_factory: Callable = SileroStream) -> None:
        self.core = core
        self.hub = core.hub
        self._send = send                 # (text, tag)
        self._set_typing = set_typing
        self._mic_factory = mic_factory
        self._make_stt = make_stt
        self._vad_factory = vad_factory
        self._session: _Session | None = None
        self._want = False
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopping = False
        self._pending = 0                 # lines between the VAD and the chatbox
        self._paused = False              # Connor is listening
        self.problem = ""                 # the last failure, until something works
        self.note = ""
        self.lines_sent = 0
        self._shown: dict | None = None
        self._seen: tuple | None = None   # the settings (and Silence to end) last acted on
        self._jobs: queue.SimpleQueue = queue.SimpleQueue()
        self._worker: threading.Thread | None = None
        self._stt = None                  # the rest is the worker's
        self._stt_engine = ""             # the plan's recognizer it was opened for
        self._tr = None
        self._tr_engine = ""
        self._used = 0.0

    # ------------------------------------------------------------------ handles
    @property
    def cfg(self):
        return self.core.settings.s.modules.section("vrchat")

    @property
    def voice(self):
        return self.core.services.get("voice")

    def _call(self, fn, *args) -> None:
        """Run on the loop, from any thread. A loop that's gone means Connor is closing."""
        try:
            if self._loop is not None:
                self._loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:
            pass

    def _spawn(self, coro) -> None:
        t = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def _earcon(self, kind: str) -> None:
        voice = self.voice
        if voice is not None:
            voice.play_earcon(kind)               # the general Sounds switch decides

    def _fail(self, text: str) -> None:
        """Say why, on screen and with a sound. Never in the chatbox, never out loud."""
        self.problem, self.note = text, ""
        self._earcon("chatbox_fail")
        self._spawn(self.hub.notify("VRChat chatbox", text, level="warn", silent=True))
        self._sync()

    def send_failed(self) -> None:
        self._fail("The chatbox message couldn't be sent.")

    # ------------------------------------------------------------------ readiness and status
    def _connor_listening(self) -> bool:
        return bool(self.hub.state.get("listening"))

    def _wake_problem(self, plan: Plan) -> str:
        if not WakeMatcher(plan.wake_word).valid:
            return "Voice activated needs a wake word in Latin letters."
        voice = self.voice
        wake = getattr(voice, "wake", None)
        if wake is not None:
            theirs = wake.wake_word()
            if WakeMatcher(plan.wake_word).find(theirs) or WakeMatcher(theirs).find(plan.wake_word):
                return "The chatbox wake word can't be the one Connor listens for."
        return ""

    def _open_local(self, plan: Plan):
        return self._make_stt(self.core, engine=plan.recognizer, language=plan.language)

    def _engine_note(self, plan: Plan | None) -> str:
        """Parakeet was chosen, and this is why it isn't what's listening."""
        if plan is None or plan.recognizer == "azure_translate" or self.cfg.speech_engine not in PARAKEET:
            return ""
        if plan.recognizer not in PARAKEET:
            return ENGLISH_ONLY
        voice = self.voice
        if voice is None:
            return ""
        if plan.recognizer == "parakeet_gpu":
            return "" if voice.parakeet_gpu_ready()[0] else GPU_NOT_AVAILABLE
        return "" if voice.parakeet_ready()[0] else NOT_AVAILABLE

    def _readiness(self, plan: Plan) -> str:
        """Why this plan can't run now, from cheap checks. Holds nothing."""
        voice = self.voice
        if voice is None:
            return "Speech recognition isn't running."
        if plan.stream:
            ok, why = voice.stream_ready("azure" if plan.recognizer == "azure_translate" else plan.recognizer)
        else:
            ok, why = self._open_local(plan).ready()
        if not ok:
            return why
        if plan.translator:
            svc = self.core.services.get("translate")
            if svc is None:
                return "Translation isn't available."
            ok, why = svc.ready(plan.translator)
            if not ok:
                return why
            can = svc.supports(plan.translator, plan.language, plan.target)
            if not can:
                return can.reason
        return self._wake_problem(plan) if plan.voice else ""

    def _pause_ms(self) -> int:
        return int(self.core.settings.s.stt.endpoint_silence_ms)

    def _plan(self) -> tuple[Plan | None, str]:
        return make_plan(self.cfg, self._pause_ms())

    def check(self) -> str:
        """Why it can't run as set up. "" = it can."""
        c = self.cfg
        if not c.speech_enabled:
            return ""
        voice = self.voice
        keys = voice.hotkey_problem(HOTKEY) if voice is not None else ""
        plan, why = make_plan(c, self._pause_ms())
        return why or self._readiness(plan) or keys

    @property
    def status(self) -> dict:
        c = self.cfg
        plan, _ = make_plan(c, self._pause_ms())
        s = self._session
        if not c.speech_enabled:
            state = "off"
        elif s is None:
            state = "ready"
        elif self._paused:
            state = "paused"
        elif s.gated is not None and not s.opened:
            state = "waiting"
        else:
            state = "listening"
        return {"enabled": c.speech_enabled, "state": state, "mode": c.speech_mode,
                "recognizer": plan.recognizer if plan else "", "tag": plan.tag if plan else "",
                "pending": self._pending, "sent": self.lines_sent, "note": self.note or self._engine_note(plan),
                "problem": self.problem or self.check()}

    def _typing_now(self) -> bool:
        s = self._session
        if self._pending > 0:
            return True
        if s is None or self._paused:
            return False
        return s.opened if s.gated is not None else (s.plan.press or s.hearing)

    def _sync(self) -> None:
        """Typing bubble and `vrchat.speech`, when something changed. Loop thread."""
        self._set_typing(self._typing_now())
        now = self.status
        if now != self._shown:
            self._shown = now
            self.hub.emit_threadsafe("vrchat.speech", now)

    def on_state(self) -> None:
        paused = self._session is not None and self._connor_listening()
        if paused != self._paused:
            self._paused = paused
            self._sync()

    # ------------------------------------------------------------------ the bind
    def pressed(self, down: bool) -> None:
        """The hotkey or the VR action. Loop thread."""
        c = self.cfg
        if not c.speech_enabled or self._stopping:
            return
        self._loop = asyncio.get_running_loop()
        if c.speech_mode == "voice":
            if down:
                self._press_in_voice_mode()
            return
        if c.speech_mode == "hold":
            self._want = down
        elif down:
            self._want = not self._want
        else:
            return
        self._spawn(self._apply())

    def _press_in_voice_mode(self) -> None:
        s = self._session
        if s is None or s.gated is None:
            self._fail(self.check() or "Voice activated isn't listening.")
            return
        s.gated.arm()
        self._gate_opened(s)

    def settings_changed(self) -> None:
        """A session made for other settings ends, and voice mode follows the switch."""
        c = self.cfg
        dump = (c.model_dump(), self._pause_ms())      # the pause lives in the Voice tab, not in these settings
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:              # no loop: nothing can be running yet
            return
        if self._stopping or dump == self._seen:
            return
        self._seen = dump
        self.problem = ""
        if c.speech_enabled:
            self._spawn(asyncio.to_thread(self._warm))
        if not c.speech_enabled:
            self._want = False
        elif c.speech_mode == "voice":
            self._want = True
        elif self._session is not None and self._session.plan.voice:
            self._want = False
        self._spawn(self._apply())
        self._sync()

    async def _apply(self) -> None:
        async with self._lock:
            if self._stopping:
                return
            s = self._session
            if s is not None and (not self._want or self._plan()[0] != s.plan):
                await self._close(flush=True)
            if self._want and self._session is None:
                await self._open()
            self._sync()

    # ------------------------------------------------------------------ open and close
    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        c = self.cfg
        if c.speech_enabled:
            self._spawn(asyncio.to_thread(self._warm))
            if c.speech_mode == "voice":
                self._want = True
                self._spawn(self._apply())

    def _warm(self) -> None:
        """Load Silero ahead, so the first press doesn't wait for it with the mic closed."""
        try:
            self._vad_factory()
        except Exception as e:  # noqa: BLE001 - the press that needs it reports the failure
            log.info("voice detection warm-up failed: %s", type(e).__name__)

    async def _open(self) -> None:
        plan, why = self._plan()
        why = why or self._readiness(plan)
        if why:
            self._want = False
            self._fail(why)
            return
        self._loop = asyncio.get_running_loop()
        self.problem, self.note = "", ""
        s = _Session(plan)
        voice = self.voice
        if plan.voice:
            s.gated = GatedSpeech(plan.wake_word, tuning.WAKE_FOLLOW_S)
        else:
            self._earcon("chatbox_start")
            voice.reserve_mic(OWNER)
        lst = None
        try:
            lst = await asyncio.to_thread(self._make_listener, s)
            await asyncio.to_thread(lst.start)
        except Exception as e:  # noqa: BLE001 - a dead device or a driver error: shown to the user
            log.warning("chatbox capture failed to start: %s", type(e).__name__)
            voice.release_mic(OWNER)
            if lst is not None:
                await asyncio.to_thread(lst.stop)
            self._want = False
            self._fail("The microphone couldn't be opened.")
            return
        s.listener = lst
        self._session = s
        self._paused = self._connor_listening()
        self._put(_Prepare(s))
        if plan.press:
            s.timer = self._loop.call_later(PRESS_LIMIT_S, self._limit, s)

    def _limit(self, s: _Session) -> None:
        if self._session is s:
            self._want = False
            self._spawn(self._apply())

    def _idle(self, s: _Session) -> None:
        if self._session is s:
            self.note = "Stopped: nothing heard for a while."
            self._want = False
            self._spawn(self._apply())

    async def _close(self, flush: bool) -> None:
        s, self._session = self._session, None
        if s is None:
            return
        self._paused = False
        if s.timer is not None:
            s.timer.cancel()
        await asyncio.to_thread(s.listener.stop, flush)
        self._abort_live(s)
        voice = self.voice
        if voice is not None:
            voice.release_mic(OWNER)
        if not s.plan.voice or s.opened:
            self._earcon("chatbox_stop")
        if s.plan.press and not s.lines and flush:
            self.note = "Nothing heard."

    def _abort_live(self, s: _Session) -> None:
        live, s.live = s.live, None
        if live is not None:
            self._abort_stream(live[0], s.plan)

    def _abort_stream(self, stream, plan: Plan) -> None:
        try:
            stream.abort()
        except Exception:  # noqa: BLE001 - already gone
            pass
        self._count_stream(stream, plan)

    def _count_stream(self, stream, plan: Plan) -> None:
        voice = self.voice
        if voice is not None and plan.recognizer != "webspeech":
            voice.record_stream_seconds(getattr(stream, "seconds_pushed", 0.0), "chatbox")

    async def stop(self) -> None:
        """Runs to the end: the caller shields it, and the worker lets go of the models itself."""
        self._stopping = True
        self._want = False
        async with self._lock:
            await self._close(flush=False)
        w = self._worker
        if w is not None:
            self._jobs.put(None)
            await asyncio.to_thread(w.join, JOIN_S)
        self._set_typing(False)

    # ------------------------------------------------------------------ capture (VAD thread)
    def _make_listener(self, s: _Session) -> ContinuousListener:
        plan = s.plan
        voice = self.voice
        listening = SimpleNamespace(barge_in=False, barge_in_sensitivity=0.5,
                                    endpoint_silence_ms=PRESS_ENDPOINT_MS if plan.press else plan.pause_ms)

        def seg_start(preroll, overlapped: bool) -> None:
            s.inside = s.gated.segment_started() if s.gated is not None else False
            s.echo_risk = bool(voice.is_speaking)
            if plan.stream and not overlapped:
                s.live = self._open_stream(plan, preroll)

        def seg_audio(w) -> None:
            if s.live is not None:
                s.live[0].push(w)

        def utterance(info: UtteranceInfo) -> None:
            live, s.live = s.live, None
            s.lines += 1
            counted = s.gated is None or s.inside
            self._put(_Line(s, info.segment.audio, info.segment.speech_ms / 1000, live, s.inside,
                            info.check_echo or s.echo_risk, counted))
            if counted:
                self._call(self._counted, 1)

        def discard(reason: str) -> None:
            self._abort_live(s)
            if s.gated is not None and s.inside:
                s.gated.segment_dropped()

        def hearing(h: bool) -> None:
            if s.gated is None:             # before the wake word not even this leaves the listener
                s.hearing = h
                self._call(self._sync)

        def error(msg: str) -> None:
            log.warning("chatbox capture failed")
            self._call(self._failed, s, "Listening stopped: the audio capture failed.")

        cbs = ListenerCallbacks(on_segment_start=seg_start, on_segment_audio=seg_audio, on_utterance=utterance,
                                on_discard=discard, on_hearing=hearing, on_error=error,
                                on_idle=lambda: self._call(self._idle, s))
        # an explicit press means it: there only the transcript check guards against Connor's voice
        speaking = (lambda: False) if plan.press else (lambda: voice.player.busy)
        level = (lambda lookback: 0.0) if plan.press else voice.player.output_level
        return ContinuousListener(listening, cbs, tts_speaking=speaking, output_level=level,
                                  vad_factory=self._vad_factory, one_shot=False,
                                  idle_off_s=plan.idle_off_s if plan.mode == "continuous" else 0.0,
                                  deaf=self._connor_listening,
                                  mic_factory=self._mic_factory or voice.open_mic)

    def _open_stream(self, plan: Plan, first) -> tuple:
        voice = self.voice
        stream = (voice.open_translation_stream(plan.locale, plan.target) if plan.recognizer == "azure_translate"
                  else voice.open_stream(plan.recognizer, plan.locale))
        stream.push(first)
        started: Future = Future()

        def go() -> None:
            try:
                stream.start()
                started.set_result(None)
            except BaseException as e:  # noqa: BLE001 - handed to whoever finishes the stream
                started.set_exception(e)
        threading.Thread(target=go, name="connor-chatbox-stream", daemon=True).start()
        return stream, started

    def _counted(self, n: int) -> None:
        self._pending = max(0, self._pending + n)
        self._sync()

    def _failed(self, s: _Session, text: str) -> None:
        """This session can't go on."""
        if self._session is s:
            self._want = False
            self._spawn(self._apply())
        self._fail(text)

    # ------------------------------------------------------------------ the wake gate (voice mode)
    def _gate_opened(self, s: _Session) -> None:
        if self._session is not s:
            return
        if not s.opened:
            s.opened = True
            self._earcon("chatbox_start")
            self.voice.reserve_mic(OWNER)
        self._expiry(s)
        self._sync()

    def _expiry(self, s: _Session) -> None:
        if s.timer is not None:
            s.timer.cancel()
        s.timer = self._loop.call_later(s.gated.gate.follow_s + 0.2, self._check_expiry, s)

    def _check_expiry(self, s: _Session) -> None:
        if self._session is not s:
            return
        if s.gated.expired():
            self._gate_closed(s)
        elif s.gated.armed:
            self._expiry(s)

    def _gate_closed(self, s: _Session) -> None:
        """The request is done, or the window ran out."""
        if s.timer is not None:
            s.timer.cancel()
            s.timer = None
        s.opened = False
        voice = self.voice
        if voice is not None:
            voice.release_mic(OWNER)
        self._earcon("chatbox_stop")
        self._sync()

    # ------------------------------------------------------------------ the worker (its own thread)
    def _put(self, job) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._work, name="connor-chatbox", daemon=True)
            self._worker.start()
        self._jobs.put(job)

    def _work(self) -> None:
        try:
            while True:
                try:
                    job = self._jobs.get(timeout=POLL_S)
                except queue.Empty:
                    self._release_idle()
                    continue
                if job is None:
                    return
                if isinstance(job, _Prepare):
                    self._prepare(job)
                else:
                    self._take(job)
        finally:
            self._release()

    def _release_idle(self) -> None:
        if self._session is None and self._used and time.monotonic() - self._used > IDLE_RELEASE_S:
            self._release()

    def _release(self) -> None:
        stt, self._stt = self._stt, None
        tr, self._tr = self._tr, None
        self._stt_engine, self._tr_engine, self._used = "", "", 0.0
        for part in (tr, stt):
            try:
                if part is not None:
                    part.close()
            except Exception:  # noqa: BLE001 - closing anyway
                log.exception("releasing %s", getattr(part, "id", "a model"))

    def _ensure(self, plan: Plan) -> None:
        """The local recognizer and the translator this plan needs. Blocking: a first load takes seconds."""
        self._used = time.monotonic()
        if self._stt is not None and not plan.stream and self._stt_engine != plan.recognizer:
            stt, self._stt, self._stt_engine = self._stt, None, ""       # the last session used the other engine
            stt.close()
        if not plan.stream and self._stt is None:
            stt = self._open_local(plan)
            ok, why = stt.ready()
            if not ok:
                raise Unready(why)
            try:
                stt.load()
            except Exception:
                stt.close()
                raise
            self._stt, self._stt_engine = stt, plan.recognizer
        if self._tr_engine != plan.translator and self._tr is not None:
            tr, self._tr, self._tr_engine = self._tr, None, ""
            tr.close()
        if plan.translator and self._tr is None:
            svc = self.core.services.get("translate")
            if svc is None:
                raise Unready("Translation isn't available.")
            tr = svc.lease(plan.translator)
            ok, why = tr.ready()
            if not ok:
                raise Unready(why)
            try:
                tr.load()
            except Exception:
                tr.close()
                raise
            self._tr, self._tr_engine = tr, plan.translator

    @staticmethod
    def _message(e: Exception) -> str:
        if isinstance(e, (Unready, TranslatorError)):
            return str(e)
        return "Speech recognition failed."

    def _prepare(self, job: _Prepare) -> None:
        try:
            self._ensure(job.session.plan)
        except Exception as e:  # noqa: BLE001 - shown to the user
            log.warning("chatbox speech could not load: %s", type(e).__name__)
            self._call(self._failed, job.session, self._message(e))

    def _take(self, job: _Line) -> None:
        try:
            if self._stopping:
                if job.live is not None:
                    self._abort_stream(job.live[0], job.session.plan)
                return
            self._ensure(job.session.plan)
            self._line(job)
        except Exception as e:  # noqa: BLE001 - one bad line must not end the worker
            log.warning("a chatbox line failed: %s", type(e).__name__)
            self._call(self._fail, self._message(e))
        finally:
            if job.counted:
                self._call(self._counted, -1)

    def _hear(self, job: _Line) -> tuple[str, str]:
        """-> (what was said, its translation when the recognizer also translates)."""
        plan = job.session.plan
        if plan.stream:
            return self._finish_stream(job)
        code = whisper_code(plan.locale)
        gated = job.session.gated
        if gated is None:
            return self._stt.transcribe(job.audio, language=code, speech_s=job.speech_s).text, ""
        out = gated.hear(self._stt, job.audio, language=code, speech_s=job.speech_s, inside=job.inside)
        if out is None:
            return "", ""
        if out.kind == "wake":
            self._call(self._gate_opened, job.session)
            return "", ""
        return out.text, ""

    def _finish_stream(self, job: _Line) -> tuple[str, str]:
        plan = job.session.plan
        # started over Connor's voice, so it wasn't streamed live: the cut audio goes in one piece
        stream, started = job.live or self._open_stream(plan, job.audio)
        try:
            started.result(START_TIMEOUT[plan.recognizer])
            text = stream.finish()
        except Exception as e:
            stream.abort()
            raise Unready(getattr(stream, "error", None) or "The speech service didn't answer.") from e
        finally:
            self._count_stream(stream, plan)
        error = getattr(stream, "error", None)
        if error and (plan.recognizer != "webspeech" or not text.strip()):
            raise Unready(error)
        return text, getattr(stream, "translation", "")

    def _line(self, job: _Line) -> None:
        s = job.session
        plan = s.plan
        text, translated = self._hear(job)
        text = (text or "").strip()
        if s.gated is not None and text:
            self._call(self._gate_closed, s)
        if not text or is_filler(text, plan.language):
            return
        voice = self.voice
        if job.check_echo and is_echo_text(text, voice.speech.recent_spoken(ECHO_WINDOW_S)):
            log.info("chatbox: dropped an echo of Connor's own speech")
            return
        if plan.translator:
            t = self._tr.translate(voice.post_correct(text), plan.language, plan.target)
            if t.dropped == "failed_check":
                raise Unready(FAILED_CHECK)
            line = t.text
        elif plan.recognizer == "azure_translate":
            line = clean_output(translated)
            if not output_ok(text, line, plan.target):
                raise Unready(FAILED_CHECK)
        else:
            line = voice.post_correct(text)
        if line:
            self._call(self._deliver, line, plan.tag)

    def _deliver(self, text: str, tag: str) -> None:
        self.problem = ""
        self.lines_sent += 1
        self._send(text, tag)
        self._sync()


__all__ = ["ChatboxSpeech", "HOTKEY", "OWNER", "Plan", "make_plan"]
