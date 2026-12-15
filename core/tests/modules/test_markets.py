"""Markets module: spec, tools tagging, price pop-up, prompt, status (tools: tests/info/test_info_web.py)."""
from __future__ import annotations

from connor.modules import discover, import_tools, register_cards
from connor.tools import registry
from connor.vr import popup


def test_spec_and_tools():
    m = discover()["markets"]
    assert m.default_enabled and m.settings_model is None
    import_tools("markets")
    for name in ("crypto_price", "stock_quote", "currency_convert"):
        spec = registry.tools[name]
        assert spec.module == "markets" and spec.eager


def test_price_popup_registered_by_module():
    assert not popup.eligible("price", {"symbol": "BTC"})          # core doesn't know "price"
    unreg = register_cards("markets")
    try:
        assert popup.eligible("price", {"symbol": "BTC"})
        img = popup.render_card("price", {"symbol": "BTC", "name": "Bitcoin", "price": 64210.5, "currency": "USD",
                                          "change_pct": 1.2, "change_abs": 760, "spark": [1, 3, 2, 5, 4]})
        assert img.width == popup.WIDTH and 100 < img.height < 600
    finally:
        for u in unreg:
            u()


async def test_running_module_prompt_and_status(mini_core, manager_factory):
    mm = manager_factory(mini_core, discover()["markets"])
    await mm.start()
    assert mm.is_running("markets")
    assert "currency_convert" in mm.prompt_fragments()[0]
    assert mm.status_of("markets")["led"] in ("on", "warn")
    names = [t.name for t in registry.available(mini_core)]
    assert "crypto_price" in names
    await mm.disable("markets")
    assert "crypto_price" not in [t.name for t in registry.available(mini_core)]
