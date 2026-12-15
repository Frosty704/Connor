import asyncio
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from connor.db import db
from connor.tools.info import timers
from connor.tools.info.timers import Scheduler, parse_duration, parse_when

from .conftest import FakeVoice, call, text_of

pytestmark = pytest.mark.asyncio
TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 11, 4, 14, 20, tzinfo=TZ)   # Wednesday 2:20 PM


@pytest.mark.parametrize("text,secs", [
    ("10 minutes", 600), ("1h30m", 5400), ("90 seconds", 90), ("an hour and a half", 5400),
    ("half an hour", 1800), ("2 and a half hours", 9000), ("twenty five minutes", 1500), ("5:00", 300),
    ("1:02:03", 3723), ("1 hour, 5 min and 10 sec", 3910), ("a couple of minutes", 120), ("2.5 hrs", 9000),
])
async def test_parse_duration(text, secs):
    got, left = parse_duration(text)
    assert got == secs and left == ""


@pytest.mark.parametrize("text,expected", [
    ("in 10 minutes", NOW + timedelta(minutes=10)),
    ("15 min", NOW + timedelta(minutes=15)),
    ("2 hours from now", NOW + timedelta(hours=2)),
    ("5pm", datetime(2026, 11, 4, 17, 0, tzinfo=TZ)),
    ("at 5", datetime(2026, 11, 4, 17, 0, tzinfo=TZ)),          # next 5 o'clock
    ("at 2", datetime(2026, 11, 5, 2, 0, tzinfo=TZ)),           # 2:00 PM passed -> 2 AM
    ("7:30am", datetime(2026, 11, 5, 7, 30, tzinfo=TZ)),        # past today -> tomorrow
    ("7:30 a.m.", datetime(2026, 11, 5, 7, 30, tzinfo=TZ)),
    ("19:00", datetime(2026, 11, 4, 19, 0, tzinfo=TZ)),
    ("noon", datetime(2026, 11, 5, 12, 0, tzinfo=TZ)),
    ("midnight", datetime(2026, 11, 5, 0, 0, tzinfo=TZ)),
    ("tomorrow 9am", datetime(2026, 11, 5, 9, 0, tzinfo=TZ)),
    ("tomorrow", datetime(2026, 11, 5, 9, 0, tzinfo=TZ)),
    ("tomorrow at 7", datetime(2026, 11, 5, 7, 0, tzinfo=TZ)),
    ("tonight at 8", datetime(2026, 11, 4, 20, 0, tzinfo=TZ)),
    ("tonight", datetime(2026, 11, 4, 20, 0, tzinfo=TZ)),
    ("this evening", datetime(2026, 11, 4, 18, 0, tzinfo=TZ)),
    ("friday at 3pm", datetime(2026, 11, 6, 15, 0, tzinfo=TZ)),
    ("next wednesday", datetime(2026, 11, 11, 9, 0, tzinfo=TZ)),
    ("wednesday at 1pm", datetime(2026, 11, 11, 13, 0, tzinfo=TZ)),
    ("monday morning", datetime(2026, 11, 9, 9, 0, tzinfo=TZ)),
    ("Nov 20 3pm", datetime(2026, 11, 20, 15, 0, tzinfo=TZ)),
    ("december 25th at 8am", datetime(2026, 12, 25, 8, 0, tzinfo=TZ)),
    ("2026-11-10", datetime(2026, 11, 10, 9, 0, tzinfo=TZ)),
    ("2026-11-10T08:15", datetime(2026, 11, 10, 8, 15, tzinfo=TZ)),
    ("6", datetime(2026, 11, 4, 18, 0, tzinfo=TZ)),
])
async def test_parse_when(text, expected):
    assert parse_when(text, NOW) == expected


@pytest.mark.parametrize("bad", ["", "whenever", "banana o'clock", "25:00"])
async def test_parse_when_bad(bad):
    with pytest.raises(ValueError):
        parse_when(bad, NOW)


async def test_set_list_cancel(core):
    r = await call(core, "set_timer", duration="10 minutes", label="pasta")
    assert "Timer #1 (pasta) set for 10m" in text_of(r)
    kind, card = core.hub.cards[-1]
    assert kind == "timer" and card["kind"] == "timer" and abs(card["due_ts"] - time.time() - 600) < 5
    r = await call(core, "set_timer", duration_seconds=90)
    assert "1m 30s" in text_of(r)
    r = await call(core, "set_timer", duration="5")   # bare number = minutes
    assert "5m" in text_of(r)
    assert (await call(core, "set_timer")).is_error
    r = await call(core, "set_reminder", when="in 2 hours", text="take the laundry out")
    assert "Reminder #4" in text_of(r)
    r = await call(core, "set_alarm", time="tomorrow 6am", label="gym")
    assert "Alarm #5 (gym) set for tomorrow 6:00 AM" in text_of(r)
    assert (await call(core, "set_alarm", time="whenever")).is_error
    r = await call(core, "list_timers")
    assert len(text_of(r).splitlines()) == 5 and text_of(r).startswith("#2 timer")
    r = await call(core, "cancel_timer", label="pasta")
    assert "timer #1 'pasta'" in text_of(r)
    r = await call(core, "cancel_timer", kind="timer")
    assert r.is_error and "Several" in text_of(r)
    r = await call(core, "cancel_timer", kind="timer", all=True)
    assert "#2" in text_of(r) and "#3" in text_of(r)
    r = await call(core, "cancel_timer", id=4)
    assert "reminder #4" in text_of(r)
    assert len(text_of(await call(core, "list_timers")).splitlines()) == 1


async def test_scheduler_fires_and_missed(core):
    voice = FakeVoice()
    core.services["voice"] = voice
    svc = Scheduler(core)
    await call(core, "set_timer", duration_seconds=60, label="tea")
    await call(core, "set_reminder", when="in 1 hour", text="stretch")
    await call(core, "set_timer", duration_seconds=120)
    db.execute_sync("UPDATE info_timers SET due_ts=? WHERE id IN (1,3)", (time.time() - 1,))
    db.execute_sync("UPDATE info_timers SET due_ts=? WHERE id=2", (time.time() - 3600,))   # missed while off
    assert await svc.tick() == 3
    titles = [n["title"] for n in core.hub.notifies]
    assert titles == ["Timer done", "Timer done", "Missed while Connor was off"]
    assert core.hub.notifies[0]["level"] == "alarm" and core.hub.notifies[0]["haptic"] and core.hub.notifies[0]["speak"]
    assert voice.said[0] == "Your tea timer is done." and voice.said[1] == "Your 2 minute timer is done."
    assert "stretch" in voice.said[2]
    assert await svc.tick() == 0  # nothing fires twice
    assert db.query_sync("SELECT COUNT(*) n FROM info_timers WHERE status='fired'")[0]["n"] == 3


async def test_scheduler_service_loop(core):
    svc = timers.create(core)
    assert svc.name == "scheduler"
    core.services["scheduler"] = svc
    await svc.start()
    try:
        await call(core, "set_timer", duration_seconds=1, label="quick")
        for _ in range(60):
            if core.hub.notifies:
                break
            await asyncio.sleep(0.05)
        assert core.hub.notifies and core.hub.notifies[0]["text"] == "quick"
        await call(core, "set_alarm", time="in 1 minute")
        r = await timers._cmd_list({}, None)
        assert r["timers"][0]["kind"] == "alarm"
        assert await timers._cmd_cancel({"timer_id": r["timers"][0]["timer_id"]}, None) == {"ok": True}
    finally:
        await svc.stop()
    assert svc._task is None


async def test_stopping_right_after_a_poke_does_not_hang(core):
    """asyncio.wait_for on 3.11 swallows a cancel that lands just after its event is set. Cancelling a
    timer and quitting at once would have left shutdown waiting here for ever."""
    svc = timers.create(core)
    await svc.start()
    await asyncio.sleep(0.2)                    # the loop has gone idle, waiting on its event
    svc.poke()
    await asyncio.wait_for(svc.stop(), 5)
    assert svc._task is None


# --------------------------------------------------------------------------- what says a timer ended
# Nothing did, so every card counted on to its old due time whatever had happened to the timer.
async def test_cancelling_by_voice_says_the_timer_ended(core):
    await call(core, "set_timer", duration="10 minutes", label="pasta")
    assert core.hub.emitted("timer.ended") == []             # still running: nothing to say
    await call(core, "cancel_timer", label="pasta")
    ended = core.hub.emitted("timer.ended")
    assert len(ended) == 1
    assert ended[0]["timer_id"] == 1 and ended[0]["status"] == "cancelled" and ended[0]["kind"] == "timer"
    assert abs(ended[0]["ended_ts"] - time.time()) < 5


async def test_cancelling_several_says_each_one_ended(core):
    await call(core, "set_timer", duration="10 minutes")
    await call(core, "set_alarm", time="in 2 hours", label="gym")
    await call(core, "cancel_timer", all=True)
    assert sorted(d["timer_id"] for d in core.hub.emitted("timer.ended")) == [1, 2]


async def test_cancelling_from_the_memory_tab_says_the_timer_ended(core):
    timers.create(core)
    await call(core, "set_timer", duration="10 minutes", label="pasta")
    assert await timers._cmd_cancel({"timer_id": 1}, None) == {"ok": True}
    assert [d["status"] for d in core.hub.emitted("timer.ended")] == ["cancelled"]
    assert await timers._cmd_cancel({"timer_id": 1}, None) == {"ok": False}      # once is enough
    assert len(core.hub.emitted("timer.ended")) == 1


async def test_a_timer_that_fires_says_it_finished(core):
    core.services["voice"] = FakeVoice()
    svc = Scheduler(core)
    await call(core, "set_timer", duration_seconds=60, label="tea")
    db.execute_sync("UPDATE info_timers SET due_ts=? WHERE id=1", (time.time() - 1,))
    await svc.tick()
    assert [(d["timer_id"], d["status"]) for d in core.hub.emitted("timer.ended")] == [(1, "done")]


async def test_a_timer_missed_while_off_says_it_finished(core):
    svc = Scheduler(core)
    await call(core, "set_timer", duration_seconds=60, label="tea")
    db.execute_sync("UPDATE info_timers SET due_ts=? WHERE id=1", (time.time() - 3600,))
    await svc.tick()
    assert [d["status"] for d in core.hub.emitted("timer.ended")] == ["done"]


async def test_a_replayed_card_knows_how_its_timer_ended(core):
    """The chat log's copy is rewritten, so a card drawn later never counts again."""
    from connor.agent import history
    from connor.agent.service import SCHEMA
    db.ensure_schema(SCHEMA)
    history.migrate()
    await call(core, "set_timer", duration="10 minutes", label="pasta")
    kind, data = core.hub.cards[-1]
    await history.record_event("card", {"card_id": "c1", "kind": kind, "data": data, "turn_id": "t1"})
    await call(core, "cancel_timer", label="pasta")
    stored = (await history.recent_cards(core))[0]["data"]
    assert stored["timer_id"] == 1 and stored["status"] == "cancelled" and stored["ended_ts"]


async def test_a_page_that_was_away_can_ask_how_its_timers_ended(core):
    """A panel or chat that reconnects missed the event, and its cards may still be counting."""
    core.services["voice"] = FakeVoice()
    svc = timers.create(core)
    for label in ("a", "b", "c"):
        await call(core, "set_timer", duration="10 minutes", label=label)
    await call(core, "cancel_timer", label="a")
    db.execute_sync("UPDATE info_timers SET due_ts=? WHERE id=2", (time.time() - 1,))
    await svc.tick()
    r = await timers._cmd_states({"timer_ids": ["1", 2, 3, 99, "junk"]}, None)
    assert {s["timer_id"]: s["status"] for s in r["states"]} == {1: "cancelled", 2: "done", 3: "pending"}
    assert all(s["ended_ts"] for s in r["states"] if s["status"] != "pending")
