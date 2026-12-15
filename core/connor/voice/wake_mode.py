"""Voice-activated ("wake") listening: always listening, but Connor only hears what comes
after the wake word.

    raw recognizer text ──► WakeGate ──► post-wake text ──► stt.final / agent / UI
                              (privacy boundary: nothing else ever sees raw text)

Wake detection always runs on a local/free engine:
  * "whisper", "parakeet", "parakeet_gpu": an always-open mic + local VAD (ContinuousListener, never one-shot);
    each speech segment is transcribed locally in private mode (text never logged) and fed to
    the gate.
  * streaming engines (e.g. a browser speech engine): they own the mic and feed their
    results through `ingest(text, final)` - the same gate.

`stt.wake_detector = "microwakeword"` replaces all of that with a small model (wake_detector.py) on
the same local listener. It fires the wake by itself, with no transcript to confirm it. Nothing is
transcribed until it fires: a segment that isn't a request is dropped unheard in `utterance`, and at
the wake the listener forgets all audio but a short tail, so speech before the wake never reaches an
engine, even in one breath with the request. The request then goes to the engine chosen for it, and
that can be Azure: there's no confirm step, so a false wake sends whatever is said next there too, and
the Voice tab says so. It's also the one way to run on `stt.engine = "azure"`, where Azure hears only
the request. Any other wake word, or a detector that can't load or fails, falls back to transcription
with a notice. On Azure there's nothing to fall back to, so voice activation is blocked instead.

The live preview on Parakeet GPU (live_preview.py) looks only at audio known to come after the wake: from
`_seg_prompt` on, so after the detector fired and the listener cut what came before, or in a segment that began
inside the follow-up window. A one-breath segment on transcription detection is unknown until its final passes the
gate, so it gets no preview. Each text passes `authorized(final=False)` and the echo filter in `_preview_text`.

The request after the wake word is recognized by `settings.stt.wake_prompt_engine`:
  * "same": the wake engine's own post-wake text.
  * "azure": Azure Speech, but ONLY for audio after the wake word:
      - wake word + request in one segment (local engine): word timestamps locate the end of
        the wake word; Azure gets just the samples after it (one-shot);
      - bare wake word, request in the follow-up window: the next segment is streamed to
        Azure live (it starts after the wake word by construction);
      - streaming engine: after a bare wake word an Azure capture opens on the STT mic for
        the follow-up request; a request said in the same breath as the wake word is taken
        from the streaming engine (its start is already spoken before Azure could open).
    Azure failing (no key, network, quota) -> the local text is used, with a one-time notice.
    A recognizer/config is prepared in advance (no session, no audio) to cut startup time.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

import numpy as np

from . import azure_common, tuning, wake_detector
from ..config import LOCAL_ENGINES
from .continuous import ContinuousListener, ListenerCallbacks, UtteranceInfo
from .stt_whisper import audio_cut_after
from .vad import WINDOW_MS, is_echo_text
from .wake_gate import GateOutput, WakeGate

if TYPE_CHECKING:  # pragma: no cover
    from .service import VoiceService

log = logging.getLogger(__name__)

SR = 16000
AZURE_PROMPT_TIMEOUT_S = 10.0       # finishing an Azure prompt session
STREAM_FALLBACK_WAIT_S = 3.0        # streaming engine: wait this long for the other result
BLOCKED_MSG = ("Transcription listens all the time, so on Azure it would bill every second. Set Detection "
               "method to microWakeWord, which listens on this PC, or pick a local speech engine or the "
               "browser engine, with \"Recognize the request with: Azure\".")
BLOCKED_NO_KEY = "Azure has no key yet. Add one in the Keys tab, or pick a local speech engine."
BLOCKED_WORD = 'The microWakeWord model only knows "Connor" and "Hey Connor", so "{word}" needs a local speech engine.'
BLOCKED_DETECTOR = "microWakeWord isn't working, and Azure can't listen all the time. Pick a local speech engine."
DETECTOR_TITLE = "Wake word: using Transcription"


def _azure_session_cls():
    from . import stt_azure            # looked up at call time (tests replace the class)
    return stt_azure.AzureSTTSession


class WakeMode:
    def __init__(self, svc: "VoiceService"):
        self.svc = svc
        self.gate: WakeGate | None = None
        self.listener: ContinuousListener | None = None
        self.running = False
        self.blocked = ""
        self._prepared = None              # AzureSTTSession built ahead (not started)
        self._live = None                  # (session, start future) streaming the current prompt segment
        self._seg_prompt = False           # current segment began inside the follow-up window
        self._expiry: asyncio.TimerHandle | None = None
        self._capture: ContinuousListener | None = None     # streaming engine + Azure prompt
        self._cap_live = None
        self._cap_heard = False
        self._cap_result: asyncio.Future | None = None
        self._fallback: tuple[str, str] | None = None        # (post-wake text, engine) from the streaming engine
        self._lock = asyncio.Lock()
        self.detector_factory = wake_detector.WakeDetector   # tests: replace it
        self.detecting = False                               # microWakeWord is what's listening now
        self.detector_note = ""                              # why it isn't, or what it changes
        self.detector_error = ""                             # it failed: transcription until the settings change

    # ------------------------------------------------------------------ settings
    @property
    def s(self):
        return self.svc.s

    def wake_word(self) -> str:
        return (self.s.stt.wake_word or "").strip() or (self.s.general.assistant_name or "").strip() or "Connor"

    def engine(self) -> str:
        return str(self.s.stt.engine)

    def check_allowed(self) -> str:
        """"" when wake mode may run with the current engine, else the reason. Azure can't be what
        listens: only the detector can, on this PC, with Azure hearing the request alone."""
        if self.engine() != "azure":
            return ""
        if self.s.stt.wake_detector != "microwakeword":
            return BLOCKED_MSG
        if not wake_detector.covers(self.wake_word()):
            return BLOCKED_WORD.format(word=self.wake_word())
        if self.detector_error:
            return BLOCKED_DETECTOR
        return "" if azure_common.have_creds() else BLOCKED_NO_KEY

    def prompt_engine(self) -> str:
        if self.engine() == "azure":
            return "azure"
        return "azure" if (getattr(self.s.stt, "wake_prompt_engine", "same") == "azure"
                           and azure_common.have_creds()) else "same"

    # ------------------------------------------------------------------ the wake detector
    def detector_problem(self) -> str:
        """Why microWakeWord can't listen with these settings. "" = it can."""
        word = self.wake_word()
        if not wake_detector.covers(word):
            return f'The microWakeWord model only knows "Connor" and "Hey Connor", so "{word}" stays on Transcription.'
        return self.detector_error

    async def _open_detector(self):
        """The detector to listen with, or None for transcription, with a notice when that's a fallback."""
        self.detecting, self.detector_note = False, ""
        if self.s.stt.wake_detector != "microwakeword":
            return None
        why, det = self.detector_problem(), None
        if not why:
            cutoff = self.s.stt.wake_cutoff
            try:
                det = await self.svc._run_blocking(lambda: self.detector_factory(cutoff))
            except Exception as e:
                log.warning("microWakeWord failed to load: %s", type(e).__name__)
                why = self.detector_error = "microWakeWord couldn't load, so the wake word stays on Transcription."
        if det is None:
            if self.engine() != "azure":                    # on Azure, start() blocks instead
                self.detector_note = why
                await self.svc._notify_once(f"wake-detector:{why}", DETECTOR_TITLE, why)
            return None
        self.svc._notified = {k for k in self.svc._notified if not k.startswith("wake-detector:")}
        self.detecting = True
        return det

    async def _publish_detector(self) -> None:
        await self.svc.hub.set_state(wake_detector="microwakeword" if self.detecting else "transcription",
                                     wake_note=self.detector_note)

    # ------------------------------------------------------------------ lifecycle
    async def _block(self, why: str) -> bool:
        self.blocked = why
        await self.svc.hub.set_state(wake="blocked", listening=False, continuous=False, hearing=False, wake_note=why)
        await self.svc._notify_once(f"wake-blocked:{why}", "Voice activation unavailable", why)
        return False

    async def start(self, open_mic: bool = True) -> bool:
        async with self._lock:
            if self.running:
                return True
            self.blocked = self.check_allowed()
            if self.blocked:
                return await self._block(self.blocked)
            detector = await self._open_detector()
            if self.engine() == "azure" and not self.detecting:   # it couldn't load
                return await self._block(self.check_allowed() or BLOCKED_DETECTOR)
            if self.s.stt.wake_prompt_engine == "azure" and not azure_common.have_creds():
                await self.svc._notify_once("wake-azure-nokey", "Azure not configured",
                                            "Requests after the wake word use the local engine until an "
                                            "Azure Speech key is set.")
            self.gate = WakeGate(self.wake_word(), tuning.WAKE_FOLLOW_S)
            # streaming engine with its own always-on listener (browser engine) -> ingest();
            # the browser engine falls back to Whisper when it isn't installed. With a detector the
            # local listener takes its place, and the browser only ever hears the request.
            stream = self.svc.make_stream_listener() if hasattr(self.svc, "make_stream_listener") \
                and not self.detecting else None
            if stream is not None or self.detecting or self.engine() in (*LOCAL_ENGINES, "webspeech"):
                if stream is None and self.svc._effective_engine() not in ("webspeech", "azure"):
                    self.svc._start_stt_load()
                lst = stream if stream is not None else self._make_listener(detector)
                try:
                    await self.svc._run_blocking(lambda: lst.start(open_mic=open_mic))
                except Exception as e:
                    log.exception("voice activation: microphone failed")
                    await self.svc._notify("Microphone unavailable", str(e), "error")
                    self.gate = None
                    self.detecting = False
                    return False
                self.listener = lst
            self.running = True
            await self._publish_detector()
            await self._state_waiting()
            self._prepare_azure()
            log.info("voice activation on (engine %s, request engine %s, wake by %s)", self.engine(),
                     self.prompt_engine(), "microWakeWord" if self.detecting else "transcription")
            return True

    async def stop(self) -> None:
        async with self._lock:
            if not self.running and self.listener is None:
                await self.svc.hub.set_state(wake="off")
                return
            self.running = False
            lst, self.listener = self.listener, None
            self.svc.preview.end()
            self._abort_live()
            await self._close_capture()
            if self._expiry:
                self._expiry.cancel()
            self.gate = None
            self.detecting = False
            self._prepared = None
            if lst is not None:
                await self.svc._run_blocking(lst.stop)
            await self.svc.hub.set_state(wake="off", listening=False, continuous=False, hearing=False)
            log.info("voice activation off")

    async def restart(self) -> None:
        await self.stop()
        await self.start()

    # ------------------------------------------------------------------ state / cues
    async def _state_waiting(self) -> None:
        await self.svc.hub.set_state(wake="waiting", listening=False, continuous=False, hearing=False)

    async def _activated(self) -> None:
        """Wake word heard (or talk pressed): LED green, listening cue."""
        await self.svc.hub.set_state(wake="active", listening=True, continuous=True)
        self.svc.player.clear()
        self.svc.speech.stop_now()
        self.svc._cancel_thinking("user")
        self.svc.play_earcon("listen_start")

    def _schedule_expiry(self) -> None:
        loop = self.svc.hub.loop
        if loop is None or self.gate is None:
            return
        if self._expiry:
            self._expiry.cancel()
        self._expiry = loop.call_later(self.gate.follow_s + 0.2, lambda: self.svc._spawn(self._check_expiry()))

    async def _check_expiry(self) -> None:
        g = self.gate
        if g is None or not self.running:
            return
        if g.expired():
            await self._close_capture()
            await self._state_waiting()
            self.svc.play_earcon("continuous_off")
        elif g.armed:
            self._schedule_expiry()

    async def activate(self) -> None:
        """Talk button / hotkey in wake mode: skip the wake word, the next utterance is the request."""
        if not self.running or self.gate is None:
            return
        self.gate.arm()
        if self.detecting and not self._seg_prompt and self.listener is not None:
            self.listener.open_request()
        await self._activated()
        self._schedule_expiry()
        if self.engine() not in LOCAL_ENGINES and self.prompt_engine() == "azure" and not self.detecting:
            await self._open_capture()

    async def _detected(self) -> None:
        """The detector fired. From here on it's a wake word heard, with the same cue, and a bare wake
        word's window: if nothing follows, the expiry closes it and no turn starts."""
        if self.running and self.gate is not None:
            await self._activated()
            self._schedule_expiry()

    # ------------------------------------------------------------------ local wake engines
    def _make_listener(self, detector=None) -> ContinuousListener:
        loop = self.svc.hub.loop
        assert loop is not None

        def on_loop(fn, *a):
            loop.call_soon_threadsafe(fn, *a)

        def seg_start(preroll: np.ndarray, overlapped: bool) -> None:
            # Only a segment that STARTS inside the follow-up window (after a bare wake word)
            # is a request from its first sample on. Anything else is unknown until gated.
            g = self.gate
            self._seg_prompt = bool(g is not None and g.hold())
            if self._seg_prompt:
                on_loop(self.svc._cancel_thinking, "user")
                if self.prompt_engine() == "azure":
                    self._live = self._open_azure(preroll, live_partials=True)
                else:
                    self.svc.preview.begin(self._preview_text)

        def seg_audio(w: np.ndarray) -> None:
            live = self._live
            if live is not None:
                live[0].push(w)
            self.svc.preview.tick(WINDOW_MS, preview_audio)

        def preview_audio(seconds: float):
            g = self.gate                                   # a final just before this could have closed it
            return lst.preview_audio(seconds) if self._seg_prompt and g is not None and g.armed else None

        def utterance(info: UtteranceInfo) -> None:
            self.svc.preview.end()
            live, self._live = self._live, None
            prompt, self._seg_prompt = self._seg_prompt, False
            if detector is not None and not prompt:
                return                                      # nobody woke Connor: this audio goes nowhere
            ended = time.perf_counter() - (info.segment.closed_s - info.segment.end_s)
            on_loop(lambda: self.svc._spawn(self._on_segment(info, live, prompt, ended)))

        def discard(reason: str) -> None:
            self.svc.preview.end()
            self._abort_live()
            if self._seg_prompt:
                self._seg_prompt = False
                on_loop(self._reopen_window)

        def hearing(h: bool) -> None:
            # pre-wake speech never reaches the hub - not even the fact that someone talks
            g = self.gate
            armed = bool(g is not None and g.armed)
            if not h or armed:
                self.svc.hub.set_state_threadsafe(hearing=h and armed)

        def error(msg: str) -> None:
            on_loop(lambda: self.svc._spawn(self.svc._notify("Listening error", msg, "error")))

        def detected() -> bool:
            g = self.gate
            if g is None or not self.running or g.armed:
                return False                                # already listening for a request
            g.arm()
            log.info("voice activation: wake detected")
            on_loop(lambda: self.svc._spawn(self._detected()))
            return True

        def request_open(in_segment: bool) -> None:
            # the segment already open is the request from here on (what came before it was cut away)
            g = self.gate
            if in_segment and g is not None and g.hold():
                self._seg_prompt = True
                self.svc.hub.set_state_threadsafe(hearing=True)
                on_loop(self.svc._cancel_thinking, "user")
                if self.prompt_engine() != "azure":
                    self.svc.preview.begin(self._preview_text)

        def detector_failed() -> None:
            self.detector_error = "microWakeWord stopped working, so the wake word stays on Transcription."
            on_loop(lambda: self.svc._spawn(self.restart()))

        cbs = ListenerCallbacks(on_segment_start=seg_start, on_segment_audio=seg_audio,
                                on_utterance=utterance, on_discard=discard, on_hearing=hearing,
                                on_barge_in=lambda: None, on_error=error, on_detected=detected,
                                on_request_open=request_open, on_detector_failed=detector_failed)
        lst = ContinuousListener(
            self.s.stt, cbs, tts_speaking=lambda: self.svc.player.busy,
            output_level=self.svc.player.output_level, one_shot=False, idle_off_s=0.0,
            deaf=self.svc.mic_reserved, mic_factory=self.svc._mic_factory_for_stream(), detector=detector)
        # talking over Connor needs the wake word too: barge-in only lets the segment through
        # the echo guard, it never stops speech by itself (the gate decides)
        lst.barge_enabled = bool(self.s.stt.barge_in)
        return lst

    def _preview_text(self, raw: str) -> str | None:
        """What a live preview may show of audio known to be after the wake. As _azure_partial, and as the final
        does, it drops an echo of Connor's own speech. On the loop."""
        g = self.gate
        if g is None or not self.running or not g.armed:
            return None
        out = g.authorized(raw, final=False)
        raw = None                                          # noqa: F841 - raw text ends here
        if out is None or is_echo_text(out.text, self.svc.speech.recent_spoken(10.0)):
            return None
        return out.text

    def _reopen_window(self) -> None:
        g = self.gate
        if g is not None and g.armed:
            g.feed("", final=True)          # keep the follow-up window open after a dropped segment
            self._schedule_expiry()

    async def _whisper_raw(self, seg, words: bool):
        """Local, private transcription of a Silero segment, on the engine in use: (raw text, word
        timestamps, engine). Never logged; on Whisper the static dictionary is the only prompt (no
        earlier transcript is ever passed back in). Parakeet takes no prompt, and hands over to
        the next engine when it can't run: from the GPU to the CPU, then to Whisper."""
        speech_s = seg.speech_ms / 1000
        eff = self.svc._effective_engine()
        if eff == "webspeech":                              # only with a detector: this is the request alone
            text, used = await self.svc._transcribe("webspeech", seg.audio, speech_s=speech_s)
            return text, None, used
        if eff == "parakeet_gpu":
            r = await self.svc.pgpu.decode(seg.audio, private=True, words=words, speech_s=speech_s)
            if r is not None:
                return r.text or "", (r.words if words else None), "parakeet_gpu"
            eff = self.svc._effective_engine()
        if eff == "parakeet":
            r = await self.svc._parakeet_decode(seg.audio, private=True, words=words, speech_s=speech_s)
            if r is not None:
                return r.text or "", (r.words if words else None), "parakeet"
        w = await self.svc._ensure_whisper()
        if w is None:
            return "", None, "whisper"
        from .vocab import whisper_hotwords
        hot = whisper_hotwords(self.svc.vocab_words())
        r = await asyncio.get_running_loop().run_in_executor(
            None, lambda: w.transcribe(seg.audio, self.s.stt.language or None, hot, private=True, words=words,
                                       vad=False, speech_s=speech_s))
        return r.text or "", (r.words if words else None), "whisper"

    async def _on_segment(self, info: UtteranceInfo, live, prompt: bool, ended: float) -> None:
        g = self.gate
        if g is None or not self.running:
            self._abort(live)
            return
        try:
            seg = info.segment
            text, used = "", "whisper"
            if prompt and live is not None:
                # follow-up segment streamed to Azure from its first sample (after the wake word)
                text, used = await self._finish_azure(live), "azure"
                if not text and self.engine() != "azure":
                    text, _, used = await self._whisper_raw(seg, words=False)
                out = g.authorized(text)
                text = out.text if out is not None else ""
            elif prompt and self.engine() == "azure":
                # no local engine here: the listener already cut this segment down to the request
                await self.svc.hub.set_state(wake="active", listening=True, continuous=True)
                text, used = await self._azure_oneshot(seg.audio), "azure"
                out = g.authorized(text)
                text = out.text if out is not None else ""
            else:
                want_words = self.prompt_engine() == "azure"
                raw, words, used = await self._whisper_raw(seg, words=want_words)
                out: GateOutput | None = g.authorized(raw) if prompt else g.feed(raw, final=True)
                raw = None                                   # raw text ends here
                if out is None:
                    words = None
                    if prompt:                               # authorized() closed the gate, and the
                        g.arm()                              # window has to run out to bring Connor back
                        self._schedule_expiry()
                    return
                if out.kind == "wake":
                    words = None
                    await self._activated()
                    self._schedule_expiry()
                    return
                text = out.text
                if want_words:
                    if out.wake_end > 0:
                        cut = audio_cut_after(words or [], out.wake_end)
                        audio = seg.audio[cut:] if cut is not None else None
                    else:
                        audio = seg.audio                    # began after the wake word
                    words = None
                    if audio is not None and len(audio) >= int(0.3 * SR):
                        await self.svc.hub.set_state(wake="active", listening=True, continuous=True)
                        az = await self._azure_oneshot(audio)
                        if az:
                            text, used = az, "azure"
            if not text:
                await self._back_to_waiting()
                return
            if info.check_echo and is_echo_text(text, self.svc.speech.recent_spoken(10.0)):
                log.info("voice activation: dropped an echo of Connor's own speech")
                await self._back_to_waiting()
                return
            await self._deliver(text, used, int((time.perf_counter() - ended) * 1000))
        except Exception as e:
            log.exception("voice activation: segment failed")
            await self._back_to_waiting()
            await self.svc._notify("Speech recognition failed", str(e), "error")

    # ------------------------------------------------------------------ streaming engines
    async def ingest(self, text: str, final: bool, engine: str) -> None:
        """Results of a streaming recognizer (it owns the mic). Everything goes through the
        gate; the raw text is dropped right here."""
        g = self.gate
        if g is None or not self.running:
            return
        out = g.feed(text, final)
        text = None                                         # noqa: F841 - raw text ends here
        if out is None:
            return
        same_breath = out.wake_end > 0                      # wake word in this very utterance
        if out.kind in ("wake", "partial") and same_breath and self.svc.hub.state.get("wake") != "active":
            await self._activated()
            if self.prompt_engine() == "azure":
                await self._open_capture()
        if out.kind == "wake":
            self._schedule_expiry()
            return
        if out.kind == "partial":
            if self._capture is None:                       # with an Azure capture, its partials show
                await self.svc.hub.emit("stt.partial", {"text": out.text})
            return
        # final post-wake text
        if self._capture is not None:
            if same_breath or not self._cap_heard:
                # said in one breath with the wake word: the streaming text is complete
                await self._close_capture()
                await self._deliver(out.text, engine, 0)
            else:
                self._fallback = (out.text, engine)
                self.svc._spawn(self._fallback_after(STREAM_FALLBACK_WAIT_S))
            return
        await self._deliver(out.text, engine, 0)

    async def _fallback_after(self, wait_s: float) -> None:
        fut = self._cap_result
        if fut is not None:
            try:
                await asyncio.wait_for(asyncio.shield(fut), wait_s + AZURE_PROMPT_TIMEOUT_S)
                return                                      # Azure answered (it delivers)
            except Exception:
                pass
        fb, self._fallback = self._fallback, None
        if fb:
            await self._close_capture()
            await self._deliver(fb[0], fb[1], 0)

    async def _open_capture(self) -> None:
        """Streaming engine + Azure prompt: open our own mic (shared mode) now - after the wake
        word - and stream the request to Azure once local VAD hears speech."""
        if self._capture is not None:
            return
        loop = asyncio.get_running_loop()
        self._cap_heard, self._fallback = False, None
        self._cap_result = loop.create_future()

        def on_loop(fn, *a):
            loop.call_soon_threadsafe(fn, *a)

        def seg_start(preroll, overlapped):
            self._cap_heard = True
            if self.gate is not None:
                self.gate.hold()
            self._cap_live = self._open_azure(preroll, live_partials=True)

        def seg_audio(w):
            live = self._cap_live
            if live is not None:
                live[0].push(w)

        def utterance(info):
            live, self._cap_live = self._cap_live, None
            on_loop(lambda: self.svc._spawn(self._capture_done(live)))

        def discard(reason):
            live, self._cap_live = self._cap_live, None
            self._abort(live)

        cbs = ListenerCallbacks(on_segment_start=seg_start, on_segment_audio=seg_audio,
                                on_utterance=utterance, on_discard=discard,
                                on_hearing=lambda h: self.svc.hub.set_state_threadsafe(hearing=h))
        cap = ContinuousListener(self.s.stt, cbs, tts_speaking=lambda: False,
                                 output_level=lambda lb: 0.0, one_shot=True,
                                 idle_off_s=tuning.WAKE_FOLLOW_S,
                                 mic_factory=self.svc._mic_factory_for_stream())
        try:
            await self.svc._run_blocking(cap.start)
            self._capture = cap
        except Exception as e:
            log.warning("voice activation: Azure capture mic failed (%s); using the local engine", e)

    async def _capture_done(self, live) -> None:
        text = await self._finish_azure(live) if live is not None else ""
        await self._close_capture(keep_result=True)
        fut = self._cap_result
        # the capture opened only after the gate armed: everything it recorded is the request
        out = self.gate.authorized(text) if (self.gate is not None and text) else None
        if out is not None and out.kind == "final":
            self._fallback = None
            if fut is not None and not fut.done():
                fut.set_result(True)
            await self._deliver(out.text, "azure", 0)
        elif self._fallback is not None:
            fb, self._fallback = self._fallback, None
            if fut is not None and not fut.done():
                fut.set_result(False)
            await self._deliver(fb[0], fb[1], 0)

    async def _close_capture(self, keep_result: bool = False) -> None:
        cap, self._capture = self._capture, None
        live, self._cap_live = self._cap_live, None
        self._abort(live)
        if cap is not None:
            await self.svc._run_blocking(cap.stop)
        if not keep_result:
            fut, self._cap_result = self._cap_result, None
            if fut is not None and not fut.done():
                fut.cancel()

    # ------------------------------------------------------------------ Azure (post-wake audio only)
    def _prepare_azure(self) -> None:
        """Build the next Azure recognizer ahead of time (no session, no audio)."""
        if not self.running or self.prompt_engine() != "azure" or self._prepared is not None:
            return
        sess = self._new_azure()
        self._prepared = sess
        loop = self.svc.hub.loop
        if loop is not None and hasattr(sess, "prepare"):
            loop.run_in_executor(None, self._safe_prepare, sess)

    @staticmethod
    def _safe_prepare(sess) -> None:
        try:
            sess.prepare()
        except Exception as e:
            log.debug("azure prepare failed: %s", e)

    def _new_azure(self, on_partial=None):
        return _azure_session_cls()(self.s.stt.azure_language, on_partial, phrases=self.svc.vocab_words(),
                                    profanity=self.s.stt.profanity)

    def _take_azure(self, on_partial=None):
        sess, self._prepared = self._prepared, None
        if sess is None:
            sess = self._new_azure(on_partial)
        else:
            sess.on_partial = on_partial
        loop = self.svc.hub.loop
        if loop is not None:
            loop.call_soon_threadsafe(self._prepare_azure)
        return sess

    def _azure_partial(self, text: str) -> None:            # SDK thread
        loop = self.svc.hub.loop
        if loop is None:
            return

        def go():
            # only sessions opened for post-wake audio report partials here
            g = self.gate
            out = g.authorized(text, final=False) if g is not None else None
            if out is not None:
                self.svc.hub.emit_threadsafe("stt.partial", {"text": out.text})
        loop.call_soon_threadsafe(go)

    def _open_azure(self, first: np.ndarray, live_partials: bool):
        """Streaming session for audio that is known to be post-wake. Called from audio threads."""
        sess = self._take_azure(self._azure_partial if live_partials else None)
        sess.push(first)
        loop = self.svc.hub.loop
        fut = asyncio.run_coroutine_threadsafe(self.svc._run_blocking(sess.start), loop)
        return sess, asyncio.wrap_future(fut, loop=loop)

    async def _finish_azure(self, live) -> str:
        sess, start = live
        try:
            await asyncio.wait_for(asyncio.shield(start), 8)
            text = await asyncio.wait_for(self.svc._run_blocking(sess.finish), AZURE_PROMPT_TIMEOUT_S)
            if getattr(sess, "error", None):
                raise RuntimeError(sess.error)
            return (text or "").strip()
        except Exception as e:
            log.warning("voice activation: Azure request failed (%s); using the local result", e)
            title = "Azure unavailable" if self.engine() == "azure" else "Azure unavailable - using the local engine"
            await self.svc._notify_once("wake-azure-fail", title, f"{e}"[:200])
            return ""
        finally:
            await self.svc._record_azure(getattr(sess, "seconds_pushed", 0.0), "wake request")

    async def _azure_oneshot(self, audio: np.ndarray) -> str:
        """Post-wake samples of a segment (already recorded) -> Azure text ("" on failure)."""
        sess = self._take_azure(None)
        sess.push(audio)
        start = asyncio.ensure_future(self.svc._run_blocking(sess.start))
        return await self._finish_azure((sess, start))

    def _abort_live(self) -> None:
        live, self._live = self._live, None
        self._abort(live)

    def _abort(self, live) -> None:
        if live is None:
            return
        try:
            live[0].abort()
        except Exception:
            pass
        self.svc._usage_threadsafe(getattr(live[0], "seconds_pushed", 0.0), "wake request (aborted)")

    # ------------------------------------------------------------------ output (post-gate only)
    async def _back_to_waiting(self) -> None:
        g = self.gate
        if g is not None and g.armed:
            self._schedule_expiry()
            return
        await self._state_waiting()

    async def _deliver(self, text: str, engine: str, ms: int) -> None:
        text = self.svc.post_correct(text.strip())
        if not text:
            await self._back_to_waiting()
            return
        await self._state_waiting()
        self.svc.play_earcon("listen_stop")
        log.info("stt %s (voice activation): %r (%d ms after end of speech)", engine, text, ms)
        await self.svc._deliver_utterance(text, engine, ms, "wake")
