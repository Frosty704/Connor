"""One real turn on DeepSeek through Connor's own AgentService, to see Connor's local tool search work for
real: only the everyday tools plus `tool_search` in the first request, the found tools appended after an
unchanged prefix, and a final answer. Dev only: scripts\\dev is export-ignored, so it is never in a release zip.

    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\live_toolsearch_check.py          LIVE: spends a few cents of the
                                                                                          DeepSeek key in the keyring
    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\live_toolsearch_check.py --dry   the same flow with a scripted stub
                                                                                          client: no key read, no network
    ... --dry --scenario sdk   the same, through the real anthropic SDK and an in-process fake HTTP server (httpx
                               MockTransport): proves the live code path (wrapper, streaming, usage) with no network
    options: --question "text"   --model deepseek-flash   --scenario good|no_search|loop|expensive|sdk (--dry only)

What runs, what doesn't:
  * One user turn, through AgentService._run_turn, with the real tool-list code (_tool_params, _local_defers,
    _exec_local, _exec_search) and the real local_search BM25. Nothing else of Connor starts: no module, MCP server,
    Discord, Hermes, voice or UI. Connor itself stays closed.
  * paths.DATA and the database are a temp folder (settings.json there holds only the module on/off map of
    data\\settings.json, and the defaults: no name, persona or location of the owner; the key stays in the keyring).
    The real data folder is checked for changes at the end.
  * The registry: connor.tools.load_all() plus the tool files of the enabled modules (as the owner's Connor
    registers them), plus fake MCP servers registered with the real naming and description shape. Every handler is a
    stub: a read-only tool answers canned text, anything else answers "not run in this test"; the calls are logged.
    No tool touches the PC, the network, files or Discord.
  * The real client is wrapped to record each request (tool count, size, names, message count) and the response's
    usage. The request itself is not changed, except that the SDK's own retries are off (a retry would be a request
    this script can't count). Web search is off in the settings, so no web tool is sent.
  * Hard caps: 6 model requests and USD 0.05 (usage x the provider table's prices, peak rate included). A request
    that would break the cap is not sent; the check after each response can overshoot by one response at most.
  * The key is never printed, logged or written: it is only read inside llm.get_client, and everything printed goes
    through llm.redact.

Exit code: 0 all checks pass, 1 a check failed, 2 the run couldn't start (no key, a guard refused).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "core"

MAX_REQUESTS = 6
COST_CAP_USD = 0.05
TURN_TIMEOUT_S = 150
QUESTION = "What will the air quality and pollen count be in Oslo tomorrow?"
PROVIDER = "deepseek"
LOCATION = "Oslo, Norway"             # a generic place for the prompt's location line, not the owner's
FIRST_REQUEST_MAX_TOOLS = 60          # the owner's Connor sends about 46; all of the tools would be over 140 here
CHARS_PER_TOKEN = 3.5                 # only for the estimate shown next to a request; the cost uses the real usage

# Core and module tools that only read something: they answer canned text. Everything else answers "not run".
READ_ONLY_CORE = {
    "calculate", "convert_units", "world_time", "weather", "wikipedia", "define_word", "date_math",
    "list_timers", "read_stopwatch", "now_playing", "get_volume", "list_notes", "list_todos",
    "crypto_price", "stock_quote", "currency_convert", "translation_status",
}
NOT_RUN = "not run in this test"
CANNED_CORE = {
    "weather": "Oslo: 6C, light rain, feels 3C, wind 14 km/h, humidity 82%. Tomorrow 8C/2C, cloudy, 30% chance of rain.",
    "world_time": "It is 14:05 in Oslo.",
    "calculate": "42",
    "now_playing": "Nothing is playing.",
    "list_timers": "No timers are running.",
}

# Fake MCP servers, generic: nothing here is real data. Raw MCP tool dicts, registered below by the same rule
# as MCPServersService._connect_locked (name mcp_<server>_<tool>, description '[MCP server 'x' (read-only)] ...').
_LOC = {"type": "string", "description": "Place name, for example a city."}
_DAY = {"type": "string", "description": "Date, YYYY-MM-DD. Omit for today."}


def _tool(name, desc, props=None, required=(), ro=True, canned=""):
    return {"name": name, "description": desc,
            "inputSchema": {"type": "object", "properties": props or {}, "required": list(required)},
            "annotations": {"readOnlyHint": ro}, "_canned": canned}


FAKE_SERVERS = {
    "skyview": ("Sky and environment data for any place: forecasts, air quality, pollen, UV, sun times and alerts.", [
        _tool("get_forecast", "Daily weather forecast for a place. Returns high and low temperature, conditions and rain "
              "chance for each day.", {"location": _LOC, "days": {"type": "integer", "description": "How many days."}},
              ["location"], canned="Oslo: tomorrow 8C/2C, cloudy, rain chance 30%."),
        _tool("get_hourly_forecast", "Hour by hour weather for the next day or two.", {"location": _LOC,
              "hours": {"type": "integer", "description": "How many hours ahead."}}, ["location"]),
        _tool("get_air_quality", "Air quality index and main pollutants for a place, today or on a later day.",
              {"location": _LOC, "date": _DAY}, ["location"],
              canned="Oslo, tomorrow: air quality index 42 (good). Main pollutant PM2.5 at 8 ug/m3, ozone 31 ug/m3."),
        _tool("get_pollen_forecast", "Pollen counts by type (tree, grass, weed) for a place over the coming days.",
              {"location": _LOC, "days": {"type": "integer", "description": "How many days."}}, ["location"],
              canned="Oslo, tomorrow: birch pollen low (12 grains/m3), grass moderate (38), weed low (4). Overall moderate."),
        _tool("get_uv_index", "UV index and burn time for a place and day.", {"location": _LOC, "date": _DAY}, ["location"]),
        _tool("get_sun_times", "Sunrise, sunset and day length for a place and day.", {"location": _LOC, "date": _DAY},
              ["location"]),
        _tool("get_weather_alerts", "Active weather warnings for a place (storm, flood, heat).", {"location": _LOC}, ["location"]),
        _tool("get_rain_radar", "Where rain is falling near a place right now and where it is heading.", {"location": _LOC}, ["location"]),
        _tool("get_past_weather", "What the weather was on a past date at a place.", {"location": _LOC, "date": _DAY},
              ["location", "date"]),
        _tool("subscribe_to_alerts", "Send a notification whenever a warning is issued for a place.", {"location": _LOC},
              ["location"], ro=False),
    ]),
    "jukebox": ("Music library and player: search songs, see and change the queue, playlists and listening history.", [
        _tool("search_tracks", "Search the music library by song title, artist or album.",
              {"query": {"type": "string", "description": "Words to search for."}}, ["query"]),
        _tool("get_track_info", "Details of one song: album, year, length and genre.",
              {"track_id": {"type": "string", "description": "Song id from a search."}}, ["track_id"]),
        _tool("get_queue", "The songs waiting to play, in order."),
        _tool("add_to_queue", "Add a song to the end of the play queue.",
              {"track_id": {"type": "string", "description": "Song id from a search."}}, ["track_id"], ro=False),
        _tool("play_track", "Start playing a song now.", {"track_id": {"type": "string", "description": "Song id."}},
              ["track_id"], ro=False),
        _tool("skip_track", "Skip to the next song in the queue.", ro=False),
        _tool("list_playlists", "The names of the saved playlists."),
        _tool("get_playlist", "The songs in one playlist.", {"name": {"type": "string", "description": "Playlist name."}},
              ["name"]),
        _tool("create_playlist", "Make a new playlist.", {"name": {"type": "string", "description": "Playlist name."}},
              ["name"], ro=False),
        _tool("get_listening_history", "Songs played recently, newest first.",
              {"days": {"type": "integer", "description": "How many days back."}}),
        _tool("get_recommendations", "Songs to try next, based on what was played lately."),
        _tool("like_track", "Mark a song as liked.", {"track_id": {"type": "string", "description": "Song id."}},
              ["track_id"], ro=False),
    ]),
    "homehub": ("Smart home: lights, thermostat, door locks, cameras, energy use and scenes.", [
        _tool("list_lights", "Every light in the house and whether it is on."),
        _tool("set_light", "Turn a light on or off, or change its brightness.",
              {"light": {"type": "string", "description": "Light name."}, "state": {"type": "string", "description": "on or off."}},
              ["light"], ro=False),
        _tool("get_thermostat", "Current and target temperature of each room."),
        _tool("set_thermostat", "Set the target temperature of a room.",
              {"room": {"type": "string", "description": "Room name."}, "degrees": {"type": "number", "description": "Target."}},
              ["room", "degrees"], ro=False),
        _tool("list_door_locks", "Each door lock and whether it is locked."),
        _tool("lock_door", "Lock a door.", {"door": {"type": "string", "description": "Door name."}}, ["door"], ro=False),
        _tool("get_energy_usage", "Electricity used today and this month."),
        _tool("list_cameras", "The cameras and whether they are online."),
        _tool("list_scenes", "The saved scenes (movie night, away, morning)."),
        _tool("run_scene", "Run a saved scene.", {"scene": {"type": "string", "description": "Scene name."}}, ["scene"], ro=False),
    ]),
}


# ------------------------------------------------------------------------------------------------ pure parts
def tool_name_of(t: dict) -> str:
    return t.get("name") or t.get("type") or "?"


def tools_chars(tools) -> int:
    return len(json.dumps(tools, ensure_ascii=False, separators=(",", ":"), default=str))


def found_in(text: str) -> list[str]:
    """The tool names a tool_search result lists ("- name: description" lines)."""
    return re.findall(r"^- (\w+):", text or "", re.M) if (text or "").startswith("Loaded, call them now:") else []


def search_result_names(messages) -> list[str]:
    """The tools the tool_search result in a request's newest message listed (empty when it holds none)."""
    try:
        content = messages[-1]["content"]
        out: list[str] = []
        for b in content if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                inner = b.get("content")
                for x in inner if isinstance(inner, list) else [inner]:
                    text = x.get("text") if isinstance(x, dict) else x
                    out += found_in(text if isinstance(text, str) else "")
        return out
    except Exception:
        return []


def analyze(reqs: list[dict]) -> None:
    """Adds to each request record: has_search, prefix_ok (the earlier request's tools are an unchanged prefix) and
    added (the tools at the end that the previous request didn't have)."""
    prev: list[str] | None = None
    for r in reqs:
        names = r["names"]
        r["has_search"] = "tool_search" in names
        if prev is None:
            r["prefix_ok"], r["added"] = True, []
        else:
            r["prefix_ok"] = names[:len(prev)] == prev
            r["added"] = names[len(prev):] if r["prefix_ok"] else [n for n in names if n not in prev]
        prev = names


def evaluate(reqs: list[dict], answer: str, n_all: int, *, aborted: str = "", errors=(), web_tools=(),
             real_data_changed=(), cost_cap: float = COST_CAP_USD, max_requests: int = MAX_REQUESTS,
             handlers_all_stubs: bool = True) -> list[tuple[str, bool, str]]:
    """The checks: (name, ok, detail). Every one must be ok for the run to pass."""
    analyze(reqs)
    out: list[tuple[str, bool, str]] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        out.append((name, bool(ok), detail))

    first = reqs[0] if reqs else None
    add("first request is small, with tool_search",
        bool(first) and first["tools"] <= FIRST_REQUEST_MAX_TOOLS and first["tools"] * 2 < n_all and first["has_search"],
        f"{first['tools'] if first else 0} tools in the first request, {n_all} if every tool were sent "
        f"(the owner's Connor: about 46 of about 234); tool_search {'in' if first and first['has_search'] else 'NOT in'} it")
    searched = [i for i, r in enumerate(reqs) if "tool_search" in r.get("calls", [])]
    add("tool_search was called", bool(searched),
        f"called in request {', '.join(str(i + 1) for i in searched)}" if searched else "the model never called it")
    appended, problems = [], []
    for i, r in enumerate(reqs[1:], start=2):
        if not r["prefix_ok"]:
            problems.append(f"request {i}: the earlier tools are not an unchanged prefix")
        found = r.get("found", [])
        if found:
            want = [n for n in found if n not in reqs[i - 2]["names"]]
            if r["added"] == want and want:
                appended.append(f"request {i}: +{len(want)}")
            else:
                problems.append(f"request {i}: the search found {found}, the request added {r['added']}")
    add("found tools appended after an unchanged prefix", bool(appended) and not problems,
        "; ".join(problems) if problems else ("; ".join(appended) if appended else "no search result put a tool into a later request"))
    last = reqs[-1] if reqs else None
    add("a final text answer", bool(answer.strip()) and bool(last) and last.get("stop") == "end_turn" and not last.get("calls"),
        f"{len(answer.strip())} characters, last response stopped with {last.get('stop') if last else None!r}")
    cost = sum(r.get("cost", 0.0) for r in reqs)
    add("within the caps and no error", not aborted and not list(errors) and len(reqs) <= max_requests and cost <= cost_cap,
        aborted or (f"{len(reqs)} requests (cap {max_requests}), ${cost:.5f} (cap ${cost_cap:.2f})"
                    + (f", errors: {list(errors)[:2]}" if errors else "")))
    add("no web tool sent", not list(web_tools), f"web tools: {list(web_tools)}" if web_tools else "web search is off")
    add("every tool handler is a stub", handlers_all_stubs, "")
    add("the real data folder is untouched", not real_data_changed, ", ".join(real_data_changed[:5]))
    return out


def snapshot(folder: Path) -> dict[str, tuple[int, int]]:
    """Files directly in a folder (and its logs folder) -> (size, mtime ns): to see that nothing was written there."""
    out: dict[str, tuple[int, int]] = {}
    for d in (folder, folder / "logs"):
        try:
            for p in d.iterdir():
                if p.is_file():
                    st = p.stat()
                    out[str(p.relative_to(folder))] = (st.st_size, st.st_mtime_ns)
        except OSError:
            pass
    return out


def changed(before: dict, after: dict) -> list[str]:
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


# ------------------------------------------------------------------------------------------------ the recorder
class CapExceeded(Exception):
    """Raised instead of sending a request that would break a cap. The agent turns it into a failed turn."""


class Recorder:
    """Wraps a client (the real anthropic one, or the scripted stub) and records every request and response. The
    request goes through unchanged."""

    def __init__(self, inner, model, cost_of, price_in: float, peak_mult: float, *, max_requests: int, cost_cap: float):
        self.inner, self.model_ref, self.model = inner, model, str(model)      # model_ref: the llm.Model, for pricing
        self.cost_of, self.price_in, self.peak_mult = cost_of, price_in, peak_mult
        self.max_requests, self.cost_cap = max_requests, cost_cap
        self.reqs: list[dict] = []
        self.aborted = ""
        self.messages = self                      # client.messages.stream(...)

    @property
    def spent(self) -> float:
        return sum(r.get("cost", 0.0) for r in self.reqs)

    def stream(self, **kw):
        n = len(self.reqs)
        if n >= self.max_requests:
            self.aborted = f"stopped before request {n + 1}: the cap is {self.max_requests} model requests"
            raise CapExceeded(self.aborted)
        if self.spent > self.cost_cap:
            self.aborted = f"stopped before request {n + 1}: ${self.spent:.4f} spent, over the ${self.cost_cap:.2f} cap"
            raise CapExceeded(self.aborted)
        if str(kw.get("model")) != self.model:
            self.aborted = f"stopped: a request for model {str(kw.get('model'))!r}, not {self.model!r}"
            raise CapExceeded(self.aborted)
        tools = kw.get("tools") or []
        est_in = math.ceil((tools_chars(tools) + tools_chars(kw.get("system")) + tools_chars(kw.get("messages"))) / 3.0)
        worst = est_in * self.price_in * self.peak_mult / 1e6
        if self.spent + worst > self.cost_cap:
            self.aborted = (f"stopped before request {n + 1}: ${self.spent:.4f} spent plus about ${worst:.4f} for its "
                            f"input would pass the ${self.cost_cap:.2f} cap")
            raise CapExceeded(self.aborted)
        rec = {"n": n + 1, "model": str(kw.get("model")), "tools": len(tools), "chars": tools_chars(tools),
               "names": [tool_name_of(t) for t in tools if isinstance(t, dict)], "messages": len(kw.get("messages") or []),
               "system_chars": tools_chars(kw.get("system")), "found": search_result_names(kw.get("messages") or []), "calls": [], "stop": None, "usage": {}, "cost": 0.0}
        self.reqs.append(rec)
        return _Manager(self.inner.messages.stream(**kw), rec, self)


class _Manager:
    def __init__(self, inner, rec, owner):
        self._inner, self._rec, self._owner = inner, rec, owner

    async def __aenter__(self):
        return _Stream(await self._inner.__aenter__(), self._rec, self._owner)

    async def __aexit__(self, *exc):
        return await self._inner.__aexit__(*exc)


class _Stream:
    def __init__(self, inner, rec, owner):
        self._inner, self._rec, self._owner = inner, rec, owner

    def __aiter__(self):
        return self._inner.__aiter__()

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def get_final_message(self):
        final = await self._inner.get_final_message()
        rec, u = self._rec, getattr(final, "usage", None)
        rec["stop"] = getattr(final, "stop_reason", None)
        rec["calls"] = [b.name for b in getattr(final, "content", []) or [] if getattr(b, "type", "") == "tool_use"]
        if u is not None:
            cost, t = self._owner.cost_of(self._owner.model_ref, u)
            rec["cost"] = float(cost)
            rec["usage"] = {"input": t["input"], "output": t["output"], "cache_read": t["cache_read"],
                            "cache_write": t["cache_write"]}
        return final


# ------------------------------------------------------------------------------------------------ the stub client
class StubStream:
    def __init__(self, script: dict):
        self.script = script

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for b in self.script["content"]:
            if b.type == "tool_use":
                yield NS(type="content_block_start", content_block=b)
        for t in self.script.get("text", []):
            yield NS(type="text", text=t)

    async def get_final_message(self):
        return NS(content=self.script["content"], stop_reason=self.script["stop_reason"], usage=self.script["usage"])


class StubMessages:
    """Scripted replies: search -> call -> answer, reacting to what the real local search returned. `scenario`:
    good (the above; sdk is the same through the real SDK), no_search (answers at once), loop (searches forever),
    expensive (reports a huge input)."""

    def __init__(self, scenario: str):
        self.scenario, self.calls = scenario, 0

    def stream(self, **kw):
        return StubStream(self.plan(kw))

    def plan(self, kw: dict) -> dict:
        """The scripted reply to one request: {text, content blocks, stop_reason, usage}."""
        self.calls += 1
        i = self.calls
        chars = tools_chars(kw.get("tools")) + tools_chars(kw.get("system")) + tools_chars(kw.get("messages"))
        usage = NS(input_tokens=round(chars / CHARS_PER_TOKEN), output_tokens=40, cache_read_input_tokens=0,
                   cache_creation_input_tokens=0)
        if self.scenario == "expensive":
            usage.input_tokens = 2_000_000
        found = search_result_names(kw.get("messages") or [])

        def use(name, **args):
            return {"text": [], "content": [NS(type="tool_use", id=f"stub_{i}", name=name, input=args)],
                    "stop_reason": "tool_use", "usage": usage}

        def say(text):
            return {"text": [text], "content": [NS(type="text", text=text, citations=None)], "stop_reason": "end_turn",
                    "usage": usage}
        if self.scenario == "no_search":
            return say("I can't look up air quality or pollen, sorry.")
        if self.scenario == "loop":
            return use("tool_search", query=f"air quality pollen forecast {i}", limit=2)
        if i == 1:
            return use("tool_search", query="skyview air quality pollen forecast", limit=3)
        if found and i == 2:
            pick = next((n for n in found if "air_quality" in n), found[0])
            return use(pick, location="Oslo", date="tomorrow")
        return say("Tomorrow in Oslo the air quality should be good, an index of 42, and the pollen count "
                   "is moderate, mostly grass.")


def sse(script: dict) -> bytes:
    """A scripted reply as the server-sent events of the Messages API's streaming format."""
    u = script["usage"]
    out = [("message_start", {"type": "message_start", "message": {
        "id": "msg_stub", "type": "message", "role": "assistant", "model": "stub", "content": [], "stop_reason": None,
        "stop_sequence": None, "usage": {"input_tokens": u.input_tokens, "output_tokens": 1}}})]
    for idx, b in enumerate(script["content"]):
        if b.type == "tool_use":
            out.append(("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {
                "type": "tool_use", "id": b.id, "name": b.name, "input": {}}}))
            out.append(("content_block_delta", {"type": "content_block_delta", "index": idx, "delta": {
                "type": "input_json_delta", "partial_json": json.dumps(b.input)}}))
        else:
            out.append(("content_block_start", {"type": "content_block_start", "index": idx,
                                                "content_block": {"type": "text", "text": ""}}))
            out.append(("content_block_delta", {"type": "content_block_delta", "index": idx,
                                                "delta": {"type": "text_delta", "text": b.text}}))
        out.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))
    out.append(("message_delta", {"type": "message_delta", "delta": {"stop_reason": script["stop_reason"], "stop_sequence": None},
                                  "usage": {"output_tokens": u.output_tokens}}))
    out.append(("message_stop", {"type": "message_stop"}))
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in out).encode("utf-8")


def sdk_client_with_fake_server(stub: StubMessages):
    """The real anthropic client, pointed at DeepSeek's address, whose HTTP layer is a function in this process:
    nothing leaves it. The dummy key is not a key."""
    import anthropic
    try:
        import httpx2 as httpx            # what anthropic 2.x runs on
    except ImportError:
        import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.deepseek.com" and request.url.path.endswith("/messages"), str(request.url)
        body = json.loads(request.content)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse(stub.plan(body)))
    return anthropic.AsyncAnthropic(api_key="dry-run-not-a-key", base_url="https://api.deepseek.com/anthropic",
                                    http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


# ------------------------------------------------------------------------------------------------ the registry
def register_fakes(registry, tool_spec_cls, mcp_service) -> dict[str, str]:
    """The fake MCP servers, registered as MCPServersService._connect_locked does. -> {tool name: canned text or ''}."""
    canned: dict[str, str] = {}
    taken = set(registry.tools)
    for server, (_summary, tools) in FAKE_SERVERS.items():
        for t in tools:
            name = mcp_service.tool_name(server, t["name"], taken)
            taken.add(name)
            ro = " (read-only)" if mcp_service.is_read_only(t) else ""
            registry.add(tool_spec_cls(
                name=name, description=f"[MCP server '{server}'{ro}] {t['description']}"[:1024],
                params=mcp_service.input_schema(t), handler=None, category="mcp", module=mcp_service.MODULE_ID, eager=False))
            canned[name] = t.get("_canned", "")
    return canned


def directory_prompt(mcp_service, directory) -> str:
    """The system-prompt line the MCP module adds (MCPServersService.directory_prompt), for the fake servers."""
    lines = []
    for server, (summary, tools) in FAKE_SERVERS.items():
        taken: set[str] = set()
        reg = {}
        for t in tools:
            n = mcp_service.tool_name(server, t["name"], taken)
            taken.add(n)
            reg[t["name"]] = n
        keys = ", ".join(reg.get(n, n) for n in directory.key_tools(server, tools, 6))
        lines.append(f"  - {server}: {summary.rstrip('.')}. Tools named mcp_{server}_* (e.g. {keys}).")
    return ("- Connected MCP servers (their tools load through tool search - search with the server name "
            "plus the task words). When one of them covers a request, use it INSTEAD of web search; use "
            "the web only for what they don't cover. \"check X\" / \"use X\" naming a server means that "
            "server:\n" + "\n".join(lines))


def install_stubs(registry, tool_result_cls, canned: dict[str, str], log: list[dict]) -> int:
    """Replace every handler in the registry with a stub. -> how many."""
    def make(name: str, read_only: bool, text: str):
        async def stub(ctx, **args):
            entry = {"tool": name, "args": {k: (str(v)[:60]) for k, v in args.items()},
                     "ran": "read-only, canned" if read_only else "refused: not read-only"}
            log.append(entry)
            return tool_result_cls.text(text if read_only else NOT_RUN)
        stub._stub = True
        return stub
    n = 0
    for name, spec in registry.tools.items():
        read_only = name in READ_ONLY_CORE or (spec.category == "mcp" and "(read-only)" in (spec.description or "")[:80])
        text = canned.get(name) or CANNED_CORE.get(name) or f"(canned) {name}: nothing to report in this test."
        spec.handler = make(name, read_only, text)
        n += 1
    return n


# ------------------------------------------------------------------------------------------------ the run
def cheapest_model(providers_mod, usage_mod, override: str | None) -> tuple[str, str]:
    """The cheapest model of the provider table's DeepSeek list (price in plus price out per million tokens)."""
    if override:
        return override, "chosen with --model"
    models = list(providers_mod.get(PROVIDER).static_models)
    priced = [(sum(usage_mod._price(m, 0)[i] for i in (0, 3)), m) for m in models]
    price, pick = min(priced)
    return pick, f"cheapest of {', '.join(models)} by the table's prices (${price:.2f} per million tokens, input + output)"


def peak_multiplier(usage_mod) -> float:
    return 2.0 if usage_mod._deepseek_peak() else 1.0


async def run(args) -> int:
    live = not args.dry
    os.environ.setdefault("CONNOR_NO_BG_INDEX", "1")
    sys.path.insert(0, str(CORE))
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    tmp = Path(tempfile.mkdtemp(prefix="live-toolsearch-"))
    real_data = ROOT / "data"
    before = snapshot(real_data)
    try:
        return await _run(args, live, tmp, real_data, before)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def _run(args, live: bool, tmp: Path, real_data: Path, before: dict) -> int:
    data = tmp / "data"
    (data / "cache").mkdir(parents=True)
    from connor import paths, providers, secrets
    paths.DATA, paths.CACHE, paths.LOGS = data, data / "cache", data / "logs"
    paths.DB_PATH, paths.SETTINGS_PATH = data / "connor.sqlite3", data / "settings.json"
    from connor import db as dbmod
    dbmod.db.path, dbmod.db._conn = data / "connor.sqlite3", None

    key_name = providers.get(PROVIDER).key
    if not live:
        def no_key(name):
            raise AssertionError(f"--dry must not read a secret ({name})")
        secrets.get = no_key
    elif not secrets.get(key_name):
        print(f"No {PROVIDER} key in the keyring ({key_name}); nothing was sent.")
        return 2

    from connor import llm, usage as usage_mod
    from connor.config import SettingsStore
    from connor.modules import discover, import_tools, migrate, register_settings_models
    from connor.modules.mcp_servers import directory, service as mcp_service
    from connor.tools import load_all, registry
    from connor.tools.base import ToolResult, ToolSpec

    model_id, why = cheapest_model(providers, usage_mod, args.model)

    # settings: the owner's module on/off map and nothing else of theirs
    register_settings_models()
    enabled_map: dict[str, bool] = {}
    try:
        enabled_map = dict(json.loads((real_data / "settings.json").read_text(encoding="utf-8")).get("modules", {}).get("enabled") or {})
    except (OSError, ValueError, AttributeError):
        pass
    (data / "settings.json").write_text(json.dumps({"modules": {"enabled": enabled_map, "migrated": list(migrate.ALL_STEPS)}}),
                                        encoding="utf-8")
    store = SettingsStore(data / "settings.json")
    store.update({"llm": {"fast_provider": PROVIDER, "fast_model": model_id, "smart_provider": PROVIDER, "smart_model": model_id,
                          "web": False, "fast_effort": "default", "smart_effort": "default"},
                  "general": {"location": LOCATION}})
    s = store.s
    enabled_modules = sorted(k for k, v in (s.modules.enabled or {}).items() if v and k in discover())

    # registry: core tools, the enabled modules' tool files (imported, never started), fake MCP servers; all stubs
    load_all()
    import_tools(*enabled_modules)
    canned = register_fakes(registry, ToolSpec, mcp_service)
    stub_log: list[dict] = []
    n_stubs = install_stubs(registry, ToolResult, canned, stub_log)
    missing_ro = sorted(READ_ONLY_CORE - set(registry.tools))

    class Modules:                                   # every imported module counts as running; none was started
        def is_running(self, mid):
            return True

        def prompt_fragments(self):
            return [directory_prompt(mcp_service, directory)]

        def turn_hints(self, text):
            return []

    from connor.hub import Hub

    class ScriptCore:
        def __init__(self):
            self.hub = Hub()
            self.hub.bind_loop(asyncio.get_running_loop())
            self.settings, self.services, self.modules = store, {}, Modules()

        def file_url(self, p):
            return f"file:///{p}"

    core = ScriptCore()
    events: list[tuple[str, dict]] = []
    core.hub.on_event(lambda t, d: events.append((t, d)))
    trace_lines: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record):
            m = record.getMessage()
            if m.startswith("tool search:"):
                trace_lines.append(m)
    tlog = logging.getLogger("connor.agent.toolsearch")
    tlog.setLevel(logging.INFO)
    tlog.addHandler(Grab())

    from connor.agent import service as agent_mod
    model = llm.fast(s)
    price_in = usage_mod._price(model_id, 0)[0]
    if live:
        real = llm.get_client(model)
        if real is None:
            print("No client for the provider; nothing was sent.")
            return 2
        host = str(getattr(real, "base_url", ""))
        if "api.deepseek.com" not in host:
            print(f"The client points at {host!r}, not DeepSeek; nothing was sent.")
            return 2
        inner = real.with_options(max_retries=0)
    elif args.scenario == "sdk":
        inner = sdk_client_with_fake_server(StubMessages("good")).with_options(max_retries=0)
    else:
        inner = NS(messages=StubMessages(args.scenario))
    rec = Recorder(inner, model, usage_mod.cost_of, price_in, peak_multiplier(usage_mod),
                   max_requests=MAX_REQUESTS, cost_cap=COST_CAP_USD)

    agent = agent_mod.AgentService(core)
    await agent.start()
    agent.client = lambda m=None: rec
    n_all = len(registry.available(core))
    n_deferred = len([t for t in registry.available(core) if not (t.eager or t.name in agent_mod.EAGER_TOOLS)])

    mode = ("LIVE: real DeepSeek requests" if live else "DRY: real SDK, in-process fake server, no key, no network"
            if args.scenario == "sdk" else "DRY: stub client, no key, no network")
    print(f"== Connor local tool search check: {PROVIDER} {model_id}, {mode} ==")
    print(f"model: {model_id} ({why})")
    print(f"registry: {n_all} tools available, {n_all - n_deferred} sent every request, {n_deferred} found by tool_search "
          f"({sum(len(t) for _, t in FAKE_SERVERS.values())} of them fake MCP tools on {', '.join(FAKE_SERVERS)}); "
          f"modules imported, not started: {', '.join(enabled_modules) or 'none'}")
    print(f"settings: temp copy, both models {model_id}, web search off, location {LOCATION!r}; {n_stubs} stub handlers"
          + (f"; read-only names not in the registry: {missing_ro}" if missing_ro else ""))
    print(f"caps: {MAX_REQUESTS} requests, ${COST_CAP_USD:.2f} (DeepSeek peak rate x{rec.peak_mult:g} now)")
    print(f"question: {args.question}\n")

    err: str = ""
    try:
        await agent.submit(args.question)
        await asyncio.wait_for(agent._task, TURN_TIMEOUT_S)
    except asyncio.TimeoutError:
        err = f"the turn did not finish in {TURN_TIMEOUT_S} s"
        await agent.cancel(silent=True)
    except Exception as e:                       # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
    await agent.stop()

    reqs = rec.reqs
    errors = [llm.redact(f"{d.get('error', '')} {d.get('detail', '')}".strip())[:400] for t, d in events if t == "chat.error"]
    if err:
        errors.append(llm.redact(err)[:400])
    answer = next((d.get("text", "") for t, d in reversed(events) if t == "chat.done"), "")
    web_tools = sorted({n for r in reqs for n in r["names"] if n.startswith("web_")})
    all_stubs = all(getattr(t.handler, "_stub", False) for t in registry.tools.values())
    checks = evaluate(reqs, answer, n_all, aborted=rec.aborted, errors=errors, web_tools=web_tools,
                      real_data_changed=changed(before, snapshot(real_data)), handlers_all_stubs=all_stubs)

    print("-- requests --")
    if reqs:
        print(f"first request: system prompt {reqs[0]['system_chars']} chars; tools in order: {', '.join(reqs[0]['names'])}")
    for r in reqs:
        u = r["usage"]
        added = f"added {', '.join(r['added'])}" if r["added"] else "added nothing" if r["n"] > 1 else "first request"
        pre = "" if r["n"] == 1 else f"; earlier {reqs[r['n'] - 2]['tools']} tools an unchanged prefix: {'yes' if r['prefix_ok'] else 'NO'}"
        print(f"#{r['n']}: {r['tools']} tools, {r['chars']} chars (~{round(r['chars'] / CHARS_PER_TOKEN)} tokens), tool_search "
              f"{'in' if r['has_search'] else 'NOT in'} the list, {r['messages']} messages; {added}{pre}")
        print(f"    billed: input {u.get('input', '?')}, cache read {u.get('cache_read', '?')}, output {u.get('output', '?')} "
              f"-> ${r['cost']:.5f}; model called: {', '.join(r['calls']) or 'nothing (text answer)'}; stop {r['stop']}")
    print("\n-- tool calls, in order (every handler is a stub) --")
    ran_log = list(stub_log)
    shown = 0
    for t, d in events:
        if t != "chat.tool" or d.get("status") == "running":
            continue
        shown += 1
        if d.get("name") == "tool_search":
            print(f"  tool_search {json.dumps(d.get('input'), ensure_ascii=False)} -> {d.get('status')}, in Connor's own search")
        else:
            e = ran_log.pop(0) if ran_log else {"ran": "?"}
            print(f"  {d.get('name')} {json.dumps(d.get('input'), ensure_ascii=False)} -> {e['ran']}: {(d.get('summary') or '')[:90]}")
    if not shown:
        print("  none")
    if errors:
        print("\n-- errors (redacted) --")
        for e in errors:
            print("  " + e)
    print(f"\n-- answer --\n{llm.redact(answer).strip() or '(none)'}")
    t_in = sum(r['usage'].get('input', 0) + r['usage'].get('cache_read', 0) for r in reqs)
    t_out = sum(r['usage'].get('output', 0) for r in reqs)
    cost = sum(r["cost"] for r in reqs)
    recorded = dbmod.db.query_sync("SELECT COALESCE(SUM(cost),0) c FROM api_usage")[0]["c"] if reqs else 0.0
    print(f"\n-- totals --\n{len(reqs)} requests; input {t_in} tokens, output {t_out} tokens; cost ${cost:.5f} "
          f"(Connor's own usage record in the temp database: ${recorded:.5f})")
    print("\n-- the turn's log line --")
    print("\n".join(trace_lines) or "(none: tool search was not in play)")
    print("\n-- checks --")
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f": {detail}" if detail else ""))
    ok_all = all(ok for _, ok, _ in checks)
    ran = [e for e in stub_log if e["ran"].startswith("read-only")]
    if not any(r.get("calls") and r["calls"] != ["tool_search"] for r in reqs):
        print("note: the model never called a tool it found")
    elif not any(e["tool"].startswith("mcp_") for e in ran):
        print("note: the model called no fake MCP tool")
    print("\nRESULT:", "all checks pass" if ok_all else "A CHECK FAILED")
    return 0 if ok_all else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="One live DeepSeek turn through Connor's local tool search.")
    ap.add_argument("--dry", action="store_true", help="scripted stub client: no key, no network")
    ap.add_argument("--question", default=QUESTION)
    ap.add_argument("--model", help="a DeepSeek model id (default: the cheapest in the provider table)")
    ap.add_argument("--scenario", default="good", choices=["good", "no_search", "loop", "expensive", "sdk"],
                    help="--dry only: what the stub does")
    args = ap.parse_args(argv)
    if args.scenario != "good" and not args.dry:
        ap.error("--scenario needs --dry")
    return asyncio.run(run(args))


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)           # native libraries some tool files import can crash at interpreter exit (see tests/conftest.py)
