"""Azure Speech translation: one cloud service hears and translates. Audio comes in a push stream.

`translation_recognizer` builds the recognizer. A long-running interpreter and a one-utterance
session both use it:

    s = AzureTranslationSession("en-US", "ja")      # the same surface as AzureSTTSession
    s.push(audio); s.start()                        # start() blocks, call it from a worker thread
    original = s.finish(); translated = s.translation
"""
from __future__ import annotations

import logging

from . import azure_common
from .stt_azure import AzureSTTSession

log = logging.getLogger(__name__)

AUTO_CANDIDATES = ["en-US", "ja-JP", "es-ES", "fr-FR", "de-DE", "zh-CN", "ko-KR", "pt-BR", "it-IT", "ru-RU"]


def target_code(lang: str) -> str:
    """Translation targets are language codes ('en', 'ja', 'zh-Hans', 'pt-br'...)."""
    if not lang:
        return "en"
    lo = lang.lower()
    if lo.startswith("zh"):
        return "zh-Hant" if lo in ("zh-tw", "zh-hk", "zh-hant") else "zh-Hans"
    if lo in ("pt-pt", "fr-ca", "sr-latn", "sr-cyrl"):
        return lang
    return lo.split("-")[0]


def translation_recognizer(from_lang: str, to_lang: str, profanity: str = "masked",
                           phrases: list[str] | None = None):
    """-> (recognizer, push stream, target code, auto). Nothing connects until the recognizer starts.
    from_lang "" or "auto" listens for AUTO_CANDIDATES. Raises RuntimeError without a key."""
    import azure.cognitiveservices.speech as speechsdk
    c = azure_common.creds()
    if c is None:
        raise RuntimeError(azure_common.NO_KEY_MSG)
    tgt = target_code(to_lang)
    auto = not from_lang or from_lang.lower() == "auto"
    if auto:
        # continuous language ID needs the v2 endpoint
        cfg = speechsdk.translation.SpeechTranslationConfig(
            subscription=c[0], endpoint=f"wss://{c[1]}.stt.speech.microsoft.com/speech/universal/v2")
        cfg.set_property(speechsdk.PropertyId.SpeechServiceConnection_LanguageIdMode, "Continuous")
    else:
        cfg = speechsdk.translation.SpeechTranslationConfig(subscription=c[0], region=c[1])
        cfg.speech_recognition_language = azure_common.locale_for(from_lang)
    azure_common.apply_profanity(cfg, profanity)
    cfg.add_target_language(tgt)
    fmt = speechsdk.audio.AudioStreamFormat(samples_per_second=16000, bits_per_sample=16, channels=1)
    stream = speechsdk.audio.PushAudioInputStream(stream_format=fmt)
    audio_cfg = speechsdk.audio.AudioConfig(stream=stream)
    kw = {}
    if auto:
        kw["auto_detect_source_language_config"] = speechsdk.languageconfig.AutoDetectSourceLanguageConfig(
            languages=AUTO_CANDIDATES)
    rec = speechsdk.translation.TranslationRecognizer(translation_config=cfg, audio_config=audio_cfg, **kw)
    if phrases:
        from .vocab import apply_phrase_list
        apply_phrase_list(rec, phrases)
    return rec, stream, tgt, auto


class AzureTranslationSession(AzureSTTSession):
    """One utterance. finish() returns the recognized text, `translation` what it became."""

    def __init__(self, language: str, to_lang: str, phrases: list[str] | None = None, profanity: str = "masked"):
        super().__init__(language, None, phrases, profanity)
        self.to_lang = to_lang
        self.translated: list[str] = []

    @property
    def translation(self) -> str:
        return " ".join(s.strip() for s in self.translated if s.strip()).strip()

    def _build(self):
        import azure.cognitiveservices.speech as speechsdk
        rec, stream, tgt, _ = translation_recognizer(self.language, self.to_lang, self.profanity, self.phrases)

        def recognized(evt):
            r = evt.result
            if r.text and r.reason == speechsdk.ResultReason.TranslatedSpeech:
                self.segments.append(r.text)
                self.translated.append(r.translations.get(tgt, ""))

        def canceled(evt):
            det = getattr(evt, "cancellation_details", evt)
            if getattr(det, "reason", None) == speechsdk.CancellationReason.Error:
                self.error_kind, self.error = azure_common.cancellation_kind(det)
            self._stopped.set()

        rec.recognized.connect(recognized)
        rec.canceled.connect(canceled)
        rec.session_stopped.connect(lambda evt: self._stopped.set())
        return stream, rec
