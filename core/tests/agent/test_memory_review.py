"""Remember things on its own, the background review (agent/memory_review.py): what it saves, dedupes, updates and
caps; what it never reads; when it runs (idle, every 12 messages, never mid-turn, only with the setting and a key);
Undo. No model calls: the Fast model is a scripted fake."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace as NS

import pytest

from connor import usage
from connor.hub import hub as global_hub               # the memory tools' own commands (memory.list, memory.undo)
from connor.agent import history, memory_review as mr
from connor.agent import service as agent_mod
from connor.tools.info import memory
from test_agent import _tool, core, make_agent, text_block  # noqa: F401

pytestmark = pytest.mark.asyncio


class FakeFast:
    """The Fast model: answers each call with the next scripted text and keeps what it was sent."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[dict] = []
        self.before = None                     # runs at the start of a call: a test's way to change the world mid-call

    async def create(self, **kw):
        self.calls.append(kw)
        if self.before:
            await self.before()
        text = self.replies.pop(0) if self.replies else '{"add": [], "update": []}'
        return NS(content=[NS(type="text", text=text)], usage=NS(input_tokens=900, output_tokens=40, cache_read_input_tokens=0))

    def sent(self, i=-1) -> str:
        m = self.calls[i]["messages"][0]["content"]
        return m if isinstance(m, str) else " ".join(b.get("text", "") for b in m)


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    """Which keys exist is the test's to say: never the Credential Manager of this PC."""
    from connor import secrets
    have = {"anthropic_api_key": "sk-test"}
    monkeypatch.setattr(secrets, "get", lambda name: have.get(name))
    monkeypatch.setattr(usage, "_schema_ready", False)             # this test's database has no api_usage table yet
    return have


async def agent_with(core, *replies):
    """An agent whose Fast model is FakeFast. Its own periodic caller is stopped: tests drive `tick` and `run` themselves."""
    a = await make_agent(core, [])
    a._review_task.cancel()
    fast = FakeFast(*replies)
    a._client.messages.create = fast.create
    return a, fast


async def say(a, turn_id, user, reply="Okay.", source="ui", shown=None, logged=True, heard=False):
    """What a finished turn leaves: the user's row in the log and the note for the next review."""
    if logged:
        await history.log_row(turn_id, "user", shown or user, {"source": source})
    return a.memreview.note(user, reply, source, shown, turn_id, heard)


def js(add=(), update=()):
    import json
    return json.dumps({"add": [{"fact": f, "category": "other"} for f in add], "update": [{"id": i, "fact": f} for i, f in update]})


async def facts():
    return [(r["id"], r["fact"], r["source"]) for r in await memory._q("SELECT * FROM info_memories ORDER BY id")]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


# --------------------------------------------------------------------------- what a review does
async def test_a_review_saves_new_facts_and_announces_them(core):
    a, fast = await agent_with(core, js(add=["The user's sister Jo has a beagle called Mabel.", "The user dislikes loud alarms."]))
    await say(a, "t1", "My sister Jo got a beagle, she's called Mabel")
    await say(a, "t2", "I really hate loud alarms")
    r = await a.memreview.review("test")
    assert [x["fact"] for x in r["added"]] == ["The user's sister Jo has a beagle called Mabel.", "The user dislikes loud alarms."]
    assert await facts() == [(1, "The user's sister Jo has a beagle called Mabel.", "review"),
                             (2, "The user dislikes loud alarms.", "review")]
    saved = [d for t, d in core.events if t == "memory.saved"]
    assert [(d["id"], d["source"], d["updated"]) for d in saved] == [(1, "review", False), (2, "review", False)]
    assert a.memreview.buf == []                                           # those turns are reviewed
    rows = usage.db.query_sync("SELECT source, model FROM api_usage")
    assert [(x["source"], x["model"]) for x in rows] == [("memory_review", "claude-haiku-5-5")]


async def test_the_request_has_its_static_instructions_first_and_the_chat_after(core):
    a, fast = await agent_with(core, js())
    await memory.add_fact("The user's dog is named Biscuit.", "person", "asked")
    await say(a, "t1", "my dog needs a walk")
    await say(a, "t2", "my cat does not", reply="Noted.")
    await a.memreview.review("test")
    call = fast.calls[0]
    assert call["system"] == [{"type": "text", "text": mr.INSTRUCTIONS, "cache_control": {"type": "ephemeral"}}]   # cacheable, never changes
    assert "Today:" not in mr.INSTRUCTIONS
    sent = fast.sent()
    assert "#1 The user's dog is named Biscuit." in sent and "User: my dog needs a walk" in sent
    assert "Connor: Noted." in sent and sent.index("Remembered facts") < sent.index("Conversation since")
    assert call["model"] == "claude-haiku-5-5" and call["max_tokens"] == mr.MAX_TOKENS


async def test_it_does_not_add_what_is_already_remembered(core):
    await memory.add_fact("The user's dog is named Biscuit.", "person", "asked")
    a, fast = await agent_with(core, js(add=["the user's dog is named biscuit", "The user's dog is called Biscuit.",
                                             "The user plays bass on weekends.", "The user plays bass on weekends"]))
    await say(a, "t1", "x")
    await say(a, "t2", "y")
    r = await a.memreview.review("test")
    assert [x["fact"] for x in r["added"]] == ["The user plays bass on weekends."] and r["skipped"] == 3
    assert len(await facts()) == 2


async def test_it_updates_a_fact_that_changed_and_undo_puts_it_back(core):
    await memory.add_fact("The user lives in Seattle.", "place", "asked")
    await memory.add_fact("The user likes jazz.", None, "asked")
    a, fast = await agent_with(core, js(update=[(1, "The user moved to Denver in March.")]))
    await say(a, "t1", "we moved to Denver in March")
    await say(a, "t2", "it's cold")
    r = await a.memreview.review("test")
    assert r["updated"] == [{"id": 1, "fact": "The user moved to Denver in March.", "previous": "The user lives in Seattle."}]
    assert (await facts())[0] == (1, "The user moved to Denver in March.", "review")
    ev = [d for t, d in core.events if t == "memory.saved"][0]
    assert ev["updated"] is True and ev["previous"] == "The user lives in Seattle."
    out = await global_hub.handlers["memory.undo"]({"id": 1}, None)
    assert out == {"ok": True, "restored": True}
    assert (await facts())[0] == (1, "The user lives in Seattle.", "asked")


async def test_it_ignores_updates_that_do_nothing_or_miss(core):
    await memory.add_fact("The user lives in Seattle.", None, "asked")
    await memory.add_fact("The user likes jazz.", None, "asked")
    a, fast = await agent_with(core, js(update=[(1, "The user lives in Seattle"),      # the same fact
                                                (9, "The user owns a boat."),          # no such id
                                                (1, "The user likes jazz.")]))         # says what another fact says
    await say(a, "t1", "x")
    await say(a, "t2", "y")
    r = await a.memreview.review("test")
    assert r["updated"] == [] and r["added"] == [] and r["skipped"] == 3
    assert [f[1] for f in await facts()] == ["The user lives in Seattle.", "The user likes jazz."]


async def test_it_keeps_at_most_a_few_facts_a_review(core):
    a, fast = await agent_with(core, js(add=[f"The user owns {n} unusual vintage clocks." for n in ("one", "two", "three", "four", "five")]))
    await say(a, "t1", "x")
    await say(a, "t2", "y")
    r = await a.memreview.review("test")
    assert mr.MAX_NEW == 3 and len(r["added"]) == 3 and r["skipped"] == 2 and len(await facts()) == 3


async def test_a_secret_shaped_fact_the_model_returns_is_not_kept(core):
    a, fast = await agent_with(core, js(add=["The user's wifi password is hunter2horse.", "The user's card is 4111 1111 1111 1111.",
                                             "The user likes oat milk in coffee."]))
    await say(a, "t1", "x")
    await say(a, "t2", "y")
    r = await a.memreview.review("test")
    assert [x["fact"] for x in r["added"]] == ["The user likes oat milk in coffee."] and r["skipped"] == 2


async def test_a_turn_with_a_secret_never_leaves_the_machine(core):
    a, fast = await agent_with(core, js())
    assert not await say(a, "t1", "my password is hunter2horse, remember it")
    assert not await say(a, "t2", "what's my api key?", reply="It is sk-ant-api03-abcdefghijklmnop12345.")
    assert a.memreview.buf == []
    await say(a, "t3", "I like tea")
    await say(a, "t4", "and toast")
    await a.memreview.review("test")
    sent = fast.sent()
    assert "hunter2" not in sent and "sk-ant" not in sent and "I like tea" in sent


async def test_it_reads_only_connors_own_chat(core):
    a, fast = await agent_with(core, js())
    assert await say(a, "t1", "typed in the Chat tab", source="ui")
    assert await say(a, "t2", "spoken to Connor", source="ptt", heard=True)
    assert not await say(a, "t3", "a friend wrote this on Discord", source="discord")
    assert not await say(a, "t4", "a message relayed from Hermes", source="hermes")
    assert not await say(a, "t5", "the default capture prompt", source="vr")
    assert not await say(a, "t6", "a long note from a feature", shown="Hermes finished: a task")
    assert not await say(a, "t7", "a spoken engine name alone is not enough", source="ptt")   # decided by the path, not the name
    assert [i.turn_id for i in a.memreview.buf] == ["t1", "t2"]
    await a.memreview.review("test")
    assert "Discord" not in fast.sent() and "Hermes" not in fast.sent()


@pytest.mark.parametrize("source", ["ptt", "continuous", "wake", "azure"])
async def test_a_real_spoken_turn_is_noted_whatever_the_engine_calls_itself(core, source):
    """The voice path (`AgentService._on_utterance`, what ptt, continuous, wake and a streaming engine all call) is
    what makes a turn spoken, not its source name; the source stays as the engine said it."""
    scripts = [{"text": ["Noted."], "content": [text_block("Noted.")], "stop_reason": "end_turn"}]
    a = await make_agent(core, scripts)
    await a._on_utterance(f"My sister Jo has a beagle called Mabel ({source})", {"source": source})
    await a._task
    assert [(i.user, i.reply) for i in a.memreview.buf] == [(f"My sister Jo has a beagle called Mabel ({source})", "Noted.")]
    assert [d["source"] for t, d in core.events if t == "chat.user"] == [source]            # the reply cards still read it


async def test_a_real_turn_is_noted_after_it_ends_and_a_relay_is_not(core):
    scripts = [{"text": ["Noted."], "content": [text_block("Noted.")], "stop_reason": "end_turn"} for _ in range(3)]
    a = await make_agent(core, scripts)
    await a.submit("My sister Jo has a beagle called Mabel")
    await a._task
    await a.submit("[relay] something someone else said", source="hermes", speak=False)
    await a._task
    await a.submit("a note from a feature", shown="Feature note")
    await a._task
    assert [(i.user, i.reply) for i in a.memreview.buf] == [("My sister Jo has a beagle called Mabel", "Noted.")]


async def test_a_garbled_answer_saves_nothing_and_does_not_loop(core):
    a, fast = await agent_with(core, "I think the user likes tea, but I am not sure how to format this.")
    await say(a, "t1", "x")
    await say(a, "t2", "y")
    r = await a.memreview.review("test")
    assert r["parsed"] is False and await facts() == [] and a.memreview.buf == []


async def test_a_failed_call_keeps_the_turns_and_waits(core):
    a, fast = await agent_with(core)

    async def boom():
        raise RuntimeError("network down")
    fast.before = boom
    clk = Clock()
    a.memreview = mr.MemoryReview(a, clock=clk)
    await say(a, "t1", "x")
    await say(a, "t2", "y")
    assert await a.memreview.review("test") is None and len(a.memreview.buf) == 2
    fast.before = None
    clk.t += 30
    a.memreview._last = clk.t - 1000
    assert await a.memreview.tick() is None and len(fast.calls) == 1        # held off for a while
    clk.t += mr.RETRY_S
    assert (await a.memreview.tick())["added"] == [] and len(fast.calls) == 2


# --------------------------------------------------------------------------- messages the user deleted
async def test_a_deleted_message_is_not_reviewed(core):
    a, fast = await agent_with(core, js(add=["The user likes oat milk in coffee."]))
    await say(a, "t1", "I like oat milk in coffee")
    await say(a, "t2", "this one I took back", )
    history.db.execute_sync("DELETE FROM chat_log WHERE turn_id='t2'")
    await a.memreview.review("test")
    assert "took back" not in fast.sent() and "oat milk" in fast.sent()
    await say(a, "t3", "another one")
    history.db.execute_sync("DELETE FROM chat_log WHERE turn_id IN ('t3')")
    assert await a.memreview.review("test") is None and len(fast.calls) == 1        # nothing left to review


async def test_a_message_deleted_during_the_call_means_nothing_is_kept(core):
    a, fast = await agent_with(core, js(add=["The user likes oat milk in coffee."]))
    await say(a, "t1", "I like oat milk in coffee")
    await say(a, "t2", "and I take it back")

    async def delete_one():
        history.db.execute_sync("DELETE FROM chat_log WHERE turn_id='t2'")
    fast.before = delete_one
    r = await a.memreview.review("test")
    assert r["added"] == [] and await facts() == []


# --------------------------------------------------------------------------- when it runs
async def test_the_setting_turns_it_all_off(core):
    a, fast = await agent_with(core, js(add=["The user likes oat milk in coffee."]))
    core.settings.update({"general": {"remember_on_its_own": False}})
    assert not await say(a, "t1", "x")
    assert await a.memreview.tick() is None and fast.calls == [] and a.memreview.buf == []
    core.settings.update({"general": {"remember_on_its_own": True}})
    await say(a, "t2", "x")
    await say(a, "t3", "y")
    a.memreview._last -= 1000
    assert (await a.memreview.tick())["added"] and len(fast.calls) == 1
    core.settings.update({"general": {"remember_on_its_own": False}})
    await say(a, "t4", "z")
    assert a.memreview.buf == []                                                    # off: nothing is even kept for later


async def test_no_key_for_the_fast_model_means_no_review(core):
    a, fast = await agent_with(core, js(add=["The user likes oat milk in coffee."]))
    a.client = lambda model=None: None                                              # the Fast model has no key
    await say(a, "t1", "x")
    await say(a, "t2", "y")
    assert await a.memreview.review("test") is None and fast.calls == []
    assert len(a.memreview.buf) == 2                                                # kept for when there is a key


async def test_the_tab_is_told_whether_the_fast_model_has_a_key(core, _keys):
    a, fast = await agent_with(core)
    assert (await a.memreview.status())["available"] is True
    _keys.clear()
    assert (await core.hub.handlers["memory.auto"]({}, None))["available"] is False
    core.settings.update({"llm": {"fast_provider": "ollama", "fast_model": "llama3"}})     # a local server needs no key
    assert (await a.memreview.status())["available"] is True


async def test_it_never_runs_while_the_user_is_mid_turn(core):
    a, fast = await agent_with(core, js())
    await say(a, "t1", "x")
    await say(a, "t2", "y")
    a.memreview._last -= 10_000                                                     # long quiet by the clock
    gate = asyncio.Event()
    a._task = asyncio.create_task(gate.wait())                                      # Connor is answering
    assert a.memreview.due() == "idle" and await a.memreview.tick() is None and fast.calls == []
    gate.set()
    await a._task
    for key in ("speaking", "thinking"):
        core.hub.state[key] = True
        a.memreview._last -= 10_000
        assert await a.memreview.tick() is None and fast.calls == [], key
        core.hub.state[key] = False
    core.hub.state["hearing"] = True                                                # the user is talking
    a.memreview._last -= 10_000
    assert await a.memreview.tick() is None and fast.calls == []
    core.hub.state["hearing"] = False
    a.memreview._last -= 10_000
    assert await a.memreview.tick() is not None and len(fast.calls) == 1


async def test_a_busy_moment_restarts_the_quiet_count(core):
    a, fast = await agent_with(core, js())
    clk = Clock()
    a.memreview = mr.MemoryReview(a, clock=clk)
    await say(a, "t1", "x")
    await say(a, "t2", "y")
    clk.t += mr.IDLE_S + 1
    core.hub.state["speaking"] = True
    assert await a.memreview.tick() is None                                         # still speaking: quiet starts now
    core.hub.state["speaking"] = False
    clk.t += mr.IDLE_S - 5
    assert await a.memreview.tick() is None and fast.calls == []
    clk.t += 10
    assert await a.memreview.tick() is not None


async def test_the_idle_trigger_fires_on_the_real_periodic_caller(core):
    """The caller is `run()`, the loop the agent starts: its sleeps and the clock are the test's own."""
    a, fast = await agent_with(core, js(add=["The user likes oat milk in coffee."]))
    clk = Clock()
    rv = a.memreview = mr.MemoryReview(a, clock=clk)
    ticked, steps = asyncio.Event(), asyncio.Queue()
    waits = []

    async def sleep(s):
        waits.append(s)
        ticked.set()                                       # the tick before this wait is over
        await steps.get()

    rv._sleep = sleep
    runner = asyncio.create_task(rv.run())

    async def later(seconds):
        """Time passes, then the caller looks once."""
        ticked.clear()
        clk.t += seconds
        steps.put_nowait(1)
        await asyncio.wait_for(ticked.wait(), 5)

    await ticked.wait()                                    # it is waiting for its first look
    await say(a, "t1", "I like oat milk in coffee")
    await say(a, "t2", "and toast with jam")
    await later(mr.POLL_S)
    assert fast.calls == []                                # two messages, but not quiet for long yet
    await later(mr.IDLE_S - 60)
    assert fast.calls == []                                # nearly 3 minutes
    await later(61)
    assert len(fast.calls) == 1                            # past 3 minutes of quiet: one review
    assert [f[1] for f in await facts()] == ["The user likes oat milk in coffee."]
    await later(10 * mr.IDLE_S)
    assert len(fast.calls) == 1 and set(waits) == {mr.POLL_S}      # nothing new to review: no second call
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner


async def test_one_lone_message_waits_for_the_next_conversation(core):
    a, fast = await agent_with(core, js())
    clk = Clock()
    a.memreview = mr.MemoryReview(a, clock=clk)
    await say(a, "t1", "hello there")
    clk.t += 10 * mr.IDLE_S
    assert await a.memreview.tick() is None and fast.calls == [] and len(a.memreview.buf) == 1


async def test_twelve_messages_trigger_a_review_without_a_pause(core):
    a, fast = await agent_with(core, js())
    clk = Clock()
    a.memreview = mr.MemoryReview(a, clock=clk)
    for i in range(mr.EVERY_TURNS - 1):
        await say(a, f"t{i}", f"message {i}")
    assert await a.memreview.tick() is None and fast.calls == []
    await say(a, "t99", "the twelfth")
    r = await a.memreview.tick()
    assert r["why"] == "turns" and r["turns"] == mr.EVERY_TURNS and len(fast.calls) == 1


async def test_old_turns_are_dropped_not_reviewed(core):
    a, fast = await agent_with(core, js())
    now = [time.time()]
    a.memreview = mr.MemoryReview(a, wall=lambda: now[0])
    await say(a, "t1", "x")
    await say(a, "t2", "y")
    now[0] += mr.MAX_AGE_S + 5
    assert a.memreview.due() is None and a.memreview.buf == []


async def test_agent_start_runs_the_periodic_caller_and_stop_ends_it(core):
    a = await make_agent(core, [])
    assert a._review_task is not None and not a._review_task.done()
    task = a._review_task
    await a.stop()
    assert task.done() and a._review_task is None


# --------------------------------------------------------------------------- Undo and the cost line
async def test_undo_takes_back_what_the_review_added(core):
    a, fast = await agent_with(core, js(add=["The user likes oat milk in coffee.", "The user dislikes loud alarms."]))
    await say(a, "t1", "x")
    await say(a, "t2", "y")
    await a.memreview.review("test")
    first = [d for t, d in core.events if t == "memory.saved"][0]
    assert (await global_hub.handlers["memory.undo"]({"id": first["id"]}, None)) == {"ok": True, "restored": False}
    assert [f[1] for f in await facts()] == ["The user dislikes loud alarms."]


async def test_the_cost_line_comes_from_the_fast_models_list_price(core):
    a, fast = await agent_with(core)
    await memory.add_fact("The user's dog is named Biscuit.", None, "asked")
    st = await core.hub.handlers["memory.auto"]({}, None)
    assert st["enabled"] is True and st["model"] == "claude-haiku-5-5" and st["provider"] == "Anthropic"
    inp, out = st["tokens_in"], st["tokens_out"]
    p_in, _, _, p_out = usage.PRICES["claude-haiku-5-5"]
    assert st["cost_usd"] == pytest.approx((inp * p_in + out * p_out) / 1e6)       # tokens at the list price, nothing else
    assert 0.0001 < st["cost_usd"] < 0.001 and (st["idle_s"], st["every_turns"], st["max_new"]) == (180, 12, 3)
    # a bigger memory costs a little more
    for n in range(40):
        await memory.add_fact(f"The user knows a person called Person{n} who lives in Town{n}.", None, "asked")
    assert (await core.hub.handlers["memory.auto"]({}, None))["cost_usd"] > st["cost_usd"]
    core.settings.update({"general": {"remember_on_its_own": False}})
    assert (await core.hub.handlers["memory.auto"]({}, None))["enabled"] is False
    core.settings.update({"llm": {"fast_provider": "ollama", "fast_model": "llama3"}})        # a local model: no list price
    st = await core.hub.handlers["memory.auto"]({}, None)
    assert st["cost_usd"] is None


# --------------------------------------------------------------------------- the answer parser
async def test_the_parser_is_tolerant_but_not_credulous():
    p = mr.parse
    assert p('{"add": [{"fact": "A", "category": "x"}], "update": [{"id": 3, "fact": "B"}]}') == \
        {"add": [{"fact": "A", "category": "x"}], "update": [{"id": 3, "fact": "B", "category": ""}]}
    assert p('```json\n{"add": [{"fact": "A"}]}\n```')["add"] == [{"fact": "A", "category": ""}]
    assert p('Here you go: {"add": [], "update": []} Hope that helps!') == {"add": [], "update": []}
    assert p('["A sentence.", {"fact": "Another."}]')["add"] == [{"fact": "A sentence.", "category": ""}, {"fact": "Another.", "category": ""}]
    assert p('{"new": ["Plain string fact."]}')["add"] == [{"fact": "Plain string fact.", "category": ""}]
    assert p('{"update": [{"id": "x", "fact": "no id"}, {"id": "4", "fact": "string id"}]}')["update"] == \
        [{"id": 4, "fact": "string id", "category": ""}]
    for nothing in ("", "nothing", "None.", "[]", "{}", "No"):
        assert p(nothing) == {"add": [], "update": []}
    for garbled in ("The user likes tea.", "{not json", '{"add": "A"}x}'):
        assert p(garbled) in (None, {"add": [], "update": []})
    assert p("The user likes tea.") is None
