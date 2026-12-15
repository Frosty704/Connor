"""Pure helpers for the VRChat chatbox: markdown stripping, the word-based scrolling
window and the send pacer. No I/O, fully unit-tested.

VRChat limits: 144 characters per message, 9 displayed lines, 5 messages per 5 s
(keep >= 1.5 s between messages to avoid a temporary chat blackout).
"""
from __future__ import annotations

import re
from collections import deque

from ...translate import languages

MAX_CHARS = 144                 # VRChat's own limit per message
MIN_INTERVAL_S = 1.6            # VRChat's rate limit: 5 messages in 5 s, at least 1.5 s apart
MAX_LINES = 9
TAG_CODES = {"en": "EN", "ja": "JP", "ko": "KR", "zh": "CN"}     # others: the upper-case language code


def vlen(s: str) -> int:
    """Length as VRChat (C#/UTF-16) counts it: emoji outside the BMP count as 2."""
    return len(s.encode("utf-16-le")) // 2


def lang_tag(code: str) -> str:
    lang = languages.resolve(code)
    base = lang.code if lang else (code or "").split("-")[0].lower()
    return TAG_CODES.get(base, base.upper())


def translation_tag(src: str, tgt: str) -> str:
    """"en", "ja" -> "[EN->JP]": what a translated message ends with."""
    return f"[{lang_tag(src)}->{lang_tag(tgt)}]"


# ------------------------------------------------------------------ markdown -> plain text
_FENCE = re.compile(r"```[^\n`]*\n?(.*?)```", re.S)
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\((?:[^()]|\([^)]*\))*\)")
_REF_LINK = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_INLINE_CODE = re.compile(r"`([^`]*)`")
_BOLD = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", re.S)
_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~", re.S)
_ITAL_STAR = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
_ITAL_UND = re.compile(r"(?<![\w_])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w_])")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+", re.M)
_QUOTE = re.compile(r"^\s{0,3}>\s?", re.M)
_HRULE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$", re.M)
_BULLET = re.compile(r"^[ \t]*[-*+•][ \t]+", re.M)
_TABLE_SEP = re.compile(r"^(?=[^\n]*\|)(?=[^\n]*-)[ \t|:-]+$", re.M)
_HTML = re.compile(r"</?[a-zA-Z][^>\n]*>")


def strip_markdown(text: str) -> str:
    """Markdown -> plain text. Keeps the words, drops the syntax. Newlines are kept
    (collapse_text decides what to do with them)."""
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    t = _FENCE.sub(lambda m: m.group(1), t)
    t = _IMAGE.sub(lambda m: m.group(1), t)
    t = _LINK.sub(lambda m: m.group(1), t)
    t = _REF_LINK.sub(lambda m: m.group(1), t)
    t = _INLINE_CODE.sub(lambda m: m.group(1), t)
    t = _HRULE.sub("", t)
    t = _TABLE_SEP.sub("", t)
    t = _HEADING.sub("", t)
    t = _QUOTE.sub("", t)
    t = _BULLET.sub("• ", t)
    for _ in range(2):                                   # nested **_x_**
        t = _BOLD.sub(lambda m: m.group(2), t)
        t = _STRIKE.sub(lambda m: m.group(1), t)
        t = _ITAL_STAR.sub(lambda m: m.group(1), t)
        t = _ITAL_UND.sub(lambda m: m.group(1), t)
    t = _HTML.sub("", t)
    # table rows: "| a | b |" -> "a · b"
    t = re.sub(r"^[ \t]*\|(.*)\|[ \t]*$", lambda m: " · ".join(c.strip() for c in m.group(1).split("|")), t,
               flags=re.M)
    return t


def collapse_text(text: str) -> str:
    """Plain chatbox text: markdown stripped, all whitespace (incl. newlines) collapsed to
    single spaces. A one-line text can never exceed the 9-line limit by explicit breaks."""
    return re.sub(r"\s+", " ", strip_markdown(text)).strip()


def limit_lines(text: str, max_lines: int = MAX_LINES) -> str:
    """Guarantee at most `max_lines` explicit lines: extra lines are joined onto the last."""
    lines = text.split("\n")
    if len(lines) <= max_lines:
        return text
    return "\n".join(lines[:max_lines - 1] + [" ".join(x.strip() for x in lines[max_lines - 1:] if x.strip())])


def truncate(text: str, max_chars: int = MAX_CHARS) -> str:
    """Fit into one message, cutting at a word boundary and adding an ellipsis."""
    if vlen(text) <= max_chars:
        return text
    out = ""
    for w in text.split(" "):
        cand = f"{out} {w}" if out else w
        if vlen(cand) + 1 > max_chars:
            break
        out = cand
    if not out:                                          # one giant word
        out = _split_word(text, max_chars - 1)[0]
    return out + "…"


# ------------------------------------------------------------------ scrolling window
def _split_word(word: str, budget: int) -> list[str]:
    """Cut a word longer than the budget into pieces (only case where a word is split)."""
    parts, cur = [], ""
    for ch in word:
        if cur and vlen(cur + ch) > budget:
            parts.append(cur)
            cur = ""
        cur += ch
    if cur:
        parts.append(cur)
    return parts


def chatbox_windows(text: str, max_chars: int = MAX_CHARS, prefix: str = "",
                    overlap: float = 0.5, suffix: str = "") -> list[str]:
    """Split text into chatbox messages using a word-based sliding window.

    The first message is as many leading words as fit. Each following message drops words
    from the start (keeping up to `overlap` of the budget of the previous message's tail
    for context) and appends as many new words as fit, until the last word has been shown.
    Every message is <= max_chars (prefix and suffix included), and every one carries the
    suffix; words are never cut unless a single word is longer than the budget; all words
    appear in order and none is lost.
    """
    max_chars = max(8, int(max_chars))
    prefix, suffix = prefix or "", suffix or ""
    budget = max_chars - vlen(prefix) - vlen(suffix)
    if budget < 8:                                       # silly prefix: drop it rather than the text
        prefix, budget = "", max_chars - vlen(suffix)
    if budget < 1:
        suffix, budget = "", max_chars
    words: list[str] = []
    for w in (text or "").split():                       # caller passes collapse_text() output
        words.extend(_split_word(w, budget) if vlen(w) > budget else [w])
    n = len(words)
    if not n:
        return []
    lens = [vlen(w) for w in words]

    def width(i: int, j: int) -> int:                    # words[i:j] joined by single spaces
        return sum(lens[i:j]) + max(0, j - i - 1)

    def extend(i: int) -> int:
        j = i + 1
        while j < n and width(i, j + 1) <= budget:
            j += 1
        return j

    keep = max(0.0, min(1.0, overlap)) * budget
    spans = []
    i, j = 0, extend(0)
    spans.append((i, j))
    while j < n:
        k = j                                            # new start; k == j -> no overlap
        while k - 1 > i and width(k - 1, j + 1) <= budget and width(k - 1, j) <= keep:
            k -= 1
        i, j = k, extend(k)
        spans.append((i, j))
    return [limit_lines(prefix + " ".join(words[a:b]) + suffix) for a, b in spans]


# ------------------------------------------------------------------ pacing
class Pacer:
    """Enforces >= min_interval between messages and <= max_count per window_s
    (sliding window, so any window_s-long span contains at most max_count sends)."""

    def __init__(self, min_interval: float = 1.6, max_count: int = 5, window_s: float = 5.0,
                 margin: float = 0.1) -> None:
        self.min_interval = float(min_interval)
        self.max_count = int(max_count)
        self.window_s = float(window_s) + margin
        self._times: deque[float] = deque(maxlen=self.max_count)

    def delay(self, now: float) -> float:
        d = 0.0
        if self._times:
            d = max(d, self._times[-1] + self.min_interval - now)
            if len(self._times) >= self.max_count:
                d = max(d, self._times[0] + self.window_s - now)
        return max(0.0, d)

    def record(self, now: float) -> None:
        self._times.append(now)

    @property
    def last(self) -> float | None:
        return self._times[-1] if self._times else None
