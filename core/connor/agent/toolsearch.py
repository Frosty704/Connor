"""Watching the model's tool searches. Observation only: nothing here touches a request, a tool list,
a message or the flow of a turn, and nothing here may fail a turn (every entry point swallows its own
errors).

A search is a server tool: in one streamed response a `server_tool_use` block (name
`tool_search_tool_bm25`, input {query, limit?}) is followed by a `tool_search_tool_result` block that
holds `tool_reference`s. Three moments are timed per search:
  start   the server_tool_use block starts   (the model begins writing the query)
  stop    that block's content_block_stop    (query written, the search runs)
  result  the result block starts            (the results are back)
  query_ms = stop - start, search_ms = result - stop.
Keywords and tool names only: the query is already in the chat log's tool row, and no request text is
kept. Providers other than Anthropic may stream these blocks differently (or not at all): the final
message is read too, so a search still counts, only without timings.

A provider without server tool search gets Connor's own (local_search.py): its `tool_search` is a client
tool, so the model's call arrives as a `tool_use` block and the agent runs the search. The trace times
the query the same way (the block's start and stop), the agent hands it the result (`local_begin`,
`local_end`, the search's own ms), and the row's search meta says `local: true`. That tool is a search,
not a tool the turn "used"; the deferred tools aren't flagged `defer_loading` there (they aren't sent
until found), so `note_local` tells the trace which they are.

Per turn the trace answers: how many searches, how long they took, which returned tools the turn then
called (used), which it never called (unused), and which deferred tools it called without any search
here (direct). One INFO line goes to connor.log when the turn ends, however it ends.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

MAX_NAMES = 50          # tool names kept in one row's meta
LOG_NAMES = 12          # tool names shown per list in the log line


def _now() -> float:
    """The clock for all timings (tests replace it)."""
    return time.perf_counter()


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """A field of an SDK object or of a plain dict."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def is_search_name(name: Any) -> bool:
    return isinstance(name, str) and name.startswith("tool_search")


def references(content: Any) -> tuple[list[str], str]:
    """-> (tool names in the order returned, error code) from a search result's content: a result
    object, a list of them, or bare tool_reference items."""
    names: list[str] = []
    error = ""
    items = list(content) if isinstance(content, (list, tuple)) else [content]
    for it in items:
        if it is None:
            continue
        if _get(it, "type") == "tool_reference":
            n = _get(it, "tool_name") or _get(it, "name")
            if isinstance(n, str) and n:
                names.append(n)
            continue
        refs = _get(it, "tool_references")
        if isinstance(refs, (list, tuple)):
            names += references(list(refs))[0]
        code = _get(it, "error_code")
        if code and not error:
            error = str(code)
    return names, error


def _ms(a: float | None, b: float | None) -> int | None:
    return None if a is None or b is None else max(0, round((b - a) * 1000))


def _unique(seq) -> list[str]:
    return list(dict.fromkeys(seq))


@dataclass
class Search:
    id: str
    iteration: int
    t_start: float | None = None
    t_stop: float | None = None
    t_result: float | None = None
    query: str = ""
    limit: int | None = None
    names: list[str] = field(default_factory=list)
    error: str = ""
    answered: bool = False
    local: bool = False             # Connor's own search (local_search.py), a client tool, not a server one
    run_ms: int | None = None       # a local search's own time


class SearchTrace:
    """One per turn."""

    def __init__(self) -> None:
        self.t0 = _now()
        self.searches: dict[str, Search] = {}      # by block id, in the order they started
        self.iterations = 0
        self.called: list[str] = []                # client tools the model called, in order
        self.deferred: set[str] = set()            # tools sent with defer_loading this turn
        self.outcome = "failed"                    # done | limit (round cap) | no_answer (no words after tools) | interrupted | failed
        self.local_name = ""                       # the client tool that is this turn's search, when Connor runs it
        self.loaded: list[str] = []                # the turn's loaded tools (the agent's own list), local search only
        self._by_index: dict[int, str] = {}        # block index of this response -> search id
        self._done = False

    # ------------------------------------------------------------------ feeding
    def note_local(self, name: str, deferred, loaded: list[str]) -> None:
        """Connor's own tool search is in play: `name` is its client tool, `deferred` the tools it can load
        (withheld from the request, so no defer_loading flag shows them to note_request)."""
        try:
            self.local_name = name
            self.deferred.update(deferred)
            self.loaded = loaded
        except Exception:
            log.debug("tool search trace: note_local failed", exc_info=True)

    def local_begin(self, search_id: str, args) -> None:
        """A local search is about to run (the model's call, whole)."""
        try:
            s = self.searches.get(search_id)
            if s is None:
                s = self.searches[search_id] = Search(search_id, self.iterations)
            s.local = True
            self._read_input(s, {"input": args})
        except Exception:
            log.debug("tool search trace: local_begin failed", exc_info=True)

    def local_end(self, search_id: str, names, ms: int, error: str = "") -> None:
        """It ran: what it returned, in rank order, and how long the search itself took."""
        try:
            s = self.searches.get(search_id)
            if s is not None:
                s.names, s.error, s.answered, s.run_ms = list(names), error, True, ms
        except Exception:
            log.debug("tool search trace: local_end failed", exc_info=True)

    def _is_local(self, block) -> bool:
        return bool(self.local_name) and _get(block, "type") == "tool_use" and _get(block, "name") == self.local_name

    def note_request(self, tools) -> None:
        """The tool list about to be sent (read only)."""
        try:
            for t in tools or []:
                if isinstance(t, dict) and t.get("defer_loading") and isinstance(t.get("name"), str):
                    self.deferred.add(t["name"])
        except Exception:
            log.debug("tool search trace: note_request failed", exc_info=True)

    def begin_response(self) -> None:
        self.iterations += 1
        self._by_index = {}                         # block indexes restart in every response

    def on_event(self, ev) -> None:
        """One stream event, as it arrives."""
        try:
            et = _get(ev, "type")
            if et == "content_block_start":
                self._start(ev, _now())
            elif et == "content_block_stop":
                self._stop(ev, _now())
        except Exception:
            log.debug("tool search trace: event failed", exc_info=True)

    def end_response(self, content) -> None:
        """The finished response: fills in what the stream events didn't show (a provider that streams
        no such events, an input that was still empty at the start) and records the tools called."""
        try:
            blocks = list(content) if isinstance(content, (list, tuple)) else []
            for b in blocks:
                bt = _get(b, "type")
                if bt == "server_tool_use" and is_search_name(_get(b, "name")) and _get(b, "id"):
                    sid = _get(b, "id")
                    s = self.searches.get(sid)
                    if s is None:
                        s = self.searches[sid] = Search(sid, self.iterations)
                    self._read_input(s, b)
                elif self._is_local(b) and _get(b, "id"):
                    s = self.searches.get(_get(b, "id"))
                    if s is None:
                        s = self.searches[_get(b, "id")] = Search(_get(b, "id"), self.iterations, local=True)
                    self._read_input(s, b)             # a search isn't a tool the turn "used"
                elif bt == "tool_use" and isinstance(_get(b, "name"), str):
                    self.called.append(_get(b, "name"))
            for b in blocks:
                s = self.searches.get(_get(b, "tool_use_id"))
                if s is not None and not s.answered and _get(b, "type") != "tool_use":
                    self._take_result(s, b)
        except Exception:
            log.debug("tool search trace: end_response failed", exc_info=True)

    # ------------------------------------------------------------------ stream events
    def _start(self, ev, now: float) -> None:
        block = _get(ev, "content_block")
        bt = _get(block, "type")
        if (bt == "server_tool_use" and is_search_name(_get(block, "name"))) or self._is_local(block):
            sid = _get(block, "id")
            if not sid:
                return
            s = self.searches.get(sid)
            if s is None:
                s = self.searches[sid] = Search(sid, self.iterations, t_start=now, local=self._is_local(block))
            idx = _get(ev, "index")
            if isinstance(idx, int):
                self._by_index[idx] = sid
            self._read_input(s, block)
        else:
            s = self.searches.get(_get(block, "tool_use_id"))
            if s is not None and not s.answered and bt not in ("server_tool_use", "tool_use"):
                s.t_result = now
                self._take_result(s, block)

    def _stop(self, ev, now: float) -> None:
        block = _get(ev, "content_block")
        idx = _get(ev, "index")
        sid = self._by_index.get(idx) if isinstance(idx, int) else None
        if sid is None and (_get(block, "type") == "server_tool_use" or self._is_local(block)):
            sid = _get(block, "id")
        s = self.searches.get(sid) if sid else None
        if s is None:
            return
        if s.t_stop is None:
            s.t_stop = now
        if block is not None:
            self._read_input(s, block)              # the SDK's snapshot has the whole input by now

    @staticmethod
    def _read_input(s: Search, block) -> None:
        inp = _get(block, "input")
        if not isinstance(inp, dict):
            return
        q = inp.get("query")
        if isinstance(q, str) and q:
            s.query = q
        lim = inp.get("limit")
        if isinstance(lim, int) and not isinstance(lim, bool):
            s.limit = lim

    @staticmethod
    def _take_result(s: Search, block) -> None:
        s.names, s.error = references(_get(block, "content"))
        s.answered = True

    # ------------------------------------------------------------------ reading
    def search_meta(self, search_id: str) -> dict | None:
        """What goes into the meta of this search's chat_log tool row (key `search`)."""
        try:
            s = self.searches.get(search_id)
            if s is None:
                return None
            out: dict[str, Any] = {
                "iteration": s.iteration, "at_ms": _ms(self.t0, s.t_start), "limit": s.limit,
                "query_ms": _ms(s.t_start, s.t_stop), "search_ms": self._search_ms(s),
                "answered": s.answered, "results": s.names[:MAX_NAMES], "n_results": len(s.names),
                "empty": bool(s.answered and not s.names and not s.error)}
            if s.error:
                out["error"] = s.error
            if s.local:
                out["local"] = True                 # Connor's own search; absent on a server's
            return out
        except Exception:
            log.debug("tool search trace: search_meta failed", exc_info=True)
            return None

    @staticmethod
    def _search_ms(s: Search) -> int | None:
        """A server search: from the end of the query to its result block. A local one: its own time."""
        return s.run_ms if s.local else _ms(s.t_stop, s.t_result)

    def summary(self) -> dict:
        returned = _unique(n for s in self.searches.values() for n in s.names)
        called = _unique(self.called)
        asked = set(called)
        seen = set(returned)
        searches = list(self.searches.values())
        return {
            "searches": len(searches),
            "search_ms": sum(self._search_ms(s) or 0 for s in searches),
            "empty": sum(1 for s in searches if s.answered and not s.names and not s.error),
            "unanswered": sum(1 for s in searches if not s.answered),
            "iterations": self.iterations,
            "used": [n for n in returned if n in asked],
            "unused": [n for n in returned if n not in asked],
            "direct": [n for n in called if n in self.deferred and n not in seen],
            "outcome": self.outcome,
        }

    def line(self) -> str:
        d = self.summary()

        def names(key: str) -> str:
            ns = d[key]
            return "[" + ", ".join(ns[:LOG_NAMES]) + (f", +{len(ns) - LOG_NAMES} more" if len(ns) > LOG_NAMES else "") + "]"
        n = d["searches"]
        return (f"tool search: {n} search{'' if n == 1 else 'es'}, {d['search_ms']} ms, used {names('used')}, "
                f"unused {names('unused')}, direct {names('direct')}, empty {d['empty']}, "
                f"unanswered {d['unanswered']}, {d['iterations']} iteration{'' if d['iterations'] == 1 else 's'}, "
                f"{d['outcome']}" + (f", local ({len(self.loaded)} loaded)" if self.local_name else ""))

    def finish(self) -> None:
        """The turn is over (completed, interrupted or failed): the one log line. Silent when tool search
        wasn't in play (nothing deferred, nothing searched), and only once."""
        if self._done:
            return
        self._done = True
        try:
            if self.searches or self.deferred:
                log.info(self.line())
        except Exception:
            log.debug("tool search trace: finish failed", exc_info=True)
