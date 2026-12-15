"""Words on the screen while the owner talks, on the Parakeet GPU engine (`stt.parakeet_gpu_preview`).

Parakeet has no partial results, so this decodes the newest TAIL_S of the speech again about once a second and
publishes the text as `stt.partial`. It's a look, nothing more: the text Connor acts on always comes from the normal
final decode of the whole recording, which knows nothing about any of this.

GPU only. The CPU engine needs 1.1 s of CPU per decode and Whisper isn't measured, so neither is offered
(data/research/parakeet-gpu.md).

What keeps it cheap:
  * no timer: `tick` is driven by the audio of a segment that's open, so nobody talking means nothing runs;
  * one decode at a time, and a tick that finds one running is skipped, never queued;
  * no new speech since the last look means no decode;
  * TAIL_S caps the audio, so long speech costs the same. The text then shows the newest words only.

What keeps it out of the way (ParakeetGpu.peek, ParakeetGpuEngine.preview): it uses a server that's already up and
never starts, replaces or wakes one, it doesn't count as use, so the idle unload still comes, and a failure is
never reported as the engine failing. A failed look ends the previews of that segment, and that's all. A final
waits for at most one look, and PREVIEW_TIMEOUT_S bounds that one.

Privacy: nothing begins here on its own. A talk path calls `begin` for a segment it knows may be shown, and voice
activation does that only after the wake (WakeMode._make_listener). Every text goes through the caller's `shown`
before anything sees it, and the raw text ends there. Text is never logged.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import TYPE_CHECKING, Awaitable, Callable

import numpy as np

from . import tuning

if TYPE_CHECKING:  # pragma: no cover
    from .service import VoiceService

log = logging.getLogger(__name__)

TAIL_S = 12.0                 # the newest speech that gets decoded
MIN_INTERVAL_MS = 300.0       # the interval can't turn this into a decode per audio block

Read = Callable[[float], "tuple[np.ndarray, float] | None"]   # (newest audio, speech so far in s), None: not now
Shown = Callable[[str], "str | None"]                         # raw text -> what may be shown


class LivePreview:
    """One segment at a time. begin, end and tick come from audio threads, the result lands on the event loop."""

    def __init__(self, svc: "VoiceService", publish: Callable[[str], Awaitable[None]]) -> None:
        self.svc = svc
        self.publish = publish
        self._lock = threading.Lock()
        self._seg = 0                         # counts segments: a result from an older one is dropped
        self._shown: Shown | None = None      # set while the open segment may be previewed
        self._busy = False                    # a decode is running: the next tick is skipped
        self._every_ms = 1000.0
        self._waited_ms = 0.0
        self._heard_s = 0.0

    def wanted(self) -> bool:
        return bool(self.svc.s.stt.parakeet_gpu_preview) and self.svc._effective_engine() == "parakeet_gpu"

    def begin(self, shown: Shown) -> None:
        """A segment that may be shown has opened."""
        on = self.wanted()
        every = max(MIN_INTERVAL_MS, tuning.PREVIEW_INTERVAL_MS)
        with self._lock:
            self._seg += 1
            self._shown = shown if on else None
            self._every_ms, self._waited_ms, self._heard_s = every, 0.0, 0.0

    def end(self) -> None:
        """It's over: nothing starts for it now, and a result still on its way goes nowhere."""
        with self._lock:
            self._seg += 1
            self._shown = None

    def tick(self, ms: float, read: Read) -> None:
        """`ms` more audio went by, on the thread that owns what `read` reads. This runs per audio block."""
        if self._shown is None:
            return
        self._waited_ms += ms
        if self._waited_ms < self._every_ms:
            return
        self._waited_ms = 0.0
        loop = self.svc.hub.loop
        if self._busy or loop is None or not self.wanted() or not self.svc.pgpu.loaded or self.svc.mic_reserved():
            return
        got = read(TAIL_S)
        if got is None or got[0] is None or got[1] <= self._heard_s:
            return
        audio, speech_s = got
        with self._lock:
            shown, seg = self._shown, self._seg
            if shown is None:
                return
            self._busy, self._heard_s = True, speech_s
        speech_s = min(speech_s, len(audio) / 16000)
        loop.call_soon_threadsafe(lambda: self.svc._spawn(self._decode(seg, audio, speech_s, shown)))

    def _look(self, seg: int, audio: np.ndarray, speech_s: float) -> str | None:
        """Worker thread. The segment may have ended while this waited for one."""
        return self.svc.pgpu.peek(audio, private=True, speech_s=speech_s) if seg == self._seg else None

    async def _decode(self, seg: int, audio: np.ndarray, speech_s: float, shown: Shown) -> None:
        try:
            raw = await asyncio.get_running_loop().run_in_executor(None, self._look, seg, audio, speech_s)
            if raw and seg == self._seg:
                text = shown(raw)
                raw = None                    # raw text ends here
                if text:
                    await self.publish(text)
        except Exception as e:
            log.info("live preview stopped for this speech: %s", type(e).__name__)
            with self._lock:
                if seg == self._seg:
                    self._shown = None
        finally:
            self._busy = False
