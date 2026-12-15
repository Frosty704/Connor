"""Live interpreter: Azure TranslationRecognizer on the shared "Listen to" device
(loopback of a playback device / a recording device, see connor/voice/listen.py).

Emits subtitles via a callback: {original, translated, final, source}. Subtitles only."""
from __future__ import annotations

import logging
from typing import Callable

import numpy as np

from ...voice import azure_common
from ...voice.azure_translate import translation_recognizer
from ...voice.listen import DeviceStream
from ...voice.stt_azure import float_to_pcm16

log = logging.getLogger(__name__)


class Interpreter:
    def __init__(self, on_subtitle: Callable[[dict], None], on_error: Callable[[str], None],
                 phrases: list[str] | None = None, profanity: str = "masked"):
        self.profanity = profanity              # settings.stt.profanity (applied on start)
        self.on_subtitle = on_subtitle
        self.on_error = on_error
        self.phrases = list(phrases or [])      # custom words -> Azure phrase list
        self.source = ""
        self._rec = None
        self._stream = None
        self._cap = None
        self.running = False

    def update_phrases(self, phrases: list[str]) -> None:
        """Settings changed while running: replace the recognizer's phrase list."""
        from ...voice.vocab import apply_phrase_list
        self.phrases = list(phrases or [])
        if self._rec is not None:
            apply_phrase_list(self._rec, self.phrases)

    def start(self, target: tuple[str, str | None], from_lang: str, to_lang: str) -> dict:
        """Blocking; call from a worker thread. target: a listen.parse_device() target
        ("loopback"|"input"|"any", name). The device is opened (under a deadline) before any Azure
        session exists, so a dead device costs nothing."""
        import azure.cognitiveservices.speech as speechsdk
        if not azure_common.have_creds():
            raise RuntimeError(azure_common.NO_KEY_MSG)
        self.stop()

        def push(x: np.ndarray) -> None:
            st = self._stream
            if st is not None:
                st.write(float_to_pcm16(x))

        cap = DeviceStream(tuple(target), push, rate=16000)
        cap.start()                      # raises on failure / open timeout
        self._cap = cap
        self.source = cap.kind or target[0]
        rec, stream, tgt, auto = translation_recognizer(from_lang, to_lang, self.profanity, self.phrases)
        src = self.source

        def emit(evt, final: bool):
            r = evt.result
            if not r.text:
                return
            self.on_subtitle({"original": r.text, "translated": r.translations.get(tgt, ""),
                              "final": final, "source": src})

        rec.recognizing.connect(lambda e: emit(e, False))
        rec.recognized.connect(lambda e: emit(e, True))

        def canceled(evt):
            det = getattr(evt, "cancellation_details", evt)
            if getattr(det, "reason", None) == speechsdk.CancellationReason.Error:
                _, msg = azure_common.cancellation_kind(det)
                self.on_error(msg)
        rec.canceled.connect(canceled)
        try:
            rec.start_continuous_recognition_async().get()
        except Exception:
            self.stop()
            raise
        self._rec, self._stream = rec, stream
        self.running = True
        return {"source": self.source, "from_lang": "auto" if auto else azure_common.locale_for(from_lang),
                "to_lang": tgt, "device": cap.device_label}

    def stop(self) -> None:
        cap, self._cap = self._cap, None
        if cap is not None:
            try:
                cap.stop()
            except Exception:
                log.exception("stopping interpreter capture")
        st, self._stream = self._stream, None
        if st is not None:
            try:
                st.close()
            except Exception:
                pass
        rec, self._rec = self._rec, None
        if rec is not None:
            try:
                rec.stop_continuous_recognition_async().get()
            except Exception:
                pass
        self.running = False
