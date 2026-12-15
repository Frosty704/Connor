"""Chatbox text helpers: markdown stripping, line limit, scrolling windows, pacing."""
from __future__ import annotations

import random

from connor.modules.vrchat.chatbox import (MAX_CHARS, Pacer, chatbox_windows, collapse_text, limit_lines,
                                   strip_markdown, truncate, vlen)


# ------------------------------------------------------------------ markdown
def test_strip_markdown_basics():
    md = ("# Title\n\nThis is **bold**, *italic*, __strong__, _em_ and ~~gone~~ text with `code`.\n"
          "- first item\n* second item\n> quoted\n---\n"
          "See [the docs](https://example.com/a_(b)) and ![a cat](http://x/cat.png).\n"
          "```python\nprint('hi')\n```")
    out = collapse_text(md)
    assert out == ("Title This is bold, italic, strong, em and gone text with code. • first item "
                   "• second item quoted See the docs and a cat. print('hi')")
    for ch in "*`#[]>~":
        assert ch not in out


def test_strip_markdown_keeps_snake_case_and_math():
    assert collapse_text("use my_var_name and 2*3*4 = 24") == "use my_var_name and 2*3*4 = 24"


def test_strip_markdown_tables():
    out = collapse_text("| a | b |\n|---|:-:|\n| 1 | 2 |")
    assert out == "a · b 1 · 2"


def test_collapse_whitespace():
    assert collapse_text("  a\n\n b\t\tc  \r\n d ") == "a b c d"
    assert "\n" not in collapse_text("x\n" * 40)


def test_limit_lines():
    t = "\n".join(f"l{i}" for i in range(20))
    out = limit_lines(t, 9)
    assert out.count("\n") == 8
    assert out.split("\n")[-1] == " ".join(f"l{i}" for i in range(8, 20))
    assert limit_lines("a\nb", 9) == "a\nb"


def test_truncate():
    assert truncate("short") == "short"
    t = truncate("word " * 100, 144)
    assert vlen(t) <= 144 and t.endswith("…") and not t[:-1].endswith(" ")
    assert vlen(truncate("x" * 500, 20)) <= 20


def test_vlen_counts_utf16():
    assert vlen("🤖") == 2 and vlen("é") == 1 and vlen("abc") == 3


# ------------------------------------------------------------------ windows
def _check_windows(text, max_chars=MAX_CHARS, prefix=""):
    words = text.split()
    wins = chatbox_windows(text, max_chars, prefix)
    budget = max_chars - vlen(prefix)
    assert wins, "non-empty text must yield windows"
    for w in wins:
        assert vlen(w) <= max_chars
        assert w.startswith(prefix)
        assert w.count("\n") <= 8
    # every window is a contiguous run of the word sequence, starts move forward, ends move forward
    seqs = [w[len(prefix):].split(" ") for w in wins]
    pos, last_end = [], 0
    for s in seqs:
        found = next((i for i in range(len(words)) if words[i:i + len(s)] == s), None)  # words are unique
        if all(vlen(x) <= budget for x in words):
            assert found is not None, f"window {s!r} is not a contiguous run of words"
            pos.append(found)
            assert found + len(s) > last_end, "each window must show new words"
            last_end = found + len(s)
    if all(vlen(x) <= budget for x in words):
        assert pos[0] == 0 and last_end == len(words), "first word first, last word last"
        assert pos == sorted(pos) and len(set(pos)) == len(pos), "strictly scrolling forward"
        covered = set()
        for p, s in zip(pos, seqs):
            covered.update(range(p, p + len(s)))
        assert covered == set(range(len(words))), "no word lost"
    return wins


def test_short_text_single_window():
    assert chatbox_windows("Hello there.") == ["Hello there."]
    assert chatbox_windows("Hi", prefix="🤖 ") == ["🤖 Hi"]
    assert chatbox_windows("") == [] and chatbox_windows("   ") == []


def test_exactly_144_fits():
    t = ("abcd " * 29).strip()                     # 29*5-1 = 144
    assert vlen(t) == 144
    assert chatbox_windows(t) == [t]
    assert len(chatbox_windows(t + " x")) == 2


def test_long_text_scrolls_word_by_word():
    text = " ".join(f"word{i}" for i in range(120))
    wins = _check_windows(text)
    assert len(wins) > 2
    first = wins[0].split(" ")
    second = wins[1].split(" ")
    assert first[0] == "word0" and second[0] != "word0"     # dropped from the START
    assert set(first) & set(second), "consecutive windows overlap for context"
    assert wins[-1].endswith("word119")


def test_windows_with_prefix_and_emoji():
    text = "Sure! 🤖 " + " ".join(f"thing{i}" for i in range(80))
    _check_windows(text, prefix="🤖 ")
    _check_windows(text, max_chars=40, prefix="Connor: ")


def test_giant_word_is_split_only_when_needed():
    url = "https://example.com/" + "".join(chr(ord("a") + i % 26) for i in range(400))
    wins = chatbox_windows(f"see {url} ok", 144)
    assert all(vlen(w) <= 144 for w in wins)
    assert wins[0].split(" ")[0] == "see" and wins[-1].split(" ")[-1] == "ok"
    # the URL pieces, in order and without duplicates, rebuild the URL exactly
    pieces = []
    for w in wins:
        for p in w.split(" "):
            if p not in ("see", "ok") and p not in pieces:
                pieces.append(p)
    assert "".join(pieces) == url
    # an ordinary word is never cut
    assert all(p in ("see", "ok") or vlen(p) == 144 or p == pieces[-1] for w in wins for p in w.split(" "))


def test_windows_fuzz():
    rng = random.Random(1234)
    vocab = ["a", "the", "Connor", "VRChat", "chatbox", "extraordinarily", "🤖", "naïve", "x" * 20,
             "supercalifragilistic", "ok", "—", "1,234.56"]
    for _ in range(300):
        n = rng.randint(1, 120)
        text = " ".join(f"{rng.choice(vocab)}{i}" for i in range(n))   # unique words
        mc = rng.choice([144, 144, 100, 60, 40])
        prefix = rng.choice(["", "🤖 ", "Connor: "])
        _check_windows(text, mc, prefix)


# ------------------------------------------------------------------ pacing
def _simulate(pacer, requests):
    """requests: times at which a send is wanted (each waits for the previous one)."""
    sent, now = [], 0.0
    for t in requests:
        now = max(now, t)
        now += pacer.delay(now)
        pacer.record(now)
        sent.append(now)
    return sent


def _assert_paced(sent, min_interval, max_count=5, window=5.0):
    for a, b in zip(sent, sent[1:]):
        assert b - a >= min_interval - 1e-9
    for i in range(len(sent) - max_count):
        assert sent[i + max_count] - sent[i] >= window - 1e-9, "more than 5 messages in 5 s"


def test_pacer_min_interval_and_burst():
    sent = _simulate(Pacer(min_interval=1.6), [0.0] * 20)
    _assert_paced(sent, 1.6)
    assert abs(sent[1] - 1.6) < 1e-9


def test_pacer_token_bucket_dominates_small_interval():
    p = Pacer(min_interval=0.2)
    sent = _simulate(p, [0.0] * 30)
    _assert_paced(sent, 0.2)
    # no 5-second span holds more than 5
    for t0 in [x / 10 for x in range(0, int(sent[-1] * 10))]:
        assert sum(1 for s in sent if t0 <= s < t0 + 5.0) <= 5


def test_pacer_random_arrivals():
    rng = random.Random(7)
    for mi in (1.0, 1.5, 1.6, 3.0):
        reqs = sorted(rng.uniform(0, 60) for _ in range(60))
        _assert_paced(_simulate(Pacer(min_interval=mi), reqs), mi)


def test_pacer_idle_sends_immediately():
    p = Pacer(min_interval=1.6)
    assert p.delay(100.0) == 0.0
    p.record(100.0)
    assert p.delay(101.0) > 0 and p.delay(101.6) == 0.0
