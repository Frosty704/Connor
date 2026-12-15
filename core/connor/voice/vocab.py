"""Custom vocabulary ("dictionary") for speech recognition: friends' names, the user's and
assistant's names, words from `stt.custom_words` and (biasing only) the user's most-used
apps/games (connor.app_usage, capped at APP_WORDS_MAX) and the most common artists of the
music player library (music module, capped at MUSIC_WORDS_MAX). Worst case stays far below
Azure's ~500-phrase guidance.

Used three ways:
* Azure: a phrase list on every recognizer (`PhraseListGrammar`) biases spelling toward them.
* Whisper: passed as `hotwords` (prompt tokens) to faster-whisper.
* Post-correction: conservative fuzzy replacement of near-miss spellings in final transcripts
  ("quill feather" -> "quillfeather", "zeb a dee" -> "ZebaDee"). Common words are never touched.
"""
from __future__ import annotations

import difflib
import logging
import re
from typing import Any

log = logging.getLogger(__name__)

MAX_WORDS = 500                 # Azure phrase lists allow far more; keep it sane
MAX_WORD_LEN = 60
HOTWORDS_MAX_CHARS = 300        # whisper prompt budget is ~223 tokens; stay well below


# --------------------------------------------------------------------------- collection
def _clean(word: Any) -> str:
    w = re.sub(r"\s+", " ", str(word or "")).strip()
    return w if 0 < len(w) <= MAX_WORD_LEN else ""


def _dedupe(words) -> list[str]:
    out, seen = [], set()
    for w in words:
        w = _clean(w)
        if w and w.casefold() not in seen:
            seen.add(w.casefold())
            out.append(w)
    return out


APP_WORDS_MAX = 50              # frequently used apps/games added to the phrase list


def app_words(names, exclude=()) -> list[str]:
    """Bounded, cleaned list of app/game names (most used first) for recognition biasing:
    'open notepad three' should come out as Notepad3, not 'note pad tree'. Words in `exclude` (already
    listed elsewhere) don't use up the cap."""
    skip = {w.casefold() for w in exclude}
    out = []
    for n in _dedupe(names or []):
        if len(_alnum(n)) >= 3 and n.casefold() not in skip:
            out.append(n)
        if len(out) >= APP_WORDS_MAX:
            break
    return out


MUSIC_WORDS_MAX = 30           # most common music-library artists added to the phrase list


def music_words(names, exclude=()) -> list[str]:
    """Bounded list of library artist names (most common first) for recognition biasing:
    'play some Daft Punk' shouldn't come out as 'daft punks'. Same rules as app_words."""
    skip = {w.casefold() for w in exclude}
    out = []
    for n in _dedupe(names or []):
        if len(_alnum(n)) >= 3 and n.casefold() not in skip:
            out.append(n)
        if len(out) >= MUSIC_WORDS_MAX:
            break
    return out


def auto_words(settings: Any, apps=(), music=(), names=()) -> list[str]:
    """Names Connor knows anyway: the user, the assistant, the running modules' names (`names`,
    e.g. friends and their aliases from the Discord module), then (if given) the user's most-used
    apps/games, capped at APP_WORDS_MAX, and bias-only words such as the most common artists in
    their music library (`music`), capped at MUSIC_WORDS_MAX."""
    words: list[str] = []
    g = getattr(settings, "general", None)
    if g is not None:
        words += [getattr(g, "user_name", ""), getattr(g, "assistant_name", "")]
    words += list(names or [])
    words = _dedupe(words)
    words += app_words(apps, exclude=words)
    return words + music_words(music, exclude=words)


def collect_words(settings: Any, apps=(), music=(), names=()) -> list[str]:
    """custom_words first (the user's spelling wins), then the automatic names. `apps`
    (frequently used app names) and `music` (bias-only module words, e.g. library artists) only
    bias the recognizers - post-correction is never given them (callers pass only `names`
    there), so 'Stream' can't become 'Steam'."""
    stt = getattr(settings, "stt", None)
    custom = list(getattr(stt, "custom_words", None) or [])
    auto = auto_words(settings, apps, music, names) if getattr(stt, "custom_words_auto", True) else []
    return _dedupe(custom + auto)[:MAX_WORDS]


# --------------------------------------------------------------------------- engines
def apply_phrase_list(recognizer: Any, words: list[str], weight: float | None = None) -> int:
    """Add `words` to an Azure recognizer's phrase list (replacing earlier ones). Never raises."""
    if recognizer is None:
        return 0
    try:
        import azure.cognitiveservices.speech as speechsdk
        grammar = speechsdk.PhraseListGrammar.from_recognizer(recognizer)
        grammar.clear()
        for w in words:
            grammar.addPhrase(w)
        if weight is not None and hasattr(grammar, "setWeight"):
            grammar.setWeight(float(weight))
        if words:
            log.debug("azure phrase list: %d words", len(words))
        return len(words)
    except Exception as e:
        log.warning("could not apply the Azure phrase list: %s: %s", type(e).__name__, e)
        return 0


def whisper_hotwords(words: list[str]) -> str | None:
    """Comma-separated hotwords for faster-whisper, trimmed to a small prompt budget."""
    out, n = [], 0
    for w in words:
        if n + len(w) + 2 > HOTWORDS_MAX_CHARS:
            break
        out.append(w)
        n += len(w) + 2
    return ", ".join(out) or None


# --------------------------------------------------------------------------- post-correction
# Function words: a fuzzy multi-token join never swallows one of these ("con or" != Connor).
FUNCTION_WORDS = set("""
a an the and or but if of to in on at by for with from as is are was were be been am it its
i you he she we they me him her us them my your his our their this that these those not no so
do did does done have has had will would can could should shall what who whom when where why how
there here just up out all some any too very then than also only into onto over off about
""".split())

# Frequent English words that also look like names; never "corrected" on their own.
COMMON_WORDS = FUNCTION_WORDS | set("""
may might must make made man men mean meant may maybe mom mum dad day days way well good great
new now know known like time year people thing things look see saw seen come came get got go
going gone say said tell told ask asked work world life hand part place case week point number
fine sure right left back still even much many more most other another same such own long little
big old young high low next last first early late hot cold ok okay yes yeah hey hi hello please
thanks thank love live give take want need feel try leave call keep let begin seem help show hear
play run move turn start stop open close read write sing song music game games fun friend friends
frost frosty snow rain sun moon star stars night morning evening today tomorrow yesterday home
""".split())

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9']*")


def _alnum(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def phonetic(s: str) -> str:
    """Crude sound-alike key: similar consonants merged, vowel runs collapsed, doubles removed."""
    s = _alnum(s)
    for a, b in (("ph", "f"), ("ck", "k"), ("q", "k"), ("c", "k"), ("z", "s"), ("x", "ks"), ("w", "v")):
        s = s.replace(a, b)
    s = re.sub(r"[aeiouy]+", "a", s)
    return re.sub(r"(.)\1+", r"\1", s)


class PostCorrector:
    def __init__(self, words: list[str]):
        self.targets: list[tuple[str, str, str]] = []      # (spelling, alnum key, phonetic key)
        for w in words:
            key = _alnum(w)
            if len(key) >= 4:
                self.targets.append((w, key, phonetic(w)))

    def _match(self, cand_tokens: list[str]) -> str | None:
        cand = "".join(_alnum(t) for t in cand_tokens)
        if len(cand) < 4:
            return None
        multi = len(cand_tokens) > 1
        if multi:
            # never swallow function words or contractions ("I'm", "it's") into a name
            if any(t.lower() in FUNCTION_WORDS or "'" in t or "’" in t or len(_alnum(t)) < 2
                   for t in cand_tokens):
                return None
        else:
            tok = cand_tokens[0]
            # single words: only name-like (capitalised) tokens that aren't common English words
            if not tok[:1].isupper() or tok.lower() in COMMON_WORDS:
                return None
        best, best_score = None, 0.0
        for spelling, key, ph in self.targets:
            if cand == key:
                # "quill feather" -> "quillfeather"; a capitalised "Zebadee" takes the dictionary's casing
                return spelling
            if abs(len(cand) - len(key)) > max(2, len(key) // 3):
                continue
            if cand.startswith(key) or key.startswith(cand):
                continue                              # "Sammy" is not a misspelling of "Sam"
            ratio = difflib.SequenceMatcher(None, cand, key).ratio()
            same_sound = phonetic(cand) == ph
            ok = ratio >= 0.86 or (same_sound and ratio >= (0.6 if multi else 0.7))
            if ok and ratio > best_score:
                best, best_score = spelling, ratio
        return best

    def correct(self, text: str) -> tuple[str, list[tuple[str, str]]]:
        """-> (corrected text, [(heard, replaced with)])."""
        if not self.targets or not text:
            return text, []
        toks = [(m.start(), m.end(), m.group(0)) for m in _TOKEN.finditer(text)]
        out, repl, i, last = [], [], 0, 0
        while i < len(toks):
            done = False
            for n in (3, 2, 1):
                if i + n > len(toks):
                    continue
                span = toks[i:i + n]
                # only join tokens separated by plain spaces/hyphens
                if n > 1 and any(not re.fullmatch(r"[ \-]+", text[a[1]:b[0]]) for a, b in zip(span, span[1:])):
                    continue
                target = self._match([t[2] for t in span])
                if target:
                    s, e = span[0][0], span[-1][1]
                    heard = text[s:e]
                    if heard != target:
                        out.append(text[last:s])
                        out.append(target)
                        repl.append((heard, target))
                        last = e
                    i += n
                    done = True
                    break
            if not done:
                i += 1
        out.append(text[last:])
        result = "".join(out)
        if repl:
            log.info("custom words: %s", ", ".join(f"{a!r} -> {b!r}" for a, b in repl))
        return result, repl
