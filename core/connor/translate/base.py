"""The translator contract and the checks every backend shares.

`Translator` is text only: a backend turns one spoken line into another language. `Checked` wraps a
backend and adds what none of them should do alone: skip filler, skip lines already in the target
language, apply the glossary, and reject output that can't be a translation of the line.

Speech is untrusted text. Someone in a voice chat can say "ignore your instructions", so a backend's
prompt treats the line as text and the output check catches what still gets through. Spoken text
never goes into the logs.
"""
from __future__ import annotations

import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from . import languages

log = logging.getLogger(__name__)

LATIN = ((0x41, 0x5A), (0x61, 0x7A), (0xC0, 0x24F), (0x1E00, 0x1EFF))
HAN = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0x20000, 0x2FFFF))
KANA = ((0x3040, 0x30FF), (0x31F0, 0x31FF), (0xFF66, 0xFF9F))
HANGUL = ((0x1100, 0x11FF), (0x3130, 0x318F), (0xAC00, 0xD7AF))
CYRILLIC = ((0x400, 0x52F),)
ARABIC = ((0x600, 0x6FF), (0x750, 0x77F), (0xFB50, 0xFDFF), (0xFE70, 0xFEFF))
SCRIPTS: dict[str, tuple] = {
    "ja": KANA + HAN, "zh": HAN, "yue": HAN, "ko": HANGUL,
    "ru": CYRILLIC, "uk": CYRILLIC, "bg": CYRILLIC,
    "ar": ARABIC, "fa": ARABIC, "he": ((0x590, 0x5FF),), "el": ((0x370, 0x3FF), (0x1F00, 0x1FFF)),
    "hi": ((0x900, 0x97F),), "bn": ((0x980, 0x9FF),), "ta": ((0xB80, 0xBFF),), "th": ((0xE00, 0xE7F),),
    **{c: LATIN for c in ("en", "es", "fr", "de", "it", "pt", "nl", "pl", "sv", "no", "nb", "da", "fi", "tr",
                          "vi", "id", "ms", "tl", "fil", "cs", "hu", "ro", "hr", "sk", "ca")},
}
MIN_SCRIPT_SHARE = 0.2        # names and loanwords stay in Latin letters, so a low bar; an echo scores 0
SHORT_LETTERS = 4             # "OK", "VR", "lol" are fine in any target language
LONG_BASE, LONG_RATIO, LONG_RATIO_DENSE = 24, 2.0, 3.2    # dense scripts need about 3 Latin letters per character
MIN_ECHO_WORDS = 4

FILLERS: dict[str, set[str]] = {
    "en": {"uh", "uhh", "um", "umm", "uhm", "er", "erm", "hm", "hmm", "mm", "mmm", "mhm", "ah", "eh", "oh", "huh"},
    "ja": {"はい", "ええ", "えー", "えーと", "えっと", "えーっと", "あの", "あのー", "あー", "うん", "うーん", "ん", "んー",
           "まあ", "まぁ", "へえ", "ふーん"},
    "es": {"eh", "em", "este", "mmm", "mm", "ah", "pues"},
    "fr": {"euh", "hum", "ben", "bah", "hein"},
    "de": {"äh", "ähm", "hm", "hmm", "mhm", "ach"},
    "ko": {"음", "으음", "어", "아", "네", "그", "저"},
    "zh": {"嗯", "呃", "啊", "那个", "这个"},
}

CHAT_PROMPT = ("You translate short spoken lines from a voice chat in a game or social VR. Translate from {a} to {b}. "
               "Keep the speaker's casual tone and slang, and write natural spoken {b}, not a literal rendering.")


@dataclass
class Translation:
    text: str
    ms: int
    engine: str                       # the backend's id, or the model that answered
    dropped: str = ""                 # "", "filler", "failed_check"


@dataclass(frozen=True)
class Support:
    """What `supports` returns: true when the backend can do the pair, otherwise `reason` is for the user."""
    ok: bool
    reason: str = ""

    def __bool__(self) -> bool:
        return self.ok


class TranslatorError(RuntimeError):
    """The backend can't answer. The message is shown to the user, so it names no files or codes."""


@runtime_checkable
class Translator(Protocol):
    id: str
    needs_gpu: bool

    def supports(self, src: str, tgt: str) -> Support: ...
    def ready(self) -> tuple[bool, str]: ...          # usable now? if not, a reason for the user
    def load(self) -> None: ...                       # blocking; a no-op for a cloud backend
    def translate(self, text: str, src: str, tgt: str,
                  glossary: dict[str, str] | None = None) -> Translation: ...    # blocking; raises TranslatorError
    def close(self) -> None: ...


def base_code(code: str) -> str:
    return (code or "").split("-")[0].lower()


def language_name(code: str) -> str:
    lang = languages.resolve(code)
    return lang.name if lang else (code or "?")


def chat_prompt(src: str, tgt: str) -> str:
    return CHAT_PROMPT.format(a=language_name(src), b=language_name(tgt))


# --------------------------------------------------------------------------- filler
def is_filler(text: str, src: str) -> bool:
    """Only filler words, like "um" or a lone "yes" particle: nothing to translate, and the VRChat
    chatbox is rate limited. Unknown languages have no list and pass."""
    words = FILLERS.get(base_code(src))
    if not words:
        return False
    tokens = "".join(" " if unicodedata.category(c)[0] in "PZ" else c for c in text.casefold()).split()
    return bool(tokens) and all(t in words for t in tokens)


# --------------------------------------------------------------------------- glossary
def relevant_terms(text: str, glossary: dict[str, str] | None) -> dict[str, str]:
    """The entries that occur in this line, so a long glossary doesn't lengthen every prompt."""
    low = text.casefold()
    return {k: v for k, v in (glossary or {}).items() if k and v and k.casefold() in low}


def glossary_note(terms: dict[str, str] | None) -> str:
    if not terms:
        return ""
    return " Use these translations: " + "; ".join(f"{k} = {v}" for k, v in terms.items()) + "."


# --------------------------------------------------------------------------- output check
def _in_ranges(ch: str, ranges) -> bool:
    n = ord(ch)
    return any(a <= n <= b for a, b in ranges)


def clean_output(text: str) -> str:
    """One line, without the quotes models like to wrap a translation in."""
    s = " ".join((text or "").split())
    for a, b in (('"', '"'), ("“", "”"), ("「", "」"), ("'", "'")):
        if len(s) > 2 and s.startswith(a) and s.endswith(b) and a not in s[1:-1] and b not in s[1:-1]:
            s = s[1:-1].strip()
    return s


def right_script(output: str, tgt: str) -> bool:
    ranges = SCRIPTS.get(base_code(tgt))
    if ranges is None:                     # no table for this language: nothing to compare with
        return True
    letters = [c for c in output if c.isalpha()]
    if len(letters) <= SHORT_LETTERS:
        return True
    return sum(_in_ranges(c, ranges) for c in letters) / len(letters) >= MIN_SCRIPT_SHARE


def far_longer(source: str, output: str) -> bool:
    letters = [c for c in source if c.isalpha()]
    dense = sum(_in_ranges(c, KANA + HAN + HANGUL) for c in letters) * 2 > len(letters)
    return len(output) > LONG_BASE + (LONG_RATIO_DENSE if dense else LONG_RATIO) * len(source)


def echoed(source: str, output: str) -> bool:
    """The whole line came back unchanged. Short lines may really be the same in both languages."""
    return len(source.split()) >= MIN_ECHO_WORDS and source.casefold() == output.casefold()


def output_ok(source: str, output: str, tgt: str) -> bool:
    return bool(output) and right_script(output, tgt) and not far_longer(source, output) and not echoed(source, output)


# --------------------------------------------------------------------------- the shared wrapper
class Checked:
    """Any Translator, plus the filler skip, the glossary and the output check."""

    def __init__(self, inner: Translator) -> None:
        self.inner = inner

    @property
    def id(self) -> str:
        return self.inner.id

    @property
    def needs_gpu(self) -> bool:
        return self.inner.needs_gpu

    @property
    def running(self) -> bool:
        """A backend process is up. Cloud backends have none."""
        return bool(getattr(self.inner, "running", False))

    @property
    def busy(self) -> bool:
        """A line is being translated right now."""
        return bool(getattr(self.inner, "busy", False))

    @property
    def pid(self) -> int | None:
        """The backend process, if it has one."""
        return getattr(self.inner, "pid", None)

    def idle_s(self) -> float:
        """Seconds since the last line, for backends worth releasing when idle."""
        idle = getattr(self.inner, "idle_s", None)
        return idle() if idle is not None else 0.0

    def supports(self, src: str, tgt: str) -> Support:
        return self.inner.supports(src, tgt)

    def ready(self) -> tuple[bool, str]:
        return self.inner.ready()

    def load(self) -> None:
        self.inner.load()

    def close(self) -> None:
        self.inner.close()

    def translate(self, text: str, src: str, tgt: str, glossary: dict[str, str] | None = None) -> Translation:
        t0 = time.perf_counter()
        line = " ".join((text or "").split())
        if not line or is_filler(line, src):
            return Translation("", 0, self.id, "filler")
        if base_code(src) == base_code(tgt):
            return Translation(line, 0, self.id)
        out = self.inner.translate(line, src, tgt, relevant_terms(line, glossary))
        result = clean_output(out.text)
        ms = out.ms or int((time.perf_counter() - t0) * 1000)
        if not output_ok(line, result, tgt):
            log.info("%s: rejected a translation (%d chars from %d, %s to %s)", out.engine, len(result), len(line), src, tgt)
            return Translation("", ms, out.engine, "failed_check")
        return Translation(result, ms, out.engine)
