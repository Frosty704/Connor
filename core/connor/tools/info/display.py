"""Display-only tools: put text, translations, fact checks, sources and lists on the user's screens."""
from __future__ import annotations

from ..base import ToolContext, ToolResult, tool

_SOURCES_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"title": {"type": "string"}, "url": {"type": "string"}},
        "required": ["url"],
    },
}
VERDICTS = ["true", "false", "mixed", "unverified"]


def _clean_sources(sources) -> list[dict]:
    out = []
    for s in sources or []:
        if isinstance(s, str):
            s = {"url": s}
        if not isinstance(s, dict) or not str(s.get("url", "")).strip():
            continue
        url = str(s["url"]).strip()
        out.append({"title": str(s.get("title") or url).strip()[:200], "url": url})
    return out[:20]


@tool(
    name="show_text",
    description=(
        "Show a block of plain text on the desktop and VR panel (recipes, steps, code, a long answer the user "
        "should read rather than hear). Keep your spoken reply short when using this. Returns an ack."
    ),
    params={
        "type": "object",
        "properties": {"title": {"type": "string"}, "body": {"type": "string", "description": "Plain text"}},
        "required": ["title", "body"],
    },
    category="display",
)
async def show_text(ctx: ToolContext, title: str, body: str) -> ToolResult:
    if not (body or "").strip():
        return ToolResult.error("body is empty")
    await ctx.card("text", {"title": (title or "").strip(), "body": body.strip()})
    return ToolResult.text("Shown.")


@tool(
    name="show_translation",
    description=(
        "Display a translation you produced (you translate; this only shows it): original text, translation, "
        "language names or codes, and optional romanization (romaji, pinyin...) for non-Latin scripts. "
        "Use whenever you translate something so the user can read it on screen / in VR. Returns an ack."
    ),
    params={
        "type": "object",
        "properties": {
            "original": {"type": "string"},
            "translated": {"type": "string"},
            "source_lang": {"type": "string", "description": "e.g. 'Japanese' or 'ja'"},
            "target_lang": {"type": "string", "description": "e.g. 'English' or 'en'"},
            "romanized": {"type": "string", "description": "Romanization of the original (optional)"},
        },
        "required": ["original", "translated", "source_lang", "target_lang"],
    },
    category="display",
)
async def show_translation(ctx: ToolContext, original: str, translated: str, source_lang: str, target_lang: str,
                           romanized: str = "") -> ToolResult:
    data = {"source_lang": source_lang, "target_lang": target_lang, "original": original, "translated": translated}
    if (romanized or "").strip():
        data["romanized"] = romanized.strip()
    await ctx.card("translation", data)
    return ToolResult.text("Translation shown.")


@tool(
    name="show_fact_check",
    description=(
        "Display a fact-check verdict card after you have researched a claim (e.g. with web search): the claim, "
        "verdict (true / false / mixed / unverified), a one-to-three sentence summary, and the sources you used. "
        "Returns an ack."
    ),
    params={
        "type": "object",
        "properties": {
            "claim": {"type": "string"},
            "verdict": {"type": "string", "enum": VERDICTS},
            "summary": {"type": "string"},
            "sources": _SOURCES_SCHEMA,
        },
        "required": ["claim", "verdict", "summary"],
    },
    category="display",
)
async def show_fact_check(ctx: ToolContext, claim: str, verdict: str, summary: str, sources=None) -> ToolResult:
    v = (verdict or "").strip().lower()
    if v not in VERDICTS:
        return ToolResult.error(f"verdict must be one of {VERDICTS}")
    await ctx.card("fact_check", {"claim": claim, "verdict": v, "summary": summary,
                                  "sources": _clean_sources(sources)})
    return ToolResult.text("Fact check shown.")


@tool(
    name="show_sources",
    description="Display a list of source links (title + URL) on screen / VR panel, e.g. after a web search. Returns an ack.",
    params={"type": "object", "properties": {"sources": _SOURCES_SCHEMA}, "required": ["sources"]},
    category="display",
)
async def show_sources(ctx: ToolContext, sources) -> ToolResult:
    clean = _clean_sources(sources)
    if not clean:
        return ToolResult.error("no valid sources (each needs a url)")
    await ctx.card("sources", {"sources": clean})
    return ToolResult.text(f"{len(clean)} sources shown.")


@tool(
    name="show_list",
    description=(
        "Display a titled list on screen / VR panel (shopping list, steps, options, rankings). Items are plain "
        "strings. Not for saved notes/todos (use the note/todo tools). Returns an ack."
    ),
    params={
        "type": "object",
        "properties": {"title": {"type": "string"}, "items": {"type": "array", "items": {"type": "string"}}},
        "required": ["title", "items"],
    },
    category="display",
)
async def show_list(ctx: ToolContext, title: str, items) -> ToolResult:
    if isinstance(items, str):
        items = [x.strip() for x in items.splitlines() if x.strip()]
    items = [str(x) for x in (items or []) if str(x).strip()][:100]
    if not items:
        return ToolResult.error("items is empty")
    await ctx.card("list", {"title": (title or "").strip(), "items": items})
    return ToolResult.text(f"List of {len(items)} shown.")
