"""Long tasks: the tool round limit, the closing request at it, and the stuck guard. Stub clients only."""
from __future__ import annotations

import asyncio
import copy
import json
import logging
from types import SimpleNamespace as NS

import pytest

from connor.tools.base import ToolContext, ToolResult, registry, tool
from connor.tools.info import memory as _memory  # noqa: F401 - a turn imports it lazily
from connor.tools.pc import shell
from test_agent import FakeStream, _tool, bad_request, core, make_agent, provider_agent, text_block  # noqa: F401


def use(i, name="echo_test", args=None):
    return NS(type="tool_use", id=f"tu{i}", name=name, input=args if args is not None else {"x": str(i)})


def tools_round(i, name="echo_test", args=None):
    return {"content": [use(i, name, args)], "stop_reason": "tool_use"}


def says(text):
    return {"text": [text] if text else [], "content": [text_block(text)], "stop_reason": "end_turn"}


CLOSING = "I copied thirty files, ten are left. Say continue."


class Endless:
    """A model that asks for one more tool every time it's allowed to. `closing`: what it answers to a
    request with tool_choice none. `first`: scripts to play before the endless rounds."""

    def __init__(self, closing=None, first=()):
        self.calls, self.closing, self.first = [], closing or says(CLOSING), list(first)

    def stream(self, **kw):
        self.calls.append(copy.copy(kw))
        assert len(self.calls) < 80, "the turn never ends"
        if "tool_choice" in kw:
            return FakeStream(self.closing)
        return FakeStream(self.first.pop(0) if self.first else tools_round(len(self.calls)))


async def endless_agent(core, pid="anthropic", **kw):
    if pid == "anthropic":
        a = await make_agent(core, [])
    else:
        a = await provider_agent(core, [], pid, "some-model")
    a._client = NS(messages=Endless(**kw))
    return a


async def run(a, text="do the long task"):
    await a.submit(text)
    await a._task
    return a._client.messages.calls


def done(core):
    return [d for t, d in core.events if t == "chat.done"][-1]


def ran(core, name="echo_test"):
    return sum(1 for t, d in core.events if t == "chat.tool" and d["name"] == name and d["status"] == "done")


def trace_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("tool search:")]


def results_of(msg):
    return [b for b in msg["content"] if b.get("type") == "tool_result"]


def assert_paired(messages):
    for i, m in enumerate(messages):
        ids = [b.id for b in m["content"] if getattr(b, "type", "") == "tool_use"]
        if ids:
            assert [r["tool_use_id"] for r in results_of(messages[i + 1])] == ids


# --------------------------------------------------------------------------- the limit
async def test_a_task_of_fifteen_rounds_still_gets_its_answer(core, caplog):
    caplog.set_level(logging.INFO)
    a = await make_agent(core, [tools_round(i) for i in range(15)] + [says("All fifteen are done.")])
    calls = await run(a)
    assert len(calls) == 16 and ran(core) == 15
    assert done(core)["text"] == "All fifteen are done."
    assert len(a.turns) == 1                         # stored once: the error path's commit stays out of a finished turn
    assert not any("tool_choice" in c for c in calls)
    assert trace_lines(caplog)[-1].endswith(", done")


@pytest.mark.parametrize("pid", ["anthropic", "deepseek"])      # deepseek: Connor's own tool search (_exec_local)
async def test_a_turn_that_never_stops_gets_40_rounds_then_one_closing_request(core, caplog, pid):
    caplog.set_level(logging.INFO)
    a = await endless_agent(core, pid)
    calls = await run(a)
    assert len(calls) == 41 and ran(core) == 40
    assert [("tool_choice" in c) for c in calls] == [False] * 40 + [True]
    last, before = calls[-1], calls[-2]
    assert last["tool_choice"] == {"type": "none"}
    assert last["tools"] == before["tools"] and last["system"] == before["system"]       # the cached prefix
    assert last["messages"][:len(before["messages"]) - 1] == before["messages"][:-1]
    assert_paired(last["messages"])
    tail = last["messages"][-1]
    assert tail["role"] == "user" and tail["content"][0]["type"] == "tool_result"
    note = tail["content"][-1]
    assert note["type"] == "text" and "'continue'" in note["text"] and note["cache_control"]
    assert done(core)["text"] == CLOSING                                            # shown ...
    assert core.services["voice"].replies[-1].text == CLOSING                       # ... and spoken
    assert core.services["voice"].replies[-1].closed
    assert done(core)["usage"]["output_tokens"] == 41 * 5
    assert ", limit" in trace_lines(caplog)[-1]
    assert [r for r in caplog.records if "tool round limit" in r.getMessage() and "40 rounds" in r.getMessage()]
    # "continue" next turn: what was done last is still there, not only the first few calls
    stored = a.turns[-1][1]["content"][0]["text"]
    assert stored.startswith(CLOSING) and "echo:1;" in stored and "echo:40]" in stored and "16 more" in stored
    assert "'continue'" not in json.dumps(a.turns[-1][0])                  # the note to the model isn't history


@pytest.mark.parametrize("closing", [
    {"raises": RuntimeError("boom"), "content": [], "stop_reason": "end_turn"},
    says(""),
    {"content": [use("late")], "stop_reason": "tool_use"},      # a provider that ignores tool_choice
], ids=["fails", "no text", "asks for a tool anyway"])
async def test_a_closing_request_with_no_answer_ends_in_the_fixed_sentence(core, closing):
    from connor.agent.service import LIMIT_FALLBACK
    a = await endless_agent(core, closing=closing)
    calls = await run(a)
    assert len(calls) == 41 and ran(core) == 40                  # the late call is never run
    assert done(core)["text"] == LIMIT_FALLBACK
    assert core.services["voice"].replies[-1].text == LIMIT_FALLBACK
    assert "".join(d["text"] for t, d in core.events if t == "chat.delta") == LIMIT_FALLBACK
    assert a.turns[-1][1]["content"][0]["text"].startswith(LIMIT_FALLBACK)
    rows = {}
    for t, d in core.events:
        if t == "chat.tool":
            rows[d["tool_id"]] = d["status"]
    assert "running" not in rows.values()
    assert not [1 for t, _ in core.events if t == "chat.error"]


async def test_a_provider_that_refuses_tool_choice_is_asked_again_without_it(core):
    class Refuses(Endless):
        def stream(self, **kw):
            if "tool_choice" in kw:
                self.calls.append(kw)
                return FakeStream({"raises": bad_request("tool_choice is not supported")})
            if len(self.calls) > 40:
                self.calls.append(kw)
                return FakeStream(says(CLOSING))
            return super().stream(**kw)

    a = await make_agent(core, [])
    a._client = NS(messages=Refuses())
    calls = await run(a)
    assert len(calls) == 42 and "tool_choice" not in calls[-1] and ran(core) == 40
    types = [t.get("type", "") for t in calls[-1]["tools"]]
    assert not any(t.startswith(("web_", "openrouter:")) for t in types)          # nothing runs on a server
    assert "echo_test" in [t.get("name") for t in calls[-1]["tools"]]
    assert done(core)["text"] == CLOSING


async def test_a_pause_at_the_limit_leaves_no_unanswered_server_call(core):
    paused = {"content": [text_block("Looking."), NS(type="server_tool_use", id="srv1", name="web_search",
                                                     input={"query": "q"})],
              "stop_reason": "pause_turn"}
    a = await endless_agent(core, first=[tools_round(i) for i in range(39)] + [paused])
    calls = await run(a)
    assert len(calls) == 41 and "tool_choice" in calls[-1]
    sent = calls[-1]["messages"]
    assert not any(getattr(b, "type", "") == "server_tool_use" for m in sent for b in m["content"])
    assert sent[-2]["role"] == "assistant" and sent[-1]["role"] == "user"
    assert "'continue'" in sent[-1]["content"][-1]["text"]
    assert done(core)["text"].endswith(CLOSING)


async def test_retries_after_a_refused_request_dont_use_up_rounds(core):
    rejected = {"raises": bad_request("thinking block signature invalid")}
    effort = {"raises": bad_request("output_config.effort is not supported")}
    a = await endless_agent(core, first=[rejected, effort])
    calls = await run(a)
    assert ran(core) == 40 and len(calls) == 43
    assert done(core)["text"] == CLOSING


@pytest.mark.parametrize("how", ["stop", "talk over"])
async def test_the_closing_request_can_be_interrupted(core, caplog, how):
    from connor.agent.service import LIMIT_FALLBACK
    caplog.set_level(logging.INFO)
    a = await endless_agent(core, closing={**says(CLOSING), "delay": 30})
    await a.submit("do the long task")
    async with asyncio.timeout(10):
        while not (a._client.messages.calls and "tool_choice" in a._client.messages.calls[-1]):
            await asyncio.sleep(0.005)
    first = a._task
    async with asyncio.timeout(5):
        if how == "stop":
            await core.hub.handlers["chat.cancel"]({}, None)
        else:
            a._client = NS(messages=Endless(first=[says("Stopping.")]))
            await a.submit("stop that")
            await a._task
    assert first.cancelled()
    ended = [d for t, d in core.events if t == "chat.done"][0]
    assert ended["interrupted"] is True and LIMIT_FALLBACK not in ended["text"]
    assert "(interrupted)" in a.turns[0][1]["content"][0]["text"]
    assert ", interrupted" in trace_lines(caplog)[0]


async def test_a_tool_in_a_late_round_can_be_interrupted(core):
    started = asyncio.Event()

    @tool("hang_test", "never returns", {"type": "object", "properties": {}})
    async def hang_test(ctx):
        started.set()
        await asyncio.sleep(3600)

    try:
        a = await endless_agent(core, first=[tools_round(i) for i in range(30)] + [tools_round(30, "hang_test", {})])
        await a.submit("do the long task")
        async with asyncio.timeout(10):
            await started.wait()
        async with asyncio.timeout(5):
            await a.cancel()
        assert done(core)["interrupted"] is True and len(a._client.messages.calls) == 31
    finally:
        registry.tools.pop("hang_test", None)


# --------------------------------------------------------------------------- the stuck guard
@pytest.fixture
def probes():
    errors = iter(f"error number {i}" for i in range(100))

    @tool("broken_test", "always the same error", {"type": "object", "properties": {"x": {"type": "string"}}})
    async def broken_test(ctx, x=""):
        return ToolResult.error("the share is offline")

    @tool("changing_test", "a new error each time", {"type": "object", "properties": {}})
    async def changing_test(ctx):
        return ToolResult.error(next(errors))

    @tool("poll_test", "a list that doesn't change", {"type": "object", "properties": {}})
    async def poll_test(ctx):
        return ToolResult.text("2 downloads, 40%")

    yield
    for n in ("broken_test", "changing_test", "poll_test"):
        registry.tools.pop(n, None)


def notes_sent(calls):
    """Per tool round, whether its result carries the stuck note."""
    return [any("Do not repeat it" in c.get("text", "") for r in results_of(call["messages"][-1])
                for c in r["content"]) for call in calls[1:]]


@pytest.mark.parametrize("pid", ["anthropic", "deepseek"])
async def test_the_same_call_failing_the_same_way_three_times_is_pointed_out(core, probes, pid):
    a = await endless_agent(core, pid, first=[tools_round(i, "broken_test", {"x": "a"}) for i in range(4)]
                            + [says("The share is offline.")])
    calls = await run(a)
    assert notes_sent(calls) == [False, False, True, True]
    third = results_of(calls[3]["messages"][-1])[0]
    assert third["is_error"] and third["content"][0]["text"] == "the share is offline"      # the error stays
    assert "tell the user what is blocking" in third["content"][-1]["text"]


@pytest.mark.parametrize("rounds", [
    [("broken_test", {"x": str(i)}) for i in range(6)],      # same error, other arguments
    [("changing_test", {}) for _ in range(6)],               # same call, other errors
    [("poll_test", {}) for _ in range(10)],                  # polling: the same answer is normal
], ids=["other arguments", "other errors", "polling"])
async def test_the_stuck_note_leaves_other_repeats_alone(core, probes, rounds):
    a = await endless_agent(core, first=[tools_round(i, n, args) for i, (n, args) in enumerate(rounds)]
                            + [says("Done.")])
    calls = await run(a)
    assert notes_sent(calls) == [False] * len(rounds)


async def test_the_same_tool_search_failing_three_times_is_pointed_out(core):
    a = await endless_agent(core, "deepseek", first=[tools_round(i, "tool_search", {}) for i in range(4)]
                            + [says("I can't find it.")])
    calls = await run(a)
    assert notes_sent(calls) == [False, False, True, True]
    assert results_of(calls[3]["messages"][-1])[0]["is_error"]


@pytest.mark.parametrize("code", [1, 0], ids=["non-zero exit", "exit 0"])
async def test_a_command_that_keeps_exiting_non_zero_is_pointed_out_but_not_shown_as_an_error(core, monkeypatch, code):
    async def yes(self, *a, **kw):
        return True

    monkeypatch.setattr(ToolContext, "confirm", yes)
    monkeypatch.setattr(shell, "run", lambda c, *a: {"code": code, "timed_out": False, "stdout": "", "stderr": "nope"})
    # the reason is worded anew each time, as the model does: still the same command
    a = await endless_agent(core, first=[tools_round(i, "run_powershell", {"command": "Get-Thing", "reason": f"look {i}"})
                                         for i in range(4)] + [says("Done.")])
    calls = await run(a)
    assert notes_sent(calls) == ([False, False, True, True] if code else [False] * 4)
    assert not any("is_error" in r for call in calls[1:] for r in results_of(call["messages"][-1]))
    rows = [d["status"] for t, d in core.events if t == "chat.tool" and d["name"] == "run_powershell"]
    assert rows.count("done") == 4 and "error" not in rows


# --------------------------------------------------------------------------- tools ran, then no answer
def rows_of(core):
    rows = {}
    for t, d in core.events:
        if t == "chat.tool":
            rows[d["tool_id"]] = d["status"]
    return rows


def assert_said(core, a, text):
    """Shown, spoken, and in history."""
    assert done(core)["text"] == text
    assert core.services["voice"].replies[-1].text.strip() == text
    deltas = "".join(d["text"] for t, d in core.events if t == "chat.delta")
    assert deltas.replace(" ", "") == text.replace(" ", "")          # the space between rounds isn't a delta
    assert a.turns[-1][1]["content"][0]["text"].startswith(text)
    assert not [1 for t, _ in core.events if t == "chat.error"]


@pytest.mark.parametrize("content", [[], [text_block("")]], ids=["no blocks", "empty text"])
@pytest.mark.parametrize("stop", ["end_turn", "max_tokens", "refusal", "model_context_window_exceeded"])
async def test_tools_then_an_empty_response_ends_in_a_sentence(core, caplog, stop, content):
    from connor.agent.service import NO_ANSWER_FALLBACK
    caplog.set_level(logging.INFO)
    a = await make_agent(core, [tools_round(i) for i in range(12)] + [{"content": content, "stop_reason": stop}])
    calls = await run(a)
    assert len(calls) == 13 and ran(core) == 12
    assert_said(core, a, NO_ANSWER_FALLBACK)
    assert trace_lines(caplog)[-1].endswith(", no_answer")


async def test_a_turn_that_spoke_and_was_then_cut_off_without_words_says_so(core, caplog):
    from connor.agent.service import NO_ANSWER_FALLBACK
    caplog.set_level(logging.INFO)
    first = {"text": ["Looking."], "content": [text_block("Looking."), use(0)], "stop_reason": "tool_use"}
    a = await make_agent(core, [first, {"content": [], "stop_reason": "max_tokens"}])
    await run(a)
    assert_said(core, a, "Looking. " + NO_ANSWER_FALLBACK)
    assert trace_lines(caplog)[-1].endswith(", no_answer")


async def test_a_tool_call_that_was_cut_off_gets_its_row_closed(core):
    from connor.agent.service import NO_ANSWER_FALLBACK
    a = await make_agent(core, [tools_round(0), {"content": [use("cut")], "stop_reason": "max_tokens"}])
    await run(a)
    assert ran(core) == 1                                           # the cut-off call is never run
    assert rows_of(core) == {"tu0": "done", "tucut": "error"}
    assert_said(core, a, NO_ANSWER_FALLBACK)


async def test_a_turn_that_spoke_before_its_tool_and_ends_empty_is_a_normal_reply(core, caplog):
    caplog.set_level(logging.INFO)
    first = {"text": ["Timer set."], "content": [text_block("Timer set."), use(0)], "stop_reason": "tool_use"}
    a = await make_agent(core, [first, {"content": [], "stop_reason": "end_turn"}])
    await run(a)
    assert_said(core, a, "Timer set.")
    assert trace_lines(caplog)[-1].endswith(", done")


# --------------------------------------------------------------------------- an error mid-turn
def api_error(kind, status):
    import anthropic
    import httpx2
    request = httpx2.Request("POST", "http://x")
    if kind == "APIConnectionError":
        return anthropic.APIConnectionError(request=request)
    return getattr(anthropic, kind)("nope", response=httpx2.Response(status, request=request), body=None)


def fails(error):
    return {"content": [], "stop_reason": "end_turn", "raises": error}


COPYING = {"text": ["Copying."], "content": [text_block("Copying."), use(0)], "stop_reason": "tool_use"}
ERRORS = [("RateLimitError", 429, "rate limiting"), ("APIConnectionError", 0, ""),
          ("InternalServerError", 500, "returned an error"), ("AuthenticationError", 401, ""),
          ("RuntimeError", 0, "Something went wrong")]


def the_error(kind, status):
    return RuntimeError("boom") if kind == "RuntimeError" else api_error(kind, status)


def errors_shown(core):
    return [d["error"] for t, d in core.events if t == "chat.error"]


@pytest.mark.parametrize("kind,status,shown", ERRORS, ids=[e[0] for e in ERRORS])
async def test_an_error_after_a_tool_keeps_the_progress_in_history(core, kind, status, shown):
    a = await make_agent(core, [COPYING, fails(the_error(kind, status)), fails(the_error(kind, status)),
                                says("Carried on.")])
    await run(a)
    assert len(errors_shown(core)) == 1 and shown in errors_shown(core)[0]
    assert not [1 for t, _ in core.events if t == "chat.done"]
    [turn] = a.turns
    assert turn.turn_id and turn.user_id                            # deleting it in the chat still finds it
    assert turn[0]["content"][0]["text"] == "do the long task"
    assert turn[1]["content"][0]["text"] == "Copying. (stopped by an error)\n[tools used: echo_test -> echo:0]"

    await run(a, "continue")                                        # fails again, before any tool: nothing added
    assert len(errors_shown(core)) == 2 and len(a.turns) == 1

    calls = await run(a, "continue")
    sent = calls[-1]["messages"]
    assert [m["role"] for m in sent] == ["user", "assistant", "user"]
    assert all(b["type"] == "text" and b["text"] for m in sent for b in m["content"])
    assert "(stopped by an error)" in sent[1]["content"][0]["text"]
    assert done(core)["text"] == "Carried on."


async def test_an_error_with_nothing_said_still_keeps_the_tool_notes(core):
    a = await make_agent(core, [tools_round(0), fails(RuntimeError("boom"))])
    await run(a)
    assert a.turns[0][1]["content"][0]["text"] == "(stopped by an error)\n[tools used: echo_test -> echo:0]"


async def test_an_error_before_any_tool_leaves_history_alone(core):
    a = await make_agent(core, [fails(api_error("RateLimitError", 429))])
    await run(a)
    assert len(errors_shown(core)) == 1 and a.turns == []


async def test_a_stop_while_the_error_is_being_reported_keeps_the_turn_once(core):
    closing = asyncio.Event()

    async def slow_close():
        closing.set()
        await asyncio.sleep(3600)

    a = await make_agent(core, [tools_round(0), fails(RuntimeError("boom"))])
    voice = core.services["voice"]
    real_open = voice.open_reply

    def open_reply(turn_id):
        reply = real_open(turn_id)
        reply.close = slow_close
        return reply

    voice.open_reply = open_reply
    await a.submit("do the long task")
    async with asyncio.timeout(5):
        await closing.wait()
        await a.cancel()
    assert len(a.turns) == 1 and "(stopped by an error)" in a.turns[0][1]["content"][0]["text"]


# --------------------------------------------------------------------------- the two edges of the limit
async def test_running_out_of_requests_also_ends_in_the_closing_request(core, caplog, monkeypatch):
    """The for-else backstop. With today's numbers the retries can't use up MAX_REQUESTS - MAX_TOOL_ROUNDS,
    so it is reached here by lowering MAX_REQUESTS."""
    from connor.agent import service
    monkeypatch.setattr(service, "MAX_REQUESTS", 3)
    caplog.set_level(logging.INFO)
    a = await endless_agent(core)
    calls = await run(a)
    assert len(calls) == 4 and ran(core) == 3 and calls[-1]["tool_choice"] == {"type": "none"}
    assert done(core)["text"] == CLOSING
    assert ", limit" in trace_lines(caplog)[-1]


async def test_the_closing_request_drops_thinking_that_is_refused(core):
    class Signature(Endless):
        def stream(self, **kw):
            if "tool_choice" in kw and not any("tool_choice" in c for c in self.calls):
                self.calls.append(copy.copy(kw))
                return FakeStream({"raises": bad_request("thinking block signature invalid")})
            return super().stream(**kw)

    def thinking_round(i):
        return {"content": [NS(type="thinking", thinking="hm", signature="s"), use(i)], "stop_reason": "tool_use"}

    a = await make_agent(core, [])
    a._client = NS(messages=Signature(first=[thinking_round(i) for i in range(40)]))
    calls = await run(a)
    assert len(calls) == 42 and ran(core) == 40

    def thoughts(call):
        return sum(getattr(b, "type", "") == "thinking" for m in call["messages"] for b in m["content"])

    refused, again = calls[-2], calls[-1]
    assert thoughts(refused) == 40 and thoughts(again) == 0
    assert again["tool_choice"] == {"type": "none"} and again["tools"] == refused["tools"]
    assert_paired(again["messages"])
    assert done(core)["text"] == CLOSING
