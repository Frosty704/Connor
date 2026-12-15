"""coding_agent: model / effort selection (ACP session config options) and the allow_all policy,
against the fake ACP agent (two models; effort levels depend on the model)."""
from __future__ import annotations

from connor.modules.coding_agent import options as O
from connor.tools import registry

from test_coding_agent import env, wait_for  # noqa: F401  (fixture + helper)


def set_agent(e, **fields):
    agents = [a.model_dump() for a in e.svc.cfg.agents]
    agents[0].update(fields)
    e.core.settings.update({"modules": {"coding_agent": {"agents": agents}}})


def text(r) -> str:
    return r.blocks[0]["text"]


async def test_defaults_are_applied_to_new_sessions(env):
    e = await env()
    set_agent(e, model="Large 3", effort="high")              # spoken-style names are matched
    await registry.call(e.core, "coding_task_start", {"task": "whoami"})
    t = await e.done()
    assert "Model acme/large, effort high." in t.message
    d = t.card_data()
    assert d["model"] == "acme/Large 3" and d["effort"] == "High" and d["mode"] == "Build"
    sets = [m["params"] for m in e.received() if m.get("method") == "session/set_config_option"]
    assert [(s["configId"], s["value"]) for s in sets] == [("model", "acme/large"), ("effort", "high")]


async def test_change_the_running_session_then_save_as_default(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "question: two ways"})
    t = await e.done()
    assert t.status == "needs_input"
    r = await registry.call(e.core, "coding_agent_set_model", {"model": "large three", "effort": "max"})
    assert not r.is_error and "current task" in text(r) and "default" not in text(r), text(r)
    assert e.svc.cfg.agents[0].model == ""                    # not saved without make_default
    await registry.call(e.core, "coding_task_reply", {"text": "whoami"})
    assert await wait_for(lambda: "Model acme/large, effort max." in e.svc.task.message)
    r = await registry.call(e.core, "coding_agent_set_model", {"model": "small", "make_default": True})
    assert not r.is_error and "saved as the default" in text(r)
    a = e.svc.cfg.agents[0]
    assert a.model == "acme/small" and a.effort == ""         # old level cleared for the new model
    assert t.card_data()["effort"] == "Default"               # the agent reset it for the small model


async def test_without_a_session_it_probes_and_deletes_the_probe(env):
    e = await env()
    r = await registry.call(e.core, "coding_agent_set_model", {"model": "small", "effort": "max"})
    assert r.is_error and "no effort level 'max'" in text(r) and "Low, Default" in text(r)
    r = await registry.call(e.core, "coding_agent_set_model", {"model": "large", "effort": "extra high"})
    assert r.is_error                                          # large has no xhigh either
    r = await registry.call(e.core, "coding_agent_set_model", {"model": "large", "effort": "medium"})
    assert not r.is_error and "saved as the default" in text(r)
    assert (e.svc.cfg.agents[0].model, e.svc.cfg.agents[0].effort) == ("acme/large", "medium")
    got = e.received()
    news = [m for m in got if m.get("method") == "session/new"]
    dels = [m for m in got if m.get("method") == "session/delete"]
    assert news and len(dels) == len(news)                     # every probe session was deleted
    assert all("probe" in m["params"]["cwd"] for m in news)    # never a project folder
    assert not any(m.get("method") == "session/prompt" for m in got)


async def test_unknown_model_lists_the_choices(env):
    e = await env()
    r = await registry.call(e.core, "coding_agent_set_model", {"model": "gigantic"})
    assert r.is_error and "Small 2" in text(r) and "Large 3" in text(r)
    r = await registry.call(e.core, "coding_agent_models", {})
    assert not r.is_error and "Large 3" in text(r) and "Effort levels" in text(r) and "agent default" in text(r)


async def test_allow_all_policy_asks_nothing_not_even_the_start(env):
    e = await env(permission_policy="allow_all")
    await registry.call(e.core, "coding_task_start", {"task": "edit: two files"})
    t = await e.done()
    assert "Permission: once." in t.message and e.asked == []
    assert t.tools["e1"].get("auto") is True
    assert t.card_data()["tools"][0]["auto"] is True


def test_option_matching():
    models = [{"value": "acme/small", "name": "acme/Small 2"}, {"value": "acme/large", "name": "acme/Large 3"}]
    assert O.match("Large 3", models)[0] == "acme/large"
    assert O.match("large three", models)[0] == "acme/large"
    assert O.match("acme/small", models)[0] == "acme/small"
    eff = [{"value": v, "name": v.title()} for v in ("low", "medium", "high", "xhigh", "max", "default")]
    assert O.match("extra high", eff, "effort")[0] == "xhigh"
    assert O.match("maximum", eff, "effort")[0] == "max"
    assert O.match("normal", eff, "effort")[0] == "default"
    assert O.match("Medium", eff, "effort")[0] == "medium"
    opts = [{"id": "x", "category": "thought_level", "currentValue": "low", "options": eff}]
    assert O.summary(opts)["effort"]["current_name"] == "Low" and O.summary(opts)["model"] is None


async def test_cached_only_never_starts_the_agent(env):
    e = await env()
    r = await e.core.hub.handlers["coding_agent.options"]({"cached_only": True}, None)
    assert r["ok"] is False and r["cached"] is False
    assert not any(m.get("method") == "initialize" for m in e.received())      # no agent process was started
    await registry.call(e.core, "coding_agent_models", {})                       # probes once, remembers the list
    n = len([m for m in e.received() if m.get("method") == "initialize"])
    e.svc._options.clear()                                                       # as after a restart: only the file
    r = await e.core.hub.handlers["coding_agent.options"]({"cached_only": True}, None)
    assert r["ok"] and [c["name"] for c in r["model"]["choices"]] == ["acme/Small 2", "acme/Large 3"]
    assert len([m for m in e.received() if m.get("method") == "initialize"]) == n
