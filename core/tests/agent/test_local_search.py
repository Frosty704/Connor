"""Connor's own tool search, for a provider whose endpoint has none (agent/local_search.py). Fake streams
only: no network, no model. What a real provider does with these requests has not been seen."""
from __future__ import annotations

import json
import logging
import re
from types import SimpleNamespace as NS

import pytest

from connor.agent import local_search as ls
from connor.agent import service as agent_mod
from connor.agent import toolsearch
from connor import provider_models
from connor.db import db
from connor.tools.base import ToolResult, ToolSpec, registry

# the shared fakes and fixtures (the `core` fixture, the echo_test tool) live next to these tests
import connor.tools.info.memory  # noqa: F401  - a turn imports it; its tools must join the real registry, not the test's
from test_agent import OK_TURN, _tool, bad_request, core, make_agent, provider_agent, text_block  # noqa: F401

EPHEMERAL = {"type": "ephemeral"}
LOCAL = ("opencode_go", "some-model")


# --------------------------------------------------------------------------- a small catalog
def spec(name, description, props=None, *, category="misc", eager=False, enabled=None):
    async def run(ctx, **kw):
        return ToolResult.text(f"ran {name}")
    schema = {"type": "object", "properties": {p: {"type": "string", "description": d} for p, d in (props or {}).items()}}
    return ToolSpec(name, description, schema, run, category=category, eager=eager, enabled=enabled)


def catalog_specs():
    return [
        spec("weather", "Current weather in a city.", {"city": "City name"}, eager=True),
        spec("calculate", "Exact arithmetic.", {"expression": "What to compute"}, eager=True),
        spec("garden_water_plants", "Water the plants in a garden zone.", {"zone": "Garden zone name", "minutes": "How long"}),
        spec("garden_plant_list", "List the plants in the garden."),
        spec("plant_disease_lookup", "Look up what is wrong with a sick plant.", {"symptom": "What the leaves look like"}),
        spec("recipe_search", "Search saved recipes.", {"ingredient": "An ingredient to cook with"}),
        spec("recipe_scale", "Scale a recipe to a number of servings.", {"servings": "How many people"}),
        spec("fridge_inventory_list", "List what is in the fridge."),
        spec("bike_route_plan", "[MCP server 'bikes'] Plan a bike route between two places.", {"start": "From", "end": "To"}),
        spec("bike_shop_hours", "[MCP server 'bikes'] Opening hours of a bike shop.", {"shop": "Shop name"}),
        spec("train_departures", "Next train departures from a station.", {"station": "Station name"}),
        spec("train_ticket_price", "Price of a train ticket.", {"start": "From", "end": "To"}),
        spec("lamp_on", "Turn the desk lamp on."),
        spec("lamp_off", "Turn the desk lamp off."),
        spec("lamp_color", "Set the color of the desk lamp.", {"color": "A color name"}),
        spec("note_add", "Add a note to the notebook.", {"text": "The note"}),
        spec("note_search", "Search the notebook.", {"text": "Words to look for"}),
        spec("calendar_add_event", "Add an event to the calendar.", {"title": "Event title", "when": "Date and time"}),
        spec("calendar_list_events", "List the events in the calendar."),
        spec("music_queue_add", "Add a song to the play queue.", {"song": "Song title"}),
    ]


@pytest.fixture
def catalog(monkeypatch):
    """The registry holds exactly this catalog (plus echo_test, which the shared fixture registers)."""
    echo = registry.tools["echo_test"]
    specs = {s.name: s for s in catalog_specs()}
    specs["echo_test"] = echo
    monkeypatch.setattr(registry, "tools", specs)
    return specs


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    t = [100.0]
    monkeypatch.setattr(toolsearch, "_now", lambda: t[0])
    return t


# --------------------------------------------------------------------------- helpers
def call(cid, name, **args):
    return NS(type="tool_use", id=cid, name=name, input=args)


def tool_turn(*blocks):
    return {"text": [], "content": list(blocks), "stop_reason": "tool_use"}


def reply(text="Done."):
    return {"text": [text], "content": [text_block(text)], "stop_reason": "end_turn"}


def names(tools):
    return [t.get("name") or t.get("type") for t in tools]


def requests(a):
    return a._client.messages.calls


def result_text(request, i=0):
    """The text of the i-th tool result in a request's newest message."""
    return request["messages"][-1]["content"][i]["content"][0]["text"]


def found_in(text):
    return re.findall(r"^- (\w+):", text, re.M)


async def run_turn(a, text="do it"):
    await a.submit(text)
    await a._task


def tool_rows():
    return [(r["text"], json.loads(r["meta"])) for r in db.query_sync("SELECT text, meta FROM chat_log WHERE role='tool' ORDER BY id")]


# --------------------------------------------------------------------------- the ranking
def ranks(query, limit=20):
    deferred = [s for s in catalog_specs() if not s.eager]
    return [n for n, _ in ls.BM25(deferred).rank(query)[:limit]]


@pytest.mark.parametrize("query,want,top", [
    ("water the garden plants", "garden_water_plants", 1),
    ("what trains leave from the station", "train_departures", 1),
    ("change the lamp color to blue", "lamp_color", 1),
    ("symptom", "plant_disease_lookup", 1),                # only an argument name says so
    ("how many servings", "recipe_scale", 1),             # an argument description
    ("bikes route", "bike_route_plan", 2),                # the server tag is in the description
    ("put a song on the queue", "music_queue_add", 1),
    ("what is in the fridge", "fridge_inventory_list", 1),
    ("add my dentist visit to the calendar", "calendar_add_event", 1),
])
def test_bm25_puts_the_tool_for_a_known_query_in_the_top_five(query, want, top):
    got = ranks(query)
    assert want in got[:5], got
    assert got.index(want) < top, got


def test_bm25_splits_snake_case_and_ignores_case_and_punctuation():
    assert ranks("GARDEN_water-plants!")[0] == "garden_water_plants"
    assert ranks("") == [] and ranks("???") == [] and ranks("qqqq wwww") == []


def test_bm25_ties_keep_registry_order():
    a, b = spec("alpha_thing", "Opens the same door."), spec("beta_thing", "Opens the same door.")
    assert [n for n, _ in ls.BM25([a, b]).rank("door")] == ["alpha_thing", "beta_thing"]
    assert [n for n, _ in ls.BM25([b, a]).rank("door")] == ["beta_thing", "alpha_thing"]


def test_bm25_scores_are_okapi_with_k1_1_2_and_b_0_75():
    """Worked by hand from the formula, so a changed constant or a changed formula shows."""
    import math
    docs = [spec("alpha", "door"), spec("beta", "door lock window"), spec("gamma", "garden")]     # 2, 4 and 2 words
    n, df, avg = 3, 2, (2 + 4 + 2) / 3
    idf = math.log(1 + (n - df + 0.5) / (df + 0.5))

    def score(length):
        return idf * 1 * (1.2 + 1) / (1 + 1.2 * (1 - 0.75 + 0.75 * length / avg))
    got = dict(ls.BM25(docs).rank("door"))
    assert got == {"alpha": pytest.approx(score(2), abs=1e-3), "beta": pytest.approx(score(4), abs=1e-3)}
    assert list(got) == ["alpha", "beta"]                      # the shorter text ranks first


def test_bm25_reads_nested_argument_names_and_descriptions():
    nested = ToolSpec("deep_tool", "Does a thing.", {"type": "object", "properties": {"outer": {
        "type": "object", "properties": {"inner_flavor": {"type": "string", "description": "Vanilla or not"}}}}},
        lambda ctx: None)
    other = spec("other_tool", "Does another thing.")
    assert [n for n, _ in ls.BM25([nested, other]).rank("flavor vanilla")] == ["deep_tool"]


# --------------------------------------------------------------------------- the pieces
def test_the_tool_lists_what_can_be_found_by_group_in_a_fixed_order():
    deferred = [s for s in catalog_specs() if not s.eager]
    d = ls.definition(deferred)
    assert d["name"] == "tool_search" and d["input_schema"]["required"] == ["query"]
    assert d["input_schema"]["properties"]["limit"]["maximum"] == ls.MAX_LIMIT
    assert "misc (16)" in d["description"] and "bikes server (2)" in d["description"]
    assert d["description"].endswith("by group: misc (16), bikes server (2).")        # most tools first
    bikes_first = sorted(deferred, key=lambda t: "bikes" not in t.description)
    assert [t.name for t in bikes_first][:2] == ["bike_route_plan", "bike_shop_hours"]
    assert ls.definition(bikes_first) == ls.definition(list(reversed(deferred))) == d   # no dependence on the registry's order


def test_a_found_tool_is_one_short_line_without_the_server_tag():
    assert ls.brief(spec("x", "[MCP server 'bikes' (read-only)] Plan a route. More words follow here.")) == "Plan a route."
    assert ls.group_of(spec("x", "[MCP server 'bikes' (read-only)] Plan a route.")) == "bikes server"
    assert len(ls.brief(spec("x", "word " * 100))) <= ls.DESCRIPTION_CHARS
    assert ls.brief(spec("x", "")) == ""


def test_search_clamps_the_limit_and_says_what_it_loaded():
    deferred = [s for s in catalog_specs() if not s.eager]
    loaded: list[str] = []
    f = ls.search(deferred, {"query": "list the garden plants", "limit": 999}, loaded)
    assert f.limit == ls.MAX_LIMIT and f.names == loaded and len(f.names) <= ls.MAX_LIMIT
    assert f.text.startswith("Loaded, call them now:") and f.names[0] in f.text
    assert ls.search(deferred, {"query": "garden", "limit": 0}, [], ).limit == 1
    assert ls.search(deferred, {"query": "garden", "limit": "many"}, []).limit == ls.DEFAULT_LIMIT
    assert ls.search(deferred, {"query": "garden", "limit": True}, []).limit == ls.DEFAULT_LIMIT


def test_an_empty_or_missing_query_is_an_error_and_a_miss_is_not():
    deferred = [s for s in catalog_specs() if not s.eager]
    loaded: list[str] = []
    for args in ({}, {"query": "  "}, {"query": 7}):
        f = ls.search(deferred, args, loaded)
        assert f.error == "no_query" and not f.names and not loaded
    miss = ls.search(deferred, {"query": "qqqq wwww"}, loaded)
    assert not miss.error and not miss.names and "No tools matched" in miss.text and not loaded


def test_a_tool_found_again_is_marked_and_not_loaded_twice():
    deferred = [s for s in catalog_specs() if not s.eager]
    loaded = ["lamp_color"]
    f = ls.search(deferred, {"query": "lamp color", "limit": 3}, loaded)
    assert "lamp_color: Set the color of the desk lamp. (already loaded)" in f.text
    assert loaded.count("lamp_color") == 1


def test_the_loaded_list_is_capped_oldest_first_and_calls_of_this_turn_stay(monkeypatch):
    monkeypatch.setattr(ls, "MAX_LOADED", 4)
    loaded = ["a", "b", "c"]
    assert ls.load(loaded, ["d"]) == [] and loaded == ["a", "b", "c", "d"]
    assert ls.load(loaded, ["e", "f"], protect={"a", "b"}) == ["c", "d"] and loaded == ["a", "b", "e", "f"]
    assert ls.load(loaded, ["g"], protect={"a", "b", "e", "f"}) == ["a"] and loaded == ["b", "e", "f", "g"]
    assert ls.load(loaded, ["f", "g"]) == [] and loaded == ["b", "e", "f", "g"]          # already there: no change
    assert ls.load(loaded, list("hijkl")) == ["b", "e", "f", "g"] and loaded == list("hijkl")    # never drops what it is loading


# --------------------------------------------------------------------------- the request
@pytest.mark.parametrize("pid", ["opencode_go", "opencode_zen", "kimi", "minimax", "ollama", "lmstudio", "deepseek"])
async def test_a_provider_without_tool_search_sends_the_eager_tools_and_the_search_tool(core, catalog, pid):
    a = await make_agent(core, [])
    tools = a._tool_params(core.settings.s, agent_mod.llm.ref(pid, "some-model"))
    assert [n for n in names(tools) if n != "web_search"] == ["weather", "calculate", "tool_search"]
    assert not any(t.get("defer_loading") for t in tools)
    assert [t["name"] for t in tools if "cache_control" in t] == ["tool_search"]


async def test_the_loaded_tools_come_after_the_cache_breakpoint_in_the_order_they_were_found(core, catalog):
    a = await make_agent(core, [])
    s, m = core.settings.s, agent_mod.llm.ref(*LOCAL)
    base = a._tool_params(s, m)
    tools = a._tool_params(s, m, ["lamp_color", "echo_test", "ghost_tool"])       # a name nobody offers is skipped
    assert tools[:len(base)] == base and names(tools[len(base):]) == ["lamp_color", "echo_test"]
    assert "cache_control" not in json.dumps(tools[len(base):])


async def test_no_deferred_tools_means_no_search_tool(core, monkeypatch):
    monkeypatch.setattr(registry, "tools", {s.name: s for s in catalog_specs() if s.eager})
    a = await make_agent(core, [])
    assert "tool_search" not in names(a._tool_params(core.settings.s, agent_mod.llm.ref(*LOCAL)))


async def test_a_provider_that_refused_the_search_tool_gets_every_tool(core, catalog):
    """The only way out now (the setting is gone): _recover_from_refusal marks the provider."""
    a = await make_agent(core, [])
    a._tool_search_failed.add("opencode_go")
    tools = a._tool_params(core.settings.s, agent_mod.llm.ref(*LOCAL))
    assert set(names(tools)) == set(catalog) and "tool_search" not in names(tools)
    assert a._withheld(core.settings.s, agent_mod.llm.ref(*LOCAL)) == []
    assert "tool_search" in names(a._tool_params(core.settings.s, agent_mod.llm.ref("kimi", "k")))   # per provider


# --------------------------------------------------------------------------- a turn
async def test_a_found_tool_joins_the_next_requests_and_the_tools_before_it_stay_the_same(core, catalog):
    a = await provider_agent(core, [tool_turn(call("s1", "tool_search", query="water the garden plants", limit=2)),
                                    tool_turn(call("t1", "garden_water_plants", zone="front")),
                                    reply("Watered.")], *LOCAL)
    await run_turn(a, "water the garden")
    r = requests(a)
    t0, t1, t2 = (c["tools"] for c in r)
    assert names(t0) == ["weather", "calculate", "tool_search"]
    found = found_in(result_text(r[1]))
    assert found[0] == "garden_water_plants" and len(found) == 2
    assert t1[:3] == t0 and names(t1[3:]) == found                  # prefix identical, found tools appended in order
    assert t2 == t1                                                  # nothing new: the same list again
    assert result_text(r[2]) == "ran garden_water_plants"
    assert "cache_control" in json.dumps(t1[2]) and "cache_control" not in json.dumps(t1[3:])
    assert [d["text"] for t, d in core.events if t == "chat.delta"] == ["Watered."]


async def test_a_server_without_cache_markers_gets_none_and_the_same_prefix(core, catalog):
    a = await provider_agent(core, [tool_turn(call("s1", "tool_search", query="lamp color")), reply()], "ollama", "local")
    await run_turn(a)
    r = requests(a)
    assert "cache_control" not in json.dumps([c["tools"] for c in r], default=str)
    assert r[1]["tools"][:3] == r[0]["tools"] and len(r[1]["tools"]) > 3


async def test_the_search_result_is_a_tool_result_the_model_can_read(core, catalog):
    a = await provider_agent(core, [tool_turn(call("s1", "tool_search", query="train departures station")), reply()], *LOCAL)
    await run_turn(a)
    block = requests(a)[1]["messages"][-1]["content"][0]
    assert block["type"] == "tool_result" and block["tool_use_id"] == "s1" and "is_error" not in block
    assert "train_departures: Next train departures from a station." in block["content"][0]["text"]


async def test_a_deferred_tool_called_without_a_search_runs_and_is_loaded(core, catalog):
    a = await provider_agent(core, [tool_turn(call("t1", "lamp_color", color="red")), reply()], *LOCAL)
    await run_turn(a)
    r = requests(a)
    assert result_text(r[1]) == "ran lamp_color" and "is_error" not in r[1]["messages"][-1]["content"][0]
    assert names(r[0]["tools"]) == ["weather", "calculate", "tool_search"]
    assert names(r[1]["tools"]) == ["weather", "calculate", "tool_search", "lamp_color"]


async def test_a_name_no_tool_has_is_an_error_that_points_at_the_search_and_loads_nothing(core, catalog):
    a = await provider_agent(core, [tool_turn(call("t1", "lamp_dimmer", level="3")), reply()], *LOCAL)
    await run_turn(a)
    r = requests(a)
    block = r[1]["messages"][-1]["content"][0]
    assert block["is_error"] is True and "no tool called lamp_dimmer" in block["content"][0]["text"] and "tool_search" in block["content"][0]["text"]
    assert names(r[1]["tools"]) == names(r[0]["tools"])


async def test_a_tool_the_registry_holds_but_does_not_offer_never_runs(core, catalog):
    ran = []
    hidden = spec("hidden_thing", "Not on offer right now.", enabled=lambda c: False)

    async def handler(ctx, **kw):
        ran.append(1)
        return ToolResult.text("ran")
    hidden.handler = handler
    catalog["hidden_thing"] = hidden
    a = await provider_agent(core, [tool_turn(call("t1", "hidden_thing")), reply()], *LOCAL)
    await run_turn(a)
    assert not ran and requests(a)[1]["messages"][-1]["content"][0]["is_error"] is True
    assert "hidden_thing" not in names(requests(a)[1]["tools"])


async def test_searches_and_other_calls_in_one_response_all_get_their_result_in_call_order(core, catalog):
    a = await provider_agent(core, [tool_turn(call("t1", "weather", city="Oslo"), call("s1", "tool_search", query="lamp color"),
                                              call("t2", "lamp_on")), reply()], *LOCAL)
    await run_turn(a)
    blocks = requests(a)[1]["messages"][-1]["content"]
    assert [b["tool_use_id"] for b in blocks] == ["t1", "s1", "t2"]
    assert blocks[0]["content"][0]["text"] == "ran weather" and blocks[2]["content"][0]["text"] == "ran lamp_on"
    assert "lamp_color" in blocks[1]["content"][0]["text"]
    assert {"lamp_color", "lamp_on"} <= set(names(requests(a)[1]["tools"]))      # the found one and the called one


async def test_past_the_cap_the_oldest_tools_are_unloaded_and_the_model_is_told(core, catalog, monkeypatch):
    monkeypatch.setattr(ls, "MAX_LOADED", 3)
    a = await provider_agent(core, [tool_turn(call("s1", "tool_search", query="lamp color", limit=2)),
                                    tool_turn(call("s2", "tool_search", query="train departures station", limit=2)),
                                    tool_turn(call("s3", "tool_search", query="calendar events", limit=2)),
                                    reply()], *LOCAL)
    await run_turn(a)
    r = requests(a)
    f1, f2, f3 = (found_in(result_text(r[i])) for i in (1, 2, 3))
    tail = [names(c["tools"])[3:] for c in r]
    assert tail[0] == [] and tail[1] == f1                      # two found, under the cap
    assert tail[2] == [f1[1], *f2] and tail[3] == [f2[1], *f3]  # the oldest went first, the rest kept their order
    assert "unloaded" not in result_text(r[1])
    assert f"these were unloaded: {f1[0]}. Calling one by name loads it again." in result_text(r[2])
    assert f"these were unloaded: {f1[1]}, {f2[0]}. Calling one by name loads it again." in result_text(r[3])
    assert all(c["tools"][:3] == r[0]["tools"] for c in r)     # the tools before the loaded ones never moved


async def test_an_unloaded_tool_can_still_be_called_and_comes_back(core, catalog, monkeypatch):
    monkeypatch.setattr(ls, "MAX_LOADED", 2)
    a = await provider_agent(core, [tool_turn(call("s1", "tool_search", query="lamp color", limit=1)),
                                    tool_turn(call("s2", "tool_search", query="train departures", limit=1)),
                                    tool_turn(call("s3", "tool_search", query="calendar events", limit=1)),
                                    tool_turn(call("t1", "lamp_color", color="red")), reply()], *LOCAL)
    await run_turn(a)
    r = requests(a)
    assert "lamp_color" not in names(r[3]["tools"])                  # unloaded by the third search
    assert result_text(r[4]) == "ran lamp_color" and "lamp_color" in names(r[4]["tools"])


async def test_a_found_tool_the_turn_never_called_is_dropped_before_one_it_did(core, catalog, monkeypatch):
    monkeypatch.setattr(ls, "MAX_LOADED", 2)
    a = await provider_agent(core, [tool_turn(call("s1", "tool_search", query="lamp color", limit=1)),
                                    tool_turn(call("t1", "lamp_color", color="red")),
                                    tool_turn(call("s2", "tool_search", query="train departures", limit=1)),
                                    tool_turn(call("s3", "tool_search", query="calendar events", limit=1)),
                                    reply()], *LOCAL)
    await run_turn(a)
    last = names(requests(a)[-1]["tools"])[3:]
    assert last == ["lamp_color", found_in(result_text(requests(a)[-1]))[0]]      # the used one stays; the train tool went


# --------------------------------------------------------------------------- the next turn
async def test_the_next_turn_starts_with_the_tools_this_one_used_and_not_the_ones_it_only_found(core, catalog):
    a = await provider_agent(core, [tool_turn(call("s1", "tool_search", query="lamp color train departures", limit=4)),
                                    tool_turn(call("t1", "lamp_color", color="red")), reply("Red."), reply("Again.")], *LOCAL)
    await run_turn(a, "make it red")
    await run_turn(a, "again")
    r = requests(a)
    assert names(r[-1]["tools"]) == ["weather", "calculate", "tool_search", "lamp_color"]
    assert r[-1]["tools"][:3] == r[0]["tools"]
    assert a._carried == {"opencode_go": ["lamp_color"]}


async def test_what_is_carried_is_bounded_and_keeps_the_order_it_was_loaded_in(core, catalog, monkeypatch):
    monkeypatch.setattr(ls, "CARRY", 2)
    a = await provider_agent(core, [tool_turn(call("a", "lamp_on"), call("b", "lamp_off"), call("c", "lamp_color", color="x")),
                                    reply(), reply()], *LOCAL)
    await run_turn(a)
    assert a._carried == {"opencode_go": ["lamp_off", "lamp_color"]}
    await run_turn(a)
    assert names(requests(a)[-1]["tools"])[3:] == ["lamp_off", "lamp_color"]


async def test_clearing_the_chat_forgets_what_was_carried_and_another_provider_never_sees_it(core, catalog):
    a = await provider_agent(core, [tool_turn(call("t1", "lamp_on")), reply(), reply()], *LOCAL)
    await run_turn(a)
    assert a._carried == {"opencode_go": ["lamp_on"]}
    other = a._tool_params(core.settings.s, agent_mod.llm.ref("kimi", "k"), a._carried.get("kimi", []))
    assert "lamp_on" not in names(other)
    await core.hub.handlers["chat.clear"]({}, None)
    assert a._carried == {}
    await run_turn(a)
    assert names(requests(a)[-1]["tools"]) == ["weather", "calculate", "tool_search"]


async def test_a_carried_tool_that_is_gone_is_left_out(core, catalog):
    a = await provider_agent(core, [reply()], *LOCAL)
    a._carried["opencode_go"] = ["lamp_on", "tool_that_went_away"]
    await run_turn(a)
    assert names(requests(a)[0]["tools"])[3:] == ["lamp_on"]


# --------------------------------------------------------------------------- the record
async def test_a_local_search_is_recorded_like_a_server_one(core, catalog, caplog):
    caplog.set_level(logging.INFO, logger="connor.agent.toolsearch")
    a = await provider_agent(core, [tool_turn(call("s1", "tool_search", query="lamp color", limit=3)),
                                    tool_turn(call("t1", "lamp_color", color="red")), reply()], *LOCAL)
    await run_turn(a, "make it red")
    row = next(m for n, m in tool_rows() if n == "tool_search")
    assert row["input"] == {"query": "lamp color", "limit": 3} and row["summary"] == "lamp color"
    s = row["search"]
    assert s["local"] is True and s["answered"] is True and s["empty"] is False and s["limit"] == 3
    assert s["results"][0] == "lamp_color" and s["n_results"] == len(s["results"])
    assert isinstance(s["search_ms"], int) and s["search_ms"] >= 0 and s["iteration"] == 1
    line = [r.getMessage() for r in caplog.records if r.name == "connor.agent.toolsearch" and r.levelno == logging.INFO]
    assert len(line) == 1 and re.fullmatch(r"tool search: 1 search, \d+ ms, used \[lamp_color\], unused \[lamp_\w+, lamp_\w+\], "
                                           r"direct \[\], empty 0, unanswered 0, 3 iterations, done, local \(3 loaded\)", line[0]), line


async def test_a_deferred_tool_called_without_a_search_shows_as_direct_in_the_turn_line(core, catalog, caplog):
    caplog.set_level(logging.INFO, logger="connor.agent.toolsearch")
    a = await provider_agent(core, [tool_turn(call("t1", "lamp_on")), reply()], *LOCAL)
    await run_turn(a)
    line = [r.getMessage() for r in caplog.records if r.name == "connor.agent.toolsearch" and r.levelno == logging.INFO]
    assert line == ["tool search: 0 searches, 0 ms, used [], unused [], direct [lamp_on], empty 0, unanswered 0, "
                    "2 iterations, done, local (1 loaded)"]


async def test_a_search_with_no_match_is_empty_not_an_error(core, catalog):
    a = await provider_agent(core, [tool_turn(call("s1", "tool_search", query="qqqq wwww")), reply()], *LOCAL)
    await run_turn(a)
    s = next(m for n, m in tool_rows() if n == "tool_search")["search"]
    assert s["empty"] is True and s["results"] == [] and "error" not in s
    assert names(requests(a)[1]["tools"]) == names(requests(a)[0]["tools"])


async def test_a_search_without_a_query_is_a_tool_error_row(core, catalog):
    a = await provider_agent(core, [tool_turn(call("s1", "tool_search")), reply()], *LOCAL)
    await run_turn(a)
    n, meta = next((n, m) for n, m in tool_rows() if n == "tool_search")
    assert meta["status"] == "error" and meta["search"]["error"] == "no_query"
    assert requests(a)[1]["messages"][-1]["content"][0]["is_error"] is True


async def test_the_model_writing_the_query_is_timed_from_the_stream_events(core, catalog, monkeypatch):
    from test_toolsearch import Clock, EventMessages, starts, stops
    Clock.t = 100.0
    monkeypatch.setattr(toolsearch, "_now", lambda: Clock.t)      # the stream's own clock moves it
    u = call("s1", "tool_search", query="lamp color")
    a = await provider_agent(core, [], *LOCAL)
    a._client = NS(messages=EventMessages([
        {"events": [starts(0, u), 0.25, stops(0, u)], "content": [u], "stop_reason": "tool_use"},
        {"events": [NS(type="text", text="ok")], "content": [text_block("ok")], "stop_reason": "end_turn"}]))
    await run_turn(a)
    s = next(m for n, m in tool_rows() if n == "tool_search")["search"]
    assert s["query_ms"] == 250 and s["at_ms"] == 0 and s["local"] is True


# --------------------------------------------------------------------------- nothing else changes
def expected_server_side(a, core, specs, model, web):
    """The agent's tool list for a provider with server tool search, written out independently."""
    eager = agent_mod.EAGER_TOOLS
    out = []
    for t in specs:
        d = {"name": t.name, "description": t.description, "input_schema": t.params}
        if not (t.eager or t.name in eager):
            d["defer_loading"] = True
        out.append(d)
    return out + web + [{"type": "tool_search_tool_bm25_20251119", "name": "tool_search_tool_bm25"}]


@pytest.mark.parametrize("pid,model,web", [
    ("anthropic", "claude-haiku-5-5", [{"type": "web_search_20260318", "name": "web_search", "max_uses": 2,
                                         "user_location": {"type": "approximate", "timezone": "UTC"}},
                                        {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": 3}]),
    ("openrouter", "vendor/model", [{"type": "web_search_20260209", "name": "web_search", "max_uses": 2,
                                      "user_location": {"type": "approximate", "timezone": "UTC"}},
                                     {"type": "openrouter:web_fetch", "parameters": {"max_uses": 3}}])])
async def test_a_provider_with_server_tool_search_gets_exactly_the_tools_it_always_got(core, catalog, pid, model, web):
    a = await make_agent(core, [])
    tz = core.settings.s.general.timezone
    web = [(({**w, "user_location": {"type": "approximate", "timezone": tz}} if tz else
             {k: v for k, v in w.items() if k != "user_location"}) if "user_location" in w else w) for w in web]
    m = agent_mod.llm.ref(pid, model)
    assert agent_mod.llm.local_tool_search(m) is False and a._local_defers(core.settings.s, m) is False
    assert a._withheld(core.settings.s, m) == []
    want = expected_server_side(a, core, list(catalog.values()), m, web)
    last = max(i for i, t in enumerate(want) if not t.get("defer_loading") and not str(t.get("type", "")).startswith("openrouter:"))
    want[last] = {**want[last], "cache_control": EPHEMERAL}
    got = a._tool_params(core.settings.s, m)
    assert json.dumps(got, sort_keys=True) == json.dumps(want, sort_keys=True)
    assert json.dumps(a._tool_params(core.settings.s, m, ["lamp_on"]), sort_keys=True) == json.dumps(want, sort_keys=True)


async def test_a_turn_on_a_server_search_provider_never_calls_the_local_tool(core, catalog, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("local search used on a provider that has its own")
    monkeypatch.setattr(ls, "search", boom)
    monkeypatch.setattr(ls, "definition", boom)
    a = await provider_agent(core, [tool_turn(call("t1", "lamp_on")), reply()], "openrouter", "vendor/model")
    await run_turn(a)
    r = requests(a)
    assert result_text(r[1]) == "ran lamp_on"
    assert "tool_search" not in names(r[0]["tools"]) and "extra_body" in r[0]
    assert a._carried == {}


async def test_the_server_search_trace_is_what_it_was(core, catalog):
    t = toolsearch.SearchTrace()
    t.note_request([{"name": "x", "defer_loading": True}])
    assert t.local_name == "" and t.deferred == {"x"}
    t.begin_response()
    t.end_response([NS(type="tool_use", id="c1", name="tool_search", input={"query": "q"})])    # not a search without note_local
    assert t.searches == {} and t.called == ["tool_search"]
    assert "local" not in t.line()


async def test_a_400_that_names_tool_search_sends_every_tool_for_that_provider_from_then_on(core, catalog):
    a = await provider_agent(core, [{**OK_TURN, "raises": bad_request("tools.2.tool_search: unknown")}, reply()], *LOCAL)
    await run_turn(a)
    r = requests(a)
    assert names(r[0]["tools"])[-1] == "tool_search" and "tool_search" not in names(r[1]["tools"])
    assert set(names(r[1]["tools"])) == set(catalog) and a._tool_search_failed == {"opencode_go"}
    assert not [d for t, d in core.events if t == "chat.error"]


async def test_the_move_to_the_smart_model_of_the_same_provider_keeps_what_was_loaded(core, catalog):
    core.settings.update({"llm": {"fast_provider": "opencode_go", "fast_model": "fast-one", "smart_provider": "opencode_go",
                                  "smart_model": "smart-one", "route_to_smart": "captures"}})
    registry.tools["look_test"] = spec("look_test", "Looks at things.", eager=True)
    registry.tools["look_test"].smart = "vision"
    a = await make_agent(core, [tool_turn(call("s1", "tool_search", query="lamp color", limit=1)),
                                tool_turn(call("l1", "look_test")), reply()])
    a.client = lambda m=None: a._client
    await run_turn(a)
    r = requests(a)
    assert [str(c["model"]) for c in r] == ["fast-one", "fast-one", "smart-one"]
    assert names(r[2]["tools"])[-1] == "lamp_color" and r[2]["tools"][:len(r[1]["tools"])] == r[1]["tools"]


async def test_no_move_to_a_smart_model_whose_list_entry_has_tool_search_of_its_own(core, catalog, monkeypatch):
    """The fast model searches locally, the smart one (a Claude on the same gateway) would search natively:
    a switch would change how tools are offered mid-turn, so the turn stays on the fast model."""
    monkeypatch.setattr(provider_models, "_cache", {"models": {"opencode_go": {"fetched": 1, "models": [
        {"id": "fast-one"}, {"id": "smart-one", "tool_search": True}]}}, "tests": {}})
    core.settings.update({"llm": {"fast_provider": "opencode_go", "fast_model": "fast-one", "smart_provider": "opencode_go",
                                  "smart_model": "smart-one", "route_to_smart": "captures"}})
    registry.tools["look_test"] = spec("look_test", "Looks at things.", eager=True)
    registry.tools["look_test"].smart = "vision"
    a = await make_agent(core, [tool_turn(call("l1", "look_test")), reply()])
    a.client = lambda m=None: a._client
    await run_turn(a)
    r = requests(a)
    assert [str(c["model"]) for c in r] == ["fast-one", "fast-one"]
    assert names(r[1]["tools"])[-1] == "tool_search"
