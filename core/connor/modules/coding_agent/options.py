"""Session config options an ACP agent offers (ACP `configOptions`): the model, the reasoning
effort ("thought_level") and the session mode, plus matching of spoken names to option values.

An agent reports its options in the `session/new` (and `session/load`) result and in
`config_option_update` notifications; a value is changed with
`session/set_config_option {sessionId, configId, value}`, which answers with the full, updated
option list. Effort levels can depend on the selected model, so they are re-read after a model change.
"""
from __future__ import annotations

import re
from typing import Any

from ... import names

KINDS = {"model": ("model", "model"), "effort": ("thought_level", "effort"), "mode": ("mode", "mode")}
EFFORT_WORDS = {"extra high": "xhigh", "x high": "xhigh", "very high": "xhigh", "maximum": "max",
                "highest": "max", "lowest": "minimal", "min": "minimal", "normal": "default",
                "standard": "default", "auto": "default", "med": "medium"}


def find(config_options: list[dict] | None, kind: str) -> dict | None:
    """The option of a kind ('model' | 'effort' | 'mode'), by ACP category, then by id."""
    cat, oid = KINDS[kind]
    opts = [o for o in (config_options or []) if isinstance(o, dict)]
    return next((o for o in opts if o.get("category") == cat), None) or \
        next((o for o in opts if str(o.get("id", "")).lower() == oid), None)


def choices(opt: dict | None) -> list[dict]:
    """[{value, name}] of a select option (grouped options are flattened)."""
    out: list[dict] = []
    for c in (opt or {}).get("options") or []:
        if isinstance(c, dict) and "options" in c and "value" not in c:          # an option group
            out += [x for x in c["options"] if isinstance(x, dict) and "value" in x]
        elif isinstance(c, dict) and "value" in c:
            out.append(c)
    return [{"value": str(c["value"]), "name": str(c.get("name") or c["value"])} for c in out]


def summary(config_options: list[dict] | None) -> dict:
    """{model: {id, current, current_name, choices}, effort: {...}, mode: {...}} (missing kinds: None)."""
    out: dict[str, Any] = {}
    for kind in KINDS:
        o = find(config_options, kind)
        if o is None:
            out[kind] = None
            continue
        ch = choices(o)
        cur = str(o.get("currentValue") or "")
        out[kind] = {"id": str(o.get("id")), "current": cur,
                     "current_name": next((c["name"] for c in ch if c["value"] == cur), cur), "choices": ch}
    return out


def _plain(s: str) -> str:
    s = s.lower().replace("-", " ").replace("_", " ").replace("/", " ")
    return re.sub(r"\s+", " ", s).strip()


def match(query: str, ch: list[dict], kind: str = "model") -> tuple[str | None, list[str]]:
    """Spoken / typed name -> (option value, did-you-mean names). Exact value or name first, then the
    names.py sound-alike matcher over each choice's display name, its value and the value's last part."""
    q = str(query or "").strip()
    if not q or not ch:
        return None, []
    for c in ch:
        if q == c["value"] or q.lower() == c["value"].lower() or q.lower() == c["name"].lower():
            return c["value"], []
    if kind == "effort":
        w = EFFORT_WORDS.get(_plain(q), _plain(q).replace(" ", ""))
        for c in ch:
            if w == c["value"].lower() or w == _plain(c["name"]).replace(" ", ""):
                return c["value"], []

    def keys(c: dict) -> list[str]:
        name, val = c["name"], c["value"]
        tail = name.split("/")[-1]
        return [tail, name, val.split("/")[-1], val]
    chosen, options = names.decide(names.rank(q, ch, keys))
    if chosen is not None:
        return chosen["value"], []
    return None, [c["name"] for c in options]
