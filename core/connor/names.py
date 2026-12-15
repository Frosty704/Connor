"""Name matching that survives speech recognition.

Speech-to-text writes what it *heard*: "note pad" for Notepad, "steam vr" for SteamVR,
"food bar two thousand", "spotifi". Name lookups (apps, windows, contacts) score a
query against candidates with three layers and take the best:

1. `fuzzy_score`  - spelling similarity tuned for short spoken names (exact / spacing /
   prefix / containment / difflib).
2. normalised     - number words -> digits ("two thousand" -> 2000), roman numerals
   ("GTA five" == "GTA V"), "++"/"&" spelled out, letters and digits split
   ("Notepad3" -> "notepad 3"); then (1) again.
3. sound-alike    - Metaphone key (jellyfish) of the letters with spacing ignored, compared
   against every contiguous token span of the candidate ("note pad" ~ "notepad|3").
   Digits are compared separately: a number the user said must be in the name.

`decide()` turns a ranking into: one clear winner, or a short "did you mean" list.
Pure Python, no Windows imports (the PC tools re-export `norm`/`fuzzy_score` via `_win`).
"""
from __future__ import annotations

import difflib
import re
from functools import lru_cache
from typing import Callable, Iterable, TypeVar

T = TypeVar("T")

# --------------------------------------------------------------------------- spelling
_NON_ALNUM = re.compile(r"[^0-9a-z]+")


def norm(s: str) -> str:
    """Lowercase, collapse everything non-alphanumeric to single spaces."""
    return _NON_ALNUM.sub(" ", (s or "").lower()).strip()


def fuzzy_score(query: str, candidate: str) -> float:
    """0..1 similarity tuned for short spoken app/window names."""
    q, c = norm(query), norm(candidate)
    if not q or not c:
        return 0.0
    if q == c:
        return 1.0
    qc, cc = q.replace(" ", ""), c.replace(" ", "")
    if qc == cc:
        return 0.98
    ctoks, qtoks = c.split(), q.split()
    if c.startswith(q + " ") or cc.startswith(qc):
        return 0.93 - min(0.08, 0.004 * (len(cc) - len(qc)))
    if all(t in ctoks for t in qtoks):
        return 0.9 - min(0.1, 0.005 * (len(cc) - len(qc)))
    if len(qc) >= 3 and qc in cc:
        return 0.82 - min(0.1, 0.004 * (len(cc) - len(qc)))
    # best per-token similarity, averaged over query tokens
    tok = 0.0
    for t in qtoks:
        tok += max((difflib.SequenceMatcher(None, t, ct).ratio() for ct in ctoks), default=0.0)
    tok /= max(1, len(qtoks))
    whole = difflib.SequenceMatcher(None, qc, cc).ratio()
    return max(whole, tok * 0.92) * 0.85


# --------------------------------------------------------------------------- normalisation
_UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * i for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()) if i >= 2}
_ROMAN = {"ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10,
          "xi": 11, "xii": 12, "xiii": 13, "xiv": 14, "xv": 15, "xvi": 16}
_ROMAN_SINGLE = {"v", "x"}          # only after another word ("GTA V"), never on their own


def _numbers_to_digits(tokens: list[str]) -> list[str]:
    """['two', 'thousand'] -> ['2000'], ['twenty', 'one'] -> ['21'], roman numerals -> digits."""
    out: list[str] = []
    total = cur = 0
    active = False
    last = ""                                    # kind of the previous number word

    def flush() -> None:
        nonlocal total, cur, active, last
        if active:
            out.append(str(total + cur))
        total = cur = 0
        active, last = False, ""

    for i, t in enumerate(tokens):
        if t in _UNITS:
            n = _UNITS[t]
            if active and not (last == "tens" and n < 10) and last not in ("hundred", "thousand"):
                flush()
            cur += n
            active, last = True, "unit"
        elif t in _TENS:
            if active and last not in ("hundred", "thousand"):
                flush()
            cur += _TENS[t]
            active, last = True, "tens"
        elif t == "hundred" and active:
            cur = max(cur, 1) * 100
            last = "hundred"
        elif t == "thousand" and active:
            total += max(cur, 1) * 1000
            cur, last = 0, "thousand"
        else:
            flush()
            if t in _ROMAN and (len(t) > 1 or (i > 0 and t in _ROMAN_SINGLE)):
                out.append(str(_ROMAN[t]))
            else:
                out.append(t)
    flush()
    return out


@lru_cache(maxsize=8192)
def canon_tokens(s: str) -> tuple[str, ...]:
    """'Notepad3' -> ('notepad', '3'); 'note pad three' -> ('note', 'pad', '3');
    'Notepad++' -> ('notepad', 'plus', 'plus'); 'Final Fantasy X' -> ('final', 'fantasy', '10')."""
    s = (s or "").lower().replace("++", " plus plus ").replace("+", " plus ").replace("&", " and ")
    toks = re.findall(r"[a-z]+|\d+", s)
    return tuple(_numbers_to_digits(toks))


def canon(s: str) -> str:
    return " ".join(canon_tokens(s))


# --------------------------------------------------------------------------- sound-alike
@lru_cache(maxsize=16384)
def sound_key(letters: str) -> str:
    """Metaphone of a letters-only string (spacing already removed). '' if unavailable."""
    if not letters:
        return ""
    try:
        import jellyfish
        return jellyfish.metaphone(letters)
    except Exception:                       # pragma: no cover - fallback without jellyfish
        s = letters.lower()
        for a, b in (("ph", "f"), ("ck", "k"), ("q", "k"), ("c", "k"), ("z", "s"), ("x", "ks"), ("w", "v")):
            s = s.replace(a, b)
        s = re.sub(r"[aeiouy]+", "", s[1:]) if len(s) > 1 else s
        return re.sub(r"(.)\1+", r"\1", letters[:1].upper() + s.upper())


def _ratio(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


MAX_SPAN_TOKENS = 8


def sound_score(query: str, candidate: str) -> float:
    """How much `query` SOUNDS like (a part of) `candidate`, 0..0.92. Queries under 4 letters
    never match by sound, 4-letter ones and two-sound keys only weakly (too many collisions)."""
    qt, ct = canon_tokens(query), canon_tokens(candidate)[:MAX_SPAN_TOKENS * 2]
    q_letters = "".join(t for t in qt if t.isalpha())
    q_nums = {t for t in qt if t.isdigit()}
    if len(q_letters) < 4:
        return 0.0
    qkey = sound_key(q_letters)
    if len(qkey) < 2:
        return 0.0
    short_key = len(qkey) == 2                  # 'lou lou' = LL: exact sound only, spelling decides
    c_nums = {t for t in ct if t.isdigit()}
    best = 0.0
    n = len(ct)
    for i in range(n):
        if not ct[i].isalpha():
            continue
        for j in range(i + 1, min(n, i + MAX_SPAN_TOKENS) + 1):
            if not ct[j - 1].isalpha():
                continue
            c_letters = "".join(t for t in ct[i:j] if t.isalpha())
            ckey = sound_key(c_letters)
            if not ckey or abs(len(ckey) - len(qkey)) > 2:
                continue
            spell = _ratio(q_letters, c_letters)
            if ckey == qkey:
                sc = (0.62 + 0.15 * spell) if short_key else (0.80 + 0.08 * spell)
            elif short_key:
                continue
            else:
                r = _ratio(qkey, ckey)
                if r < 0.7:
                    continue
                sc = (0.55 * r + 0.45 * spell) * 0.9
            # words of the candidate the query didn't cover cost a little
            unused = sum(1 for t in ct[:i] + ct[j:] if t.isalpha())
            sc -= 0.03 * unused
            if q_nums:
                sc += 0.04 if q_nums <= c_nums else -0.15
            elif c_nums:
                sc -= 0.01
            best = max(best, sc)
    # 4-letter sound-alikes ('word' ~ 'Ward') collide too often to act on: suggest only
    cap = 0.92 if len(q_letters) >= 5 else MIN_GUESS - 0.02
    return max(0.0, min(best, cap))


def name_score(query: str, candidate: str) -> float:
    """Best of spelling, normalised spelling and sound-alike similarity (0..1)."""
    s = fuzzy_score(query, candidate)
    cq, cc = canon(query), canon(candidate)
    if s >= 0.98:
        # 'notepad' is 'Notepad' rather than 'Notepad++' (same letters, different name)
        return s if cq == cc or not cq or not cc else min(s, 0.97)
    if cq and cc and (cq != norm(query) or cc != norm(candidate)):
        s = max(s, fuzzy_score(cq, cc) - 0.01)
    return max(s, sound_score(query, candidate))


# --------------------------------------------------------------------------- deciding
SURE = 0.9          # spelling-level match (exact / spacing / prefix / all words present)
LEAD = 0.06         # a weaker match must be this far ahead of the runner-up
MIN_GUESS = 0.7     # never act on anything weaker; offer it as a suggestion instead
SUGGEST = 0.55      # weakest score still worth mentioning


def rank(query: str, items: Iterable[T], names: Callable[[T], Iterable[str]],
         limit: int = 5, floor: float = SUGGEST) -> list[tuple[float, T]]:
    """Score every item by its best name (an item may have several: name, aliases, exe)."""
    scored = []
    for it in items:
        s = max((name_score(query, n) for n in names(it) if n), default=0.0)
        if s >= floor:
            scored.append((s, it))
    scored.sort(key=lambda x: -x[0])
    return scored[:limit]


def decide(ranked: list[tuple[float, T]], same: Callable[[T, T], bool] | None = None,
           sure: float = SURE, lead: float = LEAD, min_guess: float = MIN_GUESS,
           max_options: int = 4) -> tuple[T | None, list[T]]:
    """-> (chosen, []) when one candidate is clearly best, (None, options) when the user
    should be asked, (None, []) when nothing matches. `same(a, b)` marks near-duplicates
    (e.g. two windows of one app) that are not a real ambiguity."""
    if not ranked:
        return None, []
    top_s, top = ranked[0]
    rivals = [(s, it) for s, it in ranked[1:] if not (same and same(top, it))]
    second = rivals[0][0] if rivals else 0.0
    if top_s >= sure:
        if top_s >= 0.98 or top_s - second >= 0.01:
            return top, []
    elif top_s >= min_guess and top_s - second >= lead:
        return top, []
    options = [top]
    for s, it in rivals:
        if s >= max(SUGGEST, top_s - 0.15) and len(options) < max_options:
            options.append(it)
    return None, options


def did_you_mean(options: list[str], heard: str, what: str = "") -> str:
    """Tool-result text asking the model to check with the user."""
    opts = ", ".join(options[:-1]) + (f" or {options[-1]}" if len(options) > 1 else options[0])
    return (f"Not sure what '{heard}' means{(' (' + what + ')') if what else ''} - it may be a "
            f"speech-recognition mishearing. Did you mean: {opts}? Nothing was done; ask the user "
            f"which one (briefly).")
