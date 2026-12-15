"""Module manager: discovery, runtime enable/disable, registries, failure isolation, requirements."""
from __future__ import annotations

import asyncio

from pydantic import BaseModel

from connor import cards
from connor.agent import history
from connor.agent.prompts import build_system
from connor.modules import Module, Requires, Status, discover, discovery_errors
from connor.modules.base import CardKind
from connor.tools.base import ToolResult, registry, tool
from connor.vr import popup
from connor.voice import vocab


# --------------------------------------------------------------------------- test modules
class GreeterSettings(BaseModel):
    greeting: str = "Hello"
    times: int = 1


class FakeService:
    name = "greeter"

    def __init__(self):
        self.started = self.stopped = False

    async def start(self):
        self.started = True

    async def stop(self):
        self.stopped = True


class Greeter(Module):
    id = "greeter"
    name = "Greeter"
    description = "Says hello."
    default_enabled = True
    settings_model = GreeterSettings
    cards = [CardKind("greeting", "hello", popup=lambda c, d, im: (c.text(d.get("who", "?")), "Greeting")[1],
                      conversation=lambda d: f"greet:{d['who']}" if d.get("who") else None)]

    def __init__(self):
        self.svc = None
        self.events: list = []
        self.settings_seen: list = []

    async def start(self, ctx):
        self.svc = await ctx.add_service(FakeService())

        @ctx.command("greeter.hello")
        def _hello(data, client):
            return {"text": f"{ctx.settings.greeting} {data.get('who', '')}".strip()}

        ctx.on_event(lambda t, d: self.events.append(t))
        # a service registering directly on the hub is tracked too
        ctx.hub.command("greeter.raw")(lambda data, client: {"ok": True})

    def prompt(self, ctx):
        return f"- Greetings: say {ctx.settings.greeting}."

    def vocab_words(self, ctx):
        return ["Zebadee"]

    def vocab_bias(self, ctx):
        return ["Quillfeather"]

    def on_settings(self, ctx, new, old):
        self.settings_seen.append((old.greeting, new.greeting))


@tool(name="greeter_wave", description="Wave hello.", module="greeter")
async def greeter_wave(ctx) -> ToolResult:
    return ToolResult.text(f"waved ({ctx.module_settings.greeting})")


class Broken(Module):
    id = "broken"
    name = "Broken"
    default_enabled = True

    async def start(self, ctx):
        @ctx.command("broken.cmd")
        def _c(data, client):
            return {}
        ctx.on_event(lambda t, d: None)
        raise RuntimeError("boom")


class NeedsPkg(Module):
    id = "needspkg"
    name = "Needs a package"
    default_enabled = True
    requires = Requires(python=["surely_not_installed_pkg_xyz"])


class NeedsKey(Module):
    id = "needskey"
    name = "Needs a key"
    default_enabled = True
    requires = Requires(secrets=["test_module_key"])
    started = 0

    async def start(self, ctx):
        type(self).started += 1


class BadStatus(Module):
    id = "badstatus"
    name = "Bad status"
    default_enabled = True

    def status(self, ctx):
        raise ValueError("nope")


# --------------------------------------------------------------------------- tests
def test_discovery_finds_installed_modules():
    mods = discover(refresh=True)
    assert not discovery_errors, discovery_errors
    for mid, m in mods.items():
        assert m.id == mid and m.name and isinstance(m, Module)


async def test_enable_disable_at_runtime(mini_core, manager_factory):
    g = Greeter()
    mm = manager_factory(mini_core, g)
    hub = mini_core.hub
    assert mini_core.settings.s.modules.section("greeter").greeting == "Hello"   # defaults filled in
    await mm.start()
    assert mm.is_running("greeter") and g.svc.started
    assert mini_core.services["greeter"] is g.svc
    assert hub.handlers["greeter.hello"]({"who": "Bob"}, None) == {"text": "Hello Bob"}
    assert "greeter.raw" in hub.handlers
    await hub.emit("ping.test", {})
    assert "ping.test" in g.events

    info = await mm.disable("greeter")
    assert info["enabled"] is False and info["running"] is False and info["status"]["led"] == "off"
    assert g.svc.stopped and "greeter" not in mini_core.services
    assert "greeter.hello" not in hub.handlers and "greeter.raw" not in hub.handlers
    n = len(g.events)
    await hub.emit("ping.test", {})
    assert len(g.events) == n                      # listener removed
    assert mini_core.settings.s.modules.enabled["greeter"] is False

    info = await mm.enable("greeter")
    assert info["running"] and info["status"]["led"] == "on"
    assert "greeter.hello" in hub.handlers


async def test_tools_only_available_while_running(mini_core, manager_factory):
    mm = manager_factory(mini_core, Greeter())
    await mm.start()
    assert "greeter_wave" in [t.name for t in registry.available(mini_core)]
    res = await registry.call(mini_core, "greeter_wave", {})
    assert not res.is_error and "Hello" in res.blocks[0]["text"]
    assert mm.info("greeter")["tools"] == ["greeter_wave"]
    await mm.disable("greeter")
    assert "greeter_wave" not in [t.name for t in registry.available(mini_core)]
    res = await registry.call(mini_core, "greeter_wave", {})
    assert res.is_error and "turned off" in res.blocks[0]["text"]


async def test_prompt_fragments_and_vocab(mini_core, manager_factory):
    mm = manager_factory(mini_core, Greeter())
    await mm.start()
    frags = mm.prompt_fragments()
    assert frags == ["- Greetings: say Hello."]
    static = build_system(mini_core.settings.s, None, "", frags)[0]["text"]
    assert "- Greetings: say Hello.\n- Prefer one good tool call" in static
    assert mm.vocab_words() == ["Zebadee"] and mm.vocab_bias() == ["Quillfeather"]
    words = vocab.collect_words(mini_core.settings.s, music=mm.vocab_bias(), names=mm.vocab_words())
    assert "Zebadee" in words and "Quillfeather" in words
    await mm.disable("greeter")
    assert mm.prompt_fragments() == [] and mm.vocab_words() == []
    static = build_system(mini_core.settings.s, None, "", mm.prompt_fragments())[0]["text"]
    assert "Greetings" not in static


async def test_card_kinds_popups_and_history_routing(mini_core, manager_factory):
    mm = manager_factory(mini_core, Greeter())
    assert not popup.eligible("greeting", {"who": "alice"})
    await mm.start()
    assert cards.get("greeting").owner == "greeter"
    assert popup.eligible("greeting", {"who": "alice"})
    img = popup.render_card("greeting", {"who": "alice"})
    assert img.width == popup.WIDTH and img.height > 40
    assert history.card_conversation("greeting", {"who": "alice"}) == "greet:alice"
    assert history.card_conversation("greeting", {}) == "general"
    await mm.disable("greeter")
    assert cards.get("greeting") is None and not popup.eligible("greeting", {"who": "alice"})


async def test_module_settings_validation_and_hook(mini_core, manager_factory):
    g = Greeter()
    mm = manager_factory(mini_core, g)
    await mm.start()
    ctx = mm.context("greeter")
    new = await ctx.update_settings({"greeting": "Howdy"})
    assert new.greeting == "Howdy" and g.settings_seen == [("Hello", "Howdy")]
    import pytest
    with pytest.raises(Exception):
        mini_core.settings.update({"modules": {"greeter": {"times": "many"}}})
    assert mini_core.settings.s.modules.section("greeter").times == 1


async def test_enabled_map_change_reconciles(mini_core, manager_factory):
    mm = manager_factory(mini_core, Greeter())
    await mm.start()
    mini_core.settings.update({"modules": {"enabled": {"greeter": False}}})
    for _ in range(50):
        await asyncio.sleep(0.01)
        if not mm.is_running("greeter"):
            break
    assert not mm.is_running("greeter")


async def test_failure_isolation(mini_core, manager_factory):
    g = Greeter()
    mm = manager_factory(mini_core, Broken(), g, BadStatus())
    await mm.start()                                   # never raises
    assert not mm.is_running("broken") and mm.is_running("greeter")
    st = mm.status_of("broken")
    assert st["led"] == "err" and "boom" in st["detail"]
    assert "broken.cmd" not in mini_core.hub.handlers   # partial registrations undone
    assert mm.is_running("badstatus") and mm.status_of("badstatus")["led"] == "err"
    listed = {m["id"]: m for m in mm.list()}
    assert listed["broken"]["error"].startswith("RuntimeError")


async def test_missing_requirements(mini_core, manager_factory, monkeypatch):
    monkeypatch.delenv("CONNOR_TEST_MODULE_KEY", raising=False)
    from connor import secrets
    monkeypatch.setattr(secrets.keyring, "get_password", lambda *a: None)
    NeedsKey.started = 0
    mm = manager_factory(mini_core, NeedsPkg(), NeedsKey())
    await mm.start()
    assert not mm.is_running("needspkg")
    info = mm.info("needspkg")
    assert info["available"] is False and "surely_not_installed_pkg_xyz" in info["missing"][0]
    assert info["status"]["led"] == "err"
    assert not mm.is_running("needskey") and NeedsKey.started == 0
    # the key gets added -> the module starts by itself
    monkeypatch.setenv("CONNOR_TEST_MODULE_KEY", "abc")
    await mm.on_secrets_changed("test_module_key")
    assert mm.is_running("needskey") and NeedsKey.started == 1


async def test_hub_commands(mini_core, manager_factory):
    mm = manager_factory(mini_core, Greeter())
    await mm.start()
    h = mini_core.hub.handlers
    lst = h["modules.list"]({}, None)["modules"]
    g = next(m for m in lst if m["id"] == "greeter")
    assert g["settings_schema"]["properties"]["greeting"]["default"] == "Hello"
    events = []
    mini_core.hub.on_event(lambda t, d: events.append(t))
    r = await h["modules.disable"]({"id": "greeter"}, None)
    assert r["running"] is False
    assert "modules.changed" in events and "settings" in events
    r = await h["modules.enable"]({"id": "greeter"}, None)
    assert r["running"] is True
    assert h["modules.status"]({"id": "greeter"}, None)["status"]["led"] == "on"
    r = await h["modules.restart"]({"id": "greeter"}, None)
    assert r["running"] is True


def test_status_coerce():
    assert Status.coerce({"led": "warn", "text": "x"}).to_dict() == {"led": "warn", "text": "x", "detail": ""}
    assert Status.coerce(("bogus", "y")).to_dict()["led"] == "off"
    assert Status.coerce(None).to_dict()["led"] == "on"
