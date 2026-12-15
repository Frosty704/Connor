"""Text for GPT-SoVITS: times and numbers as words, in short sentences, with no AM or PM left at the end.

GPT-SoVITS misreads digits and a short "AM" glued to the next clause (it says "Hmm" or "I am in 70 degrees").
The benchmark's time probes (tts-bench results.md, run 2) found what works: spell numbers as words, and put the
time and the other fact in separate sentences. Written that way the time came out right 9 times in 9; the
degrees figure was still wrong in 1 to 2 of 3 runs, so this reduces misreadings and does not end them. Pocket
needs none of it (12 of 12 in the same run), and neither do the other voices: only tts_gptsovits.py calls this.

normalise(text) -> the pieces to speak, in order. Each piece is one /tts request. Pure, standard library only,
English only.

    "It's 3:18 AM and 72 degrees."  ->  ["It's three eighteen in the morning.", "It's seventy two degrees."]

* Times become words and AM or PM becomes a part of the day: 3:18 AM is "three eighteen in the morning", 5:30 PM
  is "five thirty in the evening". 12:xx AM is "at night", 12 to 4:59 PM "in the afternoon", 5 to 8:59 PM "in the
  evening", 9 to 11:59 PM "at night". A 24-hour time over 12 is read the same way. A time with neither stays as it
  is said: "three eighteen".
* Integers, decimals, ordinals, percentages, money, degrees, years, ISO dates and ranges become words.
* A sentence is cut where one fact ends and the next begins: at ";" and ", and", and at a plain " and " when
  numbers sit on both sides. A sentence of more than MAX_WORDS words is also cut at ";" and ", and". "It's"
  ahead of a bare number is carried to the new piece ("It's seventy two degrees.").
* Text with no numbers and no cut points comes back as it was.
"""
from __future__ import annotations

import re

MAX_WORDS = 12

_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
         "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_SCALES = ((10 ** 12, "trillion"), (10 ** 9, "billion"), (10 ** 6, "million"), (1000, "thousand"))
_ORDINAL_IRREGULAR = {"one": "first", "two": "second", "three": "third", "five": "fifth", "eight": "eighth",
                      "nine": "ninth", "twelve": "twelfth"}
_NUMWORDS = frozenset(_ONES[1:] + _TENS[2:] + ["hundred", "thousand", "million", "billion", "trillion", "oh"])
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"]
_YEAR_AFTER = frozenset("in since from until till by of during before after around year circa early late mid".split()
                        + [m.lower() for m in _MONTHS])
_CURRENCY = {"$": ("dollar", "dollars", "cent", "cents"), "£": ("pound", "pounds", "penny", "pence"),
             "€": ("euro", "euros", "cent", "cents")}

S, E = "\ue000", "\ue001"           # around what was converted: numbers are what the cutting looks for


# ---------------------------------------------------------------- numbers as words
def int_to_words(n: int) -> str:
    """0 to 999 trillion as words, no "and": 1,001 is "one thousand one". Anything bigger is read digit by digit."""
    if n < 0:
        return "minus " + int_to_words(-n)
    if n >= 10 ** 15:
        return digits_to_words(str(n))
    if n < 20:
        return _ONES[n]
    if n < 100:
        t, o = divmod(n, 10)
        return _TENS[t] + (" " + _ONES[o] if o else "")
    if n < 1000:
        h, r = divmod(n, 100)
        return _ONES[h] + " hundred" + (" " + int_to_words(r) if r else "")
    for size, name in _SCALES:
        if n >= size:
            q, r = divmod(n, size)
            return int_to_words(q) + " " + name + (" " + int_to_words(r) if r else "")
    raise AssertionError(n)                                                       # pragma: no cover


def digits_to_words(digits: str) -> str:
    return " ".join(_ONES[int(c)] for c in digits if c.isdigit())


def ordinal_to_words(n: int) -> str:
    words = int_to_words(n).split(" ")
    last = words[-1]
    if last in _ORDINAL_IRREGULAR:
        words[-1] = _ORDINAL_IRREGULAR[last]
    elif last.endswith("y"):
        words[-1] = last[:-1] + "ieth"
    else:
        words[-1] = last + "th"
    return " ".join(words)


def year_to_words(y: int) -> str:
    if 2000 <= y <= 2009:
        return "two thousand" + (" " + _ONES[y - 2000] if y > 2000 else "")
    hi, lo = divmod(y, 100)
    if lo == 0:
        return int_to_words(hi) + " hundred"
    if lo < 10:
        return int_to_words(hi) + " oh " + _ONES[lo]
    return int_to_words(hi) + " " + int_to_words(lo)


def _plain_number(text: str) -> str:
    """A written integer ("1,200", "007", "12345678") as words. Leading zeros and long runs read digit by digit."""
    digits = text.replace(",", "")
    if len(digits) > 1 and digits[0] == "0" or len(digits) > 6 and "," not in text:
        return digits_to_words(digits)
    return int_to_words(int(digits))


def _decimal(whole: str, frac: str) -> str:
    return _plain_number(whole) + " point " + digits_to_words(frac)


def _span(words: str) -> str:
    return S + words + E


# ---------------------------------------------------------------- times
def part_of_day(hour12: int, ap: str) -> str:
    """AM or PM as the part of the day it means. 3 AM is "in the morning" (that's how the benchmark's probes read it)."""
    if ap == "a":
        return "at night" if hour12 == 12 else "in the morning"
    if hour12 == 12 or hour12 <= 4:
        return "in the afternoon"
    return "in the evening" if hour12 <= 8 else "at night"


def _minutes(n: int) -> str:
    return "oh " + _ONES[n] if n < 10 else int_to_words(n)


def _clock(hour: int, minute: int, second: int | None, ap: str | None) -> str | None:
    """A time as words, or None if it isn't one. H:MM:SS with no AM or PM is a length of time, not a time of day."""
    if minute > 59 or (second is not None and second > 59):
        return None
    if second is not None and not ap:
        parts = [(hour, "hour"), (minute, "minute"), (second, "second")]
        return " ".join(f"{int_to_words(n)} {unit}{'' if n == 1 else 's'}" for n, unit in parts if n) or None
    if ap:
        if not 1 <= hour <= 12:
            return None
        h12, o_clock = hour, False
    elif hour > 23:
        return None
    elif hour == 0:
        h12, ap, o_clock = 12, "a", False
    elif hour > 12:
        h12, ap, o_clock = hour - 12, "p", False
    else:
        h12, o_clock = hour, True
    out = [int_to_words(h12)]
    if minute:
        out.append(_minutes(minute))
    elif o_clock:
        out.append("o'clock")
    if ap:
        out.append(part_of_day(h12, ap))
    return " ".join(out)


# AM or PM as written: "AM", "a.m.", "A.M" and a period that may be the abbreviation's or the sentence's.
_AMPM = r"(?:\s*([AaPp])(\.?)\s?[Mm](\.?)(?![A-Za-z]))"
_TIME = re.compile(rf"(?<![\w:./-])(\d{{1,2}}):(\d{{2}})(?::(\d{{2}}))?{_AMPM}?(?![\w:])")
_HOUR_AMPM = re.compile(rf"(?<![\w:./-])(\d{{1,2}}){_AMPM}(?![\w])")


def _period_back(m: re.Match, dotted: str | None, tail: str | None) -> str:
    """The period the AM or PM took, when it was really the sentence's: after "AM." always, after "a.m." when a new
    sentence or nothing follows. Inside a sentence the abbreviation's period just goes."""
    if not tail:
        return ""
    rest = m.string[m.end():]
    return "." if not dotted or not rest.strip() or re.match(r"\s+[A-Z\"'\u201c(]", rest) else ""


def _time_sub(m: re.Match) -> str:
    h, mi, se, ap = int(m.group(1)), int(m.group(2)), m.group(3), (m.group(4) or "").lower() or None
    words = _clock(h, mi, int(se) if se is not None else None, ap)
    return _span(words) + _period_back(m, m.group(5), m.group(6)) if words else m.group(0)


def _hour_sub(m: re.Match) -> str:
    h, ap = int(m.group(1)), m.group(2).lower()
    if not 1 <= h <= 12:
        return m.group(0)
    return _span(f"{int_to_words(h)} {part_of_day(h, ap)}") + _period_back(m, m.group(3), m.group(4))


# "three eighteen A M": the words are already there, so the AM or PM only needs the part of the day. The hour is the
# first word of the run of number words before it.
_SPELLED_AMPM = re.compile(r"\b((?:(?:" + "|".join(sorted(_NUMWORDS, key=len, reverse=True)) + r")\s+)+)([AaPp])(\.?)\s?[Mm](\.?)(?![A-Za-z])")


def _spelled_sub(m: re.Match) -> str:
    ap = m.group(2).lower()
    first = m.group(1).split()[0]
    hour = next((i for i in range(1, 13) if _ONES[i] == first), None)
    words = part_of_day(hour, ap) if hour else "in the morning" if ap == "a" else "in the afternoon"
    return m.group(1) + words + _period_back(m, m.group(3), m.group(4))


# ---------------------------------------------------------------- the rest of the numbers
_ISO_DATE = re.compile(r"(?<![\w-])(\d{4})-(\d{2})-(\d{2})(?![\w-])")
_MONEY = re.compile(r"([$£€])\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?(?:\s?(thousand|million|billion|trillion)\b)?")
_PERCENT = re.compile(r"(?<![\w.])(-?)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s?%")
_DEGREES = re.compile(r"(?<![\w.])(-?)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s?°\s?([CcFf])?(?![\w])")
_ORDINAL = re.compile(r"(?<![\w.])(\d{1,3}(?:,\d{3})+|\d+)(st|nd|rd|th)\b", re.I)
_PHONE = re.compile(r"(?<![\w.:/+-])(?:1-)?(?:\(\d{3}\)\s?|\d{3}-)?\d{3}-\d{4}(?![\w.:/-]*\d)")
# 1h 30m, 45 min, 10 s: a unit glued to a number would otherwise be read as "oneh thirtym"
_DURATION = re.compile(r"(?<![\w.:/-])(\d+)\s?(h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)(?![A-Za-z])"
                       r"(?:\s?(\d+)\s?(m|mins?|minutes?|s|secs?|seconds?)(?![A-Za-z]))?"
                       r"(?:\s?(\d+)\s?(s|secs?|seconds?)(?![A-Za-z]))?(?![\w:])")      # (?![A-Za-z]), not \b: "1h30m" has no break
_UNIT = {"h": "hour", "m": "minute", "s": "second"}
_RANGE = re.compile(r"(?<![\w.:/-])(\d+)\s?[-–]\s?(\d+)(?![\w.:/-]*\d)")
_DECADE = re.compile(r"(?<![\w.])(1[1-9]\d0|20[0-9]0)s\b")
_YEAR = re.compile(r"(?<![\w.,$£€-])((?:1[1-9]|20)\d\d)(?![\w,%]|\.\d)")
_VERSION = re.compile(r"(?<![\w.])\d+(?:\.\d+){2,}(?![\w]|\.\d)")
_RATIO = re.compile(r"(?<![\w.:])(\d+):(\d+)(?![\w:])")
_DECIMAL = re.compile(r"(?<![\w.])(-?)(\d{1,3}(?:,\d{3})+|\d+)\.(\d+)(?![\w]*\.\d)")
_INTEGER = re.compile(r"(?<![\w.])(-?)(\d{1,3}(?:,\d{3})+|\d+)")
_MINUS = re.compile(r"(?<![\w.)\]])-(?=\d)")


def _money_sub(m: re.Match) -> str:
    one, many, minor_one, minor_many = _CURRENCY[m.group(1)]
    whole, cents, mult = m.group(2), m.group(3), m.group(4)
    if mult:
        words = (_decimal(whole, cents) if cents else _plain_number(whole)) + f" {mult} {many}"
        return _span(words)
    n = int(whole.replace(",", ""))
    out = f"{_plain_number(whole)} {one if n == 1 else many}"
    if cents:
        c = int((cents + "0")[:2])
        if c:
            out += f" {int_to_words(c)} {minor_one if c == 1 else minor_many}"
    return _span(out)


def _duration_sub(m: re.Match) -> str:
    """Hours, minutes and seconds in words. A lone `5m` or `5s` could be metres or a speed, so a bare m or s is
    only read as time after an hour or minute part; the rest is left as it was."""
    parts = [(m.group(i), m.group(i + 1)) for i in (1, 3, 5) if m.group(i)]
    kinds = [u[0].lower() for _, u in parts]
    if kinds != sorted(set(kinds), key=lambda k: "hms".index(k)) or (len(parts) == 1 and parts[0][1].lower() in ("m", "s")):
        return m.group(0)
    return _span(" ".join(f"{_plain_number(n)} {_UNIT[u[0].lower()]}" + ("" if int(n) == 1 else "s") for n, u in parts))


def _signed(sign: str, words: str) -> str:
    return ("minus " if sign else "") + words


def _prev_word(text: str, pos: int) -> str:
    m = re.search(r"([A-Za-z]+)[\s,]*$", text[:pos])
    return m.group(1).lower() if m else ""


def convert(text: str) -> str:
    """Every number, time, date and amount in `text` as words, each marked with S...E for the cutting."""
    t = _TIME.sub(_time_sub, text)
    t = _HOUR_AMPM.sub(_hour_sub, t)
    t = _SPELLED_AMPM.sub(_spelled_sub, t)
    t = _ISO_DATE.sub(lambda m: _span(f"{_MONTHS[int(m.group(2)) - 1]} {ordinal_to_words(int(m.group(3)))} {year_to_words(int(m.group(1)))}")
                      if 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31 else m.group(0), t)
    t = _MONEY.sub(_money_sub, t)
    t = _PERCENT.sub(lambda m: _span(_signed(m.group(1), _decimal(m.group(2), m.group(3)) if m.group(3) else _plain_number(m.group(2))) + " percent"), t)
    t = _DEGREES.sub(lambda m: _span(_signed(m.group(1), _decimal(m.group(2), m.group(3)) if m.group(3) else _plain_number(m.group(2)))
                                     + " degrees" + {"c": " Celsius", "f": " Fahrenheit"}.get((m.group(4) or "").lower(), "")), t)
    t = _ORDINAL.sub(lambda m: _span(ordinal_to_words(int(m.group(1).replace(",", "")))), t)
    t = _PHONE.sub(lambda m: _span(" ".join(digits_to_words(p) for p in re.findall(r"\d+", m.group(0)))), t)
    t = _DURATION.sub(_duration_sub, t)
    t = _RANGE.sub(lambda m: _span(f"{_plain_number(m.group(1))} to {_plain_number(m.group(2))}"), t)

    def decade(m: re.Match) -> str:
        y = int(m.group(1))
        words = year_to_words(y)
        return _span(words[:-1] + "ies" if words.endswith("y") else words + "s")
    t = _DECADE.sub(decade, t)
    t = _YEAR.sub(lambda m: _span(year_to_words(int(m.group(1)))) if _prev_word(t, m.start()) in _YEAR_AFTER else m.group(0), t)
    t = _VERSION.sub(lambda m: _span(" point ".join(_plain_number(p) for p in m.group(0).split("."))), t)
    t = _RATIO.sub(lambda m: _span(f"{_plain_number(m.group(1))} to {_plain_number(m.group(2))}"), t)
    t = _DECIMAL.sub(lambda m: _span(_signed(m.group(1), _decimal(m.group(2), m.group(3)))), t)
    t = _MINUS.sub("minus ", t)
    t = _INTEGER.sub(lambda m: _span(_signed(m.group(1), _plain_number(m.group(2)))), t)
    return t


# ---------------------------------------------------------------- cutting into short sentences
_ABBREV = re.compile(r"(?:^|[\s(])(?:mr|mrs|ms|dr|st|vs|jr|sr|prof|etc|no|approx|inc|ltd|co)\.$|(?:^|\s)[A-Z]\.$", re.I)
_CUT = re.compile(r"\s*;\s*|,\s+and\s+|\s+and\s+")
_SUBJECT_START = frozenset("the it it's its there i i'm i've we you they he she my your this that".split())
_COPULA_LEAD = re.compile(r"(?:it['’]?s|it is|that['’]?s|that is|there (?:is|are)|(?:i|we|you) (?:have|had|got))", re.I)


def _plain(s: str) -> str:
    return s.replace(S, "").replace(E, "")


def _words(s: str) -> list[str]:
    return re.findall(r"[\w'’]+", _plain(s))


def _numeric(s: str) -> bool:
    return S in s or bool(re.search(r"\d", s)) or any(w.lower() in _NUMWORDS for w in _words(s))


def _starts_numeric(s: str) -> bool:
    s = s.lstrip()
    if s.startswith(S) or s[:1].isdigit():
        return True
    w = _words(s)
    return bool(w) and w[0].lower() in _NUMWORDS


def _sentences(text: str) -> list[str]:
    out: list[str] = []
    for p in re.split(r"(?<=[.!?])\s+", text.strip()):
        if not p.strip():
            continue
        if out and _ABBREV.search(out[-1]):
            out[-1] += " " + p
        else:
            out.append(p)
    return out


def _lead(left: str) -> str:
    """"It's" in "It's three eighteen in the morning": what to say again before a bare number that follows."""
    ws = left.split()
    for i, w in enumerate(ws):
        if S in w or w[:1].isdigit() or _plain(w).lower().strip(",.") in _NUMWORDS:
            lead = " ".join(ws[:i])
            return lead if _COPULA_LEAD.fullmatch(_plain(lead).strip()) else ""
    return ""


def _cut(sentence: str) -> list[str]:
    """One sentence as its facts, left to right. The pieces have no final punctuation yet."""
    total = len(_words(sentence))
    for m in _CUT.finditer(sentence):
        left, right = sentence[:m.start()], sentence[m.end():]
        sep = m.group(0).strip()
        if len(_words(left)) < (2 if sep == ";" or sep.startswith(",") else 3) or len(_words(right)) < 2:
            continue                                  # "the third and twenty first" is one thought, not two
        if sep == ";" or sep.startswith(","):
            ok = _numeric(left) or _numeric(right) or total > MAX_WORDS
        else:
            first = (_words(right) or [""])[0].lower()
            ok = _numeric(left) and _numeric(right) and (_starts_numeric(right) or first in _SUBJECT_START)
        if not ok:
            continue
        if _starts_numeric(right):
            lead = _lead(left)
            if lead:
                right = f"{lead} {right.lstrip()}"
        return [left] + _cut(right)
    return [sentence]


def _finish(piece: str, changed: bool) -> str:
    p = re.sub(r"\s+", " ", _plain(piece)).strip()
    if not changed:
        return p
    p = p.rstrip(",;:").rstrip()
    if p and p[0].islower():
        p = p[0].upper() + p[1:]
    if p and p[-1] not in ".!?…":
        p += "."
    return p


def normalise(text: str) -> list[str]:
    """What to send to GPT-SoVITS for `text`: short sentences, numbers and times as words. [] when there is nothing to say."""
    t = (text or "").replace("\u00a0", " ").strip()
    if not re.search(r"\w", t):
        return []
    out: list[str] = []
    for sentence in _sentences(convert(t.replace(S, "").replace(E, ""))):
        pieces = _cut(sentence)
        changed = S in sentence or len(pieces) > 1
        for p in pieces:
            fin = _finish(p, changed)
            if re.search(r"\w", fin):
                out.append(fin)
    return out
