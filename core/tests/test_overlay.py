"""Desktop overlay: which cards show, the queue, and silence while the owner is in VR."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from connor import cards
from connor.cards import CardKind
from connor.config import SettingsStore
from connor.hub import Hub
from connor.overlay import MIN_SHOW_S, QUEUE_MAX, CardQueue, DesktopOverlay
from connor.vr import popup


class Core:
    def __init__(self, tmp):
        self.hub = Hub()
        self.hub.bind_loop(asyncio.get_running_loop())
        self.settings = SettingsStore(tmp / "settings.json")
        self.services = {}
        self.events = []
        self.hub.on_event(lambda t, d: self.events.append((t, d)))

    def overlay_events(self):
        return [(t, d) for t, d in self.events if t.startswith("overlay.")]


async def make(tmp_path, enabled=True, **s):
    core = Core(tmp_path)
    core.settings.update({"overlay": {"enabled": enabled, **s}})
    svc = DesktopOverlay(core)
    await svc.start()
    core.services["overlay"] = svc
    return core, svc


async def enter_vr(core, **status):
    await core.hub.set_state(vr={"connected": True, **status})


WEATHER = {"location": "Springfield", "now": {"temp": 20}}


# --------------------------------------------------------------------------- the queue
def test_queue_shows_one_at_a_time_and_a_newer_card_follows():
    q = CardQueue()
    a, b = {"seconds": 8}, {"seconds": 8}
    assert q.push(a, 0.0) is a and q.current is a and q.until == 8.0
    assert q.push(b, 1.0) is None and q.waiting == [b]
    assert q.until == MIN_SHOW_S                     # someone waits: it stays only the short time
    assert q.advance(3.0) is b and q.current is b and q.until == 11.0
    assert q.advance(11.0) is None and q.current is None


def test_queue_never_shortens_a_card_below_now_or_lengthens_it():
    q = CardQueue()
    q.push({"seconds": 2}, 0.0)
    q.push({"seconds": 2}, 1.0)
    assert q.until == 2.0                            # already shorter than the minimum
    q2 = CardQueue()
    q2.push({"seconds": 8}, 0.0)
    q2.push({"seconds": 8}, 5.0)
    assert q2.until == 5.0                           # past the minimum: the next one goes now


def test_a_backlog_keeps_moving_until_the_last_card_gets_its_full_time():
    q = CardQueue(max_waiting=3, min_show_s=3.0)
    a, b, c, d = ({"seconds": 8.0, "n": i} for i in range(4))
    assert q.push(a, 0.0) is a
    for card in (b, c, d):
        q.push(card, 1.0)
    assert q.until == 3.0
    assert q.advance(3.0) is b and q.until == 6.0       # others still wait: the short time
    assert q.advance(6.0) is c and q.until == 9.0
    assert q.advance(9.0) is d and q.until == 17.0      # the last one stays as long as usual


def test_queue_is_capped_and_drops_the_oldest_waiting_card():
    q = CardQueue()
    q.push({"seconds": 8, "n": 0}, 0.0)
    for n in range(1, QUEUE_MAX + 3):
        q.push({"seconds": 8, "n": n}, 0.1)
    assert [i["n"] for i in q.waiting] == [3, 4, 5] and len(q.waiting) == QUEUE_MAX


def test_queue_replace_and_clear():
    q = CardQueue()
    q.push({"seconds": 8}, 0.0)
    q.push({"seconds": 8}, 0.0)
    t = {"seconds": 4}
    assert q.replace(t, 1.0) is t and q.waiting == [] and q.until == 5.0
    assert q.clear() is True and q.current is None and q.clear() is False


# --------------------------------------------------------------------------- shared rules
def test_vr_popups_and_the_overlay_share_one_rule():
    assert popup.eligible is cards.eligible and popup.seconds_for is cards.popup_seconds
    assert popup._module_kind is cards.popup_kind


@pytest.mark.parametrize("kind,data,want", [
    ("weather", WEATHER, True),
    ("text", {"body": "short"}, True),
    ("text", {"body": "x" * 500}, False),
    ("list", {"items": ["a"]}, True),
    ("list", {"items": list("abcdefgh")}, False),
    ("images", {"images": []}, False),
    ("confirm_result", {}, False),
    ("sources", {"sources": [{"url": "u"}]}, False),
    ("discord_draft", {"friend": "x"}, False),
])
async def test_cards_follow_the_vr_popup_rule(tmp_path, kind, data, want):
    core, svc = await make(tmp_path)
    await core.hub.card(kind, data)
    assert bool(core.overlay_events()) is want
    assert popup.eligible(kind, data) is want
    await svc.stop()


async def test_a_module_kind_shows_while_registered_and_uses_its_time_factor(tmp_path):
    core, svc = await make(tmp_path)
    core.settings.update({"vr": {"popup_seconds": 10}})       # the one card time: the headset's setting, used here too
    off = cards.register(CardKind("demo_kind", "demo", popup=lambda c, d, i: "t", popup_seconds_factor=1.5,
                                  popup_eligible=lambda d: bool(d.get("ok"))))
    try:
        await core.hub.card("demo_kind", {"ok": False})
        assert not core.overlay_events()
        await core.hub.card("demo_kind", {"ok": True})
        (t, d), = core.overlay_events()
        assert t == "overlay.show" and d["seconds"] == 15.0 and d["card"]["kind"] == "demo_kind"
        assert any(k["kind"] == "demo_kind" for k in cards.popup_kinds())
    finally:
        off()
        await svc.stop()


# --------------------------------------------------------------------------- settings
async def test_off_by_default_nothing_is_emitted(tmp_path):
    core = Core(tmp_path)
    assert core.settings.s.overlay.enabled is False
    svc = DesktopOverlay(core)
    await svc.start()
    await core.hub.card("weather", WEATHER)
    assert not core.overlay_events() and svc._task is None
    await svc.stop()


async def test_a_hidden_kind_never_shows(tmp_path):
    core, svc = await make(tmp_path, hidden_kinds=["weather"])
    await core.hub.card("weather", WEATHER)
    assert not core.overlay_events()
    await core.hub.card("timer", {"label": "x", "due_ts": 1})
    assert len(core.overlay_events()) == 1
    await svc.stop()


async def test_a_waiting_timer_card_learns_that_its_timer_ended(tmp_path):
    """The window draws what the core kept, so a card queued behind another would still be counting."""
    core, svc = await make(tmp_path)
    await core.hub.card("weather", WEATHER)
    await core.hub.card("timer", {"timer_id": 7, "label": "x", "due_ts": 9e9, "kind": "timer"})
    await core.hub.card("timer", {"timer_id": 8, "label": "y", "due_ts": 9e9, "kind": "timer"})
    await core.hub.emit("timer.ended", {"timer_id": 7, "status": "cancelled", "ended_ts": 5.0})
    assert svc.queue.waiting[0]["card"]["data"]["status"] == "cancelled"
    assert svc.queue.waiting[0]["card"]["data"]["ended_ts"] == 5.0
    assert "status" not in svc.queue.waiting[1]["card"]["data"]
    await svc.stop()


async def test_a_waiting_stopwatch_card_follows_its_stopwatch(tmp_path):
    core, svc = await make(tmp_path)
    await core.hub.card("weather", WEATHER)
    await core.hub.card("stopwatch", {"stopwatch_id": 3, "label": "", "status": "running", "banked_s": 0,
                                      "run_ts": 100.0, "laps": []})
    await core.hub.emit("stopwatch.update", {"stopwatch_id": 3, "label": "", "status": "paused", "banked_s": 12.0,
                                             "run_ts": None, "laps": []})
    assert svc.queue.waiting[0]["card"]["data"]["status"] == "paused"
    assert svc.queue.waiting[0]["card"]["data"]["banked_s"] == 12.0
    await svc.stop()


async def test_turning_it_off_dismisses_what_shows(tmp_path):
    core, svc = await make(tmp_path)
    await core.hub.card("weather", WEATHER)
    core.settings.update({"overlay": {"enabled": False}})
    await asyncio.sleep(0.05)
    assert core.overlay_events()[-1] == ("overlay.dismiss", {"reason": "off"})
    assert svc.queue.current is None
    await svc.stop()


# --------------------------------------------------------------------------- VR gating
async def test_nothing_is_emitted_while_in_vr(tmp_path):
    core, svc = await make(tmp_path)
    await enter_vr(core, hmd_worn=True)
    await core.hub.card("weather", WEATHER)
    assert not core.overlay_events() and svc.vr_active() and svc.queue.current is None
    await svc.stop()


async def test_the_vr_service_counts_before_its_first_status(tmp_path):
    core, svc = await make(tmp_path)
    core.services["vr"] = NS(connected=True)
    await core.hub.card("weather", WEATHER)
    assert not core.overlay_events()
    await svc.stop()


async def test_entering_vr_dismisses_and_clears_the_queue(tmp_path):
    core, svc = await make(tmp_path)
    await core.hub.card("weather", WEATHER)
    await core.hub.card("timer", {"label": "x", "due_ts": 1})
    assert svc.queue.current and svc.queue.waiting
    await enter_vr(core)
    assert core.overlay_events()[-1] == ("overlay.dismiss", {"reason": "vr"})
    assert svc.queue.current is None and not svc.queue.waiting
    n = len(core.overlay_events())
    await asyncio.sleep(0.02)
    await core.hub.card("weather", WEATHER)
    assert len(core.overlay_events()) == n
    await svc.stop()


async def test_entering_vr_with_nothing_showing_emits_nothing(tmp_path):
    core, svc = await make(tmp_path)
    await enter_vr(core)
    assert not core.overlay_events()
    await svc.stop()


async def test_cards_show_again_after_leaving_vr(tmp_path):
    core, svc = await make(tmp_path)
    await enter_vr(core)
    await core.hub.set_state(vr={"connected": False})
    await core.hub.card("weather", WEATHER)
    assert core.overlay_events()[-1][0] == "overlay.show"
    await svc.stop()


async def test_headset_off_counts_as_desktop(tmp_path):
    core, svc = await make(tmp_path)
    await enter_vr(core, hmd_worn=False)
    assert not svc.vr_active()
    await core.hub.card("weather", WEATHER)
    assert core.overlay_events()[-1][0] == "overlay.show"
    await core.hub.set_state(vr={"connected": True, "hmd_worn": True})     # puts it on
    assert core.overlay_events()[-1] == ("overlay.dismiss", {"reason": "vr"})
    await core.hub.set_state(vr={"connected": True, "hmd_worn": False})
    assert not svc.vr_active()                    # always so: desktop_when_headset_off is not a setting
    assert "desktop_when_headset_off" not in type(core.settings.s.overlay).model_fields
    await svc.stop()


async def test_a_status_without_the_worn_field_counts_as_worn(tmp_path):
    core, svc = await make(tmp_path)
    await enter_vr(core)
    assert svc.vr_active()
    await svc.stop()


# --------------------------------------------------------------------------- test button
async def test_test_card_shows_with_the_overlay_off_and_replaces_what_shows(tmp_path):
    core, svc = await make(tmp_path, enabled=False)
    assert await svc._cmd_test({}, None) == {"ok": True}
    assert await svc._cmd_test({}, None) == {"ok": True}
    shows = [d for t, d in core.overlay_events() if t == "overlay.show"]
    assert len(shows) == 2 and shows[-1]["test"] is True and shows[0]["id"] != shows[1]["id"]
    assert not svc.queue.waiting
    await svc.stop()


async def test_test_is_refused_in_vr_with_a_clear_message(tmp_path):
    core, svc = await make(tmp_path)
    await enter_vr(core)
    r = await svc._cmd_test({}, None)
    assert r["ok"] is False and "VR" in r["error"] and not core.overlay_events()
    await svc.stop()


async def test_a_test_card_survives_the_overlay_being_off(tmp_path):
    core, svc = await make(tmp_path, enabled=False)
    await svc._cmd_test({}, None)
    core.settings.update({"overlay": {"scale": 1.2}})
    await asyncio.sleep(0.03)
    assert svc.queue.current is not None
    await svc.stop()


# --------------------------------------------------------------------------- timing
async def test_a_card_is_dismissed_on_time_and_no_timer_stays(tmp_path):
    core, svc = await make(tmp_path)
    assert svc._task is None
    await svc._offer({"card": {"card_id": "a", "kind": "text", "data": {}}, "seconds": 0.04, "test": False})
    await asyncio.wait_for(svc._task, 2)
    assert [t for t, _ in core.overlay_events()] == ["overlay.show", "overlay.dismiss"]
    assert core.overlay_events()[-1][1]["reason"] == "done"
    assert svc._task.done() and svc.queue.current is None
    await svc.stop()


async def test_a_waiting_card_comes_next_then_the_overlay_goes_away(tmp_path):
    core, svc = await make(tmp_path)
    svc.queue.min_show_s = 0.02
    for name in "ab":
        await svc._offer({"card": {"card_id": name, "kind": "text", "data": {}}, "seconds": 0.05, "test": False})
    await asyncio.wait_for(svc._task, 2)
    assert [(t, d.get("card", {}).get("card_id")) for t, d in core.overlay_events()] == [
        ("overlay.show", "a"), ("overlay.show", "b"), ("overlay.dismiss", None)]
    await svc.stop()


async def test_clear_command_drops_everything(tmp_path):
    core, svc = await make(tmp_path)
    await core.hub.card("weather", WEATHER)
    await svc._cmd_clear({"reason": "suspend"}, None)
    assert core.overlay_events()[-1] == ("overlay.dismiss", {"reason": "suspend"})
    assert svc.status()["showing"] is False
    await svc.stop()


async def test_a_card_of_a_reply_deleted_from_the_chat_leaves_the_island(tmp_path):
    core, svc = await make(tmp_path)
    await core.hub.card("weather", WEATHER, turn_id="t1")
    await core.hub.card("weather", WEATHER, turn_id="t2")
    await core.hub.card("weather", WEATHER, turn_id="t3")
    assert svc.queue.current["turn"] == "t1" and [i["turn"] for i in svc.queue.waiting] == ["t2", "t3"]
    # a turn that isn't showing: only its waiting card goes; the user half of a turn is no reply
    await core.hub.emit("chat.deleted", {"ids": [1], "turns": [{"turn_id": "t2", "user": True, "reply": True},
                                                                  {"turn_id": "t3", "user": True, "reply": False}], "token": "x"})
    assert [i["turn"] for i in svc.queue.waiting] == ["t3"] and core.overlay_events()[-1][0] == "overlay.show"
    shown = len([1 for t, _ in core.overlay_events() if t == "overlay.show"])
    # the one on screen: gone at once, the next comes down
    await core.hub.emit("chat.deleted", {"ids": [2], "turns": [{"turn_id": "t1", "user": False, "reply": True}], "token": "y"})
    assert svc.queue.current["turn"] == "t3" and len([1 for t, _ in core.overlay_events() if t == "overlay.show"]) == shown + 1
    await core.hub.emit("chat.deleted", {"ids": [3], "turns": [{"turn_id": "t3", "user": True, "reply": True}], "token": "z"})
    assert core.overlay_events()[-1] == ("overlay.dismiss", {"reason": "deleted"}) and svc.queue.current is None
    await svc.stop()


async def test_a_card_cannot_be_shown_after_stop(tmp_path):
    core, svc = await make(tmp_path)
    await svc.stop()
    await core.hub.card("weather", WEATHER)
    assert not core.overlay_events()
