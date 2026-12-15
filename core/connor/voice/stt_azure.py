"""Azure Speech continuous recognition fed from our own mic capture (push stream)."""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

import numpy as np

from . import azure_common

log = logging.getLogger(__name__)


def float_to_pcm16(x: np.ndarray) -> bytes:
    return (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


class AzureSTTSession:
    """One push-to-talk utterance. start() → push() audio → finish() returns final text.

    on_partial(text) is called from SDK threads with the running transcript."""

    def __init__(self, language: str, on_partial: Callable[[str], None] | None = None,
                 phrases: list[str] | None = None, profanity: str = "masked"):
        self.language = language or "en-US"
        self.profanity = profanity              # settings.stt.profanity
        self.on_partial = on_partial
        self.phrases = list(phrases or [])     # custom words -> Azure phrase list
        self.segments: list[str] = []
        self.error: str | None = None
        self.error_kind: str = ""
        self._stopped = threading.Event()
        self._stream = None
        self._rec = None
        self._pre: list[bytes] = []     # audio pushed before the recognizer exists
        self._lock = threading.Lock()
        self._closed = False
        self._samples = 0

    def prepare(self) -> None:
        """Build config, push stream and recognizer WITHOUT connecting or sending audio (no
        session, nothing billed), so a later start() is quicker. Idempotent."""
        if getattr(self, "_prepared", None) is None:
            self._prepared = self._build()

    def start(self) -> None:
        """Blocking (connects to the service); call from a worker thread."""
        self.prepare()
        stream, rec = self._prepared
        with self._lock:
            self._stream, self._rec = stream, rec
            for b in self._pre:
                stream.write(b)
            self._pre.clear()
            closed = self._closed
        rec.start_continuous_recognition_async().get()
        if closed:
            stream.close()

    def _build(self):
        import azure.cognitiveservices.speech as speechsdk
        cfg = azure_common.speech_config()
        cfg.speech_recognition_language = self.language
        azure_common.apply_profanity(cfg, self.profanity)
        cfg.set_property(speechsdk.PropertyId.SpeechServiceResponse_PostProcessingOption, "TrueText")
        fmt = speechsdk.audio.AudioStreamFormat(samples_per_second=16000, bits_per_sample=16, channels=1)
        stream = speechsdk.audio.PushAudioInputStream(stream_format=fmt)
        rec = speechsdk.SpeechRecognizer(speech_config=cfg,
                                         audio_config=speechsdk.audio.AudioConfig(stream=stream))
        if self.phrases:
            from .vocab import apply_phrase_list
            apply_phrase_list(rec, self.phrases)

        def recognizing(evt):
            if self.on_partial and evt.result.text:
                self.on_partial(" ".join(self.segments + [evt.result.text]).strip())

        def recognized(evt):
            if evt.result.reason == speechsdk.ResultReason.RecognizedSpeech and evt.result.text:
                self.segments.append(evt.result.text)
                if self.on_partial:
                    self.on_partial(" ".join(self.segments))

        def canceled(evt):
            det = evt.cancellation_details if hasattr(evt, "cancellation_details") else evt
            if getattr(det, "reason", None) == speechsdk.CancellationReason.Error:
                self.error_kind, self.error = azure_common.cancellation_kind(det)
            self._stopped.set()

        rec.recognizing.connect(recognizing)
        rec.recognized.connect(recognized)
        rec.canceled.connect(canceled)
        rec.session_stopped.connect(lambda evt: self._stopped.set())
        return stream, rec

    @property
    def seconds_pushed(self) -> float:
        """Audio handed to Azure so far (billing basis)."""
        return self._samples / 16000.0

    def push(self, audio16k: np.ndarray) -> None:
        b = float_to_pcm16(audio16k)
        with self._lock:
            if self._closed:
                return
            self._samples += len(b) // 2
            if self._stream is None:
                self._pre.append(b)
            else:
                self._stream.write(b)

    def finish(self, timeout: float = 6.0) -> str:
        """Close the audio stream, wait for the final result, return the full text."""
        with self._lock:
            self._closed = True
            stream, rec = self._stream, self._rec
        if stream is not None:
            stream.close()
        if rec is not None:
            self._stopped.wait(timeout)
            try:
                rec.stop_continuous_recognition_async().get()
            except Exception:
                pass
        return " ".join(s.strip() for s in self.segments).strip()

    def abort(self) -> None:
        with self._lock:
            self._closed = True
            stream, rec = self._stream, self._rec
        try:
            if stream is not None:
                stream.close()
            if rec is not None:
                rec.stop_continuous_recognition_async()
        except Exception:
            pass
