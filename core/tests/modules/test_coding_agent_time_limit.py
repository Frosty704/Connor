"""coding_agent: the time limit counts per turn, so a follow-up to an old task isn't cancelled at once."""
from __future__ import annotations

import time

from connor.tools import registry

from test_coding_agent import env, wait_for  # noqa: F401  (fixture + helper)


async def test_follow_up_to_an_old_task_gets_a_fresh_limit(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "question: two ways"})
    t = await e.done()
    limit = e.svc.cfg.max_session_minutes * 60
    t.started_ts = t.turn_started_ts = time.time() - limit - 600     # started long ago
    r = await registry.call(e.core, "coding_task_reply", {"text": "slow: now do the long part"})
    assert not r.is_error, r.blocks[0]["text"]
    assert await wait_for(lambda: t.running and "s1" in t.tools)
    assert time.time() - t.turn_started_ts < limit                    # the watchdog's clock restarted
    assert t.started_ts < time.time() - limit                         # the card's elapsed time still counts from the start
    await registry.call(e.core, "coding_task_cancel", {})
    await e.done(("cancelled",))
