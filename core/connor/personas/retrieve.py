"""Few-shot example retrieval: (conversation context -> a real reply) pairs, ranked with BM25
(pure python) + a same-friend boost + a recency boost, plus a few random "style anchors" so the
generator always sees the typical register.

The owner's pairs come from the Discord module's message store. Any other profile's come from its
examples.jsonl (`pairs_from_examples`)."""
from __future__ import annotations

import math
import random
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .links import ATTACHMENT_TEXT, clean_line, scrub, without_tags   # noqa: F401  (ATTACHMENT_TEXT is re-exported)

TOKEN_RX = re.compile(r"[a-z0-9']+|[\U0001F300-\U0001FAFF☀-➿]")
REPLY_GAP_S = 300
CTX_WINDOW_S = 6 * 3600


def norm_name(s: Any) -> str:
    """'@TomFox#0420 ' -> 'tomfox'."""
    s = str(s or "").replace(" ", " ").replace("\xa0", " ").strip().lstrip("@").strip()
    s = re.sub(r"#\d{1,4}$", "", s).strip()
    return s.casefold()


def tokenize(s: str) -> list[str]:
    return [t.strip("'") for t in TOKEN_RX.findall(without_tags(s).lower().replace("’", "'")) if t.strip("'")]


@dataclass
class Pair:
    friend: str
    channel: str
    context: list[dict]          # [{"author": "me"|"them", "name": str, "text": str}]
    reply: list[str]             # the user's burst
    ts: float
    tokens: list[str] = field(default_factory=list)


def _real(m: dict) -> bool:
    return not str(m.get("source", "")).endswith(":nots")


def build_pairs(convs: dict[str, list[dict]], ctx_n: int = 4) -> list[Pair]:
    pairs: list[Pair] = []
    for ch, conv in convs.items():
        i = 0
        while i < len(conv):
            m = conv[i]
            if m["author"] != "me":
                i += 1
                continue
            j = i
            while j + 1 < len(conv) and conv[j + 1]["author"] == "me" and \
                    (not _real(conv[j + 1]) or conv[j + 1]["ts"] - conv[j]["ts"] <= REPLY_GAP_S):
                j += 1
            # links and media URLs are never an example: a URL becomes its tag, a line of only tags is skipped
            reply = [t for t in (clean_line(x["text"]) for x in conv[i:j + 1]) if t and t != ATTACHMENT_TEXT]
            if reply:
                ctx = []
                for x in conv[max(0, i - ctx_n):i]:
                    if _real(m) and m["ts"] - x["ts"] > CTX_WINDOW_S:
                        continue
                    ctx.append({"author": x["author"], "name": x["friend"] if x["author"] == "them" else "me",
                                "text": scrub(x["text"])})
                p = Pair(friend=m["friend"] or "", channel=ch, context=ctx, reply=reply, ts=m["ts"])
                ctx_tokens: list[str] = []
                for k, c in enumerate(ctx):
                    toks = tokenize(c["text"])
                    ctx_tokens += toks * (2 if k == len(ctx) - 1 else 1)   # last message counts double
                p.tokens = ctx_tokens + tokenize(" ".join(reply))
                pairs.append(p)
            i = j + 1
    return pairs


def pairs_from_examples(rows: list[dict]) -> list[Pair]:
    """examples.jsonl rows {context, line}. They have no friend and no date, so only the words rank."""
    pairs = []
    for r in rows:
        line = clean_line(str(r.get("line") or "").strip())
        if not line:
            continue
        ctx = scrub(str(r.get("context") or "").strip())
        context = [{"author": "them", "name": "them", "text": ctx}] if ctx else []
        pairs.append(Pair(friend="", channel="", context=context, reply=[line], ts=0.0,
                          tokens=tokenize(ctx) * 2 + tokenize(line)))
    return pairs


class ExampleIndex:
    def __init__(self, pairs: list[Pair], k1: float = 1.4, b: float = 0.75):
        self.pairs = pairs
        self.k1, self.b = k1, b
        self.tf = [Counter(p.tokens) for p in pairs]
        self.len = [len(p.tokens) or 1 for p in pairs]
        self.avg = (sum(self.len) / len(self.len)) if pairs else 1.0
        df: Counter = Counter()
        self.post: dict[str, list[int]] = {}
        for i, tf in enumerate(self.tf):
            for t in tf:
                df[t] += 1
                self.post.setdefault(t, []).append(i)
        n = len(pairs)
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}
        self._by_friend: dict[str, list[int]] | None = None      # built on the first `exclude`

    def __len__(self) -> int:
        return len(self.pairs)

    def search(self, query: str, friend: str | None = None, k: int = 8, anchors: int = 3,
               now: float | None = None, rng: random.Random | None = None,
               exclude: tuple[str, float] | None = None) -> list[Pair]:
        """exclude = (friend, until): that friend's pairs from before `until` are never returned (a
        chat whose context was cleared then). The pair's context can reach CTX_WINDOW_S back, so a
        pair is kept only once that whole window is after `until`."""
        if not self.pairs:
            return []
        bad: set[int] = set()
        if exclude and exclude[1]:
            ekey, until = norm_name(exclude[0]), float(exclude[1])
            if self._by_friend is None:
                self._by_friend = {}
                for i, p in enumerate(self.pairs):
                    self._by_friend.setdefault(norm_name(p.friend), []).append(i)
            bad = {i for i in self._by_friend.get(ekey, []) if self.pairs[i].ts - CTX_WINDOW_S < until}
        now = now or time.time()
        rng = rng or random.Random()
        q = Counter(tokenize(query))
        scores: dict[int, float] = {}
        for t, qn in q.items():
            idf = self.idf.get(t)
            if idf is None:
                continue
            for i in self.post[t]:
                if i in bad:
                    continue
                f = self.tf[i][t]
                s = idf * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * self.len[i] / self.avg))
                scores[i] = scores.get(i, 0.0) + s * min(qn, 2)
        fkey = norm_name(friend) if friend else None
        for i in list(scores):
            p = self.pairs[i]
            boost = 1.0
            if fkey and norm_name(p.friend) == fkey:
                boost *= 1.35
            age_days = max(0.0, (now - p.ts) / 86400)
            boost *= 1.0 + 0.3 * math.exp(-age_days / 180)
            if not p.context:
                boost *= 0.6
            scores[i] *= boost
        ranked = sorted(scores, key=lambda i: -scores[i])
        out: list[Pair] = []
        seen: set[str] = set()
        for i in ranked:
            key = "\n".join(self.pairs[i].reply).lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(self.pairs[i])
            if len(out) >= k:
                break
        # style anchors: random pairs, preferring the same friend
        allowed = [p for i, p in enumerate(self.pairs) if i not in bad] if bad else self.pairs
        pool = [p for p in allowed if p not in out and (not fkey or norm_name(p.friend) == fkey)] or \
            [p for p in allowed if p not in out]
        out += rng.sample(pool, min(anchors + max(0, k - len(out)) if not out else anchors, len(pool)))
        return out


def format_examples(pairs: list[Pair], me_label: str = "ME", max_chars: int = 9000) -> str:
    blocks: list[str] = []
    total = 0
    for n, p in enumerate(pairs, 1):
        lines = [f"Example {n}" + (f" (with {p.friend})" if p.friend else "") + ":"]
        for c in p.context:
            lines.append(f"{c['name'] if c['author'] == 'them' else me_label}: {c['text'][:240]}")
        for r in p.reply:
            lines.append(f"{me_label}: {r[:240]}")
        block = "\n".join(lines)
        if total + len(block) > max_chars:
            break
        blocks.append(block)
        total += len(block)
    return "\n\n".join(blocks)
