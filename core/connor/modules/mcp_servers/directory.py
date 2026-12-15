"""What Connor knows about the connected MCP servers without loading their tools.

MCP tools are deferred (found through tool search), so on its own the model doesn't know a server
exists. Three things fix that, all built from data the servers already give:

- a one-line **summary** per connected server for the system prompt ("what it covers + its key
  tools"): the user's own text if set, else a cached one-off LLM summary, else one made from the
  server's instructions and tool names;
- **keywords** per tool (the words of its name, title and first description sentence, without the
  server's name) and per server (the words of its name and summary), used only by match(); tool
  search sees each tool's own name and description behind a short server tag (service.py), not
  the summary: the summary in all of a server's tools made them look alike to its BM25 ranking;
- **match()**: the user's message against those keywords, giving a short per-message hint naming the
  tools that look relevant (no model call; sound-alike matching for spoken words).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from ... import names

STOP = set("""a an and are as at be by can do does for from get gets give how i if in into is it its me my of on
or our please show tell that the their them then there these this to use using was what when where which who why
will with you your via list lists set sets any all about current currently now also just one new info data
information returns return value values given specified optional required id ids tool tools""".split()) - {"set", "sets"}
MIN_SCORE = 2.0
MAX_HINT_TOOLS = 4


def words(text: str) -> list[str]:
    """Lower-case content words; snake_case and camelCase split ('getPlayerCount' -> get player count)."""
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(text or ""))
    return [w for w in re.findall(r"[a-z0-9]+", s.lower()) if len(w) > 1 and w not in STOP]


def short_name(server: str, tool: str) -> str:
    """The tool's own name without a repeated server prefix: on server 'store', 'store_get_price'
    -> 'get_price' and 'store_me' -> 'me'. A server named '<base>_<n>' (the UI's name for a second
    entry of the same server) also drops '<base>_'. What is left must start with a letter and have
    two characters, else the name stays whole ('store_2', 'store_x')."""
    t = str(tool)
    bases = [str(server)]
    base = re.sub(r"_\d+$", "", str(server))
    if base and base != server:
        bases.append(base)
    for b in bases:
        for pre in (f"{b}_", f"{b}-", f"{b}."):
            rest = t[len(pre):]
            if t.lower().startswith(pre.lower()) and len(rest) >= 2 and rest[0].isalpha():
                return rest
    return t


def first_sentence(text: str, limit: int = 160) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    m = re.match(r"(.+?[.!?])(\s|$)", s)
    s = m.group(1) if m else s
    return s if len(s) <= limit else s[:limit].rsplit(" ", 1)[0] + "…"


def basic_summary(server: str, instructions: str, tools: list[dict]) -> str:
    """Without a model: the server's own first sentence, else the themes of its tool names."""
    lead = first_sentence(instructions, 140)
    if lead:
        return lead
    common: dict[str, int] = {}
    for t in tools:
        for w in words(short_name(server, t.get("name", ""))):
            common[w] = common.get(w, 0) + 1
    top = [w for w, _ in sorted(common.items(), key=lambda kv: (-kv[1], kv[0]))
           if w not in words(server)][:8]
    return ("tools about " + ", ".join(top)) if top else f"{len(tools)} tools"


def key_tools(server: str, tools: list[dict], n: int = 6) -> list[str]:
    """A few representative tools: read-only and short-named first (they answer questions)."""
    def rank(t):
        ro = (t.get("annotations") or {}).get("readOnlyHint")
        return (0 if ro else 1, len(t.get("name", "")))
    return [t["name"] for t in sorted(tools, key=rank)[:n]]


def tools_hash(tools: list[dict]) -> str:
    sig = json.dumps(sorted((t.get("name"), str(t.get("description") or "")[:200]) for t in tools))
    return hashlib.sha1(sig.encode("utf-8")).hexdigest()[:16]


SUMMARY_PROMPT = (
    "You describe an MCP server for a voice assistant's tool directory. In at most 22 words, say what "
    "kinds of requests its tools can answer or do - concrete nouns and verbs a user would say (e.g. "
    "\"live player counts, store prices and app details for games\"). No tool names, no marketing, no "
    "preamble. Server: {name}\nInstructions: {instructions}\nTools:\n{tools}")


async def llm_summary(client, model: str, server: str, instructions: str, tools: list[dict]) -> str:
    """One short call (cached by the caller per server + tool list)."""
    lines = "\n".join(f"- {short_name(server, t['name'])}: {first_sentence(t.get('description') or '', 110)}"
                      for t in tools[:60])
    from ...llm import quick_options
    from ...usage import record
    msgs = [{"role": "user", "content": SUMMARY_PROMPT.format(
        name=server, instructions=first_sentence(instructions, 300) or "(none)", tools=lines)}]
    try:
        resp = await client.messages.create(model=model, max_tokens=400, messages=msgs, **quick_options(model))
    except Exception as e:  # noqa: BLE001 - options this model rejects: plain request
        if getattr(e, "status_code", None) != 400:
            raise
        resp = await client.messages.create(model=model, max_tokens=400, messages=msgs)
    record("mcp_summary", model, getattr(resp, "usage", None))
    text = "".join(getattr(b, "text", "") for b in (getattr(resp, "content", None) or [])
                   if getattr(b, "type", "") == "text").strip().strip('"')
    if not text:
        raise ValueError(f"no text in the reply (stop: {getattr(resp, 'stop_reason', '?')})")
    return first_sentence(text, 200).rstrip(".")


@dataclass
class Entry:
    server: str
    summary: str
    tools: list[dict]                       # [{name (registered), raw, brief, kw:set}]
    server_kw: set[str] = field(default_factory=set)


def build_entry(server: str, summary: str, tools: list[tuple[str, dict]]) -> Entry:
    """tools: (registered tool name, MCP tool dict). The server's own name is left out of the tool
    keywords - every tool would match it - and name words count more than description words."""
    own = {_stem(w) for w in words(server)}
    skw = set(words(server)) | set(words(summary))
    items = []
    for reg, t in tools:
        brief = first_sentence(t.get("description") or t.get("title") or t.get("name") or "", 90)
        name_kw = {_stem(w) for w in words(short_name(server, t.get("name", ""))) + words(t.get("title") or "")} - own
        desc_kw = {_stem(w) for w in words(first_sentence(t.get("description") or "", 240))} - own - name_kw
        items.append({"name": reg, "raw": t.get("name"), "brief": brief, "kw": name_kw | desc_kw,
                      "name_kw": name_kw, "desc_kw": desc_kw})
    return Entry(server, summary, items, skw)


def _stem(w: str) -> str:
    for suf in ("ing", "es", "s"):          # not "er": player is not play
        if len(w) > len(suf) + 2 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def match(text: str, entries: list[Entry]) -> list[tuple[Entry, list[dict]]]:
    """Servers + tools that look relevant to the message, best first. A server named in the message
    ("check steam", sound-alikes included) counts strongly; tool keyword overlap picks its tools."""
    q = words(text)
    if not q:
        return []
    qs = {_stem(w) for w in q}
    out = []
    for e in entries:
        named = any(names.name_score(w, e.server) >= 0.85 for w in q) if e.server else False
        own = {_stem(w) for w in words(e.server)}
        s_hits = len((qs - own) & {_stem(w) for w in e.server_kw})
        scored = []
        for t in e.tools:
            hits = 2 * len(qs & t.get("name_kw", t["kw"])) + len(qs & t.get("desc_kw", set()))
            if hits:
                scored.append((hits, t))
        scored.sort(key=lambda x: (-x[0], len(x[1]["name"])))
        best = scored[0][0] if scored else 0
        score = (3.0 if named else 0.0) + best + 0.5 * s_hits
        if score >= MIN_SCORE and (best >= 2 or named or s_hits >= 2):
            top = [t for h, t in scored if h >= max(2, best - 1)][:MAX_HINT_TOOLS]
            out.append((score, e, top))
    out.sort(key=lambda x: -x[0])
    if out:                                  # a second server only when it's nearly as good a fit
        best_score = out[0][0]
        out = [x for x in out if x[0] >= 0.6 * best_score]
    return [(e, top) for _, e, top in out]


def hint(text: str, entries: list[Entry]) -> str | None:
    found = match(text, entries)[:2]
    if not found:
        return None
    parts = []
    for e, top in found:
        if top:
            tl = "; ".join(f"{t['name']} ({t['brief']})" if t["brief"] else t["name"] for t in top)
            parts.append(f"the connected MCP server '{e.server}' has tools for this: {tl}")
        else:
            parts.append(f"the connected MCP server '{e.server}' ({e.summary}) may cover this - "
                         f"tool-search for '{e.server}' plus the task words")
    return ("For this request, " + " | ".join(parts) + ". Use them (load with tool search) before "
            "searching the web; use the web only for what they don't cover.")
