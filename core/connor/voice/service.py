"""Voice service: push-to-talk STT, streaming TTS, earcons, global hotkeys.

In-process API (docs/protocol.md → `voice`):
    voice.on_utterance(cb)            cb: async (text, meta) -> None
    reply = voice.open_reply(turn_id) reply.feed(delta); await reply.close()
    await voice.say(text)
    await voice.stop_speaking()
    voice.ptt_start() / voice.ptt_stop()   (thread-safe)
    voice.is_speaking
"""
from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import re
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

import numpy as np

from ..personas import effective_tts
from . import azure_common, gptsovits_install, kokoro_install, parakeet_install, tuning
from . import listen as _listen  # noqa: F401 - registers the listen.* hub commands
from . import voicepack
from . import pocket_install
from .audio import MicCapture, endpoint_signature, list_devices, reinit_portaudio
from .continuous import AUDIBLE_RMS, ContinuousListener, ListenerCallbacks, UtteranceInfo
from .earcons import RATE as EARCON_RATE, earcon
from .hotkeys import HotkeyManager, normalize_combo
from .live_preview import LivePreview
from .parakeet_gpu import NOTICES as PARAKEET_GPU_NOTICES, ParakeetGpu
from .player import Player, SoundDeviceBackend
from .speech import Reply, SpeechEngine
from .stt_parakeet import ParakeetEngine, is_english
from .stt_whisper import WhisperEngine
from .thinking import ThinkingSound
from .vocab import APP_WORDS_MAX, PostCorrector, auto_words, collect_words, whisper_hotwords
from .vocab import app_words as _clean_app_words
from .usage import AzureSttUsage
from .vad import WINDOW_MS, is_echo_text, rms
from .wake_mode import WakeMode
from .tts_azure import AzureTTS
from .tts_base import TTSError
from .tts_elevenlabs import ElevenLabsTTS
from .tts_gptsovits import GptSovitsTTS
from .tts_kokoro import KokoroTTS
from .tts_pocket import PocketTTS
from .tts_sapi import SapiTTS

log = logging.getLogger(__name__)

UtteranceCb = Callable[[str, dict], Awaitable[None]]

NO_SPEECH_TIMEOUT_S = tuning.IDLE_OFF_S     # an armed session closes if nobody speaks
MONITOR_CLOSE_DELAY_S = 0.6   # barge-in monitor closes this long after Connor stops speaking
MONITOR_TURN_WINDOW_S = 120.0 # a voice turn's reply may start this long after the utterance
# stt fields that require reopening a running listening session (custom words don't)
LISTENER_STT_FIELDS = {"engine", "input_device", "endpoint_silence_ms", "barge_in",
                       "barge_in_sensitivity", "azure_language"}
STREAM_ENGINES = ("azure", "webspeech")   # push-audio streaming sessions (live partials)
PREVIEW_FIELDS = {"parakeet_gpu_preview"}   # read as it runs: nothing to reload or wake
PARAKEET_NOT_INSTALLED = "Parakeet isn't installed. Install it in Settings > Voice (Speech recognition)."
PARAKEET_NOTICES = ("stt-parakeet-missing", "stt-parakeet-language", "stt-parakeet-fail")
# ... and those that restart voice activation (wake mode)
WAKE_STT_FIELDS = LISTENER_STT_FIELDS | {"wake_word", "wake_prompt_engine", "language",
                                         "profanity", "wake_detector", "wake_cutoff"}

_YES = {"yes", "yeah", "yep", "yup", "sure", "do it", "go ahead", "confirm", "confirmed", "approve",
        "approved", "okay", "ok", "affirmative", "please do", "yes please", "go for it", "send it"}
_NO = {"no", "nope", "nah", "cancel", "dont", "don't", "do not", "stop", "deny", "denied", "negative",
       "abort", "no thanks", "never mind", "nevermind"}


def parse_yes_no(text: str) -> bool | None:
    t = re.sub(r"[^a-z' ]+", " ", text.lower()).strip()
    t = re.sub(r"\s+", " ", t)
    if not t or len(t.split()) > 4:
        return None
    if t in _YES or t.split()[0] in ("yes", "yeah", "yep", "yup"):
        return True
    if t in _NO or t.split()[0] in ("no", "nope", "nah"):
        return False
    return None


@dataclass
class _PttSession:
    engine: str
    mic: MicCapture | None = None
    azure: Any = None
    azure_start: Any = None          # Future of AzureSTTSession.start
    started: float = field(default_factory=time.perf_counter)


class VoiceService:
    name = "voice"

    def __init__(self, core):
        self.core = core
        self.hub = core.hub
        self._utterance_cbs: list[UtteranceCb] = []
        self.whisper: WhisperEngine | None = None
        self._whisper_users: set[str] = set()      # features holding Whisper loaded (ensure_whisper)
        self._whisper_task: asyncio.Task | None = None
        self.parakeet: ParakeetEngine | None = None
        self._parakeet_users: set[str] = set()     # features holding Parakeet loaded (ensure_parakeet)
        self._parakeet_task: asyncio.Task | None = None
        self._parakeet_error = ""                  # it failed: Whisper until the settings change
        self._pk_install_task: asyncio.Task | None = None
        self.pgpu = ParakeetGpu(self)              # Parakeet on the GPU, a separate process
        self.preview = LivePreview(self, self._show_partial)   # its words while you talk, if that's on
        self.player = Player(lambda: SoundDeviceBackend(self.s.tts.output_device), volume=self.s.tts.volume)
        self.azure_tts = AzureTTS()
        self.elevenlabs = ElevenLabsTTS(lambda: self.core.http)
        self.kokoro = KokoroTTS()                  # free, on this PC, installed from the Voice tab
        self.sapi = SapiTTS()                      # the Windows voices: always there
        self._kk_task: asyncio.Task | None = None  # Kokoro's install or removal, one at a time
        self._kk_busy = ""                         # "install" | "remove" | ""
        self.pocket = PocketTTS(on_change=lambda: self._in_loop(self._update_ready))   # free character voices on this PC, in a worker process of its own
        self._pt_task: asyncio.Task | None = None  # Pocket's install or removal, one at a time
        self._pt_busy = ""                         # "install" | "remove" | ""
        self.gsv = GptSovitsTTS(                   # character voices on the NVIDIA GPU, in a separate process
            folder=lambda: self.s.tts.gptsovits_dir, chosen=lambda: self.speech.settings().tts.provider == "gptsovits",
            chosen_voice=lambda: self.speech.settings().tts.gptsovits_voice, in_vr_allowed=lambda: self.s.tts.gptsovits_in_vr,
            vr_connected=self._steamvr_connected, on_change=lambda: self._in_loop(self._gsv_changed))
        self._gsv_task: asyncio.Task | None = None  # its install or removal, one at a time
        self._gsv_busy = ""                         # "install" | "remove" | ""
        self._gsv_dir = self.s.tts.gptsovits_dir   # the install the server was started from
        self._tts_status: dict | None = None       # last tts.status sent
        self.tts_providers = {"azure": self.azure_tts, "elevenlabs": self.elevenlabs,
                              "kokoro": self.kokoro, "sapi": self.sapi, "gptsovits": self.gsv}
        self.tts_providers["pocket"] = self.pocket
        self.speech = SpeechEngine(
            self.tts_providers, self.player,
            settings=lambda: SimpleNamespace(tts=effective_tts(self.s)), notify=self._notify, on_voice=self._on_voice,
            on_speaking=self._on_speaking, on_provider_used=self._on_provider_used, on_sentence=self._on_sentence)
        self.hotkeys = HotkeyManager(self._on_hotkey, self._on_hotkey_recorded)
        self._extra_hotkeys: dict[str, tuple[str, Callable[[bool], None]]] = {}
        self._hotkey_clashes: dict[str, str] = {}   # extra hotkey -> the binding that already has its keys
        self._mic_owners: set[str] = set()          # features whose speech Connor must not hear
        self._ptt: _PttSession | None = None
        self._ptt_lock: asyncio.Lock | None = None
        self._want_listen = False
        self._notified: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._last_fx = 0.0
        self.last_latency_ms: int | None = None
        # continuous (hands-free) listening
        self.listener: ContinuousListener | None = None
        self._listen_kind: str | None = None    # "armed" | "monitor"
        self._monitor_turn_until = 0.0
        self.azure_usage = AzureSttUsage()
        self.mic_factory = None                 # tests: replace the continuous-mode mic
        self._corrector: tuple[tuple[str, ...], PostCorrector] | None = None
        self._app_words: tuple[float, list[str]] = (0.0, [])
        self._last_stt: dict | None = core.settings.s.stt.model_dump()
        self._continuous_want = False
        self._cont_azure = None              # streaming Azure session of the current segment
        self.last_endpoint_ms: int | None = None
        # soft "processing" loop after a voice utterance
        self.thinking = ThinkingSound(
            play=lambda: self._play_fx("thinking", tag="thinking"),
            silence=lambda: self.player.clear_effects("thinking"),
            speech_audio=lambda: self.player.busy,
            speech_pending=lambda: self.speech.speaking,
            thinking=lambda: bool(self.hub.state.get("thinking")))
        self._thinking_task: asyncio.Task | None = None
        # voice activation (talk_mode "wake"): gate + always-on local listener, see wake_mode.py
        self.wake = WakeMode(self)
        self._dev_sig: tuple | None = None      # last seen audio endpoints (hot-plug check)
        self.webspeech = None                   # WebSpeechHost (browser engine), created on first use
        self._ws_install_task: asyncio.Task | None = None
        self._ingest_lock = asyncio.Lock()
        self._register_commands()

    # ================================================================== helpers
    @property
    def s(self):
        return self.core.settings.s

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    def _in_loop(self, fn: Callable[[], Awaitable[Any]]) -> None:
        loop = self.hub.loop
        if loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._spawn(fn())
        else:
            asyncio.run_coroutine_threadsafe(fn(), loop)

    async def _notify(self, title: str, text: str = "", level: str = "warn") -> None:
        await self.hub.notify(title, text, level=level)

    async def _notify_once(self, key: str, title: str, text: str, level: str = "warn") -> None:
        if key in self._notified:
            return
        self._notified.add(key)
        log.warning("%s: %s", title, text)
        await self._notify(title, text, level)

    def play_earcon(self, kind: str) -> None:
        if not self.s.general.sound_effects:
            return
        self._play_fx(kind)

    def _play_fx(self, kind: str, tag: str = "") -> None:
        try:
            self.player.play_effect(earcon(kind), EARCON_RATE, tag=tag)
        except Exception:
            log.exception("earcon failed")

    # ================================================================== thinking sound
    def _arm_thinking(self) -> None:
        """After a voice utterance was dispatched (loop thread)."""
        if not (self.s.general.sound_effects and self.s.tts.thinking_sound):
            return
        self.thinking.arm(self.s.tts.thinking_sound_delay_ms / 1000.0)
        if self._thinking_task is None or self._thinking_task.done():
            self._thinking_task = self._spawn(self._thinking_loop())

    async def _thinking_loop(self) -> None:
        while self.thinking.active:
            self.thinking.tick()
            await asyncio.sleep(0.05)
        log.info("thinking sound: %d blip(s), stopped: %s", self.thinking.plays, self.thinking.reason)

    def _cancel_thinking(self, reason: str) -> None:
        self.thinking.cancel(reason)

    # ================================================================== lifecycle
    async def start(self) -> None:
        self._ptt_lock = asyncio.Lock()
        self.speech.start()
        self.core.settings.on_change(self._on_settings_changed)
        self.hub.on_event(self._on_hub_event)
        try:
            self.hotkeys.start(self._hotkey_bindings())
        except Exception as e:
            log.exception("global hotkeys unavailable")
            self.core.service_errors["voice.hotkeys"] = repr(e)
        if self._effective_engine() == "webspeech":
            self._webspeech_warmup()
        elif self._effective_engine() not in STREAM_ENGINES:
            # (also when azure has no key / the browser engine isn't installed: fall back right away)
            self._start_stt_load()
        self._spawn(self.azure_tts.warmup())
        self._warm_kokoro()
        self._warm_gptsovits()
        self._warm_pocket()
        if self.elevenlabs.key():
            self._spawn(self._refresh_quota())
        self._spawn(self._housekeeping())
        await self.hub.set_state(continuous=False, hearing=False, wake="off")
        await self._update_ready()
        if self.s.hotkeys.talk_mode == "wake":
            self._spawn(self.wake.start())

    async def stop(self) -> None:
        self.hotkeys.stop()
        self.preview.end()
        await self.wake.stop()
        self._continuous_want = False
        self.thinking.cancel("shutdown")
        if self.listener is not None:
            lst, self.listener = self.listener, None
            self._listen_kind = None
            self._abort_cont_azure()
            await asyncio.get_running_loop().run_in_executor(None, lst.stop)
        sess, self._ptt = self._ptt, None
        if sess is not None:
            if sess.mic:
                sess.mic.stop()
            if sess.azure:
                sess.azure.abort()
        await self.speech.stop()
        self.player.close()
        await self.elevenlabs.close()
        await self.kokoro.close()
        await self.pocket.close()
        await self.gsv.close()
        await self.sapi.close()
        if self.webspeech is not None:
            await self._run_blocking(self.webspeech.shutdown)
        await self.pgpu.close()
        for t in list(self._tasks):
            t.cancel()

    async def _housekeeping(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                self.player.close_if_idle(30)
            except Exception:
                log.exception("player idle close")
            try:
                await self.pgpu.tick()
            except Exception:
                log.exception("parakeet gpu housekeeping")
            try:
                await self.gsv.tick()                  # stops for SteamVR or for being idle, tries again after a failure
            except Exception:
                log.exception("gpt-sovits housekeeping")

    # ================================================================== public API
    def on_utterance(self, cb: UtteranceCb) -> None:
        self._utterance_cbs.append(cb)

    def open_reply(self, turn_id: str | None) -> Reply:
        self._warm_gptsovits()                         # after an idle spell this reply is the fallback voice's: it loads meanwhile
        self._warm_pocket()
        return self.speech.open_reply(turn_id)

    async def say(self, text: str) -> None:
        await self.speech.say(text)

    async def stop_speaking(self, keep_thinking: bool = False) -> None:
        """keep_thinking: a new turn clearing the old reply, which every voice turn does right after
        the thinking sound is armed. Without it no voice turn ever played the sound."""
        self.speech.stop_now()
        if not keep_thinking:
            self._cancel_thinking("stopped")

    @property
    def is_speaking(self) -> bool:
        return self.speech.speaking

    @property
    def continuous(self) -> bool:
        return self._continuous_want

    # ---- the microphone, for speech that isn't meant for Connor
    def reserve_mic(self, owner: str) -> None:
        """Thread-safe. Until release_mic, Connor's own always-open listeners (voice activation, the
        barge-in monitor) hear silence, so speech meant for something else can't reach Connor or stop
        it talking. The talk key still works: while Connor listens (hub.state["listening"]) they hear
        again, and the owner should leave the mic to Connor."""
        self._mic_owners.add(owner)

    def release_mic(self, owner: str) -> None:
        self._mic_owners.discard(owner)

    def mic_reserved(self) -> bool:
        return bool(self._mic_owners) and not self.hub.state.get("listening")

    # ---- unified talk control (hotkey / VR talk action / UI Talk button)
    def talk_pressed(self) -> None:
        """Thread-safe. Applies settings.hotkeys.talk_mode:
        hold -> start PTT; toggle -> toggle a PTT session; continuous -> toggle hands-free;
        wake -> activate voice activation without saying the wake word."""
        mode = self.s.hotkeys.talk_mode
        if mode == "wake":
            self._in_loop(self.wake.activate)
        elif mode == "continuous":
            self.continuous_toggle()
        elif mode == "toggle":
            self.ptt_toggle()
        else:
            self.ptt_start()

    def talk_released(self) -> None:
        if self.s.hotkeys.talk_mode == "hold":
            self.ptt_stop()

    # ---- continuous listening
    def listen_start(self) -> None:
        self._continuous_want = True
        self._in_loop(self._continuous_arm)

    def listen_stop(self) -> None:
        self._continuous_want = False
        self._in_loop(self._continuous_disarm)

    def continuous_toggle(self) -> None:
        (self.listen_stop if self._continuous_want else self.listen_start)()

    # ---- raw push-to-talk
    def ptt_start(self) -> None:
        """Thread-safe. Barge-in: silences speech immediately, then opens the mic."""
        if self._continuous_want:
            log.info("ptt_start ignored: continuous listening is on")
            return
        if self.wake.running:
            log.info("ptt_start ignored: voice activation is on (the mic is already open)")
            return
        self._want_listen = True
        self.player.clear()                 # instant, any thread
        self._in_loop(self._ptt_start_async)

    def ptt_stop(self) -> None:
        self._want_listen = False
        self._in_loop(self._ptt_stop_async)

    def ptt_toggle(self) -> None:
        (self.ptt_stop if self._want_listen else self.ptt_start)()

    # ================================================================== STT
    def _start_stt_load(self) -> None:
        """Load the local engine in use now. The others stay unloaded."""
        eff = self._effective_engine()
        (self.pgpu.start_load if eff == "parakeet_gpu" else
         self._start_parakeet_load if eff == "parakeet" else self._start_whisper_load)()

    def _start_whisper_load(self) -> None:
        if self._whisper_task and not self._whisper_task.done():
            return
        st = self.s.stt
        if self.whisper is None or (self.whisper.model_name, self.whisper.want_device) \
                != (st.whisper_model, st.whisper_device):
            self.whisper = WhisperEngine(st.whisper_model, st.whisper_device)
        eng = self.whisper
        if eng.ready:
            return

        async def load():
            try:
                await asyncio.get_running_loop().run_in_executor(None, eng.load)
                if eng.error:
                    await self._notify_once("whisper-cpu", "Speech recognition on CPU", eng.error)
            except Exception as e:
                log.exception("whisper load failed")
                await self._notify_once("whisper-fail", "Speech recognition unavailable", str(e), "error")
            await self._update_ready()

        self._whisper_task = self._spawn(load())

    async def _ensure_whisper(self) -> WhisperEngine | None:
        self._start_whisper_load()
        if self._whisper_task is not None and not self._whisper_task.done():
            await asyncio.shield(self._whisper_task)
        return self.whisper if self.whisper and self.whisper.ready else None

    async def ensure_whisper(self, user: str | None = None) -> WhisperEngine | None:
        """The loaded Whisper engine, or None if it can't load. With `user` it stays loaded for
        that user even while another STT engine is selected, until release_whisper(user). The
        engine's lock makes every caller queue behind the others, Connor's own STT included."""
        if user:
            self._whisper_users.add(user)
        return await self._ensure_whisper()

    async def release_whisper(self, user: str) -> None:
        """`user` is done. Whisper leaves the GPU unless Connor's own STT or someone else needs it."""
        self._whisper_users.discard(user)
        if self._whisper_users or self.whisper is None or self._effective_engine() == "whisper":
            return
        log.info("no one needs whisper any more - unloading it to free VRAM")
        old, self.whisper = self.whisper, None
        await asyncio.get_running_loop().run_in_executor(None, old.unload)

    async def unload_whisper(self) -> None:
        """Whisper leaves the GPU now, whoever holds it (Resources > Unload). Every user of it loads it again with its
        next use, as after a settings change."""
        old, self.whisper = self.whisper, None
        if old is not None:
            await asyncio.get_running_loop().run_in_executor(None, old.unload)

    def model_holders(self) -> list:
        """The models this service holds that can be let go: what resources.py lists and unloads (voice/holders.py)."""
        from .holders import voice_holders
        return voice_holders(self)

    def _effective_engine(self) -> str:
        if self.s.stt.engine == "azure" and azure_common.have_creds():
            return "azure"
        if self.s.stt.engine == "webspeech" and self._webspeech_installed():
            return "webspeech"
        if self.s.stt.engine == "parakeet" and self.parakeet_ready()[0] and is_english(self.s.stt.language):
            return "parakeet"
        if self.s.stt.engine == "parakeet_gpu" and is_english(self.s.stt.language):
            if self.pgpu.ready()[0]:
                return "parakeet_gpu"
            if self.parakeet_ready()[0]:
                return "parakeet"                # the same model, on the CPU
        return "whisper"

    async def _engine_fallback_notice(self) -> None:
        """The selected cloud engine can't run: say once that Whisper is used instead."""
        if self.s.stt.engine == "azure" and not azure_common.have_creds():
            await self._notify_once("stt-azure-nokey", "Azure STT unavailable - using Whisper",
                                    azure_common.NO_KEY_MSG)
        elif self.s.stt.engine == "webspeech" and not self._webspeech_installed():
            await self._notify_once("stt-webspeech-missing", "Browser speech engine not installed - using Whisper",
                                    "Install it in Settings > Voice (Speech recognition).")
        elif self.s.stt.engine == "parakeet":
            if not self._parakeet_installed():
                await self._notify_once("stt-parakeet-missing", "Parakeet not installed - using Whisper",
                                        "Install it in Settings > Voice (Speech recognition).")
            elif not is_english(self.s.stt.language):
                await self._notify_once("stt-parakeet-language", "Parakeet hears English only - using Whisper",
                                        "Set the language to English in Settings > Voice to use Parakeet.")
        elif self.s.stt.engine == "parakeet_gpu":
            if not is_english(self.s.stt.language):
                await self._notify_once("stt-parakeet-gpu-language", "Parakeet GPU hears English only - using Whisper",
                                        "Set the language to English in Settings > Voice to use Parakeet.")
            elif not self.pgpu.installed():
                await self._notify_once("stt-parakeet-gpu-missing",
                                        f"Parakeet GPU not installed - using {self.pgpu.fallback_name()}",
                                        "Install it in Settings > Voice (Speech recognition).")

    # ---- Parakeet on the GPU (parakeet_gpu.py), what features and the wake path call
    def parakeet_gpu_ready(self) -> tuple[bool, str]:
        return self.pgpu.ready()

    async def ensure_parakeet_gpu(self, user: str | None = None):
        return await self.pgpu.ensure(user)

    async def release_parakeet_gpu(self, user: str) -> None:
        await self.pgpu.release(user)

    async def parakeet_gpu_failed(self, why: str) -> None:
        await self.pgpu.failed(why)

    # ---- its live preview (live_preview.py), in continuous and push-to-talk. wake_mode.py keeps its own text check
    async def _show_partial(self, text: str) -> None:
        await self.hub.emit("stt.partial", {"text": text})

    def _preview_text(self, raw: str) -> str | None:
        return None if is_echo_text(raw, self.speech.recent_spoken(10.0)) else raw

    @staticmethod
    def _ptt_preview_audio(sess: _PttSession, seconds: float) -> tuple[np.ndarray, float] | None:
        """No VAD here: a held key with nobody talking is the newest second staying quiet."""
        audio = sess.mic.recent(seconds)
        return None if rms(audio[-16000:]) < AUDIBLE_RMS else (audio, sess.mic.seconds)

    # ---- Parakeet (stt_parakeet.py): local, on the CPU, English only
    def _parakeet_installed(self) -> bool:
        return parakeet_install.installed()

    def parakeet_ready(self) -> tuple[bool, str]:
        """Can Parakeet run now? If not, a reason for the user. The language is the caller's check."""
        if not self._parakeet_installed():
            return False, PARAKEET_NOT_INSTALLED
        return (False, self._parakeet_error) if self._parakeet_error else (True, "")

    def _start_parakeet_load(self) -> None:
        if self._parakeet_task and not self._parakeet_task.done():
            return
        threads = tuning.PARAKEET_THREADS
        if self.parakeet is None or self.parakeet.threads != threads:
            self.parakeet = ParakeetEngine(threads)
        eng = self.parakeet
        if eng.ready:
            return

        async def load():
            try:
                await asyncio.get_running_loop().run_in_executor(None, eng.load)
            except Exception as e:
                log.warning("parakeet failed to load: %s", type(e).__name__)
                await self._parakeet_failed(str(e)[:200] or "It couldn't load.")
            await self._update_ready()
            await self.hub.emit("parakeet.status", self.parakeet_status())

        self._parakeet_task = self._spawn(load())

    async def _parakeet_failed(self, why: str) -> None:
        """Whisper takes over until the settings change, with one notice."""
        self._parakeet_error = why
        await self._notify_once("stt-parakeet-fail", "Parakeet failed - using Whisper", why)
        if self._effective_engine() == "whisper":
            self._start_whisper_load()

    async def _ensure_parakeet(self) -> ParakeetEngine | None:
        self._start_parakeet_load()
        if self._parakeet_task is not None and not self._parakeet_task.done():
            await asyncio.shield(self._parakeet_task)
        return self.parakeet if self.parakeet and self.parakeet.ready else None

    async def ensure_parakeet(self, user: str | None = None) -> ParakeetEngine | None:
        """As ensure_whisper: with `user` it stays loaded until release_parakeet(user)."""
        if user:
            self._parakeet_users.add(user)
        return await self._ensure_parakeet()

    async def release_parakeet(self, user: str) -> None:
        self._parakeet_users.discard(user)
        if not self._parakeet_users and self._effective_engine() != "parakeet":
            await self._unload_parakeet()

    async def _unload_parakeet(self) -> None:
        old, self.parakeet = self.parakeet, None
        if old is not None:
            await asyncio.get_running_loop().run_in_executor(None, old.unload)

    async def _parakeet_decode(self, audio: np.ndarray, **kw):
        """A Transcript, or None when Parakeet can't do it: the caller goes on with Whisper."""
        p = await self._ensure_parakeet()
        if p is None:
            return None
        try:
            return await asyncio.get_running_loop().run_in_executor(None, functools.partial(p.transcribe, audio, **kw))
        except Exception as e:
            log.warning("parakeet failed: %s; falling back to whisper", type(e).__name__)
            await self._parakeet_failed("Speech recognition stopped working.")
            return None

    def parakeet_status(self) -> dict:
        """For the Voice tab. `whisper_loaded` with `whisper_users` is what still holds the GPU."""
        st = self.s.stt
        return {"engine": "parakeet", "installed": self._parakeet_installed(), "selected": st.engine == "parakeet",
                "active": self._effective_engine() == "parakeet", "loaded": bool(self.parakeet and self.parakeet.ready),
                "english": is_english(st.language), "threads": tuning.PARAKEET_THREADS, "error": self._parakeet_error,
                "installing": bool(self._pk_install_task is not None and not self._pk_install_task.done()),
                "download_mb": parakeet_install.DOWNLOAD_MB, "disk_mb": parakeet_install.DISK_MB,
                "gpu_mb": parakeet_install.GPU_MB, "whisper_loaded": bool(self.whisper and self.whisper.ready),
                "whisper_users": len(self._whisper_users)}

    async def _parakeet_install(self) -> dict:
        """Download + install the model with progress events `parakeet.install`
        {stage, percent, message}; one install at a time."""
        if self._pk_install_task is not None and not self._pk_install_task.done():
            return {"ok": True, "started": False, "running": True}

        def progress(d: dict) -> None:
            self.hub.emit_threadsafe("parakeet.install", d)

        async def run():
            try:
                r = await self._run_blocking(lambda: parakeet_install.install(progress=progress))
                log.info("parakeet installed: %s", r)
                self._notified.discard("stt-parakeet-missing")
                self._parakeet_error = ""
            except Exception as e:
                log.exception("parakeet install failed")
                progress({"stage": "error", "percent": 0, "message": str(e)})
            await self._apply_settings({"stt"})         # if selected, it takes over from Whisper now
            await self.hub.emit("parakeet.status", self.parakeet_status())
        self._pk_install_task = self._spawn(run())
        return {"ok": True, "started": True, "running": True}

    # ---- speech output: who speaks, and Kokoro (tts_kokoro.py, kokoro_install.py): free, on the CPU
    def tts_status(self) -> dict:
        """For the Voice tab: the choice, and who really speaks now (the choice may have no key or not be installed)."""
        speaking, reason = self.speech.decide(None)
        tts = self.speech.settings().tts            # with the Connor voice's own engine and voices applied
        wanted = tts.provider
        return {"chosen": self.s.tts.provider, "speaking_with": speaking, "reason": reason,
                "available": self.speech.available(), "enabled": self.s.tts.enabled,
                "wanted": wanted, "loading": self._engine_loading(wanted),
                "speaking_voice": self._voice_name(speaking, self.speech._voice_for(speaking, tts)[0]) if speaking else ""}

    def _engine_loading(self, provider: str) -> bool:
        """The chosen engine is on its way (a reply goes to the next voice meanwhile), for the status bar's
        "pocket loading · kokoro". Only the two character engines load for long."""
        if provider == "pocket":
            return bool(self.pocket.starting or (self.pocket.available() and not self.pocket.loaded))
        if provider == "gptsovits":
            return bool(self.gsv.loading or self.gsv.can_start())
        return False

    def _voice_name(self, provider: str | None, voice: str) -> str:
        """What the status bar shows for the voice that speaks: an imported voice's own name, never its id or its
        folder; "" when there is none to show (a Windows voice's id is a registry path)."""
        if provider in ("pocket", "gptsovits"):
            if provider == "pocket" and voice in voicepack.BUILTIN_POCKET:
                return voicepack.BUILTIN_POCKET[voice]
            pack = voicepack.get(voice) if voice else None
            return pack.name if pack is not None and pack.engine == provider else ""
        if provider == "elevenlabs":
            full = self.s.tts.elevenlabs_voice_name if voice and voice == self.s.tts.elevenlabs_voice_id else ""
            return full.split(" - ")[0].strip()
        if provider in ("azure", "kokoro"):
            return voice or ""
        return ""

    def _warm_kokoro(self) -> None:
        """Load Kokoro in the background when it is the one that will speak, so the first sentence isn't late."""
        if self.speech.decide(None)[0] == "kokoro" and not self.kokoro.loaded:
            self._spawn(self.kokoro.warmup())

    def kokoro_status(self) -> dict:
        return {"engine": "kokoro", "installed": kokoro_install.installed(), "pinned": kokoro_install.pinned(),
                "supported": kokoro_install.python_ok(),
                "selected": self.s.tts.provider == "kokoro", "loaded": self.kokoro.loaded, "error": self.kokoro.error,
                "busy": self._kk_busy, "installing": self._kk_busy == "install", "removing": self._kk_busy == "remove",
                "download_mb": kokoro_install.DOWNLOAD_MB, "disk_mb": kokoro_install.DISK_MB,
                "need_free_mb": kokoro_install.NEED_FREE_MB, "ram_mb": kokoro_install.RAM_MB,
                "voice": self.s.tts.kokoro_voice}

    async def _kokoro_job(self, what: str) -> dict:
        """Install or remove, one at a time, with progress events `kokoro.install` {stage, percent, message}."""
        if self._kk_task is not None and not self._kk_task.done():
            return {"ok": True, "started": False, "running": True}

        def progress(d: dict) -> None:
            self.hub.emit_threadsafe("kokoro.install", d)

        def work() -> dict:
            if what == "remove":
                import gc
                gc.collect()                  # the model's file must be free to delete
                return kokoro_install.uninstall(progress=progress)
            return kokoro_install.install(progress=progress)

        async def run():
            try:
                if what == "remove":
                    self.kokoro.unload()      # here, on the loop: it cancels an asyncio timer, which no other thread may
                r = await self._run_blocking(work)
                log.info("kokoro %s done: %s", what, r)
            except Exception as e:
                log.warning("kokoro %s failed: %s", what, e)
                progress({"stage": "error", "percent": 0, "message": str(e) or f"The {what} failed."})
            finally:
                self._kk_busy = ""
            self.kokoro.reset()
            self._notified = {k for k in self._notified if "kokoro" not in k}
            self.speech.reset_notices()
            self._warm_kokoro()
            await self._update_ready()
            await self.hub.emit("kokoro.status", self.kokoro_status())

        self._kk_busy = what
        self._kk_task = self._spawn(run())
        await self.hub.emit("kokoro.status", self.kokoro_status())
        return {"ok": True, "started": True, "running": True}

    # ---- Pocket (tts_pocket.py, pocket_install.py): free character voices on the CPU, in a worker process of its own
    def _warm_pocket(self) -> None:
        """Start Pocket's worker in the background when it is the voice that will speak, so the first sentence isn't late
        (loading takes 6 s or more: Python, torch and the weights)."""
        if self.speech.decide(None)[0] == "pocket" and not self.pocket.loaded and not self.pocket.starting:
            self._spawn(self.pocket.warmup())

    def pocket_status(self) -> dict:
        return {"engine": "pocket", "installed": pocket_install.installed(), "pinned": pocket_install.pinned(),
                "supported": pocket_install.python_ok(), "selected": self.s.tts.provider == "pocket",
                "loaded": self.pocket.loaded, "loading": self.pocket.starting, "error": self.pocket.error,
                "busy": self._pt_busy, "installing": self._pt_busy == "install", "removing": self._pt_busy == "remove",
                "download_mb": pocket_install.DOWNLOAD_MB, "disk_mb": pocket_install.DISK_MB,
                "need_free_mb": pocket_install.NEED_FREE_MB, "ram_mb": pocket_install.RAM_MB,
                "voice": self.s.tts.pocket_voice}

    async def _pocket_job(self, what: str) -> dict:
        """Install or remove, one at a time, with progress events `pocket.install` {stage, percent, message}."""
        if self._pt_task is not None and not self._pt_task.done():
            return {"ok": True, "started": False, "running": True}

        def progress(d: dict) -> None:
            self.hub.emit_threadsafe("pocket.install", d)

        def work() -> dict:
            if what == "remove":
                return pocket_install.uninstall(progress=progress)
            return pocket_install.install(progress=progress)

        async def run():
            try:
                if what == "remove":
                    await self.pocket.stop_worker()       # its files are in use until the process has really ended
                r = await self._run_blocking(work)
                log.info("pocket %s done: %s", what, r)
            except Exception as e:
                log.warning("pocket %s failed: %s", what, e)
                progress({"stage": "error", "percent": 0, "message": str(e) or f"The {what} failed."})
            finally:
                self._pt_busy = ""
            self.pocket.reset()
            self.speech.reset_notices()
            self._warm_pocket()
            await self._update_ready()
            await self.hub.emit("pocket.status", self.pocket_status())

        self._pt_busy = what
        self._pt_task = self._spawn(run())
        await self.hub.emit("pocket.status", self.pocket_status())
        return {"ok": True, "started": True, "running": True}

    # ---- voice packages (voicepack.py): the character voices the trainer app makes, imported from the Voice tab
    _vp_busy = False

    def voicepacks_list(self) -> dict:
        """Every imported voice and the built-in ones, for the Voice and Voices tabs: no paths, and where each is used."""
        from ..personas import store as pstore
        used: dict[str, list[str]] = {}
        for key in (self.s.tts.pocket_voice, self.s.tts.gptsovits_voice):
            if key:
                used.setdefault(key, []).append("the Voice tab")
        for pid in pstore.list_ids():
            meta = pstore.load_meta(pid, self.s)
            for key in ("pocket_voice", "gptsovits_voice"):
                if (meta.get("tts") or {}).get(key):
                    used.setdefault(meta["tts"][key], []).append(f"the voice {meta.get('name') or pid}")
        rows = [{**v.to_row(), "used_by": sorted(set(used.get(v.id, [])))} for v in voicepack.scan()]
        builtin = [{"id": k, "name": f"{n} (built in)", "engine": "pocket", "problem": ""}
                   for k, n in voicepack.BUILTIN_POCKET.items()]
        return {"voices": rows, "builtin": builtin}

    async def _voicepacks_changed(self) -> None:
        self.speech.reset_notices()
        await self.hub.emit("voicepacks.changed", self.voicepacks_list())
        await self._update_ready()                  # a voice that came or went changes who can speak

    # ---- GPT-SoVITS (tts_gptsovits.py, gptsovits_install.py): character voices on the NVIDIA GPU, a separate process
    def _steamvr_connected(self) -> bool:
        """Is SteamVR connected? The VR service starts after this one, so it is looked up each time: the hub's vr state
        first, then the service itself (the same two overlay.py trusts)."""
        st = self.hub.state.get("vr") or {}
        vr = (getattr(self.core, "services", None) or {}).get("vr")
        return bool(st.get("connected") or getattr(vr, "connected", False))

    def _warm_gptsovits(self) -> None:
        """Start the GPT-SoVITS server in the background when it is the voice that will speak and speech is on."""
        if self.s.tts.enabled and self.gsv.wanted():
            try:
                self.gsv.warm()
            except RuntimeError:                      # not on the event loop: the next reply asks again
                pass

    def gptsovits_status(self) -> dict:
        gpu = gptsovits_install.gpu_info()
        try:
            gptsovits_install.check_gpu(gpu)
            why_not = ""
        except gptsovits_install.InstallError as e:
            why_not = str(e)
        folder = (self.s.tts.gptsovits_dir or "").strip()
        return {"engine": "gptsovits", "installed": self.gsv.installed(), "pinned": gptsovits_install.pinned(),
                "supported": not why_not and gptsovits_install.supported(), "unsupported": why_not, "gpu": (gpu or {}).get("name", ""),
                "selected": self.s.tts.provider == "gptsovits", "loaded": self.gsv.loaded, "loading": self.gsv.loading,
                "error": self.gsv.error, "vr_blocked": self.gsv.vr_blocked(), "in_vr": self.s.tts.gptsovits_in_vr,
                "busy": self._gsv_busy, "installing": self._gsv_busy == "install", "removing": self._gsv_busy == "remove",
                "own": not folder, "folder": folder, "voice": self.s.tts.gptsovits_voice,
                "download_mb": gptsovits_install.DOWNLOAD_MB, "disk_mb": gptsovits_install.DISK_MB,
                "need_free_mb": gptsovits_install.NEED_FREE_MB, "gpu_mb": gptsovits_install.GPU_MB}

    async def _gsv_changed(self) -> None:
        """The server loaded, stopped or failed: who speaks and the Voice tab follow."""
        await self._update_ready()
        await self.hub.emit("gptsovits.status", self.gptsovits_status())

    async def _gptsovits_job(self, what: str) -> dict:
        """Install or remove Connor's own copy, one at a time, with progress events `gptsovits.install` {stage, percent,
        message}. An install the owner pointed Connor at is never installed over or deleted."""
        if self._gsv_task is not None and not self._gsv_task.done():
            return {"ok": True, "started": False, "running": True}
        if (self.s.tts.gptsovits_dir or "").strip():
            return {"ok": False, "error": "Connor is using an install you chose. Choose Use Connor's own first; Connor never "
                                          "installs over or deletes a folder it was pointed at."}

        def progress(d: dict) -> None:
            self.hub.emit_threadsafe("gptsovits.install", d)

        def work() -> dict:
            if what == "remove":
                return gptsovits_install.uninstall(progress=progress)
            return gptsovits_install.install(progress=progress)

        async def run():
            try:
                if what == "remove":
                    await self.gsv.stop_server("being removed")       # its files must be free to delete
                r = await self._run_blocking(work)
                log.info("gpt-sovits %s done: %s", what, r)
            except Exception as e:
                log.warning("gpt-sovits %s failed: %s", what, e)
                progress({"stage": "error", "percent": 0, "message": str(e) or f"The {what} failed."})
            finally:
                self._gsv_busy = ""
            self.gsv.reset()
            self.speech.reset_notices()
            self._warm_gptsovits()
            await self._update_ready()
            await self.hub.emit("gptsovits.status", self.gptsovits_status())

        self._gsv_busy = what
        self._gsv_task = self._spawn(run())
        await self.hub.emit("gptsovits.status", self.gptsovits_status())
        return {"ok": True, "started": True, "running": True}

    async def _gptsovits_use(self, path: str) -> dict:
        """Point Connor at an install that exists (or back at its own with an empty path). Read only: the folder is
        checked, never written to, and the setting is saved only when it passes."""
        path = (path or "").strip()
        if path:
            try:
                info = await self._run_blocking(lambda: gptsovits_install.use_existing(path))
            except gptsovits_install.InstallError as e:
                return {"ok": False, "error": str(e)}
            path = str(info["folder"])
        self.core.settings.update({"tts": {"gptsovits_dir": path}})
        return {"ok": True, "folder": path}

    # ---- browser engine (stt_webspeech.py)
    def _webspeech_host(self):
        if self.webspeech is None or self.webspeech.closed:
            from .stt_webspeech import WebSpeechHost
            self.webspeech = WebSpeechHost(on_status=lambda st: self.hub.emit_threadsafe("webspeech.status", st))
        return self.webspeech

    def _webspeech_installed(self) -> bool:
        h = self.webspeech
        if h is not None and h._launcher is not None:
            return True                                  # tests: fake browser
        from .stt_webspeech import find_browser
        return (h._find() if h is not None else find_browser()) is not None

    def _webspeech_warmup(self) -> None:
        """Start the helper browser in the background so the first utterance isn't delayed."""
        host = self._webspeech_host()

        async def go():
            try:
                await self._run_blocking(host.ensure_started)
            except Exception as e:
                log.warning("browser speech engine: %s", e)
                await self._notify_once("stt-webspeech-start", "Browser speech engine failed to start", str(e))
        self._spawn(go())

    def _stream_session(self, engine: str, on_partial=None):
        if engine == "webspeech":
            from .stt_webspeech import language_for
            return self.open_stream(engine, language_for(self.s.stt), on_partial)
        return self.open_stream(engine, self.s.stt.azure_language, on_partial)

    def open_stream(self, engine: str, language: str, on_partial=None):
        """A push-audio streaming STT session ("azure" | "webspeech") in the given locale:
        push / start / finish / abort. Audio that goes to Azure is billed: see record_stream_seconds."""
        if engine == "webspeech":
            from .stt_webspeech import WebSpeechSession
            return WebSpeechSession(language, on_partial, phrases=self.vocab_words(), host=self._webspeech_host())
        from .stt_azure import AzureSTTSession
        return AzureSTTSession(language, on_partial, phrases=self.vocab_words(), profanity=self.s.stt.profanity)

    def open_translation_stream(self, language: str, to_lang: str):
        """Azure Speech hearing and translating one utterance. Same surface as open_stream."""
        from .azure_translate import AzureTranslationSession
        return AzureTranslationSession(language, to_lang, phrases=self.vocab_words(), profanity=self.s.stt.profanity)

    def stream_ready(self, engine: str) -> tuple[bool, str]:
        """Can this streaming engine run now? If not, a reason for the user."""
        if engine == "azure":
            return (True, "") if azure_common.have_creds() else (False, azure_common.NO_KEY_MSG)
        if self._webspeech_installed():
            return True, ""
        return False, "Browser speech isn't installed. Install it in Settings > Voice (Speech recognition)."

    def record_stream_seconds(self, seconds: float, what: str = "other") -> None:
        """Thread-safe. Azure audio a feature streamed itself, for the monthly usage count."""
        self._usage_threadsafe(seconds, what)

    def make_stream_listener(self):
        """Voice activation with a streaming engine: an always-on listener that feeds every
        result through ingest_transcript (the wake gate). None = use the Whisper listener."""
        if self._effective_engine() != "webspeech":
            return None
        from .stt_webspeech import WebSpeechStream
        loop = self.hub.loop
        assert loop is not None

        def deliver(text: str, final: bool) -> None:             # any thread
            async def go():
                async with self._ingest_lock:                    # keep partial/final order
                    await self.ingest_transcript(text, final, "webspeech")
            asyncio.run_coroutine_threadsafe(go(), loop)

        return WebSpeechStream(
            self.s.stt, lambda on_partial: self._stream_session("webspeech", on_partial), deliver,
            mic_factory=self._mic_factory_for_stream(), tts_speaking=lambda: self.player.busy,
            output_level=self.player.output_level,
            is_echo=lambda t: is_echo_text(t, self.speech.recent_spoken(10.0)))

    async def _webspeech_install(self) -> dict:
        """Download + install the helper browser (connor.voice.webspeech_install) with progress
        events `webspeech.install` {stage, percent, message}; one install at a time."""
        if self._ws_install_task is not None and not self._ws_install_task.done():
            return {"ok": True, "started": False, "running": True}
        from . import webspeech_install

        def progress(d: dict) -> None:
            self.hub.emit_threadsafe("webspeech.install", d)

        async def run():
            try:
                r = await self._run_blocking(lambda: webspeech_install.install(progress=progress))
                log.info("browser speech engine installed: %s", r)
                self._notified.discard("stt-webspeech-missing")
            except Exception as e:
                log.exception("browser speech engine install failed")
                progress({"stage": "error", "percent": 0, "message": str(e)})
            await self.hub.emit("webspeech.status", self._webspeech_host().status())
            await self._update_ready()
            if self._effective_engine() == "webspeech":
                if self.wake.running or self.wake.blocked:
                    await self.wake.restart()
        self._ws_install_task = self._spawn(run())
        return {"ok": True, "started": True, "running": True}

    async def _ptt_start_async(self) -> None:
        assert self._ptt_lock is not None
        async with self._ptt_lock:
            if self._ptt is not None or not self._want_listen or self.listener is not None:
                return
            self.speech.stop_now()
            self._warm_gptsovits()                     # the talk key: the reply is on its way
            self._warm_pocket()
            self._cancel_thinking("user")
            await self._engine_fallback_notice()
            engine = self._effective_engine()
            sess = _PttSession(engine)
            loop = asyncio.get_running_loop()
            on_chunk = None
            if engine in STREAM_ENGINES:
                def partial(text: str) -> None:
                    self.hub.emit_threadsafe("stt.partial", {"text": text})
                sess.azure = self._stream_session(engine, partial)
                on_chunk = sess.azure.push
                sess.azure_start = loop.run_in_executor(None, sess.azure.start)
            elif engine == "parakeet":
                self._start_parakeet_load()
            elif engine == "parakeet_gpu":
                self.pgpu.start_load()           # back from idle while the key is held
                if self.preview.wanted():
                    self.preview.begin(self._preview_text)
                    on_chunk = lambda x: self.preview.tick(   # noqa: E731
                        len(x) / 16, functools.partial(self._ptt_preview_audio, sess))
            elif self.whisper is None or not self.whisper.ready:
                self._start_whisper_load()
            sess.mic = MicCapture(self.s.stt.input_device, on_chunk=on_chunk,
                                  max_seconds=tuning.MAX_UTTERANCE_S, on_limit=self.ptt_stop)
            self.play_earcon("listen_start")
            try:
                await loop.run_in_executor(None, sess.mic.start)
            except Exception as e:
                log.error("mic open failed: %s", e)
                self.preview.end()
                if sess.azure:
                    sess.azure.abort()
                self._want_listen = False
                self.play_earcon("error")
                await self._notify("Microphone unavailable", str(e), "error")
                return
            self._ptt = sess
            await self.hub.set_state(listening=True)

    async def _ptt_stop_async(self) -> None:
        assert self._ptt_lock is not None
        async with self._ptt_lock:
            sess, self._ptt = self._ptt, None
            if sess is None:
                return
            self.preview.end()
            loop = asyncio.get_running_loop()
            audio = await loop.run_in_executor(None, sess.mic.stop) if sess.mic else np.zeros(0, np.float32)
            released = time.perf_counter()
            await self.hub.set_state(listening=False)
            self.play_earcon("listen_stop")
        self._spawn(self._finish_utterance(sess, audio, released))

    async def _transcribe(self, engine: str, audio: np.ndarray, azure_sess=None,
                          azure_start=None, speech_s: float | None = None) -> tuple[str, str]:
        """Shared STT step. Returns (text, engine actually used); "" = nothing usable.
        azure_sess: a live streaming session to finish (else Azure gets the audio offline).
        speech_s: set when Silero already cut this audio, so Whisper skips its own VAD."""
        loop = asyncio.get_running_loop()
        if engine in STREAM_ENGINES:
            try:
                if azure_sess is None:
                    azure_sess = self._stream_session(engine)
                    azure_sess.push(audio)
                    azure_start = loop.run_in_executor(None, azure_sess.start)
                try:
                    if azure_start is not None:
                        # (the browser engine may have to launch its helper browser first)
                        await asyncio.wait_for(asyncio.shield(azure_start), 8 if engine == "azure" else 30)
                    text = await loop.run_in_executor(None, azure_sess.finish)
                finally:
                    await self._record_azure(azure_sess.seconds_pushed)
                if azure_sess.error and (engine == "azure" or not text.strip()):
                    raise RuntimeError(azure_sess.error)
                return self.post_correct(text.strip()), engine
            except Exception as e:
                log.warning("%s STT failed (%s); falling back to whisper", engine, e)
                if engine == "azure":
                    await self._notify_once("stt-azure-fail", "Azure STT failed - using Whisper", str(e))
                else:
                    await self._notify_once("stt-webspeech-fail", "Browser speech engine failed - using Whisper",
                                            str(e))
        if engine == "parakeet_gpu":
            r = await self.pgpu.decode(audio, speech_s=speech_s)
            if r is not None:
                if not r.text:
                    log.info("no speech (%s, %.2fs audio, %.2fs speech)", r.dropped, r.audio_s, r.speech_s)
                return self.post_correct(r.text.strip()), "parakeet_gpu"
            engine = self._effective_engine()    # it failed: the next engine hears this utterance
        if engine == "parakeet":
            r = await self._parakeet_decode(audio, speech_s=speech_s)
            if r is not None:
                if not r.text:
                    log.info("no speech (%s, %.2fs audio, %.2fs speech)", r.dropped, r.audio_s, r.speech_s)
                return self.post_correct(r.text.strip()), "parakeet"
        if len(audio) < 0.25 * 16000:
            log.info("utterance too short (%.2fs) - ignored", len(audio) / 16000)
            return "", "whisper"
        w = await self._ensure_whisper()
        if w is None:
            self.play_earcon("error")
            return "", "whisper"
        hot = whisper_hotwords(self.vocab_words())
        cut = {} if speech_s is None else {"vad": False, "speech_s": speech_s}
        r = await loop.run_in_executor(None, functools.partial(
            w.transcribe, audio, self.s.stt.language or None, hot, **cut))
        if not r.text:
            log.info("no speech (%s, %.2fs audio, %.2fs speech)", r.dropped, r.audio_s, r.speech_s)
        return self.post_correct(r.text.strip()), "whisper"

    # ---- custom words (dictionary)
    APP_WORDS_TTL_S = 120.0

    def app_words(self) -> list[str]:
        """Most-used apps/games (connor.app_usage), cached briefly: read on every utterance."""
        at, words = self._app_words
        if time.monotonic() - at > self.APP_WORDS_TTL_S or not at:
            try:
                from .. import app_usage
                words = _clean_app_words(app_usage.frequent_names(APP_WORDS_MAX))
            except Exception:
                log.debug("app usage words unavailable", exc_info=True)
                words = []
            self._app_words = (time.monotonic(), words)
        return words

    def module_names(self) -> list[str]:
        """Names the running modules contribute (bias + post-correction)."""
        mm = getattr(self.core, "modules", None)
        try:
            return list(mm.vocab_words()) if mm is not None else []
        except Exception:
            log.debug("module vocab words failed", exc_info=True)
            return []

    def module_bias(self) -> list[str]:
        """Bias-only words of the running modules (never post-corrected to)."""
        mm = getattr(self.core, "modules", None)
        try:
            return list(mm.vocab_bias()) if mm is not None else []
        except Exception:
            log.debug("module vocab bias failed", exc_info=True)
            return []

    def vocab_words(self) -> list[str]:
        """Everything the recognizers are biased toward (custom + auto names + module names +
        frequent apps + bias-only module words such as library artists)."""
        return collect_words(self.s, self.app_words(), self.module_bias(), self.module_names())

    def post_correct(self, text: str) -> str:
        if not text:
            return text
        # no app names / bias words: too close to common words
        words = tuple(collect_words(self.s, names=self.module_names()))
        if self._corrector is None or self._corrector[0] != words:
            self._corrector = (words, PostCorrector(list(words)))
        return self._corrector[1].correct(text)[0]

    async def _finish_utterance(self, sess: _PttSession, audio: np.ndarray, released: float) -> None:
        try:
            text, engine = await self._transcribe(sess.engine, audio, sess.azure, sess.azure_start)
            if not text:
                return
            ms = int((time.perf_counter() - released) * 1000)
            self.last_latency_ms = ms
            log.info("stt %s: %r (%d ms after release, %.1fs audio)", engine, text, ms, len(audio) / 16000)
            await self.hub.emit("stt.final", {"text": text, "engine": engine, "ms": ms})
            await self._dispatch_utterance(text, {"engine": engine, "ms": ms, "source": "ptt"})
            self._arm_thinking()
        except Exception as e:
            log.exception("utterance processing failed")
            self.play_earcon("error")
            await self._notify("Speech recognition failed", str(e), "error")

    # ================================================================== continuous listening
    # Two kinds of listening session, both local-VAD gated (nothing reaches Azure until
    # speech is detected) and both one-shot (closed after one utterance):
    #   "armed"   - the user pressed talk (talk_mode=continuous). Ends at the utterance's
    #               endpoint, on a no-speech timeout, or when talk is pressed again.
    #   "monitor" - opened while Connor speaks the reply to a voice turn, for barge-in.
    #               Closed when Connor stops speaking (unless the user is mid-utterance).
    def _make_listener(self, kind: str) -> ContinuousListener:
        loop = self.hub.loop
        assert loop is not None
        engine = self._effective_engine()
        ref: dict = {}

        def on_loop(fn, *a):
            loop.call_soon_threadsafe(fn, *a)

        def end(reason: str) -> None:
            on_loop(lambda: self._spawn(self._end_session(ref.get("lst"), reason)))

        def seg_start(preroll: np.ndarray, overlapped: bool) -> None:
            on_loop(self._cancel_thinking, "user")
            self._abort_cont_azure()
            if engine in STREAM_ENGINES and not overlapped:
                # lazily: the cloud session only exists once speech was detected locally
                sess = self._stream_session(engine, lambda t: self.hub.emit_threadsafe("stt.partial", {"text": t}))
                sess.push(preroll)
                fut = asyncio.run_coroutine_threadsafe(self._run_blocking(sess.start), loop)
                self._cont_azure = (sess, asyncio.wrap_future(fut, loop=loop))
            elif engine == "parakeet_gpu":
                self.preview.begin(self._preview_text)

        def seg_audio(w: np.ndarray) -> None:
            ca = self._cont_azure
            if ca is not None:
                ca[0].push(w)
            self.preview.tick(WINDOW_MS, lst.preview_audio)

        def utterance(info: UtteranceInfo) -> None:
            self.preview.end()
            ca, self._cont_azure = self._cont_azure, None
            ended = time.perf_counter() - (info.segment.closed_s - info.segment.end_s)
            end("utterance")                          # close the mic first
            on_loop(lambda: self._spawn(self._finish_continuous(info, ca, ended)))

        def discard(reason: str) -> None:
            self.preview.end()
            self._abort_cont_azure()
            log.debug("%s segment discarded (%s)", kind, reason)
            if kind == "monitor":
                on_loop(self._schedule_monitor_check)

        def barge_in() -> None:
            self.player.clear()                       # instant
            on_loop(self.speech.stop_now)
            on_loop(self._cancel_thinking, "barge-in")
            self.hub.set_state_threadsafe(listening=True)

        def idle() -> None:
            log.info("no speech for %.0fs - listening off", lst.idle_off_s)
            end("timeout")

        def error(msg: str) -> None:
            on_loop(lambda: self._spawn(self._notify("Listening error", msg, "error")))
            end("error")

        cbs = ListenerCallbacks(
            on_segment_start=seg_start, on_segment_audio=seg_audio, on_utterance=utterance,
            on_discard=discard, on_hearing=lambda h: self.hub.set_state_threadsafe(hearing=h),
            on_barge_in=barge_in, on_idle=idle, on_error=error)
        idle_s = NO_SPEECH_TIMEOUT_S if kind == "armed" else 0.0
        lst = ContinuousListener(
            self.s.stt, cbs, tts_speaking=lambda: self.player.busy,
            output_level=self.player.output_level, one_shot=True, idle_off_s=idle_s,
            deaf=self.mic_reserved if kind == "monitor" else (lambda: False),
            mic_factory=self.mic_factory or (lambda feed: MicCapture(
                self.s.stt.input_device, on_chunk=feed, max_seconds=1e9, keep=False)))
        if kind == "monitor":
            lst.barge_enabled = True
        ref["lst"] = lst
        return lst

    @staticmethod
    async def _run_blocking(fn):
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    def _abort_cont_azure(self) -> None:
        ca, self._cont_azure = self._cont_azure, None
        if ca is not None:
            try:
                ca[0].abort()
            except Exception:
                pass
            self._usage_threadsafe(ca[0].seconds_pushed, "aborted")

    # ---- Azure usage accounting
    def _usage_threadsafe(self, seconds: float, what: str) -> None:
        loop = self.hub.loop
        if loop is not None and seconds > 0:
            loop.call_soon_threadsafe(lambda: self._spawn(self._record_azure(seconds, what)))

    async def _record_azure(self, seconds: float, what: str = "utterance") -> None:
        if seconds <= 0:
            return
        self.azure_usage.add(seconds)
        snap = self.azure_usage.snapshot()
        log.info("azure STT streamed %.1fs (%s); session %.1fs, month %.1fs", seconds, what,
                 snap["azure_seconds_session"], snap["azure_seconds_month"])
        await self.hub.emit("stt.usage", snap)

    async def _close_listener_locked(self) -> None:
        lst, self.listener = self.listener, None
        self._listen_kind = None
        if lst is None:
            return
        self.preview.end()
        self._abort_cont_azure()
        await self._run_blocking(lst.stop)
        await self.hub.set_state(listening=False, continuous=False, hearing=False)

    async def _start_listener_locked(self, kind: str, open_mic: bool) -> bool:
        if self._effective_engine() not in STREAM_ENGINES:
            self._start_stt_load()
        await self._engine_fallback_notice()
        try:
            lst = self._make_listener(kind)
            await self._run_blocking(lambda: lst.start(open_mic=open_mic))
        except Exception as e:
            log.exception("%s listening failed to start", kind)
            await self._notify("Microphone unavailable", str(e), "error")
            return False
        self.listener, self._listen_kind = lst, kind
        return True

    async def _continuous_arm(self, open_mic: bool = True) -> None:
        assert self._ptt_lock is not None
        async with self._ptt_lock:
            if not self._continuous_want:
                return
            if self.listener is not None:
                if self._listen_kind == "armed":
                    return
                await self._close_listener_locked()  # replace the barge-in monitor
            if self._ptt is not None:                # a PTT session is open: close it first
                sess, self._ptt = self._ptt, None
                self.preview.end()
                if sess.mic:
                    await self._run_blocking(sess.mic.stop)
                if sess.azure:
                    sess.azure.abort()
            # the user explicitly wants to talk: Connor stops
            self.player.clear()
            self.speech.stop_now()
            self._cancel_thinking("user")
            if not await self._start_listener_locked("armed", open_mic):
                self._continuous_want = False
                self.play_earcon("error")
                return
            await self.hub.set_state(listening=True, continuous=True, hearing=False)
            self.play_earcon("continuous_on")
            log.info("listening (one-shot, endpoint %d ms, no-speech timeout %.0fs)",
                     self.s.stt.endpoint_silence_ms, self.listener.idle_off_s)

    async def _continuous_disarm(self, quiet: bool = False) -> None:
        """Cancel: close whatever listening session is open."""
        assert self._ptt_lock is not None
        async with self._ptt_lock:
            self._continuous_want = False
            if self.listener is None:
                return
            kind = self._listen_kind
            await self._close_listener_locked()
            if not quiet and kind == "armed":
                self.play_earcon("continuous_off")
            log.info("%s listening cancelled", kind)

    async def _end_session(self, lst: ContinuousListener | None, reason: str) -> None:
        """A session finished by itself (utterance endpoint, timeout, error)."""
        assert self._ptt_lock is not None
        async with self._ptt_lock:
            if lst is None or self.listener is not lst:
                return
            kind = self._listen_kind
            if kind == "armed":
                self._continuous_want = False
            await self._close_listener_locked()
        if kind == "armed":
            self.play_earcon("listen_stop" if reason == "utterance" else "continuous_off")
        log.info("%s listening session ended (%s)", kind, reason)

    # ---- barge-in monitor while Connor answers a voice turn
    def _maybe_open_monitor(self) -> None:
        if (self.s.hotkeys.talk_mode == "continuous" and self.s.stt.barge_in
                and self.listener is None and not self._continuous_want
                and time.monotonic() < self._monitor_turn_until):
            self._spawn(self._open_monitor())

    async def _open_monitor(self, open_mic: bool = True) -> None:
        assert self._ptt_lock is not None
        async with self._ptt_lock:
            if self.listener is not None or self._continuous_want or not self.speech.speaking:
                return
            if await self._start_listener_locked("monitor", open_mic):
                log.info("barge-in monitor on (local VAD only)")

    def _schedule_monitor_check(self) -> None:
        if self._listen_kind == "monitor" and self.hub.loop is not None:
            self.hub.loop.call_later(MONITOR_CLOSE_DELAY_S, lambda: self._spawn(self._monitor_check()))

    async def _monitor_check(self) -> None:
        lst = self.listener
        if self._listen_kind != "monitor" or lst is None:
            return
        if self.speech.speaking or lst.hearing:
            return                                   # still talking / user mid-utterance
        if not self.hub.state.get("thinking"):
            self._monitor_turn_until = 0.0           # the turn is over
        await self._end_session(lst, "connor finished speaking")

    async def _finish_continuous(self, info: UtteranceInfo, azure_live, ended: float) -> None:
        try:
            seg = info.segment
            engine = self._effective_engine()
            sess, start = azure_live if azure_live else (None, None)
            text, engine = await self._transcribe(engine, seg.audio, sess, start, speech_s=seg.speech_ms / 1000)
            if not text:
                return
            if info.check_echo:
                recent = self.speech.recent_spoken(10.0)
                if is_echo_text(text, recent):
                    log.info("dropped echo of own speech: %r", text)
                    return
            ms = int((time.perf_counter() - ended) * 1000)      # end of speech -> text
            self.last_endpoint_ms = ms
            log.info("stt %s (continuous%s): %r (%d ms after end of speech)", engine,
                     ", barge-in" if info.barged else "", text, ms)
            if self.speech.speaking:
                self.speech.stop_now()           # the user spoke: Connor stops the old answer
            await self.hub.emit("stt.final", {"text": text, "engine": engine, "ms": ms})
            meta = {"engine": engine, "ms": ms, "source": "continuous", "barge_in": info.barged}
            # allow a barge-in monitor while Connor speaks the answer to this turn
            self._monitor_turn_until = time.monotonic() + MONITOR_TURN_WINDOW_S
            await self._dispatch_utterance(text, meta)
            self._arm_thinking()
        except Exception as e:
            log.exception("continuous utterance failed")
            self.play_earcon("error")
            await self._notify("Speech recognition failed", str(e), "error")

    async def _dispatch_utterance(self, text: str, meta: dict) -> None:
        pending = self.hub.pending_confirm()
        if pending is not None:
            yn = parse_yes_no(text)
            if yn is not None and self.hub.resolve_confirm(pending.id, yn):
                log.info("voice resolved confirm %s -> %s", pending.id, yn)
                return
        if not self._utterance_cbs:
            log.info("no utterance consumer registered (agent service missing?)")
        for cb in list(self._utterance_cbs):
            try:
                r = cb(text, meta)
                if inspect.isawaitable(r):
                    self._spawn(r)
            except Exception:
                log.exception("utterance callback failed")

    async def _deliver_utterance(self, text: str, engine: str, ms: int, source: str,
                                 extra: dict | None = None) -> None:
        """A finished user utterance (already gated / post-corrected) -> stt.final + agent."""
        if self.speech.speaking:
            self.speech.stop_now()               # the user spoke: Connor stops the old answer
        await self.hub.emit("stt.final", {"text": text, "engine": engine, "ms": ms})
        await self._dispatch_utterance(text, {"engine": engine, "ms": ms, "source": source, **(extra or {})})
        self._arm_thinking()

    async def ingest_transcript(self, text: str, final: bool, engine: str, ms: int = 0) -> None:
        """Hook for STREAMING recognizers (they own the mic and push text segments).

        Call it for every partial (final=False) and final result. In voice-activated mode the
        text goes through the wake gate first (nothing before the wake word ever leaves it);
        otherwise partials become `stt.partial` and finals are delivered as an utterance.
        Engines must not emit stt.* events or log transcripts themselves."""
        if self.wake.running:
            if not self.mic_reserved():
                await self.wake.ingest(text, final, engine)
            return
        text = (text or "").strip()
        if not text:
            return
        if not final:
            await self.hub.emit("stt.partial", {"text": text})
            return
        text = self.post_correct(text)
        log.info("stt %s: %r", engine, text)
        await self._deliver_utterance(text, engine, ms, engine)

    # ================================================================== audio device hot-plug
    def _devices_busy(self) -> str:
        """Why a PortAudio re-scan must wait ("" = safe now): it closes every stream."""
        if self._ptt is not None:
            return "push-to-talk is recording"
        if self._listen_kind == "armed":
            return "listening for a request"
        if self.listener is not None and self.listener.hearing:
            return "listening"
        if self.player.busy:
            return "Connor is speaking"
        g = self.wake.gate
        if g is not None and (g.armed or (self.wake.listener is not None and self.wake.listener.hearing)):
            return "voice activation is listening for a request"
        return ""

    async def refresh_devices(self) -> dict:
        """Re-scan audio devices (newly plugged mics / speakers). PortAudio must be re-initialised
        for that, which needs every stream closed: our own (voice-activation mic, barge-in
        monitor, speaker output) are closed and reopened; a busy moment defers it."""
        busy = self._devices_busy()
        if busy:
            return {"ok": False, "refreshed": False, "deferred": True, "reason": busy}
        restart_wake = self.wake.listener is not None
        assert self._ptt_lock is not None
        async with self._ptt_lock:
            if restart_wake:
                await self.wake.stop()
            if self.listener is not None:
                await self._close_listener_locked()
            self.player.close()
            done = await self._run_blocking(reinit_portaudio)
        if restart_wake:
            await self.wake.start()
        devs = await self._run_blocking(list_devices)
        devs["selected"] = {"input": self.s.stt.input_device, "output": self.s.tts.output_device}
        try:
            from .listen import _in_thread
            self._dev_sig = await _in_thread(endpoint_signature, 5.0) or self._dev_sig
        except Exception:
            pass
        await self.hub.emit("audio.devices.changed", devs)
        out = {"ok": bool(done), "refreshed": bool(done), **devs}
        if not done:
            out["reason"] = "an audio stream is still open (e.g. a module capturing the microphone)"
        log.info("audio devices re-scanned (%d inputs, %d outputs)%s", len(devs.get("inputs", [])),
                 len(devs.get("outputs", [])), "" if done else " - PortAudio not re-initialised")
        return out

    async def check_devices(self) -> dict:
        """Cheap hot-plug check (WASAPI endpoint names, no PortAudio): re-scan when they changed."""
        try:
            from .listen import _in_thread
            sig = await _in_thread(endpoint_signature, 5.0)
        except Exception:
            sig = ()
        if not sig:
            return {"changed": False, "supported": False}
        if self._dev_sig is None:
            self._dev_sig = sig
            return {"changed": False, "supported": True}
        if sig == self._dev_sig:
            return {"changed": False, "supported": True}
        r = await self.refresh_devices()
        if r.get("refreshed"):
            self._dev_sig = sig
        return {"changed": True, "supported": True, **r}

    def _mic_factory_for_stream(self):
        return self.mic_factory or (lambda feed: MicCapture(self.s.stt.input_device, on_chunk=feed,
                                                            max_seconds=1e9, keep=False))

    def open_mic(self, on_chunk: Callable[[np.ndarray], None]):
        """A stream of the STT microphone in shared mode (start / stop), for a feature's own capture."""
        return self._mic_factory_for_stream()(on_chunk)

    # ================================================================== TTS callbacks
    async def _on_voice(self, provider: str, voice: str) -> None:
        wanted = self.speech.settings().tts.provider
        await self.hub.emit("tts.voice", {"provider": provider, "voice": voice, "name": self._voice_name(provider, voice),
                                          "wanted": wanted, "loading": provider != wanted and self._engine_loading(wanted)})

    async def _on_speaking(self, speaking: bool) -> None:
        await self.hub.set_state(speaking=speaking)
        if speaking:
            self._maybe_open_monitor()
        else:
            self._schedule_monitor_check()

    def _on_sentence(self, turn_id: str | None, offset: int) -> None:
        """A sentence of a reply started playing (the audio thread calls this). The reply card pages on it."""
        if turn_id is not None:
            self.hub.emit_threadsafe("speech.sentence", {"turn_id": turn_id, "offset": offset})

    async def _on_provider_used(self, provider: str) -> None:
        if provider == "elevenlabs":
            await self._refresh_quota()

    async def _refresh_quota(self) -> None:
        q = await self.elevenlabs.refresh_quota()
        if q is not None:
            await self.hub.emit("tts.quota", {"provider": "elevenlabs", "used": q.get("used"),
                                              "limit": q.get("limit"), "resets_at": q.get("resets_at")})
        await self._update_ready()

    async def _update_ready(self) -> None:
        eff = self._effective_engine()
        local = self.parakeet if eff == "parakeet" else self.whisper
        stt_ready = eff in STREAM_ENGINES or (self.pgpu.standing_by() if eff == "parakeet_gpu"
                                              else bool(local and local.ready))
        tts_ready = bool(self.s.tts.enabled and self.speech.any_available)
        await self.hub.set_state(stt_ready=stt_ready, tts_ready=tts_ready)
        st = self.tts_status()
        if st != self._tts_status:
            self._tts_status = st
            await self.hub.emit("tts.status", st)

    # ================================================================== hub events
    async def _on_hub_event(self, type_: str, data: dict) -> None:
        if type_ == "personas.tts":                 # a voice's own engine or voices were saved: who speaks may have changed
            await self._update_ready()
            return
        if type_ != "notify" or data.get("silent"):
            return
        now = time.monotonic()
        if now - self._last_fx < 0.5:
            return
        self._last_fx = now
        lvl = data.get("level")
        self.play_earcon({"error": "error", "alarm": "alarm"}.get(lvl, "notification"))

    # ================================================================== settings / secrets
    def _on_settings_changed(self, new, changed: set[str]) -> None:
        if not changed & {"stt", "tts", "hotkeys", "general", "modules", "persona"}:    # persona: another Connor voice may speak
            return
        loop = self.hub.loop
        if loop is None:
            return

        async def apply():
            await self._apply_settings(changed)
        loop.call_soon_threadsafe(lambda: self._spawn(apply()))

    async def _apply_settings(self, changed: set[str]) -> None:
        s = self.s
        if "hotkeys" in changed:
            self.hotkeys.set_bindings(self._hotkey_bindings())
            log.info("hotkeys re-registered")
            if s.hotkeys.talk_mode != "continuous":
                self._monitor_turn_until = 0.0
                if self.listener is not None or self._continuous_want:
                    await self._continuous_disarm()
            if s.hotkeys.talk_mode == "wake" and not self.wake.running:
                await self.wake.start()
            elif s.hotkeys.talk_mode != "wake" and (self.wake.running or self.wake.blocked):
                self.wake.blocked = ""
                await self.wake.stop()
        if "tts" in changed:
            self.player.volume = s.tts.volume
            be = self.player._backend
            if be is not None and getattr(be, "name", None) is not None:
                from .audio import find_device
                if find_device(s.tts.output_device, "output") != getattr(be, "index", None):
                    self.player.reopen()
            if s.tts.provider == "elevenlabs" and self.elevenlabs.key():
                self._spawn(self._refresh_quota())
            if self.kokoro.error:                  # a changed setting is another try
                self.kokoro.reset()
            if self.pocket.error:                  # a changed setting is another try
                self.pocket.reset()
            self._warm_pocket()
            await self.hub.emit("pocket.status", self.pocket_status())
            self.sapi.reset()
            self._warm_kokoro()
            self.speech.reset_notices()
            await self.hub.emit("kokoro.status", self.kokoro_status())
            if (s.tts.gptsovits_dir or "") != self._gsv_dir:       # another install: the running server is the old one
                self._gsv_dir = s.tts.gptsovits_dir or ""
                await self.gsv.stop_server("another GPT-SoVITS install")
                self.gsv.reset()
            elif self.gsv.error:                                    # a changed setting is another try
                self.gsv.reset()
            self._warm_gptsovits()
            await self._update_ready()                              # In VR, the voice or the install changes who can speak
            await self.hub.emit("gptsovits.status", self.gptsovits_status())
        if "stt" in changed:
            w = self.whisper
            st = s.stt
            now_stt = st.model_dump()
            diff = {k for k in now_stt if now_stt[k] != (self._last_stt or {}).get(k)}
            self._last_stt = now_stt
            if diff & {"engine", "language"}:     # try again, and say so again
                self._parakeet_error = ""
                self._notified.difference_update(PARAKEET_NOTICES)
            if diff & {"engine", "language"}:
                self.pgpu.clear_error()
            if diff & {"wake_detector", "wake_cutoff"}:          # try the detector again
                self.wake.detector_error = ""
            if w is not None and (w.model_name, w.want_device) != (st.whisper_model, st.whisper_device):
                log.info("whisper settings changed - reloading")
                old, self.whisper = w, None
                await asyncio.get_running_loop().run_in_executor(None, old.unload)
            eff = self._effective_engine()
            if eff == "whisper" or self._whisper_users:
                self._start_whisper_load()
            else:
                task = self._whisper_task
                if task is not None and not task.done():
                    await asyncio.shield(task)          # switched during a load: it mustn't stay on the GPU
                    eff = self._effective_engine()
                if eff != "whisper" and not self._whisper_users and self.whisper is not None and self.whisper.ready:
                    log.info("STT engine is %s - unloading whisper to free VRAM", eff)
                    old, self.whisper = self.whisper, None
                    await asyncio.get_running_loop().run_in_executor(None, old.unload)
            if eff == "parakeet" or self._parakeet_users:
                self._start_parakeet_load()
            else:
                await self._unload_parakeet()
            if eff == "parakeet_gpu" or self.pgpu.users:
                if not (self.pgpu.asleep and diff and diff <= PREVIEW_FIELDS):
                    self.pgpu.start_load()
            else:
                await self.pgpu.unload()         # another engine is selected: the GPU memory goes back
            if st.engine == "parakeet":
                await self._engine_fallback_notice()
                await self.hub.emit("parakeet.status", self.parakeet_status())
            if st.engine == "parakeet_gpu":
                await self._engine_fallback_notice()
                await self.hub.emit("parakeet_gpu.status", self.pgpu.status())
            if eff == "webspeech":
                if not (self.webspeech is not None and self.webspeech.running):
                    self._webspeech_warmup()
            elif self.webspeech is not None and self.webspeech.proc is not None:
                await self._run_blocking(self.webspeech.shutdown)   # engine switched away: close the browser
            if s.hotkeys.talk_mode == "wake" and (diff & WAKE_STT_FIELDS or self.wake.blocked):
                await self.wake.restart()        # engine / wake word / device changed (or unblocked)
            if self.listener is not None and diff & LISTENER_STT_FIELDS:
                # endpointing / barge-in / device settings changed: restart an armed session quietly
                rearm = self._listen_kind == "armed"
                await self._continuous_disarm(quiet=True)
                if rearm:
                    self._continuous_want = True
                    await self._continuous_arm()
        if "general" in changed and self.wake.running and not (s.stt.wake_word or "").strip():
            await self.wake.restart()            # the wake word follows the assistant's name
        await self._update_ready()

    async def on_secrets_changed(self, name: str) -> None:
        if name in ("azure_speech_key", "azure_speech_region"):
            self.azure_tts.reset()
            self.speech.reset_notices()
            self._notified = {k for k in self._notified if "azure" not in k}
            self._spawn(self.azure_tts.warmup())
        elif name == "elevenlabs_api_key":
            self.elevenlabs.reset()
            self.speech.reset_notices()
            if self.elevenlabs.key():
                self._spawn(self._refresh_quota())
        await self._update_ready()

    # ================================================================== hotkeys
    def _hotkey_bindings(self) -> dict[str, str]:
        h = self.s.hotkeys
        out = {"talk": h.talk, "stop_speaking": h.stop_speaking, "desktop_capture": h.desktop_capture}
        # one key combination fires one binding, so an extra hotkey never takes Connor's keys
        taken = {normalize_combo(combo): name for name, combo in out.items() if combo}
        self._hotkey_clashes = {}
        for name, (combo, _) in self._extra_hotkeys.items():
            keys = normalize_combo(combo)
            if keys in taken:
                self._hotkey_clashes[name] = taken[keys]
            elif keys:
                out[name], taken[keys] = combo, name
        return out

    def set_hotkey(self, name: str, combo: str, fn: Callable[[bool], None]) -> str:
        """A global hotkey for a feature outside this service, active until remove_hotkey. fn(pressed)
        runs on the event loop, on press and on release; call again to change the keys, with "" for
        none. -> "" or why these keys can't be used."""
        self._extra_hotkeys[name] = (combo, fn)
        self.hotkeys.set_bindings(self._hotkey_bindings())
        return self.hotkey_problem(name)

    def remove_hotkey(self, name: str) -> None:
        if self._extra_hotkeys.pop(name, None) is not None:
            self.hotkeys.set_bindings(self._hotkey_bindings())

    def hotkey_problem(self, name: str) -> str:
        clash = self._hotkey_clashes.get(name)
        if clash:
            what = {"talk": "Connor's talk key", "stop_speaking": "the stop speaking key",
                    "desktop_capture": "the desktop capture key"}.get(clash, "another shortcut")
            return f"These keys are already {what}. Pick others in the Advanced tab, under Bindings."
        return "That key combination isn't valid. Pick another in the Advanced tab, under Bindings." if name in self.hotkeys.errors else ""

    def _on_hotkey(self, name: str, phase: str) -> None:  # keyboard thread
        extra = self._extra_hotkeys.get(name)
        if extra is not None:
            if self.hub.loop is not None:
                self.hub.loop.call_soon_threadsafe(extra[1], phase == "press")
        elif name == "talk":
            (self.talk_pressed if phase == "press" else self.talk_released)()
        elif phase != "press":
            return
        elif name == "stop_speaking":
            self.player.clear()
            self._in_loop(self.stop_speaking)
        elif name == "desktop_capture":
            self._in_loop(self._desktop_capture)

    async def _desktop_capture(self) -> None:
        h = self.hub.handlers.get("capture.desktop")
        if h is None:
            await self._notify_once("no-capture", "Desktop capture unavailable",
                                    "capture.desktop is not registered yet", "info")
            return
        try:
            r = h({}, None)
            if inspect.isawaitable(r):
                await r
        except Exception as e:
            log.exception("capture.desktop failed")
            await self._notify("Desktop capture failed", str(e), "error")

    def _on_hotkey_recorded(self, combo: str) -> None:  # keyboard thread
        self.hub.emit_threadsafe("hotkey.recorded", {"combo": combo})

    # ================================================================== commands
    def _register_commands(self) -> None:
        hub = self.hub

        @hub.command("ptt.start")
        def _ptt_start(data, client):
            self.ptt_start()
            return {"ok": True}

        @hub.command("ptt.stop")
        def _ptt_stop(data, client):
            self.ptt_stop()
            return {"ok": True}

        @hub.command("ptt.toggle")
        def _ptt_toggle(data, client):
            self.ptt_toggle()
            return {"ok": True, "listening": self._want_listen}

        @hub.command("talk.press")
        def _talk_press(data, client):
            self.talk_pressed()
            return {"ok": True, "mode": self.s.hotkeys.talk_mode}

        @hub.command("talk.release")
        def _talk_release(data, client):
            self.talk_released()
            return {"ok": True, "mode": self.s.hotkeys.talk_mode}

        @hub.command("listen.start")
        def _listen_start(data, client):
            self.listen_start()
            return {"ok": True, "continuous": True}

        @hub.command("listen.stop")
        def _listen_stop(data, client):
            self.listen_stop()
            return {"ok": True, "continuous": False}

        @hub.command("stt.words")
        def _stt_words(data, client):
            """Custom words actually applied: {custom, auto, apps, auto_enabled, words, hotwords}."""
            s = self.s
            on = s.stt.custom_words_auto
            apps = self.app_words() if on else []
            bias = self.module_bias() if on else []
            names = self.module_names() if on else []
            words = collect_words(s, apps, bias, names)
            return {"custom": list(s.stt.custom_words), "auto": auto_words(s, apps, bias, names),
                    "apps": apps, "music": bias, "bias": bias, "modules": names,
                    "auto_enabled": s.stt.custom_words_auto, "words": words,
                    "hotwords": whisper_hotwords(words)}

        @hub.command("wake.status")
        def _wake_status(data, client):
            g = self.wake.gate
            return {"enabled": self.s.hotkeys.talk_mode == "wake", "running": self.wake.running,
                    "state": self.hub.state.get("wake", "off"), "wake_word": self.wake.wake_word(),
                    "engine": self.wake.engine(), "prompt_engine": self.wake.prompt_engine(),
                    "blocked": self.wake.check_allowed(), "armed": bool(g and g.armed),
                    "detector": "microwakeword" if self.wake.detecting else "transcription",
                    "detector_note": self.wake.detector_note}

        @hub.command("stt.usage")
        def _stt_usage(data, client):
            return self.azure_usage.snapshot()

        @hub.command("webspeech.status")
        def _webspeech_status(data, client):
            st = self._webspeech_host().status()
            st["installing"] = bool(self._ws_install_task is not None and not self._ws_install_task.done())
            st["selected"] = self.s.stt.engine == "webspeech"
            from .stt_webspeech import language_for
            st["language"] = language_for(self.s.stt)
            return st

        @hub.command("webspeech.install")
        async def _webspeech_install(data, client):
            return await self._webspeech_install()

        @hub.command("parakeet.status")
        def _parakeet_status(data, client):
            return self.parakeet_status()

        @hub.command("parakeet.install")
        async def _parakeet_install(data, client):
            return await self._parakeet_install()

        @hub.command("parakeet_gpu.status")
        def _parakeet_gpu_status(data, client):
            return self.pgpu.status()

        @hub.command("parakeet_gpu.install")
        async def _parakeet_gpu_install(data, client):
            return await self.pgpu.install()

        @hub.command("kokoro.status")
        def _kokoro_status(data, client):
            return self.kokoro_status()

        @hub.command("kokoro.install")
        async def _kokoro_install(data, client):
            return await self._kokoro_job("install")

        @hub.command("kokoro.remove")
        async def _kokoro_remove(data, client):
            return await self._kokoro_job("remove")

        @hub.command("pocket.status")
        def _pocket_status(data, client):
            return self.pocket_status()

        @hub.command("pocket.install")
        async def _pocket_install(data, client):
            return await self._pocket_job("install")

        @hub.command("pocket.remove")
        async def _pocket_remove(data, client):
            return await self._pocket_job("remove")

        @hub.command("voicepacks.list")
        def _voicepacks_list(data, client):
            return self.voicepacks_list()

        @hub.command("voicepacks.inspect")
        async def _voicepacks_inspect(data, client):
            """What the import confirmation shows (name, engine, size, whether it exists), before anything is copied."""
            try:
                return {"ok": True, **await self._run_blocking(lambda: voicepack.inspect(str(data.get("path") or "")))}
            except voicepack.VoicePackError as e:
                return {"ok": False, "error": str(e)}

        @hub.command("voicepacks.import")
        async def _voicepacks_import(data, client):
            if self._vp_busy:
                return {"ok": False, "error": "Another voice is being imported. Wait for it to finish."}
            path, replace = str(data.get("path") or ""), bool(data.get("replace"))
            self._vp_busy = True
            try:
                pack = await self._run_blocking(lambda: voicepack.import_folder(path, replace=replace))
            except voicepack.VoicePackExists as e:
                return {"ok": False, "exists": True, "id": e.pack.id, "name": e.pack.name, "error": str(e)}
            except voicepack.VoicePackError as e:
                return {"ok": False, "error": str(e)}
            finally:
                self._vp_busy = False
            await self._voicepacks_changed()
            return {"ok": True, "voice": pack.to_row()}

        @hub.command("voicepacks.remove")
        async def _voicepacks_remove(data, client):
            try:
                gone = await self._run_blocking(lambda: voicepack.remove(str(data.get("id") or "")))
            except voicepack.VoicePackError as e:
                return {"ok": False, "error": str(e)}
            await self._voicepacks_changed()
            return {"ok": True, "removed": gone}

        @hub.command("gptsovits.status")
        def _gptsovits_status(data, client):
            return self.gptsovits_status()

        @hub.command("gptsovits.install")
        async def _gptsovits_install(data, client):
            return await self._gptsovits_job("install")

        @hub.command("gptsovits.remove")
        async def _gptsovits_remove(data, client):
            return await self._gptsovits_job("remove")

        @hub.command("gptsovits.use_existing")
        async def _gptsovits_use_existing(data, client):
            return await self._gptsovits_use(str(data.get("path") or ""))

        @hub.command("tts.status")
        def _tts_status_cmd(data, client):
            return self.tts_status()

        @hub.command("tts.stop")
        async def _tts_stop(data, client):
            await self.stop_speaking()
            return {"ok": True}

        @hub.command("tts.speak")
        async def _tts_speak(data, client):
            text = str(data.get("text") or "").strip()
            if not text:
                return {"ok": False, "spoken": False, "error": "empty text"}
            if not self.s.tts.enabled:
                return {"ok": True, "spoken": False, "reason": "TTS disabled in settings"}
            provider, reason = self.speech.decide(len(text))
            if provider is None:
                why = self._tts_unavailable_reason()
                await self._notify_once("tts-none", "Speech output unavailable", why + " - text only.")
                return {"ok": True, "spoken": False, "reason": why}
            await self.say(text)
            return {"ok": True, "spoken": True, "provider": provider, "note": reason}

        @hub.command("voices.list")
        async def _voices_list(data, client):
            prov = data.get("provider") or self.s.tts.provider
            p = self.tts_providers.get(prov)
            if p is None:
                return {"voices": [], "provider": prov, "error": f"unknown provider {prov!r}"}
            out: dict[str, Any] = {"provider": prov}
            try:
                out["voices"] = await p.list_voices(bool(data.get("refresh")))
            except TTSError as e:
                out.update(voices=[], error=str(e))
                return out
            except Exception as e:
                log.exception("voices.list failed")
                out.update(voices=[], error=f"{type(e).__name__}: {e}")
                return out
            if prov == "elevenlabs":
                try:
                    models = await self.elevenlabs.list_models()
                    out["models"] = models
                    ids = {m["id"] for m in models}
                    if self.s.tts.elevenlabs_model not in ids:
                        out["model_warning"] = (f"model {self.s.tts.elevenlabs_model!r} is not offered "
                                                f"any more; choose one of {sorted(ids)}")
                except Exception as e:
                    out["models_error"] = str(e)
                if self.elevenlabs.quota:
                    out["quota"] = self.elevenlabs.quota
            return out

        @hub.command("voices.preview")
        async def _voices_preview(data, client):
            prov = data.get("provider") or self.s.tts.provider
            voice = data.get("voice_id") or ""
            text = (data.get("text") or "").strip()
            style = data.get("style") or ""
            if not voice:
                return {"ok": False, "error": "voice_id required"}
            p = self.tts_providers.get(prov)
            if p is None:
                return {"ok": False, "error": f"unknown provider {prov!r}"}
            if prov == "gptsovits":                  # it starts when it is wanted: Try waits for it
                await self.gsv.ensure_ready()
            if prov == "pocket":                     # the same: a reply would go to the fallback voice meanwhile
                await self.pocket.warmup()
            if not p.available():
                return {"ok": False, "error": p.unavailable_reason or f"{prov} unavailable"}
            if prov == "elevenlabs" and not text:
                ok = await self._play_el_preview_url(voice)
                if ok:
                    return {"ok": True, "source": "preview_url"}
            if not text:
                text = f"Hi, I'm {self.s.general.assistant_name}. This is how I sound."
            await self.speech.preview(prov, voice, text, style)
            return {"ok": True, "source": "synthesized"}

        @hub.command("audio.devices")
        async def _audio_devices(data, client):
            devs = await asyncio.get_running_loop().run_in_executor(None, list_devices)
            devs["selected"] = {"input": self.s.stt.input_device, "output": self.s.tts.output_device}
            return devs

        @hub.command("voice.devices.refresh")
        async def _devices_refresh(data, client):
            return await self.refresh_devices()

        @hub.command("voice.devices.check")
        async def _devices_check(data, client):
            return await self.check_devices()

        @hub.command("hotkey.record.start")
        def _rec_start(data, client):
            self.hotkeys.record(True)
            return {"ok": True}

        @hub.command("hotkey.record.cancel")
        def _rec_cancel(data, client):
            self.hotkeys.record(False)
            return {"ok": True}

    def _tts_unavailable_reason(self) -> str:
        tts = self.s.tts
        reasons = []
        if tts.provider == "elevenlabs":
            reasons.append(self.elevenlabs.unavailable_reason or
                           ("no ElevenLabs voice selected" if not tts.elevenlabs_voice_id else ""))
        if tts.provider in ("pocket", "gptsovits"):
            reasons.append(voicepack.unusable_reason(getattr(tts, f"{tts.provider}_voice"), tts.provider))
        if tts.provider == "gptsovits":
            reasons.append(self.gsv.unavailable_reason)
        reasons.append(self.azure_tts.unavailable_reason)
        if tts.provider == "pocket":
            reasons.append(self.pocket.unavailable_reason)
        reasons.append(self.kokoro.unavailable_reason)
        reasons.append(self.sapi.unavailable_reason)
        return "; ".join(r for r in reasons if r) or "no TTS provider available"

    async def _play_el_preview_url(self, voice_id: str) -> bool:
        try:
            voices = await self.elevenlabs.list_voices()
            v = next((x for x in voices if x["id"] == voice_id), None)
            if not v or not v.get("preview_url"):
                return False
            mp3 = await self.elevenlabs.fetch_preview(v["preview_url"])
            import miniaudio
            snd = await asyncio.get_running_loop().run_in_executor(
                None, lambda: miniaudio.decode(mp3, output_format=miniaudio.SampleFormat.SIGNED16,
                                               nchannels=1, sample_rate=44100))
            self.speech.stop_now()
            self.player.enqueue(snd.samples.tobytes(), 44100)
            self.speech._update_speaking()
            return True
        except Exception as e:
            log.info("elevenlabs preview_url playback failed: %s", e)
            return False


def create(core) -> VoiceService:
    return VoiceService(core)
