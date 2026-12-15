"""Import the user's message history - format-agnostic and forgiving.

Accepted inputs (file, folder or .zip):

* Official Discord data package (or a friend's channel folder from theirs):
  ``messages/index.json`` + ``c<id>/`` or ``<id>/`` folders with ``channel.json`` and
  ``messages.csv`` (ID,Timestamp,Contents,Attachments) or ``messages.json``.
  Every message in a package belongs to the package owner (``account/user.json``),
  so the user's package gives 'me' and a friend's package gives 'them' for the same
  channel id; both merge by timestamp into one conversation.
* JSON / JSONL: a list of strings (all the user's own), a list of objects with any of
  author/username/name/sender/from + content/text/message/body + timestamp/date/time/ts
  (ISO strings, unix s/ms), nested ``{messages:[...]}`` (DiscordChatExporter style with
  ``author.name``) or ``{channel: [...]}`` maps. Field names are mapped heuristically and
  the chosen mapping is reported.
* CSV with a header row (same field heuristics).
* TXT: DiscordChatExporter PlainText (``[11/15/2024 5:52 AM] name`` on its own line, ``{Attachments}`` and the other
  blocks under the words, checked first), ``[2024-05-01 21:33] name: text``, ``2024-05-01 21:33 - name: text``,
  ``name: text``, Discord copy-paste blocks (``name — Today at 9:41 PM`` header then
  message lines) and plain one-message-per-line (all the user's own, no timestamps).
  Continuation lines stay with their message where the format allows.

Who is "me": ``me`` names given by the caller win; else names remembered from earlier
imports, settings.general.user_name / discord.self_user_id, a literal "me"; else the
author that isn't ``friend``; else a single author; else the most frequent author.
The guess and author counts are reported (``preview`` writes nothing) so the UI can
confirm/fix; re-importing with ``me`` corrects authors in place (upsert by msg_id).
"""
from __future__ import annotations

import codecs
import csv
import hashlib
import io
import json
import logging
import re
import time
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ....personas import links
from ....personas.retrieve import ATTACHMENT_TEXT
from . import store
from ..settings import section as _disc
from .friends import clean_name, match_friend, norm_name

log = logging.getLogger(__name__)

TEXT_EXTS = {".txt", ".log", ".md", ".text"}
JSON_EXTS = {".json", ".jsonl", ".ndjson"}
CSV_EXTS = {".csv", ".tsv"}
MAX_FILE_BYTES = 300 * 1024 * 1024


# =========================================================================== records
@dataclass
class Rec:
    text: str
    author: str | None = None            # None = unknown -> treated as the user's own
    author_ids: tuple[str, ...] = ()     # other identifiers of the author (id, nickname...)
    ts: float | None = None
    msg_id: str | None = None
    channel: str | None = None
    attachments: bool = False


@dataclass
class Parsed:
    format: str
    records: list[Rec] = field(default_factory=list)
    mapping: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    channel_names: dict[str, str] = field(default_factory=dict)
    file: str = ""


# =========================================================================== helpers
def decode(b: bytes) -> str:
    if b.startswith(codecs.BOM_UTF16_LE) or b.startswith(codecs.BOM_UTF16_BE):
        return b.decode("utf-16")
    try:
        return b.decode("utf-8-sig")
    except UnicodeDecodeError:
        return b.decode("cp1252", errors="replace")


def _ci(d: dict, key: str) -> Any:
    if key in d:
        return d[key]
    kl = key.lower()
    for k, v in d.items():
        if isinstance(k, str) and k.lower() == kl:
            return v
    return None


def _clean_line(s: str) -> str:
    return s.replace("\u202f", " ").replace("\xa0", " ").rstrip()


_DT_FORMATS = [
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M",
    "%m/%d/%Y %I:%M %p", "%m/%d/%Y, %I:%M %p", "%m/%d/%y %I:%M %p", "%m/%d/%y, %I:%M %p",
    "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y, %I:%M:%S %p", "%m/%d/%y, %I:%M:%S %p",
    "%m/%d/%Y %H:%M", "%m/%d/%Y, %H:%M", "%m/%d/%y %H:%M", "%m/%d/%y, %H:%M",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y, %H:%M:%S",
    "%d/%m/%Y %H:%M", "%d/%m/%Y, %H:%M", "%d.%m.%Y %H:%M", "%d.%m.%y %H:%M", "%d.%m.%Y, %H:%M",
    "%d.%m.%Y %H:%M:%S", "%b %d, %Y %I:%M %p", "%B %d, %Y %I:%M %p", "%d %b %Y %H:%M",
    "%Y-%m-%d", "%m/%d/%Y", "%d.%m.%Y",
]
_TIME_ONLY = ["%I:%M %p", "%I:%M%p", "%I:%M:%S %p", "%H:%M", "%H:%M:%S"]
_REL = re.compile(r"^(today|yesterday)(?:\s+at)?\s+(.+)$", re.I)


class TsParser:
    """Forgiving timestamp parser. Naive datetimes are UTC for data packages and local
    time for user-made logs. Time-only values reuse the last seen date."""

    def __init__(self, naive_utc: bool = False, ref: datetime | None = None):
        self.naive_utc = naive_utc
        self.ref = ref or datetime.now()
        self.last_date: date | None = None

    def _finish(self, dt: datetime) -> float:
        if dt.tzinfo is None:
            if self.naive_utc:
                dt = dt.replace(tzinfo=timezone.utc)
        self.last_date = dt.date()
        try:
            return dt.timestamp()
        except (OverflowError, OSError, ValueError):
            return None  # type: ignore[return-value]

    def parse(self, v: Any) -> float | None:
        if v is None or v == "":
            return None
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            return self._epoch(float(v))
        s = _clean_line(str(v)).strip().strip("[]").strip()
        if not s:
            return None
        if re.fullmatch(r"\d{9,17}(\.\d+)?", s):
            return self._epoch(float(s))
        try:
            return self._finish(datetime.fromisoformat(s.replace("Z", "+00:00")))
        except ValueError:
            pass
        m = _REL.match(s)
        if m:
            t = self._time(m.group(2))
            if t is not None:
                d = self.ref.date() - timedelta(days=1 if m.group(1).lower() == "yesterday" else 0)
                return self._finish(datetime.combine(d, t))
        s2 = re.sub(r"\s+", " ", s)
        for fmt in _DT_FORMATS:
            try:
                return self._finish(datetime.strptime(s2, fmt))
            except ValueError:
                continue
        t = self._time(s2)
        if t is not None:
            return self._finish(datetime.combine(self.last_date or self.ref.date(), t))
        return None

    @staticmethod
    def _time(s: str):
        s = re.sub(r"\s+", " ", s.strip()).replace(".", "")
        for fmt in _TIME_ONLY:
            try:
                return datetime.strptime(s, fmt).time()
            except ValueError:
                continue
        return None

    @staticmethod
    def _epoch(x: float) -> float | None:
        if x > 1e17:      # ns
            x /= 1e9
        elif x > 1e14:    # us
            x /= 1e6
        elif x > 1e11:    # ms
            x /= 1e3
        if x < 1e8:       # not a plausible epoch (before 1973)
            return None
        return x


# =========================================================================== input tree
class Tree:
    """Uniform read access to a folder or a zip (incl. a zip wrapping one inner zip)."""

    def __init__(self, path: Path):
        self.path = path
        self._zf: zipfile.ZipFile | None = None
        if path.is_dir():
            self.files = sorted(p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_file())
        else:
            zf = zipfile.ZipFile(path)
            names = [n for n in zf.namelist() if not n.endswith("/")]
            inner = [n for n in names if n.lower().endswith(".zip")]
            if len(inner) == 1 and not any(Path(n).suffix.lower() in JSON_EXTS | CSV_EXTS | TEXT_EXTS for n in names):
                data = zf.read(inner[0])
                zf.close()
                zf = zipfile.ZipFile(io.BytesIO(data))
                names = [n for n in zf.namelist() if not n.endswith("/")]
            self._zf = zf
            self.files = sorted(names)

    def read(self, name: str) -> bytes:
        if self._zf is not None:
            if self._zf.getinfo(name).file_size > MAX_FILE_BYTES:
                raise ValueError(f"{name} is too large")
            return self._zf.read(name)
        p = self.path / name
        if p.stat().st_size > MAX_FILE_BYTES:
            raise ValueError(f"{name} is too large")
        return p.read_bytes()

    def text(self, name: str) -> str:
        return decode(self.read(name))

    def find(self, pattern: str) -> list[str]:
        rx = re.compile(pattern, re.I)
        return [f for f in self.files if rx.search(f)]

    def close(self) -> None:
        if self._zf is not None:
            self._zf.close()


# =========================================================================== JSON / CSV
TEXT_KEYS = ("content", "contents", "text", "message", "body", "msg", "value")
AUTHOR_KEYS = ("author", "username", "user", "sender", "sender_name", "from", "name", "display_name",
               "displayname", "nickname", "nick", "speaker")
TS_KEYS = ("timestamp", "ts", "date", "time", "datetime", "created_at", "created", "sent_at", "date_unixtime")
ID_KEYS = ("id", "msg_id", "message_id", "messageid")
ATT_KEYS = ("attachments", "attachment", "files")
CHAN_KEYS = ("channel_id", "channel", "conversation", "chat", "thread")
AUTHOR_DICT_KEYS = ("nickname", "global_name", "display_name", "name", "username", "id")


def _text_value(v: Any) -> str | None:
    if isinstance(v, str):
        return v
    if isinstance(v, list):   # e.g. Telegram: ["text", {"type": "bold", "text": "x"}]
        parts = [p if isinstance(p, str) else (p.get("text") if isinstance(p, dict) else None) for p in v]
        if all(isinstance(p, str) for p in parts):
            return "".join(parts)
    return None


def _author_value(v: Any) -> tuple[str | None, tuple[str, ...]]:
    if isinstance(v, str):
        return (v if v.strip() else None), ()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v), ()
    if isinstance(v, dict):
        ids = tuple(str(_ci(v, k)) for k in AUTHOR_DICT_KEYS
                    if isinstance(_ci(v, k), (str, int)) and not isinstance(_ci(v, k), bool)
                    and str(_ci(v, k)).strip())
        label = None
        for k in ("nickname", "global_name", "display_name", "name", "username", "id"):
            x = _ci(v, k)
            if isinstance(x, (str, int)) and str(x).strip():
                label = str(x)
                break
        return label, ids
    return None, ()


def _pick_key(dicts: list[dict], candidates: tuple[str, ...], ok) -> str | None:
    counts: Counter = Counter()
    for d in dicts:
        lower = {k.lower(): k for k in d if isinstance(k, str)}
        for c in candidates:
            k = lower.get(c)
            if k is not None and ok(d[k]):
                counts[c] += 1
    if not counts:
        return None
    best = max(counts.values())
    for c in candidates:      # priority order breaks ties
        if counts.get(c) == best:
            return c
    return None


def _records_from_dicts(dicts: list[dict], channel: str | None, out: Parsed, ts: TsParser) -> None:
    sample = dicts[:300]
    tk = _pick_key(sample, TEXT_KEYS, lambda v: _text_value(v) is not None)
    if tk is None:
        out.notes.append(f"{len(dicts)} objects without a recognisable text field skipped")
        return
    ak = _pick_key(sample, tuple(k for k in AUTHOR_KEYS if k != tk),
                   lambda v: _author_value(v)[0] is not None)
    sk = _pick_key(sample, TS_KEYS, lambda v: isinstance(v, (str, int, float)) and not isinstance(v, bool))
    ik = _pick_key(sample, ID_KEYS, lambda v: isinstance(v, (str, int)) and not isinstance(v, bool))
    atk = _pick_key(sample, ATT_KEYS, lambda v: True)
    ck = None if channel else _pick_key(sample, CHAN_KEYS, lambda v: isinstance(v, (str, int)))
    mapping = {"text": tk, "author": ak, "timestamp": sk, "id": ik, "attachments": atk, "channel": ck}
    out.mapping.setdefault("json_fields", {k: v for k, v in mapping.items() if v})
    for d in dicts:
        text = _text_value(_ci(d, tk))
        att = _ci(d, atk) if atk else None
        has_att = bool(att) and att not in ("", [], {})
        if text is None:
            continue
        a_label, a_ids = _author_value(_ci(d, ak)) if ak else (None, ())
        mid = _ci(d, ik) if ik else None
        ch = channel if channel else (str(_ci(d, ck)) if ck and _ci(d, ck) is not None else None)
        out.records.append(Rec(text=text, author=a_label, author_ids=a_ids, ts=ts.parse(_ci(d, sk)) if sk else None,
                               msg_id=str(mid) if mid not in (None, "") else None, channel=ch,
                               attachments=has_att))


def _from_json(obj: Any, out: Parsed, ts: TsParser, channel: str | None = None, depth: int = 0) -> None:
    if depth > 6:
        return
    if isinstance(obj, list):
        if not obj:
            return
        head = obj[:200]
        if all(isinstance(x, str) for x in head):
            out.mapping.setdefault("json_shape", "list of strings (all treated as your own messages)")
            out.records.extend(Rec(text=x, channel=channel) for x in obj if isinstance(x, str))
            return
        dicts = [x for x in obj if isinstance(x, dict)]
        nested = sum(1 for d in dicts[:100] if isinstance(_ci(d, "messages"), list))
        if dicts and nested > len(dicts[:100]) / 2:
            out.mapping.setdefault("json_shape", "list of conversations with messages[]")
            for i, d in enumerate(dicts):
                _from_json(d, out, ts, channel=None, depth=depth + 1)
            return
        out.mapping.setdefault("json_shape", "list of message objects")
        _records_from_dicts(dicts, channel, out, ts)
        return
    if isinstance(obj, dict):
        msgs = _ci(obj, "messages")
        if isinstance(msgs, list):
            ch = _ci(obj, "channel")
            ch_id, ch_name = None, None
            if isinstance(ch, dict):
                ch_id = str(_ci(ch, "id") or "") or None
                ch_name = _ci(ch, "name") or None
                ctype = str(_ci(ch, "type") or "")
                if ctype:
                    out.mapping.setdefault("channel_type", ctype)
            elif isinstance(ch, (str, int)):
                ch_id = str(ch)
            ch_id = ch_id or channel or (str(_ci(obj, "id")) if _ci(obj, "id") else None) or \
                (str(_ci(obj, "name")) if isinstance(_ci(obj, "name"), str) else None)
            if ch_id and ch_name:
                out.channel_names[ch_id] = str(ch_name)
            if "nested" not in out.mapping:
                out.mapping["nested"] = "{messages:[...]}"
            _from_json(msgs, out, ts, channel=ch_id, depth=depth + 1)
            return
        listy = {k: v for k, v in obj.items() if isinstance(v, list) and v and isinstance(v[0], (dict, str))}
        if listy:
            out.mapping.setdefault("json_shape", "map of channel -> messages")
            for k, v in listy.items():
                out.channel_names.setdefault(str(k), str(k))
                _from_json(v, out, ts, channel=str(k), depth=depth + 1)
            return
        if _pick_key([obj], TEXT_KEYS, lambda v: _text_value(v) is not None):   # single message object
            _records_from_dicts([obj], channel, out, ts)


UNREADABLE_JSON = ("This file can’t be read as JSON: it looks cut off or damaged (the end is missing, or a character is "
                   "wrong). If it came from DiscordChatExporter, export it again.")
_DCE_MESSAGES = re.compile(r'"messages"\s*:\s*\[')


def _salvage_dce_json(text: str, out: Parsed) -> dict | None:
    """A DiscordChatExporter .json that stops before its end (the export was interrupted, or the file was cut): every
    complete message object before the cut is kept, and a note says plainly that the export is cut off. None when the
    file isn't one of those or not one complete message could be read, so the caller reports it as cut off or damaged."""
    if not text.lstrip().startswith("{"):
        return None
    m = _DCE_MESSAGES.search(text, 0, 60000)
    if m is None:
        return None
    try:
        head = json.loads(text[:m.start()].rstrip().rstrip(",") + "}")
    except ValueError:
        return None
    if not isinstance(head, dict) or not ({"guild", "channel"} & {str(k).lower() for k in head}):
        return None
    dec, i, n = json.JSONDecoder(), m.end(), len(text)
    msgs: list[dict] = []
    closed = False
    while True:
        while i < n and text[i] in " \t\r\n,":
            i += 1
        if i >= n:
            break
        if text[i] == "]":
            closed = True
            break
        try:
            o, i = dec.raw_decode(text, i)
        except ValueError:
            break                   # the object the file stops in is incomplete: it and what follows are dropped
        if not isinstance(o, dict):
            break
        msgs.append(o)
    if not msgs:
        return None
    stamp = msgs[-1].get("timestamp")
    last = (stamp[:10] if isinstance(stamp, str) else "") or "date unknown"
    if closed:
        out.notes.append(f"The end of this file is damaged after its {len(msgs)} messages (last {last}); all of them "
                         "were read. Export it again if messages are missing.")
    else:
        out.notes.append(f"This export is cut off after {len(msgs)} messages (last {last}). Export it again to get the rest.")
    out.mapping["cut_off"] = {"messages": len(msgs), "last": last, "complete_list": closed}
    return {**head, "messages": msgs}


def parse_json_text(text: str, ts: TsParser | None = None, name: str = "") -> Parsed:
    ts = ts or TsParser()
    out = Parsed("json", file=name)
    try:
        obj = json.loads(text)
    except ValueError:
        obj = _salvage_dce_json(text, out)         # a DiscordChatExporter file that stops before its end
        if obj is None:
            objs = []
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    objs.append(json.loads(line))
                except ValueError:
                    out.notes.append(UNREADABLE_JSON)
                    return out
            obj = objs
            out.format = "jsonl"
    _from_json(obj, out, ts)
    if isinstance(obj, dict) and isinstance(_ci(obj, "messages"), list) and isinstance(_ci(obj, "channel"), dict):
        out.format = "discordchatexporter_json"
    return out


def parse_csv_text(text: str, ts: TsParser | None = None, name: str = "", delimiter: str | None = None) -> Parsed:
    ts = ts or TsParser()
    out = Parsed("csv", file=name)
    if delimiter is None:
        try:
            delimiter = csv.Sniffer().sniff(text[:4096], delimiters=",;\t").delimiter
        except csv.Error:
            delimiter = ","
    rows = list(csv.DictReader(io.StringIO(text), delimiter=delimiter))
    _records_from_dicts([{k: v for k, v in r.items() if k} for r in rows], None, out, ts)
    return out


# =========================================================================== TXT
_TS_INNER = r"[^\]]{3,40}"
BRACKET = re.compile(rf"^\s*\[(?P<ts>{_TS_INNER})\]\s*(?P<name>[^:\n\[\]]{{1,40}}?)\s*:\s?(?P<text>.*)$")
DATED = re.compile(
    r"^\s*(?P<ts>\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4},?\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s?[APap]\.?[Mm]\.?)?)"
    r"\s+(?:[-–—|]\s+)?(?P<name>[^:\n]{1,40}?):\s?(?P<text>.*)$")
NAMECOLON = re.compile(r"^(?P<name>[^\s:\[\]<>][^:\n]{0,31}?)\s*:\s(?P<text>.*\S.*)$")
_DTS = (r"(?:(?:Today|Yesterday)\s+at\s+\d{1,2}:\d{2}\s?[APap][Mm]"
        r"|\d{1,2}/\d{1,2}/\d{2,4},?\s+\d{1,2}:\d{2}(?:\s?[APap][Mm])?"
        r"|\d{4}-\d{2}-\d{2}[ T]\d{1,2}:\d{2})")
DISCORD_HEADER = re.compile(rf"^(?P<name>\S.{{0,39}}?)\s*(?:—|–|-|\s)\s*(?P<ts>{_DTS})\s*$")
PURE_DATE_TS = re.compile(rf"^\s*{_DTS}\s*$")
PURE_TIME = re.compile(r"^\s*\[?\d{1,2}:\d{2}\s?(?:[APap][Mm])?\]?\s*$")
EDITED = re.compile(r"\s*\(edited\)\s*$")
_NOT_AN_AUTHOR = re.compile(r"(?i)^originally\s+sent\b")


def _is_label(name: Any) -> bool:
    """Could this text be a person's name? A line such as ``Originally sent: 11/15/2024 5:52 AM`` (what an exporter
    writes under a forwarded message) fits every header pattern, and a name that ends in a colon is a label, never an
    author. No text parser may turn either into an author."""
    s = _clean_line(str(name or "")).strip()
    return bool(s) and not s.endswith(":") and _NOT_AN_AUTHOR.match(s) is None


def _discord_header(line: str) -> re.Match | None:
    """DISCORD_HEADER, but only for a line whose name could be a person's."""
    m = DISCORD_HEADER.match(line)
    return m if m and _is_label(m.group("name")) else None


def _header_parse(lines: list[str], rx: re.Pattern, ts: TsParser, valid: set[str] | None,
                  out: Parsed) -> None:
    cur: Rec | None = None
    skipped = 0
    for raw in lines:
        line = _clean_line(raw)
        m = rx.match(line)
        if m and (valid is None or norm_name(m.group("name")) in valid) and _is_label(m.group("name")):
            t = ts.parse(m.group("ts")) if "ts" in rx.groupindex else None
            cur = Rec(text=m.group("text").strip(), author=clean_name(m.group("name")), ts=t)
            out.records.append(cur)
        elif line.strip():
            if cur is not None:
                cur.text = (cur.text + "\n" + line.strip()) if cur.text else line.strip()
            else:
                skipped += 1
    out.records[:] = [r for r in out.records if r.text.strip()]
    if skipped:
        out.notes.append(f"{skipped} line(s) before the first message skipped")


def _discord_paste_parse(lines: list[str], ts: TsParser, out: Parsed) -> None:
    author: str | None = None
    cur_ts: float | None = None
    last_line_rec: Rec | None = None   # record created from the previous non-empty line
    for raw in lines:
        line = _clean_line(raw).strip()
        if not line:
            continue
        m = _discord_header(line)
        if m and not PURE_DATE_TS.match(line):
            author, cur_ts = clean_name(m.group("name")), ts.parse(m.group("ts"))
            last_line_rec = None
            continue
        if PURE_DATE_TS.match(line):
            # two-line header: the previous line was the author's name
            if last_line_rec is not None and out.records and out.records[-1] is last_line_rec \
                    and len(last_line_rec.text) <= 40 and "\n" not in last_line_rec.text \
                    and _is_label(last_line_rec.text):
                out.records.pop()
                author = clean_name(last_line_rec.text)
            cur_ts = ts.parse(line)
            last_line_rec = None
            continue
        if PURE_TIME.match(line):
            cur_ts = ts.parse(line)
            last_line_rec = None
            continue
        last_line_rec = Rec(text=EDITED.sub("", line), author=author, ts=cur_ts)
        out.records.append(last_line_rec)


# DiscordChatExporter's PlainText: a banner between rules (Guild: / Channel:), then `[date time] Author` on a line of its
# own, the message under it, and blocks ({Attachments} with one URL a line, {Embed}, {Reactions}, {Stickers}, {Forwarded
# Message} with `Originally sent: <date>`) after the words. Most of a real file's lines are none of the copy-paste shapes.
DCE_HEADER = re.compile(
    r"^\[(?P<ts>\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4},?\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s?[APap]\.?[Mm]\.?)?)\] (?P<name>\S.*)$")
_DCE_RULE = re.compile(r"^={10,}\s*$")
_DCE_BLOCKS = {"{Attachments}": "attachments", "{Embed}": "embed", "{Reactions}": "reactions",
               "{Stickers}": "stickers", "{Forwarded Message}": "forward"}
_DCE_PINNED = re.compile(r"\s+\(pinned\)$")
_DCE_STAMP = re.compile(r"^(\d{1,4})([/.\-])(\d{1,2})\2(\d{1,4}),?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s?([APap])\.?[Mm]\.?)?$")


def _dce_header(line: str) -> re.Match | None:
    m = DCE_HEADER.match(line)
    return m if m and _is_label(m.group("name")) else None


def _looks_like_dce(lines: list[str]) -> bool:
    """The banner (`Guild:` or `Channel:` between rules of `=`) and a header; with no banner, a few headers whose names
    are plain names (no `: ` in them) that are most of the file's `[date time] ...` lines, in a file that is not
    mostly `[time] name: text` or `date time name: text` lines (a bracketed or WhatsApp-style log has a few system
    lines of its own)."""
    head = [_clean_line(l).strip() for l in lines[:14]]
    banner = any(_DCE_RULE.match(l) for l in head) and any(l.startswith(("Guild:", "Channel:")) for l in head)
    cleaned = [_clean_line(l) for l in lines]
    allh = plain = 0
    for l in cleaned:
        m = _dce_header(l)
        if m:
            allh += 1
            if ": " not in m.group("name"):
                plain += 1
    if banner:
        return plain >= 1
    if plain < 3 or plain * 2 <= allh:
        return False
    nonempty = [l for l in cleaned if l.strip()]
    chat = sum(1 for l in nonempty if BRACKET.match(l) or DATED.match(l))
    return chat < 0.3 * max(1, len(nonempty))


def _dce_order(stamps: list[str]) -> str:
    """ymd, mdy or dmy for the whole file: a part above 12 settles it; else AM/PM means month first, and a 24-hour
    clock with day-first locales (dots, dashes, en-GB) means day first."""
    ymd = mdy = dmy = False
    ampm = dotted = False
    for s in stamps:
        m = _DCE_STAMP.match(s)
        if not m:
            continue
        a, sep, b = int(m.group(1)), m.group(2), int(m.group(3))
        ampm = ampm or bool(m.group(8))
        dotted = dotted or sep != "/"
        if len(m.group(1)) == 4:
            ymd = True
        elif a > 12:
            dmy = True
        elif b > 12:
            mdy = True
    if ymd:
        return "ymd"
    if dmy != mdy:
        return "dmy" if dmy else "mdy"
    return "mdy" if ampm and not dotted else "dmy"


def _dce_when(stamp: str, order: str, ts: TsParser) -> float | None:
    m = _DCE_STAMP.match(stamp)
    if not m:
        return ts.parse(stamp)
    p1, p2, p3 = int(m.group(1)), int(m.group(3)), int(m.group(4))
    y, mo, d = (p1, p2, p3) if order == "ymd" else ((p3, p1, p2) if order == "mdy" else (p3, p2, p1))
    if y < 100:
        y += 2000
    hh, mi, ss, ap = int(m.group(5)), int(m.group(6)), int(m.group(7) or 0), (m.group(8) or "").lower()
    if ap:
        hh = hh % 12 + (12 if ap == "p" else 0)
    try:
        return ts._finish(datetime(y, mo, d, hh, mi, ss))
    except ValueError:
        return None


def _dce_parse(lines: list[str], ts: TsParser, out: Parsed) -> None:
    cleaned = [_clean_line(l) for l in lines]
    heads = [m.group("ts") for l in cleaned if (m := _dce_header(l))]
    order = _dce_order(heads)
    out.mapping["dce_date_order"] = order
    cur: dict | None = None
    forwarded = dropped_blocks = 0

    def flush() -> None:
        nonlocal cur, forwarded
        if cur is None:
            return
        body = "\n".join(cur["body"]).strip()
        parts = [body] if body else []
        parts += cur["urls"]
        if cur["forward"]:
            forwarded += 1
        if parts:        # a message that was only a forward (or only an embed, a reaction, a sticker) adds nothing
            out.records.append(Rec(text="\n".join(parts), author=cur["author"], ts=cur["ts"]))
        cur = None

    for line in cleaned:
        m = _dce_header(line)
        if m:
            flush()
            cur = {"author": _DCE_PINNED.sub("", m.group("name")).strip(), "ts": _dce_when(m.group("ts"), order, ts),
                   "body": [], "urls": [], "block": None, "forward": False}
            continue
        if cur is None:
            continue                         # the banner before the first message
        if _DCE_RULE.match(line):
            flush()                          # the footer: `Exported N message(s)` between rules
            continue
        s = line.strip()
        if cur["block"] != "forward" and s in _DCE_BLOCKS:
            cur["block"] = _DCE_BLOCKS[s]
            if cur["block"] == "forward":
                cur["forward"] = True
            elif cur["block"] != "attachments":
                dropped_blocks += 1
            continue
        if cur["block"] is None:
            cur["body"].append(line)
        elif cur["block"] == "attachments" and re.match(r"https?://\S+$", s):
            cur["urls"].append(s)
    flush()
    if forwarded:
        out.notes.append(f"{forwarded} forwarded message{'s' if forwarded != 1 else ''} left out: what was forwarded "
                         "isn’t the author’s own words")
    out.mapping["dce_blocks"] = {"forwarded": forwarded, "embeds_reactions_stickers_dropped": dropped_blocks}


def parse_text(text: str, ts: TsParser | None = None, name: str = "",
               known_names: set[str] | None = None) -> Parsed:
    ts = ts or TsParser()
    known = {norm_name(n) for n in (known_names or set()) if n}
    lines = text.splitlines()
    dce_empty: Parsed | None = None
    if _looks_like_dce(lines):
        out = Parsed("txt_dce", file=name)
        _dce_parse(lines, ts, out)
        if out.records:
            return out
        dce_empty = out          # read as DCE but nothing came out: let the other parsers try before giving up
    nonempty = [_clean_line(l) for l in lines if l.strip()]
    n = max(1, len(nonempty))
    b = sum(1 for l in nonempty if BRACKET.match(l)) / n
    d = sum(1 for l in nonempty if DATED.match(l)) / n
    headers = sum(1 for l in nonempty if _discord_header(l) and not PURE_DATE_TS.match(l))
    two_line = sum(1 for i, l in enumerate(nonempty[1:], 1)
                   if PURE_DATE_TS.match(l) and len(nonempty[i - 1].strip()) <= 40
                   and _is_label(nonempty[i - 1]))
    names = Counter(norm_name(m.group("name")) for l in nonempty
                    if (m := NAMECOLON.match(l)) and _is_label(m.group("name")))
    valid = {k for k, c in names.items() if c >= 2 or k in known}
    if len(valid) > 12:
        valid = {k for k, _ in names.most_common(12)} | (valid & known)
    nc = sum(1 for l in nonempty if (m := NAMECOLON.match(l)) and _is_label(m.group("name"))
             and norm_name(m.group("name")) in valid) / n

    if max(b, d) >= 0.3:
        fmt, rx = ("txt_bracketed", BRACKET) if b >= d else ("txt_dated", DATED)
        out = Parsed(fmt, file=name)
        _header_parse(lines, rx, ts, None, out)
    elif headers + two_line >= 2 or (headers + two_line >= 1 and (
            _discord_header(nonempty[0]) or (len(nonempty) > 1 and PURE_DATE_TS.match(nonempty[1])))):
        out = Parsed("txt_discord_copy", file=name)
        _discord_paste_parse(lines, ts, out)
    elif nc >= 0.4 and valid:
        out = Parsed("txt_name_colon", file=name)
        _header_parse(lines, NAMECOLON, ts, valid, out)
    else:
        out = Parsed("txt_plain", file=name)
        out.records = [Rec(text=l.strip()) for l in nonempty]
        out.notes.append("no author/timestamp pattern found: one message per line, all treated as yours")
    if dce_empty is not None and out.format == "txt_plain":
        return dce_empty         # nothing else reads it either: don't make a banner and a footer into messages
    out.mapping["txt_scores"] = {"bracketed": round(b, 2), "dated": round(d, 2), "discord_headers": headers + two_line,
                                 "name_colon": round(nc, 2)}
    return out


def parse_file_bytes(name: str, data: bytes, naive_utc: bool = False,
                     known_names: set[str] | None = None, mtime: float | None = None) -> Parsed:
    ref = datetime.fromtimestamp(mtime) if mtime else None
    ts = TsParser(naive_utc=naive_utc, ref=ref)
    text = decode(data)
    ext = Path(name).suffix.lower()
    if ext in JSON_EXTS or (ext not in TEXT_EXTS | CSV_EXTS and text.lstrip()[:1] in ("[", "{")):
        p = parse_json_text(text, ts, name)
        if p.records or ext in JSON_EXTS:
            return p
    if ext in CSV_EXTS:
        return parse_csv_text(text, ts, name, delimiter="\t" if ext == ".tsv" else None)
    return parse_text(text, ts, name, known_names)


# =========================================================================== data package
@dataclass
class PkgChannel:
    channel_id: str
    folder: str
    type: str
    recipients: list[str]
    name: str            # from messages/index.json
    msg_file: str | None


def _is_dm(ch_type: Any, recipients: list[str]) -> bool:
    t = str(ch_type).strip().upper()
    if t in ("1", "DM"):
        return True
    if t in ("", "NONE") and len(recipients) == 2:
        return True
    return False


def _index_name(v: Any) -> str:
    s = str(v or "")
    m = re.match(r"(?i)direct message with\s+(.+)$", s)
    return clean_name(m.group(1) if m else s)


def scan_package(tree: Tree) -> dict:
    """Find account + channels in a Discord data package / channel folder."""
    account: dict = {}
    for f in tree.find(r"(^|/)account/user\.json$"):
        try:
            account = json.loads(tree.text(f))
        except ValueError:
            pass
        break
    index: dict = {}
    for f in tree.find(r"(^|/)messages/index\.json$"):
        try:
            index = json.loads(tree.text(f)) or {}
        except ValueError:
            pass
        break
    channels: list[PkgChannel] = []
    for cj in tree.find(r"(^|/)channel\.json$"):
        folder = cj.rsplit("/", 1)[0] if "/" in cj else ""
        try:
            meta = json.loads(tree.text(cj))
        except ValueError:
            continue
        cid = str(meta.get("id") or re.sub(r"^c", "", folder.rsplit("/", 1)[-1]))
        recips = []
        for r in meta.get("recipients") or []:
            recips.append(str(r.get("id") if isinstance(r, dict) else r))
        msg_file = None
        for cand in ("messages.json", "messages.csv"):
            p = f"{folder}/{cand}" if folder else cand
            hits = [x for x in tree.files if x.lower() == p.lower()]
            if hits:
                msg_file = hits[0]
                break
        channels.append(PkgChannel(cid, folder, str(meta.get("type", "")), recips,
                                   _index_name(index.get(cid)) if index.get(cid) else "", msg_file))
    return {"account": account, "index_size": len(index), "channels": channels}


def _read_pkg_messages(tree: Tree, ch: PkgChannel) -> list[Rec]:
    if not ch.msg_file:
        return []
    ts = TsParser(naive_utc=True)
    text = tree.text(ch.msg_file)
    if ch.msg_file.lower().endswith(".csv"):
        return parse_csv_text(text, ts, ch.msg_file, delimiter=",").records
    return parse_json_text(text, ts, ch.msg_file).records


# =========================================================================== resolution
def _settings_friends(settings) -> list:
    try:
        return list(_disc(settings).friends)
    except Exception:
        return []


def _known_me(settings) -> set[str]:
    out = {"me", "myself"}
    try:
        if settings.general.user_name:
            out.add(norm_name(settings.general.user_name))
        if getattr(_disc(settings), "self_user_id", ""):
            out.add(str(_disc(settings).self_user_id).strip())
        for n in getattr(_disc(settings), "self_names", []) or []:
            out.add(norm_name(n))
    except Exception:
        pass
    try:
        sid = store.meta_get("self_id")
        if sid:
            out.add(str(sid))
        for n in store.meta_get("me_names", []) or []:
            out.add(norm_name(n))
    except Exception:
        pass
    out.discard("")
    return out


def _rec_keys(r: Rec) -> set[str]:
    keys = {norm_name(r.author)} if r.author else set()
    keys |= {norm_name(x) for x in r.author_ids} | {str(x).strip() for x in r.author_ids}
    keys.discard("")
    return keys


def guess_me(records: list[Rec], me: list[str] | None, friend: str | None, settings) -> dict:
    authors = Counter(clean_name(r.author) for r in records if r.author)
    if me:
        return {"me": [m for m in me], "me_set": {norm_name(m) for m in me} | {m.strip() for m in me},
                "method": "given", "guessed": False, "authors": dict(authors.most_common())}
    if not authors:
        return {"me": [], "me_set": set(), "method": "no authors (all yours)", "guessed": False, "authors": {}}
    known = _known_me(settings)
    hits = sorted({clean_name(r.author) for r in records if r.author and _rec_keys(r) & known})
    if hits:
        return {"me": hits, "me_set": {norm_name(h) for h in hits}, "method": "known name", "guessed": True,
                "authors": dict(authors.most_common())}
    if friend:
        fset = {norm_name(friend)}
        f = match_friend(_settings_friends(settings), friend)
        if f is not None:
            from .friends import friend_keys
            fset |= friend_keys(f)
        others = [a for a in authors if norm_name(a) not in fset]
        if len(others) == 1:
            return {"me": others, "me_set": {norm_name(others[0])}, "method": "the author who isn't the friend",
                    "guessed": True, "authors": dict(authors.most_common())}
    if len(authors) == 1:
        a = next(iter(authors))
        return {"me": [a], "me_set": {norm_name(a)}, "method": "single author", "guessed": True,
                "authors": dict(authors.most_common())}
    friends = _settings_friends(settings)
    non_friend = [a for a, _ in authors.most_common() if match_friend(friends, a) is None]
    if len(non_friend) == 1:
        return {"me": non_friend, "me_set": {norm_name(non_friend[0])},
                "method": "the only author who isn't a configured friend", "guessed": True,
                "authors": dict(authors.most_common())}
    top = authors.most_common(1)[0][0]
    return {"me": [top], "me_set": {norm_name(top)}, "method": "most frequent author", "guessed": True,
            "authors": dict(authors.most_common())}


def _synth_id(channel: str, r: Rec, seen: Counter) -> str:
    key = f"{r.author or ''}\x1f{r.ts or ''}\x1f{r.text}"
    seen[key] += 1
    h = hashlib.sha1(f"{key}\x1f{seen[key]}".encode("utf-8")).hexdigest()[:16]
    return f"{channel}:{h}"


def _rows_from_records(parsed: Parsed, default_channel: str, me_info: dict, friend: str | None,
                       settings, source: str, base_ts: float) -> tuple[list[tuple], dict]:
    friends = _settings_friends(settings)
    me_set = me_info["me_set"]

    def is_me(r: Rec) -> bool:
        return r.author is None or bool(_rec_keys(r) & me_set)

    by_chan: dict[str, list[Rec]] = {}
    for r in parsed.records:
        r.text = (r.text or "").replace("\r\n", "\n").replace("\r", "\n")
        text = r.text.strip()
        if not text:
            if not r.attachments:
                continue
            r.text = ATTACHMENT_TEXT
        ch = f"{default_channel}:{r.channel}" if r.channel and not re.fullmatch(r"\d{15,22}", str(r.channel)) \
            else (str(r.channel) if r.channel else default_channel)
        by_chan.setdefault(ch, []).append(r)

    rows: list[tuple] = []
    summary = {"channels": {}, "me": 0, "them": 0}
    for ch, recs in by_chan.items():
        others = Counter(clean_name(r.author) for r in recs if not is_me(r))

        def them_label(r: Rec) -> str:
            name = clean_name(r.author)
            f = match_friend(friends, name, *r.author_ids)
            if f is not None:
                return f.name
            if friend and (len(others) == 1 or norm_name(name) == norm_name(friend)
                           or norm_name(friend) in _rec_keys(r)):
                f2 = match_friend(friends, friend)
                return f2.name if f2 else friend
            return name

        them_labels = {them_label(r) for r in recs if not is_me(r)}
        if len(them_labels) == 1:
            me_friend = next(iter(them_labels))
        elif friend:
            f2 = match_friend(friends, friend)
            me_friend = f2.name if f2 else friend
        else:
            label = parsed.channel_names.get(str(recs[0].channel) if recs[0].channel else "", "")
            f3 = match_friend(friends, label) if label else None
            me_friend = f3.name if f3 else ""
        # timestamps: keep file order; fill gaps forward; synthesize when absent
        have_ts = any(r.ts for r in recs)
        last = None
        seen: Counter = Counter()
        src = source if have_ts else f"{source}:nots"
        for i, r in enumerate(recs):
            if r.ts:
                last = r.ts
                t = r.ts
            elif last is not None:
                last += 0.001
                t = last
            else:
                t = base_ts - (len(recs) - i) * 60.0
            mine = is_me(r)
            mid = r.msg_id if (r.msg_id and re.fullmatch(r"\d{15,22}", r.msg_id)) else \
                (f"{ch}:{r.msg_id}" if r.msg_id else _synth_id(ch, r, seen))
            rows.append((ch, me_friend if mine else them_label(r),
                         "me" if mine else "them", r.text, float(t), mid, src))
            summary["me" if mine else "them"] += 1
        summary["channels"][ch] = {"friend": me_friend, "messages": len(recs)}
    return rows, summary


# =========================================================================== package rows
OWN_PACKAGE = ("That package is yours, so it would teach this voice your own messages. If that is what you want, "
               "choose Whose messages: Mine.")


def _package_rows(tree: Tree, scan: dict, friend: str | None, owner: str, settings,
                  notes: list[str], for_profile: bool = False) -> tuple[list[tuple], dict]:
    friends = _settings_friends(settings)
    account = scan["account"] or {}
    acc_id = str(account.get("id") or "") or None
    acc_names = [account.get(k) for k in ("username", "global_name", "display_name") if account.get(k)]
    self_id = None
    try:
        self_id = (str(getattr(_disc(settings), "self_user_id", "") or "") or store.meta_get("self_id")) or None
    except Exception:
        pass
    channels: list[PkgChannel] = scan["channels"]
    dms = [c for c in channels if _is_dm(c.type, c.recipients)]
    skipped_non_dm = len(channels) - len(dms)
    if skipped_non_dm:
        notes.append(f"{skipped_non_dm} server/group channel(s) skipped (only 1:1 DMs are imported)")

    # --- whose package is this?
    role = owner if owner in ("me", "them") else None
    method = "given" if role else ""
    owner_friend = None
    if role is None and acc_id:
        if self_id and acc_id == self_id:
            role, method = "me", "account id = your id"
        elif (f := match_friend(friends, acc_id, *acc_names)) is not None:
            role, method, owner_friend = "them", "account matches configured friend", f
        elif self_id:
            role, method = "them", "account is not yours"
        elif for_profile:
            role, method = "them", "assumed someone else's (a voice learns from them unless you say it is yours)"
        else:
            role, method = "me", "first package imported (assumed yours)"
    if role is None:   # bare channel folder(s) without account/user.json
        all_ids: list[str] = []
        for c in dms:
            all_ids += [r.msg_id for r in _read_pkg_messages(tree, c)[:200] if r.msg_id]
        if all_ids and store.existing_ids(all_ids, "me"):
            role, method = "me", "messages already known as yours"
        elif any(store.channel_friend(c.channel_id) for c in dms):
            role, method = "them", "channel already imported from your package"
        elif self_id and any(self_id in c.recipients for c in dms) and friend:
            role, method = "them", "channel includes you as recipient"
        else:
            raise ValueError("Can't tell whose messages these are (no account/user.json). "
                             "Pass owner='me' or owner='them'.")
    if for_profile and ((role == "me" and method != "given")
                        or (role == "them" and acc_id and self_id and acc_id == self_id)):
        raise ValueError(OWN_PACKAGE)       # a voice learns from someone else unless the owner says it is theirs
    if role == "me" and acc_id and not self_id and not for_profile:     # (a voice's import never writes the owner's meta)
        store.meta_set("self_id", acc_id)
        self_id = acc_id
        notes.append(f"remembered your Discord account id {acc_id}")

    rows: list[tuple] = []
    summary: dict = {"owner": role, "owner_method": method, "channels": {}, "me": 0, "them": 0,
                     "skipped_dm_channels": 0}
    for c in dms:
        label = None
        if role == "me":
            other_id = next((r for r in c.recipients if r != (acc_id or self_id or "")), "")
            f = match_friend(friends, other_id, c.name)
            if f is not None:
                label = f.name
            elif friend and (norm_name(c.name) == norm_name(friend) or len(dms) == 1):
                label = friend
        else:
            known = store.channel_friend(c.channel_id)
            shared = bool(self_id and self_id in c.recipients) or bool(known)
            if not shared:
                continue          # the friend's DMs with other people: never imported
            if known:
                label = known
            elif owner_friend is not None:
                label = owner_friend.name
            elif friend:
                f = match_friend(friends, friend)
                label = f.name if f else friend
            elif for_profile:       # a voice only needs the DM that is with you; its label is only a name
                label = c.name or "friend"
        if not label:
            summary["skipped_dm_channels"] += 1
            continue
        recs = _read_pkg_messages(tree, c)
        n = 0
        for r in recs:
            text = (r.text or "").replace("\r\n", "\n").strip() or (ATTACHMENT_TEXT if r.attachments else "")
            if not text or r.ts is None:
                continue
            mid = r.msg_id or _synth_id(c.channel_id, r, Counter())
            rows.append((c.channel_id, label, role, text, float(r.ts), mid, "discord_package"))
            n += 1
        summary[role] += n
        summary["channels"][c.channel_id] = {"friend": label, "messages": n, "index_name": c.name,
                                             "file": c.msg_file}
    if summary["skipped_dm_channels"]:
        notes.append(f"{summary['skipped_dm_channels']} DM channel(s) with people who aren't configured friends "
                     "skipped (add them in settings, or pass friend=)")
    return rows, summary


# =========================================================================== entry points
def _generic_files(tree: Tree) -> list[str]:
    exts = JSON_EXTS | CSV_EXTS | TEXT_EXTS
    return [f for f in tree.files if Path(f).suffix.lower() in exts and not f.lower().endswith("index.json")]


def _split_me(me: Any) -> list[str] | None:
    if not me:
        return None
    if isinstance(me, str):
        parts = [p.strip() for p in me.split(",")]
    else:
        parts = [str(p).strip() for p in me]
    parts = [p for p in parts if p]
    return parts or None


def guess_person(records: list[Rec], me: list[str] | None, friend: str | None, settings) -> dict:
    """Which author a voice other than yours is about. Given names win (ticking your own name there is a choice you
    made). Otherwise never you: the friend if one was named, else the most frequent author who isn't one of your
    names. A file with no authors is all theirs; one whose authors are all you gives nobody, and says so."""
    if me:
        return guess_me(records, me, friend, settings)
    authors = Counter(clean_name(r.author) for r in records if r.author)
    if not authors:
        return {"me": [], "me_set": set(), "method": "no authors (all of it is theirs)", "guessed": False, "authors": {}}
    known = _known_me(settings)
    yours = {clean_name(r.author) for r in records if r.author and _rec_keys(r) & known}
    others = [a for a, _ in authors.most_common() if a not in yours]
    if friend and others:
        f = match_friend(_settings_friends(settings), friend)
        fset = {norm_name(friend)}
        if f is not None:
            from .friends import friend_keys
            fset |= friend_keys(f)
        named = [a for a in others if norm_name(a) in fset]
        if named:
            return {"me": named, "me_set": {norm_name(a) for a in named}, "method": "the author named like the friend",
                    "guessed": True, "authors": dict(authors.most_common())}
    if not others:
        return {"me": [], "me_set": set(), "method": "every author looks like you", "guessed": True,
                "authors": dict(authors.most_common())}
    top = others[0]
    return {"me": [top], "me_set": {norm_name(top)},
            "method": "the only author who isn't you" if len(others) == 1 else "the most frequent author who isn't you",
            "guessed": True, "authors": dict(authors.most_common())}


def _tag_links(rows: list[tuple], summary: dict, notes: list[str]) -> list[tuple]:
    """In a text or csv log an attachment is a link inside the text, and nothing else is told from a sentence. Every
    stored line has its URLs replaced by what they point at ([image], [video], [gif], [link]); a line that is only
    that is stored as the attachment stand-in, as a real attachment already is. Counted in summary['links']."""
    out: list[tuple] = []
    changed = alone = mine_alone = 0
    for row in rows:
        text = row[3]
        if links.has_url(text):
            new = links.store_text(text)
            changed += 1
            if new == ATTACHMENT_TEXT:
                alone += 1
                mine_alone += row[2] == "me"
            row = (*row[:3], new, *row[4:])
        out.append(row)
    summary["links"] = {"lines": changed, "media_only": alone, "media_only_mine": mine_alone}
    if changed:
        notes.append(f"{changed} line(s) had links; they are kept as [image], [video], [gif] or [link]"
                     + (f", and {alone} that were only a link or a picture count as attachments" if alone else ""))
    return out


def _analyse(path: Path, friend: str | None, me: Any, owner: str, settings, for_profile: bool = False) -> dict:
    """for_profile: the messages are for a voice other than yours. The person the voice is about is author `me` in
    the rows (a friend's package is all theirs), and nobody is taken for you unless you say so."""
    path = Path(path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"{path} not found")
    me_list = _split_me(me)
    notes: list[str] = []
    known = _known_me(settings) | ({friend} if friend else set())
    if path.is_dir() or zipfile.is_zipfile(path):
        tree = Tree(path)
        try:
            scan = scan_package(tree)
            if scan["channels"]:
                log.info("persona import: Discord data package at %s (%d channels, account=%s, index=%d)",
                         path, len(scan["channels"]), bool(scan["account"]), scan["index_size"])
                rows, summary = _package_rows(tree, scan, friend, owner, settings, notes, for_profile)
                if for_profile and summary.get("owner") == "them":     # all of it is the package owner's: the voice's person
                    rows = [(ch, fr, "me", text, ts, mid, src) for ch, fr, _a, text, ts, mid, src in rows]
                    summary["me"], summary["them"] = summary.get("them", 0), 0
                rows = _tag_links(rows, summary, notes)
                files = sorted({c.msg_file for c in scan["channels"] if c.msg_file})
                fmts = sorted({Path(f).suffix.lstrip(".") for f in files})
                return {"format": "discord_package", "files": files, "rows": rows, "summary": summary,
                        "mapping": {"message_files": fmts, "account": bool(scan["account"]),
                                    "index_entries": scan["index_size"]},
                        "notes": notes, "me_info": {"me": [], "method": "package owner", "guessed": False,
                                                    "authors": {}}}
            parsed_list = []
            for f in _generic_files(tree):
                try:
                    parsed_list.append(parse_file_bytes(f, tree.read(f), known_names=known))
                except Exception as e:  # noqa: BLE001
                    notes.append(f"{f}: {type(e).__name__}: {e}")
        finally:
            tree.close()
    else:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError("file is too large")
        parsed_list = [parse_file_bytes(path.name, path.read_bytes(), known_names=known,
                                        mtime=path.stat().st_mtime)]
    parsed_list = [p for p in parsed_list if p.records] or parsed_list
    all_recs = [r for p in parsed_list for r in p.records]
    me_info = (guess_person if for_profile else guess_me)(all_recs, me_list, friend, settings)
    rows: list[tuple] = []
    summary: dict = {"channels": {}, "me": 0, "them": 0}
    base_ts = path.stat().st_mtime
    for p in parsed_list:
        notes += [f"{p.file}: {n}" if p.file else n for n in p.notes]
        chan = "file:" + hashlib.sha1(f"{path.resolve()}|{p.file}".lower().encode()).hexdigest()[:10]
        r, s = _rows_from_records(p, chan, me_info, friend, settings, source=p.format, base_ts=base_ts)
        rows += r
        for ch, info in s["channels"].items():      # multi-part exports share a channel: add, don't replace
            prev = summary["channels"].get(ch)
            if prev is None:
                summary["channels"][ch] = dict(info)
            else:
                prev["messages"] = prev.get("messages", 0) + info.get("messages", 0)
        summary["me"] += s["me"]
        summary["them"] += s["them"]
    rows = _tag_links(rows, summary, notes)
    fmt = parsed_list[0].format if len(parsed_list) == 1 else "multiple"
    mapping = parsed_list[0].mapping if len(parsed_list) == 1 else {p.file: p.format for p in parsed_list}
    log.info("persona import: %s format=%s mapping=%s me=%s (%s)", path, fmt, mapping, me_info["me"],
             me_info["method"])
    return {"format": fmt, "files": [p.file for p in parsed_list], "rows": rows, "summary": summary,
            "mapping": mapping, "notes": notes, "me_info": me_info}


def preview(path: str | Path, friend: str | None = None, me: Any = None, owner: str = "auto",
            settings=None, samples: int = 8, profile: str = "") -> dict:
    """Detect the format and authors without writing anything. `profile`: a voice other than yours, so `me` in
    the answer is the person it is about, never you unless you ticked yourself."""
    a = _analyse(Path(path), friend, me, owner, settings, for_profile=bool(profile) and profile != "me")
    rows = a["rows"]
    step = max(1, len(rows) // samples) if rows else 1
    sample = [{"author": r[2], "friend": r[1], "text": r[3][:160], "ts": r[4]} for r in rows[::step][:samples]]
    mi = a["me_info"]
    return {"format": a["format"], "files": a["files"], "mapping": a["mapping"], "authors": mi.get("authors", {}),
            "me": mi.get("me", []), "me_guessed": mi.get("guessed", False), "me_method": mi.get("method", ""),
            "messages": len(rows), "mine": sum(1 for r in rows if r[2] == "me"),
            "theirs": sum(1 for r in rows if r[2] == "them"),
            "friends": sorted({r[1] for r in rows if r[1]}), "summary": a["summary"], "notes": a["notes"],
            "samples": sample}


def rows_for_profile(path: str | Path, friend: str | None = None, me: Any = None, owner: str = "auto",
                     settings=None) -> dict:
    """Parsed messages of someone other than the owner: nothing goes to persona_messages. `me`
    names the person the profile is about, and nobody is taken for the owner unless named. {format, notes, convs:
    channel -> messages (the person's lines are author "me"), me_info, summary}."""
    a = _analyse(Path(path), friend, me, owner, settings, for_profile=True)
    convs: dict[str, list[dict]] = {}
    for ch, fr, author, text, ts, mid, source in a["rows"]:
        convs.setdefault(ch, []).append({"channel_id": ch, "friend": fr, "author": author, "text": text, "ts": ts,
                                         "msg_id": mid, "source": source})
    for rows in convs.values():
        rows.sort(key=lambda m: m["ts"])
    return {"format": a["format"], "notes": a["notes"], "convs": convs, "me_info": a["me_info"], "summary": a["summary"]}


def import_path(path: str | Path, friend: str | None = None, me: Any = None, owner: str = "auto",
                settings=None) -> dict:
    """Parse + store (idempotent). Returns counts and what was detected."""
    store.ensure_schema()
    t0 = time.perf_counter()
    a = _analyse(Path(path), friend, me, owner, settings)
    new, updated = store.insert_messages(a["rows"])
    mi = a["me_info"]
    if mi.get("method") == "given" and mi.get("me"):
        names = set(store.meta_get("me_names", []) or [])
        store.meta_set("me_names", sorted(names | set(mi["me"])))
    res = {"format": a["format"], "files": a["files"], "mapping": a["mapping"], "parsed": len(a["rows"]),
           "inserted": new, "updated": updated, "duplicates": len(a["rows"]) - new - updated,
           "mine": sum(1 for r in a["rows"] if r[2] == "me"), "theirs": sum(1 for r in a["rows"] if r[2] == "them"),
           "authors": mi.get("authors", {}), "me": mi.get("me", []), "me_guessed": mi.get("guessed", False),
           "me_method": mi.get("method", ""), "friends": sorted({r[1] for r in a["rows"] if r[1]}),
           "summary": a["summary"], "notes": a["notes"], "ms": round((time.perf_counter() - t0) * 1000)}
    log.info("persona import done: %s", {k: res[k] for k in ("format", "parsed", "inserted", "updated", "mine",
                                                               "theirs", "me", "me_method")})
    return res
