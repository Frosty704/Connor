"""What a master is made of: checks on save, quote lists, and importing a file.

Every byte here is untrusted material. Nothing in a master or a card is ever acted on: it reaches a
model only as text inside a voice block, and the compile prompt calls it material, not instructions.
"""
from __future__ import annotations

import base64
import json
import re
import struct
import zlib
from pathlib import Path
from typing import Any

from .store import MAX_MASTER_CHARS

MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_PNG_BYTES = 40 * 1024 * 1024
MIN_QUOTE_RUN = 3
_PLACEHOLDER = re.compile(r"\{\{\s*(char|user)\s*\}\}", re.I)
_QUOTE_LINE = re.compile(r"""^\s*(?:(?:[-*•>]|\d+[.)])\s*)*(?:[\w .'-]{1,30}:\s*)?["“‘'](?P<q>.{3,}?)["”’'][\s.,;:!?-]*(?:\([^)]*\))?\s*$""")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# What a Character Card holds. `system_prompt` and `post_history_instructions` exist to replace the
# host's own prompt, which is exactly what Connor must not allow, so they're dropped and reported.
_DROPPED = ("system_prompt", "post_history_instructions")
_IGNORED = ("character_book", "creator_notes")


def fill_placeholders(text: str, name: str, user: str) -> str:
    return _PLACEHOLDER.sub(lambda m: name if m.group(1).lower() == "char" else user, text)


def check_master(text: str) -> str:
    """Raises on what can't be saved, returns the text."""
    t = str(text or "")
    if not t.strip():
        raise ValueError("A master can't be empty.")
    if len(t) > MAX_MASTER_CHARS:
        raise ValueError(f"A master is limited to {MAX_MASTER_CHARS:,} characters.")
    return t


def split_quotes(text: str) -> tuple[str, list[dict]]:
    """Pull runs of 3 or more quoted lines out of a master: they make up most of its tokens and
    work better as examples. Returns (text without them, [{context, line}]). A quote inside a
    paragraph stays where it is."""
    lines = text.splitlines()
    keep: list[str] = []
    quotes: list[dict] = []
    i = 0
    while i < len(lines):
        j = i
        run: list[str] = []
        while j < len(lines):
            if not lines[j].strip() and run:
                j += 1
                continue
            m = _QUOTE_LINE.match(lines[j])
            if not m:
                break
            run.append(m.group("q").strip())
            j += 1
        if len(run) >= MIN_QUOTE_RUN:
            quotes += [{"context": "", "line": q} for q in run]
            i = j
        else:
            keep.append(lines[i])
            i += 1
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(keep)).strip()
    return (body + "\n" if body else ""), quotes


def _png_chunks(raw: bytes) -> dict[str, str]:
    """Text chunks of a PNG, by keyword. Only tEXt, zTXt and iTXt are read."""
    out: dict[str, str] = {}
    pos = len(_PNG_MAGIC)
    while pos + 8 <= len(raw):
        size, kind = struct.unpack(">I4s", raw[pos:pos + 8])
        data = raw[pos + 8:pos + 8 + size]
        pos += 12 + size
        try:
            if kind == b"tEXt":
                key, _, val = data.partition(b"\0")
                out[key.decode("latin-1")] = val.decode("latin-1")
            elif kind == b"zTXt":
                key, _, val = data.partition(b"\0")
                out[key.decode("latin-1")] = zlib.decompressobj().decompress(val[1:], MAX_TEXT_BYTES).decode("utf-8")
            elif kind == b"iTXt":
                key, _, rest = data.partition(b"\0")
                compressed, _method = rest[0], rest[1]
                _lang, _, rest = rest[2:].partition(b"\0")
                _trans, _, val = rest.partition(b"\0")
                val = zlib.decompressobj().decompress(val, MAX_TEXT_BYTES) if compressed else val
                out[key.decode("latin-1")] = val.decode("utf-8")
        except (ValueError, IndexError, zlib.error):
            continue
        if kind == b"IEND":
            break
    return out


def _card_from_png(raw: bytes) -> dict:
    chunks = _png_chunks(raw)
    data = chunks.get("ccv3") or chunks.get("chara")
    if not data:
        raise ValueError("This picture has no character card in it.")
    try:
        return json.loads(base64.b64decode(data).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise ValueError("The character card in this picture can't be read.") from e


def _example_rows(mes_example: str) -> list[dict]:
    """`<START>` blocks of `{{user}}:` and `{{char}}:` lines -> {context, line}."""
    rows: list[dict] = []
    for block in re.split(r"<START>", mes_example or "", flags=re.I):
        ctx = ""
        for raw in block.splitlines():
            m = re.match(r"^\s*\{\{\s*(user|char)\s*\}\}\s*:\s*(.+)$", raw, re.I)
            if not m:
                continue
            if m.group(1).lower() == "user":
                ctx = m.group(2).strip()
            else:
                rows.append({"context": ctx, "line": m.group(2).strip()})
                ctx = ""
    return rows


def parse_card(card: dict) -> dict:
    """A Character Card (V1, V2 or V3 fields) -> {name, master, examples, dropped, ignored}."""
    data = card.get("data") if isinstance(card.get("data"), dict) else card
    get = lambda k: str(data.get(k) or "").strip()     # noqa: E731
    name = get("name")
    parts = [get("description")]
    if get("personality"):
        parts.append("Personality: " + get("personality"))
    if get("scenario"):
        parts.append("Scenario: " + get("scenario"))
    rows = [{"context": "", "line": get("first_mes")}] if get("first_mes") else []
    rows += [{"context": "", "line": str(g).strip()} for g in (data.get("alternate_greetings") or [])
             if isinstance(g, str) and g.strip()]
    rows += _example_rows(get("mes_example"))
    return {"name": name, "master": "\n\n".join(p for p in parts if p), "examples": rows, "format": "character card",
            "dropped": [k for k in _DROPPED if data.get(k)], "ignored": [k for k in _IGNORED if data.get(k)]}


def _looks_like_card(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    d = obj.get("data") if isinstance(obj.get("data"), dict) else obj
    return bool(d.get("name")) and any(d.get(k) for k in ("description", "personality", "first_mes", "mes_example"))


def read_import(path: str | Path) -> dict:
    """Plain text, Markdown, Character Card JSON or PNG -> {name, master, examples, dropped, ignored,
    format}. Reads only; nothing is stored."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"{p} not found")
    size = p.stat().st_size
    with p.open("rb") as f:
        head = f.read(8)
    if head == _PNG_MAGIC:
        if size > MAX_PNG_BYTES:
            raise ValueError("That picture is too large.")
        return parse_card(_card_from_png(p.read_bytes()))
    if size > MAX_TEXT_BYTES:
        raise ValueError("That file is too large for a master.")
    text = p.read_bytes().decode("utf-8-sig", "replace").replace("\r\n", "\n").replace("\r", "\n")
    if p.suffix.lower() == ".json":
        try:
            obj = json.loads(text)
        except ValueError as e:
            raise ValueError("That JSON file can't be read.") from e
        if not _looks_like_card(obj):
            raise ValueError("That JSON file isn't a character card.")
        return parse_card(obj)
    return {"name": p.stem.replace("_", " ").replace("-", " ").strip(), "master": text, "examples": [],
            "format": "text", "dropped": [], "ignored": []}
