"""coding_agent module against a real child-process ACP agent (tests/modules/fake_acp_agent.py):
handshake, session/new without MCP servers, streamed updates -> card, permissions (yes / no /
always / timeout, allow_reads), cancel, crash, follow-ups, session/load, project matching, the
one-task rule, card persistence, login errors, and no paths/commands in anything spoken."""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

import pytest

from connor.modules import discover
from connor.modules.coding_agent import service as S
from connor.modules.coding_agent import speech
from connor.tools import registry

FAKE = str(Path(__file__).with_name("fake_acp_agent.py"))


class FakeVoice:
    name = "voice"

    def __init__(self):
        self.said: list[str] = []

    async def say(self, text):
        self.said.append(text)


async def wait_for(pred, n=400, dt=0.02):
    for _ in range(n):
        if pred():
            return True
        await asyncio.sleep(dt)
    return pred()


class Env:
    def __init__(self, mini_core, mm, svc, log: Path, voice: FakeVoice, events: list, persisted: list):
        self.core, self.mm, self.svc, self.log, self.voice, self.events = mini_core, mm, svc, log, voice, events
        self.persisted = persisted
        self.answers: list = []                      # queued answers for confirms: (approved, choice) or "timeout"
        self.asked: list[dict] = []
        self._auto = None

    def received(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines() if x.strip()]

    def auto_answer(self):
        """Answer confirm.request events from the queue (default: yes)."""
        hub = self.core.hub

        async def loop():
            seen = set()
            while True:
                for cid, p in list(hub.confirms.items()):
                    if cid in seen:
                        continue
                    seen.add(cid)
                    ev = next((d for t, d in reversed(self.events) if t == "confirm.request" and d["confirm_id"] == cid), {})
                    self.asked.append(ev)
                    ans = self.answers.pop(0) if self.answers else (True, None)
                    if ans != "timeout":
                        hub.resolve_confirm(cid, ans[0], ans[1])
                await asyncio.sleep(0.01)
        self._auto = asyncio.get_running_loop().create_task(loop())

    def spoken(self) -> list[str]:
        return self.voice.said + [d.get("spoken", "") for d in self.asked]

    async def done(self, statuses=("done", "needs_input", "failed", "cancelled")):
        assert await wait_for(lambda: self.svc.task is not None and self.svc.task.status in statuses), \
            self.svc.task and self.svc.task.status
        return self.svc.task


@pytest.fixture
async def env(mini_core, manager_factory, tmp_path, monkeypatch):
    persisted: list = []

    async def update_card_data(kind, key, value, data, scan=200):
        persisted.append((kind, key, value, json.loads(json.dumps(data))))
        return True
    from connor.agent import history
    monkeypatch.setattr(history, "update_card_data", update_card_data)
    monkeypatch.setattr(S, "CANCEL_WAIT_S", 3.0)
    managers: list = []
    answerers: list = []

    async def make(*flags, projects=None, **settings):
        log = tmp_path / f"acp{len(list(tmp_path.glob('acp*.log')))}.log"
        if projects is None:
            projects = [{"name": "Demo App", "path": str(tmp_path / "demo_app")},
                        {"name": "Billing Service", "path": str(tmp_path / "billing")}]
        for p in projects:
            Path(p["path"]).mkdir(parents=True, exist_ok=True)
        cfg = {"agents": [{"name": "Fake", "command": sys.executable, "args": [FAKE, *flags],
                           "env": {"FAKE_ACP_LOG": str(log)}}],
               # these tests are about asking; a new install's default is allow_all (tested separately)
               "projects": projects, "default_project": "Demo App", "permission_policy": "ask", **settings}
        mini_core.settings.update({"modules": {"enabled": {"coding_agent": True}, "coding_agent": cfg}})
        voice = FakeVoice()
        mini_core.services["voice"] = voice
        events: list = []
        mini_core.hub.on_event(lambda t, d: events.append((t, d)))
        for old in managers:                      # one environment at a time
            await old.stop()
        mm = manager_factory(mini_core, discover()["coding_agent"])
        managers.append(mm)
        await mm.start()
        assert mm.is_running("coding_agent"), mm.info("coding_agent")
        e = Env(mini_core, mm, mini_core.services["coding_agent"], log, voice, events, persisted)
        e.auto_answer()
        answerers.append(e)
        return e
    yield make
    for e in answerers:
        if e._auto is not None:
            e._auto.cancel()
    for mm in managers:
        await mm.stop()


def no_paths(texts, *paths):
    for s in texts:
        assert "\\" not in s and not re.search(r"\w/\w", s), s
        assert not re.search(r"\.(py|js|json|md)\b", s), s
        for p in paths:
            assert str(p) not in s, s


# --------------------------------------------------------------------------- handshake + streaming
async def test_simple_task_streams_into_the_card_and_speaks_without_paths(env, tmp_path):
    e = await env()
    r = await registry.call(e.core, "coding_task_start", {"task": "simple: change the greeting"})
    assert not r.is_error and "Started the coding task in Demo App" in r.blocks[0]["text"]
    t = await e.done()
    assert t.status == "done" and t.stop_reason == "end_turn"
    got = e.received()
    init = next(m for m in got if m.get("method") == "initialize")["params"]
    assert init["protocolVersion"] == 1 and init["clientInfo"]["name"] == "connor"
    assert init["clientCapabilities"]["fs"] == {"readTextFile": False, "writeTextFile": False}
    assert init["clientCapabilities"]["terminal"] is False
    new = next(m for m in got if m.get("method") == "session/new")["params"]
    assert new == {"cwd": str(tmp_path / "demo_app"), "mcpServers": []}
    d = t.card_data()
    assert d["message"].startswith("Done. I updated the greeting") and d["thoughts"] == "Thinking about it."
    assert [p["status"] for p in d["plan"]] == ["completed", "in_progress"]
    assert d["tools"] == [{"id": "t1", "title": "Read main module", "kind": "read", "status": "completed", "auto": False}]
    assert d["files"] == [] and d["agent"] == "Fake Agent" and d["project"] == "Demo App"
    cards = [x for k, x in e.events if k == "card" and x["kind"] == "coding_task"]
    assert len(cards) == 1 and cards[0]["data"]["task_id"] == t.id
    assert any(k == "coding_task.update" and x["status"] == "done" for k, x in e.events)
    assert e.asked[0]["kind"] == "coding_task_start" and "Demo App" in e.asked[0]["title"]
    assert any("done" in s and "updated the greeting" in s for s in e.voice.said), e.voice.said
    no_paths(e.spoken(), tmp_path)
    assert any(k == "notify" and x["title"] == "Coding task done" for k, x in e.events)
    final = [p for p in e.persisted if p[2] == t.id][-1]
    assert final[:3] == ("coding_task", "task_id", t.id) and final[3]["status"] == "done"


async def test_follow_up_reply_in_the_same_session(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "question: pick an approach"})
    t = await e.done()
    assert t.status == "needs_input" and t.question
    assert "The coding agent has a question." in e.voice.said
    r = await registry.call(e.core, "coding_task_reply", {"text": "yes, update the tests too"})
    assert not r.is_error
    assert await wait_for(lambda: t.status == "done" and "You said:" in t.message)
    prompts = [m for m in e.received() if m.get("method") == "session/prompt"]
    assert len(prompts) == 2 and prompts[0]["params"]["sessionId"] == prompts[1]["params"]["sessionId"]
    assert len(t.card_data()["turns"]) == 2


async def test_reply_after_idle_close_reloads_the_session(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "hello"})
    t = await e.done()
    await e.svc._close(t)                                     # what idle_close_minutes does
    assert t.conn is None
    r = await e.svc.reply("one more thing")
    assert r["ok"], r
    assert await wait_for(lambda: t.status == "done" and "one more thing" in t.message)
    assert "(replayed history)" not in t.message              # replay isn't shown as new output
    assert any(m.get("method") == "session/load" for m in e.received())


# --------------------------------------------------------------------------- permissions
@pytest.mark.parametrize("answer, option, tool_status", [((True, None), "once", "completed"),
                                                          ((True, "always"), "always", "completed"),
                                                          ((False, None), "no", "rejected")])
async def test_permission_answers_map_to_options(env, tmp_path, answer, option, tool_status):
    e = await env()
    e.answers = [(True, None), answer]                        # start confirm, then the permission
    await registry.call(e.core, "coding_task_start", {"task": "edit: rename things"})
    t = await e.done()
    assert f"Permission: {option}." in t.message
    perm = e.asked[1]
    assert perm["kind"] == "coding_permission" and perm["title"] == "Allow edit?"
    assert perm["extra"] == {"id": "always", "label": "Always allow this session"}
    assert perm["spoken"] == "The coding agent wants to edit 2 files in Demo App. Allow?"
    assert "a.py" in perm["detail"] and "Always allow edits in this session" in perm["detail"]
    assert t.tools["e1"]["status"] in (tool_status, "failed")
    assert t.card_data()["files"] == (["a.py", "b.py"] if option != "no" else [])
    no_paths(e.spoken(), tmp_path)


async def test_permission_timeout_rejects(env, monkeypatch):
    e = await env()
    real = e.core.hub.confirm_choice

    async def quick(*a, **kw):
        kw["timeout"] = 0.3
        return await real(*a, **kw)
    monkeypatch.setattr(e.core.hub, "confirm_choice", quick)
    e.answers = [(True, None), "timeout"]
    await registry.call(e.core, "coding_task_start", {"task": "edit: please"})
    t = await e.done()
    assert "Permission: no." in t.message


async def test_allow_reads_policy(env):
    e = await env(permission_policy="allow_reads")
    await registry.call(e.core, "coding_task_start", {"task": "read the config"})
    t = await e.done()
    assert "Permission: once." in t.message and len(e.asked) == 1       # only the start confirm
    assert t.tools["r1"].get("auto") is True
    e.answers = [(True, None), (False, None)]
    await registry.call(e.core, "coding_task_start", {"task": "edit: and change it"})
    assert await wait_for(lambda: e.svc.task is not t and e.svc.task.status in ("done", "failed"))
    assert e.asked[-1]["title"] == "Allow edit?" and "Permission: no." in e.svc.task.message


async def test_a_task_start_follows_the_permissions_select_and_no_row_skips_it(env):
    """Permissions is the only setting for the agent's requests. ask and allow_reads ask before a task starts
    (and no Confirmations row, Don't ask included, can skip that); allow_all starts it with no question."""
    for policy in ("ask", "allow_reads"):
        e = await env(permission_policy=policy)
        e.core.settings.update({"confirm": {"pc_commands": {"mode": "never"}, "discord_sends": {"mode": "never"}}})
        e.answers = [(False, None)]
        r = await registry.call(e.core, "coding_task_start", {"task": "read the config"})
        assert e.asked and e.asked[0]["kind"] == "coding_task_start", policy
        assert "Not started" in r.blocks[0]["text"], policy
    e = await env(permission_policy="allow_all")
    e.answers = [(False, None)]                                  # would say no, if it were asked
    r = await registry.call(e.core, "coding_task_start", {"task": "simple: change the greeting"})
    assert not r.is_error and "Started the coding task in Demo App" in r.blocks[0]["text"]
    t = await e.done()
    assert t.status == "done" and e.asked == []
    assert not any(k == "confirm.request" for k, _ in e.events)


async def test_deleting_a_session_asks_even_under_allow_all(env):
    e = await env(permission_policy="allow_all")
    await registry.call(e.core, "coding_task_start", {"task": "simple: hi"})
    await e.done()
    assert e.asked == []                                         # the start asked nothing
    e.answers = [(False, None)]
    r = await registry.call(e.core, "coding_task_close", {"delete": True})
    assert [a["kind"] for a in e.asked] == ["coding_task_delete"] and "Kept the session" in r.blocks[0]["text"]
    assert not [m for m in e.received() if m.get("method") == "session/delete"]
    r = await registry.call(e.core, "coding_task_close", {"delete": True})
    assert [a["kind"] for a in e.asked] == ["coding_task_delete"] * 2 and "deleted" in r.blocks[0]["text"]
    assert [m for m in e.received() if m.get("method") == "session/delete"]


async def test_every_question_waits_the_one_ask_wait(env):
    e = await env()
    e.core.settings.update({"confirm": {"ask_timeout_s": 40}})
    await registry.call(e.core, "coding_task_start", {"task": "edit: and change it"})
    await e.done()
    assert [a["kind"] for a in e.asked][:2] == ["coding_task_start", "coding_permission"]
    assert [a["timeout"] for a in e.asked][:2] == [40.0, 40.0]


# --------------------------------------------------------------------------- cancel / crash / errors
async def test_cancel_a_running_task(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "slow: run the whole suite"})
    assert await wait_for(lambda: e.svc.task is not None and "s1" in e.svc.task.tools)
    t = e.svc.task
    assert t.card_data()["running"] and e.svc.module_status()[1].startswith("Running")
    r = await registry.call(e.core, "coding_task_cancel", {})
    assert not r.is_error
    t = await e.done(("cancelled",))
    assert t.stop_reason == "cancelled" and t.tools["s1"]["status"] in ("cancelled", "failed")
    assert any(m.get("method") == "session/cancel" for m in e.received())
    assert any("cancelled" in s for s in e.voice.said)


async def test_cancel_answers_a_pending_permission_with_cancelled(env):
    e = await env()
    e.answers = [(True, None), "timeout"]
    await registry.call(e.core, "coding_task_start", {"task": "edit: slowly"})
    assert await wait_for(lambda: e.svc.task is not None and e.svc.task.status == "needs_permission")
    assert e.svc.module_status()[0] == "warn"
    await e.svc.cancel()
    t = await e.done(("cancelled",))
    assert "Permission: cancelled." in t.message


async def test_crash_mid_task(env, tmp_path):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "crash please"})
    t = await e.done()
    assert t.status == "failed" and "exit code 3" in t.error
    assert any(k == "notify" and x["title"] == "Coding task failed" for k, x in e.events)
    no_paths(e.spoken(), tmp_path)
    r = await e.svc.reply("are you there?")
    assert not r["ok"]


async def test_refusal_and_login_required(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "refuse this"})
    t = await e.done()
    assert t.status == "failed" and "refused" in t.error
    e2 = await env("--auth-required")
    await e2.svc.start_task("anything")
    t = await e2.done()
    assert t.status == "failed" and t.error.startswith("Log in to Fake first (Fake login)")
    assert not any(m.get("method") == "authenticate" for m in e2.received())   # Connor never logs in itself


async def test_agent_that_cannot_start(env):
    e = await env("--crash-on-start")
    await e.svc.start_task("anything")
    t = await e.done()
    assert t.status == "failed" and "Couldn't start the coding agent" in t.error and "no configuration" in t.error


# --------------------------------------------------------------------------- rules
async def test_one_active_task_at_a_time(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "slow: long job"})
    assert await wait_for(lambda: e.svc.task is not None and e.svc.task.status == "working")
    r = await registry.call(e.core, "coding_task_start", {"task": "another job", "project": "Billing Service"})
    assert r.is_error and "already running in Demo App" in r.blocks[0]["text"]
    await e.svc.cancel()
    await e.done(("cancelled",))


async def test_project_matching(env, tmp_path):
    e = await env()
    p, opts, msg = e.svc.find_project("billing servis")              # misheard
    assert p is not None and p.name == "Billing Service"
    p, opts, msg = e.svc.find_project(None)
    assert p.name == "Demo App"
    p, opts, msg = e.svc.find_project("weather station")
    assert p is None and "no coding project called" in msg
    e2 = await env(projects=[{"name": "Notes App", "path": str(tmp_path / "n1")},
                             {"name": "Notes Api", "path": str(tmp_path / "n2")}], default_project="")
    p, opts, msg = e2.svc.find_project("notes ap")
    assert p is None and set(opts) == {"Notes App", "Notes Api"} and "Did you mean" in msg
    p, opts, msg = e2.svc.find_project("")
    assert p is None and "Which project?" in msg
    e3 = await env(projects=[])
    r = await registry.call(e3.core, "coding_task_start", {"task": "x"})
    assert r.is_error and "No coding projects are set up" in r.blocks[0]["text"]


async def test_declined_start_and_status_tools(env):
    e = await env()
    e.answers = [(False, None)]
    r = await registry.call(e.core, "coding_task_start", {"task": "simple"})
    assert "Not started" in r.blocks[0]["text"] and e.svc.task is None
    r = await registry.call(e.core, "coding_task_status", {})
    assert "No coding task" in r.blocks[0]["text"]
    await registry.call(e.core, "coding_task_start", {"task": "simple: go"})
    await e.done()
    txt = (await registry.call(e.core, "coding_task_status", {})).blocks[0]["text"]
    assert "Demo App" in txt and "done" in txt and "Plan: 1/2" in txt
    lst = (await registry.call(e.core, "coding_task_list", {})).blocks[0]["text"]
    assert "Demo App" in lst and "done" in lst


async def test_test_command_never_opens_a_session(env):
    e = await env()
    r = await e.core.hub.handlers["coding_agent.test"]({"agent": "Fake"}, None)
    assert r["ok"] and r["agent_info"]["name"] == "fake-agent" and r["capabilities"]["load_session"]
    assert r["auth_methods"] == [{"id": "fake-login", "name": "Fake login", "type": "agent"}]
    assert [m.get("method") for m in e.received() if m.get("method")] == ["initialize"]


async def test_module_off_stops_the_agent(env):
    e = await env()
    await e.svc.start_task("slow: forever")
    assert await wait_for(lambda: e.svc.task is not None and e.svc.task.status == "working")
    pid = e.svc.task.conn.proc.pid
    t = e.svc.task
    await e.mm.disable("coding_agent")
    import psutil
    assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    assert t.status == "cancelled" and "coding_task_start" not in {x.name for x in registry.available(e.core)}
    assert e.persisted[-1][3]["status"] == "cancelled"


# --------------------------------------------------------------------------- pure helpers
def test_speakable_strips_paths_commands_and_ids():
    s = speech.speakable(r"Fixed C:\Users\x\proj\src\main.py and ./tests/test_a.py; ran `pytest -q` "
                         "(see https://example.com/x) in commit 3f9a2b7c1d. Also README.md.")
    assert "\\" not in s and "/" not in s and "pytest" not in s and "3f9a2b7c1d" not in s and "README" not in s
    assert s.startswith("Fixed")
    assert speech.first_sentence("All tests pass now. Then I also refactored a.py.") == "All tests pass now."
    assert speech.looks_like_question("Done.\n\nShould I push it?")
    assert speech.looks_like_question("Let me know which option you prefer.")
    assert not speech.looks_like_question("Done. Everything works.")
    assert speech.permission_spoken("execute", 0, "Demo App") == "The coding agent wants to run a command in Demo App. Allow?"
    assert speech.permission_spoken("edit", 1, "Demo App") == "The coding agent wants to edit a file in Demo App. Allow?"


async def test_confirm_choice_extra_button(mini_core):
    hub = mini_core.hub
    evs = []
    hub.on_event(lambda t, d: evs.append((t, d)))
    task = asyncio.get_running_loop().create_task(
        hub.confirm_choice("Allow?", kind="x", extra={"id": "always", "label": "Always"}))
    assert await wait_for(lambda: hub.confirms)
    cid = next(iter(hub.confirms))
    req = next(d for t, d in evs if t == "confirm.request")
    assert req["extra"] == {"id": "always", "label": "Always"}
    assert hub.resolve_confirm(cid, True, "always")                    # what confirm.respond {choice} does
    assert await task == "always"
    assert next(d for t, d in evs if t == "confirm.resolved")["choice"] == "always"
    t2 = asyncio.get_running_loop().create_task(hub.confirm("Plain?"))
    assert await wait_for(lambda: hub.confirms)
    hub.resolve_confirm(next(iter(hub.confirms)), True, "always")     # no extra button: plain yes
    assert await t2 is True


def test_settings_validation():
    from connor.config import Settings

    def cfg(**kw):
        return Settings.model_validate({"modules": {"coding_agent": kw}}).modules.section("coding_agent")
    c = cfg(agents=[{"name": "Agent One", "command": "C:/Tools/agent.exe", "args": ["acp"]}],
            projects=[{"name": "Demo", "path": "D:\\Code\\demo\\"}])
    assert c.agents[0].args == ["acp"] and c.projects[0].path == "D:\\Code\\demo"
    assert c.permission_policy == "allow_all" and "permission_timeout_s" not in type(c).model_fields   # a new install
    for bad in ({"agents": [{"name": "x", "command": "run.ps1"}]},
                {"agents": [{"name": "x", "command": ""}]},
                {"projects": [{"name": "p", "path": "relative\\dir"}]},
                {"projects": [{"name": "p", "path": "C:\\a"}, {"name": "P", "path": "C:\\b"}]},
                {"permission_policy": "yolo"}):
        with pytest.raises(Exception):
            cfg(**bad)
