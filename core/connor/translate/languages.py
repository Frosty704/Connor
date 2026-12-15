"""Language names/codes -> speech recognition locale + translation target code.

    resolve("Japanese")  -> Lang(code="ja", locale="ja-JP", target="ja", name="Japanese")
    resolve("pt-PT")     -> Lang(code="pt", locale="pt-PT", target="pt-pt", name="Portuguese (Portugal)")
    resolve("auto")      -> AUTO (source language detected by the engine)
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Lang:
    code: str          # short code shown in UI / tags ("ja")
    locale: str        # speech recognition locale ("ja-JP"); "" for auto
    target: str        # translation target code ("ja", "zh-Hans")
    name: str          # English display name

    @property
    def is_auto(self) -> bool:
        return self.code == "auto"

    @property
    def tag(self) -> str:
        return self.code.split("-")[0].upper()


AUTO = Lang("auto", "", "", "auto-detect")

# code, default locale, translation target, name, extra names
_TABLE = [
    ("en", "en-US", "en", "English", ["inglés", "anglais", "englisch", "eng"]),
    ("ja", "ja-JP", "ja", "Japanese", ["日本語", "nihongo", "japan", "jp", "jpn"]),
    ("es", "es-ES", "es", "Spanish", ["español", "espanol", "castellano", "spa"]),
    ("fr", "fr-FR", "fr", "French", ["français", "francais", "fra"]),
    ("de", "de-DE", "de", "German", ["deutsch", "ger", "deu"]),
    ("it", "it-IT", "it", "Italian", ["italiano", "ita"]),
    ("pt", "pt-BR", "pt", "Portuguese", ["português", "portugues", "brazilian", "brazilian portuguese", "por"]),
    ("zh", "zh-CN", "zh-Hans", "Chinese", ["mandarin", "chinese simplified", "simplified chinese", "中文",
                                           "普通话", "zho", "chi"]),
    ("ko", "ko-KR", "ko", "Korean", ["한국어", "kor"]),
    ("ru", "ru-RU", "ru", "Russian", ["русский", "rus"]),
    ("nl", "nl-NL", "nl", "Dutch", ["nederlands", "flemish"]),
    ("pl", "pl-PL", "pl", "Polish", ["polski"]),
    ("sv", "sv-SE", "sv", "Swedish", ["svenska"]),
    ("no", "nb-NO", "nb", "Norwegian", ["norsk", "nb", "bokmal", "bokmål"]),
    ("da", "da-DK", "da", "Danish", ["dansk"]),
    ("fi", "fi-FI", "fi", "Finnish", ["suomi"]),
    ("tr", "tr-TR", "tr", "Turkish", ["türkçe", "turkce"]),
    ("ar", "ar-SA", "ar", "Arabic", ["العربية"]),
    ("hi", "hi-IN", "hi", "Hindi", ["हिन्दी"]),
    ("uk", "uk-UA", "uk", "Ukrainian", ["українська"]),
    ("vi", "vi-VN", "vi", "Vietnamese", ["tiếng việt"]),
    ("th", "th-TH", "th", "Thai", ["ไทย"]),
    ("id", "id-ID", "id", "Indonesian", ["bahasa indonesia", "bahasa"]),
    ("ms", "ms-MY", "ms", "Malay", ["bahasa melayu"]),
    ("tl", "fil-PH", "fil", "Filipino", ["tagalog", "fil"]),
    ("cs", "cs-CZ", "cs", "Czech", ["čeština", "cestina"]),
    ("el", "el-GR", "el", "Greek", ["ελληνικά"]),
    ("he", "he-IL", "he", "Hebrew", ["עברית", "iw"]),
    ("hu", "hu-HU", "hu", "Hungarian", ["magyar"]),
    ("ro", "ro-RO", "ro", "Romanian", ["română", "romana"]),
    ("bg", "bg-BG", "bg", "Bulgarian", []),
    ("hr", "hr-HR", "hr", "Croatian", []),
    ("sk", "sk-SK", "sk", "Slovak", []),
    ("ca", "ca-ES", "ca", "Catalan", ["català"]),
    ("fa", "fa-IR", "fa", "Persian", ["farsi"]),
    ("bn", "bn-IN", "bn", "Bengali", ["bangla"]),
    ("ta", "ta-IN", "ta", "Tamil", []),
]

# explicit locale variants (name, translation target)
_VARIANTS = {
    "en-gb": ("English (UK)", "en"), "en-au": ("English (Australia)", "en"), "en-in": ("English (India)", "en"),
    "es-mx": ("Spanish (Mexico)", "es"), "pt-pt": ("Portuguese (Portugal)", "pt-pt"), "pt-br": ("Portuguese", "pt"),
    "fr-ca": ("French (Canada)", "fr-ca"), "zh-tw": ("Chinese (Traditional)", "zh-Hant"),
    "zh-hk": ("Cantonese", "yue"), "zh-hant": ("Chinese (Traditional)", "zh-Hant"),
    "zh-hans": ("Chinese", "zh-Hans"),
}
_EXTRA_NAMES = {"traditional chinese": "zh-TW", "chinese traditional": "zh-TW", "taiwanese mandarin": "zh-TW",
                "cantonese": "zh-HK", "yue": "zh-HK", "european portuguese": "pt-PT", "mexican spanish": "es-MX",
                "british english": "en-GB", "canadian french": "fr-CA"}

_BY_KEY: dict[str, Lang] = {}
for _code, _loc, _tgt, _name, _alts in _TABLE:
    _lang = Lang(_code, _loc, _tgt, _name)
    for _k in [_code, _loc, _name, *_alts]:
        _BY_KEY[_k.casefold()] = _lang


def _norm(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip().casefold())
    s = re.sub(r"^(the )|( language)$", "", s).strip()
    return s.replace("_", "-")


def resolve(value: str | None, allow_auto: bool = False) -> Lang | None:
    """Language name / ISO code / locale -> Lang; None if unknown. "" / "auto" -> AUTO
    when allow_auto."""
    s = _norm(value or "")
    if s in ("", "auto", "auto-detect", "autodetect", "detect", "any", "automatic"):
        return AUTO if allow_auto else None
    if s in _EXTRA_NAMES:
        s = _EXTRA_NAMES[s].casefold()
    if s in _VARIANTS:
        name, tgt = _VARIANTS[s]
        base = _BY_KEY.get(s.split("-")[0])
        loc = f"{s.split('-')[0]}-{s.split('-')[1].upper()}" if len(s.split("-")[1]) == 2 else (base.locale if base else s)
        return Lang(base.code if base else s.split("-")[0], loc, tgt, name)
    if s in _BY_KEY:
        return _BY_KEY[s]
    m = re.fullmatch(r"([a-z]{2,3})-([a-z]{2})", s)              # any other xx-YY locale
    if m and m.group(1) in _BY_KEY:
        base = _BY_KEY[m.group(1)]
        return Lang(base.code, f"{m.group(1)}-{m.group(2).upper()}", base.target, base.name)
    return None


def display(value: str | None) -> str:
    lang = resolve(value, allow_auto=True)
    return lang.name if lang else (value or "?")


NAMES = sorted({lang.name for lang in _BY_KEY.values()})
