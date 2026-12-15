"""Agent questions (ACP `elicitation/create`, form mode).

The agent sends a message plus a flat form schema (string / number / integer / boolean fields,
single-choice `enum` / `oneOf`, multi-choice arrays of those). Connor shows it on the task card,
says that the agent has a question, and answers with `{"action": "accept", "content": {...}}`,
`{"action": "decline"}` or `{"action": "cancel"}`. Answers may come from the card's form or from
the conversation (coding_task_answer / coding_task_reply), so values are matched loosely: choice
titles or values (sound-alike, numbers), yes/no words for booleans, numbers from text.
"""
from __future__ import annotations

import re
from typing import Any

from ... import names

MAX_FIELDS = 20
YES = {"yes", "y", "yeah", "yep", "true", "on", "sure", "ok", "okay", "1"}
NO = {"no", "n", "nope", "false", "off", "0"}


class AnswerError(ValueError):
    pass


def _choices(p: dict) -> list[dict]:
    if isinstance(p.get("oneOf"), list):
        return [{"value": c.get("const"), "title": str(c.get("title") or c.get("const"))}
                for c in p["oneOf"] if isinstance(c, dict) and "const" in c]
    if isinstance(p.get("enum"), list):
        titles = p.get("enumNames") if isinstance(p.get("enumNames"), list) else None
        return [{"value": v, "title": str(titles[i] if titles and i < len(titles) else v)} for i, v in enumerate(p["enum"])]
    return []


def fields(schema: dict | None) -> list[dict]:
    """Flat form schema -> [{key, title, description, type, options, required, default, min, max}]."""
    schema = schema if isinstance(schema, dict) else {}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = set(schema.get("required") or [])
    out: list[dict] = []
    for key, p in list(props.items())[:MAX_FIELDS]:
        if not isinstance(p, dict):
            continue
        t = p.get("type")
        f = {"key": str(key), "title": str(p.get("title") or key), "description": str(p.get("description") or ""),
             "required": key in required, "default": p.get("default"), "options": []}
        if t == "array":
            items = p.get("items") if isinstance(p.get("items"), dict) else {}
            f["type"], f["options"] = "multi", _choices(items) or _choices(p)
            f["min"], f["max"] = p.get("minItems"), p.get("maxItems")
        elif _choices(p):
            f["type"], f["options"] = "choice", _choices(p)
        elif t in ("number", "integer", "boolean"):
            f["type"] = t
            f["min"], f["max"] = p.get("minimum"), p.get("maximum")
        else:
            f["type"] = "string"
            f["min"], f["max"] = p.get("minLength"), p.get("maxLength")
            f["format"] = p.get("format")
        out.append(f)
    return out


def _pick(answer: Any, options: list[dict]) -> Any:
    """One option from a loose answer: exact value, exact title, "2" / "second" position, sound-alike."""
    if not options:
        raise AnswerError("no choices")
    for o in options:
        if answer == o["value"]:
            return o["value"]
    s = str(answer).strip()
    low = s.lower()
    for o in options:
        if low == str(o["value"]).lower() or low == o["title"].lower():
            return o["value"]
    m = re.fullmatch(r"(?:option\s*)?#?(\d{1,2})|([a-h])", low)
    ordinals = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "last": len(options)}
    pos = int(m.group(1)) if m and m.group(1) else (ord(m.group(2)) - 96 if m and m.group(2) else ordinals.get(
        re.sub(r"^(the\s+)?(.+?)(\s+one|\s+option)?$", r"\2", low)))
    if pos and 1 <= pos <= len(options):
        return options[pos - 1]["value"]
    chosen, opts = names.decide(names.rank(s, options, lambda o: [o["title"], str(o["value"])]))
    if chosen is not None:
        return chosen["value"]
    raise AnswerError(f"'{s}' isn't one of: " + ", ".join(o["title"] for o in (opts or options)))


def _coerce(f: dict, v: Any) -> Any:
    t = f["type"]
    if t == "choice":
        return _pick(v, f["options"])
    if t == "multi":
        items = v if isinstance(v, list) else [x for x in re.split(r"\s*(?:,|;|\band\b|\+)\s*", str(v)) if x.strip()]
        vals = []
        for x in items:
            got = _pick(x, f["options"])
            if got not in vals:
                vals.append(got)
        if f.get("min") is not None and len(vals) < int(f["min"]):
            raise AnswerError(f"pick at least {f['min']}")
        if f.get("max") is not None and len(vals) > int(f["max"]):
            raise AnswerError(f"pick at most {f['max']}")
        return vals
    if t == "boolean":
        if isinstance(v, bool):
            return v
        w = str(v).strip().lower()
        if w in YES:
            return True
        if w in NO:
            return False
        raise AnswerError("answer yes or no")
    if t in ("number", "integer"):
        if isinstance(v, bool):
            raise AnswerError("a number is needed")
        try:
            num = float(re.sub(r"[^\d.+-eE]", "", str(v))) if not isinstance(v, (int, float)) else float(v)
        except ValueError:
            raise AnswerError("a number is needed") from None
        if t == "integer":
            if num != int(num):
                raise AnswerError("a whole number is needed")
            num = int(num)
        if f.get("min") is not None and num < f["min"]:
            raise AnswerError(f"at least {f['min']}")
        if f.get("max") is not None and num > f["max"]:
            raise AnswerError(f"at most {f['max']}")
        return num
    s = str(v)
    if f.get("min") is not None and len(s) < int(f["min"]):
        raise AnswerError(f"at least {f['min']} characters")
    if f.get("max") is not None and len(s) > int(f["max"]):
        raise AnswerError(f"at most {f['max']} characters")
    return s


def validate(fs: list[dict], values: dict | None = None, text: str | None = None) -> dict:
    """Answers -> the `content` object for an accept. `text` fills the form when it has exactly one
    field, or several fields given as "key: value" / positional "A, B" for choice fields.
    Raises AnswerError listing every problem."""
    values = dict(values or {})
    by_key = {f["key"]: f for f in fs}
    if text and str(text).strip() and not values:
        t = str(text).strip()
        if len(fs) == 1:
            values[fs[0]["key"]] = t
        else:
            pairs = re.findall(r"([\w ]+?)\s*[:=]\s*([^;,\n]+)", t)
            for k, v in pairs:
                k = k.strip()
                f = by_key.get(k) or next((x for x in fs if x["title"].lower() == k.lower()), None)
                if f:
                    values[f["key"]] = v.strip()
            if not values:                                 # "1A, 2B" / "A, B": one answer per field, in order
                parts = [p for p in re.split(r"\s*[,;]\s*|\s+and\s+|\s+", t) if p]
                if len(parts) == len(fs):
                    for f, p in zip(fs, parts):
                        values[f["key"]] = re.sub(rf"^{fs.index(f) + 1}(?=[a-zA-Z]$)", "", p)
    content: dict[str, Any] = {}
    problems: list[str] = []
    for k, v in values.items():
        f = by_key.get(k) or next((x for x in fs if x["title"].lower() == str(k).lower()), None)
        if f is None:
            problems.append(f"unknown field '{k}'")
            continue
        if v is None or v == "":
            continue
        try:
            content[f["key"]] = _coerce(f, v)
        except AnswerError as e:
            problems.append(f"{f['title']}: {e}")
    for f in fs:
        if f["key"] not in content and f.get("default") is not None:
            content[f["key"]] = f["default"]
        if f["required"] and f["key"] not in content:
            problems.append(f"{f['title']} is required")
    if problems:
        raise AnswerError("; ".join(problems))
    return content


def describe(message: str, fs: list[dict]) -> str:
    """The question in text form, for the model (coding_task_status)."""
    lines = [f"The agent asks: {message.strip()[:1500]}"]
    for i, f in enumerate(fs, 1):
        kind = {"choice": "one of", "multi": "any of"}.get(f["type"], f["type"])
        opts = (": " + " | ".join(f"{o['title']}" + (f" (={o['value']})" if str(o['value']) != o['title'] else "")
                                   for o in f["options"])) if f["options"] else ""
        lines.append(f"  {i}. {f['title']} [{f['key']}, {kind}{', required' if f['required'] else ''}]{opts}"
                     + (f" - {f['description'][:200]}" if f["description"] else ""))
    return "\n".join(lines)
