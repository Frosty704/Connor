"""The calibration block: the owner's own measured texting rates, as plain numbers, for the end of the system prompt
(the 'calibration' patch of configs.py appends it).

The numbers are computed with the benchmark's own feature code (stylometry.surface_features) over the owner's real
replies from the last --calib-days days (default 60) BEFORE the cut (`dataset.recent_window`, a slice of `Dataset.pool`:
the all-time pool is an older, different writer), never over the held-out replies: `rates()` takes the replies and
nothing else, so there is no way to hand it the truth by accident. The block says what the rates are ("about 1 in 8 messages
ends with punctuation"), gives no 'never' or 'always' rule, and is meant to stay under ~120 tokens (tokens = chars / 4,
as everywhere in this harness). `{me}` is filled in with the owner's name when the prompt is built, so neither the name
nor any message text is in what this module returns.
"""
from __future__ import annotations

import statistics
from typing import Sequence

from . import stylometry as sty

Reply = Sequence[str]
HEADING = "## How {me} actually texts (measured on their own messages)"
MAX_TOKENS = 120


def plain_rate(r: float) -> str:
    """A share as words: 0.125 -> 'about 1 in 8', 0.9 -> 'about 9 in 10', 0.004 -> 'fewer than 1 in 100'."""
    if r < 0.01:
        return "fewer than 1 in 100"
    if r < 0.5:
        return f"about 1 in {max(2, round(1 / r))}"
    if r <= 0.9:
        return f"about {round(r * 10)} in 10"
    return f"about {min(99, round(r * 100))} in 100" if r < 0.995 else "nearly all"


def rates(pool: Sequence[Reply]) -> dict:
    """The owner's rates over `pool` (their recent real replies from before the cut): shares of messages, typical (median)
    message length, messages per reply, and the share the most common opener has of all replies."""
    msgs = sty.sample_messages(pool)
    if not msgs:
        raise ValueError("no real replies from before the cut: nothing to measure")
    f = sty.surface_features(pool)
    return {"end_punct": f["end_punct"], "question": f["question"], "exclaim": f["exclaim"], "all_lower": f["all_lower"],
            "laugh": f["laugh"], "slang": f["slang"], "msgs_per_reply": f["msgs_per_reply"],
            "top_opener_share": f["top_opener_share"],
            "words_median": statistics.median(len(m.split()) for m in msgs),
            "chars_median": statistics.median(len(m) for m in msgs),
            "messages": len(msgs), "replies": sum(1 for r in pool if sty.messages(r))}


def template(pool: Sequence[Reply]) -> str:
    """The block for the owner's rates, with `{me}` left in the heading to be filled when the prompt is built."""
    return render(rates(pool))


def render(x: dict) -> str:
    def bare(r: float) -> str:                      # the later shares of a sentence: no second "about"
        return plain_rate(r).replace("about ", "")
    top = plain_rate(x["top_opener_share"])
    opener = (f"openers vary: the top first word starts only {top} replies" if x["top_opener_share"] < 0.2
              else f"the top first word starts {top} replies")
    return "\n".join([
        HEADING,
        f"- {plain_rate(x['end_punct'])} messages end with punctuation, {bare(x['question'])} have a question mark, "
        f"{bare(x['exclaim'])} an exclamation mark",
        f"- {plain_rate(x['all_lower'])} messages are all lowercase",
        f"- {plain_rate(x['laugh'])} messages have a laugh word (lol, haha), {bare(x['slang'])} a slang word (yeah, idk)",
        f"- typical message: {x['words_median']:g} words, {x['chars_median']:g} chars; {x['msgs_per_reply']:.1f} messages per reply",
        f"- {opener}",
    ])
