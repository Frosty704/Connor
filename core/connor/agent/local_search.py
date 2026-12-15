"""Tool search that runs on this PC, for a provider whose endpoint has no server-side tool search
(OpenCode Go and Zen, Kimi, MiniMax, DeepSeek, Ollama, LM Studio: `llm.local_tool_search`).

Without it such a provider got every tool with every message (about 200 definitions). Now the request
carries the everyday (eager) tools plus one client tool, `tool_search {query, limit?}`. The model calls
it with a few keywords; BM25 over the other (deferred) tools returns their names and one-line
descriptions, and the found tools join the tools of the turn's next requests. The agent (service.py)
owns the loaded list; this module is pure: the index, the tool definition, the result text and the
bookkeeping of the loaded list. Nothing here touches a request, a model or the network.

The ranking is the one measured in data/research/toolsearch/baseline.md: Okapi BM25, k1 1.2, b 0.75,
the "split" tokenizer (runs of letters and digits, so snake_case splits) over a tool's name,
description, argument names and argument descriptions. On the owner's real searches the tool the turn
called next was in the top 5 for 85% of them.

Order matters for the prompt cache: the tools before the loaded ones never change while a provider's
tools stay the same, and found tools are only ever appended, so one load re-bills what follows the
tools once and the rest of the turn matches again.
"""
from __future__ import annotations

import collections
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any

NAME = "tool_search"               # the model-facing name; connor.log, the chat log and the prompts all say "tool search"
DEFAULT_LIMIT = 5
MAX_LIMIT = 10
MAX_QUERY = 500                    # characters; the hosted search takes the same
MAX_LOADED = 30                    # tools loaded at once, found and called directly together
CARRY = 12                         # tools the next turn starts with (used ones; see AgentService)
K1, B = 1.2, 0.75
DESCRIPTION_CHARS = 150            # one line per found tool

_TOKEN = re.compile(r"[a-z0-9]+")
_MCP_TAG = re.compile(r"^\[MCP server '([^']+)'(?: \(read-only\))?\] ")


def tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def _schema_text(schema: Any, out: list[str]) -> list[str]:
    """Argument names and argument descriptions, nested objects, arrays and alternatives included."""
    if not isinstance(schema, dict):
        return out
    for name, p in (schema.get("properties") or {}).items():
        out.append(str(name))
        if isinstance(p, dict):
            if p.get("description"):
                out.append(str(p["description"]))
            _schema_text(p, out)
            if isinstance(p.get("items"), dict):
                _schema_text(p["items"], out)
            for alt in ("anyOf", "oneOf", "allOf"):
                for a in p.get(alt) or []:
                    _schema_text(a, out)
    return out


class BM25:
    """Okapi BM25 over tool specs (anything with name, description and params)."""

    def __init__(self, specs) -> None:
        self.names = [t.name for t in specs]
        self.docs = [collections.Counter(tokens(" ".join([t.name, t.description or ""]
                                                         + _schema_text(t.params, []))))
                     for t in specs]
        self.len = [sum(d.values()) for d in self.docs]
        self.avg = sum(self.len) / max(1, len(self.len))
        df = collections.Counter(w for d in self.docs for w in d)
        n = len(self.docs)
        self.idf = {w: math.log(1 + (n - f + 0.5) / (f + 0.5)) for w, f in df.items()}

    def rank(self, query: str) -> list[tuple[str, float]]:
        """(name, score) best first, scores above 0 only; ties keep registry order."""
        q = tokens(query)
        scored: list[tuple[float, int]] = []
        for i, d in enumerate(self.docs):
            s = 0.0
            for w in q:
                f = d.get(w, 0)
                if f:
                    s += self.idf[w] * f * (K1 + 1) / (f + K1 * (1 - B + B * self.len[i] / self.avg))
            if s > 0:
                scored.append((s, i))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [(self.names[i], round(s, 3)) for s, i in scored]


# ---------------------------------------------------------------------------- the tool the model sees
def group_of(spec) -> str:
    """Where a deferred tool is listed in the tool's description: its MCP server, else its category."""
    m = _MCP_TAG.match(spec.description or "")
    return f"{m.group(1)} server" if m else (spec.category or "misc")


def definition(deferred) -> dict:
    """The client tool (Anthropic tool shape). Its description lists what can be found, by group with
    counts, in a fixed order, so the tools before the loaded ones stay the same request after request."""
    counts = collections.Counter(group_of(t) for t in deferred)
    groups = ", ".join(f"{g} ({n})" for g, n in sorted(counts.items(), key=lambda x: (-x[1], x[0])))
    return {
        "name": NAME,
        "description": (
            "Find more of Connor's tools. Only the everyday tools are listed in this request; the rest are "
            "loaded on demand. When none of your tools fits, call this with a few keywords (a service or "
            "tool name plus the action, e.g. 'vrchat friends online'), then call the tools it lists on your "
            "next step. Loaded tools stay available for the rest of the conversation turn. "
            f"What can be found, by group: {groups}."),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords: a service or tool name and what to do."},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT,
                          "description": f"How many tools to load, default {DEFAULT_LIMIT}."},
            },
            "required": ["query"],
        },
    }


def brief(spec) -> str:
    """One line: the first sentence of the description (the server tag cut off), short."""
    text = _MCP_TAG.sub("", (spec.description or "").strip()).replace("\n", " ")
    m = re.match(r".+?[.!?](?=\s|$)", text)
    line = (m.group(0) if m else text).strip()
    return line if len(line) <= DESCRIPTION_CHARS else line[:DESCRIPTION_CHARS - 1].rstrip() + "…"


# ---------------------------------------------------------------------------- the loaded list
def load(loaded: list[str], names, protect=()) -> list[str]:
    """Append `names` that aren't loaded yet, in the order given. Past MAX_LOADED the oldest go first,
    those the turn hasn't called (`protect` = called) before those it has, and never one of `names`.
    -> the names unloaded. A tool unloaded can still be called: calling a tool by name loads it again."""
    new = list(dict.fromkeys(names))
    for n in new:
        if n not in loaded:
            loaded.append(n)
    evicted: list[str] = []
    while len(loaded) > MAX_LOADED:
        pool = [n for n in loaded if n not in new]
        victim = next((n for n in pool if n not in protect), pool[0] if pool else None)
        if victim is None:
            break
        loaded.remove(victim)
        evicted.append(victim)
    return evicted


# ---------------------------------------------------------------------------- one search
@dataclass
class Found:
    text: str                                   # what the model reads
    names: list[str] = field(default_factory=list)      # tools returned, best first
    query: str = ""
    limit: int = DEFAULT_LIMIT
    ms: int = 0                                 # the search itself
    error: str = ""
    evicted: list[str] = field(default_factory=list)


def _limit(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, int(value)))


def search(deferred, args: dict, loaded: list[str], protect=()) -> Found:
    """Run the model's search over the deferred tools and load what it finds into `loaded`."""
    t0 = time.perf_counter()
    query = args.get("query") if isinstance(args, dict) else None
    limit = _limit(args.get("limit") if isinstance(args, dict) else None)
    if not isinstance(query, str) or not query.strip():
        return Found("Give some keywords to search for, for example a service or tool name and what to do.",
                     limit=limit, error="no_query")
    query = query.strip()[:MAX_QUERY]
    by_name = {t.name: t for t in deferred}
    ranked = BM25(deferred).rank(query)[:limit]
    names = [n for n, _ in ranked]
    ms = round((time.perf_counter() - t0) * 1000)
    if not names:
        return Found("No tools matched. Try other words: the service or tool name, or what you want done.",
                     query=query, limit=limit, ms=ms)
    already = set(loaded)
    evicted = load(loaded, names, protect)
    lines = [f"- {n}: {brief(by_name[n])}" + (" (already loaded)" if n in already else "") for n in names]
    text = "Loaded, call them now:\n" + "\n".join(lines)
    if evicted:
        text += (f"\nTo stay under {MAX_LOADED} loaded tools these were unloaded: {', '.join(evicted)}. "
                 "Calling one by name loads it again.")
    return Found(text, names, query, limit, ms, evicted=evicted)


def directly_called(called, deferred_names, loaded: list[str], protect=()) -> list[str]:
    """Tools the model called without finding them first: loaded now, so the requests that follow
    describe what its own earlier calls used. -> names unloaded to make room."""
    new = [n for n in dict.fromkeys(called) if n in deferred_names and n not in loaded]
    return load(loaded, new, protect) if new else []
