"""Markets: live prices and money conversion.

Tools (tools.py, all eager): crypto_price (CoinGecko), stock_quote (Yahoo Finance via the
optional `yfinance` package), currency_convert (ECB rates via Frankfurter, open.er-api fallback,
crypto via CoinGecko). Quotes show a "price" card (sparkline) on the desktop, the VR panel and
as a VR pop-up. No settings, no keys; without yfinance only stock quotes are unavailable (LED amber).
"""
from __future__ import annotations

from ...vr import popup as P
from ..base import CardKind, Module, Status

SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥"}


def fmt_price(v, currency: str = "") -> str:
    f = P.num(v)
    if f is None:
        return str(v or "-")
    digits = 2 if abs(f) >= 1 else 6
    sym = SYMBOLS.get(currency.upper(), "")
    s = f"{f:,.{digits}f}"
    return f"{sym}{s}" if sym else f"{s} {currency}".strip()


def price_popup(c: P.Canvas, d: dict, images: dict) -> str:
    """VR pop-up for a "price" card: name, big price, change, sparkline."""
    pct = P.num(d.get("change_pct"))
    up = (pct if pct is not None else (P.num(d.get("change_abs")) or 0)) >= 0
    col = P.UP if up else P.DOWN
    title = f"{d.get('name') or d.get('symbol') or 'Quote'}" + (
        f" ({d['symbol']})" if d.get("name") and d.get("symbol") else "")
    c.text(title, 30, P.ACCENT, bold=True, max_lines=1)
    c.text(fmt_price(d.get("price"), str(d.get("currency") or "")), 54, P.TEXT, bold=True, max_lines=1)
    chg = []
    if P.num(d.get("change_abs")) is not None:
        chg.append(f"{P.num(d['change_abs']):+,.2f}")
    if pct is not None:
        chg.append(f"({pct:+.2f}%)")
    if chg:
        c.text(" ".join(chg) + "  24h", 26, col, max_lines=1)
    c.gap(4)
    P.sparkline(c, d.get("spark") or [], col)
    return title


class MarketsModule(Module):
    id = "markets"
    name = "Markets"
    description = ("Stock quotes, crypto prices and currency conversion, with price cards on the desktop "
                   "and in VR.")
    version = "1.0"
    default_enabled = True
    tools = ["connor.modules.markets.tools"]
    cards = [CardKind("price", "quote", popup=price_popup, shareable=True)]
    ui = {"order": 10}

    def prompt(self, ctx) -> str:
        return ("- Prices and money: crypto_price / stock_quote for live prices, currency_convert for "
                "exchange rates (never convert currencies in your head).")

    def status(self, ctx) -> Status:
        from .tools import have_yfinance
        if not have_yfinance():
            return Status("warn", "Stocks unavailable",
                          "The Python package yfinance isn't installed, so stock quotes don't work "
                          "(pip install yfinance). Crypto prices and currency conversion do.")
        return Status("on", "Ready")


MODULE = MarketsModule()
