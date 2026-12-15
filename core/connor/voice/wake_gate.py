"""Wake-word gate: the privacy boundary between speech recognition and Connor.

In voice-activated ("wake") mode the microphone is always open and every recognizer
result passes through `WakeGate.feed()` - and NOTHING else may look at raw recognizer
text. The gate returns only what was said AFTER the wake word (or, after a bare wake
word, the next utterance within the follow-up window). Text before the wake word, and
everything said while no wake word was heard, is dropped here: it never reaches the
agent, chat, history, memory, UI/VR events, logs or telemetry.

Rules for callers (enforced by tests):
  * hand raw text to `feed()` and drop your reference right after;
  * never log, emit, store or post-correct raw text - only `GateOutput.text`;
  * the gate itself keeps no transcript (only the matcher's static wake-word keys and
    a timestamp for the follow-up window).

Matching: normalised spelling plus a sound-alike key (Metaphone via connor.names), so
common mishearings of the name count (one vowel or a doubled letter off, a possessive
"'s", the name split into two words), while ordinary words that merely look similar
("corner", "honor") do not.
"""
from __future__ import annotations

import difflib
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .. import names

# words that never take part in a sound-alike match (joins like "con or" are not a name)
_FUNCTION = set("""
a an the and or but if of to in on at by for with from as is are was were be been am it its
i you he she we they me him her us them my your his our their this that these those not no so
do did does have has had will would can could should what who when where why how there here
just up out all some any too very then than also only into over off about hey hi hello ok okay
""".split())

# ordinary words that sound like plausible names: only an exact (spelled) wake word counts
_COMMON = _FUNCTION | set("""
corner honor honour cornered cannon canon con cone cones connect connected connection
conference concern common comment comer coroner donor owner order other mother brother water
""".split())

_TOKEN = re.compile(r"[^\W_]+(?:['’][^\W_]+)?", re.UNICODE)
_LEAD_PUNCT = re.compile(r"^[\s,.;:!?…\-–—'\"’]+")


def _letters(s: str) -> str:
    return re.sub(r"[^a-z]", "", s.lower())


def _strip_possessive(tok: str) -> str:
    return re.sub(r"['’]s$", "", tok, flags=re.I)


@dataclass
class GateOutput:
    kind: str           # "partial" | "final" | "wake" (bare wake word: follow-up window opened)
    text: str = ""      # post-wake text only ("" for "wake")
    start: int = 0      # char offset in the fed text where `text` begins (audio handoff: the
                        # wake word ends before this; 0 = the whole utterance is the prompt)
    wake_end: int = 0   # char offset right after the wake word (0 = no wake word in this text)


class WakeMatcher:
    """Finds the wake word (one or more words) in a list of tokens."""

    def __init__(self, wake_word: str):
        self.phrase = " ".join(names.norm(wake_word).split())
        self.letters = _letters(self.phrase)
        self.n = max(1, len(self.phrase.split()))
        self.key = names.sound_key(self.letters) if len(self.letters) >= 3 else ""

    @property
    def valid(self) -> bool:
        return bool(self.letters)

    def _span_matches(self, toks: list[str]) -> bool:
        joined = _letters("".join(_strip_possessive(t) for t in toks))
        if not joined:
            return False
        if joined == self.letters:
            return True                                       # exact (any spacing / casing)
        if not self.key or len(self.letters) < 4:
            return False                                      # short wake words: exact only
        low = [_strip_possessive(t).lower() for t in toks]
        if any(t in _FUNCTION or len(_letters(t)) < 2 for t in low) and len(toks) > 1:
            return False                                      # "con or" is not a name
        if len(toks) == 1 and low[0] in _COMMON:
            return False                                      # "corner", "honor", ...
        if abs(len(joined) - len(self.letters)) > 2:
            return False
        if names.sound_key(joined) != self.key:
            return False
        spell = difflib.SequenceMatcher(None, joined, self.letters).ratio()
        return spell >= 0.6

    def find(self, text: str) -> tuple[int, int] | None:
        """(start, end) character span of the first wake-word occurrence, or None."""
        if not self.valid:
            return None
        toks = [(m.start(), m.end(), m.group(0)) for m in _TOKEN.finditer(text)]
        for i in range(len(toks)):
            # the wake phrase's own length, one fewer and one more token (split / merged words)
            for k in sorted({self.n, self.n + 1, max(1, self.n - 1)}):
                if i + k > len(toks):
                    continue
                span = toks[i:i + k]
                if self._span_matches([t[2] for t in span]):
                    return span[0][0], span[-1][1]
        return None


class WakeGate:
    """State: "waiting" (only the wake word gets through) or "armed" (a bare wake word was
    heard; the next utterance within `follow_s` is the prompt)."""

    def __init__(self, wake_word: str, follow_s: float = 6.0, clock: Callable[[], float] = time.monotonic,
                 anchored: bool = False):
        self.matcher = WakeMatcher(wake_word)
        self.follow_s = float(follow_s)
        self.clock = clock
        self.anchored = anchored        # the wake word counts only as the first thing said (voice/gated.py)
        self.state = "waiting"
        self._armed_until = 0.0
        self._partial_open = False      # a post-wake partial was shown for the current utterance
        self._lock = threading.RLock()  # fed on the event loop, checked from audio threads

    # ------------------------------------------------------------------ control
    def arm(self, now: float | None = None) -> None:
        """Activate without the wake word (talk button / hotkey)."""
        now = self.clock() if now is None else now
        with self._lock:
            self.state, self._armed_until = "armed", now + self.follow_s

    def reset(self) -> None:
        with self._lock:
            self.state, self._armed_until, self._partial_open = "waiting", 0.0, False

    def expired(self, now: float | None = None) -> bool:
        """Armed window over -> back to waiting. True when it just expired."""
        now = self.clock() if now is None else now
        with self._lock:
            if self.state == "armed" and now > self._armed_until:
                self.reset()
                return True
            return False

    @property
    def armed(self) -> bool:
        return self.state == "armed"

    # ------------------------------------------------------------------ the gate
    @staticmethod
    def _clean(text: str, start: int) -> tuple[str, int]:
        """text[start:] without leading punctuation -> (post text or "", its char offset)."""
        rest = text[start:]
        m = _LEAD_PUNCT.match(rest)
        off = start + (m.end() if m else 0)
        post = text[off:].rstrip()
        return (post, off) if re.search(r"[^\W_]", post) else ("", off)

    def hold(self) -> bool:
        """An utterance that began inside the follow-up window is in progress: keep the window
        open until its result is fed (it would otherwise expire mid-sentence). -> armed?"""
        with self._lock:
            self.expired()
            if self.state == "armed":
                self._armed_until = float("inf")
                return True
            return False

    def feed(self, text: str, final: bool = True, now: float | None = None) -> GateOutput | None:
        """Raw recognizer text in; post-wake text out (or None: nothing may be shown)."""
        with self._lock:
            return self._feed(text, final, now)

    def authorized(self, text: str, final: bool = True) -> GateOutput | None:
        """Result for audio that was recorded only AFTER this gate opened (a capture started
        because of `armed`): all of it is the request. A repeated wake word at the very start
        is dropped. A final closes the window; partials leave the state alone."""
        with self._lock:
            text = text or ""
            span = self.matcher.find(text)
            if span and not self._clean(text[:span[0]], 0)[0]:
                post, off = self._clean(text, span[1])
            else:
                post, off = self._clean(text, 0)
            if final:
                self.reset()
            return GateOutput("final" if final else "partial", post, off, 0) if post else None

    def _feed(self, text: str, final: bool, now: float | None) -> GateOutput | None:
        now = self.clock() if now is None else now
        text = text or ""
        self.expired(now)
        if self.state == "armed":
            span = self.matcher.find(text)
            # repeating the wake word in the follow-up ("<name> - what's the time") is fine
            if span and not self._clean(text[:span[0]], 0)[0]:
                post, off = self._clean(text, span[1])
                wake_end = span[1]
            else:
                post, off = self._clean(text, 0)
                wake_end = 0
            if not final:
                if post:
                    self._partial_open = True
                    self._armed_until = max(self._armed_until, now + self.follow_s)
                    return GateOutput("partial", post, off, wake_end)
                return None
            if post:
                self.reset()
                return GateOutput("final", post, off, wake_end)
            self._armed_until = now + self.follow_s    # an empty final keeps the window open
            return None
        span = self.matcher.find(text)
        if span is None or (self.anchored and self._clean(text[:span[0]], 0)[0]):
            return None                     # no wake word: nothing at all leaves the gate
        post, off = self._clean(text, span[1])
        if not final:
            if not self._partial_open:
                self._partial_open = True
                return GateOutput("wake", "", off, span[1]) if not post else GateOutput("partial", post, off, span[1])
            return GateOutput("partial", post, off, span[1]) if post else None
        self._partial_open = False
        if post:
            return GateOutput("final", post, off, span[1])
        self.arm(now)                       # bare wake word: the next utterance is the prompt
        return GateOutput("wake", "", off, span[1])
