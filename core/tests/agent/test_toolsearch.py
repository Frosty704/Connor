"""Tool search observation: each search's timings and results in its chat-log row, one log line per turn.
Fake streams only (no network, no model). The event order and timings of the real API are not proven here."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace as NS

import pytest

from connor.agent import history, toolsearch
from connor.agent import service as agent_mod
from connor.db import db

# the shared fakes and fixtures (the `core` fixture, the echo_test tool) live next to these tests
from test_agent import FakeMessages, FakeStream, _tool, core, make_agent, provider_agent, text_block  # noqa: F401

LOGGER = "connor.agent.toolsearch"
SEARCH = "tool_search_tool_bm25"


# --------------------------------------------------------------------------- fakes
class Clock:
    t = 100.0


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Time only moves when a script says so, so the timings are exact."""
    Clock.t = 100.0
    monkeypatch.setattr(toolsearch, "_now", lambda: Clock.t)
    return Clock


class EventStream(FakeStream):
    """Streams the script's own events. An int/float moves the clock on (seconds); "hang" blocks the
    stream for good, as a search still running when the user talks over it."""

    async def _gen(self):
        for item in self.script["events"]:
            if isinstance(item, (int, float)):
                Clock.t += item
            elif item == "hang":
                self.script["hung"].set()
                await asyncio.Event().wait()
            else:
                yield item


class EventMessages(FakeMessages):
    def stream(self, **kw):
        self.calls.append(kw)
        return EventStream(self.scripts.pop(0))


async def event_agent(core, scripts):
    a = await make_agent(core, [])
    a._client = NS(messages=EventMessages(scripts))
    return a


def use(sid, query, limit=None):
    inp = {"query": query, **({"limit": limit} if limit is not None else {})}
    return NS(type="server_tool_use", id=sid, name=SEARCH, input=inp)


def result(sid, names):
    return NS(type="tool_search_tool_result", tool_use_id=sid,
              content=NS(type="tool_search_tool_search_result",
                         tool_references=[NS(type="tool_reference", tool_name=n) for n in names]))


def call(cid, name="echo_test", **args):
    return NS(type="tool_use", id=cid, name=name, input=args or {"x": "abc"})


def starts(i, block):
    """content_block_start: a server_tool_use block starts with an empty input, as on the wire."""
    shown = NS(**{**vars(block), "input": {}}) if block.type in ("server_tool_use", "tool_use") else block
    return NS(type="content_block_start", index=i, content_block=shown)


def stops(i, block):
    return NS(type="content_block_stop", index=i, content_block=block)


def searched(sid, query, names, *, write=0.12, wait=0.30, limit=None, first=0):
    """The events and the finished blocks of one search: the model writes the query for `write` s,
    the search takes `wait` s."""
    u, r = use(sid, query, limit), result(sid, names)
    ev = [starts(first, u), write, stops(first, u), wait, starts(first + 1, r), stops(first + 1, r)]
    return ev, [u, r]


def reply(text):
    return {"events": [NS(type="text", text=text)], "content": [text_block(text)], "stop_reason": "end_turn"}


async def finished(a):
    await a._task


def tool_rows():
    return [(r["text"], json.loads(r["meta"])) for r in db.query_sync(
        "SELECT text, meta FROM chat_log WHERE role='tool' ORDER BY id")]


def trace_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.INFO]


# --------------------------------------------------------------------------- one turn, 0 / 1 / 2 searches
async def test_a_turn_without_a_search_logs_a_line_and_flags_the_deferred_tool_it_called_directly(core, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    a = await event_agent(core, [
        {"events": [starts(0, call("tu1"))], "content": [call("tu1")], "stop_reason": "tool_use"},
        reply("Done.")])
    await a.submit("use the tool")
    await finished(a)
    assert [n for n, _ in tool_rows() if n == SEARCH] == []
    assert trace_lines(caplog) == [
        "tool search: 0 searches, 0 ms, used [], unused [], direct [echo_test], empty 0, unanswered 0, "
        "2 iterations, done"]


async def test_one_search_is_timed_and_its_row_and_the_turn_line_say_what_came_back(core, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    ev, blocks = searched("srv1", "echo tool", ["echo_test", "other_tool"], limit=3)
    a = await event_agent(core, [
        {"events": ev + [starts(2, call("tu1"))], "content": blocks + [call("tu1")], "stop_reason": "tool_use"},
        reply("Done.")])
    await a.submit("use the tool")
    await finished(a)

    row = next(m for n, m in tool_rows() if n == SEARCH)
    assert row["input"] == {"query": "echo tool", "limit": 3}          # the query is stored as before
    assert row["search"] == {
        "iteration": 1, "at_ms": 0, "limit": 3, "query_ms": 120, "search_ms": 300, "answered": True,
        "results": ["echo_test", "other_tool"], "n_results": 2, "empty": False}
    assert trace_lines(caplog) == [
        "tool search: 1 search, 300 ms, used [echo_test], unused [other_tool], direct [], empty 0, "
        "unanswered 0, 2 iterations, done"]
    # observation only: the model gets back exactly the blocks it produced
    second = a._client.messages.calls[1]["messages"]
    assert second[-2] == {"role": "assistant", "content": blocks + [call("tu1")]}
    assert second[-2]["content"][0] is blocks[0]
    assert "search" not in json.dumps(second[-1], default=str)


async def test_two_searches_in_two_iterations_add_up_and_split_used_from_unused(core, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    ev1, b1 = searched("srv1", "alpha", ["alpha_tool", "echo_test"], write=0.1, wait=0.2)
    ev2, b2 = searched("srv2", "beta", ["beta_tool"], write=0.05, wait=0.5)
    a = await event_agent(core, [
        {"events": ev1 + [starts(2, call("tu1"))], "content": b1 + [call("tu1")], "stop_reason": "tool_use"},
        {"events": ev2 + [NS(type="text", text="Done.")], "content": b2 + [text_block("Done.")],
         "stop_reason": "end_turn"}])
    await a.submit("find two things")
    await finished(a)

    rows = [m["search"] for n, m in tool_rows() if n == SEARCH]
    assert [(r["iteration"], r["query_ms"], r["search_ms"]) for r in rows] == [(1, 100, 200), (2, 50, 500)]
    assert trace_lines(caplog) == [
        "tool search: 2 searches, 700 ms, used [echo_test], unused [alpha_tool, beta_tool], direct [], "
        "empty 0, unanswered 0, 2 iterations, done"]


async def test_a_search_that_matches_nothing_is_an_empty_result_not_an_error(core, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    ev, blocks = searched("srv1", "no such thing", [])
    a = await event_agent(core, [{"events": ev + [NS(type="text", text="Sorry.")],
                                  "content": blocks + [text_block("Sorry.")], "stop_reason": "end_turn"}])
    await a.submit("find it")
    await finished(a)
    row = next(m for n, m in tool_rows() if n == SEARCH)["search"]
    assert row["empty"] is True and row["answered"] is True and row["results"] == [] and "error" not in row
    assert "1 search, 300 ms, used [], unused [], direct [], empty 1, unanswered 0, 1 iteration, done" in trace_lines(caplog)[0]


async def test_a_search_the_user_talks_over_is_counted_as_unanswered_and_the_turn_still_ends(core, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    u = use("srv1", "slow one")
    script = {"events": [starts(0, u), 0.1, stops(0, u), "hang"], "content": [u], "stop_reason": "end_turn",
              "hung": asyncio.Event()}
    a = await event_agent(core, [script])
    await a.submit("find it")
    async with asyncio.timeout(10):
        await script["hung"].wait()                 # the query is written, no result yet
    await a.cancel()
    assert [d.get("interrupted") for t, d in core.events if t == "chat.done"] == [True]
    assert trace_lines(caplog) == [
        "tool search: 1 search, 0 ms, used [], unused [], direct [], empty 0, unanswered 1, 1 iteration, interrupted"]
    assert [n for n, _ in tool_rows() if n == SEARCH] == []         # no finished tool row for it


async def test_a_failed_turn_still_logs_what_the_searches_did(core, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    ev, blocks = searched("srv1", "echo tool", ["echo_test"])
    boom = {"events": ev + [RuntimeError("stream broke")], "content": blocks, "stop_reason": "end_turn"}

    class Breaks(EventStream):
        async def _gen(self):
            async for item in super()._gen():
                if isinstance(item, Exception):
                    raise item
                yield item

    a = await event_agent(core, [])
    a._client = NS(messages=NS(calls=[], stream=lambda **kw: Breaks(boom)))
    await a.submit("find it")
    await finished(a)
    assert [t for t, _ in core.events if t == "chat.error"]
    assert trace_lines(caplog) == [
        "tool search: 1 search, 300 ms, used [], unused [echo_test], direct [], empty 0, unanswered 0, 1 iteration, failed"]


# --------------------------------------------------------------------------- providers that stream differently
async def test_a_stream_without_search_events_still_counts_the_search_from_the_final_message(core, caplog):
    """The stock fake streams a start event for the search block and nothing else: no stop, no result."""
    caplog.set_level(logging.INFO, logger=LOGGER)
    u, r = use("srv1", "echo tool"), result("srv1", ["echo_test"])
    a = await make_agent(core, [{"text": ["Done."], "content": [u, r, text_block("Done.")], "stop_reason": "end_turn"}])
    await a.submit("find it")
    await finished(a)
    row = next(m for n, m in tool_rows() if n == SEARCH)["search"]
    assert row["results"] == ["echo_test"] and row["answered"] is True
    assert row["query_ms"] is None and row["search_ms"] is None and row["at_ms"] is not None
    assert trace_lines(caplog) == [
        "tool search: 1 search, 0 ms, used [], unused [echo_test], direct [], empty 0, unanswered 0, 1 iteration, done"]


async def test_a_provider_that_streams_none_of_these_blocks_leaves_the_rows_as_they_were(core, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    a = await provider_agent(core, [{"content": [call("tu1")], "stop_reason": "tool_use"},
                                    {"text": ["Hi."], "content": [text_block("Hi.")], "stop_reason": "end_turn"}],
                             "opencode_go", "some-model")
    a._tool_search_failed.add("opencode_go")         # every tool sent: no tool search in play, not even Connor's own
    await a.submit("hi")
    await finished(a)
    assert trace_lines(caplog) == []                 # no tool search in play: nothing to say
    rows = tool_rows()
    assert [n for n, _ in rows] == ["echo_test"] and all("search" not in m for _, m in rows)


def test_openrouter_style_blocks_as_plain_dicts_and_a_bare_list_of_references():
    u = {"type": "server_tool_use", "id": "srv1", "name": SEARCH, "input": {"query": "echo tool"}}
    r = {"type": "tool_search_tool_result", "tool_use_id": "srv1",
         "content": [{"type": "tool_reference", "tool_name": "echo_test"}]}
    t = toolsearch.SearchTrace()
    t.begin_response()
    t.on_event({"type": "content_block_start", "index": 0, "content_block": {**u, "input": {}}})
    Clock.t += 0.2
    t.on_event({"type": "content_block_stop", "index": 0})
    Clock.t += 0.4
    t.on_event({"type": "content_block_start", "index": 1, "content_block": r})
    t.end_response([u, r])
    meta = t.search_meta("srv1")
    assert (meta["query_ms"], meta["search_ms"], meta["results"]) == (200, 400, ["echo_test"])
    assert t.summary()["searches"] == 1 and t.summary()["unused"] == ["echo_test"]


async def test_odd_or_broken_events_never_fail_a_turn(core, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    # (the stream loop's own handling of a start event needs a content_block; the trace must cope with the rest)
    junk = [NS(type="content_block_stop"), NS(type="content_block_stop", index="x", content_block=None),
            NS(type="content_block_start", index=0, content_block=NS(type="server_tool_use", name=SEARCH, id=None)),
            NS(type="content_block_start", index=1, content_block=NS(type="tool_search_tool_result", tool_use_id=None,
                                                                    content="oops")),
            NS(type="content_block_start", index="2", content_block=NS(type="text", text="")),
            NS(type="content_block_start", index=3, content_block=NS(type="server_tool_use", name=SEARCH, id="srv1",
                                                                    input="not a dict")),
            NS(type="mystery")]
    odd = NS(type="tool_search_tool_result", tool_use_id="srv1", content=NS(type="weird", tool_references="nope"))
    a = await event_agent(core, [{"events": junk + [NS(type="text", text="ok")],
                                  "content": [use("srv1", "x"), odd, text_block("ok")], "stop_reason": "end_turn"}])
    await a.submit("hi")
    await finished(a)
    assert [d["text"] for t, d in core.events if t == "chat.done"] == ["ok"]


async def test_a_trace_that_breaks_inside_cannot_fail_the_turn(core, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("trace bug")
    for name in ("_start", "_stop", "line"):
        monkeypatch.setattr(toolsearch.SearchTrace, name, boom)
    monkeypatch.setattr(toolsearch.SearchTrace, "_read_input", staticmethod(boom))
    monkeypatch.setattr(toolsearch, "_ms", boom)
    ev, blocks = searched("srv1", "echo tool", ["echo_test"])
    a = await event_agent(core, [{"events": ev + [NS(type="text", text="ok")], "content": blocks + [text_block("ok")],
                                  "stop_reason": "end_turn"}])
    await a.submit("hi")
    await finished(a)
    assert [d["text"] for t, d in core.events if t == "chat.done"] == ["ok"]


# --------------------------------------------------------------------------- the trace itself
def test_an_error_result_is_not_an_empty_result():
    t = toolsearch.SearchTrace()
    t.begin_response()
    u = use("s1", "x")
    t.on_event(starts(0, u))
    t.on_event(stops(0, u))
    Clock.t += 1
    err = NS(type="tool_search_tool_result", tool_use_id="s1",
             content=NS(type="tool_search_tool_result_error", error_code="unavailable", error_message=None))
    t.on_event(starts(1, err))
    m = t.search_meta("s1")
    assert m["error"] == "unavailable" and m["empty"] is False and m["answered"] is True and m["results"] == []
    assert t.summary()["empty"] == 0


def test_stored_names_are_capped_but_the_count_is_kept():
    t = toolsearch.SearchTrace()
    t.begin_response()
    names = [f"tool_{i}" for i in range(toolsearch.MAX_NAMES + 20)]
    t.end_response([use("s1", "x"), result("s1", names)])
    m = t.search_meta("s1")
    assert len(m["results"]) == toolsearch.MAX_NAMES and m["n_results"] == len(names)
    assert t.line().count("+") == 1                  # the log line shortens its list too: "+N more"


def test_unused_direct_and_used_are_decided_per_turn():
    t = toolsearch.SearchTrace()
    t.note_request([{"name": "found_tool", "defer_loading": True}, {"name": "rare_tool", "defer_loading": True},
                    {"name": "eager_tool"}, {"type": "tool_search_tool_bm25_20251119", "name": SEARCH}])
    t.begin_response()
    t.end_response([use("s1", "x"), result("s1", ["found_tool", "never_called"]), call("a", "found_tool"),
                    call("b", "rare_tool"), call("c", "eager_tool")])
    s = t.summary()
    assert s["used"] == ["found_tool"] and s["unused"] == ["never_called"] and s["direct"] == ["rare_tool"]


def test_a_new_response_restarts_block_indexes():
    """Block indexes restart in every response: the stop of a text block at index 0 of the next response
    must not close the search that sat at index 0 of the one before (its stream broke before the stop)."""
    t = toolsearch.SearchTrace()
    t.begin_response()
    t.on_event(starts(0, use("s1", "x")))
    t.begin_response()
    Clock.t += 5
    t.on_event(stops(0, text_block("hello")))
    assert t.search_meta("s1")["query_ms"] is None
    u2 = use("s2", "y")
    t.on_event(starts(0, u2))
    Clock.t += 0.1
    t.on_event(stops(0, u2))
    assert t.search_meta("s2")["query_ms"] == 100


def test_a_trace_logs_once(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    t = toolsearch.SearchTrace()
    t.note_request([{"name": "x", "defer_loading": True}])
    t.finish()
    t.finish()
    assert len(trace_lines(caplog)) == 1


def test_a_turn_with_no_tool_search_in_play_logs_nothing(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    t = toolsearch.SearchTrace()
    t.note_request([{"name": "x"}])
    t.finish()
    assert trace_lines(caplog) == []


# --------------------------------------------------------------------------- the chat log row
async def test_other_tool_rows_are_unchanged_and_carry_no_search_key(core):
    a = await make_agent(core, [])                       # registers history.record_event on the hub
    await core.hub.emit("chat.tool", {"turn_id": "t1", "tool_id": "x", "name": "echo_test", "status": "done",
                                      "summary": "echo:abc", "ms": 5, "input": {"x": "abc"}})
    await core.hub.emit("chat.tool", {"turn_id": "t1", "tool_id": "y", "name": SEARCH, "status": "done",
                                      "summary": "q", "input": {"query": "q"}, "search": {"query_ms": 1}})
    rows = dict(tool_rows())
    assert "search" not in rows["echo_test"] and rows["echo_test"]["input"] == {"x": "abc"}
    assert rows[SEARCH]["search"] == {"query_ms": 1}
    items, _ = history.general_items(core, 10, None)
    assert all("search" not in it for it in items)       # nothing new reaches the chat view
