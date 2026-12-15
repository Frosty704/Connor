import re
import time

import pytest

from connor.agent.service import EAGER_TOOLS
from connor.db import db
from connor.hub import hub
from connor.tools import registry
from connor.tools.info import stopwatch as sw
from connor.tools.info.stopwatch import spoken_time

from .conftest import text_of

pytestmark = pytest.mark.asyncio


async def call(core, tool_name, **args):
    """Its own helper: these tools take a `name`, which conftest's call() uses for the tool."""
    return await registry.call(core, tool_name, args, turn_id="turn1")


TOOLS = ("start_stopwatch", "pause_stopwatch", "resume_stopwatch", "lap_stopwatch", "reset_stopwatch", "read_stopwatch")


def age(seconds: float, sid: int = 1) -> None:
    """As if the stopwatch had been going this long: only stored numbers move."""
    db.execute_sync("UPDATE info_stopwatches SET run_ts=? WHERE id=?", (time.time() - seconds, sid))


def status(sid: int = 1) -> dict:
    return db.query_sync("SELECT * FROM info_stopwatches WHERE id=?", (sid,))[0]


@pytest.mark.parametrize("secs,said", [
    (0, "less than a second"), (0.4, "less than a second"), (1, "1 second"), (45, "45 seconds"),
    (60, "1 minute"), (61, "1 minute and 1 second"), (252.9, "4 minutes and 12 seconds"),
    (3600, "1 hour"), (3900, "1 hour and 5 minutes"), (3912, "1 hour and 5 minutes"),
    (7200, "2 hours"), (-5, "less than a second"),
])
async def test_spoken_time(secs, said):
    assert spoken_time(secs) == said


async def test_start_read_pause_resume_reset(core):
    assert text_of(await call(core, "read_stopwatch")) == "No stopwatch is running."
    assert text_of(await call(core, "start_stopwatch")) == "Stopwatch started."
    kind, card = core.hub.cards[-1]
    assert kind == "stopwatch" and card["status"] == "running" and card["banked_s"] == 0 and card["run_ts"]
    age(252.5)
    assert text_of(await call(core, "read_stopwatch")) == "The stopwatch is at 4 minutes and 12 seconds and running."

    assert text_of(await call(core, "pause_stopwatch")) == "Stopped the stopwatch at 4 minutes and 12 seconds."
    st = status()
    assert st["status"] == "paused" and st["run_ts"] is None and 252 < st["banked_s"] < 254
    # it doesn't move while paused
    time.sleep(0.02)
    assert text_of(await call(core, "read_stopwatch")) == "The stopwatch is at 4 minutes and 12 seconds, paused."
    r = await call(core, "pause_stopwatch")
    assert r.is_error and "paused at 4 minutes" in text_of(r)

    assert text_of(await call(core, "resume_stopwatch")) == "Resumed the stopwatch from 4 minutes and 12 seconds."
    assert status()["status"] == "running"
    r = await call(core, "resume_stopwatch")
    assert r.is_error and "running at 4 minutes" in text_of(r)
    age(10)
    assert "4 minutes and 22 seconds" in text_of(await call(core, "read_stopwatch"))    # adds up across the pause

    assert text_of(await call(core, "reset_stopwatch")).startswith("Reset the stopwatch, which had reached 4 minutes")
    assert text_of(await call(core, "read_stopwatch")) == "No stopwatch is running."
    assert status()["status"] == "reset" and status()["ended_ts"]
    assert (await call(core, "reset_stopwatch")).is_error


async def test_several_with_names(core):
    await call(core, "start_stopwatch", name="pasta")
    await call(core, "start_stopwatch", name="rice")
    await call(core, "start_stopwatch")
    age(30, 1), age(90, 2), age(5, 3)
    got = text_of(await call(core, "read_stopwatch"))
    assert got.splitlines() == ['"pasta" is at 30 seconds and running.', '"rice" is at 1 minute and 30 seconds and running.',
                                "The stopwatch is at 5 seconds and running."]
    assert text_of(await call(core, "read_stopwatch", name="rice")) == '"rice" is at 1 minute and 30 seconds and running.'
    r = await call(core, "pause_stopwatch")
    assert r.is_error and "Ask which" in text_of(r) and '"pasta" at 30 seconds' in text_of(r)
    assert "one with no name at 5 seconds" in text_of(r)
    assert status(1)["status"] == status(2)["status"] == "running"             # nothing moved on a guess
    assert text_of(await call(core, "pause_stopwatch", name="Pasta")).startswith('Stopped "pasta"')
    assert status(1)["status"] == "paused" and status(2)["status"] == "running"
    # one left that can resume: no need to ask which
    assert text_of(await call(core, "resume_stopwatch")).startswith('Resumed "pasta"')
    r = await call(core, "pause_stopwatch", all=True)
    assert text_of(r).count("Stopped") == 3
    assert (await call(core, "read_stopwatch", name="soup")).is_error
    assert (await call(core, "pause_stopwatch", name="soup")).is_error


async def test_the_unnamed_ones_can_be_pointed_at(core):
    await call(core, "start_stopwatch", name="pasta")
    await call(core, "start_stopwatch")
    await call(core, "start_stopwatch")
    assert text_of(await call(core, "pause_stopwatch", name="unnamed")).startswith("Stopped the stopwatch")
    assert status(3)["status"] == "paused" and status(2)["status"] == "running"     # the newest of them


async def test_the_same_name_twice_is_the_same_stopwatch(core):
    await call(core, "start_stopwatch", name="Pasta")
    age(60)
    t = text_of(await call(core, "start_stopwatch", name="pasta"))
    assert t == '"Pasta" is already running, at 1 minute.'
    assert len(core.hub.cards) == 1 and len(db.query_sync("SELECT id FROM info_stopwatches")) == 1
    await call(core, "reset_stopwatch", name="pasta")
    assert text_of(await call(core, "start_stopwatch", name="pasta")) == 'Stopwatch "pasta" started.'


async def test_a_limit_on_how_many(core):
    for i in range(sw.MAX_ACTIVE):
        await call(core, "start_stopwatch")
    assert (await call(core, "start_stopwatch")).is_error


async def test_laps(core):
    await call(core, "start_stopwatch")
    age(30)
    assert text_of(await call(core, "lap_stopwatch")) == "Lap 1 at 30 seconds. That lap took 30 seconds."
    age(75)
    assert text_of(await call(core, "lap_stopwatch")) == "Lap 2 at 1 minute and 15 seconds. That lap took 45 seconds."
    assert sw.laps_of(status()) == pytest.approx([30, 75], abs=1)
    await call(core, "pause_stopwatch")
    assert (await call(core, "lap_stopwatch")).is_error                        # a lap needs a running clock
    assert len(sw.laps_of(status())) == 2


async def test_it_carries_on_across_a_restart(core):
    """Nothing is kept in memory, so a new core reads the same row and the clock has kept going."""
    await call(core, "start_stopwatch", name="bread")
    await call(core, "start_stopwatch", name="rice")
    await call(core, "pause_stopwatch", name="rice")
    db.execute_sync("UPDATE info_stopwatches SET banked_s=40 WHERE id=2")
    db._conn.close()
    db._conn = None                                                            # the process went away
    age(3 * 3600 + 120)
    got = text_of(await call(core, "read_stopwatch")).splitlines()
    assert got == ['"bread" is at 3 hours and 2 minutes and running.', '"rice" is at 40 seconds, paused.']


async def test_speech_never_gets_an_id(core):
    """The model can't say what it never read. Nothing it gets back has a row number in it."""
    for i in range(3):
        await call(core, "start_stopwatch", name=f"item{'abc'[i]}")
    results = [await call(core, t) for t in TOOLS[1:]] + [await call(core, "lap_stopwatch", name="itema")]
    for r in results:
        assert not re.search(r"#\s*\d|\bid\b|stopwatch_id", text_of(r), re.I), text_of(r)
    for t in TOOLS:
        assert "id" not in registry.tools[t].params["properties"]


async def test_every_change_goes_out_and_into_the_stored_card(core):
    from connor.agent import history
    from connor.agent.service import SCHEMA
    db.ensure_schema(SCHEMA)
    history.migrate()
    await call(core, "start_stopwatch", name="bread")
    kind, data = core.hub.cards[-1]
    await history.record_event("card", {"card_id": "c1", "kind": kind, "data": data, "turn_id": "t1"})
    await call(core, "lap_stopwatch")
    await call(core, "pause_stopwatch")
    await call(core, "resume_stopwatch")
    await call(core, "reset_stopwatch")
    got = core.hub.emitted("stopwatch.update")
    assert [d["status"] for d in got] == ["running", "paused", "running", "reset"]
    assert len(got[0]["laps"]) == 1 and all(d["stopwatch_id"] == 1 for d in got)
    stored = (await history.recent_cards(core))[0]["data"]
    assert stored["status"] == "reset" and stored["ended_ts"] and len(stored["laps"]) == 1


async def test_reading_changes_nothing_and_draws_nothing(core):
    await call(core, "start_stopwatch")
    cards = len(core.hub.cards)
    await call(core, "read_stopwatch")
    assert len(core.hub.cards) == cards and core.hub.emitted("stopwatch.update") == []


async def test_commands(core):
    events = []
    listener = lambda t, d: events.append((t, d))  # noqa: E731
    hub.on_event(listener)
    try:
        await call(core, "start_stopwatch", name="bread")
        await call(core, "start_stopwatch")
        await call(core, "reset_stopwatch", name="unnamed")
        r = await sw._cmd_list({}, None)
        assert [s["stopwatch_id"] for s in r["stopwatches"]] == [1]            # a reset one has left the list
        assert await sw._cmd_lap({"stopwatch_id": 1}, None) == {"ok": True}
        assert await sw._cmd_pause({"stopwatch_id": 1}, None) == {"ok": True}
        assert await sw._cmd_pause({"stopwatch_id": 1}, None) == {"ok": False}
        assert await sw._cmd_lap({"stopwatch_id": 1}, None) == {"ok": False}
        assert await sw._cmd_resume({"stopwatch_id": 1}, None) == {"ok": True}
        assert await sw._cmd_reset({"stopwatch_id": 1}, None) == {"ok": True}
        assert await sw._cmd_reset({"stopwatch_id": 1}, None) == {"ok": False}
        assert await sw._cmd_pause({"stopwatch_id": 99}, None) == {"ok": False}
        assert [d["status"] for t, d in events if t == "stopwatch.update"] == ["running", "paused", "running", "reset"]
        r = await sw._cmd_states({"stopwatch_ids": ["1", 2, 99, "junk"]}, None)
        assert {s["stopwatch_id"]: s["status"] for s in r["states"]} == {1: "reset", 2: "reset"}
        assert await sw._cmd_states({}, None) == {"states": []}
    finally:
        hub.off_event(listener)


async def test_eager_because_timers_are_and_short_because_of_it():
    timers = {"set_timer", "set_alarm", "set_reminder", "list_timers", "cancel_timer"}
    assert timers <= EAGER_TOOLS
    assert set(TOOLS) <= EAGER_TOOLS
    for t in TOOLS:
        assert len(registry.tools[t].description) <= 100, t
