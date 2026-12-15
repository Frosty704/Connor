"""Live smoke tests against the real APIs. Run with:  $env:CONNOR_LIVE=1; pytest tests/info -m live -s"""
import pytest

from .conftest import call, text_of

pytestmark = [pytest.mark.asyncio, pytest.mark.live]


async def _run(core, name, **args):
    r = await call(core, name, **args)
    print(f"\n[{name}] error={r.is_error}\n{text_of(r)}".encode("ascii", "replace").decode())
    assert not r.is_error, text_of(r)
    return r


async def test_live_crypto(live_core):
    await _run(live_core, "crypto_price", symbols=["BTC", "eth"])


async def test_live_stock(live_core):
    await _run(live_core, "stock_quote", symbols=["AAPL"])


async def test_live_weather(live_core):
    await _run(live_core, "weather", location="Seattle, WA", days=2)


async def test_live_fx(live_core):
    await _run(live_core, "currency_convert", amount=100, from_currency="USD", to_currency="EUR")


async def test_live_wiki(live_core):
    await _run(live_core, "wikipedia", query="Alan Turing", sentences=2)
    r = await _run(live_core, "wikipedia", query="Mercury", sentences=1)   # disambiguation -> search
    assert "may refer to" not in text_of(r)
    await _run(live_core, "define_word", word="serendipity")
    await _run(live_core, "define_word", word="yeet")


async def test_live_images(live_core):
    await _run(live_core, "image_search", query="snow leopard", count=4)
    live_core.settings.update({"tools": {"image_provider": "wikimedia"}})
    r = await _run(live_core, "image_search", query="snow leopard", count=4)
    assert "Wikimedia Commons" in text_of(r)


async def test_live_world_time(live_core):
    await _run(live_core, "world_time", places=["Tokyo", "Reykjavik", "Austin, TX"])
