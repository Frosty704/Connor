import pytest

from connor.modules import import_tools
from connor.tools import failed, load_all, registry

from .conftest import call, text_of

pytestmark = pytest.mark.asyncio

INFO_TOOLS = {
    "image_search", "show_image", "crypto_price", "stock_quote", "currency_convert", "weather", "calculate",
    "convert_units", "world_time", "date_math", "wikipedia", "define_word", "read_qr", "make_qr", "read_text",
    "look_at_capture", "list_captures", "show_text", "show_translation", "show_fact_check", "show_sources",
    "show_list", "remember", "recall", "forget", "add_note", "list_notes", "delete_note", "add_todo", "list_todos",
    "complete_todo", "set_timer", "set_alarm", "set_reminder", "list_timers", "cancel_timer", "system_status",
    "identify_song", "start_stopwatch", "pause_stopwatch", "resume_stopwatch", "lap_stopwatch", "reset_stopwatch",
    "read_stopwatch",
}
TYPES = {"object", "string", "integer", "number", "boolean", "array"}


def _check_schema(s, where):
    assert isinstance(s, dict), where
    t = s.get("type")
    assert t in TYPES, f"{where}: bad type {t}"
    if t == "object":
        props = s.get("properties", {})
        assert isinstance(props, dict), where
        for k, v in props.items():
            _check_schema(v, f"{where}.{k}")
        req = s.get("required", [])
        assert isinstance(req, list) and all(r in props for r in req), f"{where}: required {req}"
    if t == "array":
        _check_schema(s["items"], f"{where}[]")
    if "enum" in s:
        assert isinstance(s["enum"], list) and s["enum"]


async def test_registry():
    load_all()
    import_tools()
    info_mods = {k: v for k, v in failed.items() if ".info." in k}
    assert not info_mods, info_mods
    missing = INFO_TOOLS - set(registry.tools)
    assert not missing
    for name in INFO_TOOLS:
        spec = registry.tools[name]
        p = spec.params
        assert p["type"] == "object" and "properties" in p and isinstance(p.get("required"), list), name
        _check_schema(p, name)
        assert len(spec.description) > 40, name
        sch = spec.anthropic_schema()
        assert sch["name"] == name and sch["input_schema"] is p
    assert registry.tools["look_at_capture"].smart


async def test_system_status(core):
    r = await call(core, "system_status")
    t = text_of(r)
    assert not r.is_error, t
    assert t.startswith("CPU ") and "RAM" in t and "Top CPU:" in t
    kind, card = core.hub.cards[0]
    assert kind == "system" and 0 <= card["cpu_pct"] <= 100 and card["ram_total_gb"] > 0
    assert card["top_ram"] and card["disks"]
    if card["gpu"]:
        assert {"name", "util", "temp", "vram_used", "vram_total"} <= set(card["gpu"])
