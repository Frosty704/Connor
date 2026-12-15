"""Timers, alarms and reminders - tools + the `scheduler` service that fires them.

Items persist in SQLite (table info_timers) so reminders survive restarts. The
service (core.py SERVICE_MODULES -> `create(core)`) sleeps until the next due
item and fires it via hub.notify(level="alarm", haptic, speak) + voice.say().
Items that came due while the core was not running are fired late (<10 min) or
summarised in one "missed" notification.

A card counts by itself from `due_ts`, so it only stops when told. Every way an item ends goes
through `_ended`: the `timer.ended` event for the cards on screen, and the chat log's copy for a
card drawn later. A page that was away asks `timers.states`.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import date, datetime, timedelta
from datetime import time as dtime

from ...db import db
from ...hub import hub
from ..base import ToolContext, ToolResult, tool
from ._common import fmt_duration, fmt_time, fmt_when, local_tz

log = logging.getLogger(__name__)

# fired_ts: when it ended, by firing or by being cancelled
SCHEMA = """
CREATE TABLE IF NOT EXISTS info_timers(
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, label TEXT, due_ts REAL NOT NULL,
    created_ts REAL NOT NULL, duration_s REAL, status TEXT NOT NULL DEFAULT 'pending', fired_ts REAL);
CREATE INDEX IF NOT EXISTS info_timers_due ON info_timers(status, due_ts);
"""
_schema_for = None
MISSED_GRACE_S = 600


def ensure_schema() -> None:
    global _schema_for
    if _schema_for != db.path:
        db.ensure_schema(SCHEMA)
        _schema_for = db.path


try:
    ensure_schema()
except Exception:  # pragma: no cover
    log.exception("timer schema init failed")


async def _q(sql, args=()):
    ensure_schema()
    return await db.query(sql, args)


async def _x(sql, args=()):
    ensure_schema()
    return await db.execute(sql, args)


# =========================================================================== parsing
NUM_WORDS = {
    "zero": 0, "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40,
    "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "couple": 2, "few": 3,
}
_ONES = "one|two|three|four|five|six|seven|eight|nine"
UNIT_S = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400, "w": 604800, "wk": 604800, "week": 604800, "weeks": 604800,
}
_UNIT_RE = "|".join(sorted(UNIT_S, key=len, reverse=True))
_TOKEN = re.compile(rf"(\d+(?:\.\d+)?)\s*({_UNIT_RE})(?![a-z])")


def _words_to_numbers(t: str) -> str:
    t = re.sub(rf"\b(twenty|thirty|forty|fifty)[\s-]({_ONES})\b",
               lambda m: str(NUM_WORDS[m.group(1)] + NUM_WORDS[m.group(2)]), t)
    t = re.sub(r"\ba\s+(couple|few)(\s+of)?\b", lambda m: m.group(1), t)
    t = re.sub(r"\bhalf\s+an?\s+(hour|minute|day)\b", r"0.5 \1", t)
    t = re.sub(r"\ba\s+quarter\s+(of\s+)?an?\s+hour\b", "15 minutes", t)
    t = re.sub(r"\bthree\s+quarters\s+of\s+an\s+hour\b", "45 minutes", t)
    t = re.sub(r"\b(" + "|".join(sorted(NUM_WORDS, key=len, reverse=True)) + r")\b",
               lambda m: str(NUM_WORDS[m.group(1)]), t)
    # "1 hour and a half" / "2 and a half hours"
    t = re.sub(rf"(\d+(?:\.\d+)?)\s*({_UNIT_RE})\s+and\s+1\s+half\b", lambda m: f"{float(m.group(1)) + 0.5:g} {m.group(2)}", t)
    t = re.sub(r"(\d+(?:\.\d+)?)\s+and\s+1\s+half\b", lambda m: f"{float(m.group(1)) + 0.5:g}", t)
    return t


def parse_duration(text: str, bare_number_unit: float | None = None,
                   colon: bool = True) -> tuple[float | None, str]:
    """-> (seconds or None, leftover text). '1h30m', '90 seconds', 'an hour and a half', '5:00' (m:ss,
    only when colon=True)."""
    t = _words_to_numbers((text or "").lower().replace("-", " ").strip())
    m = re.fullmatch(r"\s*(\d+):(\d{2})(?::(\d{2}))?\s*", t) if colon else None
    if m:
        a, b, c = int(m.group(1)), int(m.group(2)), m.group(3)
        return (a * 3600 + b * 60 + int(c), "") if c is not None else (a * 60 + b, "")
    total, found = 0.0, False
    for tm in _TOKEN.finditer(t):
        total += float(tm.group(1)) * UNIT_S[tm.group(2)]
        found = True
    leftover = _TOKEN.sub(" ", t)
    leftover = re.sub(r"\b(and|plus)\b|[,&]", " ", leftover).strip()
    if not found and bare_number_unit and re.fullmatch(r"\d+(?:\.\d+)?", leftover):
        return float(leftover) * bare_number_unit, ""
    return (total if found else None), leftover


WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_WD_RE = r"\b(?:(next|this|on|coming)\s+)?(mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|nesday|sday|urday|rsday)?\b"
PARTS = {"morning": 9, "noon": 12, "midday": 12, "lunch": 12, "lunchtime": 12, "afternoon": 15, "evening": 18,
         "tonight": 20, "night": 21}
MONTHS = r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\b"


def parse_when(text: str, now: datetime) -> datetime:
    """Natural-language or ISO time -> aware datetime in now.tzinfo (always in the future when no date given).

    Handles: 'in 10 minutes', '10 min', '7:30am', '19:00', 'at 5' (next 5:00/17:00), 'noon', 'midnight',
    'tomorrow 9am', 'tonight at 8', 'friday at 3pm', 'next monday', 'Nov 5 3pm', '2026-11-05T15:00'."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("empty time")
    tz = now.tzinfo
    if re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{1,2}:\d{2}", raw):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt.astimezone(tz) if dt.tzinfo else dt.replace(tzinfo=tz)
        except ValueError:
            pass
    t = re.sub(r"\s+", " ", raw.lower().replace(".", "").replace("o'clock", "").replace("oclock", "")).strip()
    t = re.sub(r"\b(a|p)\s?m\b", r"\1m", t)  # "7 a m" / "7 a.m." (dots removed) -> "7 am"

    # relative
    m = re.match(r"^(?:in|after)\s+(.+)$", t) or re.match(r"^(.+?)\s+from\s+now$", t)
    if m:
        secs, left = parse_duration(m.group(1))
        if secs is not None and not left:
            return now + timedelta(seconds=secs)
    secs, left = parse_duration(t, colon=False)
    if secs is not None and not left:
        return now + timedelta(seconds=secs)

    rest = f" {t} "
    target: date | None = None
    explicit_date = False
    if "day after tomorrow" in rest:
        target, explicit_date = now.date() + timedelta(days=2), True
        rest = rest.replace("day after tomorrow", " ")
    elif re.search(r"\btomorrow\b|\btmrw\b|\btmr\b", rest):
        target, explicit_date = now.date() + timedelta(days=1), True
        rest = re.sub(r"\btomorrow\b|\btmrw\b|\btmr\b", " ", rest)
    elif re.search(r"\btoday\b", rest):
        target, explicit_date = now.date(), True
        rest = re.sub(r"\btoday\b", " ", rest)
    wd = re.search(_WD_RE, rest)
    weekday_mod = None
    weekday_given = False
    if wd and target is None:
        weekday_given = True
        idx = [w[:3] for w in WEEKDAYS].index(wd.group(2)[:3])
        weekday_mod = wd.group(1)
        ahead = (idx - now.weekday()) % 7
        if weekday_mod == "next" and ahead == 0:
            ahead = 7
        target, explicit_date = now.date() + timedelta(days=ahead), True
        rest = rest[:wd.start()] + " " + rest[wd.end():]

    hour = minute = None
    ampm = None
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", rest)
    if m:
        hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
        rest = rest[:m.start()] + " " + rest[m.end():]
    else:
        m = (re.search(r"\b(\d{1,2}):(\d{2})\b", rest)
             or re.search(r"\bat (\d{1,2})\b(?!\s*(?:st|nd|rd|th|/|-))", rest)
             or re.fullmatch(r"\s*(\d{1,2})\s*", rest))
        if m:
            hour = int(m.group(1))
            minute = int(m.group(2)) if (m.lastindex or 0) >= 2 else 0
            rest = rest[:m.start()] + " " + rest[m.end():]
    part = None
    for word, h in PARTS.items():
        if re.search(rf"\b{word}\b", rest):
            part = word
            rest = re.sub(rf"\b(this |in the |at )?{word}\b", " ", rest)
            break
    if re.search(r"\bmidnight\b", rest):
        hour, minute, ampm, part = 0, 0, "am", "midnight"
        rest = rest.replace("midnight", " ")
        if target is None:
            target, explicit_date = now.date() + timedelta(days=1), True
        elif explicit_date:
            target = target + timedelta(days=1)   # "tomorrow at midnight" = end of tomorrow

    # leftover calendar date ("nov 5", "12/25", "2026-12-25", "the 5th")
    leftover = re.sub(r"\b(at|on|the|of|by|for|remind me|me)\b", " ", rest).strip(" ,")
    if leftover and (re.search(MONTHS, leftover) or re.search(r"\d{1,4}[/-]\d{1,2}", leftover)
                     or re.search(r"\b\d{1,2}(st|nd|rd|th)\b", leftover)):
        from dateutil import parser as dparser
        try:
            d = dparser.parse(leftover, fuzzy=True, default=datetime(now.year, now.month, now.day)).date()
            if d < now.date() and not re.search(r"\b\d{4}\b", leftover):
                d = d.replace(year=d.year + 1) if re.search(MONTHS, leftover) or "/" in leftover else d
            target, explicit_date = d, True
            leftover = ""
        except (ValueError, OverflowError):
            pass

    if hour is None and part is None and not explicit_date:
        raise ValueError(f"can't understand the time '{raw}'")
    from_part = hour is None
    if from_part:
        hour, minute = (PARTS[part], 0) if part and part != "midnight" else (9, 0)
    if hour > 23 or (minute or 0) > 59:
        raise ValueError(f"invalid time '{raw}'")
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    ambiguous = not from_part and ampm is None and 1 <= hour <= 12 and part != "midnight"
    if ambiguous and part in ("afternoon", "evening", "tonight", "night") and hour < 12:
        hour, ambiguous = hour + 12, False
    if ambiguous and part == "morning":
        ambiguous = False
    day = target or now.date()

    def mk(d: date, h: int) -> datetime:
        return datetime.combine(d, dtime(h % 24, minute or 0), tzinfo=tz)

    if ambiguous:
        cands = sorted({mk(day, hour % 12), mk(day, hour % 12 + 12)})
        if not explicit_date or day == now.date():
            future = [c for c in cands if c > now]
            if future:
                return future[0]
            return mk(day + timedelta(days=1), hour % 12 if hour != 12 else 12)
        # future date, no am/pm: assume as said (7 -> 7am, 12 -> noon), but 1-6 -> pm
        return mk(day, hour + 12 if hour <= 6 else hour)
    dt = mk(day, hour)
    if dt <= now:
        if not explicit_date:
            dt += timedelta(days=1)
        elif weekday_given and day == now.date():   # "wednesday 1pm" said on Wednesday 2pm
            dt += timedelta(days=7)
    return dt


def spoken_duration(seconds: float) -> str:
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h} hour")
    if m:
        parts.append(f"{m} minute")
    if sec and not h:
        parts.append(f"{sec} second")
    return " ".join(parts) or "0 second"


# =========================================================================== storage helpers
async def _create(ctx: ToolContext, kind: str, label: str, due: datetime, duration_s: float | None) -> int:
    tid = await _x("INSERT INTO info_timers(kind, label, due_ts, created_ts, duration_s) VALUES(?,?,?,?,?)",
                   (kind, label or None, due.timestamp(), time.time(), duration_s))
    await ctx.card("timer", {"timer_id": tid, "label": label or "", "due_ts": due.timestamp(), "kind": kind})
    svc = ctx.service("scheduler")
    if svc is not None:
        svc.poke()
    return tid


def _tz(ctx):
    return local_tz(ctx)


async def _ended(hub_, r: dict, status: str, ended_ts: float) -> None:
    """An item ended ("cancelled" or "done"): tell every surface, and fix the stored card."""
    data = {"timer_id": r["id"], "label": r.get("label") or "", "due_ts": r["due_ts"], "kind": r["kind"],
            "status": status, "ended_ts": ended_ts}
    await hub_.emit("timer.ended", data)
    from ...agent import history
    await history.update_card_data("timer", "timer_id", r["id"], data)


# =========================================================================== tools
@tool(
    name="set_timer",
    description=(
        "Start a countdown timer. Give `duration_seconds` (number) or `duration` text ('10 minutes', '1h30m', "
        "'an hour and a half', '5:00'), plus an optional `label` ('pasta'). When it ends the user gets a spoken "
        "alert, a notification and a VR haptic buzz. Returns the timer id and end time."
    ),
    params={
        "type": "object",
        "properties": {
            "duration_seconds": {"type": "number", "minimum": 1},
            "duration": {"type": "string", "description": "Duration text if not giving seconds"},
            "label": {"type": "string"},
        },
        "required": [],
    },
    category="timers",
)
async def set_timer(ctx: ToolContext, duration_seconds: float | None = None, duration: str = "",
                    label: str = "") -> ToolResult:
    secs = None
    if duration_seconds:
        try:
            secs = float(duration_seconds)
        except (TypeError, ValueError):
            secs = None
    if secs is None and duration:
        secs, left = parse_duration(duration, bare_number_unit=60)
        if secs is not None and left and re.search(r"\d", left):
            secs = None
    if not secs or secs <= 0:
        return ToolResult.error("Give a duration, e.g. duration_seconds=600 or duration='10 minutes'.")
    if secs > 31 * 86400:
        return ToolResult.error("Timers are limited to 31 days; use set_reminder for later dates.")
    now = datetime.now(_tz(ctx))
    due = now + timedelta(seconds=secs)
    label = (label or "").strip()
    tid = await _create(ctx, "timer", label, due, secs)
    return ToolResult.text(f"Timer #{tid}{' (' + label + ')' if label else ''} set for {fmt_duration(secs)}, "
                           f"ends at {fmt_time(due)}.")


@tool(
    name="set_alarm",
    description=(
        "Set an alarm at a clock time: '7:30am', '19:00', '6' (next 6:00), 'tomorrow 7am', 'saturday 9:00', or ISO. "
        "A time already past today rolls to tomorrow. Optional `label`. Returns the alarm id and exact time "
        "(state it back to the user)."
    ),
    params={
        "type": "object",
        "properties": {"time": {"type": "string"}, "label": {"type": "string"}},
        "required": ["time"],
    },
    category="timers",
)
async def set_alarm(ctx: ToolContext, time: str, label: str = "") -> ToolResult:  # noqa: A002 - "time" is the API name
    now = datetime.now(_tz(ctx))
    try:
        due = parse_when(time, now)
    except ValueError as e:
        return ToolResult.error(f"{e}. Try e.g. '7:30am' or 'tomorrow 6am'.")
    if due <= now:
        return ToolResult.error(f"That time ({fmt_when(due, now)}) is in the past.")
    label = (label or "").strip()
    tid = await _create(ctx, "alarm", label, due, None)
    return ToolResult.text(f"Alarm #{tid}{' (' + label + ')' if label else ''} set for {fmt_when(due, now)} "
                           f"({fmt_duration((due - now).total_seconds())} from now).")


@tool(
    name="set_reminder",
    description=(
        "Remind the user of something at a time. `when` is relative ('in 20 minutes', '2 hours') or absolute "
        "('at 5pm', 'tonight', 'tomorrow 9am', 'friday at noon', 'Nov 5 3pm', ISO). `text` is what to remind "
        "them of, phrased as it should be spoken ('take the laundry out'). Fires with speech + notification; "
        "survives restarts. Returns the reminder id and exact time."
    ),
    params={
        "type": "object",
        "properties": {"when": {"type": "string"}, "text": {"type": "string"}},
        "required": ["when", "text"],
    },
    category="timers",
)
async def set_reminder(ctx: ToolContext, when: str, text: str) -> ToolResult:
    text = (text or "").strip()
    if not text:
        return ToolResult.error("text is empty")
    now = datetime.now(_tz(ctx))
    try:
        due = parse_when(when, now)
    except ValueError as e:
        return ToolResult.error(f"{e}. Try e.g. 'in 30 minutes' or 'tomorrow 9am'.")
    if due <= now:
        return ToolResult.error(f"That time ({fmt_when(due, now)}) is in the past.")
    tid = await _create(ctx, "reminder", text, due, None)
    return ToolResult.text(f"Reminder #{tid} set for {fmt_when(due, now)} "
                           f"({fmt_duration((due - now).total_seconds())} from now): {text}")


async def pending_items() -> list[dict]:
    return await _q("SELECT * FROM info_timers WHERE status='pending' ORDER BY due_ts")


def describe_item(r: dict, now: datetime) -> str:
    due = datetime.fromtimestamp(r["due_ts"], now.tzinfo)
    left = fmt_duration(r["due_ts"] - now.timestamp())
    lab = f" '{r['label']}'" if r.get("label") else ""
    return f"#{r['id']} {r['kind']}{lab} — {left} left ({fmt_when(due, now)})"


@tool(
    name="list_timers",
    description="List active timers, alarms and reminders with time remaining. Returns one line per item and shows a list card.",
    params={"type": "object", "properties": {}, "required": []},
    category="timers",
)
async def list_timers(ctx: ToolContext) -> ToolResult:
    rows = await pending_items()
    if not rows:
        return ToolResult.text("No active timers, alarms or reminders.")
    now = datetime.now(_tz(ctx))
    items = [describe_item(r, now) for r in rows]
    await ctx.card("list", {"title": "Timers & reminders", "items": items})
    return ToolResult.text("\n".join(items))


async def _cancel(hub_, r: dict) -> bool:
    """Cancel one pending item -> it was still pending. It may have fired a moment ago."""
    now = time.time()
    if not await _x("UPDATE info_timers SET status='cancelled', fired_ts=? WHERE id=? AND status='pending'", (now, r["id"])):
        return False
    await _ended(hub_, r, "cancelled", now)
    return True


@tool(
    name="cancel_timer",
    description=(
        "Cancel active timers/alarms/reminders by `id`, by `label` text match, by `kind` (timer|alarm|reminder) "
        "or all=true. With no arguments cancels the only active item (or lists them if several). Returns what was cancelled."
    ),
    params={
        "type": "object",
        "properties": {
            "id": {"type": "integer"}, "label": {"type": "string"},
            "kind": {"type": "string", "enum": ["timer", "alarm", "reminder"]},
            "all": {"type": "boolean", "default": False},
        },
        "required": [],
    },
    category="timers",
)
async def cancel_timer(ctx: ToolContext, id: int | None = None, label: str = "", kind: str = "",  # noqa: A002
                       all: bool = False) -> ToolResult:  # noqa: A002
    rows = await pending_items()
    now = datetime.now(_tz(ctx))
    if id is not None:
        targets = [r for r in rows if r["id"] == int(id)]
        if not targets:
            return ToolResult.error(f"No active item #{id}.")
    else:
        targets = rows
        if kind:
            targets = [r for r in targets if r["kind"] == kind]
        if label and label.strip():
            want = label.strip().lower()
            targets = [r for r in targets if want in (r.get("label") or "").lower()
                       or any(w in (r.get("label") or "").lower() for w in want.split() if len(w) > 2)]
        if not targets:
            return ToolResult.error("Nothing matching to cancel." if rows else "No active timers.")
        if len(targets) > 1 and not all:
            return ToolResult.error("Several match - give an id or all=true: " +
                                    "; ".join(describe_item(r, now) for r in targets[:10]))
    for r in targets:
        await _cancel(ctx.core.hub, r)
    svc = ctx.service("scheduler")
    if svc is not None:
        svc.poke()
    return ToolResult.text("Cancelled " + "; ".join(
        f"{r['kind']} #{r['id']}" + (f" '{r['label']}'" if r.get("label") else "") for r in targets) + ".")


# =========================================================================== service
class Scheduler:
    name = "scheduler"

    def __init__(self, core):
        self.core = core
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._stopping = False
        self.fired: list[dict] = []          # recent fires (debug/tests)

    async def start(self) -> None:
        ensure_schema()
        self._wake = asyncio.Event()
        self._stopping = False
        self._task = asyncio.create_task(self._loop(), name="scheduler")

    async def stop(self) -> None:
        if self._task:
            # The flag as well as the cancel: on Python 3.11 asyncio.wait_for swallows a cancel that
            # lands just after what it waits on is set, so a poke right before this would loop forever.
            self._stopping = True
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    def poke(self) -> None:
        """Re-evaluate the next due time (call after creating/cancelling items)."""
        self._wake.set()

    async def _loop(self) -> None:
        first = True
        while not self._stopping:
            try:
                await self.tick(startup=first)
                first = False
                rows = await _q("SELECT MIN(due_ts) AS t FROM info_timers WHERE status='pending'")
                nxt = rows[0]["t"] if rows else None
                delay = 30.0 if nxt is None else max(0.05, min(30.0, nxt - time.time()))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("scheduler tick failed")
                delay = 5.0
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def tick(self, startup: bool = False) -> int:
        now = time.time()
        due = await _q("SELECT * FROM info_timers WHERE status='pending' AND due_ts<=? ORDER BY due_ts", (now + 0.05,))
        missed = []
        for r in due:
            await _x("UPDATE info_timers SET status='fired', fired_ts=? WHERE id=?", (now, r["id"]))
            await _ended(self.core.hub, r, "done", now)     # before the speech, which takes a while
            if now - r["due_ts"] > MISSED_GRACE_S:
                missed.append(r)
                continue
            await self._fire(r, late_s=now - r["due_ts"])
        if missed:
            await self._missed(missed)
        return len(due)

    def _tz(self):
        try:
            return local_tz(self.core.settings.s)
        except Exception:
            return local_tz(None)

    async def _fire(self, r: dict, late_s: float = 0.0) -> None:
        now = datetime.now(self._tz())
        label = (r.get("label") or "").strip()
        kind = r["kind"]
        if kind == "timer":
            dur = spoken_duration(r.get("duration_s") or 0)
            title = "Timer done"
            text = label or f"{fmt_duration(r.get('duration_s') or 0)} timer"
            spoken = f"Your {label} timer is done." if label else f"Your {dur} timer is done."
        elif kind == "alarm":
            title = "Alarm"
            text = label or fmt_time(now)
            spoken = f"It's {fmt_time(now)}." + (f" {label}." if label else " This is your alarm.")
        else:
            title = "Reminder"
            text = label
            spoken = f"Reminder: {label}"
        if late_s > 90:
            due = datetime.fromtimestamp(r["due_ts"], now.tzinfo)
            text += f" (was due {fmt_time(due)})"
        self.fired.append({"id": r["id"], "kind": kind, "title": title, "text": text, "spoken": spoken})
        try:
            await self.core.hub.notify(title, text, level="alarm", haptic=True, speak=True)
        except Exception:
            log.exception("scheduler notify failed")
        voice = self.core.services.get("voice") if getattr(self.core, "services", None) else None
        if voice is not None:
            try:
                await voice.say(spoken)
            except Exception:
                log.exception("scheduler voice.say failed")

    async def _missed(self, rows: list[dict]) -> None:
        tz = self._tz()
        now = datetime.now(tz)
        parts = []
        for r in rows[:8]:
            due = datetime.fromtimestamp(r["due_ts"], tz)
            parts.append(f"{r['kind']}" + (f" '{r['label']}'" if r.get("label") else "") + f" at {fmt_when(due, now)}")
        text = "; ".join(parts) + (f" (+{len(rows) - 8} more)" if len(rows) > 8 else "")
        self.fired.append({"missed": [r["id"] for r in rows], "text": text})
        try:
            await self.core.hub.notify("Missed while Connor was off", text, level="warn", haptic=False, speak=False)
        except Exception:
            log.exception("scheduler notify failed")
        reminders = [r for r in rows if r["kind"] == "reminder"]
        voice = self.core.services.get("voice") if getattr(self.core, "services", None) else None
        if voice is not None and reminders:
            try:
                await voice.say(f"While I was off you missed {len(reminders)} reminder"
                                f"{'s' if len(reminders) > 1 else ''}: " +
                                "; ".join(r["label"] or "" for r in reminders[:3]))
            except Exception:
                log.exception("scheduler voice.say failed")


_service: Scheduler | None = None


def create(core) -> Scheduler:
    global _service
    _service = Scheduler(core)
    return _service


# =========================================================================== hub commands (UI)
@hub.command("timers.list")
async def _cmd_list(data, client=None):
    rows = await pending_items()
    return {"timers": [{"timer_id": r["id"], "label": r.get("label") or "", "due_ts": r["due_ts"],
                        "kind": r["kind"]} for r in rows]}


@hub.command("timers.cancel")
async def _cmd_cancel(data, client=None):
    rows = await _q("SELECT * FROM info_timers WHERE id=?", (int(data["timer_id"]),))
    ok = bool(rows) and await _cancel(_service.core.hub if _service is not None else hub, rows[0])
    if _service is not None:
        _service.poke()
    return {"ok": ok}


@hub.command("timers.states")
async def _cmd_states(data, client=None):
    """For a page that was away: how the items its cards show stand now. An unknown id is left out."""
    ids = []
    for v in (data or {}).get("timer_ids") or []:
        try:
            ids.append(int(v))
        except (TypeError, ValueError):
            continue
    if not ids:
        return {"states": []}
    rows = await _q(f"SELECT * FROM info_timers WHERE id IN ({','.join('?' * len(ids))})", ids)
    names = {"cancelled": "cancelled", "fired": "done"}
    return {"states": [{"timer_id": r["id"], "due_ts": r["due_ts"], "status": names.get(r["status"], "pending"),
                        "ended_ts": r.get("fired_ts")} for r in rows]}
