"""Azure Speech credentials + config helpers shared by TTS, STT and the interpreter."""
from __future__ import annotations

from .. import secrets

NO_KEY_MSG = "Azure Speech key/region not set (Settings > Keys)"


def creds() -> tuple[str, str] | None:
    key = secrets.get("azure_speech_key")
    region = secrets.get("azure_speech_region")
    if key and region:
        return key, region.strip().lower().replace(" ", "")
    return None


def have_creds() -> bool:
    return creds() is not None


def speech_config(**kw):
    import azure.cognitiveservices.speech as speechsdk
    c = creds()
    if c is None:
        raise RuntimeError(NO_KEY_MSG)
    return speechsdk.SpeechConfig(subscription=c[0], region=c[1], **kw)


PROFANITY = {"masked": "Masked", "removed": "Removed", "raw": "Raw"}


def apply_profanity(cfg, mode: str | None) -> str:
    """settings.stt.profanity -> cfg.set_profanity(ProfanityOption.*). Unknown -> masked.
    Never raises; returns the option name applied ("" on failure)."""
    import azure.cognitiveservices.speech as speechsdk
    name = PROFANITY.get(str(mode or "masked").lower(), "Masked")
    try:
        cfg.set_profanity(getattr(speechsdk.ProfanityOption, name))
        return name
    except Exception:
        import logging
        logging.getLogger(__name__).warning("could not set Azure profanity option %s", name, exc_info=True)
        return ""


def cancellation_kind(details) -> tuple[str, str]:
    """Map Azure CancellationDetails -> (TTSError kind, message)."""
    import azure.cognitiveservices.speech as speechsdk
    code = getattr(details, "error_code", None)
    msg = getattr(details, "error_details", "") or str(getattr(details, "reason", "canceled"))
    E = speechsdk.CancellationErrorCode
    if code == E.AuthenticationFailure or "401" in msg or "403" in msg:
        return "auth", f"Azure Speech authentication failed: {msg}"
    if code == E.TooManyRequests or "429" in msg:
        return "rate", f"Azure Speech rate-limited: {msg}"
    if code in (E.ConnectionFailure, E.ServiceTimeout, E.ServiceUnavailable):
        return "network", f"Azure Speech connection problem: {msg}"
    return "other", f"Azure Speech error: {msg}"


def locale_for(lang: str, default: str = "en-US") -> str:
    """'ja' -> 'ja-JP' etc.; full locales pass through."""
    if not lang:
        return default
    if "-" in lang:
        return lang
    table = {
        "en": "en-US", "ja": "ja-JP", "es": "es-ES", "fr": "fr-FR", "de": "de-DE", "it": "it-IT",
        "pt": "pt-BR", "zh": "zh-CN", "ko": "ko-KR", "ru": "ru-RU", "nl": "nl-NL", "pl": "pl-PL",
        "sv": "sv-SE", "tr": "tr-TR", "ar": "ar-SA", "hi": "hi-IN", "uk": "uk-UA", "vi": "vi-VN",
        "th": "th-TH", "id": "id-ID", "cs": "cs-CZ", "da": "da-DK", "fi": "fi-FI", "no": "nb-NO",
        "nb": "nb-NO", "el": "el-GR", "he": "he-IL", "hu": "hu-HU", "ro": "ro-RO",
    }
    return table.get(lang.lower(), default)
