"""coding_agent: the last task survives a Connor restart (shown, continued through session/load) and
its session can be closed or deleted."""
from __future__ import annotations

from connor.tools import registry

from test_coding_agent import env, wait_for  # noqa: F401  (fixture + helper)

END = ("done", "failed", "cancelled", "needs_input")


async def test_task_survives_restart_and_continues(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "question: two ways"})
    t = await e.done()
    sid, tid = t.session_id, t.id
    assert sid and t.status == "needs_input"
    e2 = await env()                                       # a new manager + service = Connor restarted
    t2 = e2.svc.task
    assert t2 is not None and t2.id == tid and t2.session_id == sid and t2.restored and t2.conn is None
    st = await registry.call(e2.core, "coding_task_status", {})
    assert "before Connor restarted" in st.blocks[0]["text"]
    assert t2.card_data()["resumable"] is True
    r = await registry.call(e2.core, "coding_task_reply", {"text": "go with the first way"})
    assert not r.is_error, r.blocks[0]["text"]
    assert await wait_for(lambda: e2.svc.task.status in ("done", "needs_input") and "You said" in e2.svc.task.message)
    loads = [m for m in e2.received() if m.get("method") == "session/load"]
    assert loads and loads[-1]["params"]["sessionId"] == sid
    assert not e2.svc.task.restored


async def test_running_task_is_marked_stopped_after_restart(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "slow: long job"})
    assert await wait_for(lambda: e.svc.task is not None and e.svc.task.session_id and e.svc.task.status == "working")
    e2 = await env()
    t = e2.svc.task
    assert t is not None and t.status == "cancelled" and "reply to continue" in t.error
    assert t.card_data()["resumable"] is True


async def test_close_and_delete(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "simple: hi"})
    t = await e.done()
    sid = t.session_id
    e.answers = [(False, None)]                            # first: decline the delete confirmation
    r = await registry.call(e.core, "coding_task_close", {"delete": True})
    assert "Kept the session" in r.blocks[0]["text"] and e.svc.task is t
    r = await registry.call(e.core, "coding_task_close", {"delete": True})
    assert not r.is_error and "deleted" in r.blocks[0]["text"]
    dels = [m for m in e.received() if m.get("method") == "session/delete"]
    assert dels and dels[-1]["params"]["sessionId"] == sid
    assert e.svc.task is None and not e.svc._state_path().exists()
    e2 = await env()
    assert e2.svc.task is None                              # nothing comes back after a restart
    r = await registry.call(e2.core, "coding_task_close", {})
    assert r.is_error
