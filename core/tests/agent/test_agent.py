"""Agent turn loop tests with a scripted fake Anthropic client (no network)."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace as NS

import pytest

from connor import db as dbmod
from connor.agent import service as agent_mod
from connor.agent.prompts import classify_yes_no
from connor.config import SettingsStore
from connor.hub import Hub
from connor.tools.base import ToolResult, registry, tool


# --------------------------------------------------------------------------- fakes
class FakeStream:
    def __init__(self, script):
        self.script = script  # dict(text=[...], content=[...], stop_reason=..., delay=float)

    async def __aenter__(self):
        if self.script.get("raises"):
            raise self.script["raises"]
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for block in self.script["content"]:
            if block.type in ("tool_use", "server_tool_use"):
                yield NS(type="content_block_start", content_block=block)
        for t in self.script.get("text", []):
            await asyncio.sleep(self.script.get("delay", 0))
            yield NS(type="text", text=t)
        if "cost" in self.script:              # a gateway reports it on the event with the final usage
            yield NS(type="message_delta", usage=NS(output_tokens=5, cost=self.script["cost"]))

    async def get_final_message(self):
        return NS(content=self.script["content"], stop_reason=self.script["stop_reason"],
                  usage=NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=0))


class FakeMessages:
    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.calls = []

    def stream(self, **kw):
        self.calls.append(kw)
        return FakeStream(self.scripts.pop(0))


class FakeReply:
    def __init__(self):
        self.text = ""
        self.closed = False

    def feed(self, d):
        self.text += d

    async def close(self):
        self.closed = True


class FakeVoice:
    def __init__(self):
        self.replies = []
        self.said = []
        self.stops = 0
        self.cb = None

    def on_utterance(self, cb):
        self.cb = cb

    def open_reply(self, turn_id):
        r = FakeReply()
        self.replies.append(r)
        return r

    async def say(self, text):
        self.said.append(text)

    async def stop_speaking(self, keep_thinking=False):
        self.stops += 1
        self.kept_thinking = keep_thinking


class FakeCore:
    def __init__(self, tmp_path):
        self.hub = Hub()
        self.hub.bind_loop(asyncio.get_running_loop())
        self.settings = SettingsStore(tmp_path / "settings.json")
        self.services = {}
        self.events = []
        self.hub.on_event(lambda t, d: self.events.append((t, d)))

    def file_url(self, p):
        return f"file:///{p}"


def text_block(t):
    return NS(type="text", text=t, citations=None)


@pytest.fixture
async def core(tmp_path, monkeypatch):
    monkeypatch.setattr(dbmod.db, "path", tmp_path / "t.sqlite3")
    monkeypatch.setattr(dbmod.db, "_conn", None)
    c = FakeCore(tmp_path)
    c.services["voice"] = FakeVoice()
    yield c
    await dbmod.db.stop()


@pytest.fixture(autouse=True)
def _tool():
    @tool("echo_test", "test tool", {"type": "object", "properties": {"x": {"type": "string"}},
                                     "required": ["x"]})
    async def echo_test(ctx, x):
        return ToolResult.text(f"echo:{x}")
    yield
    registry.tools.pop("echo_test", None)


async def make_agent(core, scripts):
    a = agent_mod.AgentService(core)
    await a.start()
    a._client = NS(messages=FakeMessages(scripts))
    return a


# --------------------------------------------------------------------------- tests
async def test_simple_turn_streams_and_speaks(core):
    a = await make_agent(core, [{"text": ["Hello ", "there."], "content": [text_block("Hello there.")],
                                 "stop_reason": "end_turn"}])
    await a.submit("hi")
    await a._task
    types = [t for t, _ in core.events]
    assert "chat.user" in types and "chat.done" in types
    deltas = "".join(d["text"] for t, d in core.events if t == "chat.delta")
    assert deltas == "Hello there."
    v = core.services["voice"]
    assert v.replies[0].text == "Hello there." and v.replies[0].closed
    assert len(a.turns) == 1 and a.turns[0][1]["content"][0]["text"] == "Hello there."


async def test_an_earlier_turn_says_when_it_was_said_so_an_old_time_isnt_corrected(core, monkeypatch):
    """A reply that gave the time ("it's 3:18") must not read as a mistake hours later: the stored turn
    carries when it was said, and the next request sends exactly that, unchanged."""
    a = await make_agent(core, [{"text": ["It's 3:18."], "content": [text_block("It's 3:18.")], "stop_reason": "end_turn"},
                                {"text": ["Done."], "content": [text_block("Done.")], "stop_reason": "end_turn"}])
    import datetime as dt
    at = dt.datetime(2026, 11, 15, 3, 18).timestamp()
    monkeypatch.setattr(agent_mod.time, "time", lambda: at)
    await a.submit("what time is it")
    await a._task
    note = a.turns[0][0]["content"][-1]["text"]
    assert note == agent_mod.said_at(at) and "3:18 AM" in note and "15 Nov" in note
    assert a.turns[0][0]["content"][0]["text"] == "what time is it"            # the words stay first, as they were
    monkeypatch.setattr(agent_mod.time, "time", lambda: at + 5 * 3600)
    await a.submit("something else")
    await a._task
    sent = a._client.messages.calls[-1]["messages"]
    assert any(b.get("text") == note for b in sent[0]["content"])              # history reaches the model stamped
    system = " ".join(b["text"] for b in a._client.messages.calls[-1]["system"])
    assert "[said ...]" in system and "never correct it" in system


@pytest.mark.parametrize("speak,tts,spoken", [(True, True, True), (False, True, False), (True, False, False)])
async def test_chat_user_says_whether_the_turn_is_spoken(core, speak, tts, spoken):
    """The reply card needs this: `hermes` is a spoken result or a silent relay."""
    core.settings.update({"tts": {"enabled": tts}})
    a = await make_agent(core, [{"text": ["Hi."], "content": [text_block("Hi.")], "stop_reason": "end_turn"}])
    await a.submit("hi", source="hermes", speak=speak)
    await a._task
    assert [d["spoken"] for t, d in core.events if t == "chat.user"] == [spoken]
    assert bool(core.services["voice"].replies) is spoken


async def test_tool_loop(core):
    tu = NS(type="tool_use", id="tu1", name="echo_test", input={"x": "abc"})
    a = await make_agent(core, [
        {"text": [], "content": [tu], "stop_reason": "tool_use"},
        {"text": ["Done."], "content": [text_block("Done.")], "stop_reason": "end_turn"},
    ])
    await a.submit("use the tool")
    await a._task
    calls = a._client.messages.calls
    assert len(calls) == 2
    last_user = calls[1]["messages"][-1]
    assert last_user["role"] == "user"
    assert last_user["content"][0]["type"] == "tool_result"
    assert last_user["content"][0]["content"][0]["text"] == "echo:abc"
    tool_events = [d for t, d in core.events if t == "chat.tool"]
    assert tool_events[-1]["status"] == "done"
    assert "echo_test" in a.turns[0][1]["content"][0]["text"]


async def test_barge_in_cancels_previous_turn(core):
    a = await make_agent(core, [
        {"text": ["one ", "two ", "three"], "content": [text_block("one two three")],
         "stop_reason": "end_turn", "delay": 0.2},
        {"text": ["New."], "content": [text_block("New.")], "stop_reason": "end_turn"},
    ])
    await a.submit("first")
    async with asyncio.timeout(10):
        while not a._client.messages.calls:     # the first turn is streaming, however long that took
            await asyncio.sleep(0.005)
    await a.submit("second")
    await a._task
    done = [d for t, d in core.events if t == "chat.done"]
    assert done[0].get("interrupted") is True
    assert done[-1]["text"] == "New."
    assert "(interrupted)" in a.turns[0][1]["content"][0]["text"]


async def test_a_turn_keeps_the_thinking_sound_and_the_stop_button_ends_it(core):
    a = await make_agent(core, [{"text": ["Hi."], "content": [text_block("Hi.")], "stop_reason": "end_turn"}])
    await a.submit("hello")
    assert core.services["voice"].kept_thinking is True
    await a._task
    await core.hub.handlers["chat.cancel"]({}, None)
    assert core.services["voice"].kept_thinking is False


async def test_fast_effort_applies_when_fast_and_smart_are_the_same_model(core, monkeypatch):
    """The effort was chosen by comparing model names, so with one model for both, Fast never applied."""
    core.settings.update({"llm": {"fast_model": "claude-haiku-5-5", "smart_model": "claude-haiku-5-5",
                                  "fast_effort": "low", "smart_effort": "high"}})
    seen = []
    monkeypatch.setattr(agent_mod.llm, "effort_for", lambda model, effort: seen.append(effort) or None)
    a = await make_agent(core, [{"text": ["Hi."], "content": [text_block("Hi.")], "stop_reason": "end_turn"}])
    await a.submit("hello")
    await a._task
    assert seen == ["low"]


def _spec(smart=False, category="misc"):
    return NS(smart=smart, category=category)


@pytest.mark.parametrize("vision,pc,spec,want", [
    (True, False, _spec("vision", "pc"), True),      # a screenshot follows the vision box...
    (False, True, _spec("vision", "pc"), False),     # ...and not the PC box, though it's a PC tool
    (False, True, _spec("vision", "info"), False),
    (False, True, _spec(True, "pc"), True),          # the shell follows the PC box...
    (True, False, _spec(True, "pc"), False),         # ...and not the vision box
    (False, True, _spec(False, "pc"), True),         # any PC-control tool counts
    (True, False, _spec(False, "pc"), False),
    (True, True, _spec(False, "info"), False),       # an ordinary tool never moves the turn
    (True, False, _spec(True, "misc"), True),        # a user module's smart tool: either box
    (False, True, _spec(True, "misc"), True),
    (False, False, _spec(True, "misc"), False),
    (True, True, None, False),                       # a server tool has no spec
])
def test_each_routing_box_answers_for_its_own_tools(vision, pc, spec, want):
    cfg = NS(route_vision_to_smart=vision, route_pc_tasks_to_smart=pc)
    assert agent_mod._routes_to_smart(spec, cfg) is want


def test_builtin_tools_say_which_box_they_follow():
    from connor.tools import load_all
    load_all()
    for name in ("look_at_capture", "screenshot_desktop", "screenshot_window", "vr_capture_view"):
        assert registry.tools[name].smart == "vision", name
    assert registry.tools["run_powershell"].category == "pc"


async def test_pc_box_does_not_move_a_screenshot_turn(core):
    """Routing is one Advanced choice: Nothing leaves a screenshot turn on Fast, whatever else is set."""
    core.settings.update({"llm": {"fast_model": "claude-haiku-5-5", "smart_model": "claude-sonnet-5-5",
                                  "route_to_smart": "never"}})

    @tool("shot_test", "test tool", {"type": "object", "properties": {}}, smart="vision", category="pc")
    async def shot_test(ctx):
        return ToolResult.text("shot")
    tu = NS(type="tool_use", id="tu1", name="shot_test", input={})
    try:
        a = await make_agent(core, [
            {"text": [], "content": [tu], "stop_reason": "tool_use"},
            {"text": ["Done."], "content": [text_block("Done.")], "stop_reason": "end_turn"},
        ])
        await a.submit("look")
        await a._task
        assert [c["model"] for c in a._client.messages.calls] == ["claude-haiku-5-5"] * 2
    finally:
        registry.tools.pop("shot_test", None)


async def test_vision_box_moves_a_screenshot_turn(core):
    core.settings.update({"llm": {"fast_model": "claude-haiku-5-5", "smart_model": "claude-sonnet-5-5",
                                  "route_to_smart": "captures"}})

    @tool("shot_test", "test tool", {"type": "object", "properties": {}}, smart="vision", category="pc")
    async def shot_test(ctx):
        return ToolResult.text("shot")
    tu = NS(type="tool_use", id="tu1", name="shot_test", input={})
    try:
        a = await make_agent(core, [
            {"text": [], "content": [tu], "stop_reason": "tool_use"},
            {"text": ["Done."], "content": [text_block("Done.")], "stop_reason": "end_turn"},
        ])
        a.client = lambda model: a._client
        await a.submit("look")
        await a._task
        assert [c["model"] for c in a._client.messages.calls] == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    finally:
        registry.tools.pop("shot_test", None)


async def test_shown_text_is_what_the_chat_sees_and_the_model_gets_the_whole_note(core):
    a = await make_agent(core, [{"text": ["Sent."], "content": [text_block("Sent.")], "stop_reason": "end_turn"}])
    await a.submit("a long note with the full result", source="hermes", shown="Hermes finished")
    await a._task
    assert [d["text"] for t, d in core.events if t == "chat.user"] == ["Hermes finished"]
    sent = a._client.messages.calls[0]["messages"][-1]["content"]
    assert any("a long note with the full result" in b.get("text", "") for b in sent)
    assert "a long note with the full result" in a.turns[0][0]["content"][0]["text"]   # later turns know it


async def test_talking_over_a_turn_before_the_model_is_reached_still_ends_it(core, monkeypatch):
    """Cancelled while setting up (here: the SDK still loading): the request used to vanish, with
    no chat.done and nothing in history."""
    a = await make_agent(core, [{"text": ["New."], "content": [text_block("New.")], "stop_reason": "end_turn"}])
    real_sdk = agent_mod._sdk

    def slow_sdk():
        time.sleep(0.3)
        return real_sdk()

    monkeypatch.setattr(agent_mod, "_sdk", slow_sdk)
    first = await a.submit("first")
    await asyncio.sleep(0.05)
    monkeypatch.setattr(agent_mod, "_sdk", real_sdk)
    second = await a.submit("second")
    await a._task
    done = {d["turn_id"]: d for t, d in core.events if t == "chat.done"}
    assert done[first].get("interrupted") is True and done[first]["text"] == ""
    assert done[second]["text"] == "New."
    assert [d["turn_id"] for t, d in core.events if t == "chat.user"] == [first, second]
    assert a.turns[0][0]["content"][0]["text"] == "first"
    assert "(interrupted)" in a.turns[0][1]["content"][0]["text"]
    assert core.hub.state.get("thinking") is False


async def test_no_api_key_fails_gracefully(core, monkeypatch):
    monkeypatch.setattr(agent_mod.secrets, "get", lambda name: None)
    a = agent_mod.AgentService(core)
    await a.start()
    await a.submit("hi")
    await a._task
    err = [d for t, d in core.events if t == "chat.error"]
    assert err and "API key" in err[0]["error"]
    assert "Keys tab" in err[0]["error"] and "General tab" in err[0]["error"] and "not only Anthropic" in err[0]["error"]


async def test_voice_yes_resolves_confirm(core):
    a = await make_agent(core, [])
    fut = asyncio.create_task(core.hub.confirm("Send?", "To: Bob"))
    await asyncio.sleep(0.01)
    await core.services["voice"].cb("Yes, send it.", {"source": "ptt"})
    assert await fut is True


async def test_effort_setting_is_sent(core):
    core.settings.update({"llm": {"fast_effort": "low"}})
    a = await make_agent(core, [{"text": ["ok"], "content": [text_block("ok")], "stop_reason": "end_turn"}])
    await a.submit("hi")
    await a._task
    call = a._client.messages.calls[0]
    assert call["output_config"] == {"effort": "low"}


async def test_default_effort_sends_nothing(core):
    a = await make_agent(core, [{"text": ["ok"], "content": [text_block("ok")], "stop_reason": "end_turn"}])
    await a.submit("hi")
    await a._task
    assert "output_config" not in a._client.messages.calls[0]


async def test_tool_search_defers_rare_tools(core):
    a = await make_agent(core, [])
    tools = a._tool_params(core.settings.s, "claude-haiku-5-5")
    by = {t["name"]: t for t in tools}
    assert by["echo_test"].get("defer_loading") is True              # not in EAGER_TOOLS
    assert "tool_search_tool_bm25" in by
    assert by["web_search"]["max_uses"] == 2
    cached = [t for t in tools if "cache_control" in t]
    assert len(cached) == 1 and not cached[0].get("defer_loading")


async def test_deepseek_tool_params(core):
    a = await make_agent(core, [])
    tools = a._tool_params(core.settings.s, "deepseek-flash")
    names = {t["name"] for t in tools}
    assert "tool_search_tool_bm25" not in names and "web_fetch" not in names
    assert next(t for t in tools if t["name"] == "web_search")["type"] == "web_search_20250305"
    assert not any(t.get("defer_loading") for t in tools)


async def test_deepseek_missing_key(core, monkeypatch):
    monkeypatch.setattr(agent_mod.llm.secrets, "get", lambda name: None)
    core.settings.update({"llm": {"fast_provider": "deepseek", "fast_model": "deepseek-flash"}})
    a = agent_mod.AgentService(core)
    await a.start()
    await a.submit("hi")
    await a._task
    err = [d for t, d in core.events if t == "chat.error"][0]["error"]
    assert "DeepSeek" in err


# --------------------------------------------------------------------------- providers
OK_TURN = {"text": ["ok"], "content": [text_block("ok")], "stop_reason": "end_turn"}


def bad_request(message):
    import anthropic
    import httpx2
    return anthropic.BadRequestError(message, response=httpx2.Response(400, request=httpx2.Request("POST", "http://x")), body=None)


async def provider_agent(core, scripts, pid, model):
    core.settings.update({"llm": {"fast_provider": pid, "fast_model": model, "smart_provider": pid, "smart_model": model}})
    a = await make_agent(core, scripts)
    a.client = lambda m=None: a._client
    return a


@pytest.mark.parametrize("pid", ["opencode_go", "opencode_zen", "kimi", "minimax", "ollama", "lmstudio"])
async def test_a_provider_without_tool_search_or_web_gets_the_everyday_tools_and_no_server_tools(core, pid):
    """Its own tool search is Connor's (agent/local_search.py, tests/agent/test_local_search.py): the deferred
    tools aren't sent until found, and none carries a server-side flag or tool."""
    a = await make_agent(core, [])
    tools = a._tool_params(core.settings.s, agent_mod.llm.ref(pid, "some-model"))
    assert not any(t.get("defer_loading") for t in tools)
    assert not any(t.get("name") in ("tool_search_tool_bm25", "web_search", "web_fetch") for t in tools)
    assert "echo_test" not in {t.get("name") for t in tools} and tools[-1]["name"] == "tool_search"
    assert "echo_test" in {t.get("name") for t in a._tool_params(core.settings.s, agent_mod.llm.ref(pid, "some-model"), ["echo_test"])}


async def test_openrouter_sends_portable_tool_search_and_its_own_web_tools(core):
    a = await provider_agent(core, [dict(OK_TURN)], "openrouter", "vendor/model")
    await a.submit("hi")
    await a._task
    call = a._client.messages.calls[0]
    by_type = {t.get("type"): t for t in call["tools"]}
    assert call["extra_body"]["deferred_tools"]["profile"] == "portable"
    assert "tool_search_tool_bm25_20251119" in by_type and "web_search_20260209" in by_type and "openrouter:web_fetch" in by_type
    echo = next(t for t in call["tools"] if t.get("name") == "echo_test")
    assert echo["defer_loading"] is True
    assert "cache_control" not in by_type["openrouter:web_fetch"]      # its schema has no such field


async def test_anthropic_requests_are_as_they_were(core):
    a = await make_agent(core, [dict(OK_TURN)])
    await a.submit("hi")
    await a._task
    call = a._client.messages.calls[0]
    assert "extra_body" not in call and call["model"] == "claude-haiku-5-5"
    types = [t.get("type") for t in call["tools"]]
    assert "web_search_20260318" in types and "web_fetch_20260318" in types and "tool_search_tool_bm25_20251119" in types


async def test_a_local_server_gets_no_cache_control_anywhere(core):
    a = await provider_agent(core, [dict(OK_TURN)], "ollama", "local-model")
    await a.submit("hi")
    await a._task
    call = a._client.messages.calls[0]
    assert "cache_control" not in json.dumps([call["tools"], call["system"], call["messages"]], default=str)


def forbidden(message):
    import anthropic
    import httpx2
    return anthropic.PermissionDeniedError(message, response=httpx2.Response(403, request=httpx2.Request("POST", "http://x")), body=None)


DEFERRED_403 = ("Deferred-tool protocol is unavailable for this workspace. (request_id: gen-1, "
                "path: /api/v1/messages, type: permission_error)")


def tool_names(call):
    return [t.get("name") or t.get("type") for t in call["tools"]]


async def test_rejected_tool_search_falls_back_to_connors_own_for_that_provider_only(core):
    """A 400 in the old wording: the provider's server-side search goes, Connor's own search takes over."""
    a = await provider_agent(core, [{**OK_TURN, "raises": bad_request("deferred_tools is not supported")}, dict(OK_TURN)], "openrouter", "vendor/model")
    await a.submit("hi")
    await a._task
    calls = a._client.messages.calls
    assert len(calls) == 2 and "extra_body" in calls[0] and "extra_body" not in calls[1]
    assert not any(t.get("defer_loading") for t in calls[1]["tools"])
    assert tool_names(calls[1])[-1] == "tool_search" and "echo_test" not in tool_names(calls[1])
    assert a._portable_refused == {"openrouter"} and a._tool_search_failed == set()
    assert any(t.get("defer_loading") for t in a._tool_params(core.settings.s, agent_mod.llm.ref("anthropic", "claude-haiku-5-5")))


async def test_a_403_that_refuses_the_deferred_tool_protocol_falls_back_to_connors_own_search(core, caplog):
    """OpenRouter refuses `deferred_tools` per workspace with a 403 permission_error."""
    a = await provider_agent(core, [{**OK_TURN, "raises": forbidden(DEFERRED_403)}, dict(OK_TURN), dict(OK_TURN)], "openrouter", "vendor/model")
    with caplog.at_level("WARNING"):
        await a.submit("hi")
        await a._task
        await a.submit("again")
        await a._task
    calls = a._client.messages.calls
    assert len(calls) == 3                                     # 403, the retry, then the next turn: no second 403
    assert "extra_body" in calls[0] and tool_names(calls[0])[-1] == "tool_search_tool_bm25"
    for c in calls[1:]:
        assert "extra_body" not in c and tool_names(c)[-1] == "tool_search" and "echo_test" not in tool_names(c)
        assert not any(t.get("defer_loading") for t in c["tools"])
    assert not [d for t, d in core.events if t == "chat.error"]
    assert a._portable_refused == {"openrouter"} and a._tool_search_failed == set()
    warned = [r.getMessage() for r in caplog.records if "openrouter" in r.getMessage() and "tool search" in r.getMessage()]
    assert len(warned) == 1


async def test_a_second_refusal_of_tool_search_sends_every_tool(core):
    """The local search itself refused (the old safety net): all tools, as before."""
    a = await provider_agent(core, [{**OK_TURN, "raises": forbidden(DEFERRED_403)},
                                    {**OK_TURN, "raises": bad_request("tools.9.tool_search: unknown")}, dict(OK_TURN)],
                             "openrouter", "vendor/model")
    await a.submit("hi")
    await a._task
    calls = a._client.messages.calls
    assert len(calls) == 3 and "tool_search" not in tool_names(calls[2]) and "echo_test" in tool_names(calls[2])
    assert a._tool_search_failed == {"openrouter"} and not [d for t, d in core.events if t == "chat.error"]


@pytest.mark.parametrize("message", ["Key limit exceeded (monthly limit).", "Your input was flagged by moderation.",
                                     "Web search is unavailable for this workspace."])
async def test_an_unrelated_403_is_not_swallowed(core, message):
    a = await provider_agent(core, [{**OK_TURN, "raises": forbidden(message)}, dict(OK_TURN)], "openrouter", "vendor/model")
    await a.submit("hi")
    await a._task
    assert len(a._client.messages.calls) == 1
    err = [d for t, d in core.events if t == "chat.error"][0]
    assert "OpenRouter" in err["error"] and a._portable_refused == set() and a._tool_search_failed == set()


async def test_rejected_server_tools_step_down_then_go(core):
    scripts = [{**OK_TURN, "raises": bad_request("web_search version not known")},
               {**OK_TURN, "raises": bad_request("web_search version not known")}, dict(OK_TURN)]
    a = await provider_agent(core, scripts, "openrouter", "vendor/model")
    a._tool_search_failed.add("openrouter")       # one thing at a time
    await a.submit("hi")
    await a._task
    calls = a._client.messages.calls
    types = [{t.get("type") for t in c["tools"]} for c in calls]
    assert "web_search_20260209" in types[0] and "web_search_20250305" in types[1]
    assert not any(str(t).startswith("web_search") for t in types[2])
    assert not [d for t, d in core.events if t == "chat.error"]
    assert a._server_tools_idx == {"openrouter": 2}


async def test_a_rejected_effort_is_left_out_for_that_provider(core):
    core.settings.update({"llm": {"fast_effort": "low"}})
    a = await provider_agent(core, [{**OK_TURN, "raises": bad_request("output_config.effort: unknown field")}, dict(OK_TURN)], "opencode_zen", "some-model")
    core.settings.update({"llm": {"fast_effort": "low"}})
    await a.submit("hi")
    await a._task
    calls = a._client.messages.calls
    assert calls[0]["output_config"] == {"effort": "low"} and "output_config" not in calls[1]


async def test_another_bad_request_still_fails_and_keeps_the_key_out(core):
    a = await provider_agent(core, [{**OK_TURN, "raises": bad_request("prompt too long, key sk-or-v1-abcdef0123456789")}], "openrouter", "vendor/model")
    await a.submit("hi")
    await a._task
    err = [d for t, d in core.events if t == "chat.error"][0]
    assert "OpenRouter" in err["error"] and "sk-or-v1-abcdef" not in err["detail"]


@pytest.mark.parametrize("cls,status,words", [
    ("AuthenticationError", 401, "OpenRouter API key was rejected"), ("NotFoundError", 404, "OpenRouter doesn't offer"),
    ("RateLimitError", 429, "OpenRouter is rate limiting"), ("InternalServerError", 500, "OpenRouter returned an error")])
async def test_errors_name_the_provider(core, cls, status, words):
    import anthropic
    import httpx2
    e = getattr(anthropic, cls)("no", response=httpx2.Response(status, request=httpx2.Request("POST", "http://x")), body=None)
    a = await provider_agent(core, [{**OK_TURN, "raises": e}], "openrouter", "vendor/model")
    await a.submit("hi")
    await a._task
    err = [d for t, d in core.events if t == "chat.error"][0]["error"]
    assert words in err and "Anthropic" not in err


async def test_a_lost_connection_names_the_provider_and_what_to_check(core):
    import anthropic
    import httpx2
    e = anthropic.APIConnectionError(request=httpx2.Request("POST", "http://x"))
    a = await provider_agent(core, [{**OK_TURN, "raises": e}], "lmstudio", "local")
    await a.submit("hi")
    await a._task
    err = [d for t, d in core.events if t == "chat.error"][0]["error"]
    assert "LM Studio" in err and "server is running" in err and "Anthropic" not in err


async def test_the_cost_a_gateway_reports_is_what_gets_recorded(core, monkeypatch):
    seen = []
    monkeypatch.setattr(agent_mod.usage_mod, "record", lambda *a: seen.append(a))
    a = await provider_agent(core, [{**OK_TURN, "cost": 0.0042}], "openrouter", "vendor/model")
    await a.submit("hi")
    await a._task
    assert seen[0][0] == "agent" and seen[0][1].provider == "openrouter" and seen[0][3] == 0.0042


async def test_the_move_to_smart_needs_the_same_provider_by_id(core, monkeypatch):
    """Two models with the same name on different providers are still two providers."""
    @tool("look_test", "looks", {"type": "object", "properties": {}}, smart="vision")
    async def look_test(ctx):
        return ToolResult.text("seen")
    try:
        use = NS(type="tool_use", id="t1", name="look_test", input={})
        for smart_provider, moved in (("opencode_go", False), ("openrouter", True)):
            core.settings.update({"llm": {"fast_provider": "openrouter", "fast_model": "same-name", "smart_provider": smart_provider,
                                          "smart_model": "same-name" if not moved else "other", "route_to_smart": "captures"}})
            a = await make_agent(core, [{"text": [], "content": [use], "stop_reason": "tool_use"}, dict(OK_TURN)])
            a.client = lambda m=None: a._client
            await a.submit("look")
            await a._task
            models = [(str(c["model"]), getattr(c["model"], "provider", None)) for c in a._client.messages.calls]
            assert models[0] == ("same-name", "openrouter")
            assert models[1] == (("other", "openrouter") if moved else ("same-name", "openrouter"))
    finally:
        registry.tools.pop("look_test", None)


async def test_a_new_key_for_any_provider_resets_the_clients(core):
    a = await make_agent(core, [])
    a._client = object()
    a.on_secrets_changed("azure_speech_key")
    assert a._client is not None
    a.on_secrets_changed("openrouter_api_key")
    assert a._client is None


async def test_clearing_the_chat_starts_a_new_gateway_session(core, monkeypatch):
    a = await make_agent(core, [])
    before = agent_mod.providers.session_id()
    await core.hub.handlers["chat.clear"]({}, None)
    assert agent_mod.providers.session_id() != before


def test_spoken_confirm_is_short():
    s = agent_mod.spoken_confirm({"title": "Send this image on Discord?",
                                  "detail": "To: tomfox\nImage: capture 20261102-095645-056"})
    assert s == "Send this image on Discord to tomfox? Say yes or no."
    assert "capture" not in s
    assert agent_mod.spoken_confirm({"title": "Run a shell command?", "detail": "winget upgrade --all"}) \
        == "Run a shell command? Say yes or no."


def test_strip_thinking():
    msgs = [{"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "assistant", "content": [NS(type="thinking", thinking="x"), NS(type="tool_use", id="t")]}]
    out = agent_mod._strip_thinking(msgs)
    assert [b.type for b in out[1]["content"]] == ["tool_use"] and out[0] is msgs[0]


async def test_errors_are_not_spoken(core, monkeypatch):
    monkeypatch.setattr(agent_mod.secrets, "get", lambda name: None)
    a = agent_mod.AgentService(core)
    await a.start()
    await a.submit("hi")
    await a._task
    assert core.services["voice"].replies[0].text == ""        # shown on screen only


def test_classify_yes_no():
    assert classify_yes_no("yes") is True
    assert classify_yes_no("Yeah do it.") is True
    assert classify_yes_no("no") is False
    assert classify_yes_no("Nope, cancel that") is False
    assert classify_yes_no("what's the weather like in Tokyo tomorrow") is None
    assert classify_yes_no("") is None


async def test_module_hint_reaches_the_request_but_not_history(core):
    class MM:
        def turn_hints(self, text):
            return ["the local server has a tool for this"] if "player" in text else []

        def prompt_fragments(self):
            return []
    core.modules = MM()
    a = await make_agent(core, [{"text": ["ok"], "content": [text_block("ok")], "stop_reason": "end_turn"}])
    await a.submit("what's the player count")
    await a._task
    sent = a._client.messages.calls[0]["messages"][-1]["content"]
    assert any("the local server has a tool for this" in str(b.get("text", "")) for b in sent)
    stored = a.turns[-1][0]["content"]
    assert not any("the local server" in str(b.get("text", "")) for b in stored)


async def test_retrieved_voice_lines_reach_the_request_but_not_history_or_the_cache(core, tmp_path, monkeypatch):
    from connor import paths
    from connor.personas import store
    monkeypatch.setattr(paths, "DATA", tmp_path / "data")
    pid = store.create("Harbor Cook")["id"]
    store.write_user(store.card_path(pid), "WHO: a cook")
    store.write_examples(pid, [{"context": "any soup", "line": "Soup's on the stove."}])
    core.settings.s.persona.connor.profile = pid
    core.settings.s.persona.connor.examples = 1
    a = await make_agent(core, [{"text": ["ok"], "content": [text_block("ok")], "stop_reason": "end_turn"}])
    await a.submit("any soup left")
    await a._task
    call = a._client.messages.calls[0]
    assert any("Soup's on the stove." in str(b.get("text", "")) for b in call["messages"][-1]["content"])
    assert "Soup's on the stove." not in str(call["system"]) and "WHO: a cook" in call["system"][0]["text"]
    assert not any("Soup's on" in str(b.get("text", "")) for b in a.turns[-1][0]["content"])
