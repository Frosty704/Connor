"""API usage + cost tracking for every model call Connor makes.

    from connor.usage import record
    record("agent", model, response.usage)          # after any messages.create / stream

Prices: USD per million tokens (platform.claude.com/docs/en/about-claude/pricing, Nov 2026).
Haiku 5.5 has a higher tier for prompts over 100k tokens.
Where a gateway reports what a call really cost (usage.cost on OpenRouter and OpenCode), that number is
stored instead of an estimate. cost_source says which one a row holds: gateway, list (token counts at
list prices), or none (a provider Connor has no prices for, such as a local server).
Hub command `usage.summary {days?}`; event `usage.updated` after each call.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from .db import db

log = logging.getLogger(__name__)

# model prefix -> (input, cache_write_5m, cache_read, output) $/MTok
PRICES: dict[str, tuple[float, float, float, float]] = {
    "claude-haiku-5-5": (0.10, 0.125, 0.01, 0.50),
    "claude-haiku-5-5@long": (0.50, 0.625, 0.05, 2.50),      # prompt > 100k tokens
    "claude-sonnet-5-5": (2.00, 2.50, 0.10, 10.00),
    "claude-sonnet-5": (2.00, 2.50, 0.20, 10.00),
    "claude-opus-5-5": (4.00, 5.00, 0.20, 20.00),
    "claude-opus-5": (5.00, 6.25, 0.50, 25.00),
    "claude-fable-5-1": (10.00, 12.50, 0.25, 50.00),
    "claude-haiku-4-5": (1.00, 1.25, 0.10, 5.00),
    "claude-sonnet-4-6": (3.00, 3.75, 0.30, 15.00),
    # DeepSeek (api-docs.deepseek.com/quick_start/pricing): off-peak rates; peak = 2x
    "deepseek-flash": (0.15, 0.15, 0.003, 0.60),
    "deepseek-v4-pro": (0.66, 0.66, 0.022, 1.98),
}
WEB_SEARCH_USD = 10.0 / 1000
DEEPSEEK_SEARCH_USD = 0.75 / 1000


def _deepseek_peak(ts: float | None = None) -> bool:
    """Peak: 01:00-04:00 and 06:00-10:00 UTC, Monday-Friday."""
    t = time.gmtime(ts or time.time())
    return t.tm_wday < 5 and (1 <= t.tm_hour < 4 or 6 <= t.tm_hour < 10)

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_usage(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL, source TEXT NOT NULL, model TEXT NOT NULL,
    input INTEGER, cache_write INTEGER, cache_read INTEGER, output INTEGER,
    web_searches INTEGER, cost REAL
);
CREATE INDEX IF NOT EXISTS api_usage_ts ON api_usage(ts);
"""
_schema_ready = False
PRICED_PROVIDERS = ("anthropic", "deepseek")    # the ones PRICES has list prices for


def _ensure_schema() -> None:
    """The table, plus the columns added when providers arrived. Rows from before have no provider:
    the summary reads it from the model name, as the old rule did."""
    global _schema_ready
    if _schema_ready:
        return
    db.ensure_schema(SCHEMA)
    have = {r["name"] for r in db.query_sync("PRAGMA table_info(api_usage)")}
    for col in ("provider", "cost_source"):
        if col not in have:
            db.execute_sync(f"ALTER TABLE api_usage ADD COLUMN {col} TEXT")
    _schema_ready = True


# friendly names for the UI
SOURCES = {
    "agent": "Assistant (chat / voice)",
    "persona_reply": "Discord replies",
    "persona_profile": "Persona profile builds",
    "persona_compile": "Persona voice cards",
    "persona_try": "Persona sample replies",
    "hermes": "Hermes requests (list-price estimate; Hermes bills its own way)",
    "memory_review": "Remembering things on its own (Memory tab)",
    "translate": "Translation",
    "provider_test": "Provider tests (Keys tab)",
}


def _price(model: str, prompt_tokens: int) -> tuple[float, float, float, float]:
    m = model or ""
    if m.startswith("claude-haiku-5-5") and prompt_tokens > 100_000:
        return PRICES["claude-haiku-5-5@long"]
    for key in sorted(PRICES, key=len, reverse=True):
        if not key.endswith("@long") and m.startswith(key):
            return PRICES[key]
    return PRICES["claude-sonnet-5-5"]          # unknown model: assume a mid price


def _get(u: Any, name: str) -> int:
    v = u.get(name) if isinstance(u, dict) else getattr(u, name, None)
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def gateway_cost(usage: Any) -> float | None:
    """What the gateway says this call really cost (usage.cost), when it says. 0 is a real answer:
    OpenCode Go within its limits charges nothing."""
    v = usage.get("cost") if isinstance(usage, dict) else getattr(usage, "cost", None)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def cost_of(model: str, usage: Any, reported: float | None = None) -> tuple[float, dict]:
    from . import llm
    inp, cw, cr, out = (_get(usage, "input_tokens"), _get(usage, "cache_creation_input_tokens"),
                        _get(usage, "cache_read_input_tokens"), _get(usage, "output_tokens"))
    stu = usage.get("server_tool_use") if isinstance(usage, dict) else getattr(usage, "server_tool_use", None)
    searches = _get(stu, "web_search_requests") if stu else 0
    tokens = {"input": inp, "cache_write": cw, "cache_read": cr, "output": out, "web_searches": searches}
    provider = llm.provider_id(model)
    real = reported if reported is not None else gateway_cost(usage)
    if real is not None:
        return real, {**tokens, "cost_source": "gateway", "provider": provider}
    if provider not in PRICED_PROVIDERS:
        return 0.0, {**tokens, "cost_source": "none", "provider": provider}
    p_in, p_cw, p_cr, p_out = _price(model, inp + cw + cr)
    if provider == "deepseek":
        mult = 2.0 if _deepseek_peak() else 1.0
        cost = mult * (inp * p_in + cw * p_cw + cr * p_cr + out * p_out) / 1e6 + searches * DEEPSEEK_SEARCH_USD
    else:
        cost = (inp * p_in + cw * p_cw + cr * p_cr + out * p_out) / 1e6 + searches * WEB_SEARCH_USD
    return cost, {**tokens, "cost_source": "list", "provider": provider}


def record(source: str, model: str, usage: Any, cost: float | None = None) -> float:
    """Store one API call's usage; returns its cost. Never raises.
    cost: what the gateway reported, for a stream, whose final usage doesn't carry it."""
    try:
        if usage is None:
            return 0.0
        cost, t = cost_of(model, usage, cost)
        _ensure_schema()
        db.execute_sync("INSERT INTO api_usage(ts, source, model, input, cache_write, cache_read, output, "
                        "web_searches, cost, provider, cost_source) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (time.time(), source, str(model), t["input"], t["cache_write"], t["cache_read"], t["output"],
                         t["web_searches"], cost, t["provider"], t["cost_source"]))
        try:
            from .hub import hub
            hub.emit_threadsafe("usage.updated", {"source": source, "model": str(model), "cost": cost, **t})
        except Exception:
            pass
        return cost
    except Exception:
        log.debug("usage record failed", exc_info=True)
        return 0.0


_PROVIDER_SQL = "COALESCE(provider, CASE WHEN model LIKE 'deepseek%' THEN 'deepseek' ELSE 'anthropic' END)"


def summary(days: float | None = 30) -> dict:
    from . import providers
    _ensure_schema()
    now = time.time()
    since = now - days * 86400 if days else 0
    day0 = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))

    def total(t0: float) -> dict:
        r = db.query_sync("SELECT COUNT(*) calls, COALESCE(SUM(cost),0) cost, COALESCE(SUM(input),0) input, "
                          "COALESCE(SUM(cache_write),0) cache_write, COALESCE(SUM(cache_read),0) cache_read, "
                          "COALESCE(SUM(output),0) output, COALESCE(SUM(web_searches),0) web_searches "
                          "FROM api_usage WHERE ts >= ?", (t0,))[0]
        return {k: (round(v, 4) if k == "cost" else v) for k, v in r.items()}

    by = db.query_sync(f"SELECT source, model, {_PROVIDER_SQL} provider, COUNT(*) calls, SUM(cost) cost, SUM(input) input, "
                       "SUM(cache_write) cache_write, SUM(cache_read) cache_read, SUM(output) output, "
                       "SUM(web_searches) web_searches, COALESCE(MAX(cost_source), 'list') cost_source "
                       "FROM api_usage WHERE ts >= ? GROUP BY source, model, 3 ORDER BY cost DESC", (since,))
    for r in by:
        r["label"] = SOURCES.get(r["source"], r["source"])
        r["provider_label"] = providers.get(r["provider"]).label if r["provider"] in providers.TABLE else r["provider"]
        r["cost"] = round(r["cost"] or 0, 4)
        r["per_call"] = round((r["cost"] or 0) / max(1, r["calls"]), 5)
    daily = db.query_sync("SELECT strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') d, SUM(cost) cost, "
                          "COUNT(*) calls FROM api_usage WHERE ts >= ? GROUP BY d ORDER BY d", (since,))
    return {"today": total(day0), "week": total(now - 7 * 86400), "month": total(now - 30 * 86400),
            "period_days": days, "by_source": by,
            "daily": [{"date": d["d"], "cost": round(d["cost"] or 0, 4), "calls": d["calls"]} for d in daily],
            "prices": {k: dict(zip(("input", "cache_write", "cache_read", "output"), v)) for k, v in PRICES.items()},
            "priced_providers": list(PRICED_PROVIDERS), "since": since}


def register(hub) -> None:
    @hub.command("usage.summary")
    async def _summary(data, client):
        import asyncio
        return await asyncio.to_thread(summary, float(data.get("days", 30) or 30))
