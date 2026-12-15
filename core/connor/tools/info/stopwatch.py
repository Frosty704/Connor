"""Stopwatches: tools and UI commands. Several can run, each with an optional name.

A row holds a start time, not a count: elapsed = banked_s + (now - run_ts) while running, banked_s
while paused. Nothing ticks here, so it carries on across a core restart the way a timer does, and a
running stopwatch costs nothing until something asks. A card counts by itself from the same two
numbers, so it only changes when told: every change goes out as `stopwatch.update`, and the chat
log's copy follows for a card drawn later. A page that was away asks `stopwatch.states`.

Reset ends a stopwatch: its card says so and it leaves the list. Starting again makes a new one.

The tools never see a row id. Speech can't say what the model never read, and a name is how anyone
points at a stopwatch out loud.
"""
from __future__ import annotations

import json
import logging
import time

from ...db import db
from ...hub import hub
from ..base import ToolContext, ToolResult, tool

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS info_stopwatches(
    id INTEGER PRIMARY KEY, label TEXT, status TEXT NOT NULL DEFAULT 'running', run_ts REAL,
    banked_s REAL NOT NULL DEFAULT 0, laps TEXT NOT NULL DEFAULT '[]',
    created_ts REAL NOT NULL, updated_ts REAL NOT NULL, ended_ts REAL);
CREATE INDEX IF NOT EXISTS info_stopwatches_status ON info_stopwatches(status);
"""
_schema_for = None
MAX_ACTIVE = 20          # enough for anyone, and a stuck loop can't fill the list
MAX_LAPS = 200
MAX_LABEL = 60
UNNAMED = {"unnamed", "no name", "without a name", "the unnamed one"}


def ensure_schema() -> None:
    global _schema_for
    if _schema_for != db.path:
        db.ensure_schema(SCHEMA)
        _schema_for = db.path


try:
    ensure_schema()
except Exception:  # pragma: no cover
    log.exception("stopwatch schema init failed")


async def _q(sql, args=()):
    ensure_schema()
    return await db.query(sql, args)


async def _x(sql, args=()):
    ensure_schema()
    return await db.execute(sql, args)


async def active() -> list[dict]:
    return await _q("SELECT * FROM info_stopwatches WHERE status IN ('running','paused') ORDER BY id")


# =========================================================================== reading a row
def elapsed(r: dict, now: float | None = None) -> float:
    run = r.get("run_ts")
    if r["status"] != "running" or run is None:
        return float(r["banked_s"] or 0.0)
    return float(r["banked_s"] or 0.0) + max(0.0, (time.time() if now is None else now) - float(run))


def laps_of(r: dict) -> list[float]:
    try:
        return [float(x) for x in json.loads(r.get("laps") or "[]")]
    except (ValueError, TypeError):
        return []


def card_data(r: dict) -> dict:
    """The card, and the `stopwatch.update` event: the numbers a page counts from."""
    return {"stopwatch_id": r["id"], "label": r.get("label") or "", "status": r["status"],
            "banked_s": round(float(r["banked_s"] or 0.0), 3), "run_ts": r.get("run_ts"), "laps": laps_of(r),
            "updated_ts": r["updated_ts"], "ended_ts": r.get("ended_ts")}


def spoken_time(seconds: float) -> str:
    """As it's said: '4 minutes and 12 seconds', '1 hour and 5 minutes'. Seconds stop mattering past an hour."""
    s = int(max(0.0, seconds))
    if s < 1:
        return "less than a second"
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    unit = lambda n, word: f"{n} {word}{'' if n == 1 else 's'}"  # noqa: E731
    parts = ([unit(h, "hour")] if h else []) + ([unit(m, "minute")] if m else [])
    if sec and not h:
        parts.append(unit(sec, "second"))
    return " and ".join(parts)


def _called(r: dict) -> str:
    return f"\"{r['label']}\"" if r.get("label") else "the stopwatch"


# =========================================================================== changing a row
async def _changed(hub_, stopwatch_id: int) -> dict:
    """The row was written: tell every surface, and fix the stored card."""
    r = (await _q("SELECT * FROM info_stopwatches WHERE id=?", (stopwatch_id,)))[0]
    data = card_data(r)
    await hub_.emit("stopwatch.update", data)
    from ...agent import history
    await history.update_card_data("stopwatch", "stopwatch_id", stopwatch_id, data)
    return r


async def _pause(hub_, r: dict) -> dict:
    now = time.time()
    await _x("UPDATE info_stopwatches SET status='paused', banked_s=?, run_ts=NULL, updated_ts=? WHERE id=?",
             (elapsed(r, now), now, r["id"]))
    return await _changed(hub_, r["id"])


async def _resume(hub_, r: dict) -> dict:
    now = time.time()
    await _x("UPDATE info_stopwatches SET status='running', run_ts=?, updated_ts=? WHERE id=?", (now, now, r["id"]))
    return await _changed(hub_, r["id"])


async def _lap(hub_, r: dict) -> dict:
    now = time.time()
    laps = (laps_of(r) + [round(elapsed(r, now), 3)])[-MAX_LAPS:]
    await _x("UPDATE info_stopwatches SET laps=?, updated_ts=? WHERE id=?", (json.dumps(laps), now, r["id"]))
    return await _changed(hub_, r["id"])


async def _reset(hub_, r: dict) -> dict:
    now = time.time()
    await _x("UPDATE info_stopwatches SET status='reset', banked_s=?, run_ts=NULL, updated_ts=?, ended_ts=? WHERE id=?",
             (elapsed(r, now), now, now, r["id"]))
    return await _changed(hub_, r["id"])


# =========================================================================== picking by voice
def _named(rows: list[dict], name: str) -> list[dict]:
    """Which rows a spoken name means: all of them for no name, as loose as cancel_timer's label."""
    want = (name or "").strip().lower()
    if not want:
        return rows
    if want in UNNAMED:
        return [r for r in rows if not r.get("label")]
    return [r for r in rows if want in (r.get("label") or "").lower()
            or any(w in (r.get("label") or "").lower() for w in want.split() if len(w) > 2)]


def _pick(rows: list[dict], name: str, all_: bool, statuses: tuple[str, ...], doing: str) -> tuple[list[dict], str]:
    """-> (rows to act on, or an error saying why not). More than one and no way to tell them apart
    asks; two with the same name, or two with none when asked for the unnamed one, take the newest."""
    if not rows:
        return [], "No stopwatch is running."
    named = _named(rows, name)
    if not named:
        return [], f"No stopwatch called {name.strip()}."
    pool = [r for r in named if r["status"] in statuses]
    if not pool:
        return [], "; ".join(f"{_called(r).capitalize() if not r.get('label') else _called(r)} is {r['status']} "
                             f"at {spoken_time(elapsed(r))}" for r in named) + "."
    if len(pool) == 1 or all_:
        return pool, ""
    if (name or "").strip():
        return [pool[-1]], ""
    which = ", ".join(f"{_called(r) if r.get('label') else 'one with no name'} at {spoken_time(elapsed(r))}"
                      for r in pool[:8])
    return [], f"Several could {doing}: {which}. Ask which one, then give its name, or all=true."


# =========================================================================== tools
TARGET = {"type": "object", "properties": {"name": {"type": "string"}, "all": {"type": "boolean"}}, "required": []}
NAME_ONLY = {"type": "object", "properties": {"name": {"type": "string"}}, "required": []}


@tool(
    name="start_stopwatch",
    description="Start a new stopwatch, with an optional `name`. Several can run at once.",
    params=NAME_ONLY,
    category="timers",
)
async def start_stopwatch(ctx: ToolContext, name: str = "") -> ToolResult:
    label = " ".join((name or "").split())[:MAX_LABEL]
    rows = await active()
    if label:
        for r in rows:
            if (r.get("label") or "").lower() == label.lower():
                return ToolResult.text(f"\"{r['label']}\" is already {r['status']}, at {spoken_time(elapsed(r))}.")
    if len(rows) >= MAX_ACTIVE:
        return ToolResult.error(f"{MAX_ACTIVE} stopwatches are going already. Reset one first.")
    now = time.time()
    sid = await _x("INSERT INTO info_stopwatches(label, status, run_ts, banked_s, laps, created_ts, updated_ts) "
                   "VALUES(?,?,?,?,?,?,?)", (label or None, "running", now, 0.0, "[]", now, now))
    row = (await _q("SELECT * FROM info_stopwatches WHERE id=?", (sid,)))[0]
    await ctx.card("stopwatch", card_data(row))
    return ToolResult.text(f"Stopwatch \"{label}\" started." if label else "Stopwatch started.")


@tool(
    name="pause_stopwatch",
    description="Pause or stop a running stopwatch and get its time. Optional `name`, or all=true.",
    params=TARGET,
    category="timers",
)
async def pause_stopwatch(ctx: ToolContext, name: str = "", all: bool = False) -> ToolResult:  # noqa: A002
    targets, why = _pick(await active(), name, all, ("running",), "stop")
    if why:
        return ToolResult.error(why)
    done = [await _pause(ctx.core.hub, r) for r in targets]
    return ToolResult.text(" ".join(f"Stopped {_called(r)} at {spoken_time(elapsed(r))}." for r in done))


@tool(
    name="resume_stopwatch",
    description="Carry on with a paused stopwatch from where it stopped. Optional `name`, or all=true.",
    params=TARGET,
    category="timers",
)
async def resume_stopwatch(ctx: ToolContext, name: str = "", all: bool = False) -> ToolResult:  # noqa: A002
    targets, why = _pick(await active(), name, all, ("paused",), "resume")
    if why:
        return ToolResult.error(why)
    done = [await _resume(ctx.core.hub, r) for r in targets]
    return ToolResult.text(" ".join(f"Resumed {_called(r)} from {spoken_time(elapsed(r))}." for r in done))


@tool(
    name="lap_stopwatch",
    description="Record a lap on a running stopwatch and get the lap's time. Optional `name`.",
    params=NAME_ONLY,
    category="timers",
)
async def lap_stopwatch(ctx: ToolContext, name: str = "") -> ToolResult:
    targets, why = _pick(await active(), name, False, ("running",), "take the lap")
    if why:
        return ToolResult.error(why)
    r = await _lap(ctx.core.hub, targets[0])
    laps = laps_of(r)
    if len(laps) >= MAX_LAPS:
        return ToolResult.text(f"Lap recorded at {spoken_time(laps[-1])}; only the newest {MAX_LAPS} are kept.")
    # from the whole seconds it says, so "at 30 s" then "at 1 min 15 s" is a 45 s lap, not 75.003 - 30.005 = 44
    this = int(laps[-1]) - (int(laps[-2]) if len(laps) > 1 else 0)
    return ToolResult.text(f"Lap {len(laps)} at {spoken_time(laps[-1])}. That lap took {spoken_time(this)}.")


@tool(
    name="reset_stopwatch",
    description="Reset a stopwatch: it stops for good and its card says so. Optional `name`, or all=true.",
    params=TARGET,
    category="timers",
)
async def reset_stopwatch(ctx: ToolContext, name: str = "", all: bool = False) -> ToolResult:  # noqa: A002
    targets, why = _pick(await active(), name, all, ("running", "paused"), "reset")
    if why:
        return ToolResult.error(why)
    done = [await _reset(ctx.core.hub, r) for r in targets]
    return ToolResult.text(" ".join(f"Reset {_called(r)}, which had reached {spoken_time(elapsed(r))}." for r in done))


@tool(
    name="read_stopwatch",
    description="How long stopwatches have been going. Optional `name`; with none, all of them.",
    params=NAME_ONLY,
    category="timers",
)
async def read_stopwatch(ctx: ToolContext, name: str = "") -> ToolResult:
    rows = await active()
    if not rows:
        return ToolResult.text("No stopwatch is running.")
    named = _named(rows, name)
    if not named:
        return ToolResult.error(f"No stopwatch called {name.strip()}.")
    now = time.time()
    lines = []
    for r in named:
        laps = len(laps_of(r))
        lines.append(f"{_called(r).capitalize() if not r.get('label') else _called(r)} is at "
                     f"{spoken_time(elapsed(r, now))}{' and running' if r['status'] == 'running' else ', paused'}"
                     f"{f', {laps} lap' + ('' if laps == 1 else 's') if laps else ''}.")
    return ToolResult.text("\n".join(lines))


# =========================================================================== hub commands (UI)
@hub.command("stopwatch.list")
async def _cmd_list(data, client=None):
    return {"stopwatches": [card_data(r) for r in await active()]}


@hub.command("stopwatch.states")
async def _cmd_states(data, client=None):
    """For a page that was away: how the stopwatches its cards show stand now. An unknown id is left out."""
    ids = []
    for v in (data or {}).get("stopwatch_ids") or []:
        try:
            ids.append(int(v))
        except (TypeError, ValueError):
            continue
    if not ids:
        return {"states": []}
    rows = await _q(f"SELECT * FROM info_stopwatches WHERE id IN ({','.join('?' * len(ids))})", ids)
    return {"states": [card_data(r) for r in rows]}


async def _act(data, statuses: tuple[str, ...], fn) -> dict:
    rows = await _q("SELECT * FROM info_stopwatches WHERE id=?", (int(data["stopwatch_id"]),))
    if not rows or rows[0]["status"] not in statuses:
        return {"ok": False}
    await fn(hub, rows[0])
    return {"ok": True}


@hub.command("stopwatch.pause")
async def _cmd_pause(data, client=None):
    return await _act(data, ("running",), _pause)


@hub.command("stopwatch.resume")
async def _cmd_resume(data, client=None):
    return await _act(data, ("paused",), _resume)


@hub.command("stopwatch.lap")
async def _cmd_lap(data, client=None):
    return await _act(data, ("running",), _lap)


@hub.command("stopwatch.reset")
async def _cmd_reset(data, client=None):
    return await _act(data, ("running", "paused"), _reset)
