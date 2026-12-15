"""Turn streamed LLM markdown into speakable sentences."""
from __future__ import annotations

import re

MAX_CLAUSE = 200          # split long sentences on commas/semicolons past this length
HARD_MAX = 320            # force a split on whitespace past this

_FENCE = re.compile(r"```.*?(```|$)", re.S)
_URL = re.compile(r"\bhttps?://[^\s)\]>]+|\bwww\.[^\s)\]>]+", re.I)
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\(([^)]*)\)")
_INLINE_CODE = re.compile(r"`([^`]*)`")
_HEADER = re.compile(r"^\s{0,3}#{1,6}\s*", re.M)
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d{1,3}[.)])\s+", re.M)
_QUOTE = re.compile(r"^\s*>\s?", re.M)
_HR = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$", re.M)
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$", re.M)
_EMPH = re.compile(r"(\*\*|__|\*|_|~~)(?=\S)(.+?)(?<=\S)\1")
_HTML = re.compile(r"</?[a-zA-Z][^>]*>")


def strip_markdown(text: str) -> str:
    """Markdown -> plain speech text. Code blocks -> 'code omitted', URLs -> 'link'."""
    t = _FENCE.sub(" (code omitted). ", text)
    t = _MD_LINK.sub(lambda m: m.group(1) if m.group(1).strip() else "link", t)
    t = _URL.sub("link", t)
    t = _INLINE_CODE.sub(lambda m: m.group(1), t)
    t = _HR.sub("", t)
    t = _TABLE_SEP.sub("", t)
    t = _HEADER.sub("", t)
    t = _BULLET.sub("", t)
    t = _QUOTE.sub("", t)
    for _ in range(2):
        t = _EMPH.sub(r"\2", t)
    t = _HTML.sub("", t)
    t = re.sub(r"^[ \t]*\|(.*?)\|?[ \t]*$", lambda m: m.group(1).strip(), t, flags=re.M)
    t = re.sub(r"\s*\|\s*", ", ", t)
    t = re.sub(r"[*#`~]+", "", t)
    t = re.sub(r"(?<!\w)_+|_+(?!\w)", " ", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r" *\n *", "\n", t)
    t = re.sub(r"\s+([,.!?;:])", r"\1", t)
    t = re.sub(r"([.!?])\s*\(code omitted\)\.", r"\1 (code omitted).", t)
    return t.strip()


# sentence end: . ! ? (optionally followed by quotes/brackets) then whitespace; or a newline.
_ABBREV = {"mr", "mrs", "ms", "dr", "st", "vs", "etc", "e.g", "i.e", "approx", "no", "jr", "sr", "inc", "ltd"}
_END = re.compile(r"([.!?…]+[\"')\]]*)(\s+)|\n+")


def _is_abbrev(before: str) -> bool:
    w = re.split(r"\s", before.rstrip(".").strip())[-1].lower() if before.strip() else ""
    if w in _ABBREV:
        return True
    if re.fullmatch(r"[a-z]", w):            # initials like "J."
        return True
    return False


def _split_long(s: str) -> list[str]:
    out = []
    while len(s) > MAX_CLAUSE:
        cut = -1
        for m in re.finditer(r"[,;:—–]\s", s[:HARD_MAX]):
            if m.end() >= 40:
                cut = m.end()
                if m.end() >= MAX_CLAUSE:
                    break
        if cut == -1 and len(s) > HARD_MAX:
            cut = s.rfind(" ", 40, HARD_MAX)
            cut = cut + 1 if cut > 0 else HARD_MAX
        if cut == -1:
            break
        out.append(s[:cut].strip())
        s = s[cut:].lstrip()
    if s.strip():
        out.append(s.strip())
    return out


def _speakable(s: str) -> bool:
    return bool(re.search(r"[\w]", s))


class SentenceChunker:
    """feed() streamed markdown; returns complete, cleaned sentences ready for TTS.

    Code fences are held back until closed so their content is never spoken."""

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, delta: str) -> list[str]:
        self._buf += delta
        return self._drain(final=False)

    def flush(self) -> list[str]:
        out = self._drain(final=True)
        self._buf = ""
        return out

    @staticmethod
    def _sentence_end(buf: str, limit: int) -> int | None:
        pos = 0
        while True:
            m = _END.search(buf, pos, limit)
            if not m:
                return None
            if m.group(0).startswith("\n"):
                return m.end()
            before = buf[:m.start(1)]
            # decimals ("3.5") never match (no whitespace after the dot); abbreviations do
            if m.group(1).startswith(".") and len(m.group(1)) == 1 and _is_abbrev(before):
                pos = m.end()
                continue
            return m.end()

    def _drain(self, final: bool) -> list[str]:
        raw: list[str] = []
        while True:
            buf = self._buf
            fences = [m.start() for m in re.finditer(r"```", buf)]
            limit = len(buf)
            cut = None
            if fences:
                f0 = fences[0]
                limit = f0                       # never cut inside a code fence
                cut = self._sentence_end(buf, f0)
                if cut is None:
                    if buf[:f0].strip():
                        cut = f0                 # text before the fence is its own chunk
                    elif len(fences) >= 2:
                        cut = fences[1] + 3      # the whole fence becomes "code omitted"
                    elif final:
                        cut = len(buf)
                    else:
                        break                    # wait for the fence to close
            else:
                cut = self._sentence_end(buf, limit)
            if cut is None:
                # very long run without punctuation: cut on a clause boundary
                seg = buf[:limit]
                if len(seg) > HARD_MAX:
                    parts = _split_long(seg)
                    if len(parts) > 1:
                        cut = len(seg) - len(parts[-1])
                        # find the actual cut in the original (whitespace may differ)
                        idx = buf.find(parts[-1][:20], max(0, cut - 5))
                        cut = idx if idx > 0 else cut
                if cut is None:
                    break
            raw.append(buf[:cut])
            self._buf = buf[cut:]
        if final and self._buf.strip():
            raw.append(self._buf)
            self._buf = ""
        out: list[str] = []
        for r in raw:
            clean = strip_markdown(r)
            for line in clean.split("\n"):
                for piece in _split_long(line.strip()):
                    if _speakable(piece):
                        out.append(piece)
        return out


def split_sentences(text: str) -> list[str]:
    c = SentenceChunker()
    return c.feed(text) + c.flush()
