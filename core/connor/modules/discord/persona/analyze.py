"""Style analysis of the user's own messages.

(a) `compute_stats` - deterministic habits (length, bursts, casing, punctuation, emoji,
    slang, laughter, openers, phrases, informal spelling, reply latency per friend).
(b) `build_profile` - the smart model (llm.smart) reads stratified conversation
    snippets + the stats and writes a grounded personality profile (markdown) plus
    per-friend notes on how the USER talks to each friend. Friends' messages are sent
    only as context; the prompt forbids profiling the friends themselves.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import statistics
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

from .... import llm
from ....personas import links
from ....personas.retrieve import ATTACHMENT_TEXT
from . import store

log = logging.getLogger(__name__)

LAUGH_WORDS = {"lol", "lool", "lolol", "lmao", "lmfao", "lmaoo", "lmaooo", "haha", "hahaha", "hehe", "xd",
               "kek", "rofl", "ahaha", "hah", "lmfaoo", "ded"}
LAUGH_EMOJI = {"😂", "😭", "💀", "🤣", "😹"}
SLANG = ["lol", "lmao", "lmfao", "idk", "ngl", "tbh", "fr", "frfr", "rn", "bro", "bruh", "wtf", "omg", "imo", "smh",
         "nvm", "ty", "thx", "np", "ikr", "btw", "u", "ur", "ya", "yea", "yeah", "yep", "nah", "nope", "gonna",
         "wanna", "gotta", "kinda", "sorta", "sus", "based", "deadass", "lowkey", "highkey", "bet", "dude", "fam",
         "ong", "istg", "ok", "okay", "k", "kk", "yo", "sup", "gg", "wp", "afk", "brb", "gtg", "ig", "prob", "def",
         "tho", "cuz", "bc", "rly", "pls", "plz", "jk", "mb", "ofc", "w", "l", "fs", "hbu", "wyd", "wbu", "oof",
         "yikes", "damn", "dang", "shit", "fuck", "ass", "aight", "ight", "mhm", "hmm", "hm", "ah", "oh"]
SLANG_SET = set(SLANG)
CONTRACTIONS_NOAPOS = {"dont", "cant", "wont", "im", "ive", "thats", "youre", "didnt", "isnt", "doesnt", "whats",
                       "wasnt", "couldnt", "wouldnt", "shouldnt", "theyre", "hes", "shes", "lets", "aint", "id",
                       "youve", "weve", "havent", "arent"}
EMOJI_RX = re.compile("[\U0001F300-\U0001FAFF\U0001F000-\U0001F2FF\u2600-\u27BF\u2B50\u2B55\u203C\u2049]")
CUSTOM_EMOJI_RX = re.compile(r"<a?:(\w{2,32}):\d+>|(?<![\w<]):([a-z0-9_+-]{2,32}):(?!\d)")
EMOTICON_RX = re.compile(r"(?<![\w:/])(?:[:;=]-?[)(DPpOo/\\|3]|xD|XD|<3|\^\^|:'\(|T_T|-_-|>_<|o7|:\]|:\[)(?![\w])")
WORD_RX = re.compile(r"[a-z0-9']+")
ELONG_RX = re.compile(r"([a-z])\1{2,}", re.I)
LAUGH_RX = re.compile(r"^(?:a?(?:ha){2,}h?|(?:he){2,}|lo+l+|lm+a+o+|lmf+a+o+|x+d+)$")
BURST_GAP_S = 120
LATENCY_MAX_S = 6 * 3600

ProgressFn = Callable[[str, float, str], Awaitable[None] | None]


def _words(text: str) -> list[str]:
    return WORD_RX.findall(links.without_tags(text).lower().replace("’", "'"))


def _pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    i = min(len(s) - 1, max(0, round(q * (len(s) - 1))))
    return float(s[i])


def _share(n: int, d: int) -> float:
    return round(n / d, 3) if d else 0.0


def _real_ts(m: dict) -> bool:
    return not str(m.get("source", "")).endswith(":nots")


def _mine(m: dict) -> bool:
    """A line of the person's own words: not empty, not an attachment, and not only a link or media URL."""
    return m["author"] == "me" and bool(m["text"].strip()) and m["text"] != ATTACHMENT_TEXT \
        and not links.media_only(m["text"])


def _media_habits(msgs: list[dict]) -> dict:
    """How often the person sends a picture, a video, a gif or a link on its own, or inside a line of words. Real style,
    measured from the lines as they are (a URL only ever counted as its kind, never kept)."""
    n = alone = inline = 0
    for m in msgs:
        if m["author"] != "me":
            continue
        t = m["text"]
        if not t.strip():
            continue
        n += 1
        if t == ATTACHMENT_TEXT or links.media_only(t):
            alone += 1
        elif links.has_url(t) or links.TAG_RX.search(t):
            inline += 1
    return {"lines": n, "alone": alone, "alone_share": _share(alone, n), "with_words": inline,
            "with_words_share": _share(inline, n)}


def _text_stats(msgs: list[dict]) -> dict:
    n = len(msgs)
    if not n:
        return {"messages": 0}
    msgs = [m if not links.has_url(m["text"]) else {**m, "text": links.scrub(m["text"])} for m in msgs]
    lens = [len(m["text"]) for m in msgs]
    wcounts = [len(_words(m["text"])) for m in msgs]
    starts_lower = all_lower = all_caps = end_period = end_q = end_excl = no_end = ellipsis = 0
    has_emoji = has_emoticon = elongated = laugh_msgs = 0
    i_lower = i_upper = 0
    noapos = withapos = 0
    emoji: Counter = Counter()
    custom: Counter = Counter()
    emoticons: Counter = Counter()
    laughs: Counter = Counter()
    slang: Counter = Counter()
    openers: Counter = Counter()
    openers2: Counter = Counter()
    grams: Counter = Counter()
    for m in msgs:
        t = m["text"].strip()
        letters = [c for c in t if c.isalpha()]
        first = next((c for c in t if c.isalpha()), "")
        if first and first.islower():
            starts_lower += 1
        if letters and not any(c.isupper() for c in letters):
            all_lower += 1
        if len(letters) >= 3 and all(c.isupper() for c in letters):
            all_caps += 1
        stripped = EMOJI_RX.sub("", CUSTOM_EMOJI_RX.sub("", t)).rstrip()
        if stripped.endswith("..."):
            ellipsis += 1
        elif stripped.endswith("."):
            end_period += 1
        if stripped.endswith("?"):
            end_q += 1
        if stripped.endswith("!"):
            end_excl += 1
        if stripped and stripped[-1].isalnum():
            no_end += 1
        e = EMOJI_RX.findall(t)
        if e:
            has_emoji += 1
            emoji.update(e)
        for a, b in CUSTOM_EMOJI_RX.findall(t):
            custom[":" + (a or b) + ":"] += 1
        emo = EMOTICON_RX.findall(t)
        if emo:
            has_emoticon += 1
            emoticons.update(emo)
        if ELONG_RX.search(t):
            elongated += 1
        ws = _words(t)
        raw_tokens = re.findall(r"\S+", t)
        i_lower += sum(1 for w in raw_tokens if w == "i" or w.startswith("i'") or w in ("im", "ive", "id"))
        i_upper += sum(1 for w in raw_tokens if w == "I" or w.startswith("I'") or w.startswith("I’")
                       or w in ("Im", "Ive"))
        laughed = False
        for w in ws:
            if w in LAUGH_WORDS or LAUGH_RX.match(w):
                laughs[w if len(w) <= 8 else w[:8] + "…"] += 1
                laughed = True
            if w in SLANG_SET:
                slang[w] += 1
            if w in CONTRACTIONS_NOAPOS:
                noapos += 1
            elif "'" in w:
                withapos += 1
        for ch in e:
            if ch in LAUGH_EMOJI:
                laughs[ch] += 1
                laughed = True
        if laughed:
            laugh_msgs += 1
        if ws:
            openers[ws[0]] += 1
            if len(ws) > 1:
                openers2[" ".join(ws[:2])] += 1
        for k in (2, 3):
            for i in range(len(ws) - k + 1):
                grams[" ".join(ws[i:i + k])] += 1
    phrases = [(g, c) for g, c in grams.most_common(80) if c >= 3][:25]
    return {
        "messages": n,
        "chars": {"p10": _pct(lens, .1), "median": _pct(lens, .5), "p90": _pct(lens, .9),
                  "mean": round(statistics.fmean(lens), 1)},
        "words": {"median": _pct(wcounts, .5), "mean": round(statistics.fmean(wcounts), 1),
                  "one_word_share": _share(sum(1 for w in wcounts if w <= 1), n)},
        "casing": {"starts_lowercase": _share(starts_lower, n), "all_lowercase": _share(all_lower, n),
                   "all_caps": _share(all_caps, n),
                   "lowercase_i_share": _share(i_lower, i_lower + i_upper)},
        "punctuation": {"ends_period": _share(end_period, n), "ends_question": _share(end_q, n),
                        "ends_exclaim": _share(end_excl, n), "ends_ellipsis": _share(ellipsis, n),
                        "no_end_punct": _share(no_end, n)},
        "emoji": {"share": _share(has_emoji, n), "top": emoji.most_common(12),
                  "custom_top": custom.most_common(10), "emoticon_share": _share(has_emoticon, n),
                  "emoticons_top": emoticons.most_common(8)},
        "laughter": {"share": _share(laugh_msgs, n), "top": laughs.most_common(10)},
        "slang_top": slang.most_common(25),
        "spelling": {"elongation_share": _share(elongated, n),
                     "apostrophe_omitted_share": _share(noapos, noapos + withapos)},
        "openers": openers.most_common(15),
        "openers2": openers2.most_common(10),
        "phrases": phrases,
    }


def _bursts(conv: list[dict]) -> list[list[dict]]:
    """Runs of consecutive messages by the user (gap <= BURST_GAP_S when timestamps are real)."""
    out: list[list[dict]] = []
    cur: list[dict] = []
    for m in conv:
        if m["author"] == "me":
            if cur and (_real_ts(m) and m["ts"] - cur[-1]["ts"] > BURST_GAP_S):
                out.append(cur)
                cur = []
            cur.append(m)
        elif cur:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def compute_stats(convs: dict[str, list[dict]]) -> dict:
    mine_all = [m for c in convs.values() for m in c if _mine(m)]
    overall = _text_stats(mine_all)
    # bursts (only conversations with real timestamps)
    sizes: list[int] = []
    for conv in convs.values():
        if conv and _real_ts(conv[0]):
            sizes += [len([m for m in b if _mine(m)]) for b in _bursts(conv) if any(_mine(m) for m in b)]
    burst = {"bursts": len(sizes)}
    if sizes:
        burst.update({"single": _share(sum(1 for s in sizes if s == 1), len(sizes)),
                      "two": _share(sum(1 for s in sizes if s == 2), len(sizes)),
                      "three_plus": _share(sum(1 for s in sizes if s >= 3), len(sizes)),
                      "mean": round(statistics.fmean(sizes), 2)})
    # per friend + latency
    per_friend: dict[str, dict] = {}
    by_friend: dict[str, list[dict]] = {}
    lat: dict[str, list[float]] = {}
    for conv in convs.values():
        for i, m in enumerate(conv):
            if _mine(m) and m["friend"]:
                by_friend.setdefault(m["friend"], []).append(m)
            if m["author"] == "me" and i and conv[i - 1]["author"] == "them" and _real_ts(m):
                d = m["ts"] - conv[i - 1]["ts"]
                if 0 < d < LATENCY_MAX_S and m["friend"]:
                    lat.setdefault(m["friend"], []).append(d)
    for f, ms in by_friend.items():
        st = _text_stats(ms)
        per_friend[f] = {"messages": st["messages"], "median_chars": st["chars"]["median"],
                         "all_lowercase": st["casing"]["all_lowercase"], "emoji_share": st["emoji"]["share"],
                         "laugh_share": st["laughter"]["share"], "laugh_top": st["laughter"]["top"][:4],
                         "slang_top": st["slang_top"][:8]}
        if lat.get(f):
            per_friend[f]["reply_latency_s"] = {"p25": round(_pct(lat[f], .25)), "median": round(_pct(lat[f], .5)),
                                                "p75": round(_pct(lat[f], .75)), "n": len(lat[f])}
    media = _media_habits([m for c in convs.values() for m in c])
    return {"generated": time.time(), "overall": overall, "bursts": burst, "per_friend": per_friend, "media": media,
            "total_messages": sum(len(c) for c in convs.values()), "your_messages": len(mine_all)}


def stats_brief(st: dict, friend: str | None = None) -> str:
    """Compact human/LLM-readable summary of the habits that matter for writing."""
    o = st.get("overall") or {}
    if not o.get("messages"):
        return "(no style statistics yet)"
    c, p, e, la, b = o["casing"], o["punctuation"], o["emoji"], o["laughter"], st.get("bursts") or {}
    pct = lambda x: f"{round(100 * x)}%"  # noqa: E731
    lines = [
        f"- Length: median {o['chars']['median']:.0f} chars / {o['words']['median']:.0f} words "
        f"(90% under {o['chars']['p90']:.0f} chars); one-word messages {pct(o['words']['one_word_share'])}.",
        f"- Casing: all-lowercase {pct(c['all_lowercase'])}, starts lowercase {pct(c['starts_lowercase'])}, "
        f"ALL CAPS {pct(c['all_caps'])}, lowercase 'i' {pct(c['lowercase_i_share'])} of the time.",
        f"- Ending punctuation: none {pct(p['no_end_punct'])}, period {pct(p['ends_period'])}, "
        f"'?' {pct(p['ends_question'])}, '!' {pct(p['ends_exclaim'])}, '...' {pct(p['ends_ellipsis'])}.",
        f"- Emoji in {pct(e['share'])} of messages" + (f" (top: {' '.join(x for x, _ in e['top'][:6])})"
                                                      if e["top"] else "")
        + (f"; custom: {' '.join(x for x, _ in e['custom_top'][:4])}" if e["custom_top"] else "")
        + (f"; emoticons: {' '.join(x for x, _ in e['emoticons_top'][:4])}" if e["emoticons_top"] else "") + ".",
        f"- Laughter in {pct(la['share'])} of messages" + (f": {', '.join(x for x, _ in la['top'][:5])}"
                                                          if la["top"] else "") + ".",
        f"- Slang/abbrev: {', '.join(f'{w}' for w, _ in o['slang_top'][:15])}." if o["slang_top"] else "",
        f"- Apostrophes dropped in contractions {pct(o['spelling']['apostrophe_omitted_share'])}; "
        f"stretched words (sooo) {pct(o['spelling']['elongation_share'])}.",
        f"- Common openers: {', '.join(w for w, _ in o['openers'][:8])}." if o["openers"] else "",
        f"- Recurring phrases: {'; '.join(g for g, _ in o['phrases'][:10])}." if o["phrases"] else "",
    ]
    md = st.get("media") or {}
    if md.get("lines") and (md.get("alone") or md.get("with_words")):
        lines.append(f"- Sends a picture, gif, video or link on its own in {pct(md.get('alone_share', 0))} of lines, "
                     f"and with words in {pct(md.get('with_words_share', 0))}.")
    if b.get("bursts"):
        lines.append(f"- Sends replies as bursts: single message {pct(b['single'])}, two {pct(b['two'])}, "
                     f"three+ {pct(b['three_plus'])} (mean {b['mean']}).")
    pf = (st.get("per_friend") or {}).get(friend) if friend else None
    if pf:
        extra = f"- With {friend}: {pf['messages']} messages, median {pf['median_chars']:.0f} chars, " \
                f"lowercase {pct(pf['all_lowercase'])}, emoji {pct(pf['emoji_share'])}, laugh {pct(pf['laugh_share'])}"
        if pf.get("reply_latency_s"):
            extra += f", usually replies after ~{_human_s(pf['reply_latency_s']['median'])}"
        lines.append(extra + ".")
    return "\n".join(x for x in lines if x)


def _human_s(s: float) -> str:
    if s < 90:
        return f"{int(s)} s"
    if s < 5400:
        return f"{round(s / 60)} min"
    return f"{s / 3600:.1f} h"


# =========================================================================== sampling
def _fmt_msg(m: dict, me_label: str) -> str:
    who = me_label if m["author"] == "me" else (m["friend"] or "friend")
    t = links.scrub(m["text"]).replace("\n", " / ")     # a link never reaches the model, only its kind
    if len(t) > 300:
        t = t[:300] + "…"
    return f"{who}: {t}"


SNIPPET_MAX_CHARS = 4000     # one snippet is never longer: a burst of a million characters keeps its context and its last lines


def _fit_snippet(head: str, ctx: list[str], burst: list[str], cap: int) -> str:
    """The snippet as it is when it fits `cap`; otherwise the context and the LAST lines of the burst that fit (the newest
    are the ones nearest what the person wrote next), and at least one."""
    body = ctx + burst
    snippet = head + "\n" + "\n".join(body)
    if len(snippet) <= cap or not burst:
        return snippet
    room = cap - len(head) - 1 - sum(len(x) + 1 for x in ctx)
    keep: list[str] = []
    for line in reversed(burst):
        if keep and room - len(line) - 1 < 0:
            break
        keep.append(line)
        room -= len(line) + 1
    return head + "\n" + "\n".join(ctx + keep[::-1])


def build_samples(convs: dict[str, list[dict]], max_chars: int = 45000, recent: int = 40, random_n: int = 90,
                  ctx_n: int = 5, seed: int | None = 0, me_label: str = "ME",
                  snippet_max: int = SNIPPET_MAX_CHARS) -> list[str]:
    """Stratified conversation snippets: recent + random bursts per friend, each with up
    to `ctx_n` preceding messages as context. A snippet over `snippet_max` characters is cut to its context and the last
    lines of its burst (every other snippet is as it was)."""
    rng = random.Random(seed)
    items: list[tuple[str, int, int, str, float]] = []   # channel, start, end, friend, ts
    for ch, conv in convs.items():
        i = 0
        while i < len(conv):
            if _mine(conv[i]):
                j = i
                while j + 1 < len(conv) and conv[j + 1]["author"] == "me":
                    j += 1
                items.append((ch, i, j, conv[i]["friend"] or "", conv[i]["ts"]))
                i = j + 1
            else:
                i += 1
    if not items:
        return []
    by_friend: dict[str, list] = {}
    for it in items:
        by_friend.setdefault(it[3], []).append(it)
    chosen: list = []
    nf = len(by_friend)
    for f, its in by_friend.items():
        its.sort(key=lambda x: x[4])
        k_recent = max(3, recent // nf)
        k_rand = max(5, random_n // nf)
        rec = its[-k_recent:]
        rest = its[:-k_recent]
        chosen += rec + rng.sample(rest, min(k_rand, len(rest)))
    chosen.sort(key=lambda x: (x[3], x[4]))
    out: list[str] = []
    total = 0
    # interleave friends so a char cap doesn't starve anyone
    queues = {f: [c for c in chosen if c[3] == f] for f in by_friend}
    order: list = []
    while any(queues.values()):
        for f in list(queues):
            if queues[f]:
                order.append(queues[f].pop(0))
    for ch, s, e, f, ts in order:
        conv = convs[ch]
        lo = max(0, s - ctx_n)
        # the context and the burst, without a line that is only a link or a picture
        def shown(part: list[dict]) -> list[str]:
            return [_fmt_msg(m, me_label) for m in part if m["text"].strip() and not links.media_only(m["text"])]
        when = datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if _real_ts(conv[s]) else "undated"
        head = f"--- {'with ' + f if f else 'conversation'} ({when}) ---"
        snippet = _fit_snippet(head, shown(conv[lo:s]), shown(conv[s:e + 1]), snippet_max)
        if total + len(snippet) > max_chars:
            break
        out.append(snippet)
        total += len(snippet)
    return out


# =========================================================================== profile (LLM)
PROFILE_SYSTEM = """\
You analyze how one person ("{me}", labelled ME in the samples) writes in Discord DMs, \
so that replies can later be written in their voice. You get deterministic statistics and \
real conversation snippets.

Rules:
- Describe ONLY {me}. Friends' messages are context; do NOT characterize, judge or profile \
the friends themselves (beyond how {me} talks to each of them).
- Be grounded. Every claim must be supported by the samples or stats; back patterns with \
short real quotes (max ~8 words each). If evidence is thin, say "unclear".
- Never invent biographical facts (job, location, relationships, age, plans). Only note \
facts {me} clearly states about themself, and mark them as "stated in messages".
- No sensitive inferences (health, religion, sexuality, politics) unless {me} states them \
plainly AND they matter for tone; otherwise leave them out.
- Write concise markdown. No preamble.

Output exactly this structure:
<profile>
# Texting persona: {me}
## Voice & tone
## Mechanics
(casing, punctuation, message length, multi-message bursts, emoji/emoticons, laughter, \
slang & abbreviations, typos/spelling quirks - with quotes)
## Humor
## Recurring topics & interests
## Opinions & preferences evidenced
## Never / rarely
(words, styles or behaviours they don't use - e.g. formal greetings, certain emoji)
## Do not invent
(bullet list of things a ghost-writer must never make up for {me}: plans, whereabouts, \
schedules, feelings, relationships, money... plus anything specific that came up)
</profile>
{friend_blocks}"""

FRIEND_BLOCK = """<friend name="{name}">
How {me} talks to {name}: register, typical length, nicknames used, in-jokes (quoted), usual \
topics, what {me} typically does in these chats. Only {me}'s side.
</friend>"""

# Headings the build writes, normalized; "x*" = any heading starting with x. Anything else in a
# hand-edited profile is the owner's and survives a rebuild (store.keep_additions).
TEMPLATE_HEADINGS = ["texting persona:*"] + [
    " ".join(m.split()).casefold() for m in re.findall(r"^## (.+)$", PROFILE_SYSTEM, re.M)]
BASE_MAX_TOKENS = 4000      # the profile and every friend's notes share one reply
TOKENS_PER_EXTRA_FRIEND = 400
BASE_FRIENDS = 4


def max_tokens_for(friends: int) -> int:
    """Room for more friends' notes than the build was sized for (a data package adds them)."""
    return BASE_MAX_TOKENS + TOKENS_PER_EXTRA_FRIEND * max(0, friends - BASE_FRIENDS)


def parse_profile_output(text: str) -> tuple[str, dict[str, str]]:
    m = re.search(r"<profile>(.*?)(?:</profile>|$)", text, re.S)
    profile = (m.group(1) if m else text).strip()
    friends = {fm.group(1).strip(): fm.group(2).strip()
               for fm in re.finditer(r"<friend\s+name=\"([^\"]+)\"\s*>(.*?)</friend>", text, re.S)}
    if m is None and friends:
        profile = re.sub(r"<friend\s+name=\"[^\"]+\"\s*>.*?</friend>", "", text, flags=re.S).strip()
    return profile, friends


async def _call(client, **kw) -> Any:
    resp = await client.messages.create(**kw)
    from ....usage import record
    record("persona_profile", kw.get("model", ""), getattr(resp, "usage", None))
    return resp


def _resp_text(resp) -> str:
    return "".join(getattr(b, "text", "") for b in (getattr(resp, "content", None) or [])
                   if getattr(b, "type", "") == "text")


# =========================================================================== effort
# How much work a build puts in (Build from messages, on You and on every voice). Normal is the build as it always was:
# one call to the Smart model with about 45,000 characters of samples, nothing else sent. Quick is one cheap call to the
# Fast model with a third of the samples. Thorough reads up to four times Normal's samples in four parts, taking notes on
# each (map), then writes the text from the notes and a small sample (reduce), with high effort and room to think.
EFFORTS = ("quick", "normal", "thorough")
DEFAULT_EFFORT = "normal"
QUICK_CHARS = 15_000            # characters of samples in Quick's one call
NORMAL_CHARS = 45_000           # build_samples' own default: Normal's one call
THOROUGH_PARTS = 4
THOROUGH_PART_CHARS = NORMAL_CHARS     # the most any one call carries, so no call is bigger than a Normal one
THOROUGH_CHARS = THOROUGH_PARTS * THOROUGH_PART_CHARS
THOROUGH_RECENT = 1000          # how many bursts Thorough draws at most, recent and random (the budget cuts it down)
THOROUGH_RANDOM = 4000
FILL_FIRST_CHARS = 40_000_000   # the first, generous draw is not cut short by characters: it has at most 5,000 bursts or so
REDUCE_SAMPLE_CHARS = 12_000    # the small sample of real messages that goes with the notes
MAP_MAX_TOKENS = 8192           # one part's notes (about 1,500 tokens asked for) and room for the model to think
THINK_ROOM = 4000               # extra max_tokens on the writing call of Thorough: thinking can't eat the answer
NOTES_TOKENS = 2500             # what a part's notes are taken to weigh when a cost is worked out before they exist
THOROUGH_TIMEOUT_S = 600.0      # a call with this much to read and think over outlasts the client's usual 90-120 s
MAX_CALL_TOKENS = 16000         # the largest max_tokens of one call (the SDK wants streaming for much more)

MAP_SYSTEM = """\
You are reading part {part} of {parts} of real conversation snippets from Discord DMs, taking notes on how one person \
("{me}", labelled ME in the snippets) writes. Another pass will merge the notes of all the parts into a persona, so \
write notes, not a persona.

Rules:
- Note ONLY how {me} writes. Friends' messages are context; do NOT characterize, judge or profile the friends \
themselves (beyond how {me} talks to each of them).
- Every note is backed by a short real quote (max ~8 words) from these snippets. No note without a quote. If evidence \
is thin, say "unclear".
- Never invent biographical facts. Only note facts {me} clearly states about themself, marked "stated in messages".
- No sensitive inferences (health, religion, sexuality, politics) unless {me} states them plainly AND they matter for tone.
- Plain bullet notes, no preamble, at most about 1,000 words.

Cover, where these snippets show it: voice and tone; mechanics (casing, punctuation, message length, multi-message \
bursts, emoji and emoticons, laughter, slang and abbreviations, typos and spelling quirks); humor; recurring topics \
and interests; opinions evidenced; what {me} never or rarely does; things that must never be made up for {me}; and, \
for each friend named in a snippet heading, how {me} talks to them (register, length, nicknames, in-jokes)."""

REDUCE_SYSTEM = """\
In place of all the snippets you get NOTES, made by reading {parts} separate parts of the messages, and a small sample \
of the real messages. Write the output from them: keep what shows up in several parts, keep the best short quotes as \
they are, say "varies" where parts disagree, and leave out what only one note hints at unless it is clearly a habit. \
The same rules and the same structure apply."""


class BuildCancelled(Exception):
    """The owner cancelled a build between two calls. Nothing was written."""


def clean_effort(value: Any) -> str:
    """quick | normal | thorough; anything else is Normal."""
    v = str(value or "").strip().lower()
    return v if v in EFFORTS else DEFAULT_EFFORT


def model_for(level: str, settings) -> Any:
    """Quick uses the Fast model; Normal and Thorough the Smart model."""
    return llm.fast(settings) if level == "quick" else llm.smart(settings)


def effort_options(model: Any, level: str) -> dict:
    """Extra request fields for a level: Normal sends none (as it always did); Quick asks for low effort with thinking off
    (llm.quick_options' rules per model); Thorough asks for high effort and leaves the model's own thinking on."""
    if level == "quick":
        return llm.quick_options(model, "low")
    if level == "thorough":
        return llm.quick_options(model, "high", thinking=True)
    return {}


def _pack(samples: list[str], parts: int, cap: int) -> list[list[str]]:
    """Snippets in their order, as at most `parts` runs of about equal size, none over `cap` characters. The order is the
    sampler's, which hands out every friend in turn, so each run covers them all. What no run has room for is left out,
    and a snippet that is over `cap` on its own is skipped (it would stop every run after it)."""
    samples = [s for s in samples if len(s) <= cap]
    total = sum(len(s) for s in samples)
    n = max(1, min(parts, -(-total // cap)))
    out: list[list[str]] = []
    i = 0
    for k in range(n):
        left = sum(len(s) for s in samples[i:])
        target = min(cap, -(-left // (n - k)))
        run: list[str] = []
        size = 0
        while i < len(samples) and size < target and size + len(samples[i]) <= cap:
            run.append(samples[i])
            size += len(samples[i])
            i += 1
        if run:
            out.append(run)
    return out


@dataclass
class Spec:
    """Everything one build sends, worked out before anything is sent: the status line prices it from this, and the build
    sends exactly this."""
    level: str
    me: str
    system: str                   # the writing call's prompt: the profile template, filled in
    head: str                     # the start of its user message: the measured habits
    max_out: int                  # room for the written text itself
    samples: list[str]            # the one call's snippets (Quick, Normal); Thorough's small sample
    chunks: list[list[str]] = field(default_factory=list)       # Thorough: what each part reads
    note: str = ""                # something to tell the owner: there were fewer messages than the level could use
    reduce_text: str = "Writing the text"      # what the progress line says while the last call writes

    @property
    def kind(self) -> str:
        return "fast" if self.level == "quick" else "smart"

    @property
    def mapped(self) -> bool:
        return len(self.chunks) > 1

    def user(self) -> str:
        """The one call's user message (Quick, Normal, and Thorough when it all fits one part)."""
        return self.head + f"## Conversation snippets ({len(self.samples)}; ME = {self.me})\n\n" + "\n\n".join(self.samples)

    def map_system(self, i: int) -> str:
        return MAP_SYSTEM.format(me=self.me, part=i, parts=len(self.chunks))

    def map_user(self, i: int) -> str:
        c = self.chunks[i - 1]
        return f"## Part {i} of {len(self.chunks)}: conversation snippets ({len(c)}; ME = {self.me})\n\n" + "\n\n".join(c)

    def reduce_system(self) -> str:
        return self.system + "\n\n" + REDUCE_SYSTEM.format(parts=len(self.chunks))

    def reduce_user(self, notes: list[str]) -> str:
        n = len(self.chunks)
        return (self.head + f"## Notes from reading {n} parts of the messages\n\n"
                + "\n\n".join(f"### Part {i}\n{t}" for i, t in enumerate(notes, 1))
                + f"\n\n## A small sample of the real messages ({len(self.samples)}; ME = {self.me})\n\n"
                + "\n\n".join(self.samples))

    def write_tokens(self) -> int:
        """max_tokens of the call that writes the text."""
        return min(MAX_CALL_TOKENS, self.max_out + (THINK_ROOM if self.level == "thorough" else 0))

    def calls(self, notes: list[str] | None = None) -> list[dict]:
        """Every call, in order: {stage, system, user, max_tokens}. `notes` stand in for what the parts will write when
        the cost is worked out before they have."""
        if not self.mapped:
            return [{"stage": "write", "system": self.system, "user": self.user(), "max_tokens": self.write_tokens()}]
        n = len(self.chunks)
        notes = notes or ["x" * (NOTES_TOKENS * 4)] * n
        return [*({"stage": "map", "system": self.map_system(i), "user": self.map_user(i), "max_tokens": MAP_MAX_TOKENS}
                  for i in range(1, n + 1)),
                {"stage": "reduce", "system": self.reduce_system(), "user": self.reduce_user(notes),
                 "max_tokens": self.write_tokens()}]

    def snippets(self) -> int:
        return sum(len(c) for c in self.chunks) + len(self.samples) if self.mapped else len(self.samples)

    def sample_chars(self) -> int:
        """Characters of the messages in all the calls together."""
        return sum(len(s) for s in self.samples) + sum(len(s) for c in self.chunks for s in c) if self.mapped \
            else sum(len(s) for s in self.samples)

    def summary(self) -> dict:
        """What the status line prices: calls, tokens in (about 4 characters each), the most tokens back, and the model."""
        calls = self.calls()
        return {"level": self.level, "model": self.kind, "calls": len(calls), "parts": len(self.chunks) or 1,
                "snippets": self.snippets(), "chars": self.sample_chars(),
                "tokens": round(sum(len(c["system"]) + len(c["user"]) for c in calls) / 4),
                "max_out": sum(c["max_tokens"] for c in calls), "note": self.note}


def generous_draw(convs: dict[str, list[dict]], kw: dict) -> list[str]:
    """Every burst there is, up to a very generous count and not cut short by characters: what every level of a voice
    starts from."""
    return build_samples(convs, max_chars=FILL_FIRST_CHARS, recent=THOROUGH_RECENT, random_n=THOROUGH_RANDOM, **kw)


def _draw_to_budget(convs: dict[str, list[dict]], budget: int, cap: int, kw: dict, big: list[str] | None = None) -> list[str]:
    """The generous draw (`big`, when the caller has it already); when that is more than the budget, the same draw again
    with the counts scaled down to the budget, so what is dropped is spread over the whole history and not its recent end
    (build_samples cuts at its character cap, `cap`, from the oldest end)."""
    if big is None:
        big = generous_draw(convs, kw)
    total = sum(len(s) for s in big)
    if total > budget:
        # the number of bursts to draw again: the share of the first draw that the budget has room for, split as the
        # generous counts are (a fifth of them the newest)
        # Snippets differ a lot in size (a few lines, or a burst of thousands of characters), so a count that should fill the
        # budget can fall well short of it: the count is corrected from what each draw came to, a few times.
        want = len(big) * budget / total * 0.97
        share = THOROUGH_RECENT / (THOROUGH_RECENT + THOROUGH_RANDOM)
        best: tuple[int, list[str]] | None = None
        for _ in range(5):
            draw = build_samples(convs, max_chars=cap, recent=max(1, int(want * share)),
                                 random_n=max(1, int(want * (1 - share))), **kw)
            got = sum(len(s) for s in draw)
            if got <= budget and (best is None or got > best[0]):
                best = (got, draw)
            if 0.9 * budget <= got <= budget or not got:
                break
            want *= budget / got * 0.97
        big = best[1] if best else draw
    return big


def make_spec(level: str, convs: dict[str, list[dict]], me: str, system: str, head: str, max_out: int,
              sample_kw: dict | None = None, fill: bool = False, generous: list[str] | None = None) -> Spec:
    """The samples and prompts of a build at `level`. `sample_kw` is how the caller's own samples are made (a voice's:
    one line of context, its own label); Normal is exactly `build_samples(convs, **sample_kw)`, as it always was.
    `fill`: Quick and Normal draw the way Thorough does, up to their character budget. A voice needs it: all its
    conversations have no friend, so the usual draw (40 recent and 90 random bursts, divided among the friends) stops at about
    130 short bursts however long the log is. `generous` is `generous_draw(convs, sample_kw)` when the caller has it already
    (the draw is the same for every level)."""
    kw = dict(sample_kw or {})
    if level == "quick":
        return Spec(level, me, system, head, max_out,
                    _draw_to_budget(convs, QUICK_CHARS, QUICK_CHARS, kw, generous) if fill
                    else build_samples(convs, max_chars=QUICK_CHARS, recent=14, random_n=30, **kw))
    if level != "thorough":
        return Spec("normal", me, system, head, max_out,
                    _draw_to_budget(convs, NORMAL_CHARS, NORMAL_CHARS, kw, generous) if fill
                    else build_samples(convs, **kw))
    big = _draw_to_budget(convs, THOROUGH_CHARS, 2 * THOROUGH_CHARS, kw, generous)
    chunks = _pack(big, THOROUGH_PARTS, THOROUGH_PART_CHARS) or [[]]
    total = sum(len(s) for s in big)               # what there is to read, which the parts may not all have room for
    if len(chunks) == 1:
        note = (f"There are only {total:,} characters of messages to read (Thorough reads up to {THOROUGH_CHARS:,}), "
                "so it reads them in one go, with high effort.")
        return Spec(level, me, system, head, max_out, chunks[0], note=note)
    note = ""
    if len(chunks) < THOROUGH_PARTS:
        note = (f"There are only {total:,} characters of messages to read (Thorough reads up to {THOROUGH_CHARS:,}), "
                f"so it reads them in {len(chunks)} parts, not {THOROUGH_PARTS}.")
    small = build_samples(convs, max_chars=REDUCE_SAMPLE_CHARS, recent=14, random_n=30, seed=1, **kw)
    return Spec(level, me, system, head, max_out, small, chunks, note)


async def _ask(client, kw: dict, opts: dict) -> Any:
    """One call. A provider that refuses the effort field gets the call again without it, as the agent does."""
    if not opts:
        return await _call(client, **kw)
    try:
        return await _call(client, **kw, **opts)
    except Exception as e:  # noqa: BLE001
        if "output_config" in opts and ("output_config" in str(e) or "effort" in str(e)):
            log.warning("persona build: the provider refused the effort setting, asking again without it: %s", llm.redact(e))
            return await _call(client, **kw, **{k: v for k, v in opts.items() if k != "output_config"})
        raise


async def _write(client, model, spec: Spec, prog, cancelled: Callable[[], bool] | None) -> tuple[str, Any, dict, int]:
    """Sends the build's calls in order: (the text, the last response, tokens used, calls made). Checks for a cancel before
    every call, so a Thorough build stops between parts."""
    opts = effort_options(model, spec.level)
    extra = {"timeout": THOROUGH_TIMEOUT_S} if spec.level == "thorough" else {}
    used = {"input_tokens": 0, "output_tokens": 0}
    n = 0

    async def send(system: str, user: str, max_tokens: int, call_opts: dict):
        nonlocal n
        if cancelled is not None and cancelled():
            raise BuildCancelled("Build cancelled. Nothing was changed.")
        resp = await _ask(client, dict(model=model, max_tokens=max_tokens, system=system,
                                       messages=[{"role": "user", "content": user}], **extra), call_opts)
        n += 1
        u = getattr(resp, "usage", None)
        used["input_tokens"] += getattr(u, "input_tokens", 0) or 0
        used["output_tokens"] += getattr(u, "output_tokens", 0) or 0
        return resp

    async def ask(system: str, user: str, max_tokens: int, usable: Callable[[str], bool] | None = None,
                  stage: str = "map", pct: float = 0.5):
        """One call. With `usable`, a reply that ran out of tokens and has no usable text (the thinking took them all, or the
        text stopped before its end) is asked for once more, with high effort and thinking off, which leaves the room to the text."""
        resp = await send(system, user, max_tokens, opts)
        if usable is not None and getattr(resp, "stop_reason", "") == "max_tokens" and not usable(_resp_text(resp)):
            log.warning("persona build: a reply ran out of tokens with no usable text, asking again with thinking off")
            await prog(stage, pct, "That reply was cut off before it had any text, so it is asked again with thinking off")
            resp = await send(system, user, max_tokens, llm.quick_options(model, "high"))
        return resp

    if not spec.mapped:
        await prog("llm", 0.35, f"The model is reading {len(spec.samples)} snippets")
        resp = await ask(spec.system, spec.user(), spec.write_tokens(),
                         (lambda t: "</profile>" in t) if spec.level == "thorough" else None, "llm", 0.35)
        return _resp_text(resp), resp, used, n
    notes: list[str] = []
    parts = len(spec.chunks)
    for i in range(1, parts + 1):
        await prog("map", 0.3 + 0.5 * (i - 1) / parts, f"Reading part {i} of {parts}")
        resp = await ask(spec.map_system(i), spec.map_user(i), MAP_MAX_TOKENS, lambda t: bool(t.strip()),
                         "map", 0.3 + 0.5 * (i - 1) / parts)
        text = _resp_text(resp).strip()
        if not text:
            raise RuntimeError(f"Part {i} of {parts} came back with no notes, so nothing was written.")
        notes.append(text)           # notes cut off by the limit are still notes
    await prog("reduce", 0.82, spec.reduce_text)
    resp = await ask(spec.reduce_system(), spec.reduce_user(notes), spec.write_tokens(), lambda t: "</profile>" in t,
                     "reduce", 0.82)
    return _resp_text(resp), resp, used, n


async def build_profile(client, settings, progress: ProgressFn | None = None, effort: str = DEFAULT_EFFORT,
                        cancelled: Callable[[], bool] | None = None) -> dict:
    """Stats -> samples -> the model's profile -> files. Returns a summary. `effort`: quick | normal | thorough."""
    level = clean_effort(effort)

    async def prog(stage: str, pct: float, text: str = "") -> None:
        if progress is not None:
            r = progress(stage, pct, text)
            if asyncio.iscoroutine(r):
                await r

    await prog("load", 0.05, "Loading imported messages")
    convs = await asyncio.to_thread(store.conversations)
    if not any(m["author"] == "me" for c in convs.values() for m in c):
        raise ValueError("No messages of yours imported yet - run persona.import first.")
    await prog("stats", 0.15, "Measuring style habits")
    st = await asyncio.to_thread(compute_stats, convs)
    pdir = store.persona_dir()
    pdir.mkdir(parents=True, exist_ok=True)
    store.stats_path().write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    store.write_generated(pdir / "style_stats.md", "# Measured style habits\n\n" + stats_brief(st) + "\n")
    result: dict = {"stats": {"your_messages": st["your_messages"], "total_messages": st["total_messages"]},
                    "profile_written": False, "friends": [], "backups": []}
    model = model_for(level, settings)
    if client is None:
        missing = f"no {llm.provider(model).label} API key"
        await prog("done", 1.0, f"Stats saved; {missing}, so no profile was written")
        result["error"] = missing
        return result

    me = settings.general.user_name or "the user"
    await prog("sample", 0.25, "Picking conversation samples")
    friends = sorted(f for f, v in st["per_friend"].items() if v["messages"] >= 5)
    spec = await asyncio.to_thread(you_spec, level, convs, st, me, friends)
    if spec.note:
        await prog("sample", 0.27, spec.note)
    text, resp, used, calls = await _write(client, model, spec, prog, cancelled)
    if getattr(resp, "stop_reason", "") == "max_tokens" and "</profile>" not in text:
        raise RuntimeError("The profile came back cut off, so the existing one was kept.")
    profile, fnotes = parse_profile_output(text)
    if not profile.strip():
        raise RuntimeError("The model returned an empty profile")
    await prog("write", 0.9, "Saving profile")
    # sections of a hand-edited profile the template doesn't write stay in use, in additions.md
    result["additions"] = len(store.keep_additions(store.profile_path(), TEMPLATE_HEADINGS))
    b = store.write_generated(store.profile_path(), profile.strip() + "\n")
    if b:
        result["backups"].append(str(b))
    for name, notes in fnotes.items():
        b = store.write_generated(store.friend_notes_path(name), notes.strip() + "\n")
        if b:
            result["backups"].append(str(b))
        result["friends"].append(name)
    result["profile_written"] = True
    result["samples"] = spec.snippets()
    result["model"] = str(model)
    result.update(effort=level, calls=calls)
    if spec.note:
        result["note"] = spec.note
    if calls > 1 or getattr(resp, "usage", None) is not None:
        result["usage"] = used
    store.meta_set("last_build", {"ts": time.time(), "effort": level, **{k: result[k] for k in ("friends", "samples")}})
    await prog("done", 1.0, "Profile ready")
    return result


def you_spec(level: str, convs: dict[str, list[dict]], st: dict, me: str, friends: list[str]) -> Spec:
    """What a build of your own profile sends at `level`, from your corpus and its measured habits."""
    system = PROFILE_SYSTEM.format(me=me, friend_blocks="\n".join(FRIEND_BLOCK.format(name=f, me=me) for f in friends))
    head = (f"## Measured statistics of {me}'s messages ({st['your_messages']} messages)\n"
            + stats_brief(st) + "\n\n"
            + "\n".join(stats_brief(st, f).splitlines()[-1] for f in friends if stats_brief(st, f)) + "\n\n")
    spec = make_spec(level, convs, me, system, head, max_tokens_for(len(friends)))
    spec.reduce_text = "Writing the profile"
    return spec


# =========================================================================== a voice other than yours
# The same pipeline, read from what an import left in the voice's folder (examples.jsonl and style_stats.json) and
# written to the voice's own master. Nothing here reads or writes the owner's corpus, profile or stats.
def example_convs(rows: list[dict]) -> dict[str, list[dict]]:
    """The voice's saved lines as conversations of their own: each line is the person ("me"), after the message it
    answered ("them"), when it had one. Consecutive rows with the same non-empty context share one conversation (the
    context once, then their lines); a row with no context is a conversation by itself, so no line is fused into one
    huge burst that the sample's size cap would drop whole. Undated, so nothing is read into the order."""
    convs: dict[str, list[dict]] = {}
    n = 0
    key, last = "", ""

    def add(k: str, author: str, text: str) -> None:
        nonlocal n
        convs[k].append({"channel_id": k, "friend": "", "author": author, "text": text, "ts": float(n),
                         "msg_id": str(n), "source": "examples:nots"})
        n += 1

    for r in rows:
        ctx = " ".join(str(r.get("context") or "").split())
        if not (ctx and ctx == last and key):
            key = f"voice{len(convs)}"
            convs[key] = []
            if ctx:
                add(key, "them", ctx)
        last = ctx
        add(key, "me", str(r["line"]))
    return convs


def voice_spec(pid: str, name: str, level: str = DEFAULT_EFFORT, st: dict | None = None,
               levels: tuple[str, ...] | None = None) -> tuple[dict[str, Spec], int]:
    """What a build for voice `pid` would send at each of `levels` (default: just `level`), from its own saved lines:
    ({level: Spec}, the number of saved lines)."""
    from ....personas import store as pstore
    rows = pstore.read_examples(pid)
    convs = example_convs(rows)
    st = st or pstore.read_stats(pid) or (compute_stats(convs) if convs else {})
    system = PROFILE_SYSTEM.format(me=name, friend_blocks="")
    head = (f"## Measured statistics of {name}'s messages ({(st.get('overall') or {}).get('messages', len(rows))} messages)\n"
            + stats_brief(st) + "\n\n")
    out: dict[str, Spec] = {}
    kw = {"ctx_n": 1, "me_label": name}
    generous = generous_draw(convs, kw) if convs else []       # the same for every level: drawn once
    for lv in levels or (clean_effort(level),):
        out[lv] = make_spec(lv, convs, name, system, head, BASE_MAX_TOKENS, kw, fill=True, generous=generous)
        out[lv].reduce_text = "Writing the voice"
    return out, len(rows)


def voice_prompt(pid: str, name: str, st: dict | None = None) -> dict:
    """What a Normal build for voice `pid` would send, from its own saved lines: {system, user, samples, chars, tokens,
    lines}. `tokens` is an estimate (about 4 characters each), the way the status line prices it."""
    specs, lines = voice_spec(pid, name, DEFAULT_EFFORT, st)
    spec = specs[DEFAULT_EFFORT]
    user = spec.user()
    return {"system": spec.system, "user": user, "samples": spec.samples, "lines": lines,
            "chars": sum(len(s) for s in spec.samples), "tokens": round((len(spec.system) + len(user)) / 4)}


async def build_voice(client, settings, pid: str, name: str, progress: ProgressFn | None = None,
                      effort: str = DEFAULT_EFFORT, cancelled: Callable[[], bool] | None = None) -> dict:
    """Writes voice `pid`'s master (how they talk) from the lines an import saved for it. A hand-written master is
    backed up first and its own sections stay, as for yours. The caller refreshes the voice's short version."""
    from ....personas import store as pstore
    level = clean_effort(effort)

    async def prog(stage: str, pct: float, text: str = "") -> None:
        if progress is not None:
            r = progress(stage, pct, text)
            if asyncio.iscoroutine(r):
                await r

    await prog("load", 0.05, "Loading what was imported for this voice")
    specs, lines = await asyncio.to_thread(voice_spec, pid, name, level)
    spec = specs[level]
    if not lines:
        raise ValueError(f"Nothing is imported for {name} yet. Import their messages first.")
    result: dict = {"profile": pid, "stats": {"lines": lines}, "profile_written": False, "friends": [], "backups": []}
    model = model_for(level, settings)
    if client is None:
        missing = f"no {llm.provider(model).label} API key"
        await prog("done", 1.0, f"No text was written; {missing}")
        result["error"] = missing
        return result
    if spec.note:
        await prog("sample", 0.27, spec.note)
    text, resp, used, calls = await _write(client, model, spec, prog, cancelled)
    if getattr(resp, "stop_reason", "") == "max_tokens" and "</profile>" not in text:
        raise RuntimeError("The text came back cut off, so the existing one was kept.")
    profile, _ = parse_profile_output(text)
    if not profile.strip():
        raise RuntimeError("The model returned an empty text")
    await prog("write", 0.9, "Saving the text")
    master = pstore.master_path(pid)
    result["additions"] = len(pstore.keep_additions(master, TEMPLATE_HEADINGS, pid))
    b = pstore.write_generated(master, profile.strip() + "\n")
    if b:
        result["backups"].append(str(b))
    result["profile_written"] = True
    result["samples"] = spec.snippets()
    result["model"] = str(model)
    result.update(effort=level, calls=calls)
    if spec.note:
        result["note"] = spec.note
    if calls > 1 or getattr(resp, "usage", None) is not None:
        result["usage"] = used
    await prog("done", 1.0, "Text ready")
    return result
