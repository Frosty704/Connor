"""What Connor may say out loud about another agent's text. Spoken text never contains file paths,
file names, commands, URLs, code or IDs (they are unreadable as speech and may be private); those
stay on screen. Shared by the coding_agent and hermes modules."""
from __future__ import annotations

import re

_EXT = (r"py|pyi|js|mjs|cjs|ts|tsx|jsx|json|jsonc|md|txt|cfg|ini|toml|ya?ml|html?|css|scss|cs|cpp|cc|c|h|hpp"
        r"|rs|go|java|kt|rb|php|sh|bat|cmd|ps1|psm1|lua|sql|xml|csv|lock|env|log|exe|dll|so|dylib|vue|svelte"
        r"|swift|m|mm|gradle|sln|csproj|dart|ex|exs|zig|nim|r")
_PREP = r"(?:\b(?:in|at|to|from|of|into|under|inside)\s+)?"           # "in <path>" -> drop both
_PATTERNS = [
    re.compile(r"```.*?```", re.S),                                    # code blocks
    re.compile(_PREP + r"`[^`\n]*`", re.I),                            # inline code
    re.compile(_PREP + r"(?:\bhttps?://\S+|\bwww\.\S+)", re.I),        # URLs
    re.compile(_PREP + r"(?:\b[A-Za-z]:|\\\\)[\\/][^\s,;:()\"'<>]*[^\s,;:()\"'<>.]", re.I),   # Windows paths
    re.compile(_PREP + r"(?:~|\.{1,2})?(?:/[\w.@+-]+){2,}/?", re.I),   # unix-ish paths
    re.compile(_PREP + r"\b[\w.-]+(?:[\\/][\w.-]+)+", re.I),           # relative paths a/b/c
    re.compile(_PREP + rf"\b[\w-]+(?:\.[\w-]+)*\.(?:{_EXT})\b", re.I), # file names
    re.compile(r"\b[0-9a-f]{8,}\b", re.I),                             # hex ids / hashes
    re.compile(r"\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{14,}\b"),        # long mixed ids
    re.compile(r"(?m)^\s*[$>#]\s.*$"),                                  # shell lines
]
_MD = re.compile(r"[*_#>|~^]+")


def speakable(text: str, limit: int = 220) -> str:
    """Text safe to speak: paths, file names, code, commands, URLs and IDs removed."""
    s = str(text or "")
    for rx in _PATTERNS:
        s = rx.sub(" ", s)
    s = _MD.sub(" ", s)
    s = re.sub(r"\(\s*\)|\[\s*\]", " ", s)
    s = re.sub(r"\s+([,.;:!?])", r"\1", s)
    s = re.sub(r"([,;:])(?:\s*[,;:])+", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip(" ,;:-")
    if len(s) > limit:
        cut = s[:limit].rsplit(" ", 1)[0]
        s = cut.rstrip(" ,;:-") + "…"
    return s


def first_sentence(text: str, limit: int = 200) -> str:
    """The first sentence of the agent's message, made speakable (two when the first is a mere
    "Done." or similar)."""
    s = speakable(text, limit=2000)
    parts = re.findall(r".+?[.!?](?=\s|$)|.+$", s)
    out = ""
    for p in parts[:2]:
        out = f"{out} {p.strip()}".strip()
        if len(out) >= 14:                       # "Done." / "All set." alone say nothing
            break
    return speakable(out or s, limit)


def looks_like_question(text: str) -> bool:
    """Does the agent's final message end by asking the user something?"""
    tail = re.sub(r"[\s*_`)\]]+$", "", str(text or ""))[-1500:]
    if tail.endswith("?"):
        return True
    # the last few lines: agents often ask, then add a line about what they'll do next
    lines = [ln.strip().lower() for ln in tail.splitlines() if ln.strip()][-4:]
    asks = re.compile(r"\b(should i|do you want|would you like|which (one|option|of these|would you)|let me know|"
                      r"please confirm|can you (confirm|clarify|tell)|reply with|answer with|tell me (which|whether|if)|"
                      r"(pick|choose) (one|an option|between)|need (two |a few |some )?(answers?|your (answer|choice|decision)))\b")
    return any(asks.search(ln) for ln in lines) or any(ln.endswith("?") for ln in lines[-2:])
