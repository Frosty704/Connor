"""Persona and cards: a friend can get a picture of a recent card, under the same rules as any
other reply. Fake bridge only: nothing touches Discord."""
import json

import pytest

from connor.agent import history
from connor.agent.service import SCHEMA
from connor.card_images import CardImageError
from connor.db import db
from connor.modules.discord.persona import generate
from connor.modules.discord.persona.service import CARD_MARKER
from persona_helpers import FakeBridge, FakeLLM, make_service, reply_json

WEATHER = {"location": "Springfield", "now": {"temp": 20}}


class ImageBridge(FakeBridge):
    def __init__(self):
        super().__init__()
        self.images = []
        self.fail_image = False

    async def send_image(self, friend, path, caption=""):
        if self.fail_image:
            return False
        self.images.append((friend, path, caption))
        return True


class FakeCards:
    """The core's card_images service as the persona sees it."""

    def __init__(self, tmp, cards=()):
        self.tmp, self.cards, self.drawn = tmp, list(cards), []
        self.broken = False

    async def recent(self, limit=40, shareable_only=False, max_age_s=None):
        return [c for c in self.cards if c.get("share") or not shareable_only]

    async def image_for(self, ref="latest", shareable_only=False, copy=False):
        if self.broken:
            raise CardImageError("The Connor window isn't running, so I can't draw the card.")
        c = next((c for c in self.cards if c["ref"] == str(ref) and (c.get("share") or not shareable_only)), None)
        if c is None:
            raise CardImageError("I couldn't find that card.")
        p = self.tmp / f"{ref}.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.drawn.append(ref)
        return c, p


def weather_card(ref="7"):
    return {"ref": ref, "kind": "weather", "label": "weather", "brief": "Springfield", "data": WEATHER, "share": True}


def private_card(ref="8"):
    return {"ref": ref, "kind": "system", "label": "system", "brief": "", "data": {}, "share": False}


def card_json(card, messages=None, **kw):
    return json.dumps({"messages": messages or [], "card": card, "confidence": 0.9, "escalate": False,
                       "reason": "asked", **kw})


async def setup(core, tmp_path, cards=(weather_card(),), responder=None):
    b = ImageBridge()
    svc = await make_service(core, bridge=b, llm=FakeLLM(responder or (lambda kw: reply_json(["ok"]))))
    fc = FakeCards(tmp_path, cards)
    core.services["card_images"] = fc
    return svc, b, fc


async def sendable(svc, friend="lulu"):
    return svc.find_friend(friend)


# --------------------------------------------------------------------------- the prompt
async def test_the_model_only_sees_shareable_cards(core, tmp_path):
    seen = {}

    def responder(kw):
        seen["system"] = kw["system"][1]["text"]
        return reply_json(["ok"])
    svc, b, fc = await setup(core, tmp_path, (weather_card(), private_card()), responder)
    await svc.generate(svc.find_friend("tomfox"), [], {"text": "hi"})
    assert "7: weather: Springfield" in seen["system"] and "8: system" not in seen["system"]
    assert fc.drawn == []                                # listing draws nothing


async def test_no_cards_no_section_in_the_prompt(core, tmp_path):
    seen = {}

    def responder(kw):
        seen["system"] = kw["system"][1]["text"]
        return reply_json(["ok"])
    svc, b, fc = await setup(core, tmp_path, (), responder)
    await svc.generate(svc.find_friend("tomfox"), [], {"text": "hi"})
    assert "Recent Connor cards" not in seen["system"]


def test_reply_json_carries_the_card_id():
    assert generate.normalize({"messages": [], "card": "12"}).card == "12"
    assert generate.normalize({"messages": [], "card": 12}).card == "12"
    assert generate.normalize({"messages": [], "card": True}).card == ""
    assert generate.normalize({"messages": []}).card == ""


# --------------------------------------------------------------------------- replies
async def test_a_card_reply_becomes_a_marker_that_names_it(core, tmp_path):
    svc, b, fc = await setup(core, tmp_path, responder=lambda kw: card_json("7", ["here"]))
    r = await svc.generate(svc.find_friend("tomfox"), [], {"text": "whats the weather"})
    assert r.messages == ["here", "[CARD: 7 | weather: Springfield]"]
    assert CARD_MARKER.match(r.messages[1]).group(1) == "7"
    assert fc.drawn == [] and b.images == []             # nothing is drawn until it is sent


async def test_a_card_that_was_not_offered_is_dropped(core, tmp_path):
    svc, b, fc = await setup(core, tmp_path, (weather_card(), private_card()),
                             responder=lambda kw: card_json("8", ["here"]))
    r = await svc.generate(svc.find_friend("tomfox"), [], {"text": "hi"})
    assert r.messages == ["here"] and any("card not offered" in g for g in r.guards)


async def test_a_card_alone_is_a_full_reply_for_an_auto_friend(core, tmp_path):
    svc, b, fc = await setup(core, tmp_path, responder=lambda kw: card_json("7"))
    r = await svc.generate(svc.find_friend("tomfox"), [], {"text": "hi"})
    assert r.messages == ["[CARD: 7 | weather: Springfield]"]
    assert len(svc.llm_client.messages.calls) == 1       # no "you must write a reply" retry


# --------------------------------------------------------------------------- sending
async def test_send_all_sends_the_card_through_the_bridge(core, tmp_path):
    svc, b, fc = await setup(core, tmp_path)
    n = await svc._send_all("tomfox", ["here", "[CARD: 7 | weather: Springfield]"])
    assert n == 2 and b.sent == [("tomfox", "here")] and fc.drawn == ["7"]
    assert len(b.images) == 1 and b.images[0][0] == "tomfox" and b.images[0][1].endswith("7.png")


async def test_a_marker_for_a_private_card_is_never_sent(core, tmp_path):
    """Reply text is model output, and a friend's message can steer it."""
    svc, b, fc = await setup(core, tmp_path, (weather_card(), private_card()))
    assert await svc._send_all("tomfox", ["[CARD: 8 | system]"]) == 0
    assert b.images == [] and fc.drawn == []


async def test_ui_down_stops_the_send_without_hanging(core, tmp_path):
    svc, b, fc = await setup(core, tmp_path)
    fc.broken = True
    assert await svc._send_all("tomfox", ["[CARD: 7]"]) == 0 and b.images == []


async def test_no_card_service_is_a_failed_send(core, tmp_path):
    svc, b, fc = await setup(core, tmp_path)
    del core.services["card_images"]
    assert await svc._send_all("tomfox", ["[CARD: 7]"]) == 0


async def test_auto_friend_gets_the_card_automatically(core, tmp_path):
    svc, b, fc = await setup(core, tmp_path, responder=lambda kw: card_json("7", ["here"]))
    f = svc.find_friend("tomfox")
    await svc._handle(f, {"text": "whats the weather", "ts": 1_800_000_000.0, "id": "m1"})
    assert b.sent == [("tomfox", "here")] and len(b.images) == 1
    assert core.cards("discord_draft") == []


async def test_a_draft_you_ask_for_is_drawn_only_when_approved(core, tmp_path):
    """The manual "draft a reply" flow (agent tool discord_draft_reply): never sent, nothing drawn until approved."""
    svc, b, fc = await setup(core, tmp_path, responder=lambda kw: card_json("7", ["here"]))
    await svc.draft_for("lulu", "tell them the weather")
    drafts = core.cards("discord_draft")
    assert len(drafts) == 1 and drafts[0]["messages"] == ["here", "[CARD: 7 | weather: Springfield]"]
    assert b.sent == [] and b.images == [] and fc.drawn == []
    await svc.approve(drafts[0]["draft_id"])
    assert b.sent == [("lulu", "here")] and len(b.images) == 1 and fc.drawn == ["7"]


async def test_a_failed_picture_keeps_the_rest_of_the_draft(core, tmp_path):
    svc, b, fc = await setup(core, tmp_path, responder=lambda kw: card_json("7", ["here"]))
    await svc.draft_for("lulu", "tell them the weather")
    draft = core.cards("discord_draft")[0]["draft_id"]
    b.fail_image = True
    with pytest.raises(RuntimeError):
        await svc.approve(draft)
    d = await svc._get_draft(draft)
    assert d["status"] == "pending" and d["messages"] == ["[CARD: 7 | weather: Springfield]"]


async def test_nothing_is_sent_while_paused(core, tmp_path):
    svc, b, fc = await setup(core, tmp_path, responder=lambda kw: card_json("7", ["here"]))
    await svc.pause(10)
    r = await svc.generate(svc.find_friend("tomfox"), [], {"text": "hi"})
    ok, why = await svc.auto_allowed(svc.find_friend("tomfox"), r)
    assert not ok and "paused" in why and b.images == []


# --------------------------------------------------------------------------- the real service
async def test_with_the_real_card_service(core, tmp_path, monkeypatch):
    """Persona -> connor.card_images -> a fake UI on the hub -> the bridge."""
    import base64

    from connor import paths
    from connor.card_images import CardImages
    monkeypatch.setattr(paths, "DATA", tmp_path / "data")
    db.ensure_schema(SCHEMA)
    history.migrate()
    core.hub.on_event(history.record_event)
    b = ImageBridge()
    svc = await make_service(core, bridge=b, llm=FakeLLM(lambda kw: reply_json(["ok"])))
    images = CardImages(core, folder=tmp_path / "cards")
    await images.start()
    core.services["card_images"] = images

    class UI:
        caps = {"card_render"}
        role = "devtool"
        requests = []

        async def send(self, msg):
            if msg["type"] != "card.render":
                return
            self.requests.append(msg["data"]["kind"])
            images._cmd_result({"request_id": msg["data"]["request_id"], "ok": True, "png_b64": base64.b64encode(
                b"\x89PNG\r\n\x1a\nrest").decode()}, None)
    ui = UI()
    core.hub.clients.add(ui)
    await core.hub.card("weather", WEATHER)
    await core.hub.card("system", {"cpu_pct": 1})
    shared = await svc._shareable_cards()
    assert [c["kind"] for c in shared] == ["weather"] and ui.requests == []
    ref = shared[0]["ref"]
    assert await svc._send_all("tomfox", [f"[CARD: {ref} | weather: Springfield]"]) == 1
    assert ui.requests == ["weather"] and b.images[0][1].endswith(".png")
    private = next(c["ref"] for c in await images.recent() if c["kind"] == "system")
    assert await svc._send_all("tomfox", [f"[CARD: {private}]"]) == 0
    assert len(b.images) == 1
