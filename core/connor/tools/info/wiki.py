"""Wikipedia summaries and dictionary definitions."""
from __future__ import annotations

import html
import logging
import re
from urllib.parse import quote

from ..base import ToolContext, ToolResult, tool
from ._common import WIKIMEDIA_HEADERS, FetchError, get_json

log = logging.getLogger(__name__)

DICT_API = "https://api.dictionaryapi.dev/api/v2/entries/en/{word}"
WIKTIONARY = "https://en.wiktionary.org/api/rest_v1/page/definition/{word}"


def _sentences(text: str, n: int) -> str:
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])", (text or "").strip())
    return " ".join(parts[:max(1, n)]).strip()


async def _summary(ctx, lang: str, title: str) -> dict | None:
    url = f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{quote(title.replace(' ', '_'), safe='')}"
    return await get_json(ctx, url, params={"redirect": "true"}, headers=WIKIMEDIA_HEADERS, allow_404=True)


async def _search(ctx, lang: str, query: str, limit: int = 5) -> list[str]:
    data = await get_json(ctx, f"https://{lang}.wikipedia.org/w/api.php", params={
        "action": "query", "list": "search", "srsearch": query, "srlimit": str(limit), "format": "json",
        "srprop": ""}, headers=WIKIMEDIA_HEADERS)
    return [r["title"] for r in ((data or {}).get("query") or {}).get("search", [])]


@tool(
    name="wikipedia",
    description=(
        "Look up a topic on Wikipedia and get a short encyclopedic summary (first few sentences of the lead). "
        "Good for 'who is / what is' questions about well-established topics, people, places, concepts. "
        "For news or fast-changing facts prefer web search. Returns title, description, summary and URL; "
        "shows a card. `lang` is a Wikipedia language code (en, de, ja, ...)."
    ),
    params={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Topic or article title"},
            "sentences": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
            "lang": {"type": "string", "default": "en", "description": "Wikipedia language code"},
        },
        "required": ["query"],
    },
    category="info",
)
async def wikipedia(ctx: ToolContext, query: str, sentences: int = 3, lang: str = "en") -> ToolResult:
    query = (query or "").strip()
    if not query:
        return ToolResult.error("query is empty")
    lang = re.sub(r"[^a-z-]", "", (lang or "en").lower()) or "en"
    sentences = max(1, min(int(sentences or 3), 10))
    try:
        page = await _summary(ctx, lang, query)
        if not page or page.get("type") in ("disambiguation", "https://mediawiki.org/wiki/HyperSwitch/errors/not_found"):
            titles = await _search(ctx, lang, query)
            page = None
            for t in titles[:3]:
                p = await _summary(ctx, lang, t)
                if p and p.get("type") != "disambiguation" and p.get("extract"):
                    page = p
                    break
    except FetchError as e:
        return ToolResult.error(f"Wikipedia request failed: {e}")
    if not page or not page.get("extract"):
        return ToolResult.error(f"No Wikipedia article found for '{query}'.")
    title = page.get("title") or query
    desc = page.get("description") or ""
    summary = _sentences(page["extract"], sentences)
    url = ((page.get("content_urls") or {}).get("desktop") or {}).get("page") or \
        f"https://{lang}.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}"
    await ctx.card("text", {"title": title + (f" — {desc}" if desc else ""), "body": f"{summary}\n\nSource: {url}"})
    return ToolResult.text(f"{title}{f' ({desc})' if desc else ''}: {summary}\n{url}")


def _strip_html(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


@tool(
    name="define_word",
    description=(
        "Dictionary lookup for an English word or short phrase: pronunciation, part(s) of speech, top "
        "definitions, an example and synonyms. Shows a card. For other languages, or etymology, answer yourself."
    ),
    params={
        "type": "object",
        "properties": {"word": {"type": "string", "description": "Word to define"}},
        "required": ["word"],
    },
    category="info",
)
async def define_word(ctx: ToolContext, word: str) -> ToolResult:
    w = (word or "").strip()
    if not w:
        return ToolResult.error("word is empty")
    lines: list[str] = []
    phonetic = ""
    try:
        data = await get_json(ctx, DICT_API.format(word=quote(w.lower())), allow_404=True)
    except FetchError as e:
        log.info("dictionaryapi failed: %s", e)
        data = None
    if isinstance(data, list) and data:
        entry = data[0]
        phonetic = entry.get("phonetic") or next((p.get("text") for p in entry.get("phonetics", []) if p.get("text")), "")
        syns: list[str] = []
        for m in [m for e in data for m in e.get("meanings", [])][:4]:
            defs = m.get("definitions", [])[:2]
            if not defs:
                continue
            items = []
            for i, d in enumerate(defs, 1):
                s = f"{i}. {d.get('definition', '').strip()}"
                if d.get("example"):
                    s += f' (e.g. "{d["example"].strip()}")'
                items.append(s)
                syns += d.get("synonyms", [])
            syns += m.get("synonyms", [])
            lines.append(f"{m.get('partOfSpeech', '?')}: " + " ".join(items))
        if syns:
            lines.append("Synonyms: " + ", ".join(list(dict.fromkeys(syns))[:6]))
    if not lines:  # fallback: Wiktionary
        try:
            wk = await get_json(ctx, WIKTIONARY.format(word=quote(w)), headers=WIKIMEDIA_HEADERS, allow_404=True)
        except FetchError as e:
            return ToolResult.error(f"Dictionary lookup failed: {e}")
        for sec in ((wk or {}).get("en") or [])[:4]:
            defs = [_strip_html(d.get("definition", "")) for d in sec.get("definitions", [])]
            defs = [d for d in defs if d][:2]
            if defs:
                lines.append(f"{sec.get('partOfSpeech', '?').lower()}: " +
                             " ".join(f"{i}. {d}" for i, d in enumerate(defs, 1)))
        if not lines:
            return ToolResult.error(f"No definition found for '{w}'.")
    head = f"{w}" + (f" {phonetic}" if phonetic else "")
    await ctx.card("text", {"title": head, "body": "\n".join(lines)})
    return ToolResult.text(head + " — " + " | ".join(lines))
