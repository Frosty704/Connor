"""Markets module tools: crypto (CoinGecko), stocks (yfinance, optional) and currency conversion
(Frankfurter / open.er-api). Every tool shows a card ("price" for quotes, "text" for conversions)."""
from __future__ import annotations

import asyncio
import logging
import math
import time

from ...tools.base import ToolContext, ToolResult, tool
from ...tools.info._common import FetchError, downsample, fmt_num, get_json

log = logging.getLogger(__name__)

COINGECKO = "https://api.coingecko.com/api/v3"
FRANKFURTER = ["https://api.frankfurter.app/latest", "https://api.frankfurter.dev/v1/latest"]
ER_API = "https://open.er-api.com/v6/latest/{base}"

# Common tickers resolved without a /search round-trip (CoinGecko ids).
KNOWN_COINS = {
    "btc": "bitcoin", "bitcoin": "bitcoin", "eth": "ethereum", "ethereum": "ethereum", "sol": "solana",
    "solana": "solana", "doge": "dogecoin", "dogecoin": "dogecoin", "xrp": "ripple", "ada": "cardano",
    "usdt": "tether", "usdc": "usd-coin", "bnb": "binancecoin", "ltc": "litecoin", "dot": "polkadot",
    "avax": "avalanche-2", "link": "chainlink", "trx": "tron", "xmr": "monero", "shib": "shiba-inu",
    "ton": "the-open-network", "pepe": "pepe", "bch": "bitcoin-cash", "xlm": "stellar", "atom": "cosmos",
}
_id_cache: dict[str, tuple[str, float]] = {}
_ID_TTL = 7 * 86400

CURRENCY_SYMBOLS = {"usd": "$", "eur": "€", "gbp": "£", "jpy": "¥", "cny": "¥", "inr": "₹", "krw": "₩",
                    "cad": "C$", "aud": "A$"}


def _cur(code: str) -> str:
    return CURRENCY_SYMBOLS.get(code.lower(), "")


def _money(x: float | None, cur: str) -> str:
    if x is None:
        return "?"
    sym = _cur(cur)
    return f"{sym}{fmt_num(x)}" if sym else f"{fmt_num(x)} {cur.upper()}"


def _pct(p: float | None) -> str:
    if p is None or (isinstance(p, float) and math.isnan(p)):
        return "n/a"
    return f"{p:+.2f}%"


def _big(x: float | None) -> str:
    if not x:
        return "?"
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if abs(x) >= div:
            return f"{x / div:.2f}{suf}"
    return f"{x:,.0f}"


# --------------------------------------------------------------------------- crypto
async def resolve_coin(ctx, sym: str) -> str | None:
    key = sym.strip().lower()
    if not key:
        return None
    if key in KNOWN_COINS:
        return KNOWN_COINS[key]
    hit = _id_cache.get(key)
    if hit and time.time() - hit[1] < _ID_TTL:
        return hit[0]
    data = await get_json(ctx, f"{COINGECKO}/search", params={"query": key})
    coins = (data or {}).get("coins") or []
    if not coins:
        return None

    def rank(c):
        r = c.get("market_cap_rank")
        return r if isinstance(r, int) else 10**9

    exact_sym = [c for c in coins if str(c.get("symbol", "")).lower() == key]
    exact_name = [c for c in coins if str(c.get("id", "")).lower() == key or str(c.get("name", "")).lower() == key]
    pool = exact_sym or exact_name or coins
    best = min(pool, key=rank)
    _id_cache[key] = (best["id"], time.time())
    return best["id"]


@tool(
    name="crypto_price",
    description=(
        "Live cryptocurrency prices from CoinGecko. Accepts tickers or names (BTC, eth, solana, dogecoin). "
        "Returns price, 24h change, 24h high/low and market cap for each coin, and shows a price card with a "
        "7-day sparkline. Use for any crypto price question."
    ),
    params={
        "type": "object",
        "properties": {
            "symbols": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 10,
                        "description": "Coin tickers or names, e.g. ['BTC','ETH']"},
            "vs_currency": {"type": "string",
                            "description": "Fiat/quote currency code, e.g. USD, EUR. Default: user's currency"},
        },
        "required": ["symbols"],
    },
    category="info",
    eager=True,
)
async def crypto_price(ctx: ToolContext, symbols: list[str] | str, vs_currency: str = "") -> ToolResult:
    if isinstance(symbols, str):
        symbols = [s for s in symbols.replace(",", " ").split() if s]
    symbols = [s for s in (symbols or []) if str(s).strip()][:10]
    if not symbols:
        return ToolResult.error("no symbols given")
    vs = (vs_currency or ctx.settings.general.currency or "USD").strip().lower()
    try:
        ids = await asyncio.gather(*(resolve_coin(ctx, s) for s in symbols))
    except FetchError as e:
        return ToolResult.error(f"CoinGecko lookup failed: {e}")
    unknown = [s for s, i in zip(symbols, ids) if not i]
    wanted = list(dict.fromkeys(i for i in ids if i))
    if not wanted:
        return ToolResult.error(f"Unknown coin(s): {', '.join(unknown)}")
    rows = []
    try:
        rows = await get_json(ctx, f"{COINGECKO}/coins/markets", params={
            "vs_currency": vs, "ids": ",".join(wanted), "sparkline": "true",
            "price_change_percentage": "24h"}) or []
    except FetchError as e:
        log.info("coins/markets failed (%s); falling back to simple/price", e)
        try:
            simple = await get_json(ctx, f"{COINGECKO}/simple/price", params={
                "ids": ",".join(wanted), "vs_currencies": vs, "include_24hr_change": "true",
                "include_market_cap": "true"}) or {}
        except FetchError as e2:
            return ToolResult.error(f"CoinGecko failed: {e2}")
        for cid in wanted:
            d = simple.get(cid) or {}
            if vs in d:
                rows.append({"id": cid, "symbol": cid, "name": cid.replace("-", " ").title(),
                             "current_price": d[vs], "price_change_percentage_24h": d.get(f"{vs}_24h_change"),
                             "market_cap": d.get(f"{vs}_market_cap")})
    if isinstance(rows, dict):  # error payload
        return ToolResult.error(f"CoinGecko error: {rows.get('error') or rows}")
    by_id = {r.get("id"): r for r in rows}
    lines = []
    for cid in wanted:
        r = by_id.get(cid)
        if not r or r.get("current_price") is None:
            unknown.append(cid)
            continue
        price = float(r["current_price"])
        pct = r.get("price_change_percentage_24h")
        chg = r.get("price_change_24h")
        if chg is None and pct is not None:
            chg = price - price / (1 + pct / 100)
        spark = downsample(((r.get("sparkline_in_7d") or {}).get("price")) or [], 56)
        sym = str(r.get("symbol", cid)).upper()
        await ctx.card("price", {
            "symbol": sym, "name": r.get("name") or sym, "price": price, "currency": vs.upper(),
            "change_pct": pct, "change_abs": chg, "spark": spark, "source": "CoinGecko", "asset": "crypto",
        })
        extra = []
        if r.get("low_24h") is not None and r.get("high_24h") is not None:
            extra.append(f"24h range {_money(r['low_24h'], vs)}-{_money(r['high_24h'], vs)}")
        if r.get("market_cap"):
            extra.append(f"mcap {_big(r['market_cap'])}")
        lines.append(f"{r.get('name') or sym} ({sym}): {_money(price, vs)}, {_pct(pct)} 24h"
                     + (f"; {', '.join(extra)}" if extra else ""))
    if unknown:
        lines.append(f"Not found: {', '.join(dict.fromkeys(unknown))}")
    if not lines:
        return ToolResult.error("No prices returned")
    return ToolResult.text("\n".join(lines) + "\n(CoinGecko)")


# --------------------------------------------------------------------------- stocks
PERIODS = {"5d": ("5d", "30m"), "1mo": ("1mo", "1d"), "6mo": ("6mo", "1d"), "1y": ("1y", "1wk")}


def _stock_sync(symbol: str, period: str) -> dict:
    import yfinance as yf

    sym = symbol.strip().upper()
    t = yf.Ticker(sym)
    hist = None
    try:
        p, iv = PERIODS.get(period, PERIODS["1mo"])
        hist = t.history(period=p, interval=iv, auto_adjust=False)
    except Exception as e:
        log.info("history %s failed: %s", sym, e)
    if hist is None or hist.empty:
        # Maybe the model passed a company name: resolve via Yahoo search.
        try:
            res = yf.Search(symbol, max_results=3, news_count=0)
            quotes = [q for q in (res.quotes or []) if q.get("symbol")]
            eq = [q for q in quotes if q.get("quoteType") in ("EQUITY", "ETF", "INDEX", "MUTUALFUND")] or quotes
            if eq and eq[0]["symbol"].upper() != sym:
                return _stock_sync(eq[0]["symbol"], period) | {"resolved_from": symbol}
        except Exception as e:
            log.info("yf search %s failed: %s", symbol, e)
        return {"symbol": sym, "error": "no data (unknown ticker?)"}
    fi = t.fast_info
    def g(name):
        try:
            v = fi[name]
            return None if v is None or (isinstance(v, float) and math.isnan(v)) else v
        except Exception:
            return None
    closes = [float(x) for x in hist["Close"].tolist() if x == x]
    price = g("lastPrice") or (closes[-1] if closes else None)
    prev = g("previousClose") or g("regularMarketPreviousClose")
    name = sym
    try:
        info = t.get_info() if hasattr(t, "get_info") else t.info
        name = info.get("shortName") or info.get("longName") or sym
        prev = prev or info.get("regularMarketPreviousClose")
    except Exception:
        pass
    chg = (price - prev) if (price is not None and prev) else None
    pct = (chg / prev * 100) if chg is not None and prev else None
    return {
        "symbol": sym, "name": name, "price": price, "prev_close": prev, "change_abs": chg, "change_pct": pct,
        "currency": g("currency") or "USD", "day_low": g("dayLow"), "day_high": g("dayHigh"),
        "market_cap": g("marketCap"), "spark": downsample(closes, 56),
    }


_STOCK_SYNC = _stock_sync


def have_yfinance() -> bool:
    import importlib.util
    try:
        return importlib.util.find_spec("yfinance") is not None
    except (ImportError, ValueError):
        return False


@tool(
    name="stock_quote",
    description=(
        "Stock / ETF / index quotes via Yahoo Finance (ticker symbols like AAPL, MSFT, SPY, ^GSPC, 7203.T; "
        "a company name also works). Returns price, change vs previous close, day range and market cap, and "
        "shows a price card with a sparkline over `range` (5d, 1mo, 6mo, 1y; default 1mo). Prices may be delayed."
    ),
    params={
        "type": "object",
        "properties": {
            "symbols": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8,
                        "description": "Ticker symbols, e.g. ['AAPL','NVDA']"},
            "range": {"type": "string", "enum": list(PERIODS), "default": "1mo",
                      "description": "Sparkline period"},
        },
        "required": ["symbols"],
    },
    category="info",
    eager=True,
)
async def stock_quote(ctx: ToolContext, symbols: list[str] | str, range: str = "1mo") -> ToolResult:  # noqa: A002
    if isinstance(symbols, str):
        symbols = [s for s in symbols.replace(",", " ").split() if s]
    symbols = [s for s in (symbols or []) if str(s).strip()][:8]
    if not symbols:
        return ToolResult.error("no symbols given")
    if _stock_sync is _STOCK_SYNC and not have_yfinance():
        return ToolResult.error("Stock quotes need the Python package yfinance, which isn't installed "
                                "(pip install yfinance). Crypto prices and currency conversion still work.")
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*(ctx.run_sync(_stock_sync, s, range) for s in symbols), return_exceptions=True),
            timeout=30)
    except asyncio.TimeoutError:
        return ToolResult.error("Yahoo Finance timed out")
    lines = []
    for s, r in zip(symbols, results):
        if isinstance(r, Exception):
            lines.append(f"{s.upper()}: error {type(r).__name__}: {str(r)[:100]}")
            continue
        if r.get("error") or r.get("price") is None:
            lines.append(f"{s.upper()}: {r.get('error') or 'no price'}")
            continue
        cur = r["currency"]
        await ctx.card("price", {
            "symbol": r["symbol"], "name": r["name"], "price": r["price"], "currency": cur,
            "change_pct": r["change_pct"], "change_abs": r["change_abs"], "spark": r["spark"],
            "source": "Yahoo Finance", "asset": "stock",
        })
        parts = [f"{r['name']} ({r['symbol']}): {_money(r['price'], cur)}"]
        if r["change_abs"] is not None:
            parts.append(f"{r['change_abs']:+.2f} ({_pct(r['change_pct'])}) vs prev close")
        if r["day_low"] and r["day_high"]:
            parts.append(f"day {fmt_num(r['day_low'])}-{fmt_num(r['day_high'])}")
        if r["market_cap"]:
            parts.append(f"mcap {_big(r['market_cap'])}")
        if r.get("resolved_from"):
            parts.append(f"(matched '{r['resolved_from']}')")
        lines.append(", ".join(parts))
    ok = any(not isinstance(r, Exception) and r.get("price") is not None for r in results)
    text = "\n".join(lines) + "\n(Yahoo Finance, may be delayed)"
    return ToolResult.text(text) if ok else ToolResult.error(text)


# --------------------------------------------------------------------------- currency
async def _fx_rate(ctx, base: str, quote: str) -> tuple[float, str, str]:
    """-> (rate, date, source)."""
    errs = []
    for url in FRANKFURTER:
        try:
            data = await get_json(ctx, url, params={"from": base, "to": quote}, timeout=8, allow_404=True)
            rate = ((data or {}).get("rates") or {}).get(quote)
            if rate:
                return float(rate), data.get("date", ""), "ECB via Frankfurter"
            errs.append("Frankfurter: unsupported currency")
            break
        except FetchError as e:
            errs.append(f"Frankfurter: {e}")
            if "HTTP 4" in str(e):  # 422 etc. = unsupported pair, don't retry the mirror
                break
    try:
        data = await get_json(ctx, ER_API.format(base=base), timeout=8, allow_404=True)
        if data and data.get("result") == "success":
            rate = (data.get("rates") or {}).get(quote)
            if rate:
                return float(rate), str(data.get("time_last_update_utc", ""))[:16], "open.er-api.com"
            errs.append(f"open.er-api: no rate for {quote}")
        else:
            errs.append(f"open.er-api: {(data or {}).get('error-type', 'unsupported base')}")
    except FetchError as e:
        errs.append(f"open.er-api: {e}")
    raise FetchError("; ".join(errs))


@tool(
    name="currency_convert",
    description=(
        "Convert money between currencies using current reference exchange rates (ECB via Frankfurter, "
        "with a broader fallback). ISO codes like USD, EUR, JPY, GBP. Crypto tickers (BTC, ETH) also work "
        "via CoinGecko. Returns the converted amount and the rate, and shows a card."
    ),
    params={
        "type": "object",
        "properties": {
            "amount": {"type": "number", "description": "Amount in the source currency"},
            "from_currency": {"type": "string", "description": "Source currency code, e.g. USD"},
            "to_currency": {"type": "string", "description": "Target currency code, e.g. EUR. Default: user's currency"},
        },
        "required": ["amount", "from_currency"],
    },
    category="info",
    eager=True,
)
async def currency_convert(ctx: ToolContext, amount: float, from_currency: str, to_currency: str = "") -> ToolResult:
    base = (from_currency or "").strip().upper()
    quote = (to_currency or ctx.settings.general.currency or "USD").strip().upper()
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return ToolResult.error("amount must be a number")
    if not base:
        return ToolResult.error("from_currency is required")
    if base == quote:
        return ToolResult.text(f"{fmt_num(amount)} {base} = {fmt_num(amount)} {quote}")
    rate = date = source = None
    try:
        rate, date, source = await _fx_rate(ctx, base, quote)
    except FetchError as fx_err:
        # Maybe one side is a crypto asset.
        try:
            if base.lower() in KNOWN_COINS or quote.lower() in KNOWN_COINS:
                coin_side, fiat, invert = (base, quote, False) if base.lower() in KNOWN_COINS else (quote, base, True)
                cid = KNOWN_COINS[coin_side.lower()]
                d = await get_json(ctx, f"{COINGECKO}/simple/price",
                                   params={"ids": cid, "vs_currencies": fiat.lower()})
                p = ((d or {}).get(cid) or {}).get(fiat.lower())
                if p:
                    rate = (1 / float(p)) if invert else float(p)
                    date, source = "now", "CoinGecko"
        except FetchError:
            pass
        if rate is None:
            return ToolResult.error(f"Could not convert {base} to {quote}: {fx_err}")
    converted = amount * rate
    head = f"{fmt_num(amount)} {base} = {fmt_num(converted)} {quote}"
    detail = f"1 {base} = {rate:.6g} {quote} ({source}{', ' + date if date else ''})"
    await ctx.card("text", {"title": head, "body": detail})
    return ToolResult.text(f"{head}. {detail}")
