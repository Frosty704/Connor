"""Stream-convert a DiscordChatExporter HTML export into JSONL for the persona importer.

Never builds a DOM of the whole file: it reads fixed-size chunks, cuts them at
``<div class=chatlog__message-group>`` boundaries (user text is HTML-escaped, so the
marker can't occur inside content) and parses one group at a time with lxml.

One JSON object per message::

    {"id", "channel", "author", "username", "author_id", "ts" (ISO 8601 UTC),
     "text", "reply_to", "attachments": [...], "type": "default"|"system"}
    (+ "embeds": [...] when present, "bot": true for bot/app authors)

``ts`` comes from the message snowflake (exact, timezone-proof). ``channel`` is the DM
channel id, recovered from attachment URLs (``cdn.discordapp.com/attachments/<channel>/``)
unless ``--channel`` is given. Bot and system messages (calls, pins...) are dropped by
default (``--keep-bots`` / ``--keep-system``). The persona importer refuses single files
over 300 MB, so output larger than ``--max-mb`` is split into ``<out stem>/partNNN.jsonl``
(import that folder; the numeric channel id merges the parts into one conversation).

Usage:  python scripts/convert_dce_html.py EXPORT.html [OUT.jsonl] [--limit N]
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from lxml import etree, html as lhtml

DISCORD_EPOCH_MS = 1420070400000
GROUP_MARK = b"<div class=chatlog__message-group>"
GROUP_RX = re.compile(rb"<div class=\"?chatlog__message-group\"?>")
ATT_CHAN_RX = re.compile(rb"discord(?:app)?\.(?:com|net)/attachments/(\d{15,22})/")
PREAMBLE_RX = re.compile(rb"class=\"?preamble__entry\"?>([^<]*)<")
REPLY_ID_RX = re.compile(r"(\d{15,22})")
CHUNK = 8 << 20
LINE_SEPS = ("\u0085", " ", " ")
LINE_SEP_ESC = {ord(c): f"\\u{ord(c):04x}" for c in LINE_SEPS}
PARSER = lhtml.HTMLParser(encoding="utf-8", recover=True, remove_comments=True, no_network=True,
                          huge_tree=True)


def classes(el) -> set[str]:
    c = el.get("class")
    return set(c.split()) if c else set()


def snowflake_iso(mid: str) -> str | None:
    try:
        ms = (int(mid) >> 22) + DISCORD_EPOCH_MS
    except ValueError:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds")


def _file_name(url: str) -> str:
    name = url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    return name or url


# ------------------------------------------------------------------ markdown -> plain text
SKIP_CLASSES = {"chatlog__edited-timestamp", "chatlog__markdown-quote-border"}


def md_text(el) -> str:
    out: list[str] = []
    _walk(el, out)
    return "".join(out)


def _walk(el, out: list[str]) -> None:
    if el.text:
        out.append(el.text)
    for ch in el:
        if not isinstance(ch.tag, str):          # comment / PI
            if ch.tail:
                out.append(ch.tail)
            continue
        _node(ch, out)
        if ch.tail:
            out.append(ch.tail)


def _node(el, out: list[str]) -> None:
    tag = el.tag.lower()
    cls = classes(el)
    if cls & SKIP_CLASSES or tag in ("svg", "script", "style"):
        return
    if tag == "br":
        out.append("\n")
        return
    if tag == "img":
        if "chatlog__emoji" in cls:
            alt = (el.get("alt") or "").strip()
            if alt and re.fullmatch(r"[\w~-]+", alt):     # custom emoji: alt is its name
                alt = f":{alt}:"
            out.append(alt or ":" + (el.get("title") or "emoji").strip(":") + ":")
        return
    if "chatlog__markdown-mention" in cls:
        t = md_text(el).strip()
        out.append(t if t[:1] in "@#" else "@" + t)
        return
    if tag == "a":
        href = (el.get("href") or "").strip()
        t = md_text(el)
        if not href or not t.strip() or t.strip().rstrip("/") == href.rstrip("/") or href.startswith("#"):
            out.append(t or href)
        elif t.strip().startswith(("http://", "https://")):
            out.append(t)
        else:
            out.append(f"{t} ({href})")
        return
    if tag == "code" or "chatlog__markdown-pre" in cls:
        t = md_text(el)
        if "chatlog__markdown-pre--multiline" in cls or "\n" in t:
            out.append(f"```\n{t.strip(chr(10))}\n```")
        else:
            out.append(f"`{t}`")
        return
    if "chatlog__markdown-spoiler" in cls:
        out.append(f"||{md_text(el)}||")
        return
    if "chatlog__markdown-quote" in cls:
        inner = []
        for ch in el:
            if isinstance(ch.tag, str) and "chatlog__markdown-quote-content" in classes(ch):
                inner.append(md_text(ch))
        body = "".join(inner) if inner else md_text(el)
        q = "\n".join("> " + ln for ln in body.strip("\n").split("\n"))
        if out and out[-1] and not out[-1].endswith("\n"):
            q = "\n" + q
        out.append(q + "\n")
        return
    if tag in ("div", "p", "li") and out and out[-1] and not out[-1].endswith("\n") and \
            "chatlog__markdown" not in cls:
        out.append("\n")
    _walk(el, out)


def clean(s: str) -> str:
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ")
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


# ------------------------------------------------------------------ one message container
def _find(el, cls_name: str, tag: str | None = None):
    for d in el.iter(tag or etree.Element):
        if isinstance(d.tag, str) and cls_name in classes(d):
            return d
    return None


def parse_container(c, author: dict) -> dict | None:
    mid = c.get("data-message-id") or (c.get("id") or "").rsplit("-", 1)[-1]
    if not mid.isdigit():
        return None
    msg = {"id": mid, "channel": None, "author": author.get("name"), "username": author.get("username"),
           "author_id": author.get("id"), "ts": snowflake_iso(mid), "text": "", "reply_to": None,
           "attachments": [], "type": "default"}
    if author.get("bot"):
        msg["bot"] = True
    primary = None
    for ch in c.iter("div"):
        if "chatlog__message-primary" in classes(ch):
            primary = ch
            break
    if primary is None:
        return msg

    # system notification (call, pin, recipient change...)
    sys_content = None
    sys_author = None
    for ch in primary:
        if not isinstance(ch.tag, str):
            continue
        cl = classes(ch)
        if "chatlog__system-notification-content" in cl:
            sys_content = ch
        elif "chatlog__system-notification-author" in cl:
            sys_author = ch
    if sys_content is not None:
        msg["type"] = "system"
        if sys_author is not None:
            msg["author"] = clean(sys_author.text_content()) or sys_author.get("title")
            msg["username"] = sys_author.get("title")
            msg["author_id"] = sys_author.get("data-user-id")
            msg.pop("bot", None)
        msg["text"] = clean(" ".join(sys_content.text_content().split()))
        return msg

    texts: list[str] = []
    embeds: list[str] = []
    for ch in primary:
        if not isinstance(ch.tag, str):
            continue
        cl = classes(ch)
        if "chatlog__reply" in cl:
            link = _find(ch, "chatlog__reply-link")
            if link is not None:
                m = REPLY_ID_RX.search(link.get("onclick") or "")
                msg["reply_to"] = m.group(1) if m else None
        elif "chatlog__content" in cl:
            texts.append(md_text(ch))
        elif "chatlog__attachment" in cl:
            name_el = _find(ch, "chatlog__attachment-generic-name")
            a = name_el.find(".//a") if name_el is not None else None
            if name_el is not None:
                msg["attachments"].append(clean(name_el.text_content()) or _file_name(a.get("href", "") if a is not None else ""))
            else:
                a = ch.find(".//a")
                src = (a.get("href") if a is not None else None) or next(
                    (x.get("src") for x in ch.iter("img", "video", "audio", "source") if x.get("src")), "")
                msg["attachments"].append(_file_name(src) if src else "attachment")
        elif "chatlog__sticker" in cl:
            msg["attachments"].append(f"[sticker: {(ch.get('title') or 'sticker').strip()}]")
        elif "chatlog__embed" in cl:
            t = _find(ch, "chatlog__embed-title")
            title = clean(t.text_content()) if t is not None else ""
            if not title:
                au = _find(ch, "chatlog__embed-author")
                title = clean(au.text_content()) if au is not None else ""
            if not title:
                d = _find(ch, "chatlog__embed-description")
                title = clean(d.text_content())[:200] if d is not None else ""
            embeds.append(title or "embed")
        elif "chatlog__forwarded" in cl:
            fc = _find(ch, "chatlog__forwarded-content")
            ft = clean(md_text(fc)) if fc is not None else ""
            texts.append("[forwarded]" + (" " + ft if ft else ""))
            for x in ch.iter("img", "video", "a"):
                if "chatlog__forwarded-attachment" in classes(x) and x.get("src"):
                    msg["attachments"].append(_file_name(x.get("src")))
    text = clean("\n".join(t for t in texts if t.strip()))
    if embeds:
        msg["embeds"] = embeds
    if not text:
        parts = [a if a.startswith("[") else f"[attachment: {a}]" for a in msg["attachments"]]
        parts += [f"[embed: {e}]" if e != "embed" else "[embed]" for e in embeds]
        text = " ".join(parts)
    msg["text"] = text
    return msg


def parse_group(seg: bytes) -> list[dict]:
    if b"\x00" in seg:           # libxml2 treats NUL as end-of-input -> later messages would vanish
        seg = seg.replace(b"\x00", "�".encode())
    root = etree.fromstring(b"<html><body><div>" + seg + b"</div></body></html>", PARSER)
    if root is None:
        return []
    out: list[dict] = []
    author: dict = {}
    for c in root.iter("div"):
        if "chatlog__message-container" not in classes(c):
            continue
        a = _find(c, "chatlog__author", "span")
        if a is not None:
            author = {"name": clean(a.text_content()) or a.get("title"), "username": a.get("title"),
                      "id": a.get("data-user-id"), "bot": False}
            hdr = a.getparent()
            if hdr is not None and any("chatlog__author-tag" in classes(x) for x in hdr):
                author["bot"] = True
        m = parse_container(c, author)
        if m is not None:
            out.append(m)
    return out


# ------------------------------------------------------------------ streaming driver
def detect(path: Path, scan_bytes: int = 64 << 20) -> tuple[str | None, list[str]]:
    chans: Counter = Counter()
    pre: list[str] = []
    with open(path, "rb") as f:
        head = f.read(scan_bytes)
    for m in ATT_CHAN_RX.finditer(head):
        chans[m.group(1).decode()] += 1
    for m in PREAMBLE_RX.finditer(head[:2 << 20]):
        pre.append(m.group(1).decode("utf-8", "replace").strip())
    return (chans.most_common(1)[0][0] if chans else None), pre


def iter_groups(path: Path):
    with open(path, "rb") as f:
        buf = b""
        first = True
        while True:
            chunk = f.read(CHUNK)
            if not chunk:
                break
            buf += chunk
            starts = [m.start() for m in GROUP_RX.finditer(buf)]
            if first:
                if not starts:
                    if len(buf) > 64 << 20:
                        buf = buf[-(1 << 20):]
                    continue
                buf = buf[starts[0]:]
                starts = [s - starts[0] for s in starts]
                first = False
            for a, z in zip(starts, starts[1:]):
                yield buf[a:z]
            buf = buf[starts[-1]:] if starts else buf
        if buf and not first:
            end = buf.find(b"<div class=postamble")
            yield buf if end < 0 else buf[:end]


class Writer:
    def __init__(self, out: Path, max_bytes: int):
        self.out, self.max = out, max_bytes
        self.dir = out.with_suffix("")
        self.parts: list[Path] = []
        self.f = None
        self.size = 0
        self.total = 0
        self._open(out.with_name(out.name + ".tmp"))

    def _open(self, p: Path) -> None:
        self.f = open(p, "wb")
        self.parts.append(p)
        self.size = 0

    def write(self, obj: dict) -> None:
        s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        if any(c in s for c in LINE_SEPS):     # str.splitlines() (the importer) would break the line
            s = s.translate(LINE_SEP_ESC)
        line = (s + "\n").encode("utf-8")
        if self.max and self.size and self.size + len(line) > self.max:
            self.f.close()
            self._open(self.out.with_name(f"{self.out.name}.tmp{len(self.parts)}"))
        self.f.write(line)
        self.size += len(line)
        self.total += len(line)

    def close(self) -> list[Path]:
        self.f.close()
        if len(self.parts) == 1:
            if self.dir.is_dir():
                shutil.rmtree(self.dir)
            self.parts[0].replace(self.out)
            return [self.out]
        if self.out.exists():
            self.out.unlink()
        self.dir.mkdir(parents=True, exist_ok=True)
        for old in self.dir.glob("part*.jsonl"):
            old.unlink()
        final = []
        for i, p in enumerate(self.parts, 1):
            q = self.dir / f"part{i:03d}.jsonl"
            p.replace(q)
            final.append(q)
        return final


def convert(inp: Path, out: Path, limit: int | None = None, channel: str | None = None,
            keep_bots: bool = False, keep_system: bool = False, max_mb: float = 250,
            progress_every: int = 100_000, quiet: bool = False) -> dict:
    t0 = time.perf_counter()
    det_chan, preamble = detect(inp)
    channel = channel or det_chan or ("dce:" + inp.stem)
    out.parent.mkdir(parents=True, exist_ok=True)
    w = Writer(out, int(max_mb * 1024 * 1024) if max_mb else 0)
    stats = {"messages": 0, "written": 0, "skipped_bots": 0, "skipped_system": 0, "authors": Counter(),
             "first_ts": None, "last_ts": None}
    done = False
    try:
        for seg in iter_groups(inp):
            for m in parse_group(seg):
                stats["messages"] += 1
                m["channel"] = channel
                if m["type"] == "system" and not keep_system:
                    stats["skipped_system"] += 1
                elif m.get("bot") and not keep_bots:
                    stats["skipped_bots"] += 1
                else:
                    w.write(m)
                    stats["written"] += 1
                    stats["authors"][m["author"] or "?"] += 1
                    if m["ts"]:
                        stats["first_ts"] = stats["first_ts"] or m["ts"]
                        stats["last_ts"] = m["ts"]
                if not quiet and stats["messages"] % progress_every == 0:
                    dt = time.perf_counter() - t0
                    print(f"  {stats['messages']:,} messages  {dt:.0f}s  {stats['messages'] / dt:,.0f}/s",
                          flush=True)
                if limit and stats["messages"] >= limit:
                    done = True
                    break
            if done:
                break
    finally:
        files = w.close()
    stats.update(channel=channel, preamble=preamble, files=[str(f) for f in files], bytes=w.total,
                 seconds=round(time.perf_counter() - t0, 1), authors=dict(stats["authors"].most_common()))
    return stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", type=Path)
    ap.add_argument("output", type=Path, nargs="?",
                    help="default: data/persona/import/<input stem>.jsonl (repo root)")
    ap.add_argument("--limit", type=int, default=None, help="stop after N messages (testing)")
    ap.add_argument("--channel", default=None, help="channel id (default: auto from attachment URLs)")
    ap.add_argument("--keep-bots", action="store_true", help="keep messages from bots/apps")
    ap.add_argument("--keep-system", action="store_true", help="keep system notifications (calls, pins)")
    ap.add_argument("--max-mb", type=float, default=250,
                    help="split into <out stem>/partNNN.jsonl beyond this size (0 = never)")
    a = ap.parse_args(argv)
    out = a.output or Path(__file__).resolve().parents[1] / "data" / "persona" / "import" / (a.input.stem + ".jsonl")
    st = convert(a.input, out, a.limit, a.channel, a.keep_bots, a.keep_system, a.max_mb)
    print(json.dumps(st, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
