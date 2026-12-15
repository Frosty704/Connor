"""weather / finance / wiki / images with a fake HTTP session."""
import asyncio

import pytest

from connor.modules.markets import tools as finance
from connor.tools.info import images

from .conftest import call, text_of

pytestmark = pytest.mark.asyncio

PORTLANDS = {"results": [
    {"name": "Portland", "admin1": "Maine", "country_code": "US", "country": "United States",
     "latitude": 43.66, "longitude": -70.25, "timezone": "America/New_York"},
    {"name": "Portland", "admin1": "Oregon", "country_code": "US", "country": "United States",
     "latitude": 45.52, "longitude": -122.68, "timezone": "America/Los_Angeles"},
]}
FORECAST = {
    "timezone": "America/Los_Angeles",
    "current": {"temperature_2m": 51.4, "relative_humidity_2m": 88, "apparent_temperature": 48.9,
                "weather_code": 61, "wind_speed_10m": 7.8, "is_day": 1},
    "daily": {"time": ["2026-11-01", "2026-11-02", "2026-11-03"], "weather_code": [61, 3, 0],
              "temperature_2m_max": [54.1, 56, 58], "temperature_2m_min": [45, 44.2, 41],
              "precipitation_probability_max": [80, 20, 0],
              "sunrise": ["2026-11-01T06:58"] * 3, "sunset": ["2026-11-01T16:52"] * 3},
}


# --------------------------------------------------------------------------- weather
async def test_weather_geocode_qualifier(core, http):
    http.add("geocoding-api", PORTLANDS)
    http.add("api.open-meteo.com/v1/forecast", FORECAST)
    r = await call(core, "weather", location="Portland, OR", days=3)
    t = text_of(r)
    assert not r.is_error, t
    assert "Portland, Oregon, US: 51°F, light rain" in t and "Tomorrow: overcast" in t and "80% precip" in t
    fc = [p for u, p in http.calls if "forecast" in u][0]
    assert fc["latitude"] == "45.52" and fc["temperature_unit"] == "fahrenheit" and fc["forecast_days"] == "3"
    kind, card = core.hub.cards[0]
    assert kind == "weather" and card["units"] == "imperial" and len(card["days"]) == 3
    assert card["now"]["desc"] == "light rain" and card["days"][0]["hi"] == 54.1


async def test_weather_metric_and_default_location(core, http):
    core.settings.update({"general": {"location": "Portland, Maine", "units": "metric"}})
    http.add("geocoding-api", PORTLANDS)
    http.add("forecast", FORECAST)
    r = await call(core, "weather")
    assert "Portland, Maine" in text_of(r) and "°C" in text_of(r)
    fc = [p for u, p in http.calls if "forecast" in u][0]
    assert "temperature_unit" not in fc and fc["latitude"] == "43.66"


async def test_weather_ip_fallback_and_errors(core, http):
    http.add("ip-api.com", {"status": "success", "city": "Austin", "regionName": "Texas", "countryCode": "US",
                            "lat": 30.27, "lon": -97.74, "timezone": "America/Chicago"})
    http.add("forecast", FORECAST)
    r = await call(core, "weather")
    assert "approx. from IP" in text_of(r)
    http.add("geocoding-api", {"results": []})
    r = await call(core, "weather", location="Nowhereville Zzz")
    assert r.is_error and "couldn't find" in text_of(r)
    http.add("geocoding-api", asyncio.TimeoutError())
    r = await call(core, "weather", location="Paris")
    assert r.is_error and "timed out" in text_of(r)


# --------------------------------------------------------------------------- crypto
MARKETS = [{"id": "bitcoin", "symbol": "btc", "name": "Bitcoin", "current_price": 64210.5,
            "price_change_percentage_24h": 1.234, "price_change_24h": 780.1, "market_cap": 1.27e12,
            "high_24h": 64500, "low_24h": 63000, "sparkline_in_7d": {"price": list(range(168))}},
           {"id": "pepe-real", "symbol": "pepe", "name": "Pepe", "current_price": 0.00001234,
            "price_change_percentage_24h": -3.2, "price_change_24h": None, "market_cap": 5e9}]


async def test_crypto_price(core, http, monkeypatch):
    monkeypatch.setattr(finance, "KNOWN_COINS", {"btc": "bitcoin"})
    finance._id_cache.clear()
    http.add("/search", {"coins": [
        {"id": "pepe-fake", "symbol": "PEPE", "name": "Fake Pepe", "market_cap_rank": 900},
        {"id": "pepe-real", "symbol": "PEPE", "name": "Pepe", "market_cap_rank": 30},
        {"id": "pepecoin", "symbol": "PEPECOIN", "name": "Pepecoin", "market_cap_rank": 5}]})
    http.add("/coins/markets", MARKETS)
    r = await call(core, "crypto_price", symbols=["BTC", "pepe"])
    t = text_of(r)
    assert "Bitcoin (BTC): $64,210.50, +1.23% 24h" in t and "Pepe (PEPE): $0.00001234" in t
    mk = [p for u, p in http.calls if "markets" in u][0]
    assert mk["ids"] == "bitcoin,pepe-real" and mk["vs_currency"] == "usd"
    cards = [d for k, d in core.hub.cards if k == "price"]
    assert len(cards) == 2 and cards[0]["asset"] == "crypto" and len(cards[0]["spark"]) == 56
    assert cards[1]["change_abs"] is not None  # derived from pct


async def test_crypto_fallback_simple_and_unknown(core, http):
    finance._id_cache.clear()
    http.add("/coins/markets", (429, {"status": "rate limited"}))
    http.add("/simple/price", {"ethereum": {"eur": 2500.0, "eur_24h_change": -0.5}})
    http.add("/search", {"coins": []})
    r = await call(core, "crypto_price", symbols=["eth", "zzzznotacoin"], vs_currency="EUR")
    t = text_of(r)
    assert "2,500.00" in t and "€" in t and "Not found: zzzznotacoin" in t


# --------------------------------------------------------------------------- stocks
async def test_stock_quote(core, monkeypatch):
    def fake(sym, period):
        if sym.upper() == "BAD":
            return {"symbol": "BAD", "error": "no data (unknown ticker?)"}
        return {"symbol": sym.upper(), "name": "Apple Inc.", "price": 230.5, "prev_close": 228.0, "change_abs": 2.5,
                "change_pct": 1.0965, "currency": "USD", "day_low": 227.1, "day_high": 231.0, "market_cap": 3.5e12,
                "spark": [1.0, 2.0]}
    monkeypatch.setattr(finance, "_stock_sync", fake)
    r = await call(core, "stock_quote", symbols=["aapl", "BAD"])
    t = text_of(r)
    assert not r.is_error and "Apple Inc. (AAPL): $230.50, +2.50 (+1.10%)" in t and "mcap 3.50T" in t
    assert "BAD: no data" in t
    assert core.hub.cards[0][1]["asset"] == "stock"
    r = await call(core, "stock_quote", symbols=["BAD"])
    assert r.is_error


# --------------------------------------------------------------------------- currency
async def test_currency_convert(core, http):
    http.add("frankfurter.app", {"amount": 1.0, "base": "USD", "date": "2026-10-30", "rates": {"EUR": 0.92}})
    r = await call(core, "currency_convert", amount=100, from_currency="usd", to_currency="eur")
    assert text_of(r).startswith("100.00 USD = 92.00 EUR") and "ECB" in text_of(r)
    assert core.hub.cards[-1][0] == "text"


async def test_currency_fallbacks(core, http):
    http.add("frankfurter.app", (404, {"message": "not found"}))
    http.add("open.er-api.com", {"result": "success", "rates": {"VND": 25400.0}, "time_last_update_utc": "Sat, 31 Oct 2026"})
    r = await call(core, "currency_convert", amount=10, from_currency="USD", to_currency="VND")
    assert "254,000.00 VND" in text_of(r) and "open.er-api" in text_of(r)
    http.add("open.er-api.com", (404, {"result": "error", "error-type": "unsupported-code"}))
    http.add("simple/price", {"bitcoin": {"usd": 50000.0}})
    r = await call(core, "currency_convert", amount=0.5, from_currency="BTC", to_currency="USD")
    assert "25,000.00 USD" in text_of(r) and "CoinGecko" in text_of(r)
    r = await call(core, "currency_convert", amount="abc", from_currency="USD", to_currency="EUR")
    assert r.is_error


# --------------------------------------------------------------------------- wiki
async def test_wikipedia_direct_and_search(core, http):
    http.add("page/summary/Alan_Turing", {"type": "standard", "title": "Alan Turing", "description": "English mathematician",
                                          "extract": "Alan Turing was a mathematician. He was a pioneer. He died in 1954. Extra.",
                                          "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Alan_Turing"}}})
    http.add("page/summary/Mercury", {"type": "disambiguation", "title": "Mercury", "extract": "Mercury may refer to:"})
    http.add("page/summary/Mercury_%28planet%29", {"type": "standard", "title": "Mercury (planet)",
                                               "extract": "Mercury is the first planet. It is small."})
    http.add("w/api.php", {"query": {"search": [{"title": "Mercury (planet)"}]}})
    r = await call(core, "wikipedia", query="Alan Turing", sentences=2)
    assert text_of(r).startswith("Alan Turing (English mathematician): Alan Turing was a mathematician. He was a pioneer.\n")
    assert "1954" not in text_of(r)
    r = await call(core, "wikipedia", query="Mercury")
    assert "first planet" in text_of(r)
    http.add("page/summary/", (404, {"type": "not_found"}))
    http.add("w/api.php", {"query": {"search": []}})
    r = await call(core, "wikipedia", query="qwxzv")
    assert r.is_error


async def test_define_word(core, http):
    http.add("dictionaryapi.dev", [{"word": "serendipity", "phonetic": "/ˌsɛɹ.ənˈdɪp.ɪ.ti/", "meanings": [
        {"partOfSpeech": "noun", "definitions": [{"definition": "A combination of events not planned.",
                                                  "example": "a happy serendipity", "synonyms": ["luck"]}],
         "synonyms": ["chance"]}]}])
    r = await call(core, "define_word", word="serendipity")
    t = text_of(r)
    assert "noun: 1. A combination" in t and "luck, chance" in t and "/ˌsɛɹ" in t
    http.add("dictionaryapi.dev", (404, {"title": "No Definitions Found"}))
    http.add("wiktionary.org", {"en": [{"partOfSpeech": "Verb", "definitions": [{"definition": "To <b>yeet</b> something."}]}]})
    r = await call(core, "define_word", word="yeet")
    assert "verb: 1. To yeet something." in text_of(r)


# --------------------------------------------------------------------------- images
async def test_image_search_fallback_to_wikimedia(core, http, monkeypatch):
    def boom(*a):
        raise RuntimeError("ratelimit")
    monkeypatch.setattr(images, "_ddg_sync", boom)
    http.add("commons.wikimedia.org", {"query": {"pages": {
        "1": {"index": 2, "title": "File:Snow leopard 2.jpg", "imageinfo": [{"url": "https://u/2.jpg", "thumburl": "https://t/2.jpg",
                                                                             "width": 800, "height": 600, "mime": "image/jpeg"}]},
        "2": {"index": 1, "title": "File:Snow leopard 1.png", "imageinfo": [{"url": "https://u/1.png", "mime": "image/png"}]},
        "3": {"index": 3, "title": "File:Doc.pdf", "imageinfo": [{"url": "https://u/3.pdf", "mime": "application/pdf"}]}}}})
    r = await call(core, "image_search", query="snow leopard", count=3)
    t = text_of(r)
    assert "via Wikimedia Commons" in t and t.index("Snow leopard 1") < t.index("Snow leopard 2") and "pdf" not in t
    kind, card = core.hub.cards[0]
    assert kind == "images" and len(card["images"]) == 2 and card["images"][1]["thumb"] == "https://t/2.jpg"


async def test_image_search_ddg_and_safe(core, monkeypatch):
    seen = {}

    def fake(q, n, safe):
        seen["safe"] = safe
        return [images._img("https://x/a.jpg", "https://x/a_t.jpg", "A", "x.com", 10, 10)]
    monkeypatch.setattr(images, "_ddg_sync", fake)
    core.settings.update({"tools": {"safe_search": False}})
    r = await call(core, "image_search", query="cats")
    assert "via DuckDuckGo" in text_of(r) and seen["safe"] is False


async def test_show_image_with_vr(core, tmp_path):
    class VR:
        connected = True
        shown = []

        async def show_image(self, url, caption=""):
            self.shown.append((url, caption))
    vr = VR()
    core.services["vr"] = vr
    r = await call(core, "show_image", url="https://x/a.jpg", caption="A cat")
    assert text_of(r) == "Image shown on screen and in VR." and vr.shown == [("https://x/a.jpg", "A cat")]
    r = await call(core, "show_image", url="C:/definitely/missing.png")
    assert r.is_error
