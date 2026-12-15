"""The owner-vocabulary guard: casual texting words the owner almost never uses, computed from their own messages.

Why: in the 120-case ablation every configuration over-used a generic casual-texting vocabulary (ok, bro, yea, lol, lmao,
kinda, ur, tho, nah, bet, lowkey, fr, tbh...) that the owner barely uses. `owner_avoid_words` finds those words from the
owner's own pre-cut replies; the 'avoid_words' patch (configs.py) puts them in one line of the system prompt (variant G) and
'avoid_words_check' regenerates a reply once when it still has one (variant H).

Standard library only, no model, no network, no message text in anything this module returns but the words of a fixed list.

The list and the rule (kept simple on purpose):

* CANDIDATES: a fixed list of common casual texting words = the benchmark's own SLANG set (stylometry.SLANG) plus the laugh
  words lol, lmao, lmfao, haha. A token is first NORMALIZED: a stretched laugh ("loool", "lmaooo", "ahahaha") is lol / lmao /
  lmfao / haha, and a stretched word ("yeaaa", "broooo") loses its repeated letters when that gives a candidate.
* The owner's rate of a word = the share of the owner's MESSAGES that contain it at least once (the unit of the benchmark's
  own `slang` and `laugh` features, and of the finding this comes from).
* A word is listed when the owner's rate is under MAX_OWNER_RATE (0.3% of messages by default; the CLI's --avoid-max-pct). A word
  the owner uses at 2% never passes.
* Most generic first, by the order of GENERIC_FIRST (a judgement of how common each is in casual texting, not a measurement).
  At most `k` words. Fewer than MIN_MESSAGES owner messages: nothing is listed (a rate over fewer is noise).
* There is no "relative to other people" rule on purpose: in the real chats the friends say these words as often as the owner
  does, so a rule like "under a fifth of the friends' rate" removes exactly the words that matter and keeps junk nobody says.
"""
from __future__ import annotations

import re
from typing import Iterable, Sequence

from . import stylometry as sty

Reply = Sequence[str]

MAX_OWNER_RATE = 0.003          # the owner says it in fewer than 0.3% of their messages
MIN_MESSAGES = 300              # fewer owner messages than this: no list
K = 12
LAUGH_FORMS = {                 # canonical laugh word -> its stretched forms
    "lol": re.compile(r"l+o+l+(?:o+l+)*"),
    "lmfao": re.compile(r"l+m+f+a+o+"),
    "lmao": re.compile(r"l+m+a+o+"),
    "haha": re.compile(r"h+a+(?:h+a+)+h*"),
}
LAUGH = tuple(LAUGH_FORMS)
# the most generic first (a judgement of how common each is in casual texting, not a measurement); every other candidate
# follows in alphabetical order
GENERIC_FIRST = ("ok", "lol", "yeah", "bro", "yea", "lmao", "kinda", "nah", "ur", "tho", "haha", "bet", "lowkey", "fr", "tbh",
                 "ngl", "idk", "omg", "bruh", "dude", "yep", "yup", "gonna", "wanna", "okay", "lmfao", "fam", "deadass", "cuz",
                 "ya", "u")
CANDIDATES = tuple(dict.fromkeys([*GENERIC_FIRST, *sorted(sty.SLANG | set(LAUGH))]))
_CAND = frozenset(CANDIDATES)
LINE = "{me} almost never uses these words, so don't: {words}"
NUDGE = ("Don't use {these}: {words}. {me} almost never writes {them}. Write the reply the way {me} otherwise does.")
_RUN3, _RUN2 = re.compile(r"(.)\1{2,}"), re.compile(r"(.)\1+")


def normalize(token: str) -> str:
    """A lower-case token as the candidate it is a form of, else unchanged: 'lmaooo' -> 'lmao', 'yeaaa' -> 'yea'."""
    t = (token or "").lower()
    if t in _CAND:
        return t
    for name, rx in LAUGH_FORMS.items():
        if rx.fullmatch(t):
            return name
    if len(t) > 2:
        for rx in (_RUN3, _RUN2):
            c = rx.sub(r"\1", t)
            if len(c) >= 2 and c in _CAND:
                return c
    return t


def _words_of(message: str) -> set[str]:
    """The candidate words a message contains (whole words only)."""
    return {n for n in map(normalize, sty.tokens(message)) if n in _CAND}


def message_rates(replies: Iterable[Reply]) -> tuple[dict[str, float], int]:
    """({candidate: share of messages that contain it}, number of messages)."""
    msgs = sty.sample_messages(list(replies))
    counts: dict[str, int] = {}
    for m in msgs:
        for w in _words_of(m):
            counts[w] = counts.get(w, 0) + 1
    n = len(msgs)
    return ({w: c / n for w, c in counts.items()} if n else {}), n


def owner_avoid_words(owner_replies: Iterable[Reply], k: int = K, *, max_rate: float | None = None,
                      min_messages: int | None = None) -> list[str]:
    """The common casual texting words the owner almost never uses, most generic first, at most `k`.

    `owner_replies`: the owner's real replies from BEFORE the cut and nothing else (a held-out reply can't get in: it takes
    only what it is handed)."""
    floor = MIN_MESSAGES if min_messages is None else min_messages
    top = MAX_OWNER_RATE if max_rate is None else max_rate
    own, n = message_rates(owner_replies)
    if n < floor or k <= 0:
        return []
    return [w for w in CANDIDATES if own.get(w, 0.0) < top][:k]


def line(words: Sequence[str]) -> str:
    """The prompt line, `{me}` left in to be filled when the prompt is built."""
    return LINE.format(me="{me}", words=", ".join(words))


def found(messages: Iterable[str], words: Sequence[str]) -> list[str]:
    """The listed words (in list order) that a reply's messages contain as whole words, stretched forms included."""
    have: set[str] = set()
    for m in messages:
        have |= _words_of(str(m or ""))
    return [w for w in words if w in have]


def nudge(me: str, hits: Sequence[str]) -> str:
    one = len(hits) == 1
    return NUDGE.format(these="this word" if one else "these words", words=", ".join(hits), me=me, them="it" if one else "them")


# the guards a regeneration leaves on the reply (Row.guards), so a report can count them
G_REGEN = "regenerated for an avoided word"
G_STILL = "avoided word still there after regeneration"
G_EMPTY = "regeneration was empty: first reply kept"
G_FAILED = "regeneration failed: first reply kept"
REGEN_GUARDS = (G_REGEN, G_STILL, G_EMPTY, G_FAILED)
ASSUMED_REGEN_RATE = 0.30        # the dry run's guess of the share of replies that need the one regeneration (no measurement yet)


def regen_counts(rows: Iterable, configs: Iterable[str]) -> dict[str, dict]:
    """Per configuration: replies, regenerations (a reply with any REGEN_GUARDS entry made one extra model call), those
    whose second reply still had an avoided word, and those that kept the first reply."""
    out = {c: {"replies": 0, "regenerations": 0, "still_has_word": 0, "kept_first": 0} for c in configs}
    for r in rows:
        d = out.get(r.config)
        if d is None or not r.ran:
            continue
        d["replies"] += 1
        g = set(r.guards)
        if g & set(REGEN_GUARDS):
            d["regenerations"] += 1
        d["still_has_word"] += G_STILL in g
        d["kept_first"] += bool(g & {G_EMPTY, G_FAILED})
    return out
