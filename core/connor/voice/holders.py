"""The models VoiceService holds, as `resources.Holder`s: what the status bar lists and `resources.unload` lets go.

Each unload is the one the model's owner already has: Whisper and Parakeet's engine unload (as when the engine setting
changes), Parakeet on the GPU's idle sleep (its light stays on and it comes back by itself), Pocket's and
GPT-SoVITS's worker stop (as for a removal or the idle stop), Kokoro's unload. Nothing here ends a process another way.
A model that is answering right now says so through `busy`, and resources.py refuses it.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..resources import Holder

if TYPE_CHECKING:  # pragma: no cover
    from .service import VoiceService

UNLOADED_FOR_RESOURCES = "unloaded on request"


def _whisper_where(svc: "VoiceService") -> str:
    w = svc.whisper
    device = str(getattr(w, "device", "") or getattr(w, "want_device", "") or "")
    return "cpu" if device.startswith("cpu") else "gpu"


def voice_holders(svc: "VoiceService") -> list[Holder]:
    async def unload_parakeet() -> None:
        await svc._unload_parakeet()

    async def unload_kokoro() -> None:
        svc.kokoro.unload()                      # on the loop: it cancels an asyncio timer
        await svc.hub.emit("kokoro.status", svc.kokoro_status())

    async def unload_pocket() -> None:
        await svc.pocket.stop_worker()           # returns when the process has really ended
        await svc.hub.emit("pocket.status", svc.pocket_status())

    async def unload_gsv() -> None:
        await svc.gsv.stop_server(UNLOADED_FOR_RESOURCES)    # its on_change refreshes the Voice tab

    def talk_key_on(engine: str) -> bool:
        """The Talk key is held with this engine hearing the audio: its model is about to be asked, unloaded or not."""
        sess = svc._ptt
        return bool(sess is not None and getattr(sess, "engine", None) == engine)

    def speaking() -> bool:
        """A reply is being spoken or is queued. Sentences are made while the one before plays, so an engine's own
        counter is 0 between two of them; an unload then would fail the next sentence and move the rest of the
        reply to the fallback voice."""
        return bool(svc.speech.speaking)

    def whisper_busy() -> bool:
        w = svc.whisper
        return bool((w is not None and getattr(w, "busy", False)) or talk_key_on("whisper"))

    return [
        Holder("stt_whisper", "Whisper speech recognition", lambda: _whisper_where(svc),
               lambda: bool(svc.whisper is not None and svc.whisper.ready), svc.unload_whisper, busy=whisper_busy,
               busy_text="It is hearing you right now. Try again in a moment."),
        Holder("stt_parakeet", "Parakeet speech recognition", lambda: "cpu",
               lambda: bool(svc.parakeet is not None and svc.parakeet.ready), unload_parakeet,
               busy=lambda: bool((svc.parakeet is not None and svc.parakeet.busy) or talk_key_on("parakeet")),
               busy_text="It is hearing you right now. Try again in a moment."),
        Holder("stt_parakeet_gpu", "Parakeet GPU speech recognition", lambda: "gpu", lambda: svc.pgpu.loaded,
               svc.pgpu.sleep_now,
               busy=lambda: bool((svc.pgpu.engine is not None and svc.pgpu.engine.busy) or talk_key_on("parakeet_gpu")),
               pid=lambda: svc.pgpu.engine.pid if svc.pgpu.engine is not None else None,
               busy_text="It is hearing you right now. Try again in a moment."),
        Holder("tts_kokoro", "Kokoro voice", lambda: "cpu", lambda: svc.kokoro.loaded, unload_kokoro,
               busy=lambda: bool(svc.kokoro.busy or speaking()),
               busy_text="It is speaking right now. Try again when it has finished."),
        Holder("tts_pocket", "Pocket voices", lambda: "cpu", lambda: svc.pocket.loaded, unload_pocket,
               busy=lambda: bool(svc.pocket.busy or speaking()), pid=lambda: svc.pocket.pid,
               busy_text="It is loading or speaking right now. Try again when it has finished."),
        Holder("tts_gptsovits", "GPT-SoVITS voices", lambda: "gpu", lambda: svc.gsv.loaded, unload_gsv,
               busy=lambda: bool(svc.gsv.busy or speaking()), pid=lambda: svc.gsv.pid,
               busy_text="It is speaking right now. Try again when it has finished."),
    ]
