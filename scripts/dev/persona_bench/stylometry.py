"""Stylometry for short chat replies (standard library only, no model, no network).

The measures follow Fulcrum's Echo (https://echo.fulcrum.inc/), adapted to chat:

* Burrows's Delta, cosine version (Smith and Aldridge 2011): relative frequencies of function words, z-scored,
  then the cosine distance between the two z vectors.
* Text distortion (Stamatatos 2017, "DV-MA"): every letter of a word that is not a function word becomes `*`,
  every digit `#`; character 3-grams of what is left (function words, punctuation, spacing, emoji).
* Surface features: lengths, bursts per reply, punctuation, casing, emoji, laughter, slang, questions, lexical
  richness (MATTR) and how much the openers and closers repeat (the c412d7d echo problem).
* POS n-grams are NOT done: no tagger (nltk, spacy...) is installed in core\\.venv. Function-word and distortion
  n-grams carry most of what POS bigrams would, and nothing was added.

Everything compares SAMPLES, not single replies. A chat reply is 5 to 20 words, far too little for a stable
distance, so a sample is many replies pooled (one configuration's replies to the held-out cases). To say how big
a distance is, `Background` is fitted on many same-sized samples of the owner's real replies: a feature's spread
across those samples is its noise, and every distance is in units of that noise.

A reply is a list of messages (a burst); a sample is a list of replies.
"""
from __future__ import annotations

import math
import random
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field
from typing import Sequence

Reply = Sequence[str]

# ---------------------------------------------------------------------------------------------- word lists
FUNCTION_WORDS = tuple(sorted(set("""
a about above after again against all also am an and any are as at be because been before being below between both but
by can could did do does doing down during each few for from further had has have having he her here hers herself him
himself his how i if in into is it its itself just me more most my myself no nor not now of off on once only or other
our ours out over own same she should so some such than that the their theirs them then there these they this those
through to too under until up very was we were what when where which while who whom why will with would you your yours
yourself
dont don't cant can't wont won't didnt didn't doesnt doesn't isnt isn't arent aren't wasnt wasn't werent weren't
havent haven't hasnt hasn't wouldnt wouldn't couldnt couldn't shouldnt shouldn't
im i'm ive i've ill i'll id i'd youre you're youve you've youll you'll thats that's whats what's theres there's
hes he's shes she's lets let's theyre they're weve we've were
""".split())))
FUNCTION_SET = frozenset(FUNCTION_WORDS)

SLANG = frozenset("""
lol lmao lmfao rofl haha hahaha idk tbh ngl fr omg wtf wth smh fyi brb irl ikr afaik wyd hbu np ty thx pls plz omw
imo imho ig rn bro bruh dude fam yo yea yeah yep yup nah nope ok okay kk k gonna wanna gotta kinda sorta tho cuz cus
ya u ur r bc cause lowkey highkey deadass bet cap ez gg
""".split())

DROPPED_APOSTROPHE = frozenset("""
dont cant wont didnt doesnt isnt arent wasnt werent havent hasnt wouldnt couldnt shouldnt im ive youre youve thats
whats theres lets theyre
""".split())

_WORD = re.compile(r"[a-z0-9]+(?:'[a-z0-9]+)*")
_UNICODE_EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\U0001F000-\U0001F2FF]")
_CUSTOM_EMOJI = re.compile(r"<a?:\w{2,32}:\d+>|(?<![\w<]):[A-Za-z0-9_]{2,32}:(?!\d)")
_LAUGH = re.compile(r"(?<![\w:])(?:l+o+l+(?:o+l+)*|l+m+f*a+o+|ha(?:ha)+h?|he(?:he)+|xd+|rofl+)(?![\w:])", re.I)
_LINK = re.compile(r"https?://\S+", re.I)
_CLOSING_EMOJI = re.compile(r"(<a?:\w{2,32}:\d+>|:[A-Za-z0-9_]{2,32}:|[\U0001F300-\U0001FAFF\u2600-\u27BF])\ufe0f?\s*$")
_CHUNK = re.compile(r"[A-Za-z0-9']+|<a?:\w{2,32}:\d+>|[^A-Za-z0-9']", re.S)
CUSTOM_EMOJI_MARK = "\u263a"            # a custom emoji is one symbol in the distorted text: its name is content, not style


def messages(reply: Reply) -> list[str]:
    return [m.strip() for m in reply if m and m.strip()]


def sample_messages(sample: Sequence[Reply]) -> list[str]:
    return [m for r in sample for m in messages(r)]


def tokens(text: str) -> list[str]:
    """Lower-cased word tokens, curly apostrophes straightened, custom emoji and links left out."""
    t = _CUSTOM_EMOJI.sub(" ", _LINK.sub(" ", text)).lower().replace("\u2019", "'")
    return _WORD.findall(t)


# ---------------------------------------------------------------------------------------------- text distortion
def distort(text: str) -> str:
    """Stamatatos' DV-MA: letters of every non-function word -> `*`, digits -> `#`. Function words,
    punctuation, spacing, emoji and line breaks stay."""
    out: list[str] = []
    for piece in _CHUNK.findall(text.replace("\u2019", "'")):
        if piece.startswith("<") and len(piece) > 3:
            out.append(CUSTOM_EMOJI_MARK)
        elif piece[0].isalnum() or piece[0] == "'":
            if piece.lower() in FUNCTION_SET:
                out.append(piece.lower())
            else:
                out.append("".join("#" if ch.isdigit() else "*" if ch.isalpha() else ch for ch in piece))
        else:
            out.append(piece)
    return _CUSTOM_EMOJI.sub(CUSTOM_EMOJI_MARK, "".join(out))


def distortion_profile(sample: Sequence[Reply], n: int = 3) -> Counter:
    """Character n-gram counts of the distorted messages, each framed so that how a message starts and
    ends counts (a one-word message is its own pattern)."""
    c: Counter = Counter()
    for m in sample_messages(sample):
        s = "\x02" + distort(m) + "\x03"
        c.update(s[i:i + n] for i in range(max(0, len(s) - n + 1)))
    return c


def cosine(a: dict, b: dict, sublinear: bool = False) -> float:
    if not a or not b:
        return 0.0
    f = (lambda v: 1.0 + math.log(v)) if sublinear else float
    dot = sum(f(v) * f(b[k]) for k, v in a.items() if k in b)
    na = math.sqrt(sum(f(v) ** 2 for v in a.values()))
    nb = math.sqrt(sum(f(v) ** 2 for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def distortion_distance(a: Sequence[Reply], b: Sequence[Reply]) -> float:
    """1 - cosine of the two samples' distorted 3-gram profiles (0 = same, 1 = nothing in common)."""
    return 1.0 - cosine(distortion_profile(a), distortion_profile(b), sublinear=True)


# ---------------------------------------------------------------------------------------------- surface features
SURFACE_FEATURES = (
    # per message
    "chars_mean", "chars_sd", "words_mean",
    "lower_start", "all_lower", "end_punct", "end_period", "question", "exclaim", "ellipsis", "comma",
    "emoji", "custom_emoji", "laugh", "slang", "dropped_apostrophe", "all_caps_word", "digit", "link",
    # per reply
    "msgs_per_reply", "single_message_reply",
    # lexical richness
    "mattr", "word_len_mean",
    # repetition (the echo problem)
    "top_opener_share", "top_closer_share", "distinct_opener_ratio",
)


def opener(reply: Reply) -> str:
    """The first word of the reply (lower case, no punctuation); a lone leading emoji counts as the word."""
    ms = messages(reply)
    if not ms:
        return ""
    m = _CUSTOM_EMOJI.match(ms[0]) or _UNICODE_EMOJI.match(ms[0])
    if m:
        return m.group(0)
    w = tokens(ms[0])
    return w[0] if w else ""


def closer(reply: Reply) -> str:
    """What the reply's last message ends on: a closing emoji if there is one, else its last word."""
    ms = messages(reply)
    if not ms:
        return ""
    m = _CLOSING_EMOJI.search(ms[-1])
    if m:
        return m.group(1)
    w = tokens(ms[-1])
    return w[-1] if w else ""


def mattr(words: list[str], window: int = 50) -> float:
    """Moving-average type-token ratio: lexical richness that doesn't fall just because the sample is long."""
    if not words:
        return 0.0
    if len(words) <= window:
        return len(set(words)) / len(words)
    seen: Counter = Counter(words[:window])
    total = len(seen)
    n = 1
    for i in range(window, len(words)):
        out, inn = words[i - window], words[i]
        seen[out] -= 1
        if not seen[out]:
            del seen[out]
        seen[inn] += 1
        total += len(seen)
        n += 1
    return total / (n * window)


def _modal_share(keys: list[str]) -> float:
    keys = [k for k in keys if k]
    return max(Counter(keys).values()) / len(keys) if keys else 0.0


def _rate(flags: list[bool]) -> float:
    return sum(flags) / len(flags) if flags else 0.0


def surface_features(sample: Sequence[Reply]) -> dict[str, float]:
    """Every SURFACE_FEATURES value for a sample of replies. Rates are shares of messages (or of replies for
    msgs_per_reply, single_message_reply and the repetition features)."""
    msgs = sample_messages(sample)
    nonempty = [r for r in sample if messages(r)]
    toks = [t for m in msgs for t in tokens(m)]
    chars = [len(m) for m in msgs]
    words = [len(m.split()) for m in msgs]

    def first_alpha(m: str) -> str:
        return next((ch for ch in m if ch.isalpha()), "")

    lead = [first_alpha(m) for m in msgs]
    lead = [c for c in lead if c]
    openers = [opener(r) for r in nonempty]
    f = {
        "chars_mean": statistics.fmean(chars) if chars else 0.0,
        "chars_sd": statistics.pstdev(chars) if len(chars) > 1 else 0.0,
        "words_mean": statistics.fmean(words) if words else 0.0,
        "lower_start": _rate([c.islower() for c in lead]),
        "all_lower": _rate([m == m.lower() for m in msgs]),
        "end_punct": _rate([m[-1] in ".!?" for m in msgs]),
        "end_period": _rate([m[-1] == "." and not m.endswith("...") for m in msgs]),
        "question": _rate(["?" in m for m in msgs]),
        "exclaim": _rate(["!" in m for m in msgs]),
        "ellipsis": _rate(["..." in m or "\u2026" in m for m in msgs]),
        "comma": _rate(["," in m for m in msgs]),
        "emoji": _rate([bool(_UNICODE_EMOJI.search(m)) for m in msgs]),
        "custom_emoji": _rate([bool(_CUSTOM_EMOJI.search(m)) for m in msgs]),
        "laugh": _rate([bool(_LAUGH.search(m)) for m in msgs]),
        "slang": _rate([any(t in SLANG for t in tokens(m)) for m in msgs]),
        "dropped_apostrophe": _rate([any(t in DROPPED_APOSTROPHE for t in tokens(m)) for m in msgs]),
        "all_caps_word": _rate([any(len(w) >= 2 and w.isupper() and w.isalpha() for w in re.findall(r"[A-Za-z]+", m))
                                for m in msgs]),
        "digit": _rate([any(ch.isdigit() for ch in m) for m in msgs]),
        "link": _rate([bool(_LINK.search(m)) for m in msgs]),
        "msgs_per_reply": (len(msgs) / len(sample)) if sample else 0.0,
        "single_message_reply": _rate([len(messages(r)) == 1 for r in nonempty]),
        "mattr": mattr(toks),
        "word_len_mean": statistics.fmean(len(t) for t in toks) if toks else 0.0,
        "top_opener_share": _modal_share(openers),
        "top_closer_share": _modal_share([closer(r) for r in nonempty]),
        "distinct_opener_ratio": (len({o for o in openers if o}) / len(openers)) if openers else 0.0,
    }
    return {k: float(f[k]) for k in SURFACE_FEATURES}


# ---------------------------------------------------------------------------------------------- function words
def fw_counts(sample: Sequence[Reply]) -> Counter:
    return Counter(t for m in sample_messages(sample) for t in tokens(m) if t in FUNCTION_SET)


def fw_frequencies(sample: Sequence[Reply]) -> list[float]:
    """Relative frequency of each FUNCTION_WORDS entry among all the sample's words."""
    total = sum(len(tokens(m)) for m in sample_messages(sample))
    c = fw_counts(sample)
    return [c[w] / total if total else 0.0 for w in FUNCTION_WORDS]


def _cos_list(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


# ---------------------------------------------------------------------------------------------- background
SURFACE_CAP = 4.0           # one feature can't count for more than 4 noise units in the surface distance
DELTA_WORDS = 100           # Burrows's Delta uses the most frequent words only: a rare one has a tiny spread and would decide everything
DELTA_CLIP = 4.0            # and a z-score is cut at +-4 for the same reason


@dataclass
class Background:
    """How samples of `size` replies vary. Fitted on `chunks` random samples of that size.
    sf_mean/sf_sd: per surface feature, over samples of the OWNER's replies (their own noise: 1 = as far apart as two
    samples of the owner usually are). fw_mean/fw_sd: per function word, over samples from `population`, the replies of
    the people the owner talks to: Burrows's z-scores say how the owner (or a configuration) differs from other writers,
    and a z-score taken against the owner's own text would just be noise, with every distance near 1."""
    size: int
    chunks: int = 0
    population_based: bool = False
    fw_idx: list = field(default_factory=list)      # the DELTA_WORDS most frequent function words (indexes into FUNCTION_WORDS)
    fw_mean: list = field(default_factory=list)
    fw_sd: list = field(default_factory=list)
    sf_mean: dict = field(default_factory=dict)
    sf_sd: dict = field(default_factory=dict)

    @classmethod
    def fit(cls, pool: Sequence[Reply], size: int, chunks: int = 200, seed: int = 1,
            population: Sequence[Reply] | None = None) -> "Background":
        if len(pool) < 2:
            raise ValueError("need at least 2 real replies to fit the background")
        size = max(2, min(size, len(pool)))
        rng = random.Random(seed)

        def draw(src: Sequence[Reply]) -> list[Reply]:
            return rng.sample(list(src), size) if len(src) >= 2 * size else rng.choices(list(src), k=size)
        pop = list(population or [])
        use_pop = len(pop) >= 2
        fws = [fw_frequencies(draw(pop if use_pop else pool)) for _ in range(chunks)]
        sfs = [surface_features(draw(pool)) for _ in range(chunks)]
        b = cls(size=size, chunks=chunks, population_based=use_pop)
        b.fw_mean = [statistics.fmean(col) for col in zip(*fws)]
        b.fw_sd = [max(statistics.pstdev(col), 1e-4) for col in zip(*fws)]
        b.fw_idx = sorted(sorted(range(len(b.fw_mean)), key=lambda i: -b.fw_mean[i])[:DELTA_WORDS])
        for k in SURFACE_FEATURES:
            col = [x[k] for x in sfs]
            mu = statistics.fmean(col)
            b.sf_mean[k] = mu
            b.sf_sd[k] = max(statistics.pstdev(col), 0.05 * max(abs(mu), 0.1))       # a floor, so a constant feature isn't infinite
        return b

    def z_fw(self, sample: Sequence[Reply]) -> list[float]:
        """z-scores of the DELTA_WORDS most frequent function words, against the population's samples."""
        f = fw_frequencies(sample)
        return [max(-DELTA_CLIP, min(DELTA_CLIP, (f[i] - self.fw_mean[i]) / self.fw_sd[i])) for i in self.fw_idx]

    def delta(self, a: Sequence[Reply], b: Sequence[Reply]) -> float:
        """Cosine Delta: 1 - cosine of the two samples' z-scored function-word frequencies (0 = same,
        1 = unrelated, 2 = opposite)."""
        return 1.0 - _cos_list(self.z_fw(a), self.z_fw(b))

    def surface_diffs(self, a: Sequence[Reply], b: Sequence[Reply]) -> dict[str, float]:
        """Per feature: |a - b| in noise units (capped), so 1 means 'as far apart as two samples of the
        owner's own typically are'."""
        fa, fb = surface_features(a), surface_features(b)
        return {k: min(abs(fa[k] - fb[k]) / self.sf_sd[k], SURFACE_CAP) for k in SURFACE_FEATURES}

    def surface(self, a: Sequence[Reply], b: Sequence[Reply]) -> float:
        d = self.surface_diffs(a, b)
        return sum(d.values()) / len(d)

    def distances(self, a: Sequence[Reply], b: Sequence[Reply]) -> dict[str, float]:
        return {"delta": self.delta(a, b), "distortion": distortion_distance(a, b), "surface": self.surface(a, b)}


MEASURES = ("delta", "distortion", "surface")


def mean_distance(d: dict[str, float]) -> float:
    """Unweighted mean of the three distances. Only for sorting a table: they're on different scales, so Elo
    (scoring.py) counts which one each side wins instead."""
    return sum(d[k] for k in MEASURES) / len(MEASURES)
