"""Tests for the focus timer, run by scripts/check_module.py (pytest, asyncio auto mode)."""
from connor.modules.testing import harness


async def test_tools_and_status():
    async with harness(__file__, settings={"minutes": 5}) as h:
        assert h.tools() == ["focus_start", "focus_status", "focus_stop"]
        assert "focus_start" in h.prompt()
        r = await h.call("focus_start")
        assert not r.is_error and "5 minutes" in r.text
        assert h.cards[-1][0] == "focus_timer" and h.cards[-1][1]["state"] == "running"
        assert h.status()["text"].startswith("Focusing")
        assert "minutes left" in (await h.call("focus_status")).text
        await h.call("focus_stop")
        assert (await h.command("focus_timer.status"))["running"] is False


async def test_session_end_is_announced():
    async with harness(__file__) as h:
        svc = h.service("focus_timer")
        await svc.begin(1)
        await svc._run(0)                            # finish right away
        assert h.cards[-1][1]["state"] == "done"
        assert h.said == ["Your focus session is over. Time for a break."]
